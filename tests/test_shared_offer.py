#!/usr/bin/env python3
"""The SessionStart shared-store offer (hooks/launch_warning.py, shared_store.offer_line).

A session in a configured scope that does not use the shared store gets a line offering it, for
both agents, only when every condition holds (see shared_store.offer_line): plain words for the user
(Claude's systemMessage), the same words plus the exact commands for the model (additionalContext;
Codex has only that). A blocked eligible scope is not silent: the line says what blocks it. Every case runs under a
temp HOME with its own config; written paths are asserted to sit under the sandbox. No install.sh,
no API key, no claude/codex CLI."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_global_store as tg  # noqa: E402
from test_global_store import BIN, HOOKS, Box, check, w  # noqa: E402

SS = os.path.join(BIN, "shared_store.py")
HOOK = os.path.join(HOOKS, "launch_warning.py")
MARK = "keeps separate Claude and Codex memory"
HOWTO = "docs/tools.md#turn-on-the-shared-store-for-a-project"


def plan_cmd(ctx):
    """The plan command out of the model text ('Preview: <cmd>. ...'), or ''."""
    if "Preview: " not in ctx:
        return ""
    rest = ctx.split("Preview: ", 1)[1]
    return rest.split(". Migrate after", 1)[0] if ". Migrate after" in rest else rest.split(". Not now: ", 1)[0]
AGENTS = ("claude", "codex")


def says_empty(ctx):
    """True when the offer's words say "empty". File paths are left out: the text names the checkout
    and the sandbox, and either folder can have the word in its name (#347)."""
    return "empty" in re.sub(r"""'/[^']*'|"/[^"]*"|/\S+""", "", ctx)


def scope_box(tmp, name, scope_extra="", cfg_extra="", seed=True, scope="pilot", claude=True, codex=True):
    """A Box with one scope (not opted in unless scope_extra says so); old stores seeded unless told."""
    import notes_config
    b = Box(tmp, name, claude=claude, codex=codex)
    project = os.path.join(b.home, scope)
    os.makedirs(project)
    w(b.cfg, '%s[[scopes]]\nname = "%s"\nroot = "%s"\n%s' % (cfg_extra, scope, project, scope_extra))
    slug = notes_config.encode_project_dir(project)
    b.project = project
    b.pold_claude = os.path.join(b.claude, "projects", notes_config.claude_project_dir(project), "memory")
    b.pold_codex = os.path.join(b.codex, "session-notes", "projects", slug)
    if seed:
        w(os.path.join(b.pold_claude, "RESUME.md"), "# RESUME\n\n- claude project line\n")
        w(os.path.join(b.pold_claude, "fact.md"), "---\nname: fact\n---\nfact\n")
        w(os.path.join(b.pold_codex, "RESUME.md"), "# RESUME\n\n- codex project line\n")
    return b


def hook(b, agent, cwd=None):
    """-> (rc, additionalContext, systemMessage, raw out, err) of launch_warning for a session in cwd."""
    rc, out, err = b.run(HOOK, agent=agent, cwd=b.home, stdin=json.dumps({"cwd": cwd or b.project}))
    ctx = msg = ""
    if out.strip():
        data = json.loads(out)
        ctx = data["hookSpecificOutput"]["additionalContext"]
        msg = data.get("systemMessage", "")
    return rc, ctx, msg, out, err


def shown(b, agent, cwd=None):
    rc, ctx, msg, out, err = hook(b, agent, cwd)
    return rc == 0 and MARK in ctx and err == ""


def silent(b, agent, cwd=None):
    rc, ctx, msg, out, err = hook(b, agent, cwd)
    return rc == 0 and out.strip() == "" and err == ""


def test_offer_shown(tmp):
    b = scope_box(tmp, "shown")
    before = tg.snap(b.home)
    for agent in AGENTS:
        rc, ctx, msg, out, err = hook(b, agent)
        check("%s: the offer is shown for an eligible scope" % agent, rc == 0 and MARK in ctx and err == "", out + err)
        check("%s: the model text names the scope, preview, migrate and decline commands and the how-to" % agent,
              "(pilot)" in ctx and "shared_store.py plan --scope pilot" in ctx and "shared_store.py migrate --scope pilot" in ctx
              and "shared_store.py decline --scope pilot" in ctx and os.path.join(BIN, "shared_store.py") in ctx
              and HOWTO in ctx, ctx)
        if agent == "claude":
            check("claude: systemMessage is ONE plain line, no python command, no how-to path",
                  msg.count("\n") == 0 and MARK in msg and "(pilot)" in msg and "ask me to migrate pilot" in msg
                  and "Not now: ask me to skip it" in msg and "python3" not in msg and "shared_store.py" not in msg
                  and HOWTO not in msg and ctx.startswith(msg), msg)
        else:
            check("codex: no systemMessage; additionalContext carries the plain line AND the commands",
                  not msg and ctx.startswith("This project (pilot) " + "keeps") and "ask me to migrate pilot" in ctx, out)
        check("%s: no em dash in the output" % agent, chr(0x2014) not in out)
    check("the offer wrote nothing at all (no store, no state)", tg.snap(b.home) == before)
    sub = os.path.join(b.project, "docs")
    os.makedirs(sub)
    check("a subfolder of the scope gets the offer too", all(shown(b, a, sub) for a in AGENTS))
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


def test_says_empty(tmp):
    check("says_empty: the offer's own wording counts", says_empty("both are empty, so there is nothing to copy"), "")
    check("says_empty: a path with the word does not (bare, double and single quoted)",
          not says_empty("""python3 /w/x-empty/bin/a.py plan --claude-store "/t/my empty/s" '/w/an empty b/c' now"""), "")


def test_offer_empty_stores(tmp):
    b = scope_box(tmp, "empty", seed=False)
    check("a scope with no old content is still offered the shared store", all(shown(b, a) for a in AGENTS))
    half = scope_box(tmp, "half", seed=False)
    w(os.path.join(half.pold_claude, "RESUME.md"), "# RESUME\n\n- only claude ever ran here\n")
    check("a scope where only one agent ever ran is offered too (the other store is an empty side)",
          all(shown(half, a) for a in AGENTS))
    check("the empty-store offer wrote nothing outside the sandbox", b.under(tg.snap(b.home).keys())
          and half.under(tg.snap(half.home).keys()))


def test_offer_silent_cases(tmp):
    on = scope_box(tmp, "optedin", scope_extra="shared_store = true\n", seed=False)
    check("silent when the scope already has shared_store = true", all(silent(on, a) for a in AGENTS))
    iso = scope_box(tmp, "isolated", scope_extra='live = "none"\n')
    check("silent for an isolated scope (live = none)", all(silent(iso, a) for a in AGENTS))
    own = scope_box(tmp, "own", scope_extra='live = "own"\nlive_file = "%s"\n' % "live.md")
    check("offered to a live = own scope (its feed is its own, its store may still be shared)",
          all(shown(own, a) for a in AGENTS))
    off = scope_box(tmp, "off", scope_extra="shared_store_offer = false\n")
    check("silent with shared_store_offer = false", all(silent(off, a) for a in AGENTS))
    on_t = scope_box(tmp, "offtrue", scope_extra="shared_store_offer = true\n")
    check("control: shared_store_offer = true still offers", all(shown(on_t, a) for a in AGENTS))
    b = scope_box(tmp, "outside")
    out_dir = os.path.join(b.home, "elsewhere")
    os.makedirs(out_dir)
    check("silent outside every scope", all(silent(b, a, out_dir) for a in AGENTS))
    check("everything written sits under the sandbox",
          all(x.under(tg.snap(x.home).keys()) for x in (on, iso, own, off, on_t, b)))


def test_offer_decline(tmp):
    b = scope_box(tmp, "decline")
    path = os.path.join(b.home, ".local", "state", "session-notes", "shared", "shared-store-declines.json")
    rc, out, err = b.run(SS, "decline", "--scope", "pilot")
    check("decline exits 0 and says what it did", rc == 0 and "declined" in out and "undecline" in out, out + err)
    check("the decline is a JSON file in the shared state dir, keyed by the scope root",
          os.path.isfile(path) and os.path.realpath(b.project) in json.load(open(path)), path)
    check("the decline is not in any memory store",
          not os.path.exists(os.path.join(os.path.dirname(b.shared), "pilot")) and b.under([path]))
    check("silent after decline, both agents", all(silent(b, a) for a in AGENTS))
    rc, out, err = b.run(SS, "decline", "--scope", "pilot")
    check("declining twice is fine", rc == 0 and silent(b, "claude"), out + err)
    rc, out, err = b.run(SS, "undecline", "--scope", "pilot")
    check("undecline exits 0 and says what it did", rc == 0 and "restored" in out, out + err)
    check("shown again after undecline, both agents", all(shown(b, a) for a in AGENTS))
    rc, out, err = b.run(SS, "undecline", "--scope", "pilot")
    check("undecline of a scope that was not declined is a no-op", rc == 0 and "not declined" in out, out + err)
    rc, out, err = b.run(SS, "decline", "--scope", "nope")
    check("decline of an unknown scope exits 2 with a message", rc == 2 and "unknown scope" in err, (rc, out, err))
    rc, out, err = b.run(SS, "undecline", "--scope", "nope")
    check("undecline of an unknown scope exits 2 with a message", rc == 2 and "unknown scope" in err, (rc, out, err))
    # an unreadable decline file reads as declined, and never crashes the session
    w(path, "{not json")
    check("an unreadable decline file means declined (silent), no crash", all(silent(b, a) for a in AGENTS))
    rc, out, err = b.run(SS, "decline", "--scope", "pilot")
    check("decline refuses to overwrite an unreadable file and says so", rc == 2 and "unreadable" in err, (rc, out, err))
    os.unlink(path)
    check("with the bad file gone the offer is back", all(shown(b, a) for a in AGENTS))
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


def test_offer_pack_fit(tmp):
    big = "# RESUME\n\n" + "".join("- a long in-flight line number %03d %s\n" % (i, "x" * 80) for i in range(60))
    snug = scope_box(tmp, "fit", cfg_extra="[agent]\ncodex_boot_bytes = 700\n")
    w(os.path.join(snug.pold_claude, "RESUME.md"), big)
    for agent in AGENTS:
        rc, ctx, msg, out, err = hook(snug, agent)
        check("%s: a merged RESUME that a small Codex pack would cut: a blocked line, not silence" % agent,
              rc == 0 and err == "" and MARK in ctx and "too big for Codex's boot pack" in ctx and "RESUME.md" in ctx
              and "limit 700 bytes" in ctx and "Ask me to trim that and migrate pilot" in ctx
              and "shared_store.py plan --scope pilot" in ctx and HOWTO in ctx, (out, err))
        check("%s: the blocked line is plain for the user (Claude only)" % agent,
              agent == "codex" or (msg.count("\n") == 0 and "python3" not in msg and "too big" in msg), msg)
    roomy = scope_box(tmp, "roomy")
    w(os.path.join(roomy.pold_claude, "RESUME.md"), big)
    check("control: the same content under the default pack is offered", all(shown(roomy, a) for a in AGENTS))
    before = tg.snap(snug.home)
    hook(snug, "codex")
    check("the fit check wrote nothing and created no shared store",
          tg.snap(snug.home) == before and not os.path.exists(os.path.join(os.path.dirname(snug.shared), "pilot")))
    bad = scope_box(tmp, "badsrc")
    w(os.path.join(bad.pold_claude, "subdir", "note.md"), "a subfolder is NOT MIGRATED\n")
    for agent in AGENTS:
        rc, ctx, msg, out, err = hook(bad, agent)
        check("%s: a build problem (a subfolder in an old store) gets a blocked line naming it, not silence" % agent,
              rc == 0 and err == "" and MARK in ctx and "sharing is blocked: 1 problem" in ctx and "subdir" in ctx
              and "not a top-level .md file" in ctx and "Ask me to fix that and migrate pilot" in ctx
              and "shared_store.py plan --scope pilot" in ctx, (out, err))
        check("%s: the blocked line shows no python command to the user (Claude only)" % agent,
              agent == "codex" or (msg.count("\n") == 0 and "python3" not in msg and "subdir" in msg), msg)
    stray = scope_box(tmp, "stray")
    w(os.path.join(stray.pold_claude, "RESUME.md.bak-2026-12-01"), "an old backup\n")
    ctx = hook(stray, "codex")[1]
    check("a stray RESUME.md.bak-* file in an old store blocks with a line, not silence",
          MARK in ctx and "RESUME.md.bak-2026-12-01" in ctx and "sharing is blocked" in ctx, ctx)
    check("everything written sits under the sandbox", all(x.under(tg.snap(x.home).keys()) for x in (snug, roomy)))


def test_offer_command_works(tmp):
    # one agent only: the Preview command is the pasteable builder's form and `plan` exits 0 as printed
    half = scope_box(tmp, "cmd-half", seed=False)
    w(os.path.join(half.pold_claude, "RESUME.md"), "# RESUME\n\n- only claude ever ran here\n")
    for agent in AGENTS:
        ctx = hook(half, agent)[1]
        cmd = plan_cmd(ctx)
        check("%s: the one-store offer names a plan command with a fresh --codex-store" % agent,
              " plan --scope pilot" in cmd and '--codex-store "$(mktemp -d)"' in cmd and "--claude-store" not in cmd, ctx)
        p = subprocess.run(["sh", "-c", cmd], env=dict(half.env, TMPDIR=tmp), capture_output=True, text=True, cwd=half.home)
        check("%s: running the offered command for real exits 0" % agent, p.returncode == 0, (p.returncode, p.stdout, p.stderr))
    other = scope_box(tmp, "cmd-half2", seed=False)
    w(os.path.join(other.pold_codex, "RESUME.md"), "# RESUME\n\n- only codex ever ran here\n")
    ctx = hook(other, "codex")[1]
    cmd = plan_cmd(ctx)
    p = subprocess.run(["sh", "-c", cmd], env=dict(other.env, TMPDIR=tmp), capture_output=True, text=True, cwd=other.home)
    check("a Codex-only scope gets a --claude-store form that exits 0", '--claude-store "$(mktemp -d)"' in cmd and p.returncode == 0,
          (cmd, p.returncode, p.stdout, p.stderr))
    # both seeded: plain command
    both = scope_box(tmp, "cmd-both")
    ctx = hook(both, "claude")[1]
    cmd = plan_cmd(ctx)
    p = subprocess.run(["sh", "-c", cmd], env=both.env, capture_output=True, text=True, cwd=both.home)
    check("a scope with both stores gets the plain plan command and it exits 0",
          "--claude-store" not in cmd and "--codex-store" not in cmd and p.returncode == 0, (cmd, p.stdout, p.stderr))
    # nothing to copy: no plan/migrate command at all, settings-line and shared_store = true instead, decline kept
    empty = scope_box(tmp, "cmd-empty", seed=False)
    for agent in AGENTS:
        ctx = hook(empty, agent)[1]
        check("%s: the empty-scope offer says nothing to copy, has no plan or migrate command, keeps decline" % agent,
              "nothing to copy" in ctx and "shared_store = true" in ctx and "settings-line --scope pilot" in ctx
              and " plan " not in ctx and " migrate " not in ctx and "decline --scope pilot" in ctx and HOWTO in ctx
              and "ask me to turn on the shared store for pilot" in ctx, ctx)
    cmd = ctx.split("run: ", 1)[1].split(". Not now", 1)[0]
    before = open(empty.cfg).read()
    p0 = subprocess.run(["sh", "-c", cmd], env=empty.env, capture_output=True, text=True, cwd=empty.home)
    check("control: settings-line refuses until the scope is opted in", p0.returncode == 2, (p0.returncode, p0.stderr))
    w(empty.cfg, before + "shared_store = true\n")  # the step the line tells the user to do first
    p = subprocess.run(["sh", "-c", cmd], env=empty.env, capture_output=True, text=True, cwd=empty.home)
    check("after opting in, the printed settings-line command exits 0", p.returncode == 0 and "autoMemoryDirectory" in p.stdout,
          (cmd, p.returncode, p.stdout, p.stderr))
    check("everything written sits under the sandbox", all(x.under(tg.snap(x.home).keys()) for x in (half, other, both, empty)))


def test_offer_custom_store(tmp):
    def custom_box(name, resume, extra=""):
        cust = os.path.join(tmp, name + "-custom")
        b = scope_box(tmp, name, scope_extra='store = "%s"\n' % cust, cfg_extra=extra, seed=False)
        b.custom = cust
        if resume is not None:
            w(os.path.join(cust, "RESUME.md"), resume)
        return b

    b = custom_box("cust", "# RESUME\n\n- the custom store line\n")
    for agent in AGENTS:
        ctx = hook(b, agent)[1]
        cmd = plan_cmd(ctx)
        check("%s: a custom-store scope is NOT told its stores are empty" % agent, MARK in ctx and not says_empty(ctx), ctx)
        check("%s: the offered plan command pre-fills --claude-store with the custom folder" % agent,
              ' plan --scope pilot' in cmd and '--claude-store "%s"' % b.custom in cmd and "dropping" in ctx, ctx)
        p = subprocess.run(["sh", "-c", cmd], env=dict(b.env, TMPDIR=tmp), capture_output=True, text=True, cwd=b.home)
        check("%s: running the offered custom-store command exits 0 and reads the custom store" % agent,
              p.returncode == 0 and "source claude: %s (1 files)" % b.custom in p.stdout, (cmd, p.stdout, p.stderr))
    big = "# RESUME\n\n" + "".join("- a long in-flight line number %03d %s\n" % (i, "x" * 80) for i in range(60))
    snug = custom_box("cust-fit", big, extra="[agent]\ncodex_boot_bytes = 700\n")
    for agent in AGENTS:
        ctx = hook(snug, agent)[1]
        check("%s: the CUSTOM store's RESUME cut by a small Codex pack: a blocked line, not silence" % agent,
              MARK in ctx and "too big for Codex's boot pack" in ctx and "RESUME.md" in ctx
              and '--claude-store "%s"' % snug.custom in ctx, ctx)
    roomy = custom_box("cust-roomy", big)
    check("control: the same custom store under the default pack is offered", all(shown(roomy, a) for a in AGENTS))
    empty = custom_box("cust-empty", None)
    ctx = hook(empty, "claude")[1]
    check("an empty custom store gets the empty variant that says to drop `store`",
          "nothing to copy" in ctx and "drop its `store` key" in ctx and " plan " not in ctx, ctx)
    # D1: a custom folder never created, Codex has memory: the offer prints and its command exits 0
    gone = custom_box("cust-gone", None)
    w(os.path.join(gone.pold_codex, "RESUME.md"), "# RESUME\n\n- codex line\n")
    for agent in AGENTS:
        ctx = hook(gone, agent)[1]
        cmd = plan_cmd(ctx)
        p = subprocess.run(["sh", "-c", cmd], env=dict(gone.env, TMPDIR=tmp), capture_output=True, text=True, cwd=gone.home)
        check("%s: a missing custom folder with Codex memory: offer shown, command exits 0" % agent,
              MARK in ctx and cmd and p.returncode == 0, (ctx, p.returncode, p.stdout, p.stderr))
    # D2: empty custom folder while the default Claude store has content: silent, never "empty"
    d2 = custom_box("cust-d2", None)
    os.makedirs(d2.custom)
    w(os.path.join(d2.pold_claude, "RESUME.md"), "# RESUME\n\n- default claude line\n")
    check("empty custom store plus a default Claude store with content: silent (both agents)",
          all(silent(d2, a) for a in AGENTS))
    # both custom and default hold content: silent
    d3 = custom_box("cust-d3", "# RESUME\n\n- custom line\n")
    w(os.path.join(d3.pold_claude, "RESUME.md"), "# RESUME\n\n- default claude line\n")
    check("custom and default Claude stores both with content: silent (both agents)",
          all(silent(d3, a) for a in AGENTS))
    # `store` names the default Claude folder itself: ONE old store, so the offer stays
    same = custom_box("cust-same", None)
    os.makedirs(same.pold_claude)
    w(same.cfg, open(same.cfg).read().replace(same.custom, same.pold_claude))
    same.custom = same.pold_claude
    w(os.path.join(same.pold_claude, "RESUME.md"), "# RESUME\n\n- default claude line\n")
    check("`store` set to the default Claude folder with content: offered (both agents)",
          all(shown(same, a) for a in AGENTS))
    # an earlier custom store the ledger recorded still has content, then `store` moves: silent
    moved = custom_box("cust-moved", "# RESUME\n\n- first custom line\n")
    check("control: the first custom store is offered", shown(moved, "claude"))
    second = os.path.join(tmp, "cust-moved-second")
    w(os.path.join(second, "RESUME.md"), "# RESUME\n\n- second custom line\n")
    w(moved.cfg, open(moved.cfg).read().replace(moved.custom, second))
    check("a recorded earlier custom store with content, then `store` moves: silent (both agents)",
          all(silent(moved, a) for a in AGENTS))
    check("everything written sits under the sandbox",
          all(x.under(tg.snap(x.home).keys()) for x in (b, snug, roomy, empty, gone, d2, d3, same, moved)))


def test_offer_dropped_store_key(tmp):
    """`store` dropped after a session recorded the custom store: the offer never says "empty" while any
    old Claude store holds memory, and never prints a failing or placeholder command."""
    def dropped_box(name, with_default=False):
        cust = os.path.join(tmp, name + "-custom")
        b = scope_box(tmp, name, scope_extra='store = "%s"\n' % cust, seed=False)
        b.custom = cust
        w(os.path.join(cust, "RESUME.md"), "# RESUME\n\n- the recorded custom line\n")
        if with_default:
            w(os.path.join(b.pold_claude, "RESUME.md"), "# RESUME\n\n- default claude line\n")
        hook(b, "claude")   # a session with `store` set records the custom store in the ledger
        ledger = os.path.join(b.home, ".local", "state", "session-notes", "shared", "custom-stores.json")
        check("%s: control, the custom store is in the ledger" % name,
              os.path.isfile(ledger) and cust in open(ledger).read(), ledger)
        w(b.cfg, open(b.cfg).read().replace('store = "%s"\n' % cust, ""))
        return b

    cmd_of = plan_cmd

    one = dropped_box("drop-one")
    for agent in AGENTS:
        rc, ctx, msg, out, err = hook(one, agent)
        cmd = cmd_of(ctx)
        check("%s: recorded store with content, `store` dropped: never 'empty', no placeholder" % agent,
              rc == 0 and err == "" and not says_empty(ctx) and "nothing to copy" not in ctx
              and "<the one folder" not in ctx and (out.strip() == "" or cmd), (out, err))
        p = subprocess.run(["sh", "-c", cmd], env=dict(one.env, TMPDIR=tmp), capture_output=True, text=True, cwd=one.home) if cmd else None
        check("%s: the offered plan command exits 0 and reads the recorded store" % agent,
              p is not None and p.returncode == 0 and "source claude: %s (1 files)" % one.custom in p.stdout,
              (cmd, p and p.stdout, p and p.stderr))
    both = dropped_box("drop-both", with_default=True)
    check("recorded store AND default Claude store with content, `store` dropped: silent (both agents)",
          all(silent(both, a) for a in AGENTS))
    # two custom stores recorded for one root (store moved once), then `store` dropped: silent, never
    # a command pre-filled with either of them
    two = dropped_box("drop-two")
    second = os.path.join(tmp, "drop-two-second")
    w(os.path.join(second, "RESUME.md"), "# RESUME\n\n- the second custom line\n")
    w(two.cfg, open(two.cfg).read() + 'store = "%s"\n' % second)
    hook(two, "claude")   # records the second custom store too
    w(two.cfg, open(two.cfg).read().replace('store = "%s"\n' % second, ""))
    led = open(os.path.join(two.home, ".local", "state", "session-notes", "shared", "custom-stores.json")).read()
    check("control: both custom stores are in the ledger and `store` is gone",
          two.custom in led and second in led and "store =" not in open(two.cfg).read(), led)
    check("two recorded stores with content, `store` dropped: silent (both agents)",
          all(silent(two, a) for a in AGENTS))
    check("everything written sits under the sandbox", all(x.under(tg.snap(x.home).keys()) for x in (one, both, two)))


def test_offer_ledger_corrupt(tmp):
    """An unreadable ledger on a scope with no migration record: one line naming the ledger, never silence."""
    b = scope_box(tmp, "corrupt")
    ledger = os.path.join(b.home, ".local", "state", "session-notes", "shared", "custom-stores.json")
    check("control: the scope is offered before the ledger is corrupted", all(shown(b, a) for a in AGENTS))
    w(ledger, "{not json")
    check("fixture: the corrupt ledger sits under the sandbox", b.under([ledger]))
    for agent in AGENTS:
        rc, ctx, msg, out, err = hook(b, agent)
        check("%s: corrupt ledger, no migration record: a line naming the ledger, no offer command" % agent,
              rc == 0 and err == "" and ledger in ctx and "unreadable" in ctx and "Fix or delete" in ctx
              and " plan --scope " not in ctx and MARK not in ctx, (out, err))
        check("%s: the ledger line shows to the user too" % agent,
              agent == "codex" or ledger in msg, msg)
    check("declining silences the ledger line too",
          b.run(SS, "decline", "--scope", "pilot", agent="claude", cwd=b.home)[0] == 0
          and all(silent(b, a) for a in AGENTS))


def test_offer_ledger_warn_quiet(tmp):
    """recorded_conflict warns on stderr about an unreadable ledger on a migrated scope; the offer never does."""
    import contextlib
    import io
    import notes_config
    sys.path.insert(0, BIN)
    import shared_store
    b = scope_box(tmp, "quiet")
    os.environ["HOME"] = b.home
    cfg = notes_config.load(b.cfg, env={"SESSION_NOTES_AGENT": "claude"})
    scope = cfg["scopes"][0]
    w(os.path.join(scope["store"], shared_store.MIGRATION_MANIFEST), "Merged by shared_store.py migrate from:\n")
    w(shared_store.ledger_path(cfg), "{not json")
    check("fixture: the corrupt ledger and the manifest sit under the sandbox",
          b.under([shared_store.ledger_path(cfg), scope["store"]]))
    loud = io.StringIO()
    with contextlib.redirect_stderr(loud):
        shared_store.recorded_conflict(cfg, scope, None)
    check("control: recorded_conflict warns by default", "WARN the custom-store ledger" in loud.getvalue(), loud.getvalue())
    quiet = io.StringIO()
    with contextlib.redirect_stderr(quiet):
        shared_store.recorded_conflict(cfg, scope, None, quiet=True)
        shared_store.offer_line(cfg, b.project)
    check("quiet=True and the offer path emit no warning", quiet.getvalue() == "", quiet.getvalue())


def test_offer_single_agent(tmp):
    only_claude = scope_box(tmp, "sa-claude", codex=False, seed=False)  # seeding would create ~/.codex
    w(os.path.join(only_claude.pold_claude, "RESUME.md"), "# RESUME\n\n- claude line\n")
    only_codex = scope_box(tmp, "sa-codex", claude=False, seed=False)
    w(os.path.join(only_codex.pold_codex, "RESUME.md"), "# RESUME\n\n- codex line\n")
    empty = scope_box(tmp, "sa-empty", seed=False, codex=False)
    for label, b in (("a Claude-only machine", only_claude), ("a Codex-only machine", only_codex),
                     ("a Claude-only machine, empty stores", empty)):
        check("silent on %s, both agents' hooks" % label, all(silent(b, a) for a in AGENTS))
    rc, out, err = only_claude.run(SS, "global-state")
    check("fixture: the same box is `single-agent` for global-state (one shared check)", out.strip() == "single-agent", out + err)
    ok = scope_box(tmp, "sa-both")
    check("control: with both homes the offer shows", all(shown(ok, a) for a in AGENTS))
    check("everything written sits under the sandbox", all(x.under(tg.snap(x.home).keys()) for x in (only_claude, only_codex, empty, ok)))


def test_offer_with_warning(tmp):
    b = scope_box(tmp, "nested")
    nested = os.path.join(b.project, "checkout")
    os.makedirs(os.path.join(nested, "sub"))
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "init", "-q", nested], check=True)
    for agent in AGENTS:
        rc, ctx, msg, out, err = hook(b, agent, os.path.join(nested, "sub"))
        lines = ctx.split("\n")
        check("%s: a nested checkout under an eligible scope prints the warning, then the offer (model text first line)" % agent,
              rc == 0 and len(lines) >= 2 and "may not load here" in lines[0] and MARK in lines[1], (out, err))
        if agent == "claude":
            ul = msg.split("\n")
            check("claude: the user sees exactly two lines, the warning and the plain offer",
                  len(ul) == 2 and "may not load here" in ul[0] and MARK in ul[1] and "python3" not in msg, msg)
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


