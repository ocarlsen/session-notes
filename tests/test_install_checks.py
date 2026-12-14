#!/usr/bin/env python3
"""Install and check findings for auto memory (session-notes #262, gaps 5 and 6).

Gap 5: the Claude install ends with a read-only `boot_budget.py check`; --dry-run only says it would.
Gap 6: `shared_store.py enable-global` ends by printing the home autoMemoryDirectory line, with the one
sentence the plan preview prints.

Every case runs under a temp HOME with a config of its own and asserts that every path it wrote sits
under that sandbox. install.sh runs only with --dry-run; nothing touches the real ~/.claude,
~/.codex or ~/.config/session-notes, and no Claude or Codex CLI runs."""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


_COPY = []


def install_sh():
    """install.sh from a .git-free copy of this checkout: install.sh refuses a linked git worktree
    (#260), and every wt worktree is one. One copy per run, removed at exit."""
    if not _COPY:
        import atexit
        import shutil
        d = os.path.realpath(tempfile.mkdtemp(prefix="sn-install-copy-"))
        atexit.register(shutil.rmtree, d, True)
        shutil.copytree(ROOT, os.path.join(d, "repo"), ignore=shutil.ignore_patterns(".git", "__pycache__"))
        _COPY.append(os.path.join(d, "repo", "install.sh"))
    return _COPY[0]
BIN = os.path.join(ROOT, "bin")
FAILS = []


