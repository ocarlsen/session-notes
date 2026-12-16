#!/usr/bin/env python3
"""install.sh --codex on a machine with no Claude Code: it links the commands the Codex rules
name (wt, handoff_session, session_peers, bcast, session_bus, bus_nudge, ...) into --bin-dir,
and writes nothing under ~/.claude.

Everything runs under a temp HOME with a temp bin dir and a stubbed launchctl first on PATH, from
a copy of this checkout (install.sh --codex refuses a linked git worktree, and a copy has no
.git). Nothing here touches the real home, the real launchctl or a real tmux server."""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# What the Codex rules and AGENTS.md tell the agent to run, plus the rest of the full command set.
COMMANDS = ("handoff_session", "session_peers", "bcast", "wt", "session_bus", "bus_nudge",
            "reflect_lock", "append_memory_index", "memory_index_lint", "boot_budget",
            "memory_hygiene_canary", "nightly_check", "launch_agents", "notes_config")
FAILS = []


def check(name, ok, detail=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  " + detail))
    if not ok:
        FAILS.append(name)


def tree_files(d):
    out = []
    for dp, dn, fn in os.walk(d):
        out += [os.path.join(dp, x) for x in dn + fn]
    return sorted(out)


def main():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-install-codex-"))
    try:
        repo = os.path.join(tmp, "repo")
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        home = os.path.join(tmp, "home")
        stubs = os.path.join(tmp, "stubs")
        binx = os.path.join(tmp, "bin")
        for d in (home, stubs):
            os.makedirs(d)
        calls = os.path.join(tmp, "launchctl-calls.txt")
        with open(os.path.join(stubs, "launchctl"), "w") as fh:
            fh.write('#!/bin/sh\necho "$@" >> "%s"\nexit 0\n' % calls)
        os.chmod(os.path.join(stubs, "launchctl"), 0o755)
        # --help prints the whole header comment, however long it grows (a fixed sed range dropped its last line)
        with open(os.path.join(repo, "install.sh")) as fh:
            src = fh.read().splitlines()
        header = []
        for ln in src[1:]:
            if not ln.startswith("#"):
                break
            header.append(ln)
        hp = subprocess.run(["sh", "install.sh", "--help"], cwd=repo, capture_output=True, text=True, timeout=30,
                            env=dict(os.environ, HOME=home), stdin=subprocess.DEVNULL)
        check("--help prints the whole header comment, last line included",
              hp.returncode == 0 and hp.stdout.splitlines() == header and len(header) > 40
              and header[-1].strip() == "#                                    never touches ~/.claude".strip(),
              hp.stdout[-200:] + hp.stderr[-200:])
        py = os.path.dirname(shutil.which("python3") or "/usr/bin/python3")
        path = os.pathsep.join([stubs, py, "/usr/bin", "/bin"])
        env = {"HOME": home, "PATH": path, "SESSION_NOTES_CONFIG": os.path.join(tmp, "config.toml"),
               "TERM": "dumb", "LANG": "en_US.UTF-8"}
        open(env["SESSION_NOTES_CONFIG"], "w").close()
        if shutil.which("launchctl", path=path) != os.path.join(stubs, "launchctl"):
            print("FAIL the launchctl stub is not first on PATH; refusing to run install.sh")
            return 1

        def install(*args, extra_path=None, flag="--codex", home_dir=None):
            e = dict(env)
            if home_dir:
                e["HOME"] = home_dir
            if extra_path:
                e["PATH"] = os.pathsep.join([stubs, extra_path, py, "/usr/bin", "/bin"])  # the stub stays first
            r = subprocess.run(["sh", "install.sh", flag] + list(args), cwd=repo, env=e,
                               capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
            return r.returncode, r.stdout, r.stderr

        # 1. dry run: lists a link for every command into the given bin dir, creates nothing
        rc, out, err = install("--dry-run", "--bin-dir", binx)
        check("dry run: exits 0", rc == 0, err[-300:])
        missing = [c for c in COMMANDS
                   if "would: ln -s %s/bin/%s.py %s/%s" % (repo, c, binx, c) not in out]
        check("dry run: lists a link into --bin-dir for every command", not missing, "missing: %s" % missing)
        check("dry run: reports the state home (nothing to migrate) and writes no config",
              "nothing to migrate" in out and open(env["SESSION_NOTES_CONFIG"]).read() == "", out[-300:])
        check("dry run: creates no bin dir and no ~/.claude",
              not os.path.exists(binx) and not os.path.exists(os.path.join(home, ".claude")))

        # 2. real install (--yes): links every command, nothing under ~/.claude
        rc, out, err = install("--yes", "--bin-dir", binx)
        check("--yes install: exits 0", rc == 0, (out + err)[-400:])
        bad = [c for c in COMMANDS
               if not (os.path.islink(os.path.join(binx, c))
                       and os.readlink(os.path.join(binx, c)) == os.path.join(repo, "bin", c + ".py"))]
        check("--yes install: every command is a symlink to its bin/*.py", not bad, "bad: %s" % bad)
        cfgtxt = open(env["SESSION_NOTES_CONFIG"]).read()
        sh = os.path.join(home, ".local", "state", "session-notes")
        rs = subprocess.run([sys.executable, os.path.join(repo, "bin", "notes_config.py")],
                            env=dict(env, SESSION_NOTES_AGENT="codex"), capture_output=True, text=True, timeout=60)
        resolved = rs.stdout and __import__("json").loads(rs.stdout)["paths"]
        check("--yes install: no Claude home, so state lives in the state home (~/.local/state/session-notes) "
              "with nothing pinned in the config",
              cfgtxt == "" and resolved and resolved["state_dir"] == os.path.join(sh, "codex")
              and resolved["shared_state_dir"] == os.path.join(sh, "shared"), cfgtxt + rs.stderr)
        ctoml = open(os.path.join(home, ".codex", "config.toml")).read()
        check("--yes install: Codex writable_roots are the state home's codex/ and live/, not shared/",
              'writable_roots = ["%s", "%s"]' % (os.path.join(sh, "codex"), os.path.join(sh, "live")) in ctoml
              and os.path.isdir(os.path.join(sh, "codex")) and os.path.isdir(os.path.join(sh, "live")), ctoml)
        check("--yes install: no ~/.claude of any kind",
              not os.path.exists(os.path.join(home, ".claude")),
              "found: %s" % [f for f in tree_files(home) if "/.claude" in f][:5])
        check("--yes install: Codex side was set up (skills, hooks.json, launcher)",
              os.path.islink(os.path.join(home, ".codex", "skills", "reflect"))
              and os.path.isfile(os.path.join(home, ".codex", "hooks.json"))
              and os.path.isfile(os.path.join(home, ".local", "bin", "session-notes")))
        check("--yes install: PATH note printed when --bin-dir is not on PATH",
              "is not on your PATH" in out, out[-300:])
        if os.path.exists(os.path.join(binx, "wt")):
            wt = subprocess.run([os.path.join(binx, "wt"), "--help"], env=env, capture_output=True,
                                text=True, timeout=60, stdin=subprocess.DEVNULL)
            check("the linked wt command runs", wt.returncode == 0, (wt.stdout + wt.stderr)[-200:])
        else:
            check("the linked wt command runs", False, "wt was not linked")

        # 3. rerun is idempotent, and no PATH note when --bin-dir is on PATH
        rc, out, err = install("--yes", "--bin-dir", binx, extra_path=binx)
        check("rerun with --bin-dir on PATH: exits 0, no PATH note",
              rc == 0 and "is not on your PATH" not in out, (out + err)[-300:])

        # 3b. the hint lines the tools print when launched as a link (no .py) name a file that exists
        probe = (
            "import importlib.machinery as m, os, sys\n"
            "d = sys.argv[1]\n"
            "nb = m.SourceFileLoader('nb_link', os.path.join(d, 'bus_nudge')).load_module()\n"
            "sb = m.SourceFileLoader('sb_link', os.path.join(d, 'session_bus')).load_module()\n"
            "pull = os.path.expanduser(nb._BUS_CLI)\n"
            "line = sb.nudge_restart_line({}, agent_installed=False)\n"
            "restart = os.path.expanduser(line.rsplit(' ', 1)[1].rstrip(\"'\"))\n"
            "print(pull); print(restart)\n")

        def hint_paths(bindir, label):
            e = dict(env, PYTHONPATH=os.path.join(repo, "bin"), PYTHONDONTWRITEBYTECODE="1")
            r = subprocess.run([sys.executable, "-c", probe, bindir], env=e, capture_output=True,
                               text=True, timeout=60, stdin=subprocess.DEVNULL)
            got = r.stdout.split()
            check("%s: the nudge and restart hints name files that exist" % label,
                  r.returncode == 0 and len(got) == 2 and all(os.path.isfile(x) for x in got),
                  (r.stdout + r.stderr)[-300:])

        hint_paths(binx, "--codex links")
        home2, bin2 = os.path.join(tmp, "home2"), os.path.join(tmp, "bin2")
        os.makedirs(home2)
        rc, out, err = install("--yes", "--bin-dir", bin2, flag="--all", home_dir=home2)
        check("--all --yes install: exits 0", rc == 0, (out + err)[-300:])
        hint_paths(bin2, "--all links")

        # 3c. a machine that already has ~/.claude pins nothing
        home3 = os.path.join(tmp, "home3")
        os.makedirs(os.path.join(home3, ".claude"))
        cfg3 = os.path.join(tmp, "config3.toml")
        open(cfg3, "w").close()
        e3 = dict(env, HOME=home3, SESSION_NOTES_CONFIG=cfg3)
        r3 = subprocess.run(["sh", "install.sh", "--codex", "--yes", "--bin-dir", os.path.join(tmp, "bin3")],
                            cwd=repo, env=e3, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        # The default flipped to opt-in: `--yes` never enables the shared global store, so the config
        # stays empty (the earlier version of this check accepted the marked block too).
        sys.path.insert(0, os.path.join(ROOT, "bin"))
        import shared_store
        check("a Claude home present: state_dir is not pinned",
              r3.returncode == 0 and open(cfg3).read() == "",
              (r3.stdout + r3.stderr)[-300:])
        # the same install, read through global-state: the shared store is opt-in (it was the default),
        # so the config has no [global] block at all and the state is `new`
        st3 = subprocess.run([sys.executable, "bin/shared_store.py", "global-state"], cwd=repo, env=e3,
                             capture_output=True, text=True)
        check("a Claude home present, new install: the config has NO [global] block and the state is `new`",
              open(cfg3).read() == "" and shared_store.CONFIG_BEGIN not in open(cfg3).read()
              and st3.stdout.strip() == "new", repr(open(cfg3).read())[:300] + st3.stdout + st3.stderr[-200:])
        check("--yes install: prints the enable command instead of enabling the shared global store",
              "enable-global" in r3.stdout and "opt-in" in r3.stdout, r3.stdout[-400:])

        # a new install answered with empty input (no tty, stdin closed or empty): not enabled either.
        # install.sh only asks on a terminal; with no terminal it prints the command and enables nothing.
        home5 = os.path.join(tmp, "home5")
        os.makedirs(os.path.join(home5, ".claude"))
        cfg5 = os.path.join(tmp, "config5.toml")
        open(cfg5, "w").close()
        e5 = dict(env, HOME=home5, SESSION_NOTES_CONFIG=cfg5)
        r5 = subprocess.run(["sh", "install.sh", "--codex", "--bin-dir", os.path.join(tmp, "bin5")],
                            cwd=repo, env=e5, capture_output=True, text=True, timeout=120, input="\n")
        check("new install, empty answer, no --yes: the config has no [global] block",
              r5.returncode == 0 and open(cfg5).read() == "", (r5.stdout + r5.stderr)[-400:])
        check("new install, empty answer: no 'recommended' or [Y/n] wording, opt-in stated",
              "(recommended)" not in r5.stdout and "[Y/n]" not in r5.stdout and "opt-in" in r5.stdout,
              r5.stdout[-400:])

        # N1: a user who ALREADY turned the flag on (state `unmigrated`: copy pending) keeps the old
        # behavior: `--yes` completes the copy. Opt-in only changes the new/upgrade states.
        home6 = os.path.join(tmp, "home6")
        os.makedirs(os.path.join(home6, ".claude"))
        os.makedirs(os.path.join(home6, ".codex", "session-notes", "global"))
        with open(os.path.join(home6, ".codex", "session-notes", "global", "fact.md"), "w") as fh:
            fh.write("an old fact\n")
        cfg6 = os.path.join(tmp, "config6.toml")
        with open(cfg6, "w") as fh:
            fh.write(shared_store.config_block())
        e6 = dict(env, HOME=home6, SESSION_NOTES_CONFIG=cfg6)
        st6 = subprocess.run([sys.executable, "bin/shared_store.py", "global-state"], cwd=repo, env=e6,
                             capture_output=True, text=True).stdout.strip()
        r6 = subprocess.run(["sh", "install.sh", "--codex", "--yes", "--bin-dir", os.path.join(tmp, "bin6")],
                            cwd=repo, env=e6, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        st6b = subprocess.run([sys.executable, "bin/shared_store.py", "global-state"], cwd=repo, env=e6,
                              capture_output=True, text=True).stdout.strip()
        check("flag already on, copy pending: --yes completes the copy (state unmigrated -> shared)",
              r6.returncode == 0 and st6 == "unmigrated" and st6b == "shared",
              "%s -> %s\n%s" % (st6, st6b, (r6.stdout + r6.stderr)[-400:]))

        # N1r: flag on, copy pending, no terminal, no --yes: the text must not say "Not enabled ... opt-in"
        # (the flag IS on); it names the pending copy and the command that finishes it.
        home7 = os.path.join(tmp, "home7")
        os.makedirs(os.path.join(home7, ".claude"))
        os.makedirs(os.path.join(home7, ".codex", "session-notes", "global"))
        with open(os.path.join(home7, ".codex", "session-notes", "global", "fact.md"), "w") as fh:
            fh.write("an old fact\n")
        cfg7 = os.path.join(tmp, "config7.toml")
        with open(cfg7, "w") as fh:
            fh.write(shared_store.config_block())
        e7 = dict(env, HOME=home7, SESSION_NOTES_CONFIG=cfg7)
        r7 = subprocess.run(["sh", "install.sh", "--codex", "--bin-dir", os.path.join(tmp, "bin7")],
                            cwd=repo, env=e7, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        check("flag on, copy pending, no terminal: says the copy is pending, not 'Not enabled'",
              r7.returncode == 0 and "copy is still pending" in r7.stdout and "enable-global" in r7.stdout
              and "Not enabled" not in r7.stdout, r7.stdout[-500:])

        # N2 (round 2 of the global-store review): the [y/N] default on a REAL terminal. Everything above
        # runs without one, so the prompt was never reached; a pty answers every question with Enter.
        import pty
        import select
        import time
        home8 = os.path.join(tmp, "home8")
        os.makedirs(os.path.join(home8, ".claude"))
        os.makedirs(os.path.join(home8, ".codex"))      # both agents installed: the question is asked
        cfg8 = os.path.join(tmp, "config8.toml")
        open(cfg8, "w").close()
        e8 = dict(env, HOME=home8, SESSION_NOTES_CONFIG=cfg8)
        mfd, sfd = pty.openpty()
        proc = subprocess.Popen(["sh", "install.sh", "--codex", "--bin-dir", os.path.join(tmp, "bin8")],
                                cwd=repo, env=e8, stdin=sfd, stdout=sfd, stderr=sfd, close_fds=True)
        os.close(sfd)
        seen, deadline, last = b"", time.time() + 90, 0
        while proc.poll() is None and time.time() < deadline:
            ready, _w, _x = select.select([mfd], [], [], 0.5)
            if ready:
                try:
                    chunk = os.read(mfd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                seen += chunk
            # the driver answers every question, default-yes ones included (#331)
            nq = seen.count(b"[y/N]") + seen.count(b"[Y/n]")
            if nq > last:     # answer each question with a bare Enter
                last = nq
                os.write(mfd, b"\n")
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        os.close(mfd)
        text8 = seen.decode("utf-8", "replace")
        check("a real terminal: the global-store question is asked with [y/N]",
              "Use ONE global store shared by your installed agents" in text8 and "[y/N]" in text8, text8[-500:])
        check("a real terminal, bare Enter: the global store is NOT enabled (default no)",
              proc.returncode == 0 and open(cfg8).read() == "" and "Skipped; the global store stays per agent" in text8,
              str((proc.returncode, open(cfg8).read(), text8[-700:])))

        # Reinstall over a #144 copy, then simulate a normal reflect editing the shared copy.
        import notes_config
        slug = notes_config.encode_project_dir(home3)
        # the shared store is opt-in now: enable it explicitly first, as a user who opted in would
        en = subprocess.run([sys.executable, "bin/shared_store.py", "enable-global"], cwd=repo, env=e3,
                            capture_output=True, text=True)
        check("explicit enable-global on the new install succeeds", en.returncode == 0, (en.stdout + en.stderr)[-300:])
        legacy = os.path.join(home3, ".codex", "session-notes", "global")
        dest = os.path.join(home3, ".local", "share", "session-notes", "stores", slug)
        os.makedirs(legacy, exist_ok=True)
        for folder in (legacy, dest):
            with open(os.path.join(folder, "fact.md"), "w") as fh:
                fh.write("copied fact\n")
        receipt = ("Merged by shared_store.py migrate from:\n  claude: %s\n  codex:  %s\n"
                   "Those stores were left untouched; delete them when you are satisfied.\n"
                   "A scope manifest (the `manifest` key) was NOT copied: it stays where the config "
                   "points, so do not delete it with the old store.\n"
                   % (os.path.join(home3, ".claude", "projects", notes_config.claude_project_dir(home3), "memory"), legacy))
        with open(os.path.join(dest, "MIGRATED-FROM.txt"), "w") as fh:
            fh.write(receipt)
        preview = subprocess.run(["sh", "install.sh", "--codex", "--dry-run"], cwd=repo, env=e3,
                                 capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        check("legacy reinstall preview leaves confirmation for the apply step",
              preview.returncode == 0 and "already shared" not in preview.stdout
              and not os.path.exists(os.path.join(dest, ".MIGRATED-FROM.v2.txt")), preview.stdout[-300:])
        reinstall = subprocess.run(r3.args, cwd=repo, env=e3, capture_output=True, text=True,
                                   timeout=120, stdin=subprocess.DEVNULL)
        with open(os.path.join(dest, "fact.md"), "a") as fh:
            fh.write("edited since verification\n")
        state = subprocess.run([sys.executable, "bin/shared_store.py", "global-state"], cwd=repo,
                               env=e3, capture_output=True, text=True, check=True)
        check("installer records the verified legacy copy before the next reflect",
              reinstall.returncode == 0 and state.stdout.strip() == "shared",
              state.stdout + reinstall.stderr[-300:])

        # 4. no --bin-dir: nothing linked, and it says so
        rc, out, err = install("--dry-run")
        check("no --bin-dir: says the commands are not linked and names the flag",
              rc == 0 and "Commands not linked: pass --bin-dir" in out and "would: ln -s %s/bin/wt.py" % repo not in out,
              out[:300])
        return 1 if FAILS else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
