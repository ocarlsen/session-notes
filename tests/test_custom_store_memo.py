#!/usr/bin/env python3
"""A scope that ran with a custom Claude `store` is remembered, so opting in cannot fork it (#189).

A scope must drop its `store` key to set `shared_store = true`, so its old folder sits where no
default path looks. A session that ran on the scope records the folder in the custom-store ledger;
`scope_state` then counts a recorded folder that holds content as an old store. Every case runs
under a temp HOME with its own config, and written paths are asserted to sit under the sandbox."""
import json
import os
import shlex
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_global_store as tg  # noqa: E402
from test_global_store import BIN, HOOKS, Box, check, r, w  # noqa: E402
from test_default_deny import Commit, BODY  # noqa: E402
from shared_store import FILL_IN_FOLDER  # noqa: E402

SS = os.path.join(BIN, "shared_store.py")
RL = os.path.join(BIN, "reflect_lock.py")
BB = os.path.join(BIN, "boot_budget.py")
LAUNCH = os.path.join(HOOKS, "launch_warning.py")
LEDGER = os.path.join(".local", "state", "session-notes", "shared", "custom-stores.json")


def custom_box(tmp, name, scope="pilot", seed=True):
    """A Box whose one scope has a custom Claude store; shared_store is NOT set yet."""
    b = Box(tmp, name)
    b.project = os.path.join(b.home, scope)
    os.makedirs(b.project)
    b.scope = scope
    b.custom = os.path.join(b.home, "elsewhere", scope + "-memory")
    b.ledger = os.path.join(b.home, LEDGER)
    b.cfg_old = '[[scopes]]\nname = "%s"\nroot = "%s"\nstore = "%s"\n' % (scope, b.project, b.custom)
    b.cfg_new = '[[scopes]]\nname = "%s"\nroot = "%s"\nshared_store = true\n' % (scope, b.project)
    import notes_config
    slug = notes_config.encode_project_dir(b.project)
    b.pshared = os.path.join(os.path.dirname(b.shared), slug)
    w(b.cfg, b.cfg_old)
    if seed:
        w(os.path.join(b.custom, "RESUME.md"), "# RESUME\n\n- custom line\n")
        w(os.path.join(b.custom, "fact.md"), "---\nname: fact\n---\nfact\n")
    return b


def session(b):
    """A Claude session starts in the scope: the boot hook runs."""
    payload = json.dumps({"cwd": b.project})
    return b.run(LAUNCH, agent="claude", cwd=b.project, stdin=payload)


def ledger(b):
    """The ledger, as {root: [entry]} (a missing file reads empty, so a red run fails the checks)."""
    class Safe(dict):
        def __getitem__(self, k):
            return dict.get(self, k) or [{"path": None, "consumed": None}, {"path": None, "consumed": None}]
    try:
        return Safe(json.loads(r(b.ledger)))
    except OSError:
        return Safe()


def switch(b):
    w(b.cfg, b.cfg_new)


