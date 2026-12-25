#!/usr/bin/env python3
"""CLI parity: run the same argv against the Rust reference and the Blood binary and
compare exit code, stdout and stderr byte for byte.

Usage:
    python3 tools/cli_parity.py --rust target/release/gprof --blood ./gprof-blood
"""
import argparse
import subprocess
import sys

SUBS = ["analyze", "compare", "textures", "glow", "draws", "passes", "shaders",
        "particles", "uploads", "instancing", "states", "buffers", "lint",
        "sorting", "compression", "fbos", "uniforms", "overdraw", "tree",
        "scene", "html", "export", "help"]

# Subcommands that need a capture argument.
NEEDS_CAPTURE = [s for s in SUBS if s not in ("help", "compare")]

SUGGESTION_FLAGS = ["--a", "--h", "--l", "--o", "--p", "--u", "--ahl", "--ate",
                    "--bgo", "--bhl", "--bjo", "--bjs", "--e", "--v", "--f",
                    "--fi", "--fb", "--fboo", "--tex", "--to", "--t", "--comp",
                    "--compre", "--comparee", "--he", "--versionn", "--ver",
                    "--vers", "--exportt", "--expor", "--jso", "--jsoon",
                    "--particle", "--uploadss", "--statess", "--outputt",
                    "--outp", "--ou", "--filte", "--filtre", "--jsonnn",
                    "--topx", "--treee", "--tre", "--scen", "--htm", "--hel",
                    "--help3", "--topp", "--outpu", "--filterr", "--jsonn",
                    "--exp"]


