#!/usr/bin/env python3
"""Unmigrated shared stores refuse writes (default-deny), and a project migration takes the locks.

A scope with `shared_store = true` (or the global switch) whose old per-agent stores still hold
content and whose shared store has no completed-migration record must not be written: a write
would create a half-empty shared store and `migrate` would then refuse it forever. Every case runs
under a temp HOME with its own config; written paths are asserted to sit under the sandbox, and
codex_save's queue is pointed into the sandbox (it lives under /tmp otherwise). No install.sh, no
API key, no claude/codex CLI."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_global_store as tg  # noqa: E402  (Box, check, w, r, seed_old, paths)
from test_global_store import BIN, HOOKS, Box, check, r, w  # noqa: E402

SS = os.path.join(BIN, "shared_store.py")
RL = os.path.join(BIN, "reflect_lock.py")
BB = os.path.join(BIN, "boot_budget.py")
SLUG_CMD = "shared_store.py migrate --scope %s"


def project_box(tmp, name, extra="", scope="pilot", seed=True):
    """A Box with one shared_store scope; the old Claude and Codex stores hold content when seeded."""
    import notes_config
    b = Box(tmp, name)
    project = os.path.join(b.home, scope)
    os.makedirs(project)
    w(b.cfg, '[[scopes]]\nname = "%s"\nroot = "%s"\nshared_store = true\n%s' % (scope, project, extra))
    slug = notes_config.encode_project_dir(project)
    b.project = project
    b.pshared = os.path.join(os.path.dirname(b.shared), slug)
    b.pold_claude = os.path.join(b.claude, "projects", notes_config.claude_project_dir(project), "memory")
    b.pold_codex = os.path.join(b.codex, "session-notes", "projects", slug)
    if seed:
        w(os.path.join(b.pold_claude, "RESUME.md"), "# RESUME\n\n- claude project line\n")
        w(os.path.join(b.pold_claude, "fact.md"), "---\nname: fact\n---\nfact\n")
        w(os.path.join(b.pold_codex, "RESUME.md"), "# RESUME\n\n- codex project line\n")
    return b


class Commit:
    """codex_save in-process: queue under the sandbox, the sandbox's config, codex mode."""

    def __init__(self, b, cwd):
        self.b, self.cwd = b, cwd

    def __enter__(self):
        import codex_save
        self.cs = codex_save
        self.saved = {k: os.environ.get(k) for k in ("HOME", "SESSION_NOTES_CONFIG", "SESSION_NOTES_AGENT",
                                                     "CODEX_THREAD_ID")}
        os.environ.update(HOME=self.b.home, SESSION_NOTES_CONFIG=self.b.cfg, SESSION_NOTES_AGENT="codex",
                          CODEX_THREAD_ID="thr-deny")
        self.queue = os.path.join(self.b.home, "queue")
        self.real_queue_root = codex_save.queue_root
        codex_save.queue_root = lambda: self.queue
        self.here = os.getcwd()
        os.chdir(self.cwd)
        return self

    def __exit__(self, *exc):
        os.chdir(self.here)
        self.cs.queue_root = self.real_queue_root
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def run(self, argv, stdin=""):
        out, err, old = io.StringIO(), io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = self.cs.main(argv)
        finally:
            sys.stdin = old
        return rc, out.getvalue(), err.getvalue()


BODY = "---\nname: x\ndescription: d\nmetadata:\n  type: user\n---\nbody\n"


def test_codex_commit_refuses(tmp):
    b = project_box(tmp, "commit")
    with Commit(b, b.project) as c:
        rc, out, err = c.run(["stage", "--store", "project", "--file", "x.md", "--base", "absent"], BODY)
        check("stage into an unmigrated scope still queues", rc == 0, err)
        rc, out, err = c.run(["commit"])
        check("codex_save commit refuses an unmigrated scope and names the migrate command",
              rc != 0 and SLUG_CMD % "pilot" in err, (rc, out, err))
        check("the refused commit created no shared store", not os.path.exists(b.pshared))
        check("the refused commit kept the queue", os.path.isdir(c.queue) and os.listdir(c.queue))
        check("the refused commit released the lock", not os.path.exists(os.path.join(b.pshared, ".reflect.lock")))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("the refusal is not a fork: migrate still succeeds", rc == 0, out + err)
    with Commit(b, b.project) as c:
        rc, out, err = c.run(["commit"])
        check("after migrate the same queue commits", rc == 0 and os.path.isfile(os.path.join(b.pshared, "x.md")),
              (rc, out, err))
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))

    # a brand-new user: no old content, no migration record, writes create the store as today
    f = project_box(tmp, "commit-new", scope="fresh", seed=False)
    with Commit(f, f.project) as c:
        c.run(["stage", "--store", "project", "--file", "x.md", "--base", "absent"], BODY)
        rc, out, err = c.run(["commit"])
        check("a scope with no old content writes as today",
              rc == 0 and os.path.isfile(os.path.join(f.pshared, "x.md")) and "migrate" not in err, (rc, out, err))


