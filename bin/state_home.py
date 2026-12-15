#!/usr/bin/env python3
"""state_home -- move session-notes runtime state into one agent-neutral home.

The home is ~/.local/state/session-notes (notes_config.STATE_HOME, a fixed path):

    shared/   session-bus, bcast.jsonl, pane_state, session_panes.json, session_peers_log.jsonl,
              bus_nudge.lock, last-check.json. NOT a Codex writable root: a sandboxed Codex
              command must not be able to write the bus or the pane registry.
    claude/   reflect.lock, review/, time-sense/, errors/ for Claude.
    codex/    the same four for Codex. A Codex writable root.
    live/     live-context.md. A Codex writable root.
    audit/    merges.jsonl, the append-only record of every `wt merge` (#318). NOT a Codex
              writable root: a sandboxed command must not be able to rewrite the record.

Removing either agent then cannot take shared state with it. Memory stores are not state and do
not move here.

    python3 state_home.py plan [--json]            what a migration would do (changes nothing)
    python3 state_home.py migrate [--dry-run] [--fix-roots]
                                                    move an older layout into the home
    python3 state_home.py verify                   nothing resolves into an agent home, and no
                                                    Codex writable root contains shared/
    python3 state_home.py roots                    the two Codex writable roots, one per line
    python3 state_home.py codex-roots [--config FILE] [--apply]
                                                    preview (or apply) the managed writable_roots
    (plan, migrate, verify, roots and codex-roots take --codex-dir DIR, default agent.codex_home)

MIGRATION moves by an ALLOWLIST of session-notes file names, never whole directories: a Claude
state dir also holds files that are not ours. A symlink at an old path is followed and the REAL
target moves; the link itself is removed. No compatibility links are left behind (every writer
replaces files with os.replace, which would fork a link from its target). Old directories stay
in place, empty of the moved files, so a second run has nothing to do.

A destination that already exists is MERGED, entry by entry, because ordinary use creates it
between a pull and the migration (a hook writes shared/pane_state, a note creates live/): per-file
directories (pane_state, time-sense, review, errors, session-bus) merge their entries; the append
only ledgers (bus.jsonl, bcast.jsonl, session_peers_log.jsonl, live-context.md) get the old
file's missing lines appended in order; state files that are rebuilt anyway (session_panes.json,
last-check.json, locks) keep the new one. Two files of the same name with different content
that are none of those are a true conflict: migrate refuses and prints the next step.

An explicit `paths.state_dir` under an agent home (or the old `.../session-notes/state` pin) is
legacy: its line is removed from the config so the default applies. Any other explicit location
is the user's own and is left alone, as is the default dir's leftovers when an explicit dir is
set: those are reported, never claimed. Codex state moves only when the config will resolve to
<home>/codex afterwards.

It REFUSES (exit 1, saying why, changing nothing) when the bus_nudge lock is held, a non-stale
reflect.lock exists in either agent's state, a pane is "working", a true conflict exists, the
config edit would not apply, or a Codex writable root contains shared/ (a sandboxed Codex could
then forge the bus). `--fix-roots` (install.sh --codex) rewrites the managed roots first;
a root of the user's own that contains shared/ is never edited, only named.
Undelivered or staged bus mail is carried over, not a reason to refuse.

Order, as `migrate --dry-run` prints it: launchctl bootout of the bus-nudge job (only if it is
loaded; the loop holds the lock), a wait of up to LOCK_WAIT seconds for that lock to be released,
the checks, the roots fix, the moves and merges, the config edit
(computed before anything moves), verification, then launchctl bootstrap of the job (only if it
was loaded). The job's plist is not touched: nothing in it names a state path. Every early exit
bootstraps the job back, and a launchctl failure is reported with a nonzero exit.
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
# Same-name files that merge when both exist: append-only ledgers (the old file's lines the new
# one lacks are appended, in order), and files rebuilt anyway (the new one is kept).
LEDGERS = ("bus.jsonl", "bcast.jsonl", "session_peers_log.jsonl", "live-context.md")
REPLACEABLE = ("session_panes.json", "last-check.json", "bus_nudge.lock", "reflect.lock",
               "reflect.lock.breaking", "live-context.md.lock")
# One small per-pane or per-session record per file: the same name in both places means the new
# one is current. (errors/ files are append-only traces and merge like ledgers.)
KEEP_NEW_DIRS = ("pane_state", "time-sense", "primed", "turn")
JOB = "bus-nudge"
# Written when a migration completes: from then on the old default dirs are only ever reported.
MARKER = ".state-home-migrated"
# `launchctl bootout` returns before the old bus_nudge has exited and dropped its flock: wait this
# long (polling every LOCK_POLL seconds) for the lock before the blockers look at it.
LOCK_WAIT = 10.0
LOCK_POLL = 0.2


class StateError(Exception):
    pass


# ------------------------------------------------------------------ layout
def layout(home=None):
    home = home or notes_config.state_home()
    return {"home": home, "shared": os.path.join(home, "shared"),
            "claude": os.path.join(home, "claude"), "codex": os.path.join(home, "codex"),
            "live": os.path.join(home, "live")}


def _norm(p):
    return os.path.normpath(os.path.expanduser(p))


def _codex_cfg(env, codex_dir=None):
    env = dict(os.environ if env is None else env, SESSION_NOTES_AGENT="codex")
    cfg = notes_config.load(None, env)
    if codex_dir:
        cfg["agent"]["codex_home"] = os.path.expanduser(codex_dir)
    return cfg


def _contains(root, path):
    """True when `path` is `root` or lies under it. On macOS the default filesystem ignores case, so
    `~/.local/State` and `~/.local/state` are one directory: compare case-folded there (a false
    positive only refuses a root, never opens one)."""
    path, root = os.path.realpath(path), os.path.realpath(root)
    if sys.platform == "darwin":
        path, root = path.casefold(), root.casefold()
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def root_refusal(root, state, shared, grants):
    """Why `root` may not be a Codex writable root, or None. `state` is the Codex state root (the first
    managed root); anything else is the live file's directory, so the remedy names the right setting."""
    fix = ("Move paths.state_home (or paths.state_dir) so the Codex state root is not above it"
           if root == state else "Move live.path to a folder of its own")
    if _contains(root, shared):
        return ("the writable root %s would contain %s, which a sandboxed Codex must not be able to "
                "write (the bus and pane registry live there). %s" % (root, shared, fix))
    if grants and _contains(root, grants):
        return ("the writable root %s would contain %s, where the merge-consent grants are kept; a "
                "sandboxed Codex must not be able to write them. %s" % (root, grants, fix))
    return None


