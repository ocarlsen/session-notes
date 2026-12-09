#!/usr/bin/env python3
"""setup_claude.py -- the two edits install.sh offers to make, each only on a yes.

    setup_claude.py hooks     --settings PATH --json HOOKS_JSON [--env KEY=VALUE ...] [--yes]
    setup_claude.py claude-md --file PATH --snippet PATH [--yes]
    setup_claude.py --selftest

`hooks` merges a {"Event": [entry, ...]} block into the "hooks" object of a Claude Code
settings.json. An entry whose command is already registered for that event is left alone,
so running it twice adds nothing. Each --env KEY=VALUE goes into settings.json's "env" object,
which Claude Code sets for every session; a KEY already set to another value is left as it is
and reported. `claude-md` appends the snippet to a CLAUDE.md unless its
first line is already there.

Each one shows what it would change and asks "[y/N]" (no answer means no). --yes answers yes
for scripted installs. Before writing, the current file is copied to <file>.bak-session-notes
and the new content replaces it atomically. A settings.json that is not valid JSON is an
error that names the file: it is never overwritten. On a no, the block is printed for a
by-hand merge instead.
"""
import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

BACKUP = ".bak-session-notes"

# The Claude hooks install.sh registers: ONE table. install.sh builds HOOKS_JSON from it
# (`hooks-json`) and nightly_check's hook_registration check reads it, so the two cannot drift.
# (event, matcher or None, command tail under the checkout, optional). optional = a missing one
# is never a finding. Every install adds them now, but installs from before that lack them, so a
# missing one must not become a nightly finding.
CLAUDE_HOOKS = (
    ("SessionStart", None, "hooks/session_pane_registry.py", False),
    ("SessionStart", None, "bin/live.py hook", False),
    ("SessionStart", "startup|resume", "hooks/launch_warning.py", False),
    ("UserPromptSubmit", None, "hooks/session_pane_registry.py", False),
    ("UserPromptSubmit", None, "hooks/session_bus_hook.py", False),
    ("UserPromptSubmit", None, "hooks/merge_consent.py", False),
    ("UserPromptSubmit", None, "hooks/time_sense.py", True),
    ("Stop", None, "hooks/session_pane_registry.py", False),
    ("Stop", None, "hooks/session_bus_hook.py", False),
    ("Notification", "idle_prompt", "hooks/session_pane_registry.py", False),
    ("PreToolUse", "Edit|Write|MultiEdit|NotebookEdit|Bash", "hooks/checkout_guard.py", False),
    ("PreToolUse", "Edit|Write|MultiEdit|Bash", "hooks/resume_size_guard.py", False),
    ("PostToolUse", "Write|Edit", "hooks/em_dash_guard.py", True),
)


def script_basename(command):
    """The script a hook command runs: the first word ending .py or .sh, as a basename."""
    for w in str(command).split():
        if w.endswith((".py", ".sh")):
            return os.path.basename(w)
    return None


def expected_claude_hooks(optional=False):
    """[(event, script basename)] every install registers (plus the optional ones when
    optional). One entry per distinct pair."""
    out = []
    for event, _m, path, opt in CLAUDE_HOOKS:
        pair = (event, script_basename(path))
        if (optional or not opt) and pair not in out:
            out.append(pair)
    return out


def hooks_json(shown, include_all=False):
    """The HOOKS_JSON text install.sh passes on, in the layout it always had: one compact entry
    per line under each event. `shown` is the checkout path as written into commands."""
    events = {}
    for event, matcher, path, opt in CLAUDE_HOOKS:
        if opt and not include_all:
            continue
        hook = {"type": "command", "command": "python3 %s/%s" % (shown, path)}
        entry = {"matcher": matcher, "hooks": [hook]} if matcher else {"hooks": [hook]}
        events.setdefault(event, []).append("    " + json.dumps(entry))
    return "{\n" + ",\n".join('  "%s": [\n%s\n  ]' % (e, ",\n".join(v))
                              for e, v in events.items()) + "\n}"


