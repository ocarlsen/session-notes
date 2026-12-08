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
import notes_config  # noqa: E402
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
    for agent in notes_config.AGENTS:
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("late write (%s): none yet, so no finding" % agent, "newer than" not in out, (rc, out, err))
    late(os.path.join(b.old_claude, "stray.md"), "---\nname: stray\n---\nstray\n")
    late(os.path.join(b.old_codex, "RESUME.md"), "# RESUME\n\n- codex later\n")
    w(os.path.join(b.old_claude, ".reflect.lock"), "")          # dot entries and writer locks are not memory
    w(os.path.join(b.old_claude, "tabs.md.lock"), "")
    for p in (".reflect.lock", "tabs.md.lock"):
        late(os.path.join(b.old_claude, p), "")
    for agent in notes_config.AGENTS:
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("late write (%s): finding, exit 1, names both files" % agent,
              rc == 1 and "stray.md" in out and "RESUME.md" in out and "newer than" in out, (rc, out, err))
        check("late write (%s): dot entries and .md.lock files are not named" % agent,
              ".reflect.lock" not in out and "tabs.md.lock" not in out, out)
        check("late write (%s): names the pasteable fold-late command for the global store" % agent,
              "shared_store.py" in out and "fold-late --scope global" in out, out)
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
    for agent in notes_config.AGENTS:
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("scope late write (%s): none yet, so no finding" % agent, "newer than" not in out, (rc, out, err))
    late(os.path.join(b.pold_claude, "stray.md"), "---\nname: stray\n---\nstray\n")
    for agent in notes_config.AGENTS:
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("scope late write (%s): finding names the scope and the file" % agent,
              "newer than" in out and "pilot" in out and "stray.md" in out, (rc, out, err))
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("scope late write: the finding names the fold-late command", "fold-late --scope pilot" in out, out)
    rc, out, err = b.run(SS, "fold-late", "--scope", "pilot")
    check("fold-late: runs", rc == 0, out + err)
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("scope late write: after fold-late the finding is gone", "newer than" not in out, (rc, out, err))
    check("... the stray file landed in the shared store", os.path.isfile(os.path.join(b.pshared, "stray.md")))
    check("... and the old copy moved into a dot folder of the old store",
          not os.path.exists(os.path.join(b.pold_claude, "stray.md"))
          and any(os.path.isfile(os.path.join(c, f)) for c, _d, fs in os.walk(os.path.join(b.pold_claude, ".folded")) for f in fs))
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