def roots(codex_dir=None, env=None, assume_default=None):
    """The two Codex writable roots, for the layout the config will resolve to once any legacy
    state_dir is removed (`assume_default`, by default read from the config): <home>/codex, or
    the resolved Codex state dir when a custom explicit state_dir keeps it under codex_home; and
    the live file's directory."""
    if assume_default is None:
        assume_default = sources(env, codex_dir)["after_default"]
    cfg = _codex_cfg(env, codex_dir)
    lay = layout(cfg["paths"]["state_home"])
    state = lay["codex"] if assume_default else cfg["paths"]["state_dir"]
    shared = lay["shared"] if assume_default else cfg["paths"]["shared_state_dir"]
    out = [state, os.path.dirname(cfg["live"]["path"])]
    grants = consent_grant_dir()
    for r in out:
        why = root_refusal(r, state, shared, grants)
        if why:
            raise StateError(why)
    return out


def consent_grant_dir():
    """The directory of the merge-consent grant file (a fixed path under the passwd home, never
    $HOME), or None when the hook module cannot be imported from this checkout."""
    hooks = os.path.join(os.path.dirname(HERE), "hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    try:
        import merge_consent
    except ImportError:
        return None
    return os.path.dirname(merge_consent.grants_path())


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


def _has_names(d):
    return [n for n in SHARED_NAMES + AGENT_NAMES if os.path.lexists(os.path.join(d, n))]


def sources(env=None, codex_dir=None):
    """What an older layout looks like on this machine."""
    env = os.environ if env is None else env
    cfg = notes_config.load(None, env)
    home = cfg["paths"]["state_home"]
    claude_home = cfg["paths"]["claude_home"]
    codex_home = os.path.expanduser(codex_dir) if codex_dir else cfg["agent"]["codex_home"]
    cpath, raw, _ = _config_state_dir(env)
    notes = []
    defaults = [os.path.join(claude_home, "session-notes", "state"),
                os.path.join(home, "state")]  # the old default, and the old Codex-only pin
    legacy_value = None
    explicit = None
    if raw is not None:
        explicit = notes_config._abs(raw, os.path.dirname(cpath))
        if (notes_config._under(explicit, claude_home) or notes_config._under(explicit, codex_home)
                or _norm(explicit) == _norm(os.path.join(home, "state"))):
            legacy_value = raw
        elif not notes_config._under(explicit, home):
            notes.append("paths.state_dir = %s is an explicit location outside every agent home;"
                         " left alone (remove it from the config to use %s)" % (explicit, home))
    after_default = raw is None or legacy_value is not None
    migrated = os.path.exists(os.path.join(home, MARKER))
    if raw is None and not migrated:
        claude = defaults
        leftovers = []
    elif raw is None:
        claude = []
        leftovers = defaults
    elif legacy_value is not None:
        claude = [explicit]
        leftovers = [d for d in defaults if _norm(d) != _norm(explicit)]
    else:
        claude = []
        leftovers = defaults
    for d in leftovers:
        names = _has_names(d)
        if names:
            notes.append("%s still holds %s from an older layout; it was not the live state dir, so it is"
                         " reported, never migrated" % (d, ", ".join(names)))
    codex = [os.path.join(codex_home, "session-notes", "state")] if after_default else []
    live = []
    if _norm(cfg["live"]["path"]) == _norm(os.path.join(layout(home)["live"], "live-context.md")):
        live.append(home)  # the old default: live-context.md at the root of the state home
    for s in cfg["scopes"]:
        lf = s.get("live_file")
        if lf and _norm(os.path.dirname(lf)) == _norm(home):
            notes.append("scope %s: live_file %s sits in the state home's root, which is not a Codex"
                         " writable root and is not migrated; move it (for example into %s/live) and"
                         " update the config" % (s["name"], lf, home))
    return {"claude": claude, "leftovers": leftovers, "codex": codex, "live": live, "notes": notes,
            "config": (cpath, legacy_value), "home": home, "after_default": after_default,
            "claude_home": claude_home, "codex_home": codex_home}


# ------------------------------------------------------------------ the plan: moves and merges
def _lines(path):
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        return fh.read().splitlines()


def _same_bytes(a, b):
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            return fa.read() == fb.read()
    except OSError:
        return False


def _merge(s, d, ops, conflicts):
    """Plan merging the existing path s (a real path) into the existing destination d."""
    if os.path.realpath(s) == os.path.realpath(d):
        return
    sdir, ddir = os.path.isdir(s), os.path.isdir(d)
    if sdir and ddir:
        for name in sorted(os.listdir(s)):
            cs, cd = os.path.join(s, name), os.path.join(d, name)
            if not os.path.lexists(cd):
                ops.append(("move", cs, cs, cd))
            else:
                _merge(cs, cd, ops, conflicts)
        ops.append(("rmdir", s))
        return
    if sdir != ddir:
        conflicts.append("%s is a %s but %s is a %s; keep one and remove the other, then re-run"
                         % (s, "directory" if sdir else "file", d, "directory" if ddir else "file"))
        return
    name = os.path.basename(d)
    if _same_bytes(s, d):
        ops.append(("drop", s, "identical to " + d))
    elif os.path.basename(os.path.dirname(d)) == "seen" and not name.endswith(".lock"):
        # the per-session delivery ledger ("<msg id> <offers>"): losing the old one re-delivers mail
        ops.append(("seenmerge", s, d))
    elif name in LEDGERS or os.path.basename(os.path.dirname(d)) == "errors":
        have = set(_lines(d))
        extra = [ln for ln in _lines(s) if ln not in have]
        ops.append(("append", s, d, len(extra)))
    elif name in REPLACEABLE or os.path.basename(os.path.dirname(d)) in KEEP_NEW_DIRS:
        ops.append(("drop", s, "kept the new %s" % d))
    else:
        conflicts.append("%s and %s differ and are not mergeable; keep one (delete the other, or move"
                         " it aside) and run migrate again" % (s, d))


def _plan_name(d, name, dst_dir, lay, ops, conflicts, planned):
    p = os.path.join(d, name)
    if not os.path.lexists(p):
        return
    dst = os.path.join(dst_dir, name)
    if os.path.islink(p) and not os.path.exists(p):
        ops.append(("dangle", p))
        return
    real = os.path.realpath(p)
    if any(notes_config._under(real, v) for v in (lay["shared"], lay["claude"], lay["codex"], lay["live"])):
        return  # already inside the new layout
    if dst in planned:
        conflicts.append("%s and %s both want %s; keep one and remove the other, then re-run"
                         % (planned[dst], p, dst))
        return
    planned[dst] = p
    if not os.path.lexists(dst):
        ops.append(("move", p, real, dst))
    else:
        _merge(real, dst, ops, conflicts)
        if real != p:
            ops.append(("unlink", p))


def _strip_state_dir(text, legacy_value):
    """The config text without its `state_dir = <legacy value>` line (in [paths]), and whether a
    line was removed. The value is read with a regex, not the TOML parser, so what is removed is
    exactly the line that was matched."""
    out, in_paths, removed = [], False, False
    for ln in text.splitlines(True):
        if re.match(r"^\s*\[", ln):
            in_paths = bool(re.match(r"^\s*\[paths\]\s*(#.*)?$", ln))
        elif in_paths and not removed:
            m = re.match(r"""^\s*state_dir\s*=\s*("(?:[^"\\]|\\.)*"|'[^']*')\s*(#.*)?$""", ln.rstrip("\r\n"))
            if m:
                tok = m.group(1)
                try:
                    val = json.loads(tok) if tok[0] == '"' else tok[1:-1]
                except ValueError:
                    val = None
                if val == legacy_value:
                    removed = True
                    continue
        out.append(ln)
    return "".join(out), removed


def plan(env=None, codex_dir=None):
    """{"ops": [...], "conflicts": [...], "sources": {...}, "config_edit": (path, old, new) or None,
    "config_problem": str or None}. An op is one of ("move", src_path, real, dst), ("append", src,
    dst, n_lines), ("drop", src, why), ("rmdir", dir), ("unlink", link), ("dangle", link)."""
    src = sources(env, codex_dir)
    lay = layout(src["home"])
    ops, conflicts, planned = [], [], {}
    for d in src["claude"]:
        for name in SHARED_NAMES:
            _plan_name(d, name, lay["shared"], lay, ops, conflicts, planned)
        for name in AGENT_NAMES:
            _plan_name(d, name, lay["claude"], lay, ops, conflicts, planned)
    for d in src["codex"]:
        for name in AGENT_NAMES:
            _plan_name(d, name, lay["codex"], lay, ops, conflicts, planned)
    for d in src["live"]:
        for name in LIVE_NAMES:
            _plan_name(d, name, lay["live"], lay, ops, conflicts, planned)
    cpath, legacy_value = src["config"]
    edit, problem = None, None
    if legacy_value is not None:
        with open(cpath, encoding="utf-8") as fh:
            text = fh.read()
        new, removed = _strip_state_dir(text, legacy_value)
        if not removed:
            problem = ("cannot find the line `state_dir = %s` in %s to remove (it is set in a form this"
                       " tool will not edit); remove it by hand, then run migrate again"
                       % (json.dumps(legacy_value), cpath))
        else:
            notes_config.parse_toml(new)  # never plan a file the loader would refuse
            edit = (cpath, text, new)
    return {"ops": ops, "conflicts": conflicts, "sources": src, "config_edit": edit,
            "config_problem": problem}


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


def current_roots(text):
    """The writable_roots list in the [sandbox_workspace_write] table, or None (no table or key)."""
    lines = text.splitlines(True)
    h = next((i for i, ln in enumerate(lines) if _TABLE.match(ln)), None)
    if h is None:
        return None
    end = next((i for i in range(h + 1, len(lines)) if _HEADER.match(lines[i])), len(lines))
    r = next((i for i in range(h + 1, end) if re.match(r"^\s*writable_roots\s*=", lines[i])), None)
    if r is None:
        return None
    return _array_items("".join(lines[r:_array_end(lines, r) + 1]).split("=", 1)[1])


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


def _containing(rs, shared):
    """The roots in `rs` that contain the shared dir (a sandboxed Codex could write the bus)."""
    return [r for r in rs if notes_config._under(shared, os.path.expanduser(r))]


def roots_status(env=None, codex_dir=None, assume_default=None, config=None):
    """What the Codex config.toml says about writable roots, against the shared dir:
    {"config", "text", "new", "status", "managed", "legacy", "exposed" (roots that contain shared/
    now), "unfixable" (those still containing it after the managed rewrite: the user's own),
    "shared"}. A missing config or table exposes nothing."""
    cfg = _codex_cfg(env, codex_dir)
    lay = layout(cfg["paths"]["state_home"])
    codex_home = cfg["agent"]["codex_home"]
    path = config or os.path.join(codex_home, "config.toml")
    if assume_default is None:
        assume_default = sources(env, codex_dir)["after_default"]
    managed = roots(codex_dir, env, assume_default)
    # Everything is judged as the config WILL resolve: a legacy explicit state_dir is about to be
    # removed, so the managed roots and the shared/ check use <home>/codex and <home>/shared
    future = assume_default
    legacy = [r for r in (os.path.join(codex_home, "session-notes"), lay["home"])
              if _norm(r) not in {_norm(m) for m in managed}]
    shared = lay["shared"] if future else cfg["paths"]["shared_state_dir"]
    res = {"config": path, "text": "", "new": "", "status": "no-table", "managed": managed,
           "legacy": legacy, "exposed": [], "unfixable": [], "shared": shared}
    if not os.path.exists(path):
        res["status"] = "no-file"
        return res
    with open(path, encoding="utf-8") as fh:
        res["text"] = fh.read()
    try:
        res["new"], res["status"] = rewrite_roots(res["text"], managed, legacy)
        res["exposed"] = _containing(current_roots(res["text"]) or [], shared)
        res["unfixable"] = _containing(current_roots(res["new"]) or [], shared)
    except ValueError as exc:
        res["status"], res["error"] = "unparseable", str(exc)
    return res


def _fix_hint(codex_dir, migrating=False):
    """The command that repairs an exposing root: while a legacy state_dir is still to be
    migrated, `migrate --fix-roots` (it fixes the roots and moves the state together); after that,
    `codex-roots --apply`."""
    sub = "migrate --fix-roots" if migrating else "codex-roots --apply"
    return "python3 %s %s%s" % (os.path.join(HERE, "state_home.py"), sub,
                                " --codex-dir %s" % codex_dir if codex_dir else "")


def codex_roots(config, codex_dir, apply=False, out=None, env=None, assume_default=None):
    out = out or sys.stdout
    st = roots_status(env, codex_dir, assume_default, config)
    if st["status"] == "no-file":
        out.write("no-table: %s does not exist; install.sh creates it with the managed roots\n" % config)
        return 0
    if st["status"] == "no-table":
        out.write("no-table: %s has no [sandbox_workspace_write] table\n" % config)
        return 0
    if st["status"] == "unparseable":
        out.write("cannot edit writable_roots in %s (%s); set it by hand to include:\n" % (config, st["error"]))
        for m in st["managed"]:
            out.write("  %s\n" % json.dumps(m))
        return 1
    if st["unfixable"]:
        out.write("refused: these writable_roots in %s contain %s, so a sandboxed Codex could write the bus"
                  " and the pane registry; they are yours, so remove them by hand:\n" % (config, st["shared"]))
        for r in st["unfixable"]:
            out.write("  %s\n" % json.dumps(r))
        return 1
    if st["status"] == "unchanged":
        out.write("unchanged: writable_roots already holds %s\n" % ", ".join(st["managed"]))
        return 0
    out.write("writable_roots in %s: replaces the old session-notes entries with the managed ones"
              " (%s), keeps yours\n" % (config, ", ".join(st["managed"])))
    for ln in difflib.unified_diff(st["text"].splitlines(), st["new"].splitlines(), "before", "after",
                                   lineterm="", n=1):
        out.write(ln + "\n")
    if apply:
        with open(config + ".bak-session-notes", "w", encoding="utf-8") as fh:
            fh.write(st["text"])
        with open(config, "w", encoding="utf-8") as fh:
            fh.write(st["new"])
        for m in st["managed"]:
            os.makedirs(m, exist_ok=True)
        out.write("wrote %s (backup %s.bak-session-notes); created the roots\n" % (config, config))
    return 0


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


def _bus_locks(pl):
    """The bus_nudge.lock files that exist under the plan's sources and the shared dir."""
    src = pl["sources"]
    dirs = list(src["claude"]) + list(src["leftovers"]) + [layout(src["home"])["shared"]]
    return [p for p in (os.path.join(d, "bus_nudge.lock") for d in dirs) if os.path.exists(p)]


def wait_for_bus_lock(pl, timeout=LOCK_WAIT, poll=LOCK_POLL, sleep=time.sleep, clock=time.monotonic):
    """Poll (never writing) until no bus_nudge.lock is held. True when released, False at the timeout."""
    locks = [os.path.realpath(p) for p in _bus_locks(pl)]
    end = clock() + timeout
    while any(_flock_held(p) for p in locks):
        if clock() >= end:
            return False
        sleep(poll)
    return True


def blockers(pl, fix_roots=False, rs=None, codex_dir=None, now=None):
    """Reasons a migration must not run now, from the plan's sources (old paths) and the home."""
    import reflect_lock
    import session_peers
    now = now or time.time()
    src = pl["sources"]
    lay = layout(src["home"])
    out = []
    old = list(src["claude"]) + list(src["leftovers"])
    shared_dirs = old + [lay["shared"]]
    for p in _bus_locks(pl):
        if _flock_held(os.path.realpath(p)):
            out.append("the bus_nudge loop is running (it holds %s)" % p)
    agent_dirs = old + list(src["codex"]) + [lay["claude"], lay["codex"]]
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
    if pl["config_problem"]:
        out.append(pl["config_problem"])
    rs = rs or roots_status(None, codex_dir, assume_default=src["after_default"])
    if rs["status"] == "unparseable":
        out.append("cannot read writable_roots in %s (%s); fix it by hand" % (rs["config"], rs["error"]))
    for r in rs["unfixable"]:
        out.append("your Codex writable root %s contains %s (a sandboxed Codex could write the bus); "
                   "remove it from %s by hand" % (json.dumps(r), rs["shared"], rs["config"]))
    if not fix_roots:
        fixable = [r for r in rs["exposed"] if r not in rs["unfixable"]]
        for r in fixable:
            out.append("the Codex writable root %s contains %s (a sandboxed Codex could write the bus);"
                       " run `%s`"
                       % (json.dumps(r), rs["shared"], _fix_hint(codex_dir, migrating=True)))
    return out


# ------------------------------------------------------------------ doing it
def _same_fs(a, b):
    try:
        return os.stat(a).st_dev == os.stat(os.path.dirname(b)).st_dev
    except OSError:
        return False


def _do_move(real, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if _same_fs(real, dst):
        os.replace(real, dst)
    else:
        import shutil
        shutil.move(real, dst)


def _apply(op):
    kind = op[0]
    if kind == "move":
        top_link = op[1] != op[2]  # a link at an old path: move its real target, then drop the link
        _do_move(op[2], op[3])
        if top_link:
            os.unlink(op[1])  # the link now dangles; no compatibility link is left in its place
    elif kind in ("dangle", "unlink"):
        os.unlink(op[1])
    elif kind == "drop":
        os.unlink(op[1])
    elif kind == "append":
        dst = op[2]
        have = set(_lines(dst))
        extra = [ln for ln in _lines(op[1]) if ln not in have]
        with open(dst, "rb") as fh:
            body = fh.read()
        with open(dst, "ab") as fh:
            if body and not body.endswith(b"\n"):
                fh.write(b"\n")
            fh.write(("\n".join(extra) + "\n" if extra else "").encode("utf-8", "surrogateescape"))
        os.unlink(op[1])
    elif kind == "seenmerge":
        _merge_seen(op[1], op[2])
    elif kind == "rmdir":
        try:
            os.rmdir(op[1])
        except OSError:
            pass


def _read_seen(path):
    """{msg id: offers} from a seen ledger; a bare id line is the old boolean format and reads as
    fully delivered (session_bus._ledger's rule)."""
    from session_bus import DELIVERIES
    out = {}
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        for line in fh:
            parts = line.split()
            if parts:
                out[parts[0]] = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else DELIVERIES
    return out


def _merge_seen(src, dst):
    import fcntl as _f
    import tempfile
    with open(dst + ".lock", "w") as lock:
        _f.flock(lock, _f.LOCK_EX)
        led = _read_seen(dst)
        for i, c in _read_seen(src).items():
            led[i] = max(led.get(i, 0), c)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dst), prefix=".seen_", suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join("%s %d" % (i, c) for i, c in sorted(led.items())) + "\n")
        os.replace(tmp, dst)
    os.unlink(src)