def cases():
    out = []

    def add(name, argv):
        out.append((name, argv))

    # help / version
    add("--help", ["--help"])
    add("-h", ["-h"])
    add("help", ["help"])
    add("--version", ["--version"])
    add("-V", ["-V"])
    for sub in SUBS:
        add("help " + sub, ["help", sub])
        if sub != "help":
            add(sub + " --help", [sub, "--help"])
            add(sub + " -h", [sub, "-h"])

    # no args
    add("no args", [])

    # unknown flags
    for f in ["--foo", "--zz", "--topp", "--filtr", "--jsonn", "-x", "-o",
              "--output"]:
        add("unknown " + f, [f])
    for sub, f in [("analyze", "--zzz"), ("compare", "--qqq"), ("html", "--zzz"),
                   ("export", "--zzz"), ("textures", "--zzz")]:
        add("unknown %s %s" % (sub, f), [sub, f])
    for f in SUGGESTION_FLAGS:
        add("top " + f, [f])
    for f in SUGGESTION_FLAGS[:20]:
        add("analyze " + f, ["analyze", f])

    # missing values
    for f in ["--top", "--fbo", "--filter", "--html", "-c", "--compare",
              "--export", "-e"]:
        add("noval " + f, [f])
    add("noval analyze --top", ["analyze", "--top"])
    add("noval analyze a --fbo", ["analyze", "a.json", "--fbo"])
    for sub in ["html", "export"]:
        for f in ["-o", "--output"]:
            add("noval %s %s" % (sub, f), [sub, f])
    add("noval html a -o", ["html", "a.json", "-o"])
    add("noval html -o --help", ["html", "-o", "--help"])

    # missing required positional
    for sub in NEEDS_CAPTURE:
        add("missing " + sub, [sub])
    add("missing compare", ["compare"])
    add("missing compare one", ["compare", "a.json"])
    add("missing html -o", ["html", "-o", "out.html"])
    add("missing html -o=foo", ["html", "-o=foo"])
    add("missing html -ofoo", ["html", "-ofoo"])
    add("missing export -o x", ["export", "-o", "x"])
    add("missing export -ox", ["export", "-ox"])
    add("missing export -o=x", ["export", "-o=x"])

    # unknown subcommands / help misuse
    for arg in ["nosuch", "analyz", "htmlx", "sc", "zz", "--help", "-h"]:
        add("help " + arg, ["help", arg])
    for extra in ["extra", "--help", "-h"]:
        add("help analyze " + extra, ["help", "analyze", extra])
        add("help help " + extra, ["help", "help", extra])

    # file not found
    add("nosuch", ["nosuch"])
    add("nosuch --help", ["nosuch", "--help"])
    add("analyz", ["analyz"])
    add("analyze /nope.json", ["analyze", "/nope.json"])
    add("compare /nope", ["compare", "/nope.json", "/nope2.json"])
    add("/nope.json", ["/nope.json"])

    # values / separator
    for name, argv in [("--export", ["--export"]),
                       ("--export=file", ["--export=file"]),
                       ("-e file", ["-e", "file"]),
                       ("-efile", ["-efile"]),
                       ("--export=", ["--export="]),
                       ("--top=5", ["--top=5"]),
                       ("--top 5", ["--top", "5"]),
                       ("-c a.json", ["-c", "a.json"]),
                       ("--compare=a.json", ["--compare=a.json"]),
                       ("--fbo=x", ["--fbo=x"]),
                       ("--filter=x", ["--filter=x"]),
                       ("--", ["--"])]:
        add(name, argv)

    for name, argv in [("-- analyze", ["--", "analyze"]),
                       ("-- --foo", ["--", "--foo"]),
                       ("-- a.json", ["--", "a.json"]),
                       ("-- help", ["--", "help"]),
                       ("analyze -- --foo", ["analyze", "--", "--foo"]),
                       ("analyze -- --top", ["analyze", "--", "--top"]),
                       ("dash", ["-"])]:
        add(name, argv)

    # invalid values
    add("--top abc", ["--top", "abc"])
    add("--top=abc", ["--top=abc"])
    add("analyze a --top 5", ["analyze", "a.json", "--top", "5"])
    add("analyze a --top -1", ["analyze", "a.json", "--top", "-1"])
    add("analyze -x", ["analyze", "-x"])
    add("analyze -V", ["analyze", "-V"])
    add("analyze --version", ["analyze", "--version"])

    # unknown flags with used flags in context
    for name, argv in [("--top 5 --foo", ["--top", "5", "--foo"]),
                       ("--json --foo", ["--json", "--foo"]),
                       ("--top 5 --zz", ["--top", "5", "--zz"]),
                       ("analyze --top 5 --zzz", ["analyze", "--top", "5", "--zzz"]),
                       ("analyze --top 5 --topp", ["analyze", "--top", "5", "--topp"]),
                       ("html -o x --zzz", ["html", "-o", "x", "--zzz"]),
                       ("html -o x --outpu", ["html", "-o", "x", "--outpu"]),
                       ("compare --json --qqq", ["compare", "--json", "--qqq"])]:
        add(name, argv)

    # missing required with used flags
    for name, argv in [("analyze --top 5", ["analyze", "--top", "5"]),
                       ("analyze --fbo=x", ["analyze", "--fbo=x"]),
                       ("analyze --filter x", ["analyze", "--filter", "x"]),
                       ("analyze --json --top 5", ["analyze", "--json", "--top", "5"]),
                       ("analyze --top 5 --fbo x", ["analyze", "--top", "5", "--fbo", "x"]),
                       ("analyze --fbo x --top 5", ["analyze", "--fbo", "x", "--top", "5"]),
                       ("analyze -e", ["analyze", "-e"]),
                       ("analyze --export=x", ["analyze", "--export=x"]),
                       ("analyze --top 5 -e", ["analyze", "--top", "5", "-e"]),
                       ("html --json", ["html", "--json"]),
                       ("html -o out.html --top 5", ["html", "-o", "out.html", "--top", "5"]),
                       ("export -e", ["export", "-e"]),
                       ("export -o x --json", ["export", "-o", "x", "--json"]),
                       ("compare -e", ["compare", "-e"])]:
        add(name, argv)

    # duplicate flags
    for name, argv in [("dup --json", ["--json", "--json"]),
                       ("dup -t", ["-t", "-t"]),
                       ("dup --top", ["--top", "5", "--top", "6"]),
                       ("dup -e", ["-e", "-e"]),
                       ("dup --filter", ["--filter", "a", "--filter", "b"]),
                       ("dup analyze --top", ["analyze", "--top", "1", "--top", "5"])]:
        add(name, argv)

    # globals before/after subcommand are independent occurrences
    for name, argv in [("global --json analyze --json", ["--json", "analyze", "--json"]),
                       ("global --top analyze --top", ["--top", "5", "analyze", "--top", "6"]),
                       ("global --top analyze --zzz", ["--top", "5", "analyze", "--zzz"])]:
        add(name, argv)

    # pending values before flag-like tokens
    for name, argv in [("--top --json", ["--top", "--json"]),
                       ("--top --help", ["--top", "--help"]),
                       ("--top -t", ["--top", "-t"]),
                       ("--top --", ["--top", "--"]),
                       ("--top -", ["--top", "-"]),
                       ("--top --foo", ["--top", "--foo"]),
                       ("--top -1", ["--top", "-1"]),
                       ("--top -1x", ["--top", "-1x"]),
                       ("--fbo --json", ["--fbo", "--json"]),
                       ("-c -e", ["-c", "-e"]),
                       ("-e -x", ["-e", "-x"])]:
        add(name, argv)

    # empty / attached values and boolean =value
    for name, argv in [("--html=", ["--html="]),
                       ("--compare=", ["--compare="]),
                       ("-c=", ["-c="]),
                       ("--top=", ["--top="]),
                       ("--json=true", ["--json=true"]),
                       ("--json=", ["--json="]),
                       ("--top 18446744073709551616", ["--top", "18446744073709551616"]),
                       ("html -o=foo", ["html", "-o=foo"]),
                       ("html -ofoo", ["html", "-ofoo"]),
                       ("export -ox", ["export", "-ox"]),
                       ("export -o=x", ["export", "-o=x"]),
                       ("-e=file", ["-e=file"])]:
        add(name, argv)

    # unknown short flags / clusters / extra positionals
    for name, argv in [("-f", ["-f"]),
                       ("analyze -t", ["analyze", "-t"]),
                       ("-tx", ["-tx"]),
                       ("-xfoo", ["-xfoo"]),
                       ("-Vh", ["-Vh"]),
                       ("-hV", ["-hV"]),
                       ("-te", ["-te"]),
                       ("a.json b.json", ["a.json", "b.json"]),
                       ("analyze a.json b.json", ["analyze", "a.json", "b.json"]),
                       ("compare a.json", ["compare", "a.json"]),
                       ("compare a.json --json", ["compare", "a.json", "--json"]),
                       ("analyze -V", ["analyze", "-V"]),
                       ("analyze --version", ["analyze", "--version"]),
                       ("--scene --zz", ["--scene", "--zz"]),
                       ("scene", ["scene"]),
                       ("scene --help", ["scene", "--help"]),
                       ("help --", ["help", "--"])]:
        add(name, argv)

    return out


def run(binary, argv):
    p = subprocess.run([binary] + argv, capture_output=True)
    return p.returncode, p.stdout, p.stderr


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rust", required=True)
    ap.add_argument("--blood", required=True)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    failures = []
    all_cases = cases()
    for name, argv in all_cases:
        rc_r, out_r, err_r = run(args.rust, argv)
        rc_b, out_b, err_b = run(args.blood, argv)
        problems = []
        if rc_r != rc_b:
            problems.append("exit %d != %d" % (rc_r, rc_b))
        if out_r != out_b:
            problems.append("stdout differs\n  rust : %r\n  blood: %r" % (out_r[:400], out_b[:400]))
        if err_r != err_b:
            problems.append("stderr differs\n  rust : %r\n  blood: %r" % (err_r[:400], err_b[:400]))
        if problems:
            failures.append((name, argv, problems))
        elif args.verbose:
            print("ok   %s" % name)

    for name, argv, problems in failures:
        print("FAIL %s  argv=%r" % (name, argv))
        for p in problems:
            print("     " + p.replace("\n", "\n     "))
    print("\n%d/%d identical; differing: %s" % (
        len(all_cases) - len(failures), len(all_cases),
        ", ".join(n for n, _, _ in failures) or "none"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