def test_record_refuse_migrate(tmp):
    b = custom_box(tmp, "flow")
    rc, out, err = session(b)
    hook_out = json.loads(out) if out.strip() else {}
    ctx = hook_out.get("hookSpecificOutput", {}).get("additionalContext", "")
    check("a session on a custom-store scope prints only the offer and records the folder",
          rc == 0 and hook_out.get("systemMessage", "").count("\n") == 0 and ctx.startswith(hook_out.get("systemMessage", "?"))
          and ctx.startswith("This project (pilot) keeps separate") and "python3" not in hook_out.get("systemMessage", "") and '--claude-store "%s"' % b.custom in ctx
          and "is not migrated yet" not in out and os.path.isfile(b.ledger), (rc, out, err))
    entry = ledger(b)[os.path.realpath(b.project)][0]
    check("the ledger entry has path, first_seen, last_seen, consumed=false",
          entry["path"] == b.custom and entry.get("first_seen") and entry.get("last_seen") and entry["consumed"] is False,
          entry)
    switch(b)
    rc, out, err = session(b)
    claude_store = '--claude-store "%s"' % b.custom
    check("the boot line names the recorded folder in --claude-store",
          "shared_store.py migrate --scope pilot" in out and claude_store.replace('"', '\\"') in out, out)
    with Commit(b, b.project) as c:
        c.run(["stage", "--store", "project", "--file", "x.md", "--base", "absent"], BODY)
        rc, out, err = c.run(["commit"])
        check("codex_save commit refuses (exit 2) and pre-fills --claude-store",
              rc == 2 and claude_store in err, (rc, out, err))
        check("the refused commit created no shared store", not os.path.exists(b.pshared))
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("reflect_lock acquire refuses (exit 4) and pre-fills --claude-store",
          rc == 4 and claude_store in out + err, (rc, out, err))
    rc, out, err = b.run(BB, "--agent", "claude", "check")
    check("boot_budget check reports it with the same remedy", rc == 1 and claude_store in out + err, (rc, out, err))
    cmd = [SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", os.path.join(b.home, "empty")]
    os.makedirs(cmd[-1])
    rc, out, err = b.run(*cmd)
    check("migrate with that --claude-store succeeds", rc == 0, (rc, out, err))
    check("the recorded path is consumed", ledger(b)[os.path.realpath(b.project)][0]["consumed"] is True)
    check("the shared store holds the custom folder's files", os.path.isfile(os.path.join(b.pshared, "fact.md")))
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("after migrate the acquire works", rc == 0, (rc, out, err))
    b.run(RL, "release", "--scope", "pilot", agent="claude")
    rc, out, err = session(b)
    check("after migrate the boot is silent and the consumed path stays consumed",
          not out.strip() and ledger(b)[os.path.realpath(b.project)][0]["consumed"] is True, (out, err))
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


def test_empty_or_missing_does_not_block(tmp):
    b = custom_box(tmp, "empty", seed=False)
    session(b)   # records a folder that does not exist yet
    switch(b)
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("a recorded folder that is missing does not block", rc == 0 and "migrate" not in out + err, (rc, out, err))
    b.run(RL, "release", "--scope", "pilot", agent="claude")
    c = custom_box(tmp, "emptied")
    session(c)
    shutil.rmtree(c.custom)
    os.makedirs(c.custom)
    w(os.path.join(c.custom, ".hidden"), "x")
    switch(c)
    rc, out, err = c.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("a recorded folder with no memory files does not block", rc == 0 and "migrate" not in out + err,
          (rc, out, err))
    c.run(RL, "release", "--scope", "pilot", agent="claude")


def test_corrupt_ledger_fails_closed(tmp):
    b = custom_box(tmp, "corrupt")
    session(b)
    w(b.ledger, "{not json")   # w() makes the state dir when no session recorded one
    switch(b)
    rc, out, err = session(b)
    check("a corrupt ledger fails closed at boot, naming the file",
          "custom-stores.json" in out and "unreadable" in out, (out, err))
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("reflect_lock refuses on a corrupt ledger (exit 4), naming the file",
          rc == 4 and "custom-stores.json" in out + err, (rc, out, err))
    check("the corrupt ledger was not overwritten", r(b.ledger) == "{not json")
    # the recording path warns loudly and leaves the file alone
    w(b.cfg, b.cfg_old)
    rc, out, err = session(b)
    check("recording over a corrupt ledger warns on stderr and keeps it",
          "custom-stores.json" in err and r(b.ledger) == "{not json", (out, err))
    # an opted-in scope WITH a migration record is shared whatever the ledger says
    switch(b)
    w(os.path.join(b.pshared, "MIGRATED-FROM.txt"), "done\n")
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("a migrated scope is not blocked by a corrupt ledger", rc == 0, (rc, out, err))
    b.run(RL, "release", "--scope", "pilot", agent="claude")


def test_two_recorded_paths(tmp):
    b = custom_box(tmp, "two")
    session(b)
    other = os.path.join(b.home, "elsewhere", "second")
    w(os.path.join(other, "RESUME.md"), "# RESUME\n\n- second\n")
    w(b.cfg, b.cfg_old.replace(b.custom, other))
    session(b)
    check("the ledger holds both paths", len(dict.get(ledger(b), os.path.realpath(b.project), [])) == 2)
    switch(b)
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("the refusal lists both folders and does not invent a multi-source command",
          rc == 4 and b.custom in out + err and other in out + err and "ONE --claude-store" in out + err
          and '--claude-store "%s"' % b.custom not in out + err, (rc, out, err))
    empty = os.path.join(b.home, "empty2")
    os.makedirs(empty)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", other, "--codex-store", empty)
    check("migrating one of two recorded folders is refused (merge them first) and consumes neither",
          rc != 0 and [e["consumed"] for e in ledger(b)[os.path.realpath(b.project)]] == [False, False],
          (rc, out, err))


def test_never_recorded_is_quiet(tmp):
    b = custom_box(tmp, "never")   # custom folder has content but no session ever recorded it
    switch(b)
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("a never-recorded custom store is the documented limit: writes as before", rc == 0, (rc, out, err))
    b.run(RL, "release", "--scope", "pilot", agent="claude")
    f = custom_box(tmp, "plain", seed=False)
    w(f.cfg, f.cfg_new)
    rc, out, err = session(f)
    check("a scope with no old content has a silent boot and no ledger", not out.strip() and not os.path.exists(f.ledger),
          (out, err))
    with Commit(f, f.project) as c:
        c.run(["stage", "--store", "project", "--file", "x.md", "--base", "absent"], BODY)
        rc, out, err = c.run(["commit"])
        check("and a commit writes as before, no new noise", rc == 0 and "migrate" not in err, (rc, out, err))
    check("still no ledger", not os.path.exists(f.ledger))


def migrate_refused(tmp, name="refuse"):
    """The custom-store box, recorded and switched, nothing migrated yet."""
    b = custom_box(tmp, name)
    session(b)
    switch(b)
    return b


def test_migrate_refuses_left_behind_folder(tmp):
    b = migrate_refused(tmp)
    want = '--claude-store "%s"' % b.custom
    before = tg.snap(b.home)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("migrate without --claude-store refuses, names the folder and the exact command",
          rc != 0 and b.custom in err and want in err, (rc, out, err))
    rc2, out2, err2 = b.run(SS, "migrate", "--scope", "pilot", "--include-existing")
    check("... --include-existing too", rc2 != 0 and want in err2 and "--include-existing" in err2, (rc2, out2, err2))
    check("a refused migrate wrote no shared store", not os.path.exists(b.pshared))
    other = os.path.join(b.home, "unrelated")
    os.makedirs(other)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", other, "--codex-store", other)
    check("migrate with a DIFFERENT --claude-store refuses and names the recorded folder",
          rc != 0 and want in err and not os.path.exists(b.pshared), (rc, out, err))
    rc, out, err = b.run(SS, "plan", "--scope", "pilot")
    check("plan prints the same finding as RED and writes nothing",
          rc == 1 and "PROBLEM" in out and want in out and "RED" in out and not os.path.exists(b.pshared),
          (rc, out, err))
    after = {k: v for k, v in tg.snap(b.home).items() if k not in before}
    check("none of that wrote a file but the lock files", all("reflect.lock" in k or ".lock" in k for k in after), after)
    empty = os.path.join(b.home, "empty")
    os.makedirs(empty)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("the named folder passed as --claude-store still migrates", rc == 0, (rc, out, err))


def test_migrate_refuses_two_and_corrupt(tmp):
    b = migrate_refused(tmp, "refuse-two")
    second = os.path.join(b.home, "elsewhere", "second")
    w(os.path.join(second, "RESUME.md"), "# RESUME\n\n- second\n")
    w(b.cfg, b.cfg_old.replace(b.custom, second))
    session(b)
    switch(b)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", second)
    check("two recorded folders: even passing one refuses, lists both, says merge first",
          rc != 0 and b.custom in err and second in err and "merge" in err and not os.path.exists(b.pshared),
          (rc, out, err))
    rc, out, err = b.run(SS, "plan", "--scope", "pilot")
    check("two recorded folders: plan is RED too", rc == 1 and b.custom in out and second in out, (rc, out, err))
    c = migrate_refused(tmp, "refuse-corrupt")
    w(c.ledger, "{not json")
    rc, out, err = c.run(SS, "migrate", "--scope", "pilot", "--claude-store", c.custom)
    check("a corrupt ledger refuses migrate, naming the file",
          rc != 0 and "custom-stores.json" in err and not os.path.exists(c.pshared), (rc, out, err))


def test_dest_wording_and_once(tmp):
    b = migrate_refused(tmp, "dest")
    empty = os.path.join(b.home, "empty")
    os.makedirs(empty)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    with open(os.path.join(b.pshared, "bad.md"), "wb") as fh:
        fh.write(b"\xff\xfe not utf-8\n")
    os.makedirs(os.path.join(b.pshared, "subdir"))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("N1: a bad file in the shared store is described as not read, not as NOT MIGRATED",
          rc == 0 and "bad.md" in err and "not read" in err and "NOT MIGRATED" not in err, (rc, out, err))
    check("N1: each destination warning prints once", err.count("bad.md") == 1 and err.count("subdir") == 1, err)


def test_collision_wording(tmp):
    import notes_config
    b = Box(tmp, "coll")
    os.environ["HOME"] = b.home
    slug = notes_config.encode_project_dir("/q/2")
    shared_b = os.path.join(b.home, ".local", "share", "session-notes", "stores", slug)
    body = ('[[scopes]]\nname = "A"\nroot = "/q/1"\nstore = "%s"\n'
            '[[scopes]]\nname = "B"\nroot = "/q/2"\nshared_store = true\n' % shared_b)
    try:
        notes_config.load(text=body, env=dict(os.environ, SESSION_NOTES_CONFIG=b.cfg))
        got = "loaded"
    except notes_config.ConfigError as exc:
        got = str(exc)
    check("N3: a `store` on a shared_store scope's store says `store`, not `default store`",
          "scope A's `store` points at scope B's store;" in got and "default store" not in got, got)


def test_stage_survives_dir_removal(tmp):
    b = custom_box(tmp, "stage")
    with Commit(b, b.project) as c:
        import codex_save
        real, state = os.listdir, {"n": 0}

        def racing(path="."):
            if state["n"] == 0 and os.path.basename(str(path)) == os.path.basename(codex_save.queue_dir()):
                state["n"] += 1
                shutil.rmtree(path)   # a concurrent commit removes the empty queue dir after makedirs
            return real(path)
        os.listdir = racing
        try:
            rc, out, err = c.run(["stage", "--store", "project", "--file", "x.md", "--base", "absent"], BODY)
        finally:
            os.listdir = real
        check("N4: a queue dir removed between makedirs and the write is recreated, stage succeeds",
              rc == 0 and state["n"] == 1 and "staged" in out, (rc, out, err, state))


def default_store(b):
    """The scope's default Claude store (what it used before a custom `store` key)."""
    import notes_config
    return os.path.join(b.claude, "projects", notes_config.claude_project_dir(b.project), "memory")


def test_default_store_left_behind(tmp):
    """F3: a recorded folder A plus a default Claude store with content: migrate never leaves one behind."""
    b = migrate_refused(tmp, "f3")
    dflt = default_store(b)
    w(os.path.join(dflt, "native.md"), "---\nname: native\n---\nnative\n")
    empty = os.path.join(b.home, "empty3")
    os.makedirs(empty)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("F3: migrate --claude-store A refuses naming the default store, writes nothing",
          rc == 2 and dflt in err and not os.path.exists(b.pshared), (rc, out, err))
    check("F2: no FOLDER placeholder, and the template says to fill it in",
          "FOLDER" not in err and "<the one folder you merged into>" in err and "fill in" in err, err)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--include-existing")
    check("F3: --include-existing refuses too", rc == 2 and dflt in err and not os.path.exists(b.pshared), (rc, out, err))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--codex-store", empty)
    check("F3: migrate with no --claude-store refuses naming the recorded folder A",
          rc == 2 and b.custom in err and "FOLDER" not in err and not os.path.exists(b.pshared), (rc, out, err))
    rc, out, err = b.run(SS, "plan", "--scope", "pilot", "--claude-store", b.custom)
    check("F3: plan is RED naming the default store", rc == 1 and dflt in out and "FOLDER" not in out, (rc, out, err))
    # F1: merge the default store into A, move it away: the migrate now succeeds
    shutil.copy(os.path.join(dflt, "native.md"), os.path.join(b.custom, "native.md"))
    shutil.move(dflt, dflt + ".moved")
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("F1: after merging into A and moving the other away, migrate --claude-store A succeeds",
          rc == 0 and os.path.isfile(os.path.join(b.pshared, "native.md")), (rc, out, err))
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


def test_consumed_recounts_without_record(tmp):
    """F4: a consumed folder is an old store again once the shared store has no migration record."""
    b = migrate_refused(tmp, "f4")
    empty = os.path.join(b.home, "empty4")
    os.makedirs(empty)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("F4: the first migrate succeeds", rc == 0, (rc, out, err))
    shutil.rmtree(b.pshared)
    claude_store = '--claude-store "%s"' % b.custom
    rc, out, err = b.run(RL, "acquire", "--scope", "pilot", agent="claude")
    check("F4: after deleting the shared store, reflect_lock acquire exits 4 naming A",
          rc == 4 and claude_store in out + err, (rc, out, err))
    b.run(RL, "release", "--scope", "pilot", agent="claude")   # a red run took the lock: free it, never hang
    with Commit(b, b.project) as c:
        c.run(["stage", "--store", "project", "--file", "x.md", "--base", "absent"], BODY)
        rc, out, err = c.run(["commit"])
        check("F4: codex_save commit exits 2 naming A", rc == 2 and claude_store in err, (rc, out, err))
    rc, out, err = session(b)
    check("F4: the boot line names A again", claude_store.replace('"', '\\"') in out, (out, err))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("F4: migrating A again works", rc == 0 and os.path.isfile(os.path.join(b.pshared, "fact.md")), (rc, out, err))


def test_two_folders_merge_and_move(tmp):
    """F1: two recorded folders: merge B into A, move B away, then migrate --claude-store A works."""
    b = migrate_refused(tmp, "f1")
    second = os.path.join(b.home, "elsewhere", "second")
    w(os.path.join(second, "extra.md"), "---\nname: extra\n---\nextra\n")
    w(b.cfg, b.cfg_old.replace(b.custom, second))
    session(b)
    switch(b)
    empty = os.path.join(b.home, "empty1")
    os.makedirs(empty)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("F1: the refusal says to move the others away and has no FOLDER literal",
          rc == 2 and "move the others away" in err and "FOLDER" not in err, (rc, out, err))
    shutil.copy(os.path.join(second, "extra.md"), os.path.join(b.custom, "extra.md"))
    shutil.move(second, second + ".moved")
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("F1: after the merge and the move, migrate --claude-store A succeeds",
          rc == 0 and os.path.isfile(os.path.join(b.pshared, "extra.md")), (rc, out, err))


def test_migrated_scope_corrupt_ledger(tmp):
    """F5b: a migration record wins over a corrupt ledger: no refusal, a warning."""
    b = migrate_refused(tmp, "f5b")
    empty = os.path.join(b.home, "empty5")
    os.makedirs(empty)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("F5b: setup migrate succeeds", rc == 0, (rc, out, err))
    w(b.ledger, "{not json")
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("F5b: migrate on a migrated scope with a corrupt ledger exits 0 with a warning naming the file",
          rc == 0 and "custom-stores.json" in err and "WARN" in err, (rc, out, err))


def test_single_folder_wording_with_wrong_store(tmp):
    """N1: one recorded folder, nothing else with content, a wrong empty --claude-store: single-folder text."""
    b = migrate_refused(tmp, "n1")
    other = os.path.join(b.home, "empty-n1")
    os.makedirs(other)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", other, "--codex-store", other)
    check("N1: a wrong empty --claude-store gets the single-folder text with the concrete command",
          rc == 2 and "has a recorded custom Claude store with content that this migrate would leave behind: %s"
          % b.custom in err and '--claude-store "%s"' % b.custom in err
          and "several" not in err and "fill in" not in err and FILL_IN_FOLDER not in err, (rc, out, err))


def test_rerun_remedy_includes_existing(tmp):
    """N2: migrated from A, the default store gains content: the printed remedy command works verbatim."""
    b = migrate_refused(tmp, "n2")
    empty = os.path.join(b.home, "empty-n2")
    os.makedirs(empty)
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("N2: setup migrate succeeds", rc == 0, (rc, out, err))
    dflt = default_store(b)
    w(os.path.join(dflt, "native.md"), "---\nname: native\n---\nnative\n")
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot", "--claude-store", b.custom, "--codex-store", empty)
    check("N2: the rerun refuses naming the default store", rc == 2 and dflt in err and FILL_IN_FOLDER in err,
          (rc, out, err))
    shutil.copy(os.path.join(dflt, "native.md"), os.path.join(b.custom, "native.md"))
    shutil.move(dflt, dflt + ".moved")
    line = [ln for ln in err.splitlines() if "and run: " in ln][0]
    printed = line.split("and run: ", 1)[1].replace(FILL_IN_FOLDER, b.custom)
    check("N2: the printed command carries --include-existing", "--include-existing" in printed, printed)
    argv = shlex.split(printed)[1:]   # drop python3; the script path is argv[0]
    rc, out, err = b.run(*argv, "--codex-store", empty)
    check("N2: the printed command, run verbatim, does not hit 'already has different content'",
          "already has different content" not in err, (rc, out, err))
    check("N2: ... and it succeeds and the merged file lands in the shared store",
          rc == 0 and os.path.isfile(os.path.join(b.pshared, "native.md")), (rc, out, err))


def main():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-custom-store-"))
    real_home = os.environ.get("HOME")
    try:
        for fn in (test_record_refuse_migrate, test_empty_or_missing_does_not_block,
                   test_corrupt_ledger_fails_closed, test_two_recorded_paths, test_never_recorded_is_quiet,
                   test_migrate_refuses_left_behind_folder, test_migrate_refuses_two_and_corrupt,
                   test_dest_wording_and_once, test_collision_wording, test_stage_survives_dir_removal, test_default_store_left_behind,
                   test_consumed_recounts_without_record, test_two_folders_merge_and_move,
                   test_migrated_scope_corrupt_ledger, test_single_folder_wording_with_wrong_store,
                   test_rerun_remedy_includes_existing):
            fn(tmp)
    finally:
        if real_home is not None:
            os.environ["HOME"] = real_home
        shutil.rmtree(tmp, ignore_errors=True)
    print("%d failed" % len(tg.FAILS) if tg.FAILS else "all ok")
    return 1 if tg.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