def _describe(op):
    kind = op[0]
    if kind == "move":
        extra = "  (real target of the link %s)" % op[1] if op[1] != op[2] else ""
        return "move %s -> %s%s" % (op[2], op[3], extra)
    if kind == "seenmerge":
        return "merge the delivery ledger %s into %s (union of ids, the higher offer count each)" % (op[1], op[2])
    if kind == "append":
        return "merge %s into %s (append %d line%s it lacks, in order)" % (
            op[1], op[2], op[3], "" if op[3] == 1 else "s")
    if kind == "drop":
        return "drop %s (%s)" % (op[1], op[2])
    if kind in ("dangle", "unlink"):
        return "remove the %s link %s" % ("dangling" if kind == "dangle" else "now-merged", op[1])
    return "remove the emptied %s" % op[1]


def verify(env=None, codex_dir=None):
    """Problems with the home: anything in it that resolves under an agent home, and any Codex
    writable root that contains shared/. [] = clean."""
    env = os.environ if env is None else env
    cfg = notes_config.load(None, env)
    home = cfg["paths"]["state_home"]
    codex_home = os.path.expanduser(codex_dir) if codex_dir else cfg["agent"]["codex_home"]
    homes = [cfg["paths"]["claude_home"], codex_home]
    problems = []
    if os.path.isdir(home):
        for dp, dn, fn in os.walk(home):
            for name in dn + fn:
                p = os.path.join(dp, name)
                real = os.path.realpath(p)
                for h in homes:
                    if notes_config._under(real, h):
                        problems.append("%s resolves to %s, under %s" % (p, real, h))
    rs = roots_status(env, codex_dir)
    for r in rs["exposed"]:
        problems.append("the Codex writable root %s in %s contains %s, so a sandboxed Codex could write"
                        " the bus and the pane registry; fix: %s (a root of your own: remove it by hand)"
                        % (json.dumps(r), rs["config"], rs["shared"],
                           _fix_hint(codex_dir, migrating=sources(env, codex_dir)["config"][1] is not None)))
    return problems