def test_fold_late_hard_cases(tmp):
    """The cases a store in use hits: the shared copy was edited since the migration, a late line in
    an old index, an identical late copy, a late directory / non-.md entry."""
    for kind in ("scope", "global"):
        if kind == "scope":
            b = dd.project_box(tmp, "fl-s")
            olds, shared, name = (b.pold_claude, b.pold_codex), b.pshared, "pilot"
        else:
            b = Box(tmp, "fl-g", extra="[global]\nshared = true\n")
            seed_old_resumes(b)
            olds, shared, name = (b.old_claude, b.old_codex), b.shared, "global"
        for d in olds:
            os.makedirs(d, exist_ok=True)
            age(*[os.path.join(d, n) for n in os.listdir(d)], secs=14400)
        rc, out, err = b.run(SS, "migrate", "--scope", name)
        check("%s: fixture migrates" % kind, rc == 0, out + err)
        backdate_record(shared)
        # the shared RESUME is in use: a reflect appended to it since the migration
        with open(os.path.join(shared, "RESUME.md"), "a") as fh:
            fh.write("- written by a reflect since the switch\n")
        live = r(os.path.join(shared, "RESUME.md"))
        late(os.path.join(olds[0], "RESUME.md"), r(os.path.join(olds[0], "RESUME.md")) + "- late line in the old RESUME\n")
        late(os.path.join(olds[0], "stray.md"), "---\nname: stray\n---\nstray\n")
        late(os.path.join(olds[1], "same.md"), "same\n")
        w(os.path.join(shared, "same.md"), "same\n")          # identical to a copy already shared
        late(os.path.join(olds[1], "notes.txt"), "not memory\n")
        os.makedirs(os.path.join(olds[0], "archive"))
        rc, out, err = b.run(BB, "--agent", "codex", "check")
        check("%s: a late directory or non-.md entry is not memory and is not named" % kind,
              "notes.txt" not in out and "archive" not in out and "fold-late" in out, out)
        rc, out, err = b.run(SS, "fold-late", "--scope", name)
        check("%s: fold-late with a differing shared RESUME exits 1 and shows a diff" % kind,
              rc == 1 and "RESUME.md" in out and "late line in the old RESUME" in out and "--done RESUME.md" in out, (rc, out, err))
        check("%s: the live shared RESUME is untouched (byte for byte)" % kind, r(os.path.join(shared, "RESUME.md")) == live)
        check("%s: the new file was folded in, the identical one dropped, the differing one kept in the old store" % kind,
              os.path.isfile(os.path.join(shared, "stray.md")) and not os.path.exists(os.path.join(olds[0], "stray.md"))
              and not os.path.exists(os.path.join(olds[1], "same.md"))
              and os.path.isfile(os.path.join(olds[0], "RESUME.md")), (out, err))
        rc, out, err = b.run(BB, "--agent", "claude", "check")
        check("%s: the finding now names only RESUME.md" % kind, "RESUME.md" in out and "stray.md" not in out, out)
        rc, out, err = b.run(SS, "fold-late", "--scope", name, "--done", "RESUME.md")
        check("%s: --done after merging by hand folds the last one" % kind, rc == 0, (rc, out, err))
        check("%s: --done still leaves the live shared RESUME untouched" % kind, r(os.path.join(shared, "RESUME.md")) == live)
        for agent in notes_config.AGENTS:
            rc, out, err = b.run(BB, "--agent", agent, "check")
            check("%s: %s check shows no late-write finding after the folds" % (kind, agent), "newer than" not in out, out)
        # a late line in the old MEMORY.md (native auto memory with the settings line missing)
        mem = os.path.join(olds[0], "MEMORY.md")
        if os.path.isfile(mem):
            late(mem, r(mem) + "- [New](new.md) - saved to the old store\n")
            late(os.path.join(olds[0], "new.md"), "new\n")
            rc, out, err = b.run(SS, "fold-late", "--scope", name)
            check("%s: a late MEMORY.md line is shown as a diff and never overwrites" % kind,
                  rc == 1 and "saved to the old store" in out and "saved to the old store" not in r(os.path.join(shared, "MEMORY.md"))
                  and os.path.isfile(os.path.join(shared, "new.md")), (rc, out, err))
        check("%s: everything written sits under the sandbox" % kind, b.under(tg.snap(b.home).keys()))


