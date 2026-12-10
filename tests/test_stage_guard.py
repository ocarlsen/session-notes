#!/usr/bin/env python3
"""The dance stage's on-screen text must not trip the screen guard (take 8: the shown `codex()` function held the resolved
release path, one word of which is a private term, and blanked the panes on camera).

This builds the text each stage pane prints (stage_shell_script writes it, the pane cats it) and runs it through the guard with
the REAL needles, built the way the live run builds them (Live.__init__: the real home, names, host_names(), the leak-terms
file). It needs the real HOME and the real leak-terms file, so it runs from `make check` on a maintainer's machine, not
in `make test` (CI has no terms file: it prints a skip line). It only reads. A hit prints the needle class and index, never the
matched text."""
import argparse
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "live"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import dance  # noqa: E402
import leak_scan  # noqa: E402
import selftest_live as sl  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else ": " + detail))
    if not ok:
        fails.append(name)


def main():
    terms = leak_scan.terms_path()
    if not os.path.exists(terms):
        print("skip stage guard: no leak-terms file at the default path, so the real needles cannot be built (CI has none)")
        return 0
    ns = argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0, step=False,
                            leak_terms=terms, no_hold_final=True, scenario="dance", codex_alone=False, stage=True)
    d = dance.Dance(ns)
    try:
        if sl.empty_classes(d.needles, want_terms=True):
            print("FAIL the real needles have an empty class: %s" % ", ".join(sl.empty_classes(d.needles, want_terms=True)))
            return 1
        agents = []
        if d.codex_bin:
            agents.append("codex")
        else:
            print("skip stage guard: codex is not on PATH here (its shown function cannot be built)")
        if d.claude_bin:
            agents.append("claude")
        else:
            print("skip stage guard: claude is not on PATH here (its shown function cannot be built)")
        d.stage_shell_script()
        for nm in agents:
            with open(os.path.join(d.root, "stage-fn-%s.txt" % nm)) as fh:
                shown = fh.read()
            hits, src = sl.screen_hit_scan(shown, d.needles)
            where = ", ".join("%s: %s #%d" % (h, src[h][0], src[h][1]) for h in hits if h in src)
            check("stage guard: the text the %s pane prints trips no real needle%s" % (nm, (" (" + where + ")") if hits else ""), not hits)
        # negative control: the guard really sees a needle in this text (the real home path, never a leak term)
        probe = "# typing codex runs this\n  ( cd x && %s/.local/bin/codex \"$@\" )\n" % d.real_home
        check("stage guard: NEGATIVE control, a shown text with the real home path fails the same scan",
              "home" in sl.screen_hits(probe, d.needles))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
