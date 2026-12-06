#!/usr/bin/env python3
"""hook_registration -- does the agent's live config register the hooks install.sh writes?

    python3 hook_registration.py ack add|remove AGENT EVENT SCRIPT   # silence one finding
    python3 hook_registration.py ack list
    python3 hook_registration.py --selftest

nightly_check.py runs `check_kind` for every installed agent. The expected set has ONE home:
Claude's is CLAUDE_HOOKS in setup_claude.py (the table install.sh builds its hooks block from),
Codex's is codex_hooks.desired(). A hook counts as registered when the config has a command for
the same EVENT whose script basename matches, whatever directory it runs from (a copy outside
the checkout is fine). Hooks only `install.sh --all` adds (time_sense, em_dash_guard on Claude)
are optional and never flagged.

A config file that is missing, or holds none of our hooks, means "not installed for this agent"
and is silent (the rule of codex_hooks.global_handler_registered). Output is one line per
problem and nothing when all is registered:
    HOOK claude PreToolUse resume_size_guard.py: not registered in ~/.claude/settings.json (...)
    BLIND claude: cannot read ~/.claude/settings.json (...); hook registration not checked

Someone who deliberately runs an equivalent hook under another name silences one finding with
`ack add claude PreToolUse resume_size_guard.py`. Acks are local state in
<shared_state_dir>/hook-acks.json (`ack remove` undoes it); no config key.
"""
import argparse
import json
import os
import sys
import tempfile

BIN = os.path.dirname(os.path.realpath(__file__))
if BIN not in sys.path:
    sys.path.insert(0, BIN)

import codex_hooks  # noqa: E402
import notes_config  # noqa: E402
import setup_claude  # noqa: E402

ACK_FILE = "hook-acks.json"


def tilde(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def ack_path(cfg):
    return notes_config.shared_state_path(ACK_FILE, cfg=cfg)


def _key(agent, event, script):
    return "%s %s %s" % (agent, event, script)


def load_acks(path):
    """(set of ack keys, problem or None). A missing file is no acks; an unreadable one is a problem."""
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return set(), None
    except (OSError, ValueError) as exc:
        return set(), "%s (%s)" % (type(exc).__name__, getattr(exc, "strerror", None) or exc)
    acks = doc.get("acks") if isinstance(doc, dict) else None
    if not isinstance(acks, list):
        return set(), "not an object with an \"acks\" list"
    return {a for a in acks if isinstance(a, str)}, None


def save_acks(path, acks):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".hook-acks.", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "acks": sorted(acks)}, fh, indent=1)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _claude_registered(doc):
    """{(event, script basename)} a settings.json registers."""
    out = set()
    hooks = doc.get("hooks") if isinstance(doc, dict) else None
    for event, entries in (hooks.items() if isinstance(hooks, dict) else []):
        for e in entries if isinstance(entries, list) else []:
            for h in (e.get("hooks") or []) if isinstance(e, dict) else []:
                base = setup_claude.script_basename(h.get("command", "")) if isinstance(h, dict) else None
                if base:
                    out.add((event, base))
    return out


def _codex_name(cmd):
    """The hook script a Codex command runs: `<launcher> hook NAME` -> NAME.py, else a script path."""
    toks = codex_hooks._split(str(cmd))
    if toks and toks[0] == codex_hooks.PREFIX:
        toks = toks[1:]
    lh = codex_hooks._launcher_hook(toks)
    if lh:
        return lh[1] + ".py"
    for t in toks:
        if t.endswith((".py", ".sh")):
            return os.path.basename(t)
    return None


def _codex_pairs(doc):
    out = []
    hooks = doc.get("hooks") if isinstance(doc, dict) else None
    for event, groups in (hooks.items() if isinstance(hooks, dict) else []):
        for g in groups if isinstance(groups, list) else []:
            for h in (g.get("hooks") or []) if isinstance(g, dict) else []:
                name = _codex_name(h.get("command", "")) if isinstance(h, dict) else None
                if name:
                    out.append((event, name))
    return out


def expected_codex_hooks():
    return _codex_pairs({"hooks": {ev: groups for ev, groups in codex_hooks.desired("session-notes").items()}})


