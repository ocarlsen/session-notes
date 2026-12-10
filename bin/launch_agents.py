#!/usr/bin/env python3
"""launch_agents -- run session-notes' background jobs as macOS LaunchAgents.

Two jobs, each installed only after a yes:

  nightly-check   nightly_check.py every night at 04:00: the memory checks for
                  every installed agent. Output goes to the log.
  bus-nudge       bus_nudge.py, started at login and restarted by launchd if it
                  exits, so idle sessions wake for bus mail without a tmux pane
                  kept open for the loop.

    python3 launch_agents.py status
    python3 launch_agents.py install nightly-check [--yes] [--dry-run]
    python3 launch_agents.py install bus-nudge [--yes] [--dry-run]
    python3 launch_agents.py uninstall bus-nudge [--bootout]
    python3 launch_agents.py --selftest

macOS only for now. Logs: ~/Library/Logs/session-notes/<job>.{out,err}.
"""
import argparse
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile

BIN = os.path.dirname(os.path.realpath(__file__))
# The path the user's links point at (abspath, not realpath), so a job runs the
# linked tool when there is one, the same rule as session_bus's restart line.
LAUNCH_BIN = os.path.dirname(os.path.abspath(__file__))

PREFIX = "com.session-notes."
NIGHTLY_HOUR = 4
JOBS = ("nightly-check", "bus-nudge")


def label(job):
    return PREFIX + job


def plist_path(job, home=None):
    home = home or os.path.expanduser("~")
    return os.path.join(home, "Library", "LaunchAgents", label(job) + ".plist")


def log_dir(home=None):
    return os.path.join(home or os.path.expanduser("~"), "Library", "Logs", "session-notes")


def job_path_env(which=shutil.which):
    """PATH for a job. launchd starts jobs with a bare PATH that usually lacks tmux
    (Homebrew puts it in /opt/homebrew/bin), so the dir tmux lives in goes first."""
    dirs = []
    tmux = which("tmux")
    if tmux:
        dirs.append(os.path.dirname(tmux))
    for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if d not in dirs:
            dirs.append(d)
    return ":".join(dirs)


def job_spec(job, python, home=None, which=shutil.which):
    """The plist dict for one job."""
    home = home or os.path.expanduser("~")
    script = {"nightly-check": "nightly_check.py", "bus-nudge": "bus_nudge.py"}[job]
    spec = {
        "Label": label(job),
        "ProgramArguments": [python, os.path.join(LAUNCH_BIN, script)],
        "EnvironmentVariables": {"HOME": home, "PATH": job_path_env(which)},
        "WorkingDirectory": home,
        "StandardOutPath": os.path.join(log_dir(home), job + ".out"),
        "StandardErrorPath": os.path.join(log_dir(home), job + ".err"),
        "ProcessType": "Background",
    }
    # A Claude config dir other than ~/.claude: the job must read the same one the install did.
    # Resolved the way install.sh resolves its CLAUDE_DIR (CLAUDE_CONFIG_DIR, else CLAUDE_HOME), and
    # absolute: the job runs from the home folder, not the folder the install ran in.
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.environ.get("CLAUDE_HOME")
    if cfg_dir:
        spec["EnvironmentVariables"]["CLAUDE_CONFIG_DIR"] = os.path.abspath(os.path.expanduser(cfg_dir))
    if job == "nightly-check":
        spec["StartCalendarInterval"] = {"Hour": NIGHTLY_HOUR, "Minute": 0}
    else:
        spec["RunAtLoad"] = True
        spec["KeepAlive"] = True
        # A loop that crashes at start (a bad config, say) is restarted at most once a
        # minute, so its traceback cannot flood the unrotated .err log.
        spec["ThrottleInterval"] = 60
        # The loop prints one line per state change; unbuffered so the log is live.
        spec["EnvironmentVariables"]["PYTHONUNBUFFERED"] = "1"
    return spec