def _launchctl(run, *args):
    return run(["launchctl"] + list(args), capture_output=True, text=True)


def migrate(env=None, dry_run=False, out=None, run=subprocess.run, platform=None, user_home=None,
            fix_roots=False, codex_dir=None, sleep=time.sleep, clock=time.monotonic):
    out = out or sys.stdout
    env = os.environ if env is None else env
    pl = plan(env, codex_dir)
    src = pl["sources"]
    cpath, legacy_value = src["config"]
    for n in src["notes"]:
        out.write("note: %s\n" % n)
    rs = roots_status(env, codex_dir, assume_default=src["after_default"])
    nothing = not pl["ops"] and legacy_value is None
    if nothing and not pl["conflicts"] and not rs["exposed"]:
        if src["after_default"]:
            out.write("nothing to migrate: %s already holds the state\n" % src["home"])
        else:
            out.write("nothing to migrate: paths.state_dir is set explicitly, so the state home %s is not"
                      " in use\n" % src["home"])
        return 0
    user_home = user_home or os.path.expanduser("~")
    plat = platform or sys.platform
    import launch_agents as launch
    on_mac = plat == "darwin" and launch.installed(JOB, user_home)
    target = "gui/%d/%s" % (os.getuid(), launch.label(JOB))
    plist = launch.plist_path(JOB, user_home)
    out.write("%s: state home %s\n" % ("would migrate" if dry_run else "migrating", src["home"]))
    steps = []
    if on_mac:
        steps.append("launchctl bootout %s   (only if it is loaded; the bus_nudge loop holds its lock)" % target)
    if on_mac:
        steps.append("wait up to %ds for the old bus_nudge loop to release its lock" % LOCK_WAIT)
    steps.append("refuse if the bus_nudge lock is held, a reflect.lock is live, a pane is working, a"
                 " file conflicts, or a Codex writable root contains shared/")
    if rs["exposed"] and fix_roots:
        steps.append("rewrite writable_roots in %s: the managed entries replace the old ones, yours stay"
                     % rs["config"])
    for op in pl["ops"]:
        if op[0] != "rmdir":
            steps.append(_describe(op))
    if legacy_value is not None:
        steps.append("remove `state_dir = %s` from %s (the default is the state home)"
                     % (json.dumps(legacy_value), cpath))
    steps.append("verify that nothing in %s resolves under an agent home and no Codex root contains shared/"
                 % src["home"])
    if on_mac:
        steps.append("launchctl bootstrap gui/%d %s   (only if it was loaded; the plist is not changed)"
                     % (os.getuid(), plist))
    for i, s in enumerate(steps, 1):
        out.write("%d. %s\n" % (i, s))
    blocked = blockers(pl, fix_roots, rs, codex_dir)
    if dry_run:
        for b in blocked:
            out.write("would refuse: %s\n" % b)
        if rs["exposed"] and fix_roots and not blocked:
            codex_roots(rs["config"], codex_dir, apply=False, out=out, env=env, assume_default=src["after_default"])
        return 0
    loaded = False
    if on_mac:
        loaded = _launchctl(run, "print", target).returncode == 0
        if loaded:
            r = _launchctl(run, "bootout", target)
            if r.returncode != 0:
                out.write("refused, nothing changed: could not stop the bus-nudge job (launchctl bootout"
                          " exit %d: %s)\n" % (r.returncode, (r.stderr or "").strip()))
                return 1
    rc = 1
    boot_failed = False
    try:
        if loaded and not wait_for_bus_lock(pl, sleep=sleep, clock=clock):
            out.write("note: a bus_nudge lock was still held %ds after bootout (the old loop, or another"
                      " process)\n" % LOCK_WAIT)
        try:
            rc = _run(pl, rs, env, codex_dir, fix_roots, out)
        except (notes_config.ConfigError, StateError, OSError, ValueError) as exc:
            out.write("migrate FAILED: %s\n" % exc)
            rc = 1
    finally:
        # Even a Ctrl-C (re-raised after this) puts the job back.
        if loaded:
            r = _launchctl(run, "bootstrap", "gui/%d" % os.getuid(), plist)
            if r.returncode != 0:
                boot_failed = True
                out.write("WARNING: the bus-nudge job is NOT running: launchctl bootstrap exit %d (%s). Start"
                          " it with: launchctl bootstrap gui/%d %s\n"
                          % (r.returncode, (r.stderr or "").strip(), os.getuid(), plist))
            else:
                out.write("bootstrapped %s again\n" % launch.label(JOB))
    if boot_failed:
        rc = rc or 1
    return rc