def check_kind(kind, cfg, acks=None):
    """The report lines for one agent kind ([] when every expected hook is registered)."""
    if kind == "claude":
        path = os.path.join(cfg["paths"]["claude_home"], "settings.json")
        expected = setup_claude.expected_claude_hooks()
        how = "install.sh writes it; rerun install or add it by hand"
    else:
        path = os.path.join(cfg["agent"]["codex_home"], "hooks.json")
        expected = []
        for pair in expected_codex_hooks():
            if pair not in expected:
                expected.append(pair)
        how = "install.sh --codex writes it; rerun it, then trust the hook in /hooks"
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        if not isinstance(doc, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        return []   # no config file: session-notes was never installed for this agent
    except (OSError, ValueError) as exc:
        return ["BLIND %s: cannot read %s (%s: %s); hook registration not checked"
                % (kind, tilde(path), type(exc).__name__, getattr(exc, "strerror", None) or exc)]
    if acks is None:
        acks, problem = load_acks(ack_path(cfg))
    else:
        problem = None
    have = _claude_registered(doc) if kind == "claude" else set(_codex_pairs(doc))
    expected_all = expected + ([p for p in setup_claude.expected_claude_hooks(True)] if kind == "claude" else [])
    if not any(base in {b for _e, b in have} for _e2, base in expected_all):
        return []   # none of our hooks in it: not installed for this agent (foreign hooks only)
    lines = []
    if problem:
        lines.append("BLIND %s: cannot read %s (%s); hook acknowledgements ignored"
                     % (kind, tilde(ack_path(cfg)), problem))
    for event, base in expected:
        if (event, base) in have or _key(kind, event, base) in acks:
            continue
        lines.append("HOOK %s %s %s: not registered in %s (%s)" % (kind, event, base, tilde(path), how))
    return lines


def cmd_ack(args):
    try:
        cfg = notes_config.load()
    except notes_config.ConfigError as exc:
        print("hook_registration: bad config: %s" % exc)
        return 1
    path = ack_path(cfg)
    acks, problem = load_acks(path)
    if args.action == "list":
        if problem:
            print("hook_registration: cannot read %s: %s" % (path, problem))
            return 1
        for a in sorted(acks):
            print(a)
        return 0
    if problem:
        print("hook_registration: refusing to overwrite %s: %s" % (path, problem))
        return 1
    key = _key(args.agent, args.event, args.script)
    (acks.add if args.action == "add" else acks.discard)(key)
    save_acks(path, acks)
    print("%s: %s (%s)" % ("acknowledged" if args.action == "add" else "removed", key, path))
    return 0


def selftest():
    import io
    from contextlib import redirect_stdout
    fails = []

    def check(name, cond, detail=None):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond or detail is None else "  %r" % (detail,)))
        if not cond:
            fails.append(name)

    def under(root, path):
        return os.path.realpath(path).startswith(os.path.realpath(root) + os.sep)

    with tempfile.TemporaryDirectory() as d:
        os.environ["HOME"] = d   # belt and braces: nothing below may reach the real HOME
        claude, codex, state = (os.path.join(d, n) for n in ("claude", "codex", "state"))
        os.makedirs(claude)
        os.makedirs(codex)
        conf = os.path.join(d, "config.toml")
        with open(conf, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s"\nstate_dir = "%s"\n[agent]\ncodex_home = "%s"\n'
                     % (claude, state, codex))
        os.environ["SESSION_NOTES_CONFIG"] = conf
        cfg_c = notes_config.load(env=dict(os.environ, SESSION_NOTES_AGENT="claude"))
        cfg_x = notes_config.load(env=dict(os.environ, SESSION_NOTES_AGENT="codex"))
        for p in (claude, codex, ack_path(cfg_c), ack_path(cfg_x)):
            check("path under the temp HOME: %s" % os.path.basename(p), under(d, p))
        check("both agents share one ack file", ack_path(cfg_c) == ack_path(cfg_x))

        sp = os.path.join(claude, "settings.json")

        def write_claude(shown="~/sn", drop=None, replace_dir=None, include_all=False):
            doc = {"hooks": json.loads(setup_claude.hooks_json(shown, include_all))}
            if replace_dir:
                for entries in doc["hooks"].values():
                    for e in entries:
                        for h in e["hooks"]:
                            h["command"] = h["command"].replace(shown, replace_dir)
            if drop:
                for event, entries in doc["hooks"].items():
                    for e in entries:
                        e["hooks"] = [h for h in e["hooks"] if drop not in h["command"]]
                    doc["hooks"][event] = [e for e in entries if e["hooks"]]
            with open(sp, "w") as fh:
                json.dump(doc, fh)

        write_claude()
        check("claude: all registered -> no finding", check_kind("claude", cfg_c) == [])
        write_claude(drop="resume_size_guard.py")
        got = check_kind("claude", cfg_c)
        check("claude: resume_size_guard missing -> one finding naming it",
              len(got) == 1 and got[0].startswith("HOOK claude PreToolUse resume_size_guard.py: not registered in ")
              and got[0].endswith("(install.sh writes it; rerun install or add it by hand)"), got)
        write_claude(replace_dir="/elsewhere/copy")
        check("claude: registered from another directory, same basename -> no finding",
              check_kind("claude", cfg_c) == [])
        write_claude(drop="time_sense.py")
        write_claude(drop="em_dash_guard.py")
        check("claude: an --all-only hook missing -> no finding", check_kind("claude", cfg_c) == [])
        write_claude(drop="launch_warning.py")
        check("claude: launch_warning missing -> finding",
              [l.split(": ")[0] for l in check_kind("claude", cfg_c)] == ["HOOK claude SessionStart launch_warning.py"])
        # the same script under the wrong event is not registered for the right one
        write_claude(drop="resume_size_guard.py")
        doc = json.load(open(sp))
        doc["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "python3 ~/sn/hooks/resume_size_guard.py"}]})
        json.dump(doc, open(sp, "w"))
        check("claude: right script under the wrong event still flagged", len(check_kind("claude", cfg_c)) == 1)

        # acks: CLI add -> silent, remove -> back
        write_claude(drop="resume_size_guard.py")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["ack", "add", "claude", "PreToolUse", "resume_size_guard.py"])
        check("ack add exits 0 and writes under the temp HOME",
              rc == 0 and under(d, ack_path(cfg_c)) and os.path.exists(ack_path(cfg_c)))
        check("claude: an acked hook -> no finding", check_kind("claude", cfg_c) == [])
        with redirect_stdout(io.StringIO()):
            main(["ack", "remove", "claude", "PreToolUse", "resume_size_guard.py"])
        check("ack remove brings the finding back", len(check_kind("claude", cfg_c)) == 1)
        with open(ack_path(cfg_c), "w") as fh:
            fh.write("{broken")
        got = check_kind("claude", cfg_c)
        check("unreadable ack file -> BLIND line, the finding still shows",
              [l.split(" ")[0] for l in got] == ["BLIND", "HOOK"], got)
        os.unlink(ack_path(cfg_c))

        # unreadable -> one BLIND line; missing or foreign-only -> silent (not installed)
        with open(sp, "w") as fh:
            fh.write("{not json")
        got = check_kind("claude", cfg_c)
        check("claude: unreadable settings -> one BLIND line", len(got) == 1 and got[0].startswith("BLIND claude: cannot read "), got)
        os.unlink(sp)
        check("claude: no settings.json -> silent (not installed)", check_kind("claude", cfg_c) == [])
        with open(sp, "w") as fh:
            json.dump({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python3 /mine/other.py"}]}]}}, fh)
        check("claude: settings with only foreign hooks -> silent", check_kind("claude", cfg_c) == [])

        # codex
        hp = os.path.join(codex, "hooks.json")
        want = codex_hooks.desired("/x/.local/bin/session-notes")
        with open(hp, "w") as fh:
            json.dump({"hooks": want}, fh)
        check("codex: all registered -> no finding", check_kind("codex", cfg_x) == [], check_kind("codex", cfg_x))
        trimmed = json.loads(json.dumps(want))
        trimmed["PreToolUse"] = []
        with open(hp, "w") as fh:
            json.dump({"hooks": trimmed}, fh)
        got = check_kind("codex", cfg_x)
        check("codex: hooks.json missing checkout_guard -> finding",
              len(got) == 1 and got[0].startswith("HOOK codex PreToolUse checkout_guard.py: not registered in "), got)
        with open(hp, "w") as fh:
            fh.write("[]")
        check("codex: a hooks.json that is not an object -> one BLIND line",
              [l.split(" ")[0] for l in check_kind("codex", cfg_x)] == ["BLIND"])
        os.unlink(hp)
        check("codex: no hooks.json -> silent (not installed)", check_kind("codex", cfg_x) == [])
        with open(hp, "w") as fh:
            json.dump({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}, fh)
        check("codex: hooks.json with only foreign hooks -> silent", check_kind("codex", cfg_x) == [])
    print("all ok" if not fails else "%d FAILED" % len(fails))
    return 0 if not fails else 1


def main(argv=None):
    if argv is None and "--selftest" in sys.argv[1:]:
        return selftest()
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ack", help="silence (or restore) one finding")
    a.add_argument("action", choices=["add", "remove", "list"])
    a.add_argument("agent", nargs="?", choices=["claude", "codex"])
    a.add_argument("event", nargs="?")
    a.add_argument("script", nargs="?")
    args = ap.parse_args(argv)
    if args.action != "list" and not (args.agent and args.event and args.script):
        ap.error("ack %s needs AGENT EVENT SCRIPT" % args.action)
    return cmd_ack(args)


if __name__ == "__main__":
    sys.exit(main())