def test_fence_edges(tmp):
    # (a) a legacy RESUME that is a symlink to the shared RESUME must not fence the shared file
    b = Box(tmp, "edge-a", extra="[global]\nshared = true\n")
    seed_old_resumes(b)
    rc, out, err = b.run(SS, "migrate", "--scope", "global")
    os.unlink(os.path.join(b.old_codex, "RESUME.md"))
    os.symlink(os.path.join(b.shared, "RESUME.md"), os.path.join(b.old_codex, "RESUME.md"))
    backdate_record(b.shared)
    rc, out, err = hook(b, "Edit", os.path.join(b.shared, "RESUME.md"), old_string="- claude line", new_string="- claude line\n- ok")
    check("fence: a legacy symlink to the shared RESUME does not fence the shared RESUME", rc == 0, (rc, err))
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("fence: ... and is not reported as a late write", "newer than" not in out, out)
    # (b) flag on, not migrated: the refusal must not say "migrated"
    u = Box(tmp, "edge-b", extra="[global]\nshared = true\n")
    seed_old_resumes(u)
    rc, out, err = hook(u, "Edit", os.path.join(u.old_claude, "RESUME.md"), old_string="- claude line", new_string="- x")
    check("fence: unmigrated global store: refused with the migrate wording, not 'migrated'",
          rc == 2 and "not migrated yet" in err and "no longer read" not in err and "migrate --scope global" in err, (rc, err))
    # (c) an unreadable old store is a finding, not a traceback
    c = Box(tmp, "edge-c", extra="[global]\nshared = true\n")
    seed_old_resumes(c)
    rc, out, err = c.run(SS, "migrate", "--scope", "global")
    backdate_record(c.shared)
    os.chmod(c.old_codex, 0)
    try:
        try:
            os.listdir(c.old_codex)
            hidden = False    # mode 0 does not hide a folder from root (CI runs in a root container)
        except OSError:
            hidden = True
        if not hidden:
            print("skipped: the unreadable old store case (this user can still read a mode-0 folder)")
        for agent in (notes_config.AGENTS if hidden else ()):
            rc, out, err = c.run(BB, "--agent", agent, "check")
            check("late write (%s): an unreadable old store is a finding, not a traceback" % agent,
                  rc == 1 and "Traceback" not in out + err and "cannot read" in out, (rc, out, err))
    finally:
        os.chmod(c.old_codex, 0o755)

    # (d) an old per-agent store FOLDER that is a symlink to the shared store is the live store
    #     itself: nothing in it is a late write, and fold-late must never move the shared files
    import shared_store
    for kind in ("scope", "global"):
        for agent in notes_config.AGENTS:
            tag = "%s-%s" % (kind, agent)
            if kind == "scope":
                d = dd.project_box(tmp, "edge-d-" + tag)
                name, shared = "pilot", d.pshared
                age(*[os.path.join(x, n) for x in (d.pold_claude, d.pold_codex) for n in os.listdir(x)], secs=14400)
            else:
                d = Box(tmp, "edge-d-" + tag, extra="[global]\nshared = true\n")
                seed_old_resumes(d)
                name, shared = "global", d.shared
            rc, out, err = d.run(SS, "migrate", "--scope", name)
            check("symlinked old folder (%s): fixture migrates" % tag, rc == 0, out + err)
            backdate_record(shared)
            os.environ["SESSION_NOTES_CONFIG"] = d.cfg
            cfg = notes_config.load()
            old = shared_store.legacy_stores(cfg, shared_store.find_scope(cfg, name))[agent]
            shutil.rmtree(old)
            os.symlink(shared, old)
            late(os.path.join(shared, "RESUME.md"), "# RESUME\n\n- written since the switch\n")
            late(os.path.join(shared, "topic-since.md"), "---\nname: topic-since\n---\nnew\n")
            before = tg.snap(shared)
            contents = {k: r(k) for k in before if not os.path.islink(k)}
            for ck in notes_config.AGENTS:
                rc, out, err = d.run(BB, "--agent", ck, "check")
                check("symlinked old folder (%s): %s check has no late-write finding" % (tag, ck),
                      "newer than" not in out and "Traceback" not in out + err, (rc, out, err))
            rc, out, err = d.run(SS, "fold-late", "--scope", name)
            check("symlinked old folder (%s): fold-late exits 0 and folds nothing" % tag,
                  rc == 0 and "nothing to fold" in out, (rc, out, err))
            check("symlinked old folder (%s): the shared store is byte-identical, no .folded/" % tag,
                  tg.snap(shared) == before and not os.path.exists(os.path.join(shared, ".folded"))
                  and all(r(k) == v for k, v in contents.items()), (before, tg.snap(shared)))
            check("symlinked old folder (%s): everything written sits under the sandbox" % tag,
                  d.under(tg.snap(d.home).keys()))
    # (e) defense in depth: fold-late refuses (exit 2, nothing moved) if a path it would move sits
    #     inside the shared store, even when late_writes reports one
    e = Box(tmp, "edge-e", extra="[global]\nshared = true\n")
    seed_old_resumes(e)
    rc, out, err = e.run(SS, "migrate", "--scope", "global")
    backdate_record(e.shared)
    late(os.path.join(e.shared, "inside.md"), "---\nname: inside\n---\nx\n")
    os.environ["SESSION_NOTES_CONFIG"] = e.cfg
    before = tg.snap(e.shared)
    real = shared_store.late_writes
    shared_store.late_writes = lambda cfg, scope, over=None: (0.0, [os.path.join(e.shared, "inside.md")], [])
    try:
        import argparse
        import contextlib
        import io
        eo, ee = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(eo), contextlib.redirect_stderr(ee):
            rc = shared_store.cmd_fold_late(argparse.Namespace(scope="global", done=[]))
    finally:
        shared_store.late_writes = real
    check("fold-late: a path inside the shared store is refused with exit 2 and a plain message",
          rc == 2 and "refusing to fold" in ee.getvalue() and "nothing was moved" in ee.getvalue(), (rc, eo.getvalue(), ee.getvalue()))
    check("fold-late: ... and nothing moved, no .folded/",
          tg.snap(e.shared) == before and not os.path.exists(os.path.join(e.shared, ".folded")))


