#!/usr/bin/env python3
"""Parity check: run the Rust and the Blood gprof binaries on the same capture and diff their output.

Usage:
  python3 tools/parity.py --rust target/release/gprof --blood ./gprof-blood \
      --capture fixtures/synthetic.json [--after fixtures/synthetic2.json] [--json report.json]

For every subcommand it runs both binaries, compares exit code and stdout (html: the generated
file), and prints a table plus the first differing line for each mismatch.
"""
import argparse
import json
import os
import sys
import tempfile
import time

SINGLE = [
    "analyze", "textures", "glow", "draws", "passes", "shaders", "particles", "uploads",
    "instancing", "states", "buffers", "lint", "sorting", "compression", "fbos",
    "uniforms", "overdraw", "tree", "export",
]

# Flag variants appended to the plain capture: (label, extra argv, needs_after).
EXTRA = [
    ("analyze --top 5", ["analyze", "--top", "5"], False),
    ("draws --top 5", ["draws", "--top", "5"], False),
    ("tree --top 5", ["tree", "--top", "5"], False),
    ("textures --filter RGBA", ["textures", "--filter", "RGBA"], False),
    ("analyze --fbo ParticleFBO", ["analyze", "--fbo", "ParticleFBO"], False),
    ("analyze --json", ["analyze", "--json"], False),
    ("compare --json", ["compare", "--json"], True),
]

# Keys whose values are timings and therefore never compared.
TIMING_KEYS = {"parse_time_ms", "analyze_time_ms"}

# Cases where the Rust reference itself panics (overdraw.rs:99 slices `draws[cursor..]` with
# cursor > len once --filter drops draws). Blood clamps and prints a report, so only the Rust exit
# code is checked here.
KNOWN_RUST_PANIC = {"textures --filter RGBA"}

# Edge files where the Blood port deliberately differs from the Rust reference.
KNOWN_EDGE_DEVIATIONS = {
    # Concatenated gzip members: flate2's GzDecoder reads only the first member, the Blood
    # decoder decodes every member, so the second member shows up as trailing data.
    "two.gz": "multi-member gzip: blood decodes all members, rust stops after the first",
}


def strip_timings(node):
    if isinstance(node, dict):
        return {k: strip_timings(v) for k, v in node.items() if k not in TIMING_KEYS}
    if isinstance(node, list):
        return [strip_timings(v) for v in node]
    return node