def describe(job):
    return {"nightly-check": "the memory checks every night at %02d:00" % NIGHTLY_HOUR,
            "bus-nudge": "the bus_nudge loop, at login and restarted if it exits"}[job]


def kickstart_line(job):
    return "launchctl kickstart -k gui/%d/%s" % (os.getuid(), label(job))


def install(job, dry=False, yes=False, home=None, ask=None, out=None, run=subprocess.run,
            platform=None, python=None):
    out = out or sys.stdout
    if (platform or sys.platform) != "darwin":
        out.write("launch_agents: macOS only for now; run %s yourself on this system\n"
                  % job)
        return 0
    python = python or shutil.which("python3") or sys.executable
    path = plist_path(job, home)
    data = plistlib.dumps(job_spec(job, python, home)).decode("utf-8")
    out.write("%s: %s\n  %s\n" % (job, describe(job), path))
    if dry:
        out.write(data)
        return 0
    if os.path.exists(path):
        out.write("already installed; leaving it (uninstall first to change it)\n")
        return 0
    if not yes and not (ask or _ask)("Install it?"):
        out.write("not installed\n")
        return 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.makedirs(log_dir(home), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(data)
    r = run(["launchctl", "load", "-w", path], capture_output=True, text=True)
    if r.returncode != 0:
        out.write("wrote %s, but launchctl load failed: %s\n" % (path, (r.stderr or "").strip()))
        return 1
    out.write("installed and loaded: %s\n" % label(job))
    return 0


def bootout_argv(job, uid=None):
    return ["launchctl", "bootout", "gui/%d/%s" % (os.getuid() if uid is None else uid, label(job))]


def runs_checkout(job, repo, home=None):
    """True when the installed plist for `job` runs a script of THIS checkout's bin/ (what
    install.sh --uninstall must prove before it removes a job)."""
    try:
        with open(plist_path(job, home), "rb") as fh:
            args = plistlib.load(fh)["ProgramArguments"]
        script = os.path.realpath(os.path.expanduser(args[1]))
    except (OSError, ValueError, KeyError, IndexError, TypeError, plistlib.InvalidFileException):
        return False
    return script.startswith(os.path.join(os.path.realpath(repo), "bin") + os.sep)


def uninstall(job, home=None, out=None, run=subprocess.run, bootout=False):
    """Stop the job and remove its plist. `bootout` stops it with `launchctl bootout` (leaves
    launchd's disabled-jobs list alone); the default is the older `unload -w`."""
    out = out or sys.stdout
    path = plist_path(job, home)
    if not os.path.exists(path):
        out.write("%s: not installed\n" % job)
        return 0
    r = run(bootout_argv(job) if bootout else ["launchctl", "unload", "-w", path], capture_output=True, text=True)
    if bootout and r.returncode != 0:
        # not loaded (never started, or already stopped) is fine; still loaded means the job keeps running
        # under a plist we are about to delete, so keep the plist and say so
        loaded = run(["launchctl", "print", bootout_argv(job)[2]], capture_output=True, text=True)
        if loaded.returncode == 0:
            out.write("%s: launchctl bootout failed (rc %s: %s) and the job is still loaded; kept %s\n"
                      % (job, r.returncode, (r.stderr or "").strip(), path))
            return 1
    os.remove(path)
    out.write("%s: unloaded and removed %s\n" % (job, path))
    return 0


def installed(job, home=None):
    return os.path.exists(plist_path(job, home))


def status(home=None, out=None):
    out = out or sys.stdout
    for job in JOBS:
        out.write("%-14s %s\n" % (job, "installed (%s)" % plist_path(job, home)
                                  if installed(job, home) else "not installed"))
    return 0


def _ask(q):
    if not sys.stdin.isatty():
        return False
    try:
        return input(q + " [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def selftest():
    fails = []

    def check(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    class Buf(object):
        text = ""

        def write(self, s):
            self.text += s

    calls = []

    def run(argv, **kw):
        calls.append(argv)

        class R(object):
            returncode, stderr = 0, ""
        return R()

    with tempfile.TemporaryDirectory() as home:
        def which(name):
            return "/opt/tools/bin/tmux" if name == "tmux" else None
        bn = job_spec("bus-nudge", "/usr/bin/python3", home, which)
        check("bus-nudge: KeepAlive + RunAtLoad, no calendar",
              bn["KeepAlive"] is True and bn["RunAtLoad"] is True and "StartCalendarInterval" not in bn)
        check("bus-nudge restarts at most once a minute", bn["ThrottleInterval"] == 60)
        check("job PATH starts with the dir tmux lives in",
              bn["EnvironmentVariables"]["PATH"].split(":")[0] == "/opt/tools/bin")
        check("bus-nudge runs the linked bus_nudge.py",
              bn["ProgramArguments"][1] == os.path.join(LAUNCH_BIN, "bus_nudge.py"))
        nc = job_spec("nightly-check", "/usr/bin/python3", home, which)
        check("nightly-check: a calendar job, not kept alive",
              nc["StartCalendarInterval"] == {"Hour": NIGHTLY_HOUR, "Minute": 0}
              and "KeepAlive" not in nc)

        saved_cd = os.environ.pop("CLAUDE_CONFIG_DIR", None)
        saved_ch = os.environ.pop("CLAUDE_HOME", None)
        try:
            without = job_spec("nightly-check", "/usr/bin/python3", home, which)
            os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(home, ".claude-other")
            with_var = job_spec("nightly-check", "/usr/bin/python3", home, which)
            with_bus = job_spec("bus-nudge", "/usr/bin/python3", home, which)
        finally:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            if saved_cd is not None:
                os.environ["CLAUDE_CONFIG_DIR"] = saved_cd
            if saved_ch is not None:
                os.environ["CLAUDE_HOME"] = saved_ch
        check("plist: no CLAUDE_CONFIG_DIR in the job when the variable is unset",
              "CLAUDE_CONFIG_DIR" not in without["EnvironmentVariables"])
        check("plist: CLAUDE_CONFIG_DIR is written into both jobs when set at install time",
              with_var["EnvironmentVariables"].get("CLAUDE_CONFIG_DIR") == os.path.join(home, ".claude-other")
              and with_bus["EnvironmentVariables"].get("CLAUDE_CONFIG_DIR") == os.path.join(home, ".claude-other"))
        saved_h = os.environ.pop("CLAUDE_HOME", None)
        saved_c = os.environ.pop("CLAUDE_CONFIG_DIR", None)
        try:
            os.environ["CLAUDE_HOME"] = "~/.claude-h"
            via_home = job_spec("nightly-check", "/usr/bin/python3", home, which)
            os.environ["CLAUDE_CONFIG_DIR"] = "rel-dir"
            rel = job_spec("nightly-check", "/usr/bin/python3", home, which)
        finally:
            os.environ.pop("CLAUDE_HOME", None)
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            for k, v in (("CLAUDE_HOME", saved_h), ("CLAUDE_CONFIG_DIR", saved_c)):
                if v is not None:
                    os.environ[k] = v
        check("plist: CLAUDE_HOME alone is carried as CLAUDE_CONFIG_DIR, expanded and absolute",
              via_home["EnvironmentVariables"].get("CLAUDE_CONFIG_DIR") == os.path.expanduser("~/.claude-h"))
        check("plist: a relative CLAUDE_CONFIG_DIR is written absolute",
              os.path.isabs(rel["EnvironmentVariables"]["CLAUDE_CONFIG_DIR"]))
        check("plist: the variable adds nothing else to the job",
              {k: v for k, v in with_var["EnvironmentVariables"].items() if k != "CLAUDE_CONFIG_DIR"}
              == without["EnvironmentVariables"])

        b = Buf()
        install("bus-nudge", dry=True, home=home, out=b, run=run, platform="darwin")
        check("--dry-run prints a valid plist and writes nothing",
              plistlib.loads(b.text[b.text.index("<?xml"):].encode())["Label"] == label("bus-nudge")
              and not os.path.exists(plist_path("bus-nudge", home)) and not calls)
        b = Buf()
        install("bus-nudge", home=home, out=b, run=run, platform="darwin", ask=lambda q: False)
        check("no yes: nothing written or loaded",
              "not installed" in b.text and not os.path.exists(plist_path("bus-nudge", home))
              and not calls)
        b = Buf()
        rc = install("bus-nudge", yes=True, home=home, out=b, run=run, platform="darwin")
        check("--yes: plist written and loaded",
              rc == 0 and installed("bus-nudge", home)
              and calls == [["launchctl", "load", "-w", plist_path("bus-nudge", home)]])
        b = Buf()
        install("bus-nudge", yes=True, home=home, out=b, run=run, platform="darwin")
        check("a second install leaves the existing job alone",
              "already installed" in b.text and len(calls) == 1)
        uninstall("bus-nudge", home=home, out=Buf(), run=run)
        check("uninstall unloads and removes",
              not installed("bus-nudge", home) and calls[-1][:2] == ["launchctl", "unload"])
        install("bus-nudge", yes=True, home=home, out=Buf(), run=run, platform="darwin")
        check("runs_checkout: a plist running this checkout's bus_nudge.py",
              runs_checkout("bus-nudge", os.path.dirname(BIN), home)
              and not runs_checkout("bus-nudge", os.path.join(home, "elsewhere"), home)
              and not runs_checkout("nightly-check", os.path.dirname(BIN), home))
        uninstall("bus-nudge", home=home, out=Buf(), run=run, bootout=True)
        check("uninstall --bootout boots the job out, then removes the plist",
              not installed("bus-nudge", home) and calls[-1][:2] == ["launchctl", "bootout"]
              and calls[-1][2].endswith("/" + label("bus-nudge")))
        install("bus-nudge", yes=True, home=home, out=Buf(), run=run, platform="darwin")

        def failing(argv, **kw):
            class R(object):
                returncode, stderr = (5 if argv[1] == "bootout" else 0), "boom"   # print says: still loaded
            return R()

        b = Buf()
        rc = uninstall("bus-nudge", home=home, out=b, run=failing, bootout=True)
        check("bootout fails and the job is still loaded: plist kept, rc 1",
              rc == 1 and installed("bus-nudge", home) and "still loaded" in b.text)

        def not_loaded(argv, **kw):
            class R(object):
                returncode, stderr = (5 if argv[1] in ("bootout", "print") else 0), "not found"
            return R()
        rc = uninstall("bus-nudge", home=home, out=Buf(), run=not_loaded, bootout=True)
        check("bootout fails but the job is not loaded: plist removed", rc == 0 and not installed("bus-nudge", home))
        b = Buf()
        install("bus-nudge", yes=True, home=home, out=b, run=run, platform="linux")
        check("not macOS: says so, writes nothing",
              "macOS only" in b.text and not installed("bus-nudge", home))

    print("all ok" if not fails else "%d FAILED" % len(fails))
    return 0 if not fails else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", nargs="?", choices=["status", "install", "uninstall"])
    ap.add_argument("job", nargs="?", choices=JOBS)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--bootout", action="store_true", help="uninstall: stop the job with launchctl bootout")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if a.cmd in ("install", "uninstall") and not a.job:
        ap.error("%s needs a job: %s" % (a.cmd, ", ".join(JOBS)))
    if a.cmd == "install":
        return install(a.job, dry=a.dry_run, yes=a.yes)
    if a.cmd == "uninstall":
        return uninstall(a.job, bootout=a.bootout)
    return status()


if __name__ == "__main__":
    sys.exit(main())