def _case_insensitive(tmp):
    """True when the sandbox filesystem folds case (a file is reachable by its case-swapped name)."""
    probe = os.path.join(tmp, "CaseProbe.tmp")
    open(probe, "w").close()
    try:
        return os.path.exists(os.path.join(tmp, "caseprobe.TMP"))
    finally:
        os.unlink(probe)


def _spellings(shared, tmp):
    """Other spellings of the shared store folder: last component case-swapped (case-insensitive
    volumes only) and the /System/Volumes/Data firmlink form (when that path exists)."""
    out = []
    head, tail = os.path.split(shared.rstrip(os.sep))
    if _case_insensitive(tmp):
        out.append(("case", os.path.join(head, tail.swapcase())))
    else:
        print("skipped: the case-variant spelling (case-sensitive sandbox filesystem)")
    # the shared folder (and some parents) may not exist yet, before migrate: resolve the nearest
    # existing ancestor and keep the rest of the path as is
    anc, rest = os.path.abspath(shared), []
    while not os.path.exists(anc) and os.path.dirname(anc) != anc:
        anc, rest = os.path.dirname(anc), [os.path.basename(anc)] + rest
    real_anc = os.path.realpath(anc)
    fl = os.path.join("/System/Volumes/Data" + real_anc, *rest)
    if os.path.isdir("/System/Volumes/Data" + real_anc) and os.path.samefile("/System/Volumes/Data" + real_anc, real_anc) \
            and (not os.path.exists(shared) or os.path.samefile(fl, shared)):
        out.append(("firmlink", fl))
    else:
        print("skipped: the /System/Volumes/Data spelling (path absent)")
    return out


def test_fence_identity(tmp):
    """An old folder linking to the shared store by a DIFFERENT SPELLING is still the live store."""
    import argparse
    import contextlib
    import io
    import shared_store
    ran = 0
    for kind in ("scope", "global"):
        for agent in notes_config.AGENTS:
            tag0 = "%s-%s" % (kind, agent)
            if kind == "scope":
                probe = dd.project_box(tmp, "edge-id-probe-" + tag0)
                shared0 = probe.pshared
            else:
                probe = Box(tmp, "edge-id-probe-" + tag0, extra="[global]\nshared = true\n")
                shared0 = probe.shared
            for sp_name, _ in _spellings(shared0, tmp):
                tag = "%s-%s" % (tag0, sp_name)
                if kind == "scope":
                    d = dd.project_box(tmp, "edge-id-" + tag)
                    name, shared = "pilot", d.pshared
                    age(*[os.path.join(x, n) for x in (d.pold_claude, d.pold_codex) for n in os.listdir(x)], secs=14400)
                else:
                    d = Box(tmp, "edge-id-" + tag, extra="[global]\nshared = true\n")
                    seed_old_resumes(d)
                    name, shared = "global", d.shared
                variant = dict(_spellings(shared, tmp))[sp_name]
                rc, out, err = d.run(SS, "migrate", "--scope", name)
                check("spelled old folder (%s): fixture migrates" % tag, rc == 0, out + err)
                backdate_record(shared)
                os.environ["SESSION_NOTES_CONFIG"] = d.cfg
                cfg = notes_config.load()
                scope = shared_store.find_scope(cfg, name)
                old = shared_store.legacy_stores(cfg, scope)[agent]
                shutil.rmtree(old)
                os.symlink(variant, old)
                late(os.path.join(shared, "RESUME.md"), "# RESUME\n\n- written since the switch\n")
                late(os.path.join(shared, "topic-since.md"), "---\nname: topic-since\n---\nnew\n")
                before = tg.snap(shared)
                contents = {k: r(k) for k in before if not os.path.islink(k)}
                for ck in notes_config.AGENTS:
                    rc, out, err = d.run(BB, "--agent", ck, "check")
                    check("spelled old folder (%s): %s check has no late-write finding" % (tag, ck),
                          "newer than" not in out and "Traceback" not in out + err, (rc, out, err))
                rc, out, err = d.run(SS, "fold-late", "--scope", name)
                check("spelled old folder (%s): fold-late folds nothing" % tag,
                      rc in (0, 2) and "folded " not in out, (rc, out, err))
                check("spelled old folder (%s): shared store byte-identical, no .folded/" % tag,
                      tg.snap(shared) == before and not os.path.exists(os.path.join(shared, ".folded"))
                      and all(r(k) == v for k, v in contents.items()), (before, tg.snap(shared)))
                check("spelled old folder (%s): everything written sits under the sandbox" % tag,
                      d.under(tg.snap(d.home).keys()))
                # backstop (b) alone: late_writes is stubbed to hand fold-late the shared files by a
                # spelling that does not string-match the shared store path
                real = shared_store.late_writes
                bogus = [os.path.join(variant, "RESUME.md"), os.path.join(variant, "topic-since.md")]
                shared_store.late_writes = lambda cfg, scope, over=None: (0.0, bogus, [])
                try:
                    eo, ee = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(eo), contextlib.redirect_stderr(ee):
                        rc = shared_store.cmd_fold_late(argparse.Namespace(scope=name, done=[]))
                finally:
                    shared_store.late_writes = real
                check("fold-late backstop (%s): refuses with exit 2, nothing moved" % tag,
                      rc == 2 and "refusing to fold" in ee.getvalue() and "nothing was moved" in ee.getvalue(),
                      (rc, eo.getvalue(), ee.getvalue()))
                check("fold-late backstop (%s): shared store unchanged, no .folded/" % tag,
                      tg.snap(shared) == before and not os.path.exists(os.path.join(shared, ".folded")))
                ran += 1
    print("identity spellings exercised: %d" % ran)


