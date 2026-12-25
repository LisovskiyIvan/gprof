#!/usr/bin/env python3
"""Measure wall time, peak child RSS, and exit code for a command.

Examples:
    python3 tools/measure.py -- ./target/release/gprof analyze fixtures/synthetic.json
    python3 tools/measure.py --json --stdout out.txt -- ./target/release/gprof textures fixtures/synthetic.json
    python3 tools/measure.py --runs 5 --json -- /bin/true

Peak RSS comes from ``resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss``
(KiB on Linux), converted to MiB. For ``--runs > 1`` each run executes in a
fresh helper process so the RUSAGE_CHILDREN high-water mark is per-run. The
reported summary contains min/median/max wall time and min/median/max RSS.

By default the measured command's stdout is sent to this process's stderr so
the measurement report stays clean on stdout. Use ``--stdout PATH`` /
``--stderr PATH`` to capture output to files. In ``--json`` mode unstored
stdout is discarded, while stderr still goes to this process's stderr.
"""

from __future__ import annotations

import argparse
import json
import resource
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence


def _rss_mb_from_children() -> tuple[float, float]:
    """Return (rss_mb, rss_kb) from RUSAGE_CHILDREN.ru_maxrss."""
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    raw = float(usage.ru_maxrss)
    # Linux reports KiB; macOS reports bytes. gprof targets Linux, but keep the
    # conversion honest if this script is run on macOS.
    if sys.platform == "darwin":
        rss_kb = raw / 1024.0
    else:
        rss_kb = raw
    return rss_kb / 1024.0, rss_kb


def _open_target(path: str | None, default: Any) -> tuple[Any, bool]:
    if path is None:
        return default, False
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    return open(p, "wb"), True


def run_once(
    command: Sequence[str],
    *,
    stdout_path: str | None = None,
    stderr_path: str | None = None,
    discard_stdout: bool = False,
) -> dict[str, Any]:
    """Run one command and return measurement fields."""
    if stdout_path is not None:
        stdout_target: Any = None
    elif discard_stdout:
        stdout_target = subprocess.DEVNULL
    else:
        stdout_target = sys.stderr
    stderr_target: Any = sys.stderr if stderr_path is None else None

    out_file = None
    err_file = None
    error: str | None = None
    exit_code = 127
    wall_seconds = 0.0
    try:
        if stdout_path is not None:
            out_file, _ = _open_target(stdout_path, None)
            stdout_target = out_file
        if stderr_path is not None:
            err_file, _ = _open_target(stderr_path, None)
            stderr_target = err_file
        t0 = time.perf_counter()
        try:
            proc = subprocess.Popen(list(command), stdout=stdout_target, stderr=stderr_target)
            exit_code = int(proc.wait())
        except FileNotFoundError as exc:
            exit_code = 127
            error = str(exc)
        except PermissionError as exc:
            exit_code = 126
            error = str(exc)
        except OSError as exc:
            exit_code = 126
            error = str(exc)
        wall_seconds = time.perf_counter() - t0
    finally:
        if out_file is not None:
            out_file.close()
        if err_file is not None:
            err_file.close()

    rss_mb, rss_kb = _rss_mb_from_children()
    if error is not None:
        print(f"measure.py: failed to run {command[0]!r}: {error}", file=sys.stderr)
    result: dict[str, Any] = {
        "exit_code": exit_code,
        "wall_seconds": round(wall_seconds, 6),
        "max_rss_mb": round(rss_mb, 3),
        "max_rss_kb": round(rss_kb, 3),
    }
    if error is not None:
        result["error"] = error
    return result


