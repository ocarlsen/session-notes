#!/usr/bin/env python3
"""install.sh --uninstall: it removes what install.sh wrote and nothing else.

Each scenario runs in a temp HOME with a temp bin dir and a stubbed launchctl first on PATH, from a
COPY of this checkout (install.sh --codex refuses a linked git worktree; a copy has no .git). It
installs for Claude and Codex (--all, then --codex), adds things that are not install's (a foreign
link, a foreign hook, an entry for another checkout, user text in every edited file), then uninstalls
and checks the footprint is gone and the rest is byte for byte as it was. Nothing here touches the
real home, the real launchctl or a real tmux server: every path the uninstall would touch is asserted
to sit under the sandbox first.

Two red proofs run the same scenario on a deliberately broken copy of the code (a foreign hook entry
is not spared; --dry-run writes) and require the matching check to FAIL there."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))
FAILS = []
IS_MAC = sys.platform == "darwin"


def check(name, ok, detail=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  " + str(detail)[-400:]))
    if not ok:
        FAILS.append(name)


def tree_hash(roots):
    """One digest of every file, directory and symlink under the roots (names, link targets, bytes)."""
    h = hashlib.sha256()
    for root in sorted(roots):
        if not os.path.lexists(root):
            h.update(("absent:%s\n" % root).encode())
            continue
        for dp, dn, fn in sorted(os.walk(root)):
            dn.sort()
            for name in sorted(dn + fn):
                p = os.path.join(dp, name)
                h.update(("%s\n" % p).encode())
                if os.path.islink(p):
                    h.update(("-> %s\n" % os.readlink(p)).encode())
                elif os.path.isfile(p):
                    with open(p, "rb") as fh:
                        h.update(fh.read())
    return h.hexdigest()


def read(p):
    with open(p) as fh:
        return fh.read()


def write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(text)


def under(path, root):
    return os.path.realpath(path) == root or os.path.realpath(path).startswith(root + os.sep)


def hook_cmds(doc):
    return [h.get("command", "") for gs in (doc.get("hooks") or {}).values() for g in gs for h in g.get("hooks", [])]


def baks(d):
    out = []
    for dp, _dn, fn in os.walk(d):
        out += [os.path.join(dp, f) for f in fn if ".bak-" in f]
    return sorted(out)


def scenario(label, repo_edit=None, edit_user_lines=False):
    """-> {check name: bool} plus a dict of captured outputs, for one install / uninstall cycle."""
    res, cap = {}, {}
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-uninstall-"))
    try:
        repo = os.path.join(tmp, "repo")
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        if repo_edit:
            repo_edit(repo)
        home = os.path.join(tmp, "home")
        stubs, binx, other = (os.path.join(tmp, n) for n in ("stubs", "bin", "other"))
        for d in (home, stubs, binx, other):
            os.makedirs(d)
        calls = os.path.join(tmp, "launchctl-calls.txt")
        write(os.path.join(stubs, "launchctl"), '#!/bin/sh\necho "$@" >> "%s"\nexit 0\n' % calls)
        os.chmod(os.path.join(stubs, "launchctl"), 0o755)
        py = os.path.dirname(shutil.which("python3") or "/usr/bin/python3")
        path = os.pathsep.join([stubs, py, "/usr/bin", "/bin"])
        cfg = os.path.join(tmp, "config.toml")
        open(cfg, "w").close()
        env = {"HOME": home, "PATH": path, "SESSION_NOTES_CONFIG": cfg, "TERM": "dumb", "LANG": "en_US.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1"}   # a dry run must not even leave a .pyc behind
        if shutil.which("launchctl", path=path) != os.path.join(stubs, "launchctl"):
            raise SystemExit("FAIL the launchctl stub is not first on PATH; refusing to run install.sh")
        real_home = os.path.realpath(os.path.expanduser("~"))
        if home == real_home or under(real_home, tmp):
            raise SystemExit("FAIL the sandbox home is the real home")

        def sh(*args):
            r = subprocess.run(["sh", "install.sh"] + list(args), cwd=repo, env=env, capture_output=True,
                               text=True, timeout=180, stdin=subprocess.DEVNULL)
            return r.returncode, r.stdout, r.stderr

        claude, codex = os.path.join(home, ".claude"), os.path.join(home, ".codex")
        # what was here before install: user files that must survive
        user_hook = {"type": "command", "command": "echo mine"}
        write(os.path.join(claude, "settings.json"), json.dumps(
            {"model": "opus", "note": "caf\u00e9", "autoMode": {"environment": ["mine"]}, "env": {"MINE": "1"},
             "hooks": {"Stop": [{"hooks": [user_hook]}], "PreCompact": []}}, ensure_ascii=False))
        write(os.path.join(claude, "CLAUDE.md"), "# my rules\nAlways use pnpm.\n")
        write(os.path.join(codex, "config.toml"), '[projects."/x"]\ntrust_level = "trusted"\n')
        write(os.path.join(codex, "AGENTS.md"), "# my codex rules\nBe brief.\n")
        RULES0 = 'prefix_rule(pattern=["ls"], decision="allow")\n\n'   # a blank line before install appends its rules
        write(os.path.join(codex, "rules", "default.rules"), RULES0)
        write(os.path.join(codex, "hooks.json"), json.dumps({"hooks": {"Stop": [{"hooks": [user_hook]}]}}))
        foreign_target = os.path.join(other, "bcast.py")
        write(foreign_target, "#!/bin/sh\n")
        os.symlink(foreign_target, os.path.join(binx, "bcast"))   # a link to somewhere else: install skips it too
        write(os.path.join(binx, "wt"), "#!/bin/sh\n# my own wt\n")    # a real file: install skips it too

        rc1, out1, err1 = sh("--all", "--yes", "--bin-dir", binx)
        rc2, out2, err2 = sh("--codex", "--yes", "--bin-dir", binx)
        res["install ran"] = rc1 == 0 and rc2 == 0
        cap["install"] = (out1 + err1 + out2 + err2)[-600:]
        own_links = [os.path.join(binx, n) for n in os.listdir(binx)
                     if os.path.islink(os.path.join(binx, n)) and os.readlink(os.path.join(binx, n)).startswith(repo + "/")]
        skill_links = [os.path.join(d, n) for d in (os.path.join(claude, "skills"), os.path.join(codex, "skills"))
                       if os.path.isdir(d) for n in os.listdir(d)]
        launcher = os.path.join(home, ".local", "bin", "session-notes")
        res["install made the footprint"] = bool(own_links and len(skill_links) >= 7 and os.path.exists(launcher)
                                                 and "session-notes:begin" in read(os.path.join(codex, "AGENTS.md"))
                                                 and "SESSION_NOTES" in read(os.path.join(codex, "config.toml")))
        # things install did not write, added after it
        with open(os.path.join(claude, "CLAUDE.md"), "a") as fh:   # a user wires their store under the last heading
            fh.write("\n@/my/store/MEMORY.md\n")
        sp = os.path.join(claude, "settings.json")
        sdoc = json.loads(read(sp))
        sdoc["hooks"].setdefault("Stop", []).append(
            {"hooks": [{"type": "command", "command": "python3 /other/checkout/hooks/checkout_guard.py"}]})
        write(sp, json.dumps(sdoc, indent=2) + "\n")
        hp = os.path.join(codex, "hooks.json")
        import codex_hooks
        orepo, olauncher = os.path.join(other, "repo"), os.path.join(other, "bin", "session-notes")
        os.makedirs(orepo)
        codex_hooks.write_launcher(orepo, olauncher)
        hdoc = json.loads(read(hp))
        foreign_codex = "%s %s hook session_bus_hook" % (codex_hooks.PREFIX, olauncher)
        hdoc["hooks"].setdefault("Stop", []).append({"hooks": [{"type": "command", "command": foreign_codex}]})
        write(hp, json.dumps(hdoc, indent=2) + "\n")
        ct = os.path.join(codex, "config.toml")
        with open(ct, "a") as fh:   # the user adds a commented table AFTER install's tables
            fh.write('\n# my MCP servers\n[mcp_servers.x]\ncommand = "y"\n')
        if edit_user_lines:
            text = read(ct)
            if "model_reasoning_effort" in text:
                write(ct, re.sub(r'model_reasoning_effort = "[^"]*"', 'model_reasoning_effort = "low"', text))
            cm = os.path.join(claude, "CLAUDE.md")
            write(cm, read(cm).replace("  Never type into a session that already exists.", "  MY EDIT: never type."))
        # user data that uninstall must not touch (stores, state home, environment.md, session-notes' own config)
        data = [os.path.join(claude, "projects", "-x", "memory", "note.md"),
                os.path.join(codex, "session-notes", "global", "note.md"),
                os.path.join(home, ".local", "state", "session-notes", "shared", "note"),
                os.path.join(home, ".local", "share", "session-notes", "note"),
                os.path.join(home, ".config", "session-notes", "environment.md")]
        for p in data:
            write(p, "keep me: %s\n" % os.path.basename(p))
        data_roots = [os.path.join(claude, "projects"), os.path.join(codex, "session-notes"),
                      os.path.join(home, ".local", "state"), os.path.join(home, ".local", "share"),
                      os.path.join(home, ".config")]
        data_before = tree_hash(data_roots)
        bak_before = baks(home)
        if IS_MAC:
            res["install put the LaunchAgents in place"] = len(os.listdir(os.path.join(home, "Library", "LaunchAgents"))) == 2

        flags_c = ["--uninstall", "--all", "--bin-dir", binx]      # Claude, as install.sh --all
        flags_x = ["--uninstall", "--codex", "--bin-dir", binx]    # Codex, as install.sh --codex

        class Out(object):
            returncode, stdout, stderr = 0, "", ""

        def un(*extra, only=None):
            o = Out()
            for fl in ([flags_c, flags_x] if only is None else [only]):
                r_ = subprocess.run(["sh", "install.sh"] + fl + list(extra), cwd=repo, env=env, capture_output=True,
                                    text=True, timeout=180, stdin=subprocess.DEVNULL)
                o.returncode = o.returncode or r_.returncode
                o.stdout += r_.stdout
                o.stderr += r_.stderr
            return o

        # every path the uninstall could touch is under the sandbox
        res["sandbox: repo, home, bin dir all under the temp dir"] = all(under(p, tmp) for p in (repo, home, binx))
        everything = [home, binx, tmp]
        # dry run: prints what it would remove, writes nothing (--yes included: it must still not write)
        before = tree_hash(everything)
        calls_before = read(calls) if os.path.exists(calls) else ""
        r = un("--yes", "--dry-run")
        cap["dry"] = r.stdout + r.stderr
        outside = [t for ln in r.stdout.splitlines() if ln.startswith("would remove:") for t in re.findall(r"(?<![\w~])/[\w./-]+", ln)
                   if not under(t, tmp)]
        res["dry-run: lists would remove lines, none outside the sandbox"] = (
            r.returncode == 0 and r.stdout.count("would remove:") >= 10 and "\nremoved:" not in "\n" + r.stdout and not outside)
        res["dry-run writes nothing"] = tree_hash(everything) == before and (read(calls) if os.path.exists(calls) else "") == calls_before

        # the real uninstall
        n_calls = len(read(calls).splitlines()) if os.path.exists(calls) else 0
        # Claude first: the Codex footprint is still installed, so the shared items stay, with a left: line
        rc_ = un("--yes", only=flags_c)
        res["N1: a Claude-only uninstall leaves the shared command links, jobs and Codex files, and says why"] = (
            rc_.returncode == 0 and all(os.path.islink(p) for p in own_links)
            and all(os.path.islink(p) for p in skill_links if "/.codex/" in p)
            and os.path.exists(launcher) and re.search(r"left: .*still installed for Codex", rc_.stdout) is not None
            and (not IS_MAC or len(os.listdir(os.path.join(home, "Library", "LaunchAgents"))) == 2)
            and not any(os.path.lexists(p) for p in skill_links if "/.claude/" in p))
        r = un("--yes", only=flags_x)
        r.stdout = rc_.stdout + r.stdout
        r.returncode = r.returncode or rc_.returncode
        cap["uninstall"] = r.stdout + r.stderr
        res["uninstall exits 0 and prints removed: lines and a summary"] = (
            r.returncode == 0 and r.stdout.count("removed:") >= 10 and re.search(r"Removed \d+ of \d+ items?; left \d+\.", r.stdout) is not None)
        res["B2: a comment block above the user's next table survives"] = (
            '# my MCP servers\n[mcp_servers.x]\ncommand = "y"\n' in read(ct))
        res["every link install made is gone (commands and skills)"] = not any(os.path.lexists(p) for p in own_links + skill_links)
        res["the launcher is gone"] = not os.path.lexists(launcher)
        new_calls = read(calls).splitlines()[n_calls:] if os.path.exists(calls) else []
        res["launchctl: only bootout calls during the uninstall"] = all(c.startswith("bootout ") for c in new_calls) \
            and (len(new_calls) == 2 if IS_MAC else not new_calls)
        if IS_MAC:
            res["the LaunchAgent plists are gone"] = os.listdir(os.path.join(home, "Library", "LaunchAgents")) == []
        # Claude settings: ours gone, the user's kept
        sdoc2 = json.loads(read(sp))
        cmds = hook_cmds(sdoc2)
        res["settings.json: no hook entry of this checkout, no SESSION_NOTES"] = (
            not any(repo in c for c in cmds) and "SESSION_NOTES" not in sdoc2.get("env", {}))
        res["settings.json: the user's hook, env, model and the other-checkout hook survive"] = (
            "echo mine" in cmds and "python3 /other/checkout/hooks/checkout_guard.py" in cmds
            and sdoc2.get("env", {}).get("MINE") == "1" and sdoc2.get("model") == "opus")
        res["N4: non-ASCII text is not escaped, and an empty event the user had is kept"] = (
            "caf\u00e9" in read(sp) and sdoc2["hooks"].get("PreCompact") == [])
        res["N5: autoMode.environment is left, with a left: line"] = (
            sdoc2.get("autoMode") == {"environment": ["mine"]} and re.search(r"left: .*autoMode\.environment", r.stdout) is not None)
        cm = read(os.path.join(claude, "CLAUDE.md"))
        res["CLAUDE.md: install's @import lines and block are gone, the user's @import and lines kept"] = (
            re.findall(r"^@.*$", cm, re.M) == ["@/my/store/MEMORY.md"] and "session-notes:global-store" not in cm and "# my rules\nAlways use pnpm.\n" in cm)
        if edit_user_lines:
            res["CLAUDE.md: an edited Session tools section is left, with a left: line"] = (
                "## Session tools (session-notes)" in cm and "MY EDIT: never type." in cm
                and re.search(r"left: .*CLAUDE.md: the Session tools section", r.stdout) is not None)
        else:
            res["CLAUDE.md: the Session tools section and the Standing rules heading are gone"] = (
                "Session tools (session-notes)" not in cm and "Standing rules (session-notes)" not in cm)
        # Codex
        hdoc2 = json.loads(read(hp))
        hcmds = hook_cmds(hdoc2)
        res["hooks.json: no entry that runs this checkout"] = not any(
            codex_hooks.ours_here({"command": c}, repo) for c in hcmds)
        res["hooks.json: the user's hook survives"] = "echo mine" in hcmds
        res["foreign hook: another checkout's session-notes entry survives, with a left: line"] = (
            foreign_codex in hcmds and re.search(r"left: .*hooks\.json: hook entry", r.stdout) is not None
            and "python3 /other/checkout/hooks/checkout_guard.py" in cmds)
        agents = read(os.path.join(codex, "AGENTS.md"))
        res["AGENTS.md: block gone, user text kept"] = "session-notes:begin" not in agents and agents == "# my codex rules\nBe brief.\n"
        ctext = read(ct)
        res["config.toml: our tables are gone, the user's table is kept"] = (
            "SESSION_NOTES" not in ctext and "[shell_environment_policy]" not in ctext
            and "[sandbox_workspace_write]" not in ctext and '[projects."/x"]\ntrust_level = "trusted"\n' in ctext)
        if edit_user_lines:
            res["config.toml: a default the user changed is left, with a left: line"] = (
                'model_reasoning_effort = "low"' in ctext and re.search(r"left: .*config\.toml: model_reasoning_effort", r.stdout) is not None)
        else:
            res["config.toml: the default model lines are gone"] = "model" not in re.sub(r"\[projects.*", "", ctext, flags=re.S)
        rules = read(os.path.join(codex, "rules", "default.rules"))
        res["B1: default.rules is byte for byte what it was before install (trailing blank line included)"] = (
            r.returncode == 0 and rules == RULES0)
        res["the profile files install created are gone"] = not any(
            os.path.exists(os.path.join(codex, n + ".config.toml")) for n in ("build", "review"))
        res["foreign link and the user's own wt file are left"] = (
            os.path.islink(os.path.join(binx, "bcast")) and os.readlink(os.path.join(binx, "bcast")) == foreign_target
            and read(os.path.join(binx, "wt")) == "#!/bin/sh\n# my own wt\n"
            and re.search(r"left: .*/bcast: a symlink to ", r.stdout) is not None
            and re.search(r"left: .*/wt: not a symlink", r.stdout) is not None)
        res["memory stores, state home, environment.md and session-notes' config are untouched"] = tree_hash(data_roots) == data_before
        res["every .bak copy from install is still there, and each edit left a new one"] = (
            all(os.path.exists(b) for b in bak_before) and len(baks(home)) > len(bak_before))
        # a second uninstall is a clean no-op
        before = tree_hash(everything)
        r2 = un("--yes")
        res["a second uninstall removes nothing and writes nothing"] = (
            r2.returncode == 0 and "removed:" not in r2.stdout and "Nothing to remove." in r2.stdout and tree_hash(everything) == before)
        cap["second"] = r2.stdout + r2.stderr
        # without --yes and no terminal: it asks once and removes nothing
        sh("--all", "--yes", "--bin-dir", binx)
        before = tree_hash(everything)
        r3 = un(only=flags_c)
        res["no --yes and no answer: asks 'Remove N items? [y/N]' and removes nothing"] = (
            "Remove " in r3.stdout and "[y/N]" in r3.stdout and "Nothing removed." in r3.stdout and tree_hash(everything) == before)
        return res, cap
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def break_hook_ownership(repo):
    """A broken variant: every owned-looking hook entry is removed, whatever checkout it runs."""
    p = os.path.join(repo, "bin", "codex_hooks.py")
    text = read(p)
    new = text.replace("def ours_here(hook, repo):\n", "def ours_here(hook, repo):\n    return owned(hook)\n", 1)
    assert new != text
    write(p, new)


def break_dry_run(repo):
    """A broken variant: --dry-run falls through to the real removal."""
    p = os.path.join(repo, "bin", "uninstall.py")
    text = read(p)
    new = text.replace("    if args.dry_run:\n        for desc", "    if False:\n        for desc", 1)
    assert new != text
    write(p, new)


def n7_catch_all():
    """A planning step that blows up is reported by name; the other items are still removed; rc is nonzero."""
    import uninstall
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-uninstall-n7-"))
    saved = {k: os.environ.get(k) for k in ("HOME", "SESSION_NOTES_CONFIG")}
    try:
        home = os.path.join(tmp, "home")
        skills = os.path.join(home, ".claude", "skills")
        os.makedirs(skills)
        link = os.path.join(skills, "reflect")
        os.symlink(os.path.join(ROOT, "skills", "reflect"), link)
        os.environ["HOME"] = home
        os.environ["SESSION_NOTES_CONFIG"] = os.path.join(tmp, "c.toml")
        open(os.environ["SESSION_NOTES_CONFIG"], "w").close()
        if not under(home, tmp):
            raise SystemExit("sandbox home escaped")
        real = uninstall.plan_claude_md
        uninstall.plan_claude_md = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        import io
        import contextlib
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = uninstall.main(["--repo", ROOT, "--claude", "--claude-dir", os.path.join(home, ".claude"), "--yes"])
        finally:
            uninstall.plan_claude_md = real
        check("N7: a planning step that raises is named in an error: line, the link is still removed, rc is nonzero",
              rc == 1 and "error: could not plan Claude CLAUDE.md" in buf.getvalue() and not os.path.lexists(link), buf.getvalue())
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


def follow_up_nits():
    """Unit checks on the pieces the scenarios do not reach: a user comment inside an appended table, a rule
    glued onto a user line, an empty result, and the dry-run listing of shared items."""
    import uninstall
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-uninstall-nits-"))
    saved = {k: os.environ.get(k) for k in ("HOME", "SESSION_NOTES_CONFIG")}
    try:
        home = os.path.join(tmp, "home")
        codex = os.path.join(home, ".codex")
        os.makedirs(os.path.join(codex, "rules"))
        os.environ["HOME"] = home
        os.environ["SESSION_NOTES_CONFIG"] = os.path.join(tmp, "c.toml")
        open(os.environ["SESSION_NOTES_CONFIG"], "w").close()
        if not under(home, tmp):
            raise SystemExit("sandbox home escaped")
        # N3: a comment of the user's inside the shell table stays, with a left: line
        text = ('[shell_environment_policy]\n# mine: keep\nset = { SESSION_NOTES = "%s", SESSION_NOTES_AGENT = "codex" }\n'
                '\n[mcp_servers.x]\ncommand = "y"\n' % ROOT)
        lefts = []
        new, what = uninstall.strip_config(text, ROOT, codex, lambda w, why, how=None: lefts.append(w))
        check("N3: a user comment inside an appended table survives and is named",
              "# mine: keep" in new and "SESSION_NOTES" not in new and "[mcp_servers.x]" in new
              and any("# mine: keep" in w for w in lefts), new + str(lefts))
        # N2: a rule glued onto a user line is left with a left: line
        rp = os.path.join(codex, "rules", "default.rules")
        rule = 'prefix_rule(pattern=["python3", "%s/bin/codex_save.py", "commit"], decision="allow")' % ROOT
        with open(rp, "w") as fh:
            fh.write('prefix_rule(pattern=["ls"], decision="allow")' + rule + "\n")
        plan = uninstall.Plan()
        uninstall.plan_codex(plan, ROOT, codex)
        check("N2: a glued allow rule is left with a left: line", any(n.startswith("left:") and "glued" in n for n in plan.notes)
              and not [d for d, _f in plan.items if "default.rules" in d], str(plan.notes))
        # N6: a file that ends up empty is named
        with open(rp, "w") as fh:
            fh.write(rule + "\n")
        plan = uninstall.Plan()
        uninstall.plan_codex(plan, ROOT, codex)
        check("N6: a file left empty by the uninstall gets a note", any("will be empty" in n and "default.rules" in n for n in plan.notes),
              str(plan.notes))
        # N4: a dry run for one agent lists what the last run will remove
        plan = uninstall.Plan()
        plan.blocked = "Codex"
        plan.deferred.append("command link ~/bin/wt")
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            uninstall.print_deferred(plan)
        check("N4: print_deferred names the item and the agent whose uninstall removes it",
              "would remove with the Codex uninstall (the last run): command link ~/bin/wt" in buf.getvalue(), buf.getvalue())
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    # forcing functions: uninstall.py's lists are install.sh's lists
    import uninstall
    src = read(os.path.join(ROOT, "install.sh"))
    base = re.search(r'^TOOLS="([^"]*)"', src, re.M).group(1)
    allt = re.search(r'^TOOLS_ALL="(.*?)"', src, re.M | re.S).group(1).replace("\\\n", " ").replace("$TOOLS", base)
    check("uninstall.TOOLS_ALL is install.sh's TOOLS_ALL", tuple(allt.split()) == uninstall.TOOLS_ALL, allt)
    import setup_claude
    check("uninstall.CLAUDE_HOOKS comes from setup_claude.CLAUDE_HOOKS (every hooks/ script in it)",
          set(uninstall.CLAUDE_HOOKS) == {os.path.basename(p)[:-3] for _e, _m, p, _o in setup_claude.CLAUDE_HOOKS
                                          if p.startswith("hooks/")} and len(uninstall.CLAUDE_HOOKS) >= 8,
          str(uninstall.CLAUDE_HOOKS))
    check("install.sh builds its hooks from the table: a `setup_claude.py hooks-json` call, no literal hook command",
          "setup_claude.py\" hooks-json" in src and not re.search(r"hooks/[a-z_]+\.py", src),
          str(re.findall(r"hooks/[a-z_]+\.py", src)))
    check("--help lists --uninstall", "--uninstall" in subprocess.run(["sh", os.path.join(ROOT, "install.sh"), "--help"],
          capture_output=True, text=True, timeout=30).stdout)

    n7_catch_all()
    follow_up_nits()
    for label, kw in (("clean", {}), ("user edits", {"edit_user_lines": True})):
        res, cap = scenario(label, **kw)
        for name, ok in res.items():
            check("%s: %s" % (label, name), ok, cap.get("uninstall", "") if "uninstall" in name or "left" in name else cap.get("install", ""))
    # red proofs: the same scenario on broken code must fail the matching check
    res, _ = scenario("red: hook ownership", repo_edit=break_hook_ownership)
    check("RED PROOF: with hook ownership broken, the foreign hook check FAILS",
          res["foreign hook: another checkout's session-notes entry survives, with a left: line"] is False)
    res, _ = scenario("red: dry run", repo_edit=break_dry_run)
    check("RED PROOF: with --dry-run broken, the dry-run-writes-nothing check FAILS", res["dry-run writes nothing"] is False)
    if not IS_MAC:
        print("skip LaunchAgent checks: they need macOS (launchctl and ~/Library/LaunchAgents); the stubbed launchctl "
              "calls are still asserted empty")
    print("%d failed" % len(FAILS) if FAILS else "all ok")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
