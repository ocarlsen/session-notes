#!/usr/bin/env python3
"""install.sh --codex and the Codex `[features] daemon_auto_start = false` offer (issue #331).

The key is written straight into config.toml (bin/rules_block.py codex-features); the codex binary
is never run (a stub on PATH logs any call). Uninstall removes the line only when the session-notes
marker comment sits directly above it. The end-of-run "Left for you:" block lists a declined or
unapplied offer with its command, and a running app-server (a stub pgrep) with the stop command.

Everything runs under a temp HOME from a copy of this checkout (install.sh refuses a linked
worktree; a copy has no .git), with launchctl, codex and pgrep stubbed first on PATH. The real home,
launchctl and codex are never reached."""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))
import rules_block  # noqa: E402
import uninstall  # noqa: E402

FAILS = []
KEY = "daemon_auto_start = false"


def check(name, ok, detail=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  " + str(detail)[-500:]))
    if not ok:
        FAILS.append(name)


def strip(text):
    left = []
    new, removed = uninstall.strip_config(text, "/nowhere/repo", "/nowhere/.codex",
                                          lambda what, why, how=None: left.append(what))
    return new, removed, left


def main():
    # 1. the apply -> strip round trip is byte-identical, for a fresh file and an existing table
    for label, orig in (("no file", ""), ("other tables only", '[projects."/x"]\ntrust_level = "trusted"\n'),
                        ("existing [features] with a key", '[features]\nother = true\n\n[tui]\nx = 1\n'),
                        ("existing empty [features] at the end", 'a = 1\n\n[features]\n')):
        added = rules_block.codex_features(orig)
        new, removed, left = strip(added)
        check("round trip (%s): the key was added, then removed byte for byte" % label,
              KEY in added and rules_block.FEATURES_COMMENT in added and not left
              and (new == orig or (label.startswith("existing empty") and new == 'a = 1\n')), repr(new))
        check("round trip (%s): apply twice is a no-op" % label, rules_block.codex_features(added) == added)
    # an empty [features] header that was already there is dropped with the key (it is then empty)
    # (the case above); a table with other keys keeps its header (the 'existing [features] with a key' case)
    for val in ("true", "false"):
        t = '[features]\ndaemon_auto_start = %s\n' % val
        check("an explicit %s is never changed" % val, rules_block.codex_features(t) == t)
    # 2. uninstall leaves an unmarked key and says so; and a marked line the user edited
    t = '[features]\n%s\n' % KEY
    new, removed, left = strip(t)
    check("uninstall: an unmarked daemon_auto_start = false is left, with a left: line",
          new == t and any("daemon_auto_start" in x for x in left), (new, left))
    t = '[features]\n%s\ndaemon_auto_start = true\n' % rules_block.FEATURES_COMMENT
    new, removed, left = strip(t)
    check("uninstall: a marked line the user changed is left, with a left: line",
          new == t and left, (new, left))

    # 3. install.sh --codex in a sandbox
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-features-"))
    try:
        repo = os.path.join(tmp, "repo")
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(".git", "worktrees", "__pycache__", "node_modules"))
        stubs = os.path.join(tmp, "stubs")
        os.makedirs(stubs)
        calls = os.path.join(tmp, "calls.txt")

        def stub(name, body):
            p = os.path.join(stubs, name)
            with open(p, "w") as fh:
                fh.write("#!/bin/sh\n%s\n" % body)
            os.chmod(p, 0o755)
        stub("launchctl", 'echo "launchctl $@" >> "%s"\nexit 0' % calls)
        stub("codex", 'echo "codex $@" >> "%s"\nexit 9' % calls)
        py = os.path.dirname(shutil.which("python3") or "/usr/bin/python3")
        path = os.pathsep.join([stubs, py, "/usr/bin", "/bin"])
        if shutil.which("launchctl", path=path) != os.path.join(stubs, "launchctl"):
            print("FAIL the launchctl stub is not first on PATH; refusing to run install.sh")
            return 1

        def run(home, *args, daemon=None, uninstall_=False):
            if daemon is None:
                if os.path.exists(os.path.join(stubs, "pgrep")):
                    os.remove(os.path.join(stubs, "pgrep"))
            else:
                stub("pgrep", "exit %d" % (0 if daemon else 1))
            cfg = os.path.join(tmp, "sn-config.toml")
            open(cfg, "w").close()
            env = {"HOME": home, "PATH": path, "SESSION_NOTES_CONFIG": cfg, "TERM": "dumb", "LANG": "en_US.UTF-8",
                   "PYTHONDONTWRITEBYTECODE": "1"}
            argv = ["sh", "install.sh"] + (["--uninstall"] if uninstall_ else []) + ["--codex"] + list(args)
            r = subprocess.run(argv + ["--bin-dir", os.path.join(home, "bin")], cwd=repo, env=env, capture_output=True,
                               text=True, timeout=180, stdin=subprocess.DEVNULL)
            assert home.startswith(tmp + os.sep)
            return r

        def left_block(out):
            return out.split("Left for you:", 1)[1] if "Left for you:" in out else ""

        for label, pre in (("fresh config", None), ("existing [features] table", '[features]\nother = true\n\n[tui]\nx = 1\n')):
            home = os.path.join(tmp, "home-" + label.split()[0])
            ch = os.path.join(home, ".codex")
            os.makedirs(ch)
            ct = os.path.join(ch, "config.toml")
            if pre is not None:
                open(ct, "w").write(pre)
            r = run(home, "--dry-run", daemon=False)
            check("%s: --dry-run shows the diff and writes nothing" % label,
                  r.returncode == 0 and "daemon_auto_start" in r.stdout and "+%s" % KEY in r.stdout
                  and (open(ct).read() == pre if pre is not None else not os.path.exists(ct)), r.stdout[-600:] + r.stderr[-300:])
            r = run(home, "--yes", daemon=False)
            txt = open(ct).read()
            check("%s: --yes sets the key under [features] with the marker above it" % label,
                  r.returncode == 0 and KEY in txt and rules_block.FEATURES_COMMENT + "\n" + KEY in txt
                  and "Set it" in r.stdout, r.stdout[-600:] + r.stderr[-300:])
            check("%s: accepted with no daemon running: no app-server line in the output" % label,
                  "app-server" not in left_block(r.stdout) and "pkill" not in r.stdout, left_block(r.stdout))
            check("%s: the stub codex was never invoked" % label,
                  not os.path.exists(calls) or not any(l.startswith("codex ") for l in open(calls)))
            once = txt
            r = run(home, "--yes", daemon=False)
            check("%s: a second install leaves the key line alone" % label,
                  open(ct).read().count(KEY) == 1 and "already set" in r.stdout and open(ct).read() == once)
            r = run(home, "--yes", daemon=True)
            lb = left_block(r.stdout)
            check("%s: key false and a daemon running: Left for you names the stop command" % label,
                  'pkill -f "codex app-server"' in lb and "stop it once" in lb, r.stdout[-600:])
            r = run(home, uninstall_=True, daemon=False, *["--yes"])
            back = open(ct).read() if os.path.exists(ct) else ""
            check("%s: uninstall removes the key; marker, and the table if it is empty" % label,
                  r.returncode == 0 and rules_block.FEATURES_COMMENT not in back and KEY not in back
                  and ("[features]" not in back if pre is None else "[features]\nother = true" in back),
                  r.stdout[-500:] + back)
            check("%s: install then uninstall leaves config.toml byte for byte as it was" % label,
                  back == (pre or ""), repr(back))

        # 4. not applied (no terminal, no --yes): the Left block carries the command; accepted: it does not
        home = os.path.join(tmp, "home-notty")
        os.makedirs(os.path.join(home, ".codex"))
        r = run(home, daemon=False)
        lb = left_block(r.stdout)
        check("not applied (no terminal): Left for you lists the codex features command",
              r.returncode == 0 and "codex features disable daemon_auto_start" in lb
              and (not os.path.exists(os.path.join(home, ".codex", "config.toml"))
                   or KEY not in open(os.path.join(home, ".codex", "config.toml")).read()), r.stdout[-700:])
        r = run(home, "--dry-run", daemon=True)
        check("--dry-run: no Left for you item for the offer or the daemon",
              "disable daemon_auto_start" not in left_block(r.stdout) and "pkill" not in r.stdout)
        # the old skipped-links content still prints inside the block
        home = os.path.join(tmp, "home-skip")
        os.makedirs(os.path.join(home, ".codex", "skills"))
        os.makedirs(os.path.join(home, "bin"))
        with open(os.path.join(home, "bin", "wt"), "w") as fh:
            fh.write("#!/bin/sh\n")
        r = run(home, "--yes", daemon=False)
        lb = left_block(r.stdout)
        check("skipped links print inside the Left for you block (once, with the old advice)",
              r.stdout.count("Not linked") == 1 and "    %s/bin/wt\n" % "~" in lb.replace(home, "~")
              and "run install.sh again" in lb, lb)

        # 5. a real terminal (pty): Enter to every question, or "y" at the daemon question only
        import pty
        import select
        import time

        def pty_install(home, yes_at_daemon):
            os.makedirs(os.path.join(home, ".codex"))
            stub("pgrep", "exit 1")
            cfg = os.path.join(tmp, "sn-config-pty.toml")
            open(cfg, "w").close()
            env = {"HOME": home, "PATH": path, "SESSION_NOTES_CONFIG": cfg, "TERM": "dumb", "LANG": "en_US.UTF-8",
                   "PYTHONDONTWRITEBYTECODE": "1"}
            assert home.startswith(tmp + os.sep)
            mfd, sfd = pty.openpty()
            proc = subprocess.Popen(["sh", "install.sh", "--codex", "--bin-dir", os.path.join(home, "bin")], cwd=repo,
                                    env=env, stdin=sfd, stdout=sfd, stderr=sfd, close_fds=True)
            os.close(sfd)
            seen, last, deadline = b"", 0, time.time() + 120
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
                nq = seen.count(b"[y/N]")
                if nq > last:   # a question was just printed: answer it
                    last = nq
                    asking_daemon = seen.rstrip().endswith(b"Set it (keeping a timestamped backup)? [y/N]")
                    os.write(mfd, b"y\n" if (yes_at_daemon and asking_daemon) else b"\n")
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            os.close(mfd)
            return proc.returncode, seen.decode("utf-8", "replace")

        for label, yes in (("bare Enter", False), ('"y" + Enter', True)):
            home = os.path.join(tmp, "home-pty-" + ("y" if yes else "enter"))
            rc, text = pty_install(home, yes)
            ctp = os.path.join(home, ".codex", "config.toml")
            cfgtxt = open(ctp).read() if os.path.exists(ctp) else ""
            lb = left_block(text)
            check("a real terminal, %s at the daemon question: asked as [y/N]" % label,
                  rc == 0 and "Set it (keeping a timestamped backup)? [y/N]" in text, text[-500:])
            check("a real terminal, %s: [Y/n] appears nowhere in the output" % label, "[Y/n]" not in text, text[-500:])
            if yes:
                check("a real terminal, \"y\": the marked key is set",
                      rules_block.FEATURES_COMMENT + "\n" + KEY in cfgtxt, cfgtxt)
                check("a real terminal, \"y\": Left for you has no daemon-command item",
                      "disable daemon_auto_start" not in lb and "pkill" not in text, lb)
            else:
                check("a real terminal, bare Enter: config.toml has no daemon_auto_start",
                      "daemon_auto_start" not in cfgtxt, cfgtxt)
                check("a real terminal, bare Enter: Left for you shows the codex features command",
                      "codex features disable daemon_auto_start" in lb, text[-500:])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n%s" % ("all passed" if not FAILS else "FAILED: %d: %s" % (len(FAILS), "; ".join(FAILS))))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
