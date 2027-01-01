#!/usr/bin/env python3
"""bin/state_home.py and the state home layout, end to end in a temp HOME.

Fixtures: today's layout (an explicit state_dir of ~/.claude/state whose session-bus and bcast.jsonl
are links into ~/.claude/hooks/state, private Claude-only files beside them, a Codex state dir,
the live-context file at the root of the state home) and a fresh machine. Covers the migration (an
allowlist, links resolved, nothing left resolving under an agent home, no compatibility links, a
second run is a no-op), the refusals (held bus_nudge lock, live reflect lock, working pane: nonzero
exit, tree byte-identical), --dry-run, the Codex writable_roots rewrite, and the Codex save path
(codex_save.py stage + commit use codex/reflect.lock and still match the approval rule install.sh
writes).

Everything runs under a temp HOME with a stubbed launchctl first on PATH. $SN_ROOT (default: this
checkout) selects the tree under test, so the same file can be run against an older tree to see it
fail. Nothing here touches the real home, the real launchctl or a real tmux server.

    python3 tests/test_state_home.py
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.environ.get("SN_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def check(name, ok, detail=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  " + str(detail)[-400:]))
    if not ok:
        FAILS.append(name)


def write(path, text="x\n", mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    if mtime:
        os.utime(path, (mtime, mtime))


def digest(root):
    """A digest of every path under root: names, link targets, file bytes and modes."""
    h = hashlib.sha256()
    for dp, dn, fn in os.walk(root):
        dn.sort()
        for name in sorted(dn + fn):
            p = os.path.join(dp, name)
            h.update(os.path.relpath(p, root).encode())
            if os.path.islink(p):
                h.update(b"L" + os.readlink(p).encode())
            elif os.path.isfile(p):
                with open(p, "rb") as fh:
                    h.update(fh.read())
            h.update(b"%o" % os.lstat(p).st_mode)
    return h.hexdigest()


def tree(root):
    out = set()
    for dp, dn, fn in os.walk(root):
        for name in dn + fn:
            out.add(os.path.relpath(os.path.join(dp, name), root))
    return out


class Box:
    """One temp machine: HOME, a config file, a stubbed launchctl, the repo under test."""

    def __init__(self, tmp, name):
        self.root = os.path.join(tmp, name)
        self.home = os.path.join(self.root, "home")
        self.stubs = os.path.join(self.root, "stubs")
        self.calls = os.path.join(self.root, "launchctl-calls.txt")
        self.cfg = os.path.join(self.root, "config.toml")
        for d in (self.home, self.stubs):
            os.makedirs(d)
        with open(os.path.join(self.stubs, "launchctl"), "w") as fh:
            fh.write('#!/bin/sh\necho "$@" >> "%s"\ncase "$1" in print) exit ${LC_PRINT_RC:-0};;'
                     ' bootout) exit ${LC_BOOTOUT_RC:-0};; bootstrap) exit ${LC_BOOTSTRAP_RC:-0};; esac\nexit 0\n'
                     % self.calls)
        os.chmod(os.path.join(self.stubs, "launchctl"), 0o755)
        py = os.path.dirname(shutil.which("python3") or "/usr/bin/python3")
        self.env = {"HOME": self.home, "PATH": os.pathsep.join([self.stubs, py, "/usr/bin", "/bin"]),
                    "SESSION_NOTES_CONFIG": self.cfg, "TERM": "dumb", "LANG": "en_US.UTF-8",
                    "PYTHONDONTWRITEBYTECODE": "1"}
        assert shutil.which("launchctl", path=self.env["PATH"]) == os.path.join(self.stubs, "launchctl")
        open(self.cfg, "w").close()
        self.claude = os.path.join(self.home, ".claude")
        self.codex = os.path.join(self.home, ".codex")
        self.sh = os.path.join(self.home, ".local", "state", "session-notes")

    def run(self, *args, script="state_home.py", extra_env=None, stdin=None):
        env = dict(self.env, **(extra_env or {}))
        r = subprocess.run([sys.executable, os.path.join(ROOT, "bin", script)] + list(args),
                           env=env, capture_output=True, text=True, timeout=120, cwd=self.root,
                           stdin=subprocess.DEVNULL if stdin is None else None, input=stdin)
        return r.returncode, r.stdout + r.stderr

    def launchctl_calls(self):
        try:
            return open(self.calls).read().splitlines()
        except OSError:
            return []

    # ---- today's layout
    def upgrade_layout(self, explicit=True):
        """What the owner's machine looks like now. Returns {path: sha} of every PRIVATE file."""
        hooks = os.path.join(self.claude, "hooks", "state")
        state = os.path.join(self.claude, "state") if explicit else os.path.join(self.claude, "session-notes", "state")
        if explicit:
            with open(self.cfg, "w") as fh:
                fh.write('[time]\nstale_after_minutes = 7\n[paths]\nstate_dir = "%s"\n' % state)
        # the bus and bcast really live in hooks/state; the state dir holds links to them
        write(os.path.join(hooks, "session-bus", "bus.jsonl"), '{"from":"a","text":"undelivered"}\n')
        write(os.path.join(hooks, "session-bus", "seen", "pane1"), "1\n")
        write(os.path.join(hooks, "bcast.jsonl"), '{"ts":1}\n')
        os.makedirs(state, exist_ok=True)
        os.symlink(os.path.join(hooks, "session-bus"), os.path.join(state, "session-bus"))
        os.symlink(os.path.join(hooks, "bcast.jsonl"), os.path.join(state, "bcast.jsonl"))
        write(os.path.join(state, "pane_state", "5.json"),
              json.dumps({"state": "idle", "claude_pid": "1", "ts": time.time()}))
        write(os.path.join(state, "session_panes.json"), "{}\n")
        write(os.path.join(state, "session_peers_log.jsonl"), '{"x":1}\n')
        write(os.path.join(state, "last-check.json"), '{"ok":true}\n')
        write(os.path.join(state, "bus_nudge.lock"), "")
        write(os.path.join(state, "review", "o-r-1", "prompt.md"), "p\n")
        write(os.path.join(state, "time-sense", "sess1"), "123\n")
        write(os.path.join(state, "errors", "e.txt"), "boom\n")
        # the Codex side kept its state under its own home
        write(os.path.join(self.codex, "session-notes", "state", "review", "o-r-2", "prompt.md"), "q\n")
        write(os.path.join(self.codex, "session-notes", "state", "time-sense", "thr1"), "9\n")
        write(os.path.join(self.codex, "session-notes", "state", "errors", "c.txt"), "cboom\n")
        # the live file at the root of the state home
        write(os.path.join(self.sh, "live-context.md"), "- live line\n")
        write(os.path.join(self.sh, "live-context.md.lock"), "")
        # private, not ours: must never move. time-sense in hooks/state is another tool's.
        priv = {}
        for p in (os.path.join(state, "filed_items.json"), os.path.join(state, "inbox_seen"),
                  os.path.join(state, "pdb_walk.json"), os.path.join(state, "personal_brief_x.json"),
                  os.path.join(state, "reflect_commit"), os.path.join(hooks, "time-sense", "private-stamp"),
                  os.path.join(hooks, "origin-sense", "o1"), os.path.join(hooks, "uploads-sense", "u1")):
            write(p, "private %s\n" % os.path.basename(p))
            priv[p] = hashlib.sha256(open(p, "rb").read()).hexdigest()
        self.state = state
        self.hooks = hooks
        return priv


