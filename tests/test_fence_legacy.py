#!/usr/bin/env python3
"""Fencing the OLD per-agent stores after a switch to a shared store (shared-memory branch).

Two behaviors, each pinned here:
  1. resume_size_guard refuses an Edit/Write of an old per-agent GLOBAL RESUME.md once the global
     store is shared (the scope case was already fenced).
  2. `boot_budget.py check` (both agents) reports a file written to an old per-agent store (scope
     or global) AFTER the shared store's completed-migration record.

Every case runs under a temp HOME with a config of its own; every written path is asserted to sit
under the sandbox. Nothing here touches the real ~/.claude, ~/.codex or ~/.local/{share,state}."""
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_global_store as tg  # noqa: E402
import test_default_deny as dd  # noqa: E402
from test_global_store import BIN, HOOKS, Box, check, r, w  # noqa: E402

SS = os.path.join(BIN, "shared_store.py")
BB = os.path.join(BIN, "boot_budget.py")
HOOK = os.path.join(HOOKS, "resume_size_guard.py")


def hook(b, tool, path, cwd=None, **extra):
    ti = {"file_path": path}
    ti.update(extra)
    return b.run(HOOK, agent="claude", stdin=json.dumps({"tool_name": tool, "tool_input": ti, "cwd": cwd or b.home}))


def disp(b, path):
    """The ~ form findings print (boot_budget._display)."""
    return "~" + path[len(b.home):] if path.startswith(b.home + os.sep) else path


def age(*paths, secs=3600):
    """Backdate files so a record written now is strictly newer."""
    t = time.time() - secs
    for p in paths:
        os.utime(p, (t, t))


def backdate_record(store, secs=7200):
    """Make the completed-migration record(s) older, so a file written 'now' is a late write."""
    for n in ("MIGRATED-FROM.txt", ".MIGRATED-FROM.v2.txt"):
        if os.path.isfile(os.path.join(store, n)):
            age(os.path.join(store, n), secs=secs)


def late(path, text="x\n"):
    """Write a file now (its mtime is newer than a record backdated by backdate_record)."""
    w(path, text)


def seed_old_resumes(b):
    tg.seed_old(b)
    w(os.path.join(b.old_codex, "RESUME.md"), "# RESUME\n\n- codex line\n")
    for d in (b.old_claude, b.old_codex):
        age(*[os.path.join(d, n) for n in os.listdir(d)], secs=14400)


def test_global_write_fence(tmp):
    b = Box(tmp, "fence", extra="[global]\nshared = true\n")
    seed_old_resumes(b)
    rc, out, err = b.run(SS, "migrate", "--scope", "global")
    check("fixture: global migrates", rc == 0, out + err)
    for label, old in (("claude", b.old_claude), ("codex", b.old_codex)):
        p = os.path.join(old, "RESUME.md")
        rc, out, err = hook(b, "Edit", p, old_string="- %s line" % label, new_string="- %s line\n- added" % label)
        check("hook: an Edit of the old %s global RESUME is refused (exit 2)" % label,
              rc == 2 and "migrated to a shared store" in err and os.path.join(b.shared, "RESUME.md") in err, (rc, err))
        rc, out, err = hook(b, "Write", p, content="# new\n")
        check("hook: a Write of the old %s global RESUME is refused" % label, rc == 2, (rc, err))
    rc, out, err = hook(b, "Edit", os.path.join(b.shared, "RESUME.md"), old_string="- claude line", new_string="- claude line\n- ok")
    check("hook: the shared global RESUME stays writable", rc == 0, (rc, err))
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))
    # not shared -> the old global RESUME is just the store; nothing is fenced
    n = Box(tmp, "fence-off")
    seed_old_resumes(n)
    rc, out, err = hook(n, "Edit", os.path.join(n.old_claude, "RESUME.md"), old_string="- claude line", new_string="- x")
    check("hook: with [global] shared off, the per-agent RESUME is not fenced", rc == 0, (rc, err))