def json_diff(a, b, path="$"):
    """First differing JSON path, or None when the two trees are equal."""
    if type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        return f"{path}: rust={a!r} blood={b!r}"
    if isinstance(a, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a:
                return f"{path}.{key}: missing in rust (blood={b[key]!r})"
            if key not in b:
                return f"{path}.{key}: missing in blood (rust={a[key]!r})"
            d = json_diff(a[key], b[key], f"{path}.{key}")
            if d:
                return d
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{path}: len rust={len(a)} blood={len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            d = json_diff(x, y, f"{path}[{i}]")
            if d:
                return d
        return None
    if a != b:
        return f"{path}: rust={a!r} blood={b!r}"
    return None


def run(cmd):
    """Runs one command; per-child max RSS via os.wait4 (RUSAGE_CHILDREN would mix runs)."""
    with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
        t0 = time.time()
        pid = os.posix_spawnp(
            cmd[0],
            cmd,
            os.environ,
            file_actions=[
                (os.POSIX_SPAWN_DUP2, fo.fileno(), 1),
                (os.POSIX_SPAWN_DUP2, fe.fileno(), 2),
            ],
        )
        _, status, ru = os.wait4(pid, 0)
        wall = time.time() - t0
        fo.seek(0)
        fe.seek(0)
        return {
            "exit": os.waitstatus_to_exitcode(status),
            "stdout": fo.read(),
            "stderr": fe.read().decode("utf-8", "replace"),
            "wall": wall,
            "maxrss_mb": ru.ru_maxrss / 1024.0,
        }


def first_diff(a: bytes, b: bytes):
    la = a.split(b"\n")
    lb = b.split(b"\n")
    for i in range(max(len(la), len(lb))):
        x = la[i] if i < len(la) else b"<missing>"
        y = lb[i] if i < len(lb) else b"<missing>"
        if x != y:
            return i + 1, x.decode("utf-8", "replace")[:200], y.decode("utf-8", "replace")[:200]
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rust", required=True)
    ap.add_argument("--blood", required=True)
    ap.add_argument("--capture", required=True)
    ap.add_argument("--after", default=None)
    ap.add_argument("--json", default=None)
    ap.add_argument("--only", default=None, help="comma-separated subcommands")
    ap.add_argument("--edge", default=None, help="directory of malformed/edge captures; exit codes are compared")
    args = ap.parse_args()

    only = set(args.only.split(",")) if args.only else None
    # (label, argv, kind) — kind "json" compares parsed trees instead of bytes.
    cases = [(name, [name, args.capture], "text") for name in SINGLE]
    if args.after:
        cases.append(("compare", ["compare", args.capture, args.after], "text"))
    gz = args.capture + ".gz"
    if os.path.exists(gz):
        cases.append(("analyze (gz)", ["analyze", gz], "text"))
    for label, argv, needs_after in EXTRA:
        if needs_after and not args.after:
            continue
        full = list(argv)
        if needs_after:
            full += [args.capture, args.after]
        else:
            full.append(args.capture)
        cases.append((label, full, "json" if "--json" in argv else "text"))

    results = []
    for name, argv, kind in cases:
        if only and name not in only:
            continue
        if name == "html":
            continue
        r = run([args.rust] + argv)
        b = run([args.blood] + argv)
        same = r["exit"] == b["exit"] and r["stdout"] == b["stdout"]
        entry = {
            "cmd": name,
            "same": same,
            "rust_exit": r["exit"],
            "blood_exit": b["exit"],
            "rust_bytes": len(r["stdout"]),
            "blood_bytes": len(b["stdout"]),
            "rust_wall": round(r["wall"], 3),
            "blood_wall": round(b["wall"], 3),
            "rust_rss_mb": round(r["maxrss_mb"], 1),
            "blood_rss_mb": round(b["maxrss_mb"], 1),
        }
        if not same:
            if kind == "json" and r["exit"] == 0 and b["exit"] == 0:
                try:
                    rj = strip_timings(json.loads(r["stdout"]))
                    bj = strip_timings(json.loads(b["stdout"]))
                    entry["json_diff"] = json_diff(rj, bj)
                    if entry["json_diff"] is None:
                        entry["same"] = True
                except json.JSONDecodeError as exc:
                    entry["json_error"] = str(exc)
            else:
                entry["diff"] = first_diff(r["stdout"], b["stdout"])
            if b["exit"] != 0 and b["stderr"]:
                entry["blood_stderr"] = b["stderr"][:400]
        if not same and name in KNOWN_RUST_PANIC and r["exit"] == 101 and b["exit"] == 0:
            entry["same"] = True
            entry["note"] = "rust panics (overdraw.rs:99 slice bug); blood ok"
        results.append(entry)

    # html: compare the generated file
    if not only or "html" in only:
        with tempfile.TemporaryDirectory() as tmp:
            paths = {}
            for label, binary in (("rust", args.rust), ("blood", args.blood)):
                out = os.path.join(tmp, f"{label}.html")
                res = run([binary, "html", args.capture, "-o", out])
                data = b""
                if os.path.exists(out):
                    with open(out, "rb") as f:
                        data = f.read()
                paths[label] = (res, data)
            (rr, rd), (br, bd) = paths["rust"], paths["blood"]
            entry = {
                "cmd": "html",
                "same": rr["exit"] == br["exit"] and rd == bd,
                "rust_exit": rr["exit"],
                "blood_exit": br["exit"],
                "rust_bytes": len(rd),
                "blood_bytes": len(bd),
                "rust_wall": round(rr["wall"], 3),
                "blood_wall": round(br["wall"], 3),
                "rust_rss_mb": round(rr["maxrss_mb"], 1),
                "blood_rss_mb": round(br["maxrss_mb"], 1),
            }
            if not entry["same"]:
                d = first_diff(rd, bd)
                entry["diff"] = d
                if br["stderr"]:
                    entry["blood_stderr"] = br["stderr"][:400]
            results.append(entry)


    # Edge corpus: malformed, truncated and odd-shaped captures. Only the exit code is compared,
    # plus stdout when both binaries succeed.
    if args.edge and os.path.isdir(args.edge):
        for name in sorted(os.listdir(args.edge)):
            path = os.path.join(args.edge, name)
            if not os.path.isfile(path):
                continue
            label = f"edge {name}"
            if only and label not in only:
                continue
            r = run([args.rust, "analyze", path])
            b = run([args.blood, "analyze", path])
            same = r["exit"] == b["exit"] and (r["exit"] != 0 or r["stdout"] == b["stdout"])
            entry = {
                "cmd": label,
                "same": same,
                "rust_exit": r["exit"],
                "blood_exit": b["exit"],
                "rust_bytes": len(r["stdout"]),
                "blood_bytes": len(b["stdout"]),
                "rust_wall": round(r["wall"], 3),
                "blood_wall": round(b["wall"], 3),
                "rust_rss_mb": round(r["maxrss_mb"], 1),
                "blood_rss_mb": round(b["maxrss_mb"], 1),
            }
            if not same:
                if name in KNOWN_EDGE_DEVIATIONS:
                    entry["same"] = True
                    entry["note"] = KNOWN_EDGE_DEVIATIONS[name]
                else:
                    entry["diff"] = first_diff(r["stdout"], b["stdout"])
                    if b["stderr"]:
                        entry["blood_stderr"] = b["stderr"][:200]
            results.append(entry)

    width = max(len(r["cmd"]) for r in results) if results else 10
    print(f"{'cmd'.ljust(width)}  same  rust_exit/blood_exit  rust_ms  blood_ms  rust_rss  blood_rss")
    for r in results:
        print(
            f"{r['cmd'].ljust(width)}  {'yes' if r['same'] else 'NO ':4}  "
            f"{r['rust_exit']}/{r['blood_exit']}                  "
            f"{r['rust_wall']*1000:7.0f}  {r['blood_wall']*1000:8.0f}  "
            f"{r['rust_rss_mb']:7.1f}  {r['blood_rss_mb']:8.1f}"
        )
        if not r["same"] and r.get("diff"):
            line, x, y = r["diff"]
            print(f"    first diff at line {line}:\n      rust : {x}\n      blood: {y}")
        if not r["same"] and r.get("json_diff"):
            print(f"    json diff: {r['json_diff'][:400]}")
        if not r["same"] and r.get("json_error"):
            print(f"    json parse error: {r['json_error']}")
        if not r["same"] and r.get("blood_stderr"):
            print(f"    blood stderr: {r['blood_stderr']}")

    if args.json:
        with open(args.json, "w") as f:
            json.dump(results, f, indent=2)

    bad = [r["cmd"] for r in results if not r["same"]]
    print(f"\n{len(results) - len(bad)}/{len(results)} identical" + (f"; differing: {', '.join(bad)}" if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