def private_ok(priv):
    return all(os.path.isfile(p) and hashlib.sha256(open(p, "rb").read()).hexdigest() == h
               for p, h in priv.items())


EXPECTED_NEW = {
    "shared/session-bus/bus.jsonl", "shared/session-bus/seen/pane1", "shared/bcast.jsonl",
    "shared/pane_state/5.json", "shared/session_panes.json", "shared/session_peers_log.jsonl",
    "shared/last-check.json", "shared/bus_nudge.lock",
    "claude/review/o-r-1/prompt.md", "claude/time-sense/sess1", "claude/errors/e.txt",
    "codex/review/o-r-2/prompt.md", "codex/time-sense/thr1", "codex/errors/c.txt",
    "live/live-context.md", "live/live-context.md.lock",
    ".state-home-migrated",
}


def files_under(root):
    out = set()
    for dp, dn, fn in os.walk(root):
        out |= {os.path.relpath(os.path.join(dp, f), root) for f in fn}
    return out


def test_upgrade(tmp):
    b = Box(tmp, "upgrade")
    priv = b.upgrade_layout()
    before_old_real = open(os.path.join(b.hooks, "session-bus", "bus.jsonl")).read()
    rc, out = b.run("plan")
    check("plan: exits 0 and lists the moves, naming the real target of a link",
          rc == 0 and "move " in out and os.path.join(b.hooks, "session-bus") in out
          and os.path.join(b.sh, "shared", "session-bus") in out, out)
    d0 = digest(b.root)
    rc, out = b.run("migrate", "--dry-run")
    check("--dry-run: exits 0, prints the exact moves, changes nothing anywhere",
          rc == 0 and "would migrate" in out and "move %s -> %s" % (
              os.path.join(b.hooks, "session-bus"), os.path.join(b.sh, "shared", "session-bus")) in out
          and digest(b.root) == d0, out)
    check("--dry-run: no launchctl call", b.launchctl_calls() == [])
    rc, out = b.run("migrate")
    check("migrate: exits 0", rc == 0, out)
    got = files_under(b.sh)
    check("migrate: the new home holds exactly the allowlist, every file with its bytes",
          got == EXPECTED_NEW, sorted(got ^ EXPECTED_NEW))
    check("migrate: bus mail was carried over byte for byte",
          open(os.path.join(b.sh, "shared", "session-bus", "bus.jsonl")).read() == before_old_real)
    check("migrate: the links' real targets moved and bcast.jsonl is a real file, not a link",
          not os.path.islink(os.path.join(b.sh, "shared", "bcast.jsonl"))
          and not os.path.lexists(os.path.join(b.hooks, "session-bus"))
          and not os.path.lexists(os.path.join(b.hooks, "bcast.jsonl")))
    check("migrate: no compatibility link at an old path",
          not any(os.path.lexists(os.path.join(b.state, n)) for n in
                  ("session-bus", "bcast.jsonl", "pane_state", "session_panes.json", "review",
                   "time-sense", "errors", "last-check.json", "bus_nudge.lock")))
    check("migrate: private Claude-only files untouched (sha), incl. hooks/state/time-sense",
          private_ok(priv))
    bad = []
    for dp, dn, fn in os.walk(b.sh):
        for n in dn + fn:
            real = os.path.realpath(os.path.join(dp, n))
            if real.startswith(os.path.realpath(b.claude) + os.sep) or real.startswith(os.path.realpath(b.codex) + os.sep):
                bad.append(real)
    check("migrate: nothing in the new home resolves under ~/.claude or ~/.codex", not bad, bad)
    rc, vout = b.run("verify")
    check("verify: clean", rc == 0 and "clean" in vout, vout)
    cfg = open(b.cfg).read()
    check("migrate: the old explicit state_dir is gone from the config, other keys kept, backup written",
          "state_dir" not in cfg and "stale_after_minutes = 7" in cfg
          and os.path.exists(b.cfg + ".bak-session-notes"), cfg)
    rc, nout = b.run(script="notes_config.py")
    resolved = json.loads(nout)["paths"] if rc == 0 else {}
    check("migrate: the config now resolves to the state home",
          resolved.get("state_dir") == os.path.join(b.sh, "claude")
          and resolved.get("shared_state_dir") == os.path.join(b.sh, "shared"), nout[-300:])
    d1 = digest(b.root)
    rc, out = b.run("migrate")
    check("a second run is a no-op: exits 0, says so, tree identical",
          rc == 0 and "nothing to migrate" in out and digest(b.root) == d1, out)


def test_default_layout_upgrade(tmp):
    b = Box(tmp, "default-layout")
    b.upgrade_layout(explicit=False)
    rc, out = b.run("migrate")
    check("default-layout upgrade (no explicit state_dir): exits 0 and moves the allowlist",
          rc == 0 and files_under(b.sh) == EXPECTED_NEW, out + str(sorted(files_under(b.sh) ^ EXPECTED_NEW)))
    check("default-layout upgrade: the config is not touched", open(b.cfg).read() == "")


def test_fresh(tmp):
    b = Box(tmp, "fresh")
    d0 = digest(b.root)
    rc, out = b.run("plan")
    check("fresh install: plan says there is nothing to migrate", rc == 0 and "nothing to migrate" in out, out)
    rc, out = b.run("migrate")
    check("fresh install: migrate is a no-op and creates nothing, no ~/.claude, no launchctl call",
          rc == 0 and digest(b.root) == d0 and not os.path.exists(b.claude) and b.launchctl_calls() == [], out)
    rc, nout = b.run(script="notes_config.py")
    p = json.loads(nout)["paths"]
    cx = json.loads(b.run(script="notes_config.py", extra_env={"SESSION_NOTES_AGENT": "codex"})[1])
    check("fresh install: both agents resolve under the state home; shared is common, state is per agent",
          p["shared_state_dir"] == os.path.join(b.sh, "shared") == cx["paths"]["shared_state_dir"]
          and p["state_dir"] == os.path.join(b.sh, "claude") and cx["paths"]["state_dir"] == os.path.join(b.sh, "codex")
          and cx["live"]["path"] == os.path.join(b.sh, "live", "live-context.md"), nout[-300:])
    rc, out = b.run("roots")
    check("fresh install: the two Codex roots are codex/ and live/, never shared/",
          out.splitlines() == [os.path.join(b.sh, "codex"), os.path.join(b.sh, "live")], out)


def refusal(tmp, name, setup, expect, teardown=None):
    b = Box(tmp, name)
    priv = b.upgrade_layout()
    handle = setup(b)
    d0 = digest(b.root)
    rc, out = b.run("migrate")
    d1 = digest(b.root)
    if teardown:
        teardown(handle)
    check("refusal: %s: nonzero exit, says why" % name, rc != 0 and expect in out, "rc=%s %s" % (rc, out))
    check("refusal: %s: the tree is unchanged, private files too" % name, d0 == d1 and private_ok(priv))
    return b