def test_late_write_global(tmp):
    b = Box(tmp, "late-g", extra="[global]\nshared = true\n")
    seed_old_resumes(b)
    rc, out, err = b.run(SS, "migrate", "--scope", "global")
    check("fixture: global migrates", rc == 0, out + err)
    backdate_record(b.shared)
    for agent in ("claude", "codex"):
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("late write (%s): none yet, so no finding" % agent, "newer than" not in out, (rc, out, err))
    late(os.path.join(b.old_claude, "stray.md"), "---\nname: stray\n---\nstray\n")
    late(os.path.join(b.old_codex, "RESUME.md"), "# RESUME\n\n- codex later\n")
    w(os.path.join(b.old_claude, ".reflect.lock"), "")          # dot entries and writer locks are not memory
    w(os.path.join(b.old_claude, "tabs.md.lock"), "")
    for p in (".reflect.lock", "tabs.md.lock"):
        late(os.path.join(b.old_claude, p), "")
    for agent in ("claude", "codex"):
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("late write (%s): finding, exit 1, names both files" % agent,
              rc == 1 and "stray.md" in out and "RESUME.md" in out and "newer than" in out, (rc, out, err))
        check("late write (%s): dot entries and .md.lock files are not named" % agent,
              ".reflect.lock" not in out and "tabs.md.lock" not in out, out)
        check("late write (%s): says how to fold them in and then move them out of the old store" % agent,
              "by hand" in out and "move" in out, out)
        check("late write (%s): the line leads with a prefix nightly_check counts" % agent,
              any(ln.startswith("GLOBAL STORE") for ln in out.splitlines()), out)
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))
    # many files: the list is capped, the count is not
    for i in range(8):
        late(os.path.join(b.old_claude, "extra%d.md" % i))
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("late write: the file list is capped with a count", rc == 1 and "(+" in out and out.count("extra") < 8, out)


def test_late_write_scope(tmp):
    b = dd.project_box(tmp, "late-s")
    age(*[os.path.join(d, n) for d in (b.pold_claude, b.pold_codex) for n in os.listdir(d)], secs=14400)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("fixture: scope migrates", rc == 0, out + err)
    backdate_record(b.pshared)
    for agent in ("claude", "codex"):
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("scope late write (%s): none yet, so no finding" % agent, "newer than" not in out, (rc, out, err))
    late(os.path.join(b.pold_claude, "stray.md"), "---\nname: stray\n---\nstray\n")
    for agent in ("claude", "codex"):
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("scope late write (%s): finding names the scope and the file" % agent,
              "newer than" in out and "pilot" in out and "stray.md" in out, (rc, out, err))
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    cmd = [ln for ln in out.splitlines() if "include-existing" in ln]
    check("scope late write: the finding names `migrate --include-existing`", bool(cmd), out)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--include-existing")
    check("fixture: the named command runs", rc == 0, out + err)
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("scope late write: after the named fold-in the finding is gone", "newer than" not in out, (rc, out, err))
    check("... and the stray file landed in the shared store", os.path.isfile(os.path.join(b.pshared, "stray.md")))
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


def test_nightly_counts():
    import nightly_check
    text = "SHARED STORE a: x\nGLOBAL STORE: y\nFILE z\n"
    check("nightly_check counts the shared-store finding lines (not a crash, not zero)",
          nightly_check.count_findings("boot_budget", text) == 3, nightly_check.count_findings("boot_budget", text))


def main():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-fence-legacy-"))
    real_home = os.environ.get("HOME")
    try:
        test_nightly_counts()
        for fn in (test_global_write_fence, test_late_write_global, test_late_write_scope):
            fn(tmp)
    finally:
        if real_home is not None:
            os.environ["HOME"] = real_home
        shutil.rmtree(tmp, ignore_errors=True)
    print("%d failed" % len(tg.FAILS) if tg.FAILS else "all ok")
    return 1 if tg.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
