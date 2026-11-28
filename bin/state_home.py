#!/usr/bin/env python3
"""state_home -- move session-notes runtime state into one agent-neutral home.

The home is ~/.local/state/session-notes (notes_config.STATE_HOME, a fixed path):

    shared/   session-bus, bcast.jsonl, pane_state, session_panes.json, session_peers_log.jsonl,
              bus_nudge.lock, last-check.json. NOT a Codex writable root: a sandboxed Codex
              command must not be able to write the bus or the pane registry.
    claude/   reflect.lock, review/, time-sense/, errors/ for Claude.
    codex/    the same four for Codex. A Codex writable root.
    live/     live-context.md. A Codex writable root.

Removing either agent then cannot take shared state with it. Memory stores are not state and do
not move here.

    python3 state_home.py plan [--json]            what a migration would move (changes nothing)
    python3 state_home.py migrate [--dry-run]      move an older layout into the home
    python3 state_home.py verify                   check the home (nothing resolves into an agent home)
    python3 state_home.py roots --codex-dir DIR    the two Codex writable roots, one per line
    python3 state_home.py codex-roots --codex-dir DIR [--config FILE] [--apply]
                                                    preview (or apply) the managed writable_roots

MIGRATION moves by an ALLOWLIST of session-notes file names, never whole directories: a Claude
state dir also holds files that are not ours. A symlink at an old path is followed and the REAL
target moves; the link itself is removed. No compatibility links are left behind (every writer
replaces files with os.replace, which would fork a link from its target). Old directories stay
in place, empty of the moved files, so a second run has nothing to do.

It REFUSES (exit 1, saying why, changing nothing) only when the bus_nudge lock is held, a
non-stale reflect.lock exists in either agent's state, or a pane is "working". Undelivered or
staged bus mail is carried over, not a reason to refuse.

Order, as `migrate --dry-run` prints it: launchctl bootout of the bus-nudge job, the checks (the
job is stopped first because it holds the lock), the moves, the config edit (an explicit
`state_dir` that names an old location is removed so the default applies), verification, then
the job's plist is rewritten and bootstrapped again. A refusal bootstraps the job back.
"""
import argparse
import difflib
import fcntl
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import notes_config  # noqa: E402

# What belongs in the shared dir, per agent, and in live/. File names only: these are the names
# session-notes' own tools write, so nothing else in an old state dir is ever touched.
SHARED_NAMES = ("session-bus", "bcast.jsonl", "pane_state", "session_panes.json",
                "session_peers_log.jsonl", "bus_nudge.lock", "last-check.json")
AGENT_NAMES = ("reflect.lock", "reflect.lock.breaking", "review", "time-sense", "errors")
LIVE_NAMES = ("live-context.md", "live-context.md.lock")
JOB = "bus-nudge"


class StateError(Exception):
    pass


# ------------------------------------------------------------------ layout
def layout(home=None):
    home = home or notes_config.state_home()
    return {"home": home, "shared": os.path.join(home, "shared"),
            "claude": os.path.join(home, "claude"), "codex": os.path.join(home, "codex"),
            "live": os.path.join(home, "live")}


def roots(codex_dir=None, env=None):
    """The two Codex writable roots: <home>/codex and the live file's directory."""
    env = os.environ if env is None else env
    cfg = notes_config.load(None, dict(env, SESSION_NOTES_AGENT="codex"))
    lay = layout(cfg["paths"]["state_home"])
    out = [lay["codex"], os.path.dirname(cfg["live"]["path"])]
    for r in out:
        if notes_config._under(lay["shared"], r):
            raise StateError("the writable root %s would contain %s, which a sandboxed Codex must "
                             "not be able to write (the bus and pane registry live there); move "
                             "live.path out of the state home's root" % (r, lay["shared"]))
    return out


def _norm(p):
    return os.path.normpath(os.path.expanduser(p))


def _config_state_dir(env):
    """(config path, raw explicit state_dir string or None, config text)."""
    path = notes_config.config_path(env)
    if not os.path.exists(path):
        return path, None, ""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    value = (notes_config.parse_toml(text).get("paths") or {}).get("state_dir")
    if isinstance(value, str) and value.strip():
        return path, value, text
    return path, None, text