def check(name, ok, detail=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  " + str(detail)[-800:]))
    if not ok:
        FAILS.append(name)


def w(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def tree(top):
    return sorted(os.path.join(c, f) for c, _d, fs in os.walk(top) for f in fs)


def sandbox(tmp, name):
    home = os.path.join(tmp, name)
    for sub in (".claude", ".codex"):
        os.makedirs(os.path.join(home, sub))
    cfg = os.path.join(home, "config.toml")
    w(cfg, "")
    env = {"HOME": home, "PATH": os.pathsep.join([os.path.dirname(sys.executable), "/usr/bin", "/bin"]),
           "SESSION_NOTES_CONFIG": cfg, "TERM": "dumb", "LANG": "en_US.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    return home, env


def run(cmd, env, cwd):
    p = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout, p.stderr


def under(home, paths):
    return all(os.path.realpath(p).startswith(os.path.realpath(home) + os.sep) for p in paths)


def settings_line_cfg(tmp, name, extra=""):
    home, env = sandbox(tmp, name)
    root = os.path.join(home, "Projects", "Pilot")
    os.makedirs(root)
    w(os.path.join(home, "config.toml"),
      '%s[[scopes]]\nname = "pilot"\nroot = "%s"\nshared_store = true\n' % (extra, root))
    return home, env


def more_tests(tmp):
    ss = os.path.join(BIN, "shared_store.py")
    # --- gap 8: settings-line when auto memory is off, and for an unshared global store ---
    home, env = settings_line_cfg(tmp, "sl_on")
    rc, on, err = run([sys.executable, ss, "settings-line", "--scope", "pilot"], env, home)
    check("settings-line, auto memory on: two lines, no MEMORY.md import, 'both'",
          rc == 0 and "MEMORY.md" not in on and "3." not in on and "Until both are done" in on, on + err)
    home, env = settings_line_cfg(tmp, "sl_off")
    w(os.path.join(home, ".claude", "settings.json"), '{"autoMemoryEnabled": false}')
    before = tree(home)
    rc, off, err = run([sys.executable, ss, "settings-line", "--scope", "pilot"], env, home)
    shown = [ln for ln in off.splitlines() if ln.startswith("  @") and ln.endswith("/MEMORY.md")]
    check("settings-line, auto memory off: also prints the MEMORY.md @import line, and says all 3",
          rc == 0 and len(shown) == 1 and "3. Auto memory is off" in off and "all 3 are done" in off and "both" not in off, off + err)
    check("settings-line, auto memory off: the RESUME line and the JSON line are the same as with it on",
          [ln.replace("sl_off", "sl_on") for ln in off.splitlines() if ln.startswith("  @") and "RESUME" in ln]
          == [ln for ln in on.splitlines() if ln.startswith("  @") and "RESUME" in ln], off)
    check("settings-line writes nothing", tree(home) == before, tree(home))
    home, env = sandbox(tmp, "sl_glob")
    before = tree(home)
    rc, out, err = run([sys.executable, ss, "settings-line", "--scope", "global"], env, home)
    check("settings-line --scope global with [global] shared off: refused, one line naming the global store, nonzero",
          rc != 0 and out == "" and len(err.strip().splitlines()) == 1 and "global store is not shared" in err
          and "scope" not in err.replace("--scope", ""), (rc, out, err))
    check("the refusal writes nothing", tree(home) == before, tree(home))
    src = open(ss, encoding="utf-8").read()
    check("one home for the autoMemoryDirectory JSON line literal in shared_store.py",
          src.count("'  \"autoMemoryDirectory\": \"%s\"'") == 1, src.count("'  \"autoMemoryDirectory\": \"%s\"'"))
    # --- N2/N6: the end-of-install check runs in Claude mode against the dir the install used ---
    text = open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read()
    check("install.sh's end-of-install check passes --agent claude and the install's own dir",
          'CLAUDE_CONFIG_DIR="$CLAUDE_DIR" python3 "$REPO/bin/boot_budget.py" --agent claude check' in text)
    # --- gap 7: a separate CLAUDE_CONFIG_DIR ---
    home, env = sandbox(tmp, "cd_other")
    other = os.path.join(home, ".claude-other")
    before = tree(home)
    rc, out, err = run(["sh", install_sh(), "--dry-run"], dict(env, CLAUDE_CONFIG_DIR=other), home)
    note = [ln for ln in out.splitlines() if ln.startswith("Note: this install used")]
    check("install --dry-run with another CLAUDE_CONFIG_DIR: one note naming claude_home, the symlink case and the guard line",
          rc == 0 and len(note) == 1 and "~/.claude-other" in note[0] and "claude_home" in note[0]
          and "symlink" in out and "autoMemoryEnabled" in out and "settings.local.json" in out, out[-900:])
    check("install --dry-run with another CLAUDE_CONFIG_DIR: by-hand steps use the real dir, the dry-run line stays last",
          "In ~/.claude-other/settings.json," in out and "--file ~/.claude-other/CLAUDE.md" in out
          and "~/.claude/settings.json" not in out.split("Next steps", 1)[1].split("Optional:", 1)[0]
          and out.rstrip().splitlines()[-1].startswith("would: run"), out[-900:])
    check("the note writes nothing", tree(home) == before, tree(home))
    home, env = sandbox(tmp, "cd_same")
    rc, out, err = run(["sh", install_sh(), "--dry-run"],
                       dict(env, CLAUDE_CONFIG_DIR=os.path.join(home, ".claude")), home)
    check("install --dry-run with CLAUDE_CONFIG_DIR equal to claude_home: no note", rc == 0 and "Note: this install used" not in out, out[-500:])
    # --- the canary's own selftest ignores a CLAUDE_CONFIG_DIR set in the caller's shell ---
    home, env = sandbox(tmp, "canary_env")
    rc, out, err = run([sys.executable, os.path.join(BIN, "memory_hygiene_canary.py"), "--selftest"],
                       dict(env, CLAUDE_CONFIG_DIR=os.path.join(home, ".claude-other")), home)
    check("canary --selftest passes with CLAUDE_CONFIG_DIR set in the shell", rc == 0 and "SELFTEST: PASS" in out, out[-600:] + err)
    # --- the canary reads the same global CLAUDE.md as boot_budget, set or unset ---
    home, env = sandbox(tmp, "canary")
    probe = ("import sys, json; sys.path.insert(0, %r); import notes_config, memory_hygiene_canary as m; "
             "print(json.dumps(m._entry_points_scoped(notes_config.load())))" % BIN)
    claude = os.path.join(home, ".claude")
    rc1, unset, e1 = run([sys.executable, "-c", probe], env, home)
    rc2, same, e2 = run([sys.executable, "-c", probe], dict(env, CLAUDE_CONFIG_DIR=claude), home)
    rc3, moved, e3 = run([sys.executable, "-c", probe], dict(env, CLAUDE_CONFIG_DIR=os.path.join(home, "x")), home)
    check("canary entry points: identical with CLAUDE_CONFIG_DIR unset and set to claude_home",
          rc1 == rc2 == 0 and unset == same and claude in unset, (e1, e2, unset, same))
    check("canary entry points: follow CLAUDE_CONFIG_DIR exactly like boot_budget does",
          rc3 == 0 and os.path.join(home, "x", "CLAUDE.md") in moved, (e3, moved))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        # --- gap 5: install.sh --dry-run names the check and writes nothing ---
        home, env = sandbox(tmp, "dry")
        before = tree(home)
        rc, out, err = run(["sh", install_sh(), "--dry-run"], env, home)
        check("install --dry-run exits 0", rc == 0, out + err)
        lines = [ln for ln in out.splitlines() if "boot_budget.py --agent claude check" in ln]
        check("install --dry-run says it would run boot_budget.py --agent claude check at the end, read-only",
              len(lines) == 1 and lines[0].startswith("would: run") and "read-only" in lines[0]
              and out.rstrip().splitlines()[-1] == lines[0], out[-600:])
        check("install --dry-run runs no check and writes nothing", tree(home) == before and "no findings" not in out, tree(home))
        check("install --dry-run on the default dir prints no config-dir note and the by-hand steps name ~/.claude",
              "Note: this install used" not in out and "In ~/.claude/settings.json," in out, out[-800:])
        check("the check's heading never prints under --dry-run", "Auto memory and boot-set check" not in out, out[-400:])
        # --codex refuses a linked worktree, so read the script: the check is called only after the Claude paths.
        text = open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read()
        stop = text.index("Skills to link into")
        codex_branch = text[text.rindex('\nif [ "$CODEX" = 1 ]; then', 0, stop):stop]
        check("Codex install is unaffected: its branch never calls post_install_check",
              "post_install_check" not in codex_branch and text.endswith("\npost_install_check\n")
              and text.count("  post_install_check\n  exit 0") == 1, text.count("post_install_check"))

        # --- gap 6: enable-global prints the home autoMemoryDirectory line ---
        home, env = sandbox(tmp, "glob")
        outside = tree(tmp)
        import notes_config  # noqa: E402
        os.environ["HOME"] = home  # in-process load expands ~ from the PROCESS home
        old_claude = os.path.join(home, ".claude", "projects", notes_config.claude_project_dir("~"), "memory")
        w(os.path.join(old_claude, "MEMORY.md"), "# Index\n\n- [Tabs](tabs.md) - tabs over spaces\n")
        w(os.path.join(old_claude, "tabs.md"), "---\nname: tabs\n---\ntabs\n")
        ss = os.path.join(BIN, "shared_store.py")
        rc, plan, err = run([sys.executable, ss, "global-plan"], env, home)
        sentence = [ln[4:] for ln in plan.splitlines() if ln.startswith("  - sessions started in your home folder")]
        check("global-plan still prints the home sentence once", rc == 0 and len(sentence) == 1, plan + err)
        rc, out, err = run([sys.executable, ss, "enable-global"], env, home)
        shared = [ln for ln in out.splitlines() if ln.startswith("Global store is now shared: ")]
        check("enable-global switches to the shared store", rc == 0 and len(shared) == 1, out + err)
        tail = out.split(shared[0], 1)[1].splitlines() if shared else []
        check("enable-global prints the home sentence right after 'Global store is now shared', same text as the plan",
              len(tail) >= 3 and sentence and tail[1] == sentence[0], tail[:4])
        store = shared[0].split(": ", 1)[1]
        want = '  "autoMemoryDirectory": "%s"' % store.replace(home, "~", 1)
        check("enable-global prints the exact autoMemoryDirectory line that settings-line prints",
              want in out.splitlines(), out)
        rc, sl, _ = run([sys.executable, ss, "settings-line", "--scope", "global"], env, home)
        check("settings-line --scope global (once shared) prints that same line",
              rc == 0 and want in sl.splitlines(), sl)
        new = sorted(set(tree(tmp)) - set(outside))
        check("every path written sits under the sandbox (and the run did write)",
              bool(new) and under(home, new) and not any(n.endswith(".bak") for n in new), new)
        # a marked block edited to shared = false: the home line is NOT printed (the store is not shared)
        home2, env2 = sandbox(tmp, "notshared")
        w(os.path.join(home2, "config.toml"), "[global]\nshared = false\n")
        old2 = os.path.join(home2, ".claude", "projects", notes_config.claude_project_dir("~"), "memory")
        w(os.path.join(old2, "MEMORY.md"), "# Index\n")
        rc, out, err = run([sys.executable, ss, "enable-global"], env2, home2)
        check("enable-global stays silent about the home line when the store is not shared",
              "autoMemoryDirectory" not in out, out + err)
        more_tests(tmp)
    if FAILS:
        print("\nFAILED: %d" % len(FAILS))
        return 1
    print("\nall install-check tests passed")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, BIN)
    sys.exit(main())