def test_fence_hardlink_backstop(tmp):
    """fold-late never moves a file that IS a shared file (same inode), reached by a path that does
    not string-match the shared store. A hard link works on every filesystem, so this runs on CI
    where the case and firmlink spellings above are skipped."""
    import argparse
    import contextlib
    import io
    import shared_store
    for kind in ("scope", "global"):
        tag = "hardlink-" + kind
        if kind == "scope":
            d = dd.project_box(tmp, "edge-" + tag)
            name, shared = "pilot", d.pshared
            age(*[os.path.join(x, n) for x in (d.pold_claude, d.pold_codex) for n in os.listdir(x)], secs=14400)
        else:
            d = Box(tmp, "edge-" + tag, extra="[global]\nshared = true\n")
            seed_old_resumes(d)
            name, shared = "global", d.shared
        rc, out, err = d.run(SS, "migrate", "--scope", name)
        check("hard link (%s): fixture migrates" % kind, rc == 0, out + err)
        backdate_record(shared)
        late(os.path.join(shared, "RESUME.md"), "# RESUME\n\n- written since the switch\n")
        elsewhere = os.path.join(tmp, "edge-%s-elsewhere" % tag)
        os.makedirs(elsewhere)
        link = os.path.join(elsewhere, "RESUME.md")
        os.link(os.path.join(shared, "RESUME.md"), link)
        os.environ["SESSION_NOTES_CONFIG"] = d.cfg
        before = tg.snap(shared)
        contents = {k: r(k) for k in before if not os.path.islink(k)}
        real = shared_store.late_writes
        shared_store.late_writes = lambda cfg, scope, over=None: (0.0, [link], [])
        try:
            eo, ee = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(eo), contextlib.redirect_stderr(ee):
                rc = shared_store.cmd_fold_late(argparse.Namespace(scope=name, done=[]))
        finally:
            shared_store.late_writes = real
        check("hard link (%s): fold-late refuses a file that is the shared file, exit 2" % kind,
              rc == 2 and "refusing to fold" in ee.getvalue() and "nothing was moved" in ee.getvalue(),
              (rc, eo.getvalue(), ee.getvalue()))
        check("hard link (%s): the link is not moved, shared store byte-identical, no .folded/" % kind,
              os.path.isfile(link) and tg.snap(shared) == before
              and all(r(k) == v for k, v in contents.items())
              and not os.path.exists(os.path.join(shared, ".folded"))
              and not os.path.exists(os.path.join(elsewhere, ".folded")), (before, tg.snap(shared)))
        check("hard link (%s): everything written sits under the sandbox" % kind,
              d.under(tg.snap(d.home).keys()))