def sources(env=None):
    """What an older layout looks like on this machine: {"claude": [dirs], "codex": [dirs],
    "live": [dirs], "notes": [lines about explicit settings left alone], "config": (path,
    legacy state_dir value or None)}."""
    env = os.environ if env is None else env
    cfg = notes_config.load(None, env)
    home = cfg["paths"]["state_home"]
    claude_home = cfg["paths"]["claude_home"]
    codex_home = cfg["agent"]["codex_home"]
    cpath, raw, _ = _config_state_dir(env)
    notes = []
    claude = [os.path.join(claude_home, "session-notes", "state"),
              os.path.join(home, "state")]  # the old Codex-only pin
    legacy_value = None
    if raw is not None:
        d = notes_config._abs(raw, os.path.dirname(cpath))
        if (notes_config._under(d, claude_home) or notes_config._under(d, codex_home)
                or _norm(d) == _norm(os.path.join(home, "state"))):
            claude.insert(0, d)
            legacy_value = raw
        elif not notes_config._under(d, home):
            notes.append("paths.state_dir = %s is an explicit location outside every agent home;"
                         " left alone (remove it from the config to use %s)" % (d, home))
    seen, ordered = set(), []
    for d in claude:
        if _norm(d) not in seen:
            seen.add(_norm(d))
            ordered.append(d)
    codex = [os.path.join(codex_home, "session-notes", "state")]
    live = []
    if _norm(cfg["live"]["path"]) == _norm(os.path.join(layout(home)["live"], "live-context.md")):
        live.append(home)  # the old default: live-context.md at the root of the state home
    return {"claude": ordered, "codex": codex, "live": live, "notes": notes,
            "config": (cpath, legacy_value), "home": home,
            "claude_home": claude_home, "codex_home": codex_home}


def plan(env=None):
    """The moves, in the order they run: [{"src", "real", "dst", "link"}], plus conflicts."""
    src = sources(env)
    lay = layout(src["home"])
    moves, conflicts, claimed = [], [], {}

    def want(d, names, dst_dir):
        for name in names:
            p = os.path.join(d, name)
            if not os.path.lexists(p):
                continue
            real = os.path.realpath(p)
            dst = os.path.join(dst_dir, name)
            link = os.path.islink(p)
            if link and not os.path.exists(p):
                moves.append({"src": p, "real": None, "dst": dst, "link": True, "dangling": True})
                continue
            if any(notes_config._under(real, v) for v in
                   (lay["shared"], lay["claude"], lay["codex"], lay["live"])):
                continue  # already inside the new layout
            if dst in claimed:
                conflicts.append("%s and %s both want %s" % (claimed[dst], p, dst))
                continue
            if os.path.lexists(dst):
                conflicts.append("%s exists already (from %s)" % (dst, p))
                continue
            claimed[dst] = p
            moves.append({"src": p, "real": real, "dst": dst, "link": link, "dangling": False})

    for d in src["claude"]:
        want(d, SHARED_NAMES, lay["shared"])
        want(d, AGENT_NAMES, lay["claude"])
    for d in src["codex"]:
        want(d, AGENT_NAMES, lay["codex"])
    for d in src["live"]:
        want(d, LIVE_NAMES, lay["live"])
    return {"moves": moves, "conflicts": conflicts, "sources": src}


# ------------------------------------------------------------------ checks
def _flock_held(path):
    """True when another process holds the flock bus_nudge takes on `path`. A probe that never
    writes (bus_nudge.acquire_single_instance truncates and rewrites the pid), so a refusal
    leaves the file byte-identical."""
    try:
        fh = open(path, "r")
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False
    finally:
        fh.close()


def blockers(pl, now=None):
    """Reasons a migration must not run now, from the plan's sources (old paths) and the home."""
    import reflect_lock
    import session_peers
    now = now or time.time()
    src = pl["sources"]
    lay = layout(src["home"])
    out = []
    shared_dirs = list(src["claude"]) + [lay["shared"]]
    for d in shared_dirs:
        p = os.path.join(d, "bus_nudge.lock")
        if os.path.exists(p) and _flock_held(os.path.realpath(p)):
            out.append("the bus_nudge loop is running (it holds %s)" % p)
    agent_dirs = list(src["claude"]) + list(src["codex"]) + [lay["claude"], lay["codex"]]
    for d in agent_dirs:
        p = os.path.join(d, "reflect.lock")
        if not os.path.exists(p):
            continue
        with reflect_lock._using(os.path.realpath(p)):
            holder, age = reflect_lock.read_lock()
            if holder is not None and not reflect_lock.break_reason(holder, age):
                out.append("a reflect is in progress (%s held by %s, %ds old)"
                           % (p, holder.get("session"), int(age or 0)))
    for d in shared_dirs:
        ps = os.path.join(d, "pane_state")
        if not os.path.isdir(ps):
            continue
        for name in sorted(os.listdir(ps)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(ps, name)) as fh:
                    rec = json.load(fh)
            except (OSError, ValueError):
                continue
            ts = rec.get("ts")
            if (rec.get("state") == "working" and isinstance(ts, (int, float))
                    and now - ts < session_peers.WORKING_MAX_S):
                out.append("a pane is working (%s)" % os.path.join(ps, name))
    for c in pl["conflicts"]:
        out.append("conflict: " + c)
    return out


