#!/usr/bin/env python3
"""uninstall.py -- take back what install.sh wrote, and only that. `sh install.sh --uninstall` runs it.

    uninstall.py --repo DIR [--claude | --codex] [--claude-dir DIR] [--codex-dir DIR]
                 [--bin-dir DIR] [--yes] [--dry-run]

One agent per run, as install.sh (--claude is the default). It removes only what it can PROVE install.sh wrote:
  shared      the LaunchAgents whose plist runs this checkout (launchctl bootout, then the plist) and the
              command links: both serve the two agents, so a run for one agent LEAVES them (with a
              `left:` line) while the other agent is still installed for this checkout
  Claude      command links in --bin-dir and skill links in <claude dir>/skills that point into this
              checkout; this checkout's hook entries and the SESSION_NOTES env value in settings.json;
              in CLAUDE.md the session-notes snippet section (only if it is word for word the one
              install writes), the standing-rules @import lines, and the marked global-store block
  Codex       skill links in <codex dir>/skills into this checkout; the hook entries in hooks.json
              that run this checkout; the launcher (~/.local/bin/session-notes) when it runs this
              checkout and no remaining hook uses it; in config.toml the appended session-notes tables
              (only when they hold nothing of yours), the default model lines (only at the values
              install set) and the marked environment block; the codex_save allow rules and the marked
              environment rules block in rules/default.rules; the marked block in AGENTS.md; the build
              and review profile files when unchanged

Anything it cannot prove (a link to somewhere else, a file you edited, an entry from another
checkout) is LEFT, and one `left:` line says what and how to remove it by hand. Never touched:
memory stores, the state home, environment.md, and session-notes' own config.toml. Every file it edits
is first copied to <file>.bak-session-notes-<UTC stamp> (never overwritten, never pruned); existing
backups are kept. --dry-run prints `would remove:` lines and writes nothing. A real run prints
`removed:` per item, then a summary; it asks "Remove N items? [y/N]" once unless --yes.
"""
import argparse
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import codex_hooks  # noqa: E402
import created_record  # noqa: E402
import environment_render as er  # noqa: E402
import launch_agents  # noqa: E402
import notes_config  # noqa: E402
import rules_block  # noqa: E402
import setup_claude  # noqa: E402
import setup_claude  # noqa: E402
import state_home  # noqa: E402

# What install.sh links into --bin-dir (its TOOLS_ALL); tests/test_uninstall.py checks the two agree.
TOOLS_ALL = ("handoff_session", "session_peers", "bcast", "wt", "session_bus", "bus_nudge", "reflect_lock",
             "append_memory_index", "memory_index_lint", "boot_budget", "memory_hygiene_canary",
             "nightly_check", "launch_agents", "notes_config")
# The hook scripts install.sh registers in Claude's settings.json (plus `bin/live.py hook`): derived from
# setup_claude.CLAUDE_HOOKS, the one table install.sh builds its hooks block from.
CLAUDE_HOOKS = tuple(sorted({os.path.basename(path)[:-3] for _e, _m, path, _o in setup_claude.CLAUDE_HOOKS
                             if path.startswith("hooks/") and path.endswith(".py")}))
CODEX_COMMENT = "# session-notes: the skills find the tools through these, and $reflect may write its state."
DEFAULTS_COMMENT = "# session-notes defaults (change freely)"
SHELL_TABLE = "[shell_environment_policy]"
SANDBOX_TABLE = "[sandbox_workspace_write]"
SET_LINE = re.compile(r'^set\s*=\s*\{\s*SESSION_NOTES\s*=\s*"([^"]*)"\s*,\s*SESSION_NOTES_AGENT\s*=\s*"codex"\s*\}\s*$')
HEADER = re.compile(r"^\s*\[\[?[^\[\]]+\]\]?\s*(#.*)?$")


def tilde(path):
    home = os.path.expanduser("~")
    if path == home or path.startswith(home.rstrip(os.sep) + os.sep):
        return "~" + path[len(home):]
    return path


class Left(Exception):
    """A removal step that could not be done safely: reported as a `left:` line, and the run exits nonzero."""


class Plan:
    def __init__(self):
        self.items = []   # (description, fn); fn returns an optional note
        self.notes = []   # `left:` lines
        self.errors = 0   # planning steps that failed unexpectedly
        self.blocked = None  # the other agent that still needs the shared items, if any
        self.deferred = []  # shared items the other agent's install still needs: a dry run lists them
        self.created = {}   # absolute path -> (config dir, name) of each file install.sh recorded as its own

    def add(self, desc, fn):
        self.items.append((desc, fn))

    def leave(self, what, why, how=None):
        self.notes.append("left: %s: %s%s" % (what, why, "; remove it by hand: %s" % how if how else ""))