def test_refusals(tmp):
    # a held bus_nudge lock: a child process flocks the OLD lock file, as the loop does
    def hold(b):
        ready = os.path.join(b.root, "ready")
        code = ("import fcntl,sys,time\nfh=open(sys.argv[1],'a+')\nfcntl.flock(fh,fcntl.LOCK_EX)\n"
                "open(sys.argv[2],'w').write('1')\ntime.sleep(60)\n")
        p = subprocess.Popen([sys.executable, "-c", code, os.path.join(b.state, "bus_nudge.lock"), ready])
        for _ in range(100):
            if os.path.exists(ready):
                break
            time.sleep(0.05)
        return p

    refusal(tmp, "held bus_nudge.lock", hold, "bus_nudge", teardown=lambda p: (p.kill(), p.wait()))

    def live_reflect(b):
        write(os.path.join(b.state, "reflect.lock"),
              json.dumps({"id": "i", "session": "alpha", "pid": os.getpid(), "pid_source": "claude",
                          "ts": "2026-01-01T00:00:00Z"}))

    refusal(tmp, "live reflect.lock (Claude state)", live_reflect, "reflect is in progress")

    def live_reflect_codex(b):
        write(os.path.join(b.codex, "session-notes", "state", "reflect.lock"),
              json.dumps({"id": "i", "session": "beta", "pid": os.getpid(), "pid_source": "claude",
                          "ts": "2026-01-01T00:00:00Z"}))

    refusal(tmp, "live reflect.lock (Codex state)", live_reflect_codex, "reflect is in progress")

    def working(b):
        write(os.path.join(b.state, "pane_state", "7.json"),
              json.dumps({"state": "working", "claude_pid": "1", "ts": time.time()}))

    refusal(tmp, "working pane", working, "a pane is working")

    # controls: a STALE reflect.lock and an old "working" record do not block
    b = Box(tmp, "stale-controls")
    b.upgrade_layout()
    old = time.time() - 3600
    write(os.path.join(b.state, "reflect.lock"), json.dumps({"id": "i", "session": "gone", "pid": 1,
                                                              "pid_source": "shell", "ts": "2020-01-01T00:00:00Z"}),
          mtime=old)
    write(os.path.join(b.state, "pane_state", "8.json"),
          json.dumps({"state": "working", "claude_pid": "1", "ts": time.time() - 3 * 3600}))
    rc, out = b.run("migrate")
    check("control: a stale reflect.lock and an hours-old working record do not refuse",
          rc == 0 and os.path.exists(os.path.join(b.sh, "claude", "reflect.lock")), out)


def test_launchd(tmp):
    if sys.platform != "darwin":
        print("skip launchd order check: not macOS")
        return
    b = Box(tmp, "launchd")
    b.upgrade_layout()
    plist = os.path.join(b.home, "Library", "LaunchAgents", "com.session-notes.bus-nudge.plist")
    write(plist, "stale\n")
    d0 = digest(b.root)
    rc, out = b.run("migrate", "--dry-run")
    check("launchd: --dry-run prints bootout first and bootstrap last, calls nothing, changes nothing",
          rc == 0 and out.index("launchctl bootout") < out.index("bootstrap") and b.launchctl_calls() == []
          and digest(b.root) == d0, out)
    rc, out = b.run("migrate")
    calls = b.launchctl_calls()
    kinds = [c.split()[0] for c in calls]
    check("launchd: print, bootout (job stopped before the checks), then bootstrap after the move",
          rc == 0 and kinds == ["print", "bootout", "bootstrap"], "%s\n%s" % (calls, out))
    with open(plist) as fh:
        check("launchd: the plist is NOT rewritten (nothing in it names a state path)", fh.read() == "stale\n")
    # a refusal bootstraps the job back
    b2 = Box(tmp, "launchd-refuse")
    b2.upgrade_layout()
    write(os.path.join(b2.home, "Library", "LaunchAgents", "com.session-notes.bus-nudge.plist"), "stale\n")
    write(os.path.join(b2.state, "pane_state", "7.json"),
          json.dumps({"state": "working", "claude_pid": "1", "ts": time.time()}))
    rc, out = b2.run("migrate")
    check("launchd: a refusal puts the job back (bootstrap after bootout) and moves nothing",
          rc != 0 and [c.split()[0] for c in b2.launchctl_calls()] == ["print", "bootout", "bootstrap"]
          and os.path.isdir(os.path.join(b2.state, "pane_state")), "%s\n%s" % (b2.launchctl_calls(), out))


def lines_of(path):
    return open(path).read().splitlines()


def test_merge(tmp):
    """Findings 1 and 2: destinations that ordinary use creates are merged, not refused."""
    b = Box(tmp, "merge")
    b.upgrade_layout(explicit=False)
    old = os.path.join(b.claude, "session-notes", "state")
    # what a hook / a note wrote into the new home between the pull and the migration
    write(os.path.join(b.sh, "live", "live-context.md"), "- new note\n- live line\n")
    write(os.path.join(b.sh, "live", "live-context.md.lock"), "")
    write(os.path.join(b.sh, "shared", "pane_state", "5.json"), json.dumps({"state": "idle", "claude_pid": "9", "ts": time.time()}))
    write(os.path.join(b.sh, "claude", "time-sense", "newsess"), "7\n")
    write(os.path.join(b.sh, "claude", "time-sense", "sess1"), "newer\n")
    write(os.path.join(b.sh, "shared", "session-bus", "errors", "p1"), "new trace\n")
    write(os.path.join(old, "session-bus", "errors", "p1"), "old trace\n")
    write(os.path.join(b.sh, "shared", "session-bus", "bus.jsonl"), '{"from":"n","text":"new"}\n{"from":"a","text":"undelivered"}\n')
    write(os.path.join(b.sh, "shared", "session_panes.json"), '{"new": 1}\n')
    d0 = digest(b.root)
    rc, out = b.run("migrate", "--dry-run")
    check("merge: --dry-run says what it would merge and changes nothing",
          rc == 0 and "merge " in out and "would refuse" not in out and digest(b.root) == d0, out)
    rc, out = b.run("migrate")
    check("merge: migrate exits 0 over destinations that already exist", rc == 0 and "refused" not in out, out)
    check("merge: live-context.md keeps the new lines and gains the old file's missing line, in order",
          lines_of(os.path.join(b.sh, "live", "live-context.md")) == ["- new note", "- live line"],
          lines_of(os.path.join(b.sh, "live", "live-context.md")))
    bus = lines_of(os.path.join(b.sh, "shared", "session-bus", "bus.jsonl"))
    check("merge: bus.jsonl keeps the new lines and appends the old undelivered line the new one lacks, once",
          bus == ['{"from":"n","text":"new"}', '{"from":"a","text":"undelivered"}'], bus)
    check("merge: per-file directories merge entry by entry: old pane 6? time-sense/sess1 kept new, "
          "old errors trace appended, new entries intact",
          lines_of(os.path.join(b.sh, "claude", "time-sense", "sess1")) == ["newer"]
          and os.path.isfile(os.path.join(b.sh, "claude", "time-sense", "newsess"))
          and lines_of(os.path.join(b.sh, "shared", "session-bus", "errors", "p1")) == ["new trace", "old trace"]
          and os.path.isfile(os.path.join(b.sh, "shared", "pane_state", "5.json")), "")
    check("merge: session_panes.json keeps the new file, the old one is gone, nothing left behind in the old dir",
          lines_of(os.path.join(b.sh, "shared", "session_panes.json")) == ['{"new": 1}']
          and not any(os.path.lexists(os.path.join(old, n)) for n in
                      ("session_panes.json", "session-bus", "pane_state", "time-sense", "bcast.jsonl")))
    d1 = digest(b.root)
    rc, out = b.run("migrate")
    check("merge: a second run is a no-op", rc == 0 and "nothing to migrate" in out and digest(b.root) == d1, out)