def test_reflect_lock_refuses(tmp):
    b = project_box(tmp, "lock")
    for agent in ("claude", "codex"):
        rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent=agent)
        check("reflect_lock acquire (%s) refuses an unmigrated scope, naming the command" % agent,
              rc != 0 and SLUG_CMD % "pilot" in out + err, (rc, out, err))
        b.run(RL, "release", "--scope", "pilot", agent=agent)  # red-state cleanup: the unfixed code takes it
    rc, out, err = b.run(RL, "acquire", cwd=b.project, agent="claude")
    check("the scope is found from the cwd too", rc != 0 and SLUG_CMD % "pilot" in out + err, (rc, out, err))
    b.run(RL, "release", cwd=b.project, agent="claude")
    rc, out, err = b.run(RL, "status", agent="claude", cwd=b.project)
    check("a refused acquire left no lock behind", rc == 0 and out.strip() == "free", out + err)
    check("a refused acquire created no shared store", not os.path.exists(b.pshared))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("migrate succeeds", rc == 0, out + err)
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("after migrate the acquire works", rc == 0, out + err)
    b.run(RL, "release", "--scope", "pilot", agent="claude")
    f = project_box(tmp, "lock-new", scope="fresh", seed=False)
    rc, out, err = f.run(RL, "acquire", "--scope", "fresh", agent="claude")
    check("a scope with no old content acquires as today", rc == 0 and "migrate" not in out + err, out + err)


def test_global_denied(tmp):
    b = Box(tmp, "glob", extra="[global]\nshared = true\n")
    tg.seed_old(b)
    rc, out, err = b.run(SS, "global-state")
    check("fixture: global flag on, old content, no copy is unmigrated", out.strip() == "unmigrated", out + err)
    rc, out, err = b.run(RL, "acquire", agent="claude")
    check("reflect_lock acquire refuses while the global store is unmigrated",
          rc != 0 and SLUG_CMD % "global" in out + err, (rc, out, err))
    b.run(RL, "release", agent="claude")  # red-state cleanup
    with Commit(b, b.home) as c:
        c.run(["stage", "--store", "global", "--file", "x.md", "--base", "absent"], BODY)
        rc, out, err = c.run(["commit"])
        check("codex_save commit to the unmigrated global store is refused",
              rc != 0 and SLUG_CMD % "global" in err, (rc, out, err))
        check("the global shared store was not created by the refused commit", not os.path.exists(b.shared))
    rc, out, err = b.run(SS, "migrate", "--scope", "global")
    check("global migrate succeeds", rc == 0, out + err)
    rc, out, err = b.run(RL, "acquire", agent="claude")
    check("after the global migration reflects acquire again", rc == 0, out + err)
    b.run(RL, "release", agent="claude")
    f = Box(tmp, "glob-new", extra="[global]\nshared = true\n")
    rc, out, err = f.run(RL, "acquire", agent="claude")
    check("a new user with the flag on and no old content is unaffected", rc == 0, out + err)
    f.run(RL, "release", agent="claude")


def hook_text(b, script, cwd, agent):
    rc, out, err = b.run(os.path.join(HOOKS, script), agent=agent, stdin=json.dumps({"cwd": cwd}))
    text = ""
    if out.strip():
        data = json.loads(out)
        text = data["hookSpecificOutput"]["additionalContext"]
    return rc, text, out, err