def test_fold_late_nits(tmp):
    """Follow-ups to the fold-late review rounds: a hard link of a shared file is not a late write, an
    unmatched --done is named, a copied-in file says it needs an index line, a late folder and an
    OSError are PENDING lines (no traceback), and a same-second rerun never replaces a folded copy."""
    import argparse
    import contextlib
    import io
    import shared_store
    b = dd.project_box(tmp, "fl-nits")
    age(*[os.path.join(d, n) for d in (b.pold_claude, b.pold_codex) for n in os.listdir(d)], secs=14400)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("fold nits: fixture migrates", rc == 0, out + err)
    backdate_record(b.pshared)
    # a hard link of the live shared RESUME sits in the old Claude store, beside one genuine late file
    os.unlink(os.path.join(b.pold_claude, "RESUME.md"))
    late(os.path.join(b.pshared, "RESUME.md"), "# RESUME\n\n- written since the switch\n")
    os.link(os.path.join(b.pshared, "RESUME.md"), os.path.join(b.pold_claude, "RESUME.md"))
    late(os.path.join(b.pold_claude, "genuine.md"), "---\nname: genuine\n---\ngenuine\n")
    os.makedirs(os.path.join(b.pold_codex, "dir.md"))
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("hard link: the shared file's link is not named as a late write, the genuine file is",
          "genuine.md" in out and "RESUME.md" not in out.split("fold-late")[0], out)
    rc, out, err = b.run(SS, "fold-late", "--scope", "pilot", "--done", "nope.md")
    check("hard link: fold-late folds the genuine file instead of refusing the whole fold",
          "refusing to fold" not in err and os.path.isfile(os.path.join(b.pshared, "genuine.md")), (rc, out, err))
    check("--done naming no late file is said, not ignored silently", "--done nope.md matches no late file" in out, out)
    check("a copied-in file is told it needs an index line", "genuine.md copied in without an index line" in out, out)
    check("a late folder named like a memory file is a PENDING line saying to move it out",
          "PENDING" in out and "dir.md" in out and "move it out of the old store by hand" in out and rc == 1, (rc, out))
    check("the hard link itself is untouched", os.path.isfile(os.path.join(b.pold_claude, "RESUME.md")))
    shutil.rmtree(os.path.join(b.pold_codex, "dir.md"))
    # same-second reruns: the second folded copy of one name must not replace the first
    saved_cfg = os.environ.get("SESSION_NOTES_CONFIG")
    os.environ["SESSION_NOTES_CONFIG"] = b.cfg
    saved_home, os.environ["HOME"] = os.environ.get("HOME"), b.home
    real_strftime = shared_store.time.strftime
    shared_store.time.strftime = lambda *a: "20260101-000000"
    try:
        folded_lines = []
        for text in ("one\n", "two\n"):
            late(os.path.join(b.pold_claude, "again.md"), text)
            w(os.path.join(b.pshared, "again.md"), text)       # identical to the shared copy: just folded
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                shared_store.cmd_fold_late(argparse.Namespace(scope="pilot", done=[]))
            folded_lines += [ln for ln in buf.getvalue().splitlines() if ln.startswith("folded again.md")]
    finally:
        shared_store.time.strftime = real_strftime
        if saved_home is not None:
            os.environ["HOME"] = saved_home
        if saved_cfg is None:
            os.environ.pop("SESSION_NOTES_CONFIG", None)
        else:
            os.environ["SESSION_NOTES_CONFIG"] = saved_cfg
    keep = os.path.join(b.pold_claude, ".folded", "20260101-000000")
    got = sorted(os.listdir(keep)) if os.path.isdir(keep) else []
    check("fold-late names the suffixed file it moved to, not just the folder",
          len(folded_lines) == 2 and folded_lines[0].endswith(os.path.join(keep, "again.md"))
          and folded_lines[1].endswith(os.path.join(keep, "again.md.2")), folded_lines)
    check("a same-second rerun keeps both folded copies", got == ["again.md", "again.md.2"]
          and {r(os.path.join(keep, n)) for n in got} == {"one\n", "two\n"}, got)
    # an OSError while moving is a PENDING line, not a traceback (skipped where mode bits do not bind: root)
    late(os.path.join(b.pold_codex, "locked.md"), "---\nname: locked\n---\nlocked\n")
    os.chmod(b.pold_codex, 0o555)
    try:
        if os.access(b.pold_codex, os.W_OK):
            print("skipped: the unwritable old store case (this user bypasses mode bits)")
        else:
            rc, out, err = b.run(SS, "fold-late", "--scope", "pilot")
            check("an unwritable old store: PENDING line and exit 1, not a traceback",
                  rc == 1 and "Traceback" not in err and "PENDING" in out and "locked.md" in out, (rc, out, err))
    finally:
        os.chmod(b.pold_codex, 0o755)
    check("fold nits: everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


def test_dest_problem_warning(tmp):
    """A non-UTF-8 extra .md in the shared store is named as a WARNING on the already-migrated path,
    not ignored silently."""
    b = dd.project_box(tmp, "fl-warn")
    age(*[os.path.join(d, n) for d in (b.pold_claude, b.pold_codex) for n in os.listdir(d)], secs=14400)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("dest warning: fixture migrates", rc == 0, out + err)
    with open(os.path.join(b.pshared, "bad.md"), "wb") as fh:
        fh.write(b"\xff\xfe not utf-8\n")
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("dest warning: a non-UTF-8 file in the shared store is named on stderr",
          rc == 0 and "WARNING" in err and "bad.md" in err and "Traceback" not in err, (rc, out, err))
    check("dest warning: everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


def test_old_store_path(tmp):
    """A tool, skill or boot file that still NAMES a migrated store's old path is a finding (both
    agents for tools and skills, Claude for its boot set); history dirs, unmigrated scopes and the
    shared path are not."""
    b = dd.project_box(tmp, "oldpath")
    other = dd.project_box(tmp, "oldpath-unmig", scope="later")
    # a sibling scope whose root extends pilot's (slug pilot -> pilot-site), NOT opted in: its tool
    # names its own live Codex store, which starts with pilot's Codex store path
    site = os.path.join(b.home, "pilot-site")
    os.makedirs(site)
    with open(b.cfg, "a") as fh:
        fh.write('\n[[scopes]]\nname = "site"\nroot = "%s"\n' % site)
    site_codex = os.path.join(b.codex, "session-notes", "projects", notes_config.encode_project_dir(site))
    check("fixture: the sibling's Codex store path starts with pilot's",
          site_codex.startswith(b.pold_codex) and site_codex != b.pold_codex, (site_codex, b.pold_codex))
    w(os.path.join(site, "bin", "t.py"), "STORE = '%s/RESUME.md'\nOLD = '%s-old'\n" % (site_codex, b.pold_codex))
    tool = os.path.join(b.project, "bin", "tool.py")
    w(tool, "RESUME = '%s/RESUME.md'\n" % b.pold_claude.replace(b.home, "~", 1))
    for agent in notes_config.AGENTS:
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("old store path (%s): no finding before the scope migrates" % agent,
              "still name the old store" not in out, (rc, out, err))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("fixture: scope migrates", rc == 0, out + err)
    for agent in notes_config.AGENTS:
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("old store path (%s): a tool naming the old Claude store (~ spelling) is a finding" % agent,
              rc == 1 and "still name the old store" in out and "SHARED STORE pilot" in out
              and disp(b, tool) + ":1" in out and disp(b, b.pshared) in out, (rc, out, err))
        check("old store path (%s): a sibling scope whose slug extends the migrated one is not flagged" % agent,
              "t.py" not in out, (rc, out, err))
    w(tool, "RESUME = '%s/RESUME.md'\n" % b.pold_claude.replace(b.home, "$HOME", 1))
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("old store path: the $HOME/ spelling is a finding", disp(b, tool) + ":1" in out, (rc, out, err))
    os.remove(tool)
    skill = os.path.join(b.claude, "skills", "x", "SKILL.md")
    w(skill, "Read %s/RESUME.md first.\n" % b.pold_codex)
    rc, out, err = b.run(BB, "--agent", "codex", "check")
    check("old store path: a skill naming the old Codex store (absolute spelling) is a finding",
          "still name the old store" in out and disp(b, skill) + ":1" in out, (rc, out, err))
    os.remove(skill)
    w(os.path.join(b.project, "CLAUDE.md"), "# pilot\n@%s/RESUME.md\n" % b.pold_claude)
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("old store path: a boot file naming the old store is a finding in Claude's check",
          "still name the old store" in out and "CLAUDE.md:2" in out, (rc, out, err))
    rc, out, err = b.run(BB, "--agent", "codex", "check")
    check("old store path: Codex's check does not scan Claude's boot set",
          "still name the old store" not in out, (rc, out, err))
    w(os.path.join(b.project, "CLAUDE.md"), "# pilot\n@%s/RESUME.md\n" % b.pshared)
    w(os.path.join(b.project, "bin", ".folded", "old.py"), "p = '%s'\n" % b.pold_claude)
    w(os.path.join(b.project, "bin", "ok.py"), "p = '%s'\n" % b.pshared)
    with open(os.path.join(b.project, "bin", "blob.bin"), "wb") as fh:
        fh.write(b"\xff\xfe" + b.pold_claude.encode() + b"\x00")
    w(os.path.join(other.project, "bin", "later.py"), "p = '%s'\n" % other.pold_claude)
    for agent in notes_config.AGENTS:
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("old store path (%s): .folded history, the shared path and a binary file "
              "are silent" % agent, "still name the old store" not in out, (rc, out, err))
    rc, out, err = other.run(BB, "--agent", "claude", "check")
    check("old store path: an UNMIGRATED scope's old path is not a finding (it is still the live store)",
          "still name the old store" not in out, (rc, out, err))
    # round-2 nits: a sentence-final full stop matches, a .bak suffix does not; `state` folders and
    # files over the cap are skipped; a scope root with glob metacharacters is still scanned; more
    # than 5 hits print a (+N more) count
    probe = os.path.join(b.project, "bin", "probe.md")
    w(probe, "Read the notes in %s.\n" % b.pold_claude)
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("old store path: a path ending a sentence is a finding", disp(b, probe) + ":1" in out, (rc, out, err))
    w(probe, "copy at %s.bak\n" % b.pold_claude)
    w(os.path.join(b.project, "bin", "state", "seen.txt"), "%s\n" % b.pold_claude)
    with open(os.path.join(b.project, "bin", "huge.txt"), "w") as fh:
        fh.write("%s\n" % b.pold_claude + "x" * 2_000_001)
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("old store path: a .bak suffix, a state folder and a file over 2 MB are silent",
          "still name the old store" not in out, (rc, out, err))
    os.remove(os.path.join(b.project, "bin", "huge.txt"))
    odd = os.path.join(b.home, "odd[1]")
    with open(b.cfg, "a") as fh:
        fh.write('\n[[scopes]]\nname = "odd"\nroot = "%s"\n' % odd)
    many = os.path.join(odd, "bin", "many.py")
    w(many, "".join("p%d = '%s'\n" % (i, b.pold_claude) for i in range(7)))
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("old store path: a scope root with glob metacharacters is scanned, and 7 hits print 5 plus (+2 more)",
          disp(b, many) + ":1" in out and "7 line(s)" in out and "(+2 more)" in out, (rc, out, err))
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
        for fn in (test_global_write_fence, test_late_write_global, test_late_write_scope,
                   test_fold_late_hard_cases, test_fence_edges, test_fence_identity,
                   test_fence_hardlink_backstop, test_fold_late_nits, test_dest_problem_warning,
                   test_old_store_path):
            fn(tmp)
    finally:
        if real_home is not None:
            os.environ["HOME"] = real_home
        shutil.rmtree(tmp, ignore_errors=True)
    print("%d failed" % len(tg.FAILS) if tg.FAILS else "all ok")
    return 1 if tg.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