def test_conflict_and_leftovers(tmp):
    b = Box(tmp, "conflict")
    priv = b.upgrade_layout(explicit=False)
    old = os.path.join(b.claude, "session-notes", "state")
    write(os.path.join(b.sh, "claude", "review", "o-r-1", "prompt.md"), "DIFFERENT\n")
    d0 = digest(b.root)
    rc, out = b.run("migrate")
    check("conflict: two same-name files with different content that are not mergeable refuse, with a next step",
          rc != 0 and "differ" in out and "keep one" in out and digest(b.root) == d0 and private_ok(priv), out)
    # explicit state_dir plus leftovers in the default dir: reported, never claimed
    b2 = Box(tmp, "leftovers")
    b2.upgrade_layout(explicit=True)
    left = os.path.join(b2.claude, "session-notes", "state")
    write(os.path.join(left, "session-bus", "bus.jsonl"), '{"left":1}\n')
    write(os.path.join(left, "last-check.json"), "{}\n")
    dl = digest(left)
    rc, out = b2.run("migrate")
    check("leftovers: an explicit state_dir is migrated; the default dir's leftovers are reported, untouched",
          rc == 0 and "note: " + left in out and "still holds" in out and digest(left) == dl
          and EXPECTED_NEW <= files_under(b2.sh), out)
    d2 = digest(b2.root)
    b2.calls and os.path.exists(b2.calls) and os.unlink(b2.calls)
    rc, out = b2.run("migrate")
    check("leftovers: a SECOND run is a no-op: it still reports them but never claims them (tree identical, "
          "no launchctl call)", rc == 0 and "nothing to migrate" in out and "note: " + left in out
          and digest(b2.root) == d2 and b2.launchctl_calls() == [], out)


def test_live_file_note(tmp):
    b = Box(tmp, "livefile")
    with open(b.cfg, "w") as fh:
        fh.write('[[scopes]]\nname = "s"\nroot = "%s/s"\nlive = "own"\nlive_file = "%s/scope-live.md"\n' % (b.home, b.sh))
    write(os.path.join(b.sh, "scope-live.md"), "- x\n")
    rc, out = b.run("plan")
    check("scope live_file in the state home's root is reported (not migrated, not Codex-writable)",
          rc == 0 and "live_file" in out and "scope-live.md" in out, out)


def codex_cfg(b, roots_list, extra=""):
    ct = os.path.join(b.codex, "config.toml")
    write(ct, '[sandbox_workspace_write]\nwritable_roots = [%s]\n%s' % (", ".join(json.dumps(r) for r in roots_list), extra))
    return ct


def test_exposure(tmp):
    """Finding 3: a Codex writable root that contains shared/ is refused, fixed only on request."""
    b = Box(tmp, "exposure")
    priv = b.upgrade_layout()
    ct = codex_cfg(b, ["/work/mine", os.path.join(b.codex, "session-notes"), b.sh])
    rc, vout = b.run("verify")
    check("exposure: verify fails on a root that contains shared/ and names the fix",
          rc != 0 and b.sh in vout and "migrate --fix-roots" in vout, vout)
    d0 = digest(b.root)
    rc, out = b.run("migrate")
    check("exposure: migrate alone refuses and names `migrate --fix-roots` (not codex-roots as a first step), tree unchanged",
          rc != 0 and "migrate --fix-roots" in out and "codex-roots --apply" not in out and digest(b.root) == d0, out)
    rc, out = b.run("migrate", "--dry-run")
    check("exposure: --dry-run says it would refuse", rc == 0 and "would refuse" in out and digest(b.root) == d0, out)
    rc, out = b.run("migrate", "--fix-roots")
    roots_now, _ = read_roots(ct)
    check("exposure: migrate --fix-roots rewrites the managed roots first, keeps the user's, then moves",
          rc == 0 and roots_now == ["/work/mine", os.path.join(b.sh, "codex"), os.path.join(b.sh, "live")]
          and EXPECTED_NEW <= files_under(b.sh) and private_ok(priv), out + str(roots_now))
    rc, vout = b.run("verify")
    check("exposure: verify is clean afterwards", rc == 0 and "clean" in vout, vout)
    # a root of the user's own that contains shared/ is never edited, only named
    b2 = Box(tmp, "exposure-user")
    b2.upgrade_layout()
    codex_cfg(b2, [os.path.dirname(b2.sh)])
    d0 = digest(b2.root)
    rc, out = b2.run("migrate", "--fix-roots")
    check("exposure: a user's ancestor root is refused even with --fix-roots, named, nothing moved",
          rc != 0 and os.path.dirname(b2.sh) in out and "by hand" in out and digest(b2.root) == d0, out)
    rc, out = b2.run("codex-roots", "--codex-dir", b2.codex, "--apply")
    check("exposure: codex-roots refuses to keep that root and writes nothing",
          rc != 0 and "by hand" in out and digest(b2.root) == d0, out)
    # nothing to move, but the root exposes shared/ anyway
    b3 = Box(tmp, "exposure-fresh")
    ct3 = codex_cfg(b3, [b3.sh])
    rc, out = b3.run("migrate")
    check("exposure: even with nothing to move, migrate fails on an exposing root", rc != 0 and "contains" in out, out)
    rc, out = b3.run("migrate", "--fix-roots")
    check("exposure: --fix-roots fixes it", rc == 0 and read_roots(ct3)[0] == [os.path.join(b3.sh, "codex"), os.path.join(b3.sh, "live")], out)


def test_explicit_state_dir(tmp):
    """Finding 4: roots and moves follow what the config will resolve to."""
    b = Box(tmp, "explicit")
    elsewhere = os.path.join(b.root, "elsewhere")
    with open(b.cfg, "w") as fh:
        fh.write('[paths]\nstate_dir = "%s"\n' % elsewhere)
    write(os.path.join(b.codex, "session-notes", "state", "review", "o-r-7", "prompt.md"), "p\n")
    d0 = digest(b.root)
    rc, out = b.run("migrate")
    check("explicit custom state_dir: nothing moves, Codex state included (the config still reads it there)",
          rc == 0 and "set explicitly" in out and digest(b.root) == d0, out)
    rc, out = b.run("roots")
    check("explicit custom state_dir: the Codex root is the resolved codex state dir, not <home>/codex",
          out.splitlines()[0] == os.path.join(b.codex, "session-notes", "state"), out)
    codex_cfg(b, ["/u", os.path.join(b.codex, "session-notes")])
    rc, out = b.run("codex-roots", "--codex-dir", b.codex, "--apply")
    roots_now, _ = read_roots(os.path.join(b.codex, "config.toml"))
    check("explicit custom state_dir: codex-roots keeps <state_dir> writable so a sandboxed review can write it",
          rc == 0 and os.path.join(b.codex, "session-notes", "state") in roots_now and "/u" in roots_now, out + str(roots_now))
    # install.sh must not rewrite the roots after a refused migrate
    b2 = Box(tmp, "install-refused")
    b2.upgrade_layout()
    write(os.path.join(b2.state, "pane_state", "7.json"), json.dumps({"state": "working", "claude_pid": "1", "ts": time.time()}))
    legacy_roots = ["/work/mine", os.path.join(b2.codex, "session-notes"), b2.sh]
    ct = codex_cfg(b2, legacy_roots)
    repo = copy_repo(tmp)
    r = subprocess.run(["sh", "install.sh", "--codex", "--yes"], cwd=repo, env=b2.env, capture_output=True,
                       text=True, timeout=180, stdin=subprocess.DEVNULL)
    check("install: after a REFUSED migrate the writable_roots are left exactly as they were, and nothing moved",
          read_roots(ct)[0] == legacy_roots and os.path.isdir(os.path.join(b2.state, "pane_state"))
          and "pane is working" in r.stdout, (r.stdout + r.stderr)[-600:])