def _summarize(command: Sequence[str], results: list[dict[str, Any]]) -> dict[str, Any]:
    walls = [float(r["wall_seconds"]) for r in results]
    rss = [float(r["max_rss_mb"]) for r in results]
    exit_codes = [int(r["exit_code"]) for r in results]
    first_nonzero = next((c for c in exit_codes if c != 0), 0)
    wall_min = min(walls)
    wall_med = statistics.median(walls)
    wall_max = max(walls)
    rss_min = min(rss)
    rss_med = statistics.median(rss)
    rss_max = max(rss)
    summary: dict[str, Any] = {
        "command": list(command),
        "runs": len(results),
        "exit_code": first_nonzero,
        "exit_codes": exit_codes,
        # Convenience fields: single-run value, or best wall / median RSS.
        "wall_seconds": round(wall_min, 6),
        "max_rss_mb": round(rss_med, 3),
        "min_wall_seconds": round(wall_min, 6),
        "median_wall_seconds": round(wall_med, 6),
        "max_wall_seconds": round(wall_max, 6),
        "mean_wall_seconds": round(statistics.fmean(walls), 6),
        "min_max_rss_mb": round(rss_min, 3),
        "median_max_rss_mb": round(rss_med, 3),
        "max_max_rss_mb": round(rss_max, 3),
        "results": results,
    }
    errors = [r["error"] for r in results if "error" in r]
    if errors:
        summary["error"] = errors[0]
    return summary


def _run_isolated(
    command: Sequence[str],
    *,
    stdout_path: str | None,
    stderr_path: str | None,
) -> dict[str, Any]:
    """Run one command in a fresh helper process so RUSAGE_CHILDREN is exact."""
    helper = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--internal-single",
        "--json",
    ]
    if stdout_path is not None:
        helper.extend(["--stdout", stdout_path])
    if stderr_path is not None:
        helper.extend(["--stderr", stderr_path])
    helper.append("--")
    helper.extend(command)
    proc = subprocess.run(helper, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"measurement helper failed with exit code {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"measurement helper returned invalid JSON: {proc.stdout!r}") from exc
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return result


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run a command and report wall time, child max RSS (MB), and exit code.",
        epilog="Pass the command to measure after '--', e.g. measure.py --json -- ./gprof capture.json",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON on stdout")
    parser.add_argument("--runs", type=int, default=1, help="Number of times to run the command (default: 1)")
    parser.add_argument("--stdout", metavar="PATH", help="Redirect measured command stdout to PATH")
    parser.add_argument("--stderr", metavar="PATH", help="Redirect measured command stderr to PATH")
    parser.add_argument("--internal-single", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Command and arguments to run")
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be >= 1")
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("no command specified (use: measure.py [options] -- COMMAND [ARGS...])")
    args.command = command
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)

    if args.internal_single:
        result = run_once(
            args.command,
            stdout_path=args.stdout,
            stderr_path=args.stderr,
            discard_stdout=args.json,
        )
        if args.json:
            print(json.dumps(result, separators=(",", ":")))
        else:
            print(f"exit_code={result['exit_code']} wall_seconds={result['wall_seconds']:.6f} max_rss_mb={result['max_rss_mb']:.3f}")
        return 0

    results: list[dict[str, Any]] = []
    for _ in range(args.runs):
        if args.runs == 1:
            results.append(
                run_once(
                    args.command,
                    stdout_path=args.stdout,
                    stderr_path=args.stderr,
                    discard_stdout=args.json,
                )
            )
        else:
            results.append(
                _run_isolated(
                    args.command,
                    stdout_path=args.stdout,
                    stderr_path=args.stderr,
                )
            )

    summary = _summarize(args.command, results)
    if args.json:
        print(json.dumps(summary, indent=2))
    elif len(results) == 1:
        r = results[0]
        line = f"exit_code={r['exit_code']} wall_seconds={r['wall_seconds']:.6f} max_rss_mb={r['max_rss_mb']:.3f}"
        if "error" in r:
            line += f" error={r['error']}"
        print(line)
    else:
        print(f"runs={summary['runs']} exit_code={summary['exit_code']} exit_codes={summary['exit_codes']}")
        print(
            "wall_seconds: "
            f"min={summary['min_wall_seconds']:.6f} "
            f"median={summary['median_wall_seconds']:.6f} "
            f"max={summary['max_wall_seconds']:.6f} "
            f"mean={summary['mean_wall_seconds']:.6f}"
        )
        print(
            "max_rss_mb: "
            f"min={summary['min_max_rss_mb']:.3f} "
            f"median={summary['median_max_rss_mb']:.3f} "
            f"max={summary['max_max_rss_mb']:.3f}"
        )
    # Mirror the measured command's failure status; measurement itself succeeded.
    ec = int(summary["exit_code"])
    if ec < 0:
        return 128 + abs(ec)
    return ec


if __name__ == "__main__":
    sys.exit(main())
