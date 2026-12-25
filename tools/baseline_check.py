#!/usr/bin/env python3
"""Check the current gprof binary against the reference outputs in ``baseline/``.

The reference outputs were captured from the original Rust implementation, so this
script verifies byte-for-byte output parity without needing a Rust build.

Usage:
  python3 tools/baseline_check.py --blood ./gprof-blood

Every case runs the binary on a fixture from ``fixtures/`` and compares exit code and
stdout with ``baseline/<case>.txt``. The HTML case also compares the generated report
with ``baseline/report.html``; the ``--json`` cases compare parsed JSON trees with the
timing fields (``parse_time_ms``, ``analyze_time_ms``) removed.

Exit status is 0 when every case matches, 1 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# Keys whose values are timings and therefore never compared.
TIMING_KEYS = {"parse_time_ms", "analyze_time_ms"}

# Cases that are not listed in baseline/measurements.json: (label, argv, stdout file, kind).
EXTRA_CASES = [
    ("analyze --json", ["analyze", "--json"], "baseline/json.txt", "json"),
    ("compare --json", ["compare", "--json"], "baseline/json_compare.txt", "json"),
]


def strip_timings(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: strip_timings(v) for k, v in node.items() if k not in TIMING_KEYS}
    if isinstance(node, list):
        return [strip_timings(v) for v in node]
    return node


def json_diff(a: Any, b: Any, path: str = "$") -> str | None:
    """First differing JSON path, or None when the two trees are equal."""
    if type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        return f"{path}: baseline={a!r} binary={b!r}"
    if isinstance(a, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a:
                return f"{path}.{key}: missing in baseline (binary={b[key]!r})"
            if key not in b:
                return f"{path}.{key}: missing in binary (baseline={a[key]!r})"
            d = json_diff(a[key], b[key], f"{path}.{key}")
            if d:
                return d
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{path}: len baseline={len(a)} binary={len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            d = json_diff(x, y, f"{path}[{i}]")
            if d:
                return d
        return None
    if a != b:
        return f"{path}: baseline={a!r} binary={b!r}"
    return None


def first_diff(a: bytes, b: bytes) -> str:
    """First differing line between two byte strings."""
    la = a.split(b"\n")
    lb = b.split(b"\n")
    for i in range(max(len(la), len(lb))):
        x = la[i] if i < len(la) else b"<missing>"
        y = lb[i] if i < len(lb) else b"<missing>"
        if x != y:
            return (
                f"line {i + 1}: baseline={x.decode('utf-8', 'replace')[:160]!r} "
                f"binary={y.decode('utf-8', 'replace')[:160]!r}"
            )
    return "outputs differ"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd: list[str]) -> tuple[int, bytes, bytes]:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc.returncode, proc.stdout, proc.stderr


def build_cases(baseline_dir: Path, measurements: dict[str, Any]) -> list[dict[str, Any]]:
    """Cases from baseline/measurements.json plus the JSON-output extras."""
    cases: list[dict[str, Any]] = []
    for inv in measurements["invocations"]:
        argv = [inv["subcommand"], inv["input_file"]]
        if "after_file" in inv:
            argv.append(inv["after_file"])
        case = {
            "label": inv["subcommand"] if inv["input"] == "plain" else f"{inv['subcommand']} ({inv['input']})",
            "argv": argv,
            "stdout_file": inv["stdout_file"],
            "exit_code": int(inv["exit_code"]),
            "kind": "text",
            "output_file": inv.get("output_file"),
        }
        if case["output_file"]:
            case["kind"] = "html"
        cases.append(case)

    plain = measurements["captures"]["plain"]
    after = measurements["captures"]["after"]
    for label, argv_head, stdout_file, kind in EXTRA_CASES:
        argv = list(argv_head) + [plain]
        if "compare" in label:
            argv.append(after)
        cases.append({"label": label, "argv": argv, "stdout_file": stdout_file, "exit_code": 0, "kind": kind})
    return cases


def check_fixtures(measurements: dict[str, Any], root: Path) -> list[str]:
    """Missing fixtures or changed hashes make every comparison meaningless."""
    problems: list[str] = []
    caps = measurements["captures"]
    for key, path_key in (("plain_sha256", "plain"), ("after_sha256", "after")):
        expected = caps.get(key)
        path = root / caps[path_key]
        if not path.exists():
            problems.append(f"missing fixture {caps[path_key]} (regenerate with tools/gen_capture.py)")
            continue
        if expected:
            actual = sha256_file(path)
            if actual != expected:
                problems.append(f"fixture {caps[path_key]} changed: sha256 {actual} != {expected}")
    gz = root / (caps["plain"] + ".gz")
    if not gz.exists():
        problems.append(f"missing fixture {caps['plain']}.gz (regenerate with tools/gen_capture.py)")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--blood", default="./gprof-blood", help="binary under test (default: ./gprof-blood)")
    ap.add_argument("--baseline", default="baseline", help="baseline directory (default: baseline)")
    ap.add_argument("--only", default=None, help="comma-separated case labels to run")
    ap.add_argument("--skip-fixture-hash", action="store_true", help="do not verify fixture sha256")
    args = ap.parse_args(argv)

    root = Path.cwd()
    baseline_dir = Path(args.baseline)
    measurements_path = baseline_dir / "measurements.json"
    if not measurements_path.exists():
        print(f"baseline_check: {measurements_path} not found", file=sys.stderr)
        return 2
    measurements = json.loads(measurements_path.read_text())

    binary = Path(args.blood).resolve()
    if not binary.exists():
        print(f"baseline_check: binary {binary} not found (build it: blood build . -o {args.blood})", file=sys.stderr)
        return 2

    if not args.skip_fixture_hash:
        problems = check_fixtures(measurements, root)
        if problems:
            for p in problems:
                print(f"baseline_check: {p}", file=sys.stderr)
            return 2

    cases = build_cases(baseline_dir, measurements)
    only = set(args.only.split(",")) if args.only else None
    if only:
        cases = [c for c in cases if c["label"] in only]
        if not cases:
            print(f"baseline_check: no case matches --only {args.only}", file=sys.stderr)
            return 2

    failures = 0
    for case in cases:
        label = case["label"]
        stdout_path = root / case["stdout_file"]
        if not stdout_path.exists():
            print(f"{label:<20} MISSING baseline {case['stdout_file']}")
            failures += 1
            continue
        expected_stdout = stdout_path.read_bytes()

        argv = [str(binary)] + case["argv"]
        tmp_html: str | None = None
        if case["kind"] == "html":
            fd, tmp_html = tempfile.mkstemp(suffix=".html", prefix="gprof_baseline_")
            os.close(fd)
            os.unlink(tmp_html)
            argv = argv + ["-o", tmp_html]

        code, out, err = run(argv)
        problems: list[str] = []

        if code != case["exit_code"]:
            problems.append(f"exit code {code} != {case['exit_code']}")
            if err:
                problems.append(f"stderr: {err.decode('utf-8', 'replace').strip()[:200]}")

        if case["kind"] == "json":
            try:
                got = strip_timings(json.loads(out))
                want = strip_timings(json.loads(expected_stdout))
                d = json_diff(want, got)
                if d:
                    problems.append(d)
            except json.JSONDecodeError as exc:
                problems.append(f"invalid JSON from binary: {exc}")
        else:
            got = out
            if case["kind"] == "html" and tmp_html is not None:
                # The baseline stdout embeds the output path it was generated with.
                got = out.replace(tmp_html.encode(), str(case["output_file"]).encode())
            if got != expected_stdout:
                problems.append(first_diff(expected_stdout, got))

        if case["kind"] == "html" and tmp_html is not None:
            want_html = (root / case["output_file"]).read_bytes()
            try:
                got_html = Path(tmp_html).read_bytes()
            except OSError as exc:
                got_html = b""
                problems.append(f"html output not written: {exc}")
            if got_html != want_html:
                problems.append(f"report.html: {first_diff(want_html, got_html)}")
            if os.path.exists(tmp_html):
                os.unlink(tmp_html)

        if problems:
            failures += 1
            print(f"{label:<20} FAIL")
            for p in problems:
                print(f"    {p}")
        else:
            print(f"{label:<20} ok ({len(out)} bytes stdout, exit {code})")

    total = len(cases)
    print(f"\n{total - failures}/{total} cases identical to baseline")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