def test_launchctl_failures(tmp):
    if sys.platform != "darwin":
        print("skip launchctl failure checks: not macOS")
        return
    def box(name):
        b = Box(tmp, name)
        b.upgrade_layout()
        write(os.path.join(b.home, "Library", "LaunchAgents", "com.session-notes.bus-nudge.plist"), "stale\n")
        return b
    b = box("lc-bootstrap-fails")
    rc, out = b.run("migrate", extra_env={"LC_BOOTSTRAP_RC": "5"})
    check("launchctl: a failing bootstrap is reported, not claimed, with a nonzero exit",
          rc != 0 and "NOT running" in out and "bootstrapped" not in out and EXPECTED_NEW <= files_under(b.sh), out)
    b = box("lc-not-loaded")
    rc, out = b.run("migrate", extra_env={"LC_PRINT_RC": "113"})
    check("launchctl: a job that was not loaded is neither booted out nor bootstrapped",
          rc == 0 and [c.split()[0] for c in b.launchctl_calls()] == ["print"], str(b.launchctl_calls()) + out)
    b = box("lc-bootout-fails")
    d0 = digest(b.home)
    rc, out = b.run("migrate", extra_env={"LC_BOOTOUT_RC": "3"})
    check("launchctl: a failing bootout refuses before anything changes",
          rc != 0 and "could not stop" in out and digest(b.home) == d0, out)
    b = box("lc-verify-fails")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import state_home\n"
            "state_home.verify = lambda env=None, codex_dir=None: ['forced problem']\n"
            "sys.exit(state_home.main(['migrate']))\n")
    r = subprocess.run([sys.executable, "-c", code, os.path.join(ROOT, "bin")], env=b.env, capture_output=True,
                       text=True, timeout=120, cwd=b.root, stdin=subprocess.DEVNULL)
    check("launchctl: a verify failure still bootstraps the job back, and exits nonzero",
          r.returncode != 0 and "verify FAILED" in r.stdout and [c.split()[0] for c in b.launchctl_calls()]
          == ["print", "bootout", "bootstrap"], r.stdout + r.stderr + str(b.launchctl_calls()))


def test_config_edit_before_move(tmp):
    """Finding 6: a config edit that would not apply refuses before any file moves."""
    b = Box(tmp, "config-edit")
    b.upgrade_layout()
    d0 = digest(b.root)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import state_home\n"
            "state_home._strip_state_dir = lambda t, v: (t, False)\n"
            "sys.exit(state_home.main(['migrate']))\n")
    r = subprocess.run([sys.executable, "-c", code, os.path.join(ROOT, "bin")], env=b.env, capture_output=True,
                       text=True, timeout=120, cwd=b.root, stdin=subprocess.DEVNULL)
    check("config edit: if the state_dir line cannot be removed, migrate refuses BEFORE moving anything",
          r.returncode != 0 and "by hand" in r.stdout and digest(b.root) == d0, r.stdout + r.stderr)
    # the real stripper handles the forms a config really has
    sys.path.insert(0, os.path.join(ROOT, "bin"))
    import state_home as sh
    forms = ['[paths]\nstate_dir = "/x/y" # c\n', "[paths]\nstate_dir = '/x/y'\n", '[paths]\r\nstate_dir="/x/y"\r\n']
    check("config edit: the stripper removes the line in quoted, literal, commented and CRLF forms",
          all(sh._strip_state_dir(f, "/x/y")[1] and "state_dir" not in sh._strip_state_dir(f, "/x/y")[0] for f in forms))


def test_canary_text():
    sh = open(os.path.join(ROOT, "tests", "run_selftests.sh")).read()
    check("canary: the state-home block exempts codex/time-sense and the review dirs (live hooks write them)",
          all(x in sh for x in ('$SH/codex/time-sense/*', '$SH/claude/review/*', '$SH/codex/review/*')))