def test_boot_hooks(tmp):
    b = project_box(tmp, "hooks", extra="[global]\nshared = true\n")
    tg.seed_old(b)
    cmd_scope, cmd_global = SLUG_CMD % "pilot", SLUG_CMD % "global"
    rc, text, out, err = hook_text(b, "codex_session_start.py", b.project, "codex")
    check("codex project hook prints one line naming the scope migrate command",
          rc == 0 and cmd_scope in text and "claude project line" not in text, (text, err))
    check("... and that line is ONE line", len([ln for ln in text.splitlines() if cmd_scope in ln]) == 1, text)
    rc, text, out, err = hook_text(b, "codex_global_start.py", b.project, "codex")
    check("codex global hook prints one line naming the global migrate command",
          rc == 0 and cmd_global in text and "tabs over spaces" not in text, (text, err))
    rc, text, out, err = hook_text(b, "launch_warning.py", b.project, "claude")
    msg = json.loads(out)["systemMessage"] if out.strip() else ""
    check("claude boot hook names both migrate commands (scope and global)",
          cmd_scope in msg and cmd_global in msg, out + err)
    check("the claude line is one systemMessage line each", len(msg.splitlines()) <= 2, msg)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("fixture: scope migrates", rc == 0, out + err)
    rc, out, err = b.run(SS, "migrate", "--scope", "global")
    check("fixture: global migrates", rc == 0, out + err)
    for script, agent in (("codex_session_start.py", "codex"), ("codex_global_start.py", "codex")):
        rc, text, out, err = hook_text(b, script, b.project, agent)
        check("%s is silent about migration once migrated" % script, "migrate --scope" not in text, text)
    rc, text, out, err = hook_text(b, "launch_warning.py", b.project, "claude")
    check("the claude boot hook is silent once migrated", out.strip() == "", out)
    f = project_box(tmp, "hooks-new", scope="fresh", seed=False)
    for script, agent in (("codex_session_start.py", "codex"), ("launch_warning.py", "claude")):
        rc, text, out, err = hook_text(f, script, f.project, agent)
        check("%s is silent for a brand-new user" % script, "migrate" not in out, out)


def test_boot_budget(tmp):
    b = project_box(tmp, "bb")
    for agent in ("claude", "codex"):
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("boot_budget --agent %s check: an unmigrated finding, exit 1" % agent,
              rc == 1 and "unmigrated" in out and SLUG_CMD % "pilot" in out, (rc, out, err))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    for agent in ("claude", "codex"):
        rc, out, err = b.run(BB, "--agent", agent, "check")
        check("boot_budget --agent %s check: no unmigrated finding after migrate" % agent,
              "unmigrated" not in out, (rc, out, err))
    f = project_box(tmp, "bb-new", scope="fresh", seed=False)
    for agent in ("claude", "codex"):
        rc, out, err = f.run(BB, "--agent", agent, "check")
        check("boot_budget --agent %s check: a new user has no unmigrated finding" % agent,
              "unmigrated" not in out, (rc, out, err))