# ------------------------------------------------------------------ the move
def _move(m):
    os.makedirs(os.path.dirname(m["dst"]), exist_ok=True)
    if m["dangling"]:
        os.unlink(m["src"])
        return
    real = m["real"] if m["link"] else m["src"]
    if _same_fs(real, m["dst"]):
        os.replace(real, m["dst"])
    else:
        _copy_move(real, m["dst"])
    if m["link"]:
        os.unlink(m["src"])  # the link now dangles; no compatibility link is left in its place


def _same_fs(a, b):
    try:
        return os.stat(a).st_dev == os.stat(os.path.dirname(b)).st_dev
    except OSError:
        return False


def _copy_move(src, dst):
    import shutil
    shutil.move(src, dst)


def verify(env=None):
    """Problems with the home: anything in it that resolves under an agent home. [] = clean."""
    env = os.environ if env is None else env
    cfg = notes_config.load(None, env)
    home = cfg["paths"]["state_home"]
    homes = [cfg["paths"]["claude_home"], cfg["agent"]["codex_home"]]
    problems = []
    if not os.path.isdir(home):
        return problems
    for dp, dn, fn in os.walk(home):
        for name in dn + fn:
            p = os.path.join(dp, name)
            real = os.path.realpath(p)
            for h in homes:
                if notes_config._under(real, h):
                    problems.append("%s resolves to %s, under %s" % (p, real, h))
    return problems


def _strip_state_dir(text, legacy_value):
    """The config text without its `state_dir = <legacy value>` line (in [paths])."""
    out, in_paths, removed = [], False, False
    for ln in text.splitlines(True):
        if re.match(r"^\s*\[", ln):
            in_paths = bool(re.match(r"^\s*\[paths\]\s*(#.*)?$", ln))
        elif in_paths and not removed and re.match(r"^\s*state_dir\s*=", ln):
            try:
                val = notes_config.parse_toml(ln.strip() + "\n").get("state_dir")
            except notes_config.ConfigError:
                val = None
            if val == legacy_value:
                removed = True
                continue
        out.append(ln)
    return "".join(out), removed


def _launchctl(run, *args):
    return run(["launchctl"] + list(args), capture_output=True, text=True)