def test_seen_merge(tmp):
    """Round 3, finding 1: a delivery ledger merges with the higher offer count per id."""
    b = Box(tmp, "seen")
    b.upgrade_layout(explicit=False)
    old_bus = os.path.join(b.state, "session-bus", "bus.jsonl")
    old_seen = os.path.join(b.state, "session-bus", "seen")
    code = ("import os, sys, time\nsys.path.insert(0, sys.argv[1]); import session_bus as sb\n"
            "mode = sys.argv[2]\nnow = time.time()\n"
            "if mode == 'old':\n"
            "    sb.append({'id': 'm1', 'from': 'x', 'to': '174', 'text': 'one', 'ts': now}, sys.argv[3])\n"
            "    for _ in range(sb.DELIVERIES): sb.record_offer('174', ['m1'], sys.argv[4], sys.argv[3])\n"
            "elif mode == 'new':\n"
            "    sb.append({'id': 'm2', 'from': 'x', 'to': '174', 'text': 'two', 'ts': now})\n"
            "    sb.record_offer('174', ['m2'])\n"
            "else:\n"
            "    print(' '.join(sorted(m['id'] for m in sb.undelivered('174'))))\n")

    def drive(*args):
        r = subprocess.run([sys.executable, "-c", code, os.path.join(ROOT, "bin")] + list(args), env=b.env,
                           capture_output=True, text=True, timeout=60, cwd=b.root, stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout.strip(), r.stderr

    check("seen: setup, m1 offered and retired in the OLD dir", drive("old", old_bus, old_seen)[0] == 0)
    check("seen: setup, m2 arrives and is read in the NEW dir", drive("new")[0] == 0)
    rc, out = b.run("migrate")
    check("seen: migrate exits 0 and merges the ledger (not 'kept the new')",
          rc == 0 and "delivery ledger" in out and "seen/174 (kept the new" not in out, out)
    rc, ids, err = drive("undelivered")
    check("seen: after migrate, session_bus.undelivered does NOT return the already-retired m1 "
          "(m2, offered once, is still due)", rc == 0 and ids == "m2", "%r %s" % (ids, err))


def test_owner_shaped_roots(tmp):
    """Round 3, finding 2: the printed hint, followed, ends with the right Codex roots."""
    def fixture(name):
        b = Box(tmp, name)
        b.upgrade_layout()  # state_dir = ~/.claude/state, explicit and legacy
        ct = codex_cfg(b, [os.path.join(b.codex, "session-notes"), b.sh])
        return b, ct

    def end_state(b, ct):
        roots_now, _ = read_roots(ct)
        rc, nout = b.run(script="notes_config.py", extra_env={"SESSION_NOTES_AGENT": "codex"})
        paths = json.loads(nout)["paths"]
        sd, shared = paths["state_dir"], paths["shared_state_dir"]
        inside = lambda p: any(p == r or p.startswith(r.rstrip("/") + "/") for r in roots_now)
        return roots_now, sd, shared, inside(sd), inside(shared)

    b, ct = fixture("owner-hint")
    rc, out = b.run("migrate")
    hint = [ln for ln in out.splitlines() if "run `" in ln]
    cmd = hint[0].split("run `", 1)[1].rsplit("`", 1)[0].split() if hint else []
    check("owner roots: the refusal names exactly `migrate --fix-roots`", rc != 0 and cmd[2:4] == ["migrate", "--fix-roots"], out)
    if cmd[2:3] == ["migrate"]:
        r = subprocess.run([sys.executable] + cmd[1:], env=b.env, capture_output=True, text=True, timeout=120,
                           cwd=b.root, stdin=subprocess.DEVNULL)
        roots_now, sd, shared, sd_in, shared_in = end_state(b, ct)
        check("owner roots: following the hint ends with Codex's resolved state_dir inside a writable root and shared/ not",
              r.returncode == 0 and sd == os.path.join(b.sh, "codex") and sd_in and not shared_in, "%s %s %s" % (r.stdout, roots_now, sd))
    # the other direction: codex-roots --apply BEFORE migrating must also aim at the end layout
    b2, ct2 = fixture("owner-codexroots")
    rc, out = b2.run("codex-roots", "--codex-dir", b2.codex, "--apply")
    roots2, _ = read_roots(ct2)
    check("owner roots: codex-roots on a legacy explicit state_dir writes the POST-migration roots",
          rc == 0 and os.path.join(b2.sh, "codex") in roots2 and os.path.join(b2.codex, "session-notes", "state") not in roots2, out + str(roots2))
    rc, rout = b2.run("roots")
    check("owner roots: `roots` prints the post-migration roots",
          rout.splitlines() == [os.path.join(b2.sh, "codex"), os.path.join(b2.sh, "live")], rout)
    rc, out = b2.run("migrate")
    roots_now, sd, shared, sd_in, shared_in = end_state(b2, ct2)
    check("owner roots: codex-roots first, then migrate, still ends right (no stale root kept)",
          rc == 0 and sd_in and not shared_in, out + str(roots_now))
    # the preview matches the real run and shows the config.toml rewrite
    b3, ct3 = fixture("owner-plan")
    d0 = digest(b3.root)
    rc, out = b3.run("plan", "--fix-roots")
    check("owner roots: `plan --fix-roots` previews the config.toml rewrite and does not say it would refuse",
          rc == 0 and "would refuse" not in out and "writable_roots" in out and os.path.join(b3.sh, "codex") in out
          and digest(b3.root) == d0, out)
    rc, out = b3.run("plan")
    check("owner roots: plain `plan` still says it would refuse", rc == 0 and "would refuse" in out, out)
    # install.sh --codex --dry-run previews the real end roots
    repo = copy_repo(tmp)
    b4, ct4 = fixture("owner-install-dry")
    d0 = digest(b4.root)
    r = subprocess.run(["sh", "install.sh", "--codex", "--dry-run"], cwd=repo, env=b4.env, capture_output=True,
                       text=True, timeout=120, stdin=subprocess.DEVNULL)
    check("owner roots: install.sh --codex --dry-run previews the end roots (<home>/codex, <home>/live), "
          "not 'would refuse', and changes nothing",
          r.returncode == 0 and "would refuse" not in r.stdout and os.path.join(b4.sh, "codex") in r.stdout
          and digest(b4.root) == d0, r.stdout[-900:])
    r = subprocess.run(["sh", "install.sh", "--codex", "--yes"], cwd=repo, env=b4.env, capture_output=True,
                       text=True, timeout=180, stdin=subprocess.DEVNULL)
    roots_now, sd, shared, sd_in, shared_in = end_state(b4, ct4)
    check("owner roots: the real install.sh --codex --yes ends with state_dir inside a writable root, shared/ not",
          r.returncode == 0 and sd == os.path.join(b4.sh, "codex") and sd_in and not shared_in, (r.stdout + r.stderr)[-500:])



def read_roots(path):
    sys.path.insert(0, os.path.join(ROOT, "bin"))
    import notes_config
    text = open(path).read()
    v = notes_config.parse_toml(text)
    return v["sandbox_workspace_write"]["writable_roots"], v


def test_writable_roots(tmp):
    b = Box(tmp, "roots")
    codex = b.codex
    ct = os.path.join(codex, "config.toml")
    managed = [os.path.join(b.sh, "codex"), os.path.join(b.sh, "live")]
    legacy = [os.path.join(codex, "session-notes"), b.sh]
    write(ct, 'model = "m"\n\n[sandbox_workspace_write]\nnetwork_access = true\n'
              'writable_roots = ["/work/mine", "%s", "%s"]\n\n[other]\nk = 1\n' % (legacy[0], legacy[1]))
    rc, out = b.run("codex-roots", "--codex-dir", codex, "--config", ct)
    check("writable_roots: the preview shows a diff and changes nothing",
          rc == 0 and "---" in out and "/work/mine" in open(ct).read() and legacy[0] in open(ct).read(), out)
    rc, out = b.run("codex-roots", "--codex-dir", codex, "--config", ct, "--apply")
    roots, v = read_roots(ct)
    check("writable_roots: a user root is kept, the old managed entries are replaced, shared/ is not listed",
          rc == 0 and roots == ["/work/mine"] + managed
          and not any(os.path.join(b.sh, "shared").startswith(r.rstrip("/") + "/") or r == os.path.join(b.sh, "shared")
                      for r in roots), "%s %s" % (roots, out))
    check("writable_roots: other keys and tables untouched, backup written, both roots created",
          v["model"] == "m" and v["sandbox_workspace_write"]["network_access"] is True and v["other"]["k"] == 1
          and os.path.exists(ct + ".bak-session-notes") and all(os.path.isdir(m) for m in managed))
    d0 = digest(b.root)
    rc, out = b.run("codex-roots", "--codex-dir", codex, "--config", ct, "--apply")
    check("writable_roots: a second run is a no-op", rc == 0 and out.startswith("unchanged") and digest(b.root) == d0, out)
    # multi-line array with comments; a missing writable_roots key; no table at all
    write(ct, '[sandbox_workspace_write]\nwritable_roots = [\n  "/a",  # mine\n  \'%s\',\n  "/b",\n]\n' % legacy[0])
    rc, out = b.run("codex-roots", "--codex-dir", codex, "--config", ct, "--apply")
    roots, _ = read_roots(ct)
    check("writable_roots: a multi-line array with comments and a literal string is rewritten, user roots kept",
          rc == 0 and roots == ["/a", "/b"] + managed, "%s %s" % (roots, out))
    write(ct, "[sandbox_workspace_write]\nnetwork_access = false\n[x]\ny = 1\n")
    rc, out = b.run("codex-roots", "--codex-dir", codex, "--config", ct, "--apply")
    roots, v = read_roots(ct)
    check("writable_roots: a table without the key gets it", rc == 0 and roots == managed and v["x"]["y"] == 1, out)
    write(ct, "[x]\ny = 1\n")
    rc, out = b.run("codex-roots", "--codex-dir", codex, "--config", ct, "--apply")
    check("writable_roots: no table = no change", rc == 0 and out.startswith("no-table") and open(ct).read() == "[x]\ny = 1\n", out)
    write(ct, '[sandbox_workspace_write]\nwritable_roots = ["/a", 5]\n')
    rc, out = b.run("codex-roots", "--codex-dir", codex, "--config", ct, "--apply")
    check("writable_roots: something it cannot follow is refused with the roots to set by hand, file unchanged",
          rc != 0 and managed[0] in out and open(ct).read() == '[sandbox_workspace_write]\nwritable_roots = ["/a", 5]\n', out)
    # a live.path in the state home's root would make shared/ writable: refused
    with open(b.cfg, "w") as fh:
        fh.write('[live]\npath = "%s/live-context.md"\n' % b.sh)
    rc, out = b.run("roots", "--codex-dir", codex)
    check("writable_roots: a live.path whose directory contains shared/ is refused", rc != 0 and "shared" in out, out)
    # #109 F2: a live.path directly in ~/.local/state would make the merge-consent grants writable.
    # The grant file lives under the passwd home, not $HOME, so the expected path is computed from it.
    import pwd
    pw_home = pwd.getpwuid(os.getuid()).pw_dir
    grant_dir = os.path.join(pw_home, ".local", "state", "session-notes-consent")
    with open(b.cfg, "w") as fh:
        fh.write('[live]\npath = "%s/.local/state/live-context.md"\n' % pw_home)
    rc, out = b.run("roots", "--codex-dir", codex)
    check("writable_roots (#109 F2): a live dir that contains the consent grant dir is refused, naming it",
          rc != 0 and grant_dir in out and "merge-consent" in out, out)
    with open(b.cfg, "w") as fh:
        fh.write('[live]\npath = "%s"\n' % os.path.join(pw_home, ".local", "state", "session-notes-consent", "live.md"))
    rc, out = b.run("roots", "--codex-dir", codex)
    check("writable_roots (#109 F2): a live dir that IS the consent grant dir is refused too",
          rc != 0 and "merge-consent" in out, out)
    with open(b.cfg, "w") as fh:
        fh.write('[live]\npath = "%s/.local/state/sn-live/live-context.md"\n' % pw_home)
    rc, out = b.run("roots", "--codex-dir", codex)
    check("writable_roots (#109 F2, control): a live dir of its own beside it is accepted",
          rc == 0 and os.path.join(pw_home, ".local", "state", "sn-live") in out, out)


def test_root_refusal(tmp):
    """#143 N4/N5: the refusal names the setting that is actually wrong, and the containment check
    ignores case where the filesystem does (macOS)."""
    sys.path.insert(0, os.path.join(ROOT, "bin"))
    import importlib
    sh = importlib.import_module("state_home")
    base = os.path.join(tmp, "rr")
    state, live = os.path.join(base, "state"), os.path.join(base, "livedir")
    grants = os.path.join(state, "consent")
    shared = os.path.join(base, "elsewhere", "shared")
    why = sh.root_refusal(state, state, shared, grants)
    check("root_refusal (#143 N5): the Codex state root holding the grants is told to move state_home, not live.path",
          why and "merge-consent" in why and "paths.state_home" in why and "live.path" not in why, why)
    why = sh.root_refusal(live, state, os.path.join(live, "shared"), None)
    check("root_refusal (#143 N5): the live file's directory is still told to move live.path",
          why and "live.path" in why and "paths.state_home" not in why, why)
    why = sh.root_refusal(live, state, shared, os.path.join(live, "consent"))
    check("root_refusal (#143 N5): the live directory holding the grants is told to move live.path",
          why and "merge-consent" in why and "live.path" in why, why)
    check("root_refusal (control): unrelated roots are accepted", sh.root_refusal(live, state, shared, None) is None)
    upper = os.path.join(base, "State")
    why = sh.root_refusal(upper, upper, shared, grants)
    if sys.platform == "darwin":
        check("root_refusal (#143 N4): a root spelled `State` contains grants under `state` on a case-insensitive disk",
              bool(why) and "merge-consent" in why, why)
    else:
        check("root_refusal (#143 N4, non-macOS): case-sensitive paths stay distinct (printed skip of the macOS case)",
              why is None, why)


def copy_repo(tmp):
    repo = os.path.join(tmp, "repo")
    if os.path.isdir(repo):
        return repo
    shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
    return repo


def test_install(tmp):
    """install.sh --codex --yes over today's layout and an existing config.toml table."""
    b = Box(tmp, "install")
    b.upgrade_layout()
    ct = os.path.join(b.codex, "config.toml")
    write(ct, '[sandbox_workspace_write]\nwritable_roots = ["/work/mine", "%s", "%s"]\n'
              % (os.path.join(b.codex, "session-notes"), b.sh))
    repo = copy_repo(tmp)
    r = subprocess.run(["sh", "install.sh", "--codex", "--yes"], cwd=repo, env=b.env, capture_output=True,
                       text=True, timeout=180, stdin=subprocess.DEVNULL)
    out = r.stdout + r.stderr
    check("install --codex --yes: exits 0", r.returncode == 0, out[-500:])
    check("install: it moved the old layout into the state home", EXPECTED_NEW <= files_under(b.sh), out[-800:])
    roots, _ = read_roots(ct)
    managed = [os.path.join(b.sh, "codex"), os.path.join(b.sh, "live")]
    check("install: an existing writable_roots table keeps the user's root, gets the two managed roots, "
          "drops the old entries (the whole state home and ~/.codex/session-notes)",
          roots == ["/work/mine"] + managed, roots)
    r = subprocess.run(["sh", "install.sh", "--codex", "--yes"], cwd=repo, env=b.env, capture_output=True,
                       text=True, timeout=180, stdin=subprocess.DEVNULL)
    d1 = digest(b.home)
    r2 = subprocess.run(["sh", "install.sh", "--codex", "--yes"], cwd=repo, env=b.env, capture_output=True,
                        text=True, timeout=180, stdin=subprocess.DEVNULL)
    check("install: a rerun succeeds and changes nothing in the state home or config.toml",
          r.returncode == 0 and r2.returncode == 0 and read_roots(ct)[0] == roots and digest(b.home) == d1, (r2.stdout + r2.stderr)[-400:])
    # dry run over an old layout
    b2 = Box(tmp, "install-dry")
    b2.upgrade_layout()
    d0 = digest(b2.root)
    r = subprocess.run(["sh", "install.sh", "--codex", "--dry-run"], cwd=repo, env=b2.env, capture_output=True,
                       text=True, timeout=120, stdin=subprocess.DEVNULL)
    check("install --dry-run: shows the moves and changes nothing",
          r.returncode == 0 and "would migrate" in r.stdout and digest(b2.root) == d0, r.stdout[-500:] + r.stderr[-300:])


def test_codex_save(tmp):
    b = Box(tmp, "codex-save")
    work = os.path.join(b.root, "work")
    os.makedirs(work)
    subprocess.run(["git", "init", "-q", work], check=True)
    with open(b.cfg, "w") as fh:
        fh.write('[agent]\ncodex_home = "%s"\n' % b.codex)
    thread = "sn-test-%d" % os.getpid()
    env = {"CODEX_THREAD_ID": thread}
    sys.path.insert(0, os.path.join(ROOT, "bin"))
    import codex_save
    _h = os.environ.get("HOME")
    os.environ["HOME"] = b.home
    try:
        queue = os.path.join(codex_save.queue_root(), thread)  # the queue the subprocesses use under the Box HOME
    finally:
        if _h is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = _h
    try:
        r = subprocess.run([sys.executable, os.path.join(ROOT, "bin", "codex_save.py"), "stage", "--store", "global",
                            "--file", "user_x.md", "--base", "absent"], cwd=work, env=dict(b.env, **env), capture_output=True, text=True,
                           input="---\nname: x\ndescription: d\nmetadata:\n  type: user\n---\nbody\n", timeout=120)
        check("codex_save: stage works", r.returncode == 0, r.stdout + r.stderr)
        # the exact command the approval rule install.sh writes names
        text = open(os.path.join(ROOT, "install.sh")).read()
        rule = [ln for ln in text.splitlines() if ln.startswith('prefix_rule(pattern=["python3", "$REPO/bin/codex_save.py"')]
        argv = json.loads(rule[0].split("pattern=", 1)[1].split(", decision=")[0].replace("$REPO", ROOT)) if rule else None
        check("codex_save: install.sh writes an approval rule for `python3 <repo>/bin/codex_save.py commit`",
              argv == ["python3", os.path.join(ROOT, "bin", "codex_save.py"), "commit"], rule)
        argv[0] = sys.executable
        r = subprocess.run(argv, cwd=work, env=dict(b.env, **env), capture_output=True, text=True, timeout=120)
        written = os.path.join(b.codex, "session-notes", "global", "user_x.md")
        check("codex_save: commit, run as the approval rule's exact argv, writes the store (exit 0)",
              r.returncode == 0 and os.path.isfile(written), r.stdout + r.stderr)
        check("codex_save: the reflect lock lives in <state home>/codex (taken and released), "
              "not in ~/.codex or ~/.claude or shared/",
              os.path.isdir(os.path.join(b.sh, "codex")) and not os.path.exists(os.path.join(b.sh, "codex", "reflect.lock"))
              and not os.path.exists(os.path.join(b.codex, "session-notes", "state"))
              and not os.path.exists(b.claude) and not os.path.exists(os.path.join(b.sh, "shared"))
              and not os.path.exists(os.path.join(b.sh, "claude")), sorted(tree(b.home)))
        # the lock path the commit takes, asked of the same code
        code = ("import sys,os; sys.path.insert(0, sys.argv[1]+'/bin'); os.environ['SESSION_NOTES_AGENT']='codex'\n"
                "import reflect_lock; print(reflect_lock.lock_path())\n")
        r = subprocess.run([sys.executable, "-c", code, ROOT], env=dict(b.env, **env), capture_output=True, text=True)
        check("codex_save: the lock path is <state home>/codex/reflect.lock",
              r.stdout.strip() == os.path.join(b.sh, "codex", "reflect.lock"), r.stdout + r.stderr)
    finally:
        shutil.rmtree(queue, ignore_errors=True)
        if os.path.basename(os.path.dirname(queue)).startswith("home-"):
            shutil.rmtree(os.path.dirname(queue), ignore_errors=True)


def test_lock_wait(tmp):
    """migrate waits (injected clock and sleep, stubbed launchctl) for the bootout'd loop to drop its flock."""
    import fcntl
    import io
    sys.path.insert(0, os.path.join(ROOT, "bin"))
    import state_home
    def setup(name):
        b = Box(tmp, name)
        b.upgrade_layout()
        write(os.path.join(b.home, "Library", "LaunchAgents", "com.session-notes.bus-nudge.plist"), "stale\n")
        return b
    def drive(b, release_after, interrupt=False):
        """Hold the flock; release it on the Nth sleep (None = never). Returns rc, output, calls, sleeps."""
        lock = os.path.join(b.state, "bus_nudge.lock")
        fh = open(lock, "r")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        calls, sleeps, now = [], [], [0.0]
        def run(cmd, **kw):
            calls.append(cmd[1])
            class R:
                returncode = 0
                stdout = stderr = ""
            return R()
        def sleep(d):
            sleeps.append(d)
            now[0] += d
            if interrupt:
                raise KeyboardInterrupt
            if release_after is not None and len(sleeps) >= release_after:
                fcntl.flock(fh, fcntl.LOCK_UN)
        out = io.StringIO()
        old = {k: os.environ.get(k) for k in b.env}
        os.environ.update(b.env)
        try:
            try:
                rc = state_home.migrate(env=dict(b.env), out=out, run=run, platform="darwin",
                                        user_home=b.home, sleep=sleep, clock=lambda: now[0])
            except KeyboardInterrupt:
                rc = "interrupted"
        finally:
            fh.close()
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return rc, out.getvalue(), calls, sleeps
    b = setup("lockwait-released")
    rc, out, calls, sleeps = drive(b, 3)
    check("lock wait: a lock released after 3 polls lets the migration run, bootstrap last",
          rc == 0 and len(sleeps) == 3 and calls == ["print", "bootout", "bootstrap"]
          and os.path.exists(os.path.join(b.sh, "shared", "bus_nudge.lock")), "%s %s\n%s" % (sleeps, calls, out))
    b = setup("lockwait-never")
    d0 = digest(b.state)
    rc, out, calls, sleeps = drive(b, None)
    check("lock wait: a lock never released refuses with a clear message, moves nothing, still bootstraps",
          rc != 0 and "the bus_nudge loop is running" in out and "was still held" in out
          and calls == ["print", "bootout", "bootstrap"] and abs(sum(sleeps) - state_home.LOCK_WAIT) < 1
          and digest(b.state) == d0, "%s %s\n%s" % (sum(sleeps), calls, out))
    b = setup("lockwait-ctrl-c")
    rc, out, calls, sleeps = drive(b, None, interrupt=True)
    check("lock wait: a Ctrl-C during the wait re-raises but still bootstraps the job again",
          rc == "interrupted" and calls == ["print", "bootout", "bootstrap"], "%s\n%s" % (calls, out))


def test_marker_without_state_home(tmp):
    """Config-only machine: no state dirs at all, only the legacy state_dir key. The marker write must work."""
    b = Box(tmp, "marker-no-dir")
    with open(b.cfg, "w") as fh:
        fh.write('[time]\nstale_after_minutes = 7\n[paths]\nstate_dir = "%s"\n' % os.path.join(b.claude, "state"))
    check("marker fixture: the state home does not exist", not os.path.exists(b.sh))
    rc, out = b.run("migrate")
    check("marker: migrate creates the state home and writes the marker",
          rc == 0 and os.path.isfile(os.path.join(b.sh, ".state-home-migrated")), out)


def main():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-state-home-"))
    try:
        if os.environ.get("HOME") and os.path.realpath(os.environ["HOME"]).startswith(tmp):
            print("refusing to run: HOME is inside the test dir")
            return 1
        if not os.path.isfile(os.path.join(ROOT, "bin", "state_home.py")):
            check("bin/state_home.py exists in the tree under test (%s)" % ROOT, False)
            return 1
        for t in (test_fresh, test_upgrade, test_default_layout_upgrade, test_refusals, test_launchd,
                  test_merge, test_conflict_and_leftovers, test_live_file_note, test_exposure,
                  test_explicit_state_dir, test_launchctl_failures, test_config_edit_before_move,
                  test_seen_merge, test_owner_shaped_roots, test_writable_roots, test_root_refusal, test_install, test_codex_save,
                  test_lock_wait, test_marker_without_state_home):
            t(tmp)
        test_canary_text()
        return 1 if FAILS else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
