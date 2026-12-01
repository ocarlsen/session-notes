#!/usr/bin/env python3
"""global_heartbeat.py -- did the shared global memory load in this Codex session?

When [global] shared is on, hooks/codex_global_start.py (the second SessionStart handler) calls
stamp() once it has built its context without raising, even when the store is empty (the normal state
of a new install), so a stamp means the handler is registered, trusted and ran clean (a handler that
raised leaves none): a small empty file named for the session id under
<state home>/codex/global-start/. The per-prompt hook (hooks/time_sense.py, registered for Codex
on UserPromptSubmit) calls missing_line() on every prompt. It returns ONE line, once per session,
when the flag is on and the session has no stamp (the handler was not registered, not trusted in
/hooks or crashed, or the session was already open when the flag was turned on);
it returns "" otherwise, so the common case is silent.

Codex only (SESSION_NOTES_AGENT=codex): Claude loads the global store through CLAUDE.md imports.
Never raises: a heartbeat must not break a prompt.

    python3 global_heartbeat.py --selftest
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import notes_config  # noqa: E402

LINE = ("the global memory did not load in this session: start a new Codex session, and if this line comes "
        "back there, run `sh install.sh --codex` and trust codex_global_start in /hooks")
MAX_AGE = 30 * 86400  # stamps of dead sessions are pruned after 30 days


def stamp_dir():
    return os.path.join(notes_config.state_home(), "codex", "global-start")


def session_id(payload, env=None):
    """The Codex session id from a hook payload, else $CODEX_THREAD_ID; "" when neither names one.
    Reduced to a safe file name."""
    env = os.environ if env is None else env
    raw = ""
    if isinstance(payload, dict):
        raw = str(payload.get("session_id") or "")
    raw = raw or str(env.get("CODEX_THREAD_ID") or "")
    return "".join(c for c in raw if c.isalnum() or c in "-_")[:64]


def _is_codex(env=None):
    env = os.environ if env is None else env
    return (env.get("SESSION_NOTES_AGENT") or "").strip().lower() == "codex"


def stamp(payload, cfg=None, env=None, now=None):
    """Record that the global handler ran for this session. True when a stamp was written."""
    try:
        cfg = cfg or notes_config.load()
        sid = session_id(payload, env)
        if not sid or not _is_codex(env) or not notes_config.global_shared(cfg):
            return False
        d = stamp_dir()
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid), "w") as fh:
            fh.write("")
        now = time.time() if now is None else now
        for e in os.scandir(d):  # prune dead sessions
            if e.is_file() and now - e.stat().st_mtime > MAX_AGE:
                os.unlink(e.path)
        return True
    except Exception:
        return False


def missing_line(payload, cfg=None, env=None):
    """LINE once per session when the flag is on and no stamp exists; "" otherwise."""
    try:
        cfg = cfg or notes_config.load()
        sid = session_id(payload, env)
        if not sid or not _is_codex(env) or not notes_config.global_shared(cfg):
            return ""
        d = stamp_dir()
        if os.path.exists(os.path.join(d, sid)) or os.path.exists(os.path.join(d, sid + ".warned")):
            return ""
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + ".warned"), "w") as fh:
            fh.write("")
        return LINE
    except Exception:
        return ""


def selftest():
    import tempfile
    fails = []

    def check(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    with tempfile.TemporaryDirectory() as home:
        os.environ["HOME"] = home
        os.environ["SESSION_NOTES_AGENT"] = "codex"
        on, off = {"global": {"shared": True}}, {"global": {"shared": False}}
        p = {"session_id": "s-1"}
        check("flag on, no stamp: the first prompt gets the one line", missing_line(p, on) == LINE)
        check("the line is one line, names the new-session step first, then the install and trust step",
              "\n" not in LINE and chr(0x2014) not in LINE and "start a new Codex session" in LINE and "sh install.sh --codex" in LINE
              and LINE.index("start a new Codex session") < LINE.index("sh install.sh --codex")
              and "codex_global_start" in LINE and "/hooks" in LINE)
        check("the line names the fix", "install.sh --codex" in LINE and "codex_global_start" in LINE and "/hooks" in LINE)
        check("the second prompt of that session is silent", missing_line(p, on) == "")
        check("a stamp written by the handler keeps the session silent",
              stamp({"session_id": "s-2"}, on) and missing_line({"session_id": "s-2"}, on) == ""
              and os.path.isfile(os.path.join(stamp_dir(), "s-2")))
        check("the stamp sits under the agent-neutral state home",
              stamp_dir().startswith(os.path.join(home, ".local", "state", "session-notes") + os.sep))
        check("flag off: silent, and no stamp is written",
              missing_line({"session_id": "s-3"}, off) == "" and not stamp({"session_id": "s-3"}, off)
              and not os.path.exists(os.path.join(stamp_dir(), "s-3")))
        check("no session id: silent and no stamp", missing_line({}, on) == "" and not stamp({}, on))
        check("$CODEX_THREAD_ID names the session when the payload does not",
              missing_line({}, on, env={"SESSION_NOTES_AGENT": "codex", "CODEX_THREAD_ID": "t9"}) == LINE
              and os.path.exists(os.path.join(stamp_dir(), "t9.warned")))
        check("not Codex (Claude): silent even with the flag on",
              missing_line({"session_id": "c1"}, on, env={"SESSION_NOTES_AGENT": "claude"}) == "")
        check("a hostile id cannot leave the stamp dir",
              stamp({"session_id": "../../x"}, on) and not os.path.exists(os.path.join(home, "x"))
              and os.path.isfile(os.path.join(stamp_dir(), "x")))
        old = time.time() - 40 * 86400
        os.utime(os.path.join(stamp_dir(), "s-2"), (old, old))
        stamp({"session_id": "s-4"}, on)
        check("stamps of dead sessions are pruned", not os.path.exists(os.path.join(stamp_dir(), "s-2")))
    # the real hooks, as Codex runs them: the SessionStart handler stamps, the prompt hook warns
    import json
    import subprocess
    repo = os.path.dirname(HERE)
    with tempfile.TemporaryDirectory() as home:
        cfgf = os.path.join(home, "config.toml")
        with open(cfgf, "w") as fh:
            fh.write("[global]\nshared = true\n")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "SESSION_NOTES_CONFIG": cfgf,
               "SESSION_NOTES_AGENT": "codex"}

        def hook(name, sid):
            r = subprocess.run([sys.executable, os.path.join(repo, "hooks", name)], input=json.dumps({"session_id": sid}),
                               capture_output=True, text=True, env=env, timeout=60)
            return r.stdout
        check("e2e: a prompt with no SessionStart stamp prints the one line", LINE in hook("time_sense.py", "e1"))
        check("e2e: the second prompt of that session does not repeat it", LINE not in hook("time_sense.py", "e1"))
        hook("codex_global_start.py", "e5")
        check("e2e: a handler with nothing to load (empty store) still stamps, and the next prompt is silent",
              os.path.isfile(os.path.join(home, ".local", "state", "session-notes", "codex", "global-start", "e5"))
              and LINE not in hook("time_sense.py", "e5"))
        for sid in ("e7", "e8"):  # a new install: flag on, empty store, session after session
            hook("codex_global_start.py", sid)
            check("e2e: flag on, empty store, session %s: the first prompt does not print the line" % sid,
                  LINE not in hook("time_sense.py", sid))
        os.environ["HOME"] = home  # this block's own home: the store path below must match the hook's
        store = notes_config.shared_global_store(notes_config.load(env=dict(env)))
        os.makedirs(store, exist_ok=True)
        with open(os.path.join(store, "MEMORY.md"), "w") as fh:
            fh.write("# Memory Index\n\n- [A](a.md) - a note\n")
        hook("codex_global_start.py", "e2")
        check("e2e: codex_global_start stamps the session", os.path.isfile(os.path.join(
            home, ".local", "state", "session-notes", "codex", "global-start", "e2")))
        check("e2e: after the stamp the first prompt is silent about it", LINE not in hook("time_sense.py", "e2"))
        with open(cfgf, "w") as fh:
            fh.write("[global\nshared = true\n")  # unparseable: build_context raises
        check("e2e: a handler whose build_context raises leaves no stamp and prints nothing",
              not hook("codex_global_start.py", "e6") and not os.path.exists(os.path.join(
                  home, ".local", "state", "session-notes", "codex", "global-start", "e6")))
        with open(cfgf, "w") as fh:
            fh.write("")
        check("e2e: flag off, the first prompt never mentions it and the handler stamps nothing",
              LINE not in hook("time_sense.py", "e3") and not hook("codex_global_start.py", "e4")
              and not os.path.exists(os.path.join(home, ".local", "state", "session-notes", "codex", "global-start", "e4")))
    print("all ok" if not fails else "%d failed" % len(fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(selftest() if "--selftest" in sys.argv else 0)
