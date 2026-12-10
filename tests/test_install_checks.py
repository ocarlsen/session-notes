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


def main():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        # --- gap 5: install.sh --dry-run names the check and writes nothing ---
        home, env = sandbox(tmp, "dry")
        before = tree(home)
        rc, out, err = run(["sh", os.path.join(ROOT, "install.sh"), "--dry-run"], env, home)
        check("install --dry-run exits 0", rc == 0, out + err)
        lines = [ln for ln in out.splitlines() if "boot_budget.py check" in ln]
        check("install --dry-run says it would run boot_budget.py check at the end, read-only",
              len(lines) == 1 and lines[0].startswith("would: run") and "read-only" in lines[0]
              and out.rstrip().splitlines()[-1] == lines[0], out[-600:])
        check("install --dry-run runs no check and writes nothing", tree(home) == before and "no findings" not in out, tree(home))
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
        check("every path written sits under the sandbox", under(home, tree(home)))
        # a marked block edited to shared = false: the home line is NOT printed (the store is not shared)
        home2, env2 = sandbox(tmp, "notshared")
        w(os.path.join(home2, "config.toml"), "[global]\nshared = false\n")
        old2 = os.path.join(home2, ".claude", "projects", notes_config.claude_project_dir("~"), "memory")
        w(os.path.join(old2, "MEMORY.md"), "# Index\n")
        rc, out, err = run([sys.executable, ss, "enable-global"], env2, home2)
        check("enable-global stays silent about the home line when the store is not shared",
              "autoMemoryDirectory" not in out, out + err)
    if FAILS:
        print("\nFAILED: %d" % len(FAILS))
        return 1
    print("\nall install-check tests passed")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, BIN)
    sys.exit(main())