def test_migration_locks(tmp):
    import notes_config
    import reflect_lock
    import shared_store
    b = project_box(tmp, "mig")
    saved = {k: os.environ.get(k) for k in ("HOME", "SESSION_NOTES_CONFIG", "SESSION_NOTES_AGENT")}
    os.environ.update(HOME=b.home, SESSION_NOTES_CONFIG=b.cfg)
    os.environ.pop("SESSION_NOTES_AGENT", None)
    try:
        paths = shared_store._global_reflect_paths(shared_store._global_cfg())
        check("fixture: two agents' state locks", len(paths) == 2 and all(p.startswith(b.home) for p in paths), paths)
        # another session (a reflect) holds one agent's state lock
        res = reflect_lock.acquire_all("other", "other", os.getpid(), "shell", paths=[paths[1]])
        check("fixture: the other session took a state lock", res == "acquired", res)
        stage = os.path.join(os.path.dirname(b.pshared), ".migrating-" + os.path.basename(b.pshared))
        os.makedirs(stage)
        w(os.path.join(stage, "marker"), "another migration's staging\n")
        rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
        check("a migration while a reflect holds a lock is refused, clearly",
              rc != 0 and "reflect lock held" in err, (rc, out, err))
        check("the refusal did not touch another run's staging directory", os.path.isfile(os.path.join(stage, "marker")))
        check("nothing was installed", not os.path.exists(b.pshared))
        reflect_lock.release_all("other", "other", paths=[paths[1]])
        shutil.rmtree(stage)
        # the locks are held for the whole migration, and released after it
        seen = {}
        real = shared_store._do_migrate

        def spy(cfg, scope, labels, over, *a, **k):
            seen["held"] = [_held(p) for p in paths]
            seen["scope_store"] = scope["store"]
            rc_ = real(cfg, scope, labels, over, *a, **k)
            seen["held_after"] = [_held(p) for p in paths]
            return rc_

        def _held(p):
            return os.path.lexists(p)

        shared_store._do_migrate = spy
        try:
            ns = type("A", (), {"scope": "pilot", "label": None, "claude_store": None, "codex_store": None})()
            with contextlib.redirect_stdout(io.StringIO()):
                rc = shared_store.cmd_migrate(ns, "retry")
        finally:
            shared_store._do_migrate = real
        check("project migration holds both agents' state locks while it runs",
              rc == 0 and seen.get("held") == [True, True] and seen.get("held_after") == [True, True], (rc, seen))
        check("... and releases them afterwards", not any(os.path.lexists(p) for p in paths))
        check("the scope was resolved inside the locks", seen.get("scope_store") == b.pshared, seen)
        check("migration paths sit under the sandbox", b.under(tg.snap(b.home).keys()))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_manifest_only_store(tmp):
    """B1: an old Claude store holding only the scope manifest is NOT content (build() skips it)."""
    b = project_box(tmp, "b1", extra='manifest = "MANIFEST_PATH"\n', seed=False)
    w(b.cfg, r(b.cfg).replace("MANIFEST_PATH", os.path.join(b.pold_claude, "reflect-scope.md")))
    w(os.path.join(b.pold_claude, "reflect-scope.md"), "# scope manifest\n")
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("a scope whose old store holds only its manifest is not refused", rc == 0 and "migrate" not in out + err,
          (rc, out, err))
    b.run(RL, "release", "--scope", "pilot", agent="claude")
    rc, out, err = b.run(BB, "--agent", "codex", "check")
    check("... and boot_budget reports no unmigrated finding for it", "unmigrated" not in out, out)
    rc, text, out, err = hook_text(b, "codex_session_start.py", b.project, "codex")
    check("... and the boot hook is silent about migration", "migrate --scope" not in text, text)
    # one predicate: a real memory file next to the manifest does count
    c = project_box(tmp, "b1b", extra='manifest = "MANIFEST_PATH"\n', seed=False)
    w(c.cfg, r(c.cfg).replace("MANIFEST_PATH", os.path.join(c.pold_claude, "reflect-scope.md")))
    w(os.path.join(c.pold_claude, "reflect-scope.md"), "# scope manifest\n")
    w(os.path.join(c.pold_claude, "fact.md"), "---\nname: fact\n---\nfact\n")
    rc, out, err = c.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("a memory file beside the manifest makes the scope unmigrated", rc != 0 and "migrate" in out + err,
          (rc, out, err))
    c.run(RL, "release", "--scope", "pilot", agent="claude")


def test_fresh_record(tmp):
    """B2a + N2: a fresh store gets its record at the first write; identical-no-record is recorded."""
    f = project_box(tmp, "fresh-rec", scope="fresh", seed=False)
    rc, out, err = f.run(RL, "acquire", "--scope", "fresh", agent="claude")
    f.run(RL, "release", "--scope", "fresh", agent="claude")
    check("a writer on a store with nothing to copy records it (MIGRATED-FROM.txt)",
          rc == 0 and os.path.isfile(os.path.join(f.pshared, "MIGRATED-FROM.txt")), (rc, out, err))
    w(os.path.join(f.pold_claude, "stray.md"), "---\nname: stray\n---\nstray\n")
    rc, out, err = f.run(RL, "acquire", "--scope", "fresh", agent="codex")
    f.run(RL, "release", "--scope", "fresh", agent="codex")
    check("a later stray write to an old path does not lock the recorded store out",
          rc == 0 and "migrate" not in out + err, (rc, out, err))
    with Commit(f, f.project) as c:
        c.run(["stage", "--store", "project", "--file", "x.md", "--base", "absent"], BODY)
        rc, out, err = c.run(["commit"])
        check("... nor a Codex commit", rc == 0 and os.path.isfile(os.path.join(f.pshared, "x.md")), (rc, out, err))
    # N2: identical content, record missing
    b = project_box(tmp, "n2")
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    os.unlink(os.path.join(b.pshared, "MIGRATED-FROM.txt"))
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("fixture: a store identical to the merge but without a record is refused", rc != 0, (rc, out, err))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("migrate on it writes the record instead of only saying already migrated",
          rc == 0 and os.path.isfile(os.path.join(b.pshared, "MIGRATED-FROM.txt")), (rc, out, err))
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("... and writes work again", rc == 0, (rc, out, err))
    b.run(RL, "release", "--scope", "pilot", agent="claude")


