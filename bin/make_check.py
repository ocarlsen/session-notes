#!/usr/bin/env python3
"""Run this repo's checks: `make -C <this repo> check`, and nothing else.

The Codex allow rule (environment_render.py apply --make-check yes) names this script. A Codex
prefix rule allows any trailing argument and an allowed command runs outside the sandbox, so
the script refuses every argument: a caller cannot pick another target, `SHELL=` or `-f`.

    make_check.py              runs `make -C <repo root> check`, exits with make's status
    make_check.py --selftest   offline selftest (the only argument it accepts)
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def main(argv, runner=subprocess.call):
    if argv:
        sys.stderr.write("make_check.py takes no arguments (got %d); it only runs "
                         "`make -C <repo> check`\n" % len(argv))
        return 2
    return runner(["make", "-C", ROOT, "check"])


def selftest():
    import tempfile
    fails = []

    def check(name, ok):
        print("%s %s" % ("ok  " if ok else "FAIL", name))
        if not ok:
            fails.append(name)

    errs = []
    real_err, sys.stderr = sys.stderr, type("E", (), {"write": lambda self, t: errs.append(t)})()
    try:
        calls = []
        rc = main(["check", "SHELL=/bin/evil"], runner=lambda c: calls.append(c) or 0)
    finally:
        sys.stderr = real_err
    check("any argument is refused with rc 2 and make never runs",
          rc == 2 and not calls and errs and "no arguments" in errs[0])
    calls = []
    check("no argument runs make -C <repo root> check and returns its status",
          main([], runner=lambda c: calls.append(c) or 7) == 7
          and calls == [["make", "-C", ROOT, "check"]])
    with tempfile.TemporaryDirectory() as td:    # end to end through a stub make on PATH
        stub = os.path.join(td, "make")
        with open(stub, "w") as fh:
            fh.write('#!/bin/sh\necho "$@" > "%s/args"\nexit 3\n' % td)
        os.chmod(stub, 0o755)
        env = dict(os.environ, PATH=td + os.pathsep + os.environ.get("PATH", ""))
        r = subprocess.run([sys.executable, os.path.realpath(__file__)], env=env)
        got = open(os.path.join(td, "args")).read().strip() if os.path.exists(
            os.path.join(td, "args")) else None
        check("script run: stub make saw -C <root> check, rc propagated",
              r.returncode == 3 and got == "-C %s check" % ROOT)
        r = subprocess.run([sys.executable, os.path.realpath(__file__), "install"], env=env,
                           capture_output=True, text=True)
        check("script run with an argument exits 2", r.returncode == 2)
    if fails:
        print("%d FAILED" % len(fails))
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        sys.exit(selftest())
    sys.exit(main(sys.argv[1:]))