def migrate(env=None, dry_run=False, out=None, run=subprocess.run, platform=None, user_home=None):
    out = out or sys.stdout
    env = os.environ if env is None else env
    pl = plan(env)
    cpath, legacy_value = pl["sources"]["config"]
    for n in pl["sources"]["notes"]:
        out.write("note: %s\n" % n)
    todo = bool(pl["moves"]) or legacy_value is not None
    if not todo and not pl["conflicts"]:
        out.write("nothing to migrate: %s is already the state home\n" % pl["sources"]["home"])
        return 0
    user_home = user_home or os.path.expanduser("~")
    plat = platform or sys.platform
    import launch_agents as launch
    on_mac = plat == "darwin" and launch.installed(JOB, user_home)
    target = "gui/%d/%s" % (os.getuid(), launch.label(JOB))
    plist = launch.plist_path(JOB, user_home)
    out.write("%s: state home %s\n" % ("would migrate" if dry_run else "migrating", pl["sources"]["home"]))
    step = 1
    if on_mac:
        out.write("%d. launchctl bootout %s   (stops the bus_nudge loop, which holds its lock)\n" % (step, target))
        step += 1
    out.write("%d. refuse if the bus_nudge lock is held, a reflect.lock is live or a pane is working\n" % step)
    step += 1
    for m in pl["moves"]:
        what = "drop the dangling link %s" % m["src"] if m["dangling"] else (
            "move %s -> %s%s" % (m["real"], m["dst"], "  (real target of the link %s)" % m["src"] if m["link"] else ""))
        out.write("%d. %s\n" % (step, what))
        step += 1
    if legacy_value is not None:
        out.write("%d. remove `state_dir = %s` from %s (the default is the state home)\n"
                  % (step, json.dumps(legacy_value), cpath))
        step += 1
    out.write("%d. verify that nothing in %s resolves under an agent home\n" % (step, pl["sources"]["home"]))
    step += 1
    if on_mac:
        out.write("%d. rewrite %s and launchctl bootstrap gui/%d it\n" % (step, plist, os.getuid()))
    blocked = blockers(pl)
    if dry_run:
        for b in blocked:
            out.write("would refuse: %s\n" % b)
        return 0
    was_loaded = False
    if on_mac:
        was_loaded = _launchctl(run, "print", target).returncode == 0
        if was_loaded:
            _launchctl(run, "bootout", target)
    blocked = blockers(pl)
    if blocked:
        out.write("refused, nothing changed:\n")
        for b in blocked:
            out.write("  - %s\n" % b)
        if was_loaded:
            _launchctl(run, "bootstrap", "gui/%d" % os.getuid(), plist)
        return 1
    for m in pl["moves"]:
        _move(m)
        out.write("moved %s\n" % m["dst"])
    if legacy_value is not None:
        with open(cpath, encoding="utf-8") as fh:
            text = fh.read()
        new, removed = _strip_state_dir(text, legacy_value)
        if removed:
            notes_config.parse_toml(new)  # never write a file the loader would refuse
            with open(cpath + ".bak-session-notes", "w", encoding="utf-8") as fh:
                fh.write(text)
            with open(cpath, "w", encoding="utf-8") as fh:  # through a symlink, never replacing it
                fh.write(new)
            out.write("removed state_dir from %s (backup %s.bak-session-notes)\n" % (cpath, cpath))
    problems = verify(env)
    if problems:
        out.write("verify FAILED:\n")
        for p in problems:
            out.write("  - %s\n" % p)
        return 1
    out.write("verified: nothing in the state home resolves under an agent home\n")
    if on_mac:
        import plistlib
        import shutil
        python = shutil.which("python3") or sys.executable
        with open(plist, "wb") as fh:
            fh.write(plistlib.dumps(launch.job_spec(JOB, python, user_home)))
        _launchctl(run, "bootstrap", "gui/%d" % os.getuid(), plist)
        out.write("rewrote %s and bootstrapped it\n" % plist)
    return 0


# ------------------------------------------------------------------ Codex writable_roots
_TABLE = re.compile(r"^\s*\[sandbox_workspace_write\]\s*(#.*)?$")
_HEADER = re.compile(r"^\s*\[")


def _array_end(lines, i):
    """Index of the last line of the array that starts on lines[i], scanning outside strings."""
    depth, seen = 0, False
    j = i
    while j < len(lines):
        k, q = 0, None
        ln = lines[j]
        while k < len(ln):
            ch = ln[k]
            if q:
                if ch == "\\" and q == '"':
                    k += 1
                elif ch == q:
                    q = None
            elif ch in "\"'":
                q = ch
            elif ch == "#":
                break
            elif ch == "[":
                depth += 1
                seen = True
            elif ch == "]":
                depth -= 1
            k += 1
        if seen and depth <= 0:
            return j
        j += 1
    raise ValueError("unterminated writable_roots array")


def _array_items(text):
    """The strings of a TOML array of strings (comments allowed)."""
    body = text[text.index("[") + 1:text.rindex("]")]
    items, k = [], 0
    while k < len(body):
        ch = body[k]
        if ch in "\"'":
            j = k + 1
            while j < len(body) and body[j] != ch:
                j += 2 if (ch == '"' and body[j] == "\\") else 1
            if j >= len(body):
                raise ValueError("unterminated string in writable_roots")
            raw = body[k:j + 1]
            items.append(json.loads(raw) if ch == '"' else raw[1:-1])
            k = j + 1
        elif ch == "#":
            while k < len(body) and body[k] != "\n":
                k += 1
        elif ch in " \t\r\n,":
            k += 1
        else:
            raise ValueError("writable_roots holds something that is not a string: %r" % body[k:k + 20])
    return items