def test_forked_recovery(tmp):
    """B2b: a store written before its migration is recoverable with --include-existing, never overwritten."""
    b = project_box(tmp, "fork")
    w(os.path.join(b.pshared, "solo.md"), "---\nname: solo\n---\nonly in the shared store\n")
    w(os.path.join(b.pshared, "fact.md"), "---\nname: fact\n---\nDIFFERENT from the old store\n")
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("the refusal of a forked store names the --include-existing command",
          rc != 0 and "migrate --scope pilot --include-existing" in out + err, (rc, out, err))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("plain migrate on it refuses and names --include-existing", rc == 2 and "--include-existing" in err, (rc, err))
    before = tg.snap(b.pshared)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--include-existing")
    check("--include-existing refuses a same-name file that differs, listing it",
          rc == 2 and "fact.md" in err and "will not overwrite" in err, (rc, out, err))
    check("... and changed nothing", tg.snap(b.pshared) == before)
    os.unlink(os.path.join(b.pshared, "fact.md"))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--include-existing")
    check("with the conflict resolved it migrates", rc == 0, (rc, out, err))
    check("the shared store's own file survived byte for byte",
          r(os.path.join(b.pshared, "solo.md")).endswith("only in the shared store\n"))
    check("the old stores' files landed and the record exists",
          os.path.isfile(os.path.join(b.pshared, "fact.md")) and os.path.isfile(os.path.join(b.pshared, "MIGRATED-FROM.txt")))
    check("the previous shared folder was kept aside, not deleted",
          any(n.startswith(".before-migrate-") for n in os.listdir(os.path.dirname(b.pshared))))
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("writes work after the recovery", rc == 0, (rc, out, err))
    b.run(RL, "release", "--scope", "pilot", agent="claude")


def test_pasteable_command(tmp):
    """N1: the printed command works as pasted when Codex never had a store folder."""
    import subprocess
    b = project_box(tmp, "paste")
    shutil.rmtree(b.pold_codex)
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    text = out + err
    line = next((ln for ln in text.splitlines() if "Run: " in ln), "")
    cmd = line.split("Run: ", 1)[1] if line else ""
    check("the refusal carries --codex-store for an agent that never had a store", "--codex-store" in cmd, text)
    p = subprocess.run(["sh", "-c", cmd], env=dict(b.env, TMPDIR=tmp), capture_output=True, text=True, cwd=b.home)
    check("pasting the printed command succeeds", p.returncode == 0, (p.returncode, p.stdout, p.stderr))
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("... and unblocks the writer", rc == 0, (rc, out, err))
    b.run(RL, "release", "--scope", "pilot", agent="claude")