def tilde(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def commands(entry):
    return [h.get("command", "") for h in entry.get("hooks", []) if isinstance(h, dict)]


def merge_hooks(settings, block):
    """(new settings, [(event, matcher, command), ...] added). Never mutates the input."""
    out = json.loads(json.dumps(settings))
    hooks = out.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" in settings.json is not an object')
    added = []
    for event, entries in block.items():
        have = hooks.setdefault(event, [])
        if not isinstance(have, list):
            raise ValueError('"hooks.%s" in settings.json is not a list' % event)
        known = {(e.get("matcher", ""), c) for e in have if isinstance(e, dict) for c in commands(e)}
        for entry in entries:
            new = [c for c in commands(entry) if (entry.get("matcher", ""), c) not in known]
            if not new:
                continue
            have.append(entry)
            for c in new:
                known.add((entry.get("matcher", ""), c))
                added.append((event, entry.get("matcher", ""), c))
    return out, added


def merge_env(settings, env):
    """(new settings, [(key, value) added], [(key, current) kept because it differs])."""
    out = json.loads(json.dumps(settings))
    if not env:
        return out, [], []
    cur = out.setdefault("env", {})
    if not isinstance(cur, dict):
        raise ValueError('"env" in settings.json is not an object')
    added, kept = [], []
    for key, value in env:
        if key not in cur:
            cur[key] = value
            added.append((key, value))
        elif cur[key] != value:
            kept.append((key, cur[key]))
    return out, added, kept


def write_atomic(path, text):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    if os.path.exists(path):
        shutil.copy2(path, path + BACKUP)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".setup_claude.")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        # Keep the file's own mode; a new file gets the usual 0644 less the umask (mkstemp is 0600).
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        else:
            mask = os.umask(0)
            os.umask(mask)
            os.chmod(tmp, 0o644 & ~mask)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def ask(question, yes):
    if yes:
        print(question + " [y/N] y")
        return True
    try:
        return input(question + " [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        print()
        return False


def cmd_hooks(args):
    block = json.loads(args.json)
    try:
        with open(args.settings) as fh:
            raw = fh.read()
        settings = json.loads(raw) if raw.strip() else {}
    except FileNotFoundError:
        settings = {}
    except ValueError as exc:
        print("setup_claude: %s is not valid JSON (%s); not touching it." % (args.settings, exc), file=sys.stderr)
        return 2
    env = [tuple(kv.split("=", 1)) for kv in args.env or []]
    try:
        merged, added = merge_hooks(settings, block)
        merged, env_added, env_kept = merge_env(merged, env)
    except ValueError as exc:
        print("setup_claude: %s: %s; not touching it." % (args.settings, exc), file=sys.stderr)
        return 2
    for key, current in env_kept:
        print("env %s is already %s in %s; leaving it." % (key, current, tilde(args.settings)))
    if not added and not env_added:
        print("Hooks: all already in %s." % tilde(args.settings))
        return 0
    print("Hooks to add to %s:" % tilde(args.settings))
    rows = [(event + ("(%s)" % matcher if matcher else ""), command) for event, matcher, command in added]
    rows += [("env", "%s=%s" % (key, tilde(value))) for key, value in env_added]
    width = max(len(label) for label, _ in rows)
    for label, text in rows:
        print("  %-*s  %s" % (width, label, text))
    if ask("Add them?", args.yes):
        write_atomic(args.settings, json.dumps(merged, indent=2) + "\n")
        what = []
        if added:
            what.append("%d hook%s" % (len(added), "" if len(added) == 1 else "s"))
        what += [key for key, _ in env_added]
        print("Added %s%s." % (" and ".join(what), " (backup: %s)" % tilde(args.settings + BACKUP)
                                if os.path.exists(args.settings + BACKUP) else ""))
    else:
        print('Skipped. To add them by hand, merge this into "hooks":')
        print(json.dumps(block, indent=2))
        if env_added:
            print('and this into "env":')
            print(json.dumps(dict(env_added), indent=2))
    return 0


# Lines of CLAUDE.snippet.md in older versions: only lines that are known snippet wording may be rewritten.
OLD_SNIPPET_LINES = (
    '- Hand a task to a new session: handoff_session --name NAME --prompt "the task".',
    "  Never type into a session that already exists.",
    "- Who is running, who launched whom, what a session shows: session_peers [--tree | --peek NAME | --me]",
    "- bcast is the user's command, never yours: it types into other sessions as them.",
    # the first send wording (resolved a BIN directory at run time)
    '- Message another live session: python3 BIN/session_bus.py send --to NAME "text" (BIN is the bin',
    '  directory `wt` is linked from: dirname "$(readlink -f "$(command -v wt)")"). session_peers lists NAMEs.',
)
SEND_LINE = re.compile(r'^- Message another live session: python3 \S+/bin/session_bus\.py send --to NAME "text" '
                       r'\(session_peers lists NAMEs\)\.$')


def refresh_section(args, current, snippet, first):
    """The session-notes section is already in CLAUDE.md: bring it to the current rendered snippet.
    Strict: only the heading plus the consecutive lines after it that are known snippet wording (current,
    older, or the send line naming another checkout) may be rewritten. The span stops at the first other
    line, and nothing past it is touched (user lines, the global-store block). An unknown line sitting
    among known ones is never removed: the change is shown and left to the user."""
    lines = current.splitlines(keepends=True)
    bare = [ln.rstrip("\r\n") for ln in lines]
    known = set(snippet.splitlines()) | set(OLD_SNIPPET_LINES)
    is_known = lambda t: t in known or bool(SEND_LINE.match(t))
    start = bare.index(first)
    end = start + 1
    while end < len(lines) and is_known(bare[end]):
        end += 1
    old, new = bare[start:end], snippet.splitlines()
    if old == new:
        print("CLAUDE.md: %s already has the current %r section." % (tilde(args.file), first))
        return 0
    # a known line further down the same section (before the next heading) means an unknown line sits inside it
    stray = []
    for k in range(end, len(lines)):
        if bare[k].startswith("#"):
            break
        if is_known(bare[k]) and bare[k] != first:
            stray.append(bare[k])
    diff = "".join("  %s\n" % ln for ln in difflib.unified_diff(old, new, "current", "new", lineterm="", n=1))
    if stray:
        print("CLAUDE.md: %s has an edited %r section: an unrecognised line sits among the snippet lines, so "
              "nothing was changed." % (tilde(args.file), first))
        print("The snippet lines it would replace and what would replace them:")
        print(diff, end="")
        print("Edit the section by hand to match the new lines.")
        return 0
    print("CLAUDE.md: %s has an older %r section. Change:" % (tilde(args.file), first))
    print(diff, end="")
    if ask("Update it?", args.yes):
        write_atomic(args.file, "".join(lines[:start]) + snippet + "".join(lines[end:]))
        print("Updated (backup: %s)." % tilde(args.file + BACKUP))
    else:
        print("Skipped. Paste the new lines over the old section by hand.")
    return 0


def cmd_claude_md(args):
    import rules_block  # the one home of the {SESSION_BUS} rendering
    snippet = rules_block.snippet_text(args.snippet).rstrip("\n") + "\n"
    first = snippet.splitlines()[0]
    try:
        with open(args.file) as fh:
            current = fh.read()
    except FileNotFoundError:
        current = ""
    if first in current.splitlines():
        return refresh_section(args, current, snippet, first)
    print("Lines to add to %s, so Claude knows the commands:" % tilde(args.file))
    print("".join("  " + line + "\n" for line in snippet.splitlines()), end="")
    if ask("Add them?", args.yes):
        sep = "" if not current or current.endswith("\n\n") else ("\n" if current.endswith("\n") else "\n\n")
        write_atomic(args.file, current + sep + snippet)
        print("Added.")
    else:
        print("Skipped. Paste them into any CLAUDE.md by hand.")
    return 0


def selftest():
    fails = []

    def check(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    block = {"SessionStart": [{"hooks": [{"type": "command", "command": "python3 ~/sn/hooks/reg.py"}]}],
             "Notification": [{"matcher": "idle_prompt", "hooks": [{"type": "command", "command": "python3 ~/sn/hooks/reg.py"}]}]}
    mine = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "mine.sh"}]}]}, "model": "opus"}
    merged, added = merge_hooks(mine, block)
    check("adds each new command", len(added) == 2)
    check("keeps the user's own hooks and settings",
          merged["model"] == "opus" and merged["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "mine.sh")
    check("does not mutate its input", len(mine["hooks"]) == 1)
    again, added2 = merge_hooks(merged, block)
    check("a second run adds nothing", added2 == [] and again == merged)
    _, other = merge_hooks({"hooks": {"Notification": [{"matcher": "permission_prompt",
                                                         "hooks": [{"command": "python3 ~/sn/hooks/reg.py"}]}]}}, block)
    check("same command under another matcher still counts as new", ("Notification", "idle_prompt", "python3 ~/sn/hooks/reg.py") in other)
    e1, ea, ek = merge_env({"env": {"KEEP": "1"}}, [("SESSION_NOTES", "/x/sn")])
    check("env: a new key is added, others kept", ea == [("SESSION_NOTES", "/x/sn")] and e1["env"]["KEEP"] == "1")
    e2, ea2, ek2 = merge_env(e1, [("SESSION_NOTES", "/x/sn")])
    check("env: a second run adds nothing", ea2 == [] and ek2 == [] and e2 == e1)
    e3, ea3, ek3 = merge_env(e1, [("SESSION_NOTES", "/elsewhere")])
    check("env: a different existing value is kept and reported",
          e3["env"]["SESSION_NOTES"] == "/x/sn" and ek3 == [("SESSION_NOTES", "/x/sn")] and ea3 == [])
    try:
        merge_hooks({"hooks": []}, block)
        check("a non-object hooks is refused", False)
    except ValueError:
        check("a non-object hooks is refused", True)

    with tempfile.TemporaryDirectory() as d:
        sp = os.path.join(d, "settings.json")
        with open(sp, "w") as fh:
            json.dump(mine, fh)
        a = argparse.Namespace(settings=sp, json=json.dumps(block), env=["SESSION_NOTES=/x/sn"], yes=True)
        cmd_hooks(a)
        with open(sp) as fh:
            on_disk = json.load(fh)
        check("hooks: written on a yes, with a backup", len(on_disk["hooks"]["SessionStart"]) == 2 and os.path.exists(sp + BACKUP))
        check("hooks: env written with them", on_disk.get("env", {}).get("SESSION_NOTES") == "/x/sn")
        with open(sp, "w") as fh:
            fh.write("{broken")
        check("hooks: invalid JSON is refused, file untouched", cmd_hooks(a) == 2 and open(sp).read() == "{broken")
        sys.stdin, saved = open(os.devnull), sys.stdin
        try:
            np = os.path.join(d, "none.json")
            cmd_hooks(argparse.Namespace(settings=np, json=json.dumps(block), env=None, yes=False))
            check("hooks: no answer means no, nothing written", not os.path.exists(np))
            cp = os.path.join(d, "CLAUDE.md")
            with open(cp, "w") as fh:
                fh.write("# mine\n")
            sn = os.path.join(d, "snippet.md")
            with open(sn, "w") as fh:
                fh.write("## Session tools (session-notes)\n- a line\n")
            cmd_claude_md(argparse.Namespace(file=cp, snippet=sn, yes=False))
            check("claude-md: no answer means no", open(cp).read() == "# mine\n")
        finally:
            sys.stdin = saved
        cmd_claude_md(argparse.Namespace(file=cp, snippet=sn, yes=True))
        text = open(cp).read()
        check("claude-md: appended after a blank line", text == "# mine\n\n## Session tools (session-notes)\n- a line\n")
        cmd_claude_md(argparse.Namespace(file=cp, snippet=sn, yes=True))
        check("claude-md: a second run adds nothing", open(cp).read() == text)
        os.chmod(cp, 0o640)
        write_atomic(cp, text + "x\n")
        check("an existing file keeps its mode", (os.stat(cp).st_mode & 0o777) == 0o640)
        fresh = os.path.join(d, "fresh.md")
        write_atomic(fresh, "a\n")
        check("a new file is not left 0600", (os.stat(fresh).st_mode & 0o777) != 0o600)
    # a re-install refreshes only the snippet's own lines, renders {SESSION_BUS}, keeps everything else
    import rules_block
    with tempfile.TemporaryDirectory() as d:
        sn = os.path.join(rules_block.REPO, "CLAUDE.snippet.md")
        want_cmd = rules_block.session_bus_cmd(rules_block.REPO)
        cur = rules_block.snippet_text(sn)
        cur = cur.rstrip("\n") + "\n"
        head = cur.splitlines()[0] + "\n"
        old5 = head + "".join(ln + "\n" for ln in (
            '- Hand a task to a new session: handoff_session --name NAME --prompt "the task".',
            "  Never type into a session that already exists.",
            "- Who is running, who launched whom, what a session shows: session_peers [--tree | --peek NAME | --me]",
            "- bcast is the user's command, never yours: it types into other sessions as them."))
        cp = os.path.join(d, "CLAUDE.md")
        args = argparse.Namespace(file=cp, snippet=sn, yes=True)
        top, bot = "# mine\nmy own line\n\n", "\n## My notes\n- keep me\n"
        user = "Always use pnpm, never npm.\n@~/notes/prefs.md\n"
        gblock = ("<!-- session-notes:global-store:begin (install.sh rewrites this block; edit outside it) -->\n"
                  "@~/store/MEMORY.md\n<!-- session-notes:global-store:end -->\n")

        def put(text):
            with open(cp, "w") as fh:
                fh.write(text)

        def run():
            cmd_claude_md(args)
            return open(cp).read()

        put(top + old5 + bot)
        text = run()
        check("claude-md refresh: an old section is upgraded to the current one, user lines untouched",
              text == top + cur + bot and want_cmd + " send" in text and "{SESSION_BUS}" not in text)
        check("claude-md refresh: the old file is kept as a backup", open(cp + BACKUP).read() == top + old5 + bot)
        check("claude-md refresh: a second run changes nothing", run() == text)
        put(top + cur.replace(want_cmd, "python3 /old/checkout/bin/session_bus.py") + bot)
        check("claude-md refresh: a section naming another checkout gets the current path", run() == top + cur + bot)
        put(top + old5.rstrip("\n"))
        check("claude-md refresh: a section at EOF is refreshed", run() == top + cur)
        put(top + old5 + user)
        text = run()
        check("claude-md refresh: user lines with no heading right under the section survive byte-identical",
              text == top + cur + user)
        check("claude-md refresh: ... and a second run is a no-op", run() == text)
        put(top + old5 + gblock)
        text = run()
        check("claude-md refresh: the global-store block right under the section survives", text == top + cur + gblock)
        check("claude-md refresh: ... and a second run is a no-op", run() == text)
        put(top + cur + user + gblock)
        check("claude-md refresh: a current section with user lines and the block below is left alone",
              run() == top + cur + user + gblock)
        edited = old5.replace("  Never type", "  MY EDIT: never type")
        put(top + edited + bot)
        before = open(cp).read()
        after = run()
        check("claude-md refresh: an unknown line inside the section means no write", after == before == top + edited + bot)
        mid = old5.splitlines(keepends=True)
        mid.insert(2, "my own rule in the middle\n")
        put(top + "".join(mid) + bot)
        before = open(cp).read()
        check("claude-md refresh: an unknown line among the known ones means no write", run() == before)
        # the install.sh paste path: `rules_block.py snippet --file` prints the rendered text
        out = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "rules_block.py"),
                              "snippet", "--file", sn], capture_output=True, text=True)
        check("snippet paste path: rendered, no token", out.returncode == 0 and "{SESSION_BUS}" not in out.stdout
              and want_cmd + " send" in out.stdout)
    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


def main(argv=None):
    if argv is None and "--selftest" in sys.argv[1:]:
        return selftest()
    ap = argparse.ArgumentParser(description="Make the two edits install.sh offers, each only on a yes.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("hooks")
    h.add_argument("--settings", required=True)
    h.add_argument("--json", required=True)
    h.add_argument("--env", action="append", metavar="KEY=VALUE")
    h.add_argument("--yes", action="store_true")
    j = sub.add_parser("hooks-json", help="print the hooks block install.sh registers")
    j.add_argument("--shown", required=True)
    j.add_argument("--all", action="store_true")
    c = sub.add_parser("claude-md")
    c.add_argument("--file", required=True)
    c.add_argument("--snippet", required=True)
    c.add_argument("--yes", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "hooks-json":
        print(hooks_json(args.shown, args.all))
        return 0
    return cmd_hooks(args) if args.cmd == "hooks" else cmd_claude_md(args)


if __name__ == "__main__":
    sys.exit(main())