def rewrite_roots(text, managed, legacy):
    """(new text, status). Only the managed entries change: entries naming a `legacy` path are
    dropped, missing `managed` ones appended, everything else the user wrote kept in order.
    status: "changed", "unchanged" or "no-table" (no [sandbox_workspace_write] table)."""
    lines = text.splitlines(True)
    h = next((i for i, ln in enumerate(lines) if _TABLE.match(ln)), None)
    if h is None:
        return text, "no-table"
    end = next((i for i in range(h + 1, len(lines)) if _HEADER.match(lines[i])), len(lines))
    r = next((i for i in range(h + 1, end) if re.match(r"^\s*writable_roots\s*=", lines[i])), None)
    mnorm = [_norm(m) for m in managed]
    lnorm = {_norm(x) for x in legacy} - set(mnorm)
    if r is None:
        keep, last = [], r
    else:
        last = _array_end(lines, r)
        keep = _array_items("".join(lines[r:last + 1]).split("=", 1)[1])
    new = [x for x in keep if _norm(x) not in lnorm]
    have = {_norm(x) for x in new}
    new += [m for m in managed if _norm(m) not in have]
    if r is not None and new == keep:
        return text, "unchanged"
    line = "writable_roots = [%s]\n" % ", ".join(json.dumps(x) for x in new)
    if r is None:
        if lines[h] and not lines[h].endswith("\n"):
            lines[h] += "\n"
        lines.insert(h + 1, line)
    else:
        if not lines[last].endswith("\n") and last == len(lines) - 1:
            line = line.rstrip("\n")
        lines[r:last + 1] = [line]
    return "".join(lines), "changed"


def codex_roots(config, codex_dir, apply=False, out=None, env=None):
    out = out or sys.stdout
    managed = roots(codex_dir, env)
    legacy = [os.path.join(codex_dir, "session-notes"), layout()["home"]]
    if not os.path.exists(config):
        out.write("no-table: %s does not exist; install.sh creates it with the managed roots\n" % config)
        return 0
    with open(config, encoding="utf-8") as fh:
        text = fh.read()
    try:
        new, status = rewrite_roots(text, managed, legacy)
    except ValueError as exc:
        out.write("cannot edit writable_roots in %s (%s); set it by hand to include:\n" % (config, exc))
        for m in managed:
            out.write("  %s\n" % json.dumps(m))
        return 1
    if status == "no-table":
        out.write("no-table: %s has no [sandbox_workspace_write] table\n" % config)
        return 0
    if status == "unchanged":
        out.write("unchanged: writable_roots already holds %s\n" % ", ".join(managed))
        return 0
    out.write("writable_roots in %s: replaces the old session-notes entries with the managed ones"
              " (%s), keeps yours\n" % (config, ", ".join(managed)))
    for ln in difflib.unified_diff(text.splitlines(), new.splitlines(), "before", "after", lineterm="", n=1):
        out.write(ln + "\n")
    if apply:
        with open(config + ".bak-session-notes", "w", encoding="utf-8") as fh:
            fh.write(text)
        with open(config, "w", encoding="utf-8") as fh:
            fh.write(new)
        for m in managed:
            os.makedirs(m, exist_ok=True)
        out.write("wrote %s (backup %s.bak-session-notes); created the roots\n" % (config, config))
    return 0


# ------------------------------------------------------------------ CLI
def main(argv=None):
    ap = argparse.ArgumentParser(prog="state_home.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("migrate")
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("verify")
    p = sub.add_parser("roots")
    p.add_argument("--codex-dir")
    p = sub.add_parser("codex-roots")
    p.add_argument("--codex-dir", required=True)
    p.add_argument("--config")
    p.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "plan":
            pl = plan()
            if a.json:
                print(json.dumps({"moves": pl["moves"], "conflicts": pl["conflicts"],
                                  "blockers": blockers(pl)}, indent=2))
                return 0
            return migrate(dry_run=True)
        if a.cmd == "migrate":
            return migrate(dry_run=a.dry_run)
        if a.cmd == "verify":
            problems = verify()
            for x in problems:
                print(x)
            print("clean" if not problems else "%d problem(s)" % len(problems))
            return 1 if problems else 0
        if a.cmd == "roots":
            for r in roots(a.codex_dir):
                print(r)
            return 0
        if a.cmd == "codex-roots":
            return codex_roots(a.config or os.path.join(a.codex_dir, "config.toml"), a.codex_dir, apply=a.apply)
    except (notes_config.ConfigError, StateError, OSError) as exc:
        print("state_home: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
