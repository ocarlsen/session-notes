#!/usr/bin/env python3
"""The SessionStart shared-store offer (hooks/launch_warning.py, shared_store.offer_line).

A session in a configured scope that does not use the shared store gets ONE line offering it, for
both agents, only when every condition holds (see shared_store.offer_line). Every case runs under a
temp HOME with its own config; written paths are asserted to sit under the sandbox. No install.sh,
no API key, no claude/codex CLI."""
import json
import os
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
AGENTS = ("claude", "codex")


def scope_box(tmp, name, scope_extra="", cfg_extra="", seed=True, scope="pilot"):
    """A Box with one scope (not opted in unless scope_extra says so); old stores seeded unless told."""
    import notes_config
    b = Box(tmp, name)
    project = os.path.join(b.home, scope)
    os.makedirs(project)
    w(b.cfg, '%s[[scopes]]\nname = "%s"\nroot = "%s"\n%s' % (cfg_extra, scope, project, scope_extra))
    slug = notes_config.encode_project_dir(project)
    b.project = project
    b.pold_claude = os.path.join(b.claude, "projects", slug, "memory")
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
        check("%s: it is ONE line naming the scope, a preview command and a decline command" % agent,
              ctx.count("\n") == 0 and "(pilot)" in ctx and "shared_store.py plan --scope pilot" in ctx
              and "shared_store.py decline --scope pilot" in ctx and os.path.join(BIN, "shared_store.py") in ctx, ctx)
        check("%s: systemMessage only for Claude" % agent, (msg == ctx) == (agent == "claude") and (agent == "claude" or not msg), out)
        check("%s: no em dash in the line" % agent, chr(0x2014) not in ctx)
    check("the offer wrote nothing at all (no store, no state)", tg.snap(b.home) == before)
    sub = os.path.join(b.project, "docs")
    os.makedirs(sub)
    check("a subfolder of the scope gets the offer too", all(shown(b, a, sub) for a in AGENTS))
    check("everything written sits under the sandbox", b.under(tg.snap(b.home).keys()))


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
    check("silent for an isolated scope (live = own)", all(silent(own, a) for a in AGENTS))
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
    check("silent when the merged RESUME would be cut or dropped by a small Codex pack (both agents)",
          all(silent(snug, a) for a in AGENTS))
    roomy = scope_box(tmp, "roomy")
    w(os.path.join(roomy.pold_claude, "RESUME.md"), big)
    check("control: the same content under the default pack is offered", all(shown(roomy, a) for a in AGENTS))
    before = tg.snap(snug.home)
    silent(snug, "codex")
    check("the fit check wrote nothing and created no shared store",
          tg.snap(snug.home) == before and not os.path.exists(os.path.join(os.path.dirname(snug.shared), "pilot")))
    bad = scope_box(tmp, "badsrc")
    w(os.path.join(bad.pold_claude, "subdir", "note.md"), "a subfolder is NOT MIGRATED\n")
    check("silent when build reports a problem (a subfolder in an old store is not migratable)",
          all(silent(bad, a) for a in AGENTS))
    check("everything written sits under the sandbox", all(x.under(tg.snap(x.home).keys()) for x in (snug, roomy)))


def test_offer_command_works(tmp):
    # one agent only: the Preview command is the pasteable builder's form and `plan` exits 0 as printed
    half = scope_box(tmp, "cmd-half", seed=False)
    w(os.path.join(half.pold_claude, "RESUME.md"), "# RESUME\n\n- only claude ever ran here\n")
    for agent in AGENTS:
        ctx = hook(half, agent)[1]
        cmd = ctx.split("Preview: ", 1)[1].split(". Not now: ", 1)[0] if "Preview: " in ctx else ""
        check("%s: the one-store offer names a plan command with a fresh --codex-store" % agent,
              " plan --scope pilot" in cmd and '--codex-store "$(mktemp -d)"' in cmd and "--claude-store" not in cmd, ctx)
        p = subprocess.run(["sh", "-c", cmd], env=dict(half.env, TMPDIR=tmp), capture_output=True, text=True, cwd=half.home)
        check("%s: running the offered command for real exits 0" % agent, p.returncode == 0, (p.returncode, p.stdout, p.stderr))
    other = scope_box(tmp, "cmd-half2", seed=False)
    w(os.path.join(other.pold_codex, "RESUME.md"), "# RESUME\n\n- only codex ever ran here\n")
    ctx = hook(other, "codex")[1]
    cmd = ctx.split("Preview: ", 1)[1].split(". Not now: ", 1)[0] if "Preview: " in ctx else ""
    p = subprocess.run(["sh", "-c", cmd], env=dict(other.env, TMPDIR=tmp), capture_output=True, text=True, cwd=other.home)
    check("a Codex-only scope gets a --claude-store form that exits 0", '--claude-store "$(mktemp -d)"' in cmd and p.returncode == 0,
          (cmd, p.returncode, p.stdout, p.stderr))
    # both seeded: plain command
    both = scope_box(tmp, "cmd-both")
    ctx = hook(both, "claude")[1]
    cmd = ctx.split("Preview: ", 1)[1].split(". Not now: ", 1)[0]
    p = subprocess.run(["sh", "-c", cmd], env=both.env, capture_output=True, text=True, cwd=both.home)
    check("a scope with both stores gets the plain plan command and it exits 0",
          "--claude-store" not in cmd and "--codex-store" not in cmd and p.returncode == 0, (cmd, p.stdout, p.stderr))
    # nothing to copy: no plan/migrate command at all, settings-line and shared_store = true instead, decline kept
    empty = scope_box(tmp, "cmd-empty", seed=False)
    for agent in AGENTS:
        ctx = hook(empty, agent)[1]
        check("%s: the empty-scope offer says nothing to copy, has no plan or migrate command, keeps decline" % agent,
              "nothing to copy" in ctx and "shared_store = true" in ctx and "settings-line --scope pilot" in ctx
              and " plan " not in ctx and " migrate " not in ctx and "decline --scope pilot" in ctx and ctx.count("\n") == 0, ctx)
    cmd = ctx.split("run: ", 1)[1].split(". Not now", 1)[0]
    before = open(empty.cfg).read()
    p0 = subprocess.run(["sh", "-c", cmd], env=empty.env, capture_output=True, text=True, cwd=empty.home)
    check("control: settings-line refuses until the scope is opted in", p0.returncode == 2, (p0.returncode, p0.stderr))
    w(empty.cfg, before + "shared_store = true\n")  # the step the line tells the user to do first
    p = subprocess.run(["sh", "-c", cmd], env=empty.env, capture_output=True, text=True, cwd=empty.home)
    check("after opting in, the printed settings-line command exits 0", p.returncode == 0 and "autoMemoryDirectory" in p.stdout,
          (cmd, p.returncode, p.stdout, p.stderr))
    check("everything written sits under the sandbox", all(x.under(tg.snap(x.home).keys()) for x in (half, other, both, empty)))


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
        for fn in (test_offer_shown, test_offer_empty_stores, test_offer_silent_cases, test_offer_decline,
                   test_offer_pack_fit, test_offer_command_works, test_offer_config):
            fn(tmp)
    finally:
        if real_home is not None:
            os.environ["HOME"] = real_home
        shutil.rmtree(tmp, ignore_errors=True)
    print("%d failed" % len(tg.FAILS) if tg.FAILS else "all ok")
    return 1 if tg.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