def test_offer_config(tmp):
    import notes_config
    for label, val in (("a string", '"no"'), ("an int", "0"), ("a list", "[]")):
        b = scope_box(tmp, "cfg-" + label.replace(" ", ""), scope_extra="shared_store_offer = %s\n" % val)
        os.environ["HOME"] = b.home
        try:
            notes_config.load(b.cfg, env={"SESSION_NOTES_AGENT": "claude"})
            got = None
        except notes_config.ConfigError as exc:
            got = str(exc)
        check("shared_store_offer as %s is a ConfigError naming the key" % label,
              got is not None and "shared_store_offer must be true or false" in got, got)
    b = scope_box(tmp, "cfg-ok", scope_extra="shared_store_offer = false\n")
    os.environ["HOME"] = b.home
    cfg = notes_config.load(b.cfg, env={"SESSION_NOTES_AGENT": "claude"})
    d = scope_box(tmp, "cfg-default")
    os.environ["HOME"] = d.home
    cfg2 = notes_config.load(d.cfg, env={"SESSION_NOTES_AGENT": "claude"})
    check("shared_store_offer loads as a bool, default true",
          cfg["scopes"][0]["shared_store_offer"] is False and cfg2["scopes"][0]["shared_store_offer"] is True)


def main():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-shared-offer-"))
    real_home = os.environ.get("HOME")
    try:
        for fn in (test_says_empty, test_offer_shown, test_offer_empty_stores, test_offer_silent_cases, test_offer_decline,
                   test_offer_pack_fit, test_offer_command_works, test_offer_custom_store,
                   test_offer_dropped_store_key, test_offer_ledger_corrupt, test_offer_ledger_warn_quiet, test_offer_single_agent, test_offer_with_warning, test_offer_config):
            fn(tmp)
    finally:
        if real_home is not None:
            os.environ["HOME"] = real_home
        shutil.rmtree(tmp, ignore_errors=True)
    print("%d failed" % len(tg.FAILS) if tg.FAILS else "all ok")
    return 1 if tg.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