def _run(pl, rs, env, codex_dir, fix_roots, out):
    """The checks, then the changes, with the bus-nudge job already stopped. Returns the rc."""
    blocked = blockers(pl, fix_roots, rs, codex_dir)
    if blocked:
        out.write("refused, nothing changed:\n")
        for b in blocked:
            out.write("  - %s\n" % b)
        return 1
    src = pl["sources"]
    if rs["exposed"] and fix_roots:
        rc = codex_roots(rs["config"], codex_dir, apply=True, out=out, env=env, assume_default=src["after_default"])
        if rc != 0:
            out.write("refused, nothing moved: the Codex writable_roots could not be fixed\n")
            return 1
    for op in pl["ops"]:
        _apply(op)
        if op[0] != "rmdir":
            out.write("%s\n" % _describe(op))
    if pl["config_edit"]:
        cpath, text, new = pl["config_edit"]
        with open(cpath + ".bak-session-notes", "w", encoding="utf-8") as fh:
            fh.write(text)
        with open(cpath, "w", encoding="utf-8") as fh:  # through a symlink, never replacing it
            fh.write(new)
        out.write("removed state_dir from %s (backup %s.bak-session-notes)\n" % (cpath, cpath))
    problems = verify(env, codex_dir)
    if problems:
        out.write("verify FAILED:\n")
        for p in problems:
            out.write("  - %s\n" % p)
        return 1
    out.write("verified: nothing in the state home resolves under an agent home, and no Codex writable"
              " root contains shared/\n")
    if src["after_default"]:
        os.makedirs(src["home"], exist_ok=True)
        with open(os.path.join(src["home"], MARKER), "w") as fh:
            fh.write("1\n")
    return 0