def test_recovery_nits(tmp):
    """Follow-up nits on the recovery path: the boot_budget command, the stand-in record, a record-only
    destination, two recoveries in one second, an old store file that is not UTF-8."""
    import shared_store
    # N7: boot_budget prints the SAME pasteable command as the refusal (forked store, Codex store absent)
    b = project_box(tmp, "n7")
    shutil.rmtree(b.pold_codex)
    w(os.path.join(b.pshared, "solo.md"), "---\nname: solo\n---\nonly in the shared store\n")
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    line = next((ln for ln in out.splitlines() if "unmigrated" in ln), "")
    check("N7: boot_budget names --codex-store and --include-existing like the refusal does",
          "--codex-store" in line and "--include-existing" in line, out + err)
    # N8: the pasted stand-in folder is not recorded as an old store
    standin = os.path.join(tmp, "n7-empty-standin")
    os.makedirs(standin)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--codex-store", standin, "--include-existing")
    rec = r(os.path.join(b.pshared, "MIGRATED-FROM.txt")) if os.path.isfile(os.path.join(b.pshared, "MIGRATED-FROM.txt")) else ""
    check("N8: migrate with an empty stand-in succeeds", rc == 0, out + err)
    check("N8: the record does not name the stand-in folder as an old store",
          "n7-empty-standin" not in rec and "(none: an empty stand-in was used)" in rec, rec)
    # N9: a destination that holds only its record, then a file appears in an old store
    f = project_box(tmp, "n9", scope="fresh", seed=False)
    os.makedirs(f.pold_codex)
    rc, out, err = f.run(RL, "acquire", "--scope", "fresh", agent="claude")
    f.run(RL, "release", "--scope", "fresh", agent="claude")
    w(os.path.join(f.pold_claude, "later.md"), "---\nname: later\n---\nlater\n")
    rc, out, err = f.run(SS, "migrate", "--scope", "fresh", "--include-existing")
    check("N9: --include-existing on a record-only store migrates (no second refusal)",
          rc == 0 and os.path.isfile(os.path.join(f.pshared, "later.md")), (rc, out, err))
    # N10: two recoveries in the same second do not collide on the kept folder
    g = project_box(tmp, "n10")
    saved = {k: os.environ.get(k) for k in ("HOME", "SESSION_NOTES_CONFIG", "SESSION_NOTES_AGENT")}
    os.environ.update(HOME=g.home, SESSION_NOTES_CONFIG=g.cfg)
    os.environ.pop("SESSION_NOTES_AGENT", None)
    real_time = shared_store.time.time
    try:
        shared_store.time.time = lambda: 1700000000.0
        ns = type("A", (), {"scope": "pilot", "label": None, "claude_store": None, "codex_store": None,
                            "include_existing": True})()
        rcs = []
        for i in (1, 2):
            w(os.path.join(g.pshared, "solo%d.md" % i), "---\nname: solo%d\n---\nx\n" % i)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                try:
                    rcs.append(shared_store.cmd_migrate(ns, "retry"))
                except Exception as exc:  # noqa: BLE001  (the unfixed code raises OSError here)
                    rcs.append(repr(exc))
    finally:
        shared_store.time.time = real_time
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    kept = sorted(n for n in os.listdir(os.path.dirname(g.pshared)) if n.startswith(".before-migrate-"))
    check("N10: two same-second recoveries both succeed and keep two folders", rcs == [0, 0] and len(kept) == 2,
          (rcs, kept))
    # N12: a non-UTF-8 .md in an old store refuses with text, never a traceback
    h = project_box(tmp, "n12")
    with open(os.path.join(h.pold_claude, "bad.md"), "wb") as fh:
        fh.write(b"\xff\xfe not utf-8\n")
    rc, out, err = h.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("N12: acquire refuses (rc 4) without a traceback", rc == 4 and "Traceback" not in out + err, (rc, out, err))
    rc, out, err = h.run(SS, "migrate", "--scope", "pilot")
    check("N12: migrate says which file is not valid UTF-8, no traceback",
          rc != 0 and "bad.md" in err and "not valid UTF-8" in err and "Traceback" not in err, (rc, out, err))
    rc, out, err = h.run(BB, "--agent", "claude", "check")
    check("N12: boot_budget check reports the store, no traceback", "Traceback" not in out + err and rc != 2, (rc, out, err))
    check("N-recovery: everything written sits under the sandbox",
          all(x.under(tg.snap(x.home).keys()) for x in (b, f, g, h)))


def main():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-default-deny-"))
    real_home = os.environ.get("HOME")
    try:
        for fn in (test_codex_commit_refuses, test_reflect_lock_refuses, test_global_denied, test_boot_hooks,
                   test_boot_budget, test_migration_locks, test_manifest_only_store,
                   test_fresh_record, test_forked_recovery, test_pasteable_command, test_recovery_nits):
            fn(tmp)
    finally:
        if real_home is not None:
            os.environ["HOME"] = real_home
        shutil.rmtree(tmp, ignore_errors=True)
    print("%d failed" % len(tg.FAILS) if tg.FAILS else "all ok")
    return 1 if tg.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