# ----------------------------------------------------------------------------- file helpers
def read(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def write_with_backup(path, new):
    """Copy `path` to a new timestamped .bak-session-notes-* name (never an existing one, no pruning),
    then replace it atomically, keeping its mode. Returns the backup path."""
    real = os.path.realpath(path)
    bak = rules_block.backup_path(path)
    shutil.copyfile(real, bak)
    shutil.copymode(real, bak)
    d = os.path.dirname(real) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".uninstall.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(new)
        shutil.copymode(real, tmp)
        os.replace(tmp, real)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return bak


def edit_item(plan, path, desc, new):
    empty = not new.strip() or new.strip() == "{}"
    mine = plan.created.get(os.path.abspath(path))
    if empty and mine and not os.path.islink(path):
        # install.sh created this file (its record says so) and the uninstall leaves nothing in it: remove it
        def run_remove():
            parent = os.path.dirname(path)
            made_dir = os.path.abspath(parent) in plan.created
            # a directory install created is removed with its last file, so the backup goes beside it, not in it
            bak = rules_block.backup_path(os.path.join(os.path.dirname(parent), os.path.basename(parent) + "-"
                                                       + os.path.basename(path)) if made_dir else path)
            shutil.copyfile(os.path.realpath(path), bak)
            shutil.copymode(os.path.realpath(path), bak)
            os.unlink(path)
            created_record.forget(*mine)
            # a directory install created goes with its last file (never one that was there before)
            if made_dir and not os.path.islink(parent) and not os.listdir(parent):
                os.rmdir(parent)
                created_record.forget(*plan.created[os.path.abspath(parent)])
            return "install.sh created this file and it is now empty, so it is gone; backup kept as %s" % tilde(bak)
        plan.add("%s in %s, then the file itself (install.sh created it)" % (desc, tilde(path)), run_remove)
        return

    def run():
        return "backup kept as %s" % tilde(write_with_backup(path, new))
    plan.add("%s in %s" % (desc, tilde(path)), run)
    if empty:
        plan.notes.append("note: %s will be empty after this (install.sh may have created it); it is kept, "
                          "delete it if you do not want an empty file" % tilde(path))


def drop_blank(lines, a):
    """After deleting lines at index a: never leave two blank lines meeting, or a blank at EOF."""
    if a < len(lines) and not lines[a].strip() and (a == 0 or not lines[a - 1].strip()):
        del lines[a]
    elif a == len(lines) and a > 0 and not lines[a - 1].strip():
        del lines[a - 1]


def cut(lines, a, b):
    del lines[a:b]
    drop_blank(lines, a)


# ----------------------------------------------------------------------------- links
def plan_link(plan, dest, repo, what):
    if os.path.islink(dest):
        target = os.readlink(dest)
        if target.startswith(repo.rstrip("/") + "/"):
            plan.add("%s link %s" % (what, tilde(dest)), lambda d=dest: os.unlink(d))
        else:
            plan.leave(tilde(dest), "a symlink to %s, not into this checkout" % target, "rm %s" % shlex.quote(dest))
    elif os.path.lexists(dest):
        plan.leave(tilde(dest), "not a symlink (not what install.sh made)", "rm %s" % shlex.quote(dest))


# ----------------------------------------------------------------------------- LaunchAgents
def plan_jobs(plan, repo, blocked=None):
    for job in launch_agents.JOBS:
        path = launch_agents.plist_path(job)
        if not os.path.exists(path):
            continue
        if blocked and launch_agents.runs_checkout(job, repo):
            plan.deferred.append("LaunchAgent %s (launchctl bootout, then %s)" % (launch_agents.label(job), tilde(path)))
            plan.leave(tilde(path), "shared with the %s install, which is still installed for %s" % (blocked, blocked),
                       "run the uninstall for %s too, or launchctl bootout gui/$(id -u)/%s; rm %s"
                       % (blocked, launch_agents.label(job), shlex.quote(path)))
            continue
        if not launch_agents.runs_checkout(job, repo):
            plan.leave(tilde(path), "its plist does not run this checkout",
                       "launchctl bootout gui/$(id -u)/%s; rm %s" % (launch_agents.label(job), shlex.quote(path)))
            continue

        def run(j=job):
            class Quiet(object):
                def write(self, s):
                    pass
            if launch_agents.uninstall(j, out=Quiet(), bootout=True) != 0:
                raise Left("launchctl bootout failed and the job is still loaded, so its plist is kept; "
                           "remove it by hand: launchctl bootout gui/$(id -u)/%s; rm %s"
                           % (launch_agents.label(j), shlex.quote(launch_agents.plist_path(j))))
        plan.add("LaunchAgent %s (launchctl bootout, then %s)" % (launch_agents.label(job), tilde(path)), run)


# ----------------------------------------------------------------------------- Claude
def claude_hook_commands(repo):
    forms = {repo, tilde(repo)}
    cmds = set()
    for p in forms:
        cmds |= {"python3 %s/hooks/%s.py" % (p, n) for n in CLAUDE_HOOKS}
        cmds.add("python3 %s/bin/live.py hook" % p)
    return cmds


def _looks_like_ours(cmd):
    toks = cmd.split()
    return any((os.path.basename(t) in {n + ".py" for n in CLAUDE_HOOKS} and os.path.basename(os.path.dirname(t)) == "hooks")
               or t.endswith("/bin/live.py") for t in toks)


def plan_claude_settings(plan, repo, claude_dir):
    path = os.path.join(claude_dir, "settings.json")
    if not os.path.exists(path):
        return
    try:
        text = read(path)
        doc = json.loads(text) if text.strip() else {}
        if not isinstance(doc, dict):
            raise ValueError("top level is not an object")
        hooks = doc.get("hooks", {})
        if not isinstance(hooks, dict) or any(not isinstance(v, list) for v in hooks.values()) \
                or any(not isinstance(g, dict) or not isinstance(g.get("hooks", []), list)
                       or any(not isinstance(h, dict) for h in g.get("hooks", []))
                       for v in hooks.values() for g in v):
            raise ValueError('the "hooks" shape is not one I can edit without guessing')
    except (OSError, ValueError) as exc:
        plan.leave(tilde(path), "cannot read it (%s); nothing changed" % exc,
                   "delete this checkout's entries under hooks and the SESSION_NOTES env key")
        return
    ours = claude_hook_commands(repo)
    removed = 0
    for event in list(hooks):
        kept = []
        before = removed
        for g in hooks[event]:
            hs = g.get("hooks")
            if not hs:
                kept.append(g)
                continue
            rest = []
            for h in hs:
                cmd = h.get("command")
                if isinstance(cmd, str) and cmd in ours:
                    removed += 1
                else:
                    if isinstance(cmd, str) and _looks_like_ours(cmd):
                        plan.leave("%s: hook entry %r" % (tilde(path), cmd), "it names a session-notes hook script but is "
                                   "not the command install.sh writes for this checkout", "edit or delete that entry")
                    rest.append(h)
            if rest:
                kept.append(dict(g, hooks=rest))
        if kept or removed == before:
            hooks[event] = kept   # an event the user left empty stays; only one we emptied goes
        else:
            del hooks[event]
    if "hooks" in doc and not hooks and removed:
        del doc["hooks"]
    env = doc.get("env")
    env_removed = False
    if isinstance(env, dict):
        if env.get("SESSION_NOTES") == repo:
            del env["SESSION_NOTES"]
            env_removed = True
            if not env:
                del doc["env"]
        elif "SESSION_NOTES" in env:
            plan.leave("%s: env SESSION_NOTES=%s" % (tilde(path), env["SESSION_NOTES"]),
                       "it names another checkout", "delete that key from env")
        if env.get("CLAUDE_CODE_SUBAGENT_EFFORT") == "medium":
            plan.leave("%s: env CLAUDE_CODE_SUBAGENT_EFFORT=medium" % tilde(path),
                       "install.sh may have added it, but it may be your own value",
                       "delete that key from env if you do not want it")
    if isinstance(doc.get("autoMode"), dict) and "environment" in doc["autoMode"]:
        plan.leave("%s: autoMode.environment" % tilde(path), "it is rendered from your environment.md by "
                   "environment_render.py apply, not written by install.sh", "delete autoMode.environment from settings.json")
    if removed or env_removed:
        what = []
        if removed:
            what.append("%d hook entr%s" % (removed, "y" if removed == 1 else "ies"))
        if env_removed:
            what.append("env SESSION_NOTES")
        edit_item(plan, path, "session-notes " + " and ".join(what), json.dumps(doc, indent=2, ensure_ascii=False) + "\n")


def remove_snippet(text, repo):
    """(new text, state): state is "removed", "absent", or "edited" (the section is not word for word ours)."""
    snippet = rules_block.snippet_text(os.path.join(repo, "CLAUDE.snippet.md"), repo).rstrip("\n").splitlines()
    lines = rules_block.split_lines(text)
    bare = [ln.rstrip("\r\n") for ln in lines]
    if snippet[0] not in bare:
        return text, "absent"
    start = bare.index(snippet[0])
    end = start + 1
    known = set(snippet) | set(setup_claude.OLD_SNIPPET_LINES)
    while end < len(lines) and (bare[end] in known or setup_claude.SEND_LINE.match(bare[end])):
        end += 1
    if bare[start:end] != snippet:
        return text, "edited"
    cut_blank = start > 0 and not bare[start - 1].strip() and (end >= len(lines) or not bare[end].strip())
    del lines[start:end]
    if cut_blank:
        del lines[start - 1]
    return "".join(lines), "removed"


def import_lines(repo):
    out = set()
    for rel in (rules_block.CORE, rules_block.WORKFLOW, rules_block.REVIEW):
        full = os.path.join(repo, rel)
        out |= {"@%s" % full, "@%s" % tilde(full)}
    try:
        add = rules_block.addendum_path()
    except rules_block.RulesError:
        add = ""
    if add:
        out |= {"@%s" % add, "@%s" % tilde(add)}
    return out


def remove_imports(text, repo):
    """Drop the @import lines install.sh adds under `## Standing rules (session-notes)`; the heading goes
    too when nothing else is left under it. -> (new text, number of lines removed)."""
    lines = rules_block.split_lines(text)
    bare = [ln.rstrip("\r\n") for ln in lines]
    if rules_block.CLAUDE_HEADING not in bare:
        return text, 0
    h = bare.index(rules_block.CLAUDE_HEADING)
    end = h + 1
    while end < len(lines) and not bare[end].startswith("## "):
        end += 1
    mine = import_lines(repo)
    drop = [i for i in range(h + 1, end) if bare[i].strip() in mine]
    if not drop:
        return text, 0
    rest = [i for i in range(h + 1, end) if i not in drop and bare[i].strip()]
    if not rest:
        new = lines[:h] + lines[end:]
        drop_blank(new, h)
        return "".join(new), len(drop)
    if all(bare[i].startswith("@") for i in rest):
        # only the user's own @import lines (their store, usually) sit under our heading: the heading
        # labelled install's lines, so it goes and their lines stay
        keep = [lines[i] for i in range(h + 1, end) if i not in drop]
        new = lines[:h] + keep + lines[end:]
        return "".join(new), len(drop)
    for i in reversed(drop):
        del lines[i]
    return "".join(lines), len(drop)


def remove_global_block(text):
    """-> (new text, state) with state "removed", "absent" or "damaged"."""
    b, e = text.find(rules_block.GLOBAL_BEGIN), text.find(rules_block.GLOBAL_END)
    if b < 0 and e < 0:
        return text, "absent"
    if b < 0 or e < b or text.count(rules_block.GLOBAL_BEGIN) != 1 or text.count(rules_block.GLOBAL_END) != 1:
        return text, "damaged"
    head, tail = text[:b], text[e + len(rules_block.GLOBAL_END):]
    if tail.startswith("\n"):
        tail = tail[1:]
    if head.endswith("\n\n") and (not tail or tail.startswith("\n")):
        head = head[:-1]
    return head + tail, "removed"


def plan_claude_md(plan, repo, claude_dir):
    path = os.path.join(claude_dir, "CLAUDE.md")
    if not os.path.exists(path):
        return
    try:
        old = read(path)
        new, parts = old, []
        new, st = remove_snippet(new, repo)
        if st == "removed":
            parts.append("the Session tools section")
        elif st == "edited":
            plan.leave("%s: the Session tools section" % tilde(path), "it differs from what install.sh writes "
                       "(edited or from another version)", "delete the section by hand")
        # the global-store block first: the imports step looks at what else sits under the heading
        new, st = remove_global_block(new)
        gblock = st == "removed"
        if st == "damaged":
            plan.leave("%s: the global-store block" % tilde(path), "its markers are damaged (one missing, repeated or "
                       "out of order)", "delete the lines between the session-notes:global-store markers")
        new, n = remove_imports(new, repo)
        if n:
            parts.append("%d standing-rules @import line%s" % (n, "" if n == 1 else "s"))
        if gblock:
            parts.append("the global-store @import block")
    except (OSError, UnicodeDecodeError, rules_block.RulesError) as exc:
        plan.leave(tilde(path), "cannot read it (%s); nothing changed" % exc)
        return
    if new != old:
        edit_item(plan, path, "session-notes " + ", ".join(parts), new)


# ----------------------------------------------------------------------------- Codex
def table_range(lines, header):
    """(index of the header, index just past the table) or None."""
    for i, ln in enumerate(lines):
        if ln.strip() == header:
            j = i + 1
            while j < len(lines) and not HEADER.match(lines[j]):
                j += 1
            # a comment block above the next header belongs to that table (as rules_block.codex_defaults
            # treats it), so the span ends at this table's last key line
            while j - 1 > i and (not lines[j - 1].strip() or lines[j - 1].lstrip().startswith("#")):
                j -= 1
            return i, j
    return None


def body(lines, a, b):
    return [ln.strip() for ln in lines[a + 1:b] if ln.strip() and not ln.strip().startswith("#")]


def managed_roots(codex_dir):
    try:
        return [os.path.normpath(r) for r in state_home.roots(codex_dir=codex_dir)]
    except Exception:  # noqa: BLE001  (a config the state home cannot resolve: prove nothing)
        return None


def strip_config(text, repo, codex_dir, left):
    """(new config.toml text, [what was removed]). `left(what, why, how)` records what stays."""
    lines = rules_block.split_lines(text)
    removed = []
    where = tilde(os.path.join(codex_dir, "config.toml"))
    # 1. default model lines (only at the values install sets)
    try:
        sess = rules_block.codex_models()["session"]
    except rules_block.RulesError:
        sess = None
    bare = [ln.rstrip("\r\n") for ln in lines]
    if DEFAULTS_COMMENT in bare:
        c = bare.index(DEFAULTS_COMMENT)
        want = {"model": 'model = "%s"' % sess["model"], "model_reasoning_effort": 'model_reasoning_effort = "%s"' % sess["effort"]} if sess else {}
        k = c + 1
        mine, other = [], []
        while k < len(lines) and re.match(r"^(model|model_reasoning_effort)\s*=", bare[k]):
            key = re.match(r"^(\w+)", bare[k]).group(1)
            (mine if want.get(key) == bare[k] else other).append(k)
            k += 1
        for i in other:
            left("%s: %s" % (where, bare[i]), "its value is not the one install.sh set (you changed it)", "delete the line")
        if mine:
            for i in reversed(mine):
                del lines[i]
            removed.append("the default model lines")
            if not other:
                cut(lines, c, c + 1)
        elif not other:
            left("%s: %s" % (where, DEFAULTS_COMMENT), "no model lines follow it", "delete the comment")
    # 2. the marked environment block
    bare = [ln.rstrip("\r\n") for ln in lines]
    bs = [i for i, ln in enumerate(bare) if ln.rstrip() == er.CODEX_BEGIN]
    es = [i for i, ln in enumerate(bare) if ln.rstrip() == er.CODEX_END]
    if bs or es:
        if len(bs) == 1 and len(es) == 1 and bs[0] < es[0]:
            cut(lines, bs[0], es[0] + 1)
            removed.append("the marked environment block")
        else:
            left("%s: the session-notes environment block" % where, "its markers are damaged",
                 "delete the lines between the '>>> session-notes environment' and '<<< session-notes environment' markers")
    # 2b. [features] daemon_auto_start = false, only with our marker comment right above it
    bare = [ln.rstrip("\r\n") for ln in lines]
    if rules_block.FEATURES_COMMENT in bare:
        c = bare.index(rules_block.FEATURES_COMMENT)
        if c + 1 < len(bare) and re.match(r"^daemon_auto_start\s*=\s*false\s*(#.*)?$", bare[c + 1]):
            head = max((i for i in range(c) if rules_block._FEATURES_HEADER.match(lines[i])), default=None)
            between = [] if head is None else [i for i in range(head + 1, c) if rules_block._ANY_HEADER.match(lines[i])]
            if head is None or between:
                left("%s: %s" % (where, bare[c + 1]), "it is not under [features] any more (moved?)", "delete the line")
            else:
                del lines[c:c + 2]
                j = head + 1
                while j < len(lines) and not HEADER.match(lines[j]):
                    j += 1
                if not any(ln.strip() for ln in lines[head + 1:j]):   # the table is now empty
                    cut(lines, head, head + 1)
                removed.append("the [features] daemon_auto_start line")
        else:
            left("%s: %s" % (where, rules_block.FEATURES_COMMENT), "the line below it is not the daemon_auto_start = false that install.sh "
                 "wrote (you changed it)", "delete the comment, and the line if you do not want it")
    elif any(re.match(r"^daemon_auto_start\s*=", ln) for ln in bare):
        left("%s: daemon_auto_start" % where, "there is no session-notes marker above it, so it is yours (or Codex's own)",
             "to undo it: codex features enable daemon_auto_start")
    # 3. the appended tables
    bare = [ln.rstrip("\r\n") for ln in lines]
    spans = []
    st = table_range(lines, SHELL_TABLE)
    if st:
        b = body(lines, *st)
        m = SET_LINE.match(b[0]) if len(b) == 1 else None
        if m and os.path.normpath(m.group(1)) == os.path.normpath(repo):
            spans.append(st)
            removed.append("the %s table" % SHELL_TABLE)
        elif m:
            left("%s: %s" % (where, SHELL_TABLE), "SESSION_NOTES names another checkout", "delete the table")
        else:
            left("%s: %s" % (where, SHELL_TABLE), "it holds more than install.sh's one line (yours?)",
                 "delete the 'set = { SESSION_NOTES = ... }' line")
    sb = table_range(lines, SANDBOX_TABLE)
    if sb:
        b = body(lines, *sb)
        roots = managed_roots(codex_dir)
        items = None
        if len(b) == 1 and b[0].startswith("writable_roots"):
            try:
                items = state_home._array_items(b[0].split("=", 1)[1])
            except (ValueError, IndexError):
                items = None
        if roots and items and all(os.path.normpath(x) in roots for x in items):
            spans.append(sb)
            removed.append("the %s table" % SANDBOX_TABLE)
        else:
            left("%s: %s" % (where, SANDBOX_TABLE), "it holds entries other than the two managed writable_roots (or its "
                 "roots cannot be resolved)", "delete the state-home entries from writable_roots, or the table if it is only those")
    for a, b in sorted(spans, reverse=True):
        start = a
        if a > 0 and bare[a - 1] == CODEX_COMMENT and (not any(s[0] == a - 1 for s in spans)):
            start = a - 1
        # a comment of yours inside the table stays (with a `left:` line); only the table's own lines go
        mine_cmt = [i for i in range(a + 1, b) if lines[i].lstrip().startswith("#")]
        for i in mine_cmt:
            left("%s: %s" % (where, lines[i].strip()), "a comment inside the %s table; the table's own lines were removed"
                 % lines[a].strip(), "delete the comment")
        if mine_cmt:
            for i in reversed(range(start, b)):
                if i not in mine_cmt:
                    del lines[i]
        else:
            cut(lines, start, b)
    return "".join(lines), removed


def plan_codex(plan, repo, codex_dir):
    skills = os.path.join(codex_dir, "skills")
    cdir = os.path.join(repo, "skills", "codex")
    # hooks.json first: the launcher below stays when a hook still runs it
    hj = os.path.join(codex_dir, "hooks.json")
    remaining = []
    if os.path.exists(hj):
        try:
            text = read(hj)
            doc = json.loads(text) if text.strip() else {}
            if not isinstance(doc, dict):
                raise ValueError("top level is not an object")
            new_doc, removed, lf = codex_hooks.unmerge(doc, repo)
            remaining = [h.get("command", "") for gs in (new_doc.get("hooks") or {}).values() for g in gs
                         for h in g.get("hooks", []) if isinstance(h, dict)]
            for cmd in lf:
                plan.leave("%s: hook entry %r" % (tilde(hj), cmd), "it is a session-notes entry for another checkout "
                           "(or its launcher is gone), so it is not provably this one's", "delete that entry")
            if removed:
                edit_item(plan, hj, "%d session-notes hook entr%s" % (len(removed), "y" if len(removed) == 1 else "ies"),
                          codex_hooks.render(new_doc))
        except (OSError, ValueError) as exc:
            plan.leave(tilde(hj), "cannot use it (%s); nothing changed" % exc, "delete this checkout's entries")
    # the launcher
    launcher = codex_hooks.default_launcher()
    if os.path.lexists(launcher):
        try:
            mine = codex_hooks.MARKER in read(launcher).splitlines() and \
                os.path.realpath(codex_hooks._baked_repo(launcher) or "/nonexistent") == os.path.realpath(repo)
        except (OSError, UnicodeDecodeError):
            mine = False
        users = [c for c in remaining if os.path.realpath(launcher) in {os.path.realpath(os.path.expanduser(t)) for t in codex_hooks._split(c)}]
        if not mine:
            plan.leave(tilde(launcher), "not a launcher that runs this checkout", "rm %s" % shlex.quote(launcher))
        elif users:
            plan.leave(tilde(launcher), "a hook entry left in hooks.json still runs it", "rm %s after removing that entry"
                       % shlex.quote(launcher))
        else:
            plan.add("launcher %s" % tilde(launcher), lambda p=launcher: os.unlink(p))
    # config.toml
    ct = os.path.join(codex_dir, "config.toml")
    if os.path.exists(ct):
        try:
            old = read(ct)
            new, what = strip_config(old, repo, codex_dir, plan.leave)
            if new != old:
                edit_item(plan, ct, "session-notes lines (%s)" % ", ".join(what), new)
        except (OSError, UnicodeDecodeError) as exc:
            plan.leave(tilde(ct), "cannot read it (%s); nothing changed" % exc)
    # rules/default.rules
    rp = os.path.join(codex_dir, "rules", "default.rules")
    if os.path.exists(rp):
        try:
            old = read(rp)
            lines = rules_block.split_lines(old)
            mine = {'prefix_rule(pattern=["/bin/zsh", "-lc", "python3 %s/bin/codex_save.py commit"], decision="allow")' % repo,
                    'prefix_rule(pattern=["python3", "%s/bin/codex_save.py", "commit"], decision="allow")' % repo}
            kept = [ln for ln in lines if ln.rstrip("\r\n").strip() not in mine]
            gone = len(lines) - len(kept)
            for ln in kept:
                if any(r in ln for r in mine):
                    plan.leave("%s: %s" % (tilde(rp), ln.strip()), "an allow rule glued onto another line (the file had no "
                               "trailing newline when install.sh appended it)", "split the line and delete the rule")
            lines = kept   # install appends these lines on their own lines, so dropping them restores the file (a glued one is left, above)
            bare = [ln.rstrip("\r\n") for ln in lines]
            bs = [i for i, ln in enumerate(bare) if ln.rstrip() == er.RULES_BEGIN]
            es = [i for i, ln in enumerate(bare) if ln.rstrip() == er.RULES_END]
            blk = False
            if bs or es:
                if len(bs) == 1 and len(es) == 1 and bs[0] < es[0]:
                    cut(lines, bs[0], es[0] + 1)
                    blk = True
                else:
                    plan.leave("%s: the environment rules block" % tilde(rp), "its markers are damaged",
                               "delete the lines between the '>>> session-notes environment rules' markers")
            parts = (["%d codex_save allow rule%s" % (gone, "" if gone == 1 else "s")] if gone else []) + \
                    (["the marked environment rules block"] if blk else [])
            if parts:
                edit_item(plan, rp, "session-notes " + " and ".join(parts), "".join(lines))
        except (OSError, UnicodeDecodeError) as exc:
            plan.leave(tilde(rp), "cannot read it (%s); nothing changed" % exc)
    # AGENTS.md
    ag = os.path.join(codex_dir, "AGENTS.md")
    if os.path.exists(ag):
        try:
            old = read(ag)
            lines = rules_block.split_lines(old)
            bare = [ln.rstrip("\r\n") for ln in lines]
            nb, ne = bare.count(rules_block.BEGIN), bare.count(rules_block.END)
            if nb or ne:
                if nb == 1 and ne == 1 and bare.index(rules_block.BEGIN) < bare.index(rules_block.END):
                    cut(lines, bare.index(rules_block.BEGIN), bare.index(rules_block.END) + 1)
                    edit_item(plan, ag, "the session-notes rules block", "".join(lines))
                else:
                    plan.leave("%s: the session-notes block" % tilde(ag), "its markers are damaged (found %d begin, %d end)"
                               % (nb, ne), "delete the lines between the session-notes:begin and session-notes:end markers")
        except (OSError, UnicodeDecodeError) as exc:
            plan.leave(tilde(ag), "cannot read it (%s); nothing changed" % exc)
    # profiles
    for name in rules_block.PROFILE_WHY:
        pp = os.path.join(codex_dir, name + ".config.toml")
        if os.path.exists(pp):
            try:
                same = read(pp) == rules_block.profile_text(name)
            except (OSError, UnicodeDecodeError, rules_block.RulesError):
                same = False
            if same:
                plan.add("profile %s" % tilde(pp), lambda p=pp: os.unlink(p))
            else:
                plan.leave(tilde(pp), "it differs from the profile install.sh creates (you edited it)", "rm %s" % shlex.quote(pp))
    # skill links
    if os.path.isdir(cdir):
        for name in sorted(os.listdir(cdir)):
            if os.path.isdir(os.path.join(cdir, name)):
                plan_link(plan, os.path.join(skills, name), repo, "Codex skill")


def claude_present(repo, claude_dir):
    if links_into_repo(repo, os.path.join(claude_dir, "skills")):
        return True
    try:
        doc = json.loads(read(os.path.join(claude_dir, "settings.json")))
        ours = claude_hook_commands(repo)
        return any(isinstance(h, dict) and h.get("command") in ours for gs in (doc.get("hooks") or {}).values()
                   for g in gs for h in g.get("hooks", []))
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def codex_present(repo, codex_dir):
    if links_into_repo(repo, os.path.join(codex_dir, "skills")):
        return True
    try:
        doc = json.loads(read(os.path.join(codex_dir, "hooks.json")))
        if any(codex_hooks.ours_here(h, repo) for gs in (doc.get("hooks") or {}).values() for g in gs
               for h in g.get("hooks", [])):
            return True
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return False


def links_into_repo(repo, d):
    try:
        return [n for n in os.listdir(d) if os.path.islink(os.path.join(d, n))
                and os.readlink(os.path.join(d, n)).startswith(repo.rstrip("/") + "/")]
    except OSError:
        return []


def guarded(plan, what, fn, *a):
    """Run one planning step; an unexpected error becomes a one-line `error:` note naming the item, and
    the other steps still run (the exit code is nonzero at the end)."""
    try:
        fn(plan, *a)
    except Exception as exc:  # noqa: BLE001
        plan.errors += 1
        plan.notes.append("error: could not plan %s (%s: %s); nothing was changed for it" % (what, type(exc).__name__, exc))


def build(args):
    repo = args.repo
    plan = Plan()
    # jobs and command links serve both agents: one agent's uninstall leaves them while the other is installed
    blocked = None
    if args.claude and not args.codex and codex_present(repo, args.codex_dir):
        blocked = "Codex"
    elif args.codex and not args.claude and claude_present(repo, args.claude_dir):
        blocked = "Claude"
    plan.blocked = blocked
    for d in ([args.claude_dir] if args.claude else []) + ([args.codex_dir] if args.codex else []):
        for name in created_record.load(d):
            plan.created[os.path.abspath(os.path.join(d, name))] = (d, name)
    guarded(plan, "the LaunchAgents", plan_jobs, repo, blocked)
    if args.claude:
        cd = args.claude_dir
        guarded(plan, "Claude settings.json", plan_claude_settings, repo, cd)
        guarded(plan, "Claude CLAUDE.md", plan_claude_md, repo, cd)
        sdir = os.path.join(repo, "skills")
        for name in sorted(os.listdir(sdir)):
            if name != "codex" and os.path.isdir(os.path.join(sdir, name)):
                guarded(plan, "the Claude skill link %s" % name, plan_link, os.path.join(cd, "skills", name), repo, "Claude skill")
    if args.codex:
        guarded(plan, "the Codex files", plan_codex, repo, args.codex_dir)
    if args.bin_dir:
        found = [t for t in TOOLS_ALL if os.path.lexists(os.path.join(args.bin_dir, t))]
        if blocked and any(os.path.islink(os.path.join(args.bin_dir, t)) and os.readlink(os.path.join(args.bin_dir, t)).startswith(
                repo.rstrip("/") + "/") for t in found):
            for t in found:
                dest = os.path.join(args.bin_dir, t)
                if os.path.islink(dest) and os.readlink(dest).startswith(repo.rstrip("/") + "/"):
                    plan.deferred.append("command link %s" % tilde(dest))
            plan.leave("%s: the command links" % tilde(args.bin_dir), "shared with the %s install, which is still installed for %s"
                       % (blocked, blocked), "run the uninstall for %s too" % blocked)
        else:
            for tool in found:
                guarded(plan, "the command link %s" % tool, plan_link, os.path.join(args.bin_dir, tool), repo, "command")
    else:
        plan.notes.append("note: no --bin-dir, so no command links were looked at; pass the same --bin-dir you "
                          "gave install.sh to remove them")
    return plan


def print_deferred(plan):
    for desc in plan.deferred:
        print("would remove with the %s uninstall (the last run): %s" % (plan.blocked, desc))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--claude", action="store_true")
    ap.add_argument("--codex", action="store_true")
    ap.add_argument("--claude-dir")
    ap.add_argument("--codex-dir")
    ap.add_argument("--bin-dir")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    home = os.path.expanduser("~")
    args.repo = os.path.abspath(args.repo)
    args.claude_dir = os.path.abspath(args.claude_dir or os.path.join(home, ".claude"))
    args.codex_dir = os.path.abspath(args.codex_dir or os.path.join(home, ".codex"))
    if args.bin_dir:
        args.bin_dir = os.path.abspath(os.path.expanduser(args.bin_dir))
    if args.claude and args.codex:
        ap.error("--claude and --codex select one agent each run, as install.sh does")
    if not (args.claude or args.codex):
        args.claude = True
    try:
        plan = build(args)
    except notes_config.ConfigError as exc:
        print("uninstall: config: %s; nothing changed" % exc, file=sys.stderr)
        return 2
    for line in plan.notes:
        print(line)
    n = len(plan.items)
    if not n:
        if args.dry_run:
            print_deferred(plan)
        if not args.dry_run:
            # entries for files install never wrote (it marks before it asks) must not outlive this run
            for d in ([args.claude_dir] if args.claude else []) + ([args.codex_dir] if args.codex else []):
                created_record.prune(d)
        print("Nothing to remove.")
        return 1 if plan.errors else 0
    if args.dry_run:
        for desc, _fn in plan.items:
            print("would remove: " + desc)
        print_deferred(plan)
        print("Would remove %d item%s (dry run: nothing was written)." % (n, "" if n == 1 else "s"))
        return 1 if plan.errors else 0
    if not args.yes:
        for desc, _fn in plan.items:
            print("would remove: " + desc)
        try:
            ok = input("Remove %d item%s? [y/N] " % (n, "" if n == 1 else "s")).strip().lower() in ("y", "yes")
        except EOFError:
            ok = False
        if not ok:
            print("Nothing removed.")
            return 0
    failed = 0
    extra_left = 0
    for desc, fn in plan.items:
        try:
            note = fn()
            print("removed: " + desc + (" (%s)" % note if note else ""))
        except Left as exc:
            failed += 1
            extra_left += 1
            print("left: %s: %s" % (desc, exc))
        except Exception as exc:  # noqa: BLE001  (one item failing must not stop the rest)
            failed += 1
            print("error: could not remove %s (%s: %s)" % (desc, type(exc).__name__, exc), file=sys.stderr)
    for d in ([args.claude_dir] if args.claude else []) + ([args.codex_dir] if args.codex else []):
        created_record.prune(d)   # entries for files that are gone; the record goes with its last one
    print("Removed %d of %d item%s; left %d." % (n - failed, n, "" if n == 1 else "s",
                                                   len([x for x in plan.notes if x.startswith("left:")]) + extra_left))
    return 1 if failed or plan.errors else 0


if __name__ == "__main__":
    sys.exit(main())