# ------------------------------------------------------------------ CLI
def main(argv=None):
    ap = argparse.ArgumentParser(prog="state_home.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--json", action="store_true")
    p.add_argument("--fix-roots", action="store_true")
    p.add_argument("--codex-dir")
    p = sub.add_parser("migrate")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--fix-roots", action="store_true")
    p.add_argument("--codex-dir")
    p = sub.add_parser("verify")
    p.add_argument("--codex-dir")
    p = sub.add_parser("roots")
    p.add_argument("--codex-dir")
    p = sub.add_parser("codex-roots")
    p.add_argument("--codex-dir")
    p.add_argument("--config")
    p.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "plan":
            pl = plan(codex_dir=a.codex_dir)
            if a.json:
                print(json.dumps({"ops": pl["ops"], "conflicts": pl["conflicts"],
                                  "blockers": blockers(pl, codex_dir=a.codex_dir)}, indent=2))
                return 0
            return migrate(dry_run=True, fix_roots=a.fix_roots, codex_dir=a.codex_dir)
        if a.cmd == "migrate":
            return migrate(dry_run=a.dry_run, fix_roots=a.fix_roots, codex_dir=a.codex_dir)
        if a.cmd == "verify":
            problems = verify(codex_dir=a.codex_dir)
            for x in problems:
                print(x)
            print("clean" if not problems else "%d problem(s)" % len(problems))
            return 1 if problems else 0
        if a.cmd == "roots":
            for r in roots(a.codex_dir):
                print(r)
            return 0
        if a.cmd == "codex-roots":
            codex_dir = a.codex_dir or _codex_cfg(None)["agent"]["codex_home"]
            return codex_roots(a.config or os.path.join(os.path.expanduser(codex_dir), "config.toml"),
                               a.codex_dir, apply=a.apply)
    except (notes_config.ConfigError, StateError, OSError) as exc:
        print("state_home: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
