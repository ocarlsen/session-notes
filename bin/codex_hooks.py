#!/usr/bin/env python3
"""codex_hooks.py -- register (and refresh) this repo's hooks in Codex's hooks.json.

    codex_hooks.py launcher --repo DIR [--path FILE] [--dry-run]
    codex_hooks.py show     [--launcher FILE]        print the hooks this repo registers
    codex_hooks.py merge    --repo DIR --file hooks.json [--launcher FILE] [--dry-run]
    codex_hooks.py check-repo --repo DIR             refuse (exit 1) a linked git worktree

Codex trusts the exact text of a hook command, and a hook whose script is gone blocks
every prompt. So no hook command names a checkout. Every command goes through one
generated launcher, `$HOME/.local/bin/session-notes` by default:

    SESSION_NOTES_AGENT=codex /abs/path/session-notes hook <name>

`launcher` writes that small sh script with the checkout path baked in (atomically, mode
0755). Rewriting it with the same checkout is a no-op; a file at the path that lacks the
script's marker line is refused untouched. `session-notes hook <name>` runs
`<repo>/hooks/<name>.py` with stdin, environment and arguments passed through. When the repo
or the script is missing, the guard hooks (GUARDS below) fail closed with exit 2; every other hook
prints one warning line and exits 0 so prompts keep working. For a PreToolUse guard
(checkout_guard) exit 2 blocks the tool call. em_dash_guard is PostToolUse:
the edit has already happened, and the model is told the check did not run. `session-notes repo` prints the baked path.

`merge` is a refresh, not a one-shot write: it replaces only session-notes entries and
leaves every other entry and event exactly as it was (a user may keep private hooks in the
same file). An entry is OURS when its command starts with SESSION_NOTES_AGENT=codex and
either runs `<launcher> hook <name>` for one of the names below (the launcher may sit at any
path, so a moved launcher is replaced), or is the older form that ran
`python3 <checkout>/hooks/<name>.py`. Entries of both forms are replaced in place by the new
form, not duplicated. The hooks.json bytes do not depend on the checkout, so reinstalling
from another checkout rewrites only the launcher and nothing needs re-trusting. Running
`merge` twice gives a byte-identical file.

`merge` and `launcher` refuse a linked git worktree (`wt merge` deletes those, and the
launcher would point at a checkout that goes away): install from the main checkout.

What gets registered (every command is prefixed SESSION_NOTES_AGENT=codex):
  SessionStart      codex_session_start (boot load), codex_global_start (the shared global
                    store, additionalContextLimit 30000), launch_warning, session_pane_registry
  UserPromptSubmit  time_sense, session_bus_hook, merge_consent
  Stop              session_bus_hook
  PreToolUse        Bash|apply_patch: checkout_guard
  PostToolUse       apply_patch: em_dash_guard
session_pane_registry is SessionStart only: it is not on UserPromptSubmit or Stop
because nothing reads a Codex pane's turn state (session_peers skips non-Claude panes).
An older file that has it there loses those two entries on the next refresh.

A file that is not valid JSON, or whose "hooks" shape is unexpected (an event that is not a
list, a group or handler that is not an object), is refused untouched with a clear error.
The file is written through a symlink (the target is replaced) and keeps its mode.
"""
import argparse
import difflib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

BIN = os.path.dirname(os.path.realpath(__file__))
if BIN not in sys.path:
    sys.path.insert(0, BIN)
import notes_config  # noqa: E402

# The Codex SessionStart handler for the shared GLOBAL store (hooks/codex_global_start.py) asks
# Codex for this many tokens of additionalContext, so the full index and the global RESUME load
# with no spill. The hook caps its own output at GLOBAL_BOOT_BYTES (tokens x BYTES_PER_TOKEN).
# One home for the number: the registration below, the hook and boot_budget.py all read it here.
GLOBAL_CONTEXT_TOKENS = 30000
BYTES_PER_TOKEN = 3
GLOBAL_BOOT_BYTES = GLOBAL_CONTEXT_TOKENS * BYTES_PER_TOKEN


def context_tokens(boot_bytes):
    """The additionalContextLimit (tokens) for a handler whose output is capped at `boot_bytes`
    characters: ceil(chars / BYTES_PER_TOKEN)."""
    return -(-int(boot_bytes) // BYTES_PER_TOKEN)


def configured_boot_bytes():
    """agent.codex_boot_bytes from the config (raises notes_config.ConfigError when it is bad;
    the default lives only in notes_config.DEFAULTS)."""
    return notes_config.load()["agent"]["codex_boot_bytes"]

OWNED = ("codex_session_start.py", "codex_global_start.py", "launch_warning.py", "time_sense.py", "session_bus_hook.py",
         "session_pane_registry.py", "em_dash_guard.py", "checkout_guard.py", "merge_consent.py")
# Hooks that fail CLOSED (exit 2) when their script is missing. One source: the launcher
# script is generated from this tuple.
GUARDS = ("em_dash_guard", "checkout_guard")

PREFIX = "SESSION_NOTES_AGENT=codex"
LAUNCHER_NAME = "session-notes"
MARKER = "# session-notes-launcher: generated by codex_hooks.py launcher; do not edit"


def global_handler_registered(codex_home):
    """True / False: does <codex_home>/hooks.json register the shared-global handler
    (`hook codex_global_start`)? None when there is no Codex home or no hooks.json to ask.
    Whether Codex TRUSTS it is not detectable from here."""
    path = os.path.join(codex_home, "hooks.json")
    if not os.path.isdir(codex_home):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):  # no hooks.json: session-notes was never installed for Codex
        return None
    groups = (data.get("hooks") or {}).get("SessionStart") or [] if isinstance(data, dict) else []
    for g in groups:
        for h in (g.get("hooks") or []) if isinstance(g, dict) else []:
            if isinstance(h, dict) and "codex_global_start" in str(h.get("command", "")):
                return True
    return False


def _is_hook(cmd, name):
    """True when an owned command runs hook `name` (launcher form, or the old `.../hooks/<name>.py`)."""
    toks = _split(cmd)[1:]
    lh = _launcher_hook(toks)
    if lh:
        return lh[1] == name
    return any(os.path.basename(t) == name + ".py" for t in toks)


def project_handler_limit(codex_home):
    """The additionalContextLimit (tokens) registered in <codex_home>/hooks.json for OUR project
    SessionStart handler (`hook codex_session_start`, identified by owned()), or None when
    hooks.json is missing, unreadable, malformed, or has no such entry with a positive integer
    limit. Never raises."""
    try:
        with open(os.path.join(codex_home, "hooks.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        for g in (data.get("hooks") or {}).get("SessionStart") or []:
            for h in g.get("hooks") or []:
                if owned(h) and _is_hook(h["command"], "codex_session_start"):
                    lim = h.get("additionalContextLimit")
                    if isinstance(lim, int) and not isinstance(lim, bool) and lim > 0:
                        return lim
    except Exception:  # noqa: BLE001 - a bad or absent hooks.json means "unknown", never a crash
        return None
    return None


def global_handler_advice(codex_home):
    """One line on the second handler's state for a SHARED global store, or "" when it is fine
    (or no Codex is installed). The one text the plan, enable-global and boot_budget all print."""
    reg = global_handler_registered(codex_home)
    if reg is None:
        return ""
    if not reg:
        return ("Codex: the second SessionStart handler (codex_global_start) is NOT registered in %s, so Codex "
                "would load NO global memory. Run `sh install.sh --codex` from the main checkout, then trust "
                "the new hook in /hooks (Settings > Hooks in the app)." % os.path.join(codex_home, "hooks.json"))
    return ""


def default_launcher():
    return os.path.join(os.path.expanduser("~"), ".local", "bin", LAUNCHER_NAME)


def _cmd(launcher, name):
    return "%s %s hook %s" % (PREFIX, shlex.quote(launcher), name[:-3] if name.endswith(".py") else name)


def desired(launcher, boot_bytes=None):
    """{event: [group, ...]} this repo registers. The project SessionStart handler's
    additionalContextLimit is derived from `boot_bytes` (default: the configured
    agent.codex_boot_bytes)."""
    if boot_bytes is None:
        boot_bytes = configured_boot_bytes()
    def h(name, **extra):
        return dict({"type": "command", "command": _cmd(launcher, name)}, **extra)
    return {
        "SessionStart": [
            {"matcher": "startup|resume|compact",
             "hooks": [h("codex_session_start.py", statusMessage="Loading session notes",
                         timeout=10, additionalContextLimit=context_tokens(boot_bytes))]},
            # the shared GLOBAL store, a second handler with its own explicit limit (silent while
            # [global] shared is off; its limit is a constant, not derived from the config)
            {"matcher": "startup|resume|compact",
             "hooks": [h("codex_global_start.py", statusMessage="Loading global memory", timeout=10,
                         additionalContextLimit=GLOBAL_CONTEXT_TOKENS)]},
            # one line when the launch folder is a checkout nested under a scope root
            {"matcher": "startup|resume", "hooks": [h("launch_warning.py", timeout=10)]},
            {"hooks": [h("session_pane_registry.py", timeout=10)]},
        ],
        "UserPromptSubmit": [
            {"hooks": [h("time_sense.py", timeout=10),
                       h("session_bus_hook.py", timeout=10, additionalContextLimit=6000),
                       h("merge_consent.py", timeout=10)]},
        ],
        "Stop": [
            # no additionalContextLimit: Stop cannot add context, and Codex warns on it
            {"hooks": [h("session_bus_hook.py", timeout=10)]},
        ],
        "PreToolUse": [
            # Codex 0.171 names its shell tool "Bash" and its patch tool "apply_patch"
            # (recorded payloads: tests/fixtures/codex_pretooluse_*.json)
            {"matcher": "Bash|apply_patch", "hooks": [h("checkout_guard.py", timeout=10)]},
        ],
        "PostToolUse": [
            {"matcher": "apply_patch", "hooks": [h("em_dash_guard.py", timeout=10)]},
        ],
    }


def _split(cmd):
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


def _launcher_hook(toks):
    """(launcher, name) when toks (after the prefix) is `<.../session-notes> hook <name>`."""
    for i, t in enumerate(toks[:-2]):
        if os.path.basename(t) == LAUNCHER_NAME and toks[i + 1] == "hook":
            return t, toks[i + 2]
    return None


def owned(hook):
    """True for a handler this repo registers (see the module docstring)."""
    cmd = hook.get("command") if isinstance(hook, dict) else None
    if not isinstance(cmd, str):
        return False
    toks = _split(cmd)
    if not toks or toks[0] != PREFIX:
        return False
    toks = toks[1:]
    lh = _launcher_hook(toks)
    if lh and lh[1] + ".py" in OWNED:
        return True
    return any(os.path.basename(t) in OWNED and os.path.basename(os.path.dirname(t)) == "hooks"
               for t in toks)


def _git_dirs(repo, env, flag):
    """(git_dir, common_dir) as absolute paths, or None. With flag, git < 2.31 does not know
    --path-format and echoes it as the first output line, so accept only two absolute paths;
    without it the paths may be relative to `repo`."""
    argv = ["git", "-C", repo, "rev-parse"] + (["--path-format=absolute"] if flag else []) \
        + ["--git-dir", "--git-common-dir"]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = r.stdout.splitlines()
    if r.returncode != 0 or len(lines) < 2:
        return None
    lines = lines[:2]
    if flag:
        return tuple(lines) if all(os.path.isabs(x) for x in lines) else None
    return tuple(os.path.join(repo, x) for x in lines)


def worktree_problem(repo):
    """None when `repo` may be installed from; else the refusal message. A linked git
    worktree is refused. Not a git repo, or git unavailable, is allowed."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    dirs = _git_dirs(repo, env, True) or _git_dirs(repo, env, False)
    if dirs is None:
        return None
    git_dir, common = (os.path.realpath(x) for x in dirs)
    if git_dir == common:
        return None
    if os.path.basename(common) != ".git":
        return ("session-notes: %s is a linked worktree of a bare repository; install from a "
                "clone that is not a worktree (a worktree is deleted when its change merges, "
                "and the links and hooks would point at it)" % repo)
    return ("session-notes: %s is a linked git worktree; install from the main checkout (%s) "
            "(a worktree is deleted when its change merges, and the links and hooks would point at it)"
            % (repo, os.path.dirname(common)))


def render_launcher(repo):
    return """#!/bin/sh
%s
# session-notes hook <name>   run <repo>/hooks/<name>.py (stdin, env, args pass through)
# session-notes repo          print the checkout this launcher runs hooks from
REPO=%s
GUARDS=' %s '
usage() { echo "usage: session-notes hook <name> | session-notes repo" >&2; exit 2; }
case "${1-}" in
  repo)
    [ $# -eq 1 ] || usage
    printf '%%s\\n' "$REPO" ;;
  hook)
    [ $# -ge 2 ] || usage
    name=$2
    case $name in
      ''|*[!abcdefghijklmnopqrstuvwxyz_]*) echo "session-notes: bad hook name: $name" >&2; exit 2 ;;
    esac
    script="$REPO/hooks/$name.py"
    shift 2
    if [ -f "$script" ]; then exec python3 "$script" "$@"; fi
    case "$GUARDS" in
      *" $name "*)
        echo "session-notes: guard hook $name could not run: $script is missing" >&2
        exit 2 ;;
    esac
    echo "session-notes: warning: hook $name skipped, $script is missing" >&2
    exit 0 ;;
  *) usage ;;
esac
""" % (MARKER, shlex.quote(repo), " ".join(GUARDS))


def write_launcher(repo, path, dry_run=False):
    """Write the launcher. Returns "created", "updated" or "unchanged" (and the script
    text). Raises ValueError, writing nothing, when `path` holds a file that is not ours."""
    path = os.path.realpath(path)
    text = render_launcher(repo)
    old = None
    if os.path.exists(path):
        try:
            with open(path) as fh:
                old = fh.read()
        except (OSError, UnicodeDecodeError) as e:
            raise ValueError("%s cannot be read (%s)" % (path, e))
        if MARKER not in old.splitlines():
            raise ValueError("%s exists and is not a session-notes launcher" % path)
        if old == text and os.stat(path).st_mode & 0o777 == 0o755:
            return "unchanged", text
    if not dry_run:
        folder = os.path.dirname(path)
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".session-notes.")
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, 0o755)
        os.replace(tmp, path)
    return ("updated" if old is not None else "created"), text


def validate(existing):
    """Raise ValueError unless the hooks shape is one merge() can edit without guessing."""
    hooks = existing.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" is not an object')
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise ValueError('hooks.%s is not a list' % event)
        for g in groups:
            if not isinstance(g, dict):
                raise ValueError("a group under hooks.%s is not an object" % event)
            if "hooks" in g:
                if not isinstance(g["hooks"], list):
                    raise ValueError("a group's hooks under hooks.%s is not a list" % event)
                if any(not isinstance(x, dict) for x in g["hooks"]):
                    raise ValueError("a handler under hooks.%s is not an object" % event)


def merge(existing, launcher, boot_bytes=None):
    """The hooks.json dict after a refresh. `existing` is not modified."""
    validate(existing)
    out = json.loads(json.dumps(existing))
    hooks = out.setdefault("hooks", {})
    want = desired(launcher, boot_bytes)
    for event in list(hooks):
        groups = hooks[event]
        slot = None
        kept = []
        for g in groups:
            hs = g.get("hooks")
            if not hs or not any(owned(x) for x in hs):
                kept.append(g)
                continue
            if slot is None:
                slot = len(kept)
            rest = [x for x in hs if not owned(x)]
            if rest:
                kept.append(dict(g, hooks=rest))
        if slot is not None:
            hooks[event] = kept[:slot] + want.pop(event, []) + kept[slot:]
        elif kept != groups:
            hooks[event] = kept
        if slot is not None and not hooks[event]:
            del hooks[event]  # an event of ours emptied by the refresh, not re-registered
    for event, groups in want.items():
        hooks[event] = list(hooks.get(event, [])) + groups
    return out


def _same_path(a, b):
    return os.path.realpath(os.path.expanduser(a)) == os.path.realpath(os.path.expanduser(b))


def ours_here(hook, repo):
    """True for an owned handler that provably runs THIS checkout: a launcher-form entry whose
    launcher bakes `repo`, or an old-form `python3 <repo>/hooks/<name>.py` entry. An owned entry
    that names another checkout, or a launcher that is gone or unreadable, is not provably ours."""
    if not owned(hook):
        return False
    toks = _split(hook["command"])[1:]
    lh = _launcher_hook(toks)
    if lh:
        baked = _baked_repo(lh[0])
        return baked is not None and _same_path(baked, repo)
    return any(os.path.basename(t) in OWNED and os.path.basename(os.path.dirname(t)) == "hooks"
               and _same_path(os.path.dirname(os.path.dirname(t)), repo) for t in toks)


def unmerge(existing, repo):
    """(hooks dict after removing this checkout's entries, removed commands, left commands).
    `left` lists owned-looking entries that are not provably this checkout's. `existing` is not
    modified; every other entry and event stays exactly as it was."""
    validate(existing)
    out = json.loads(json.dumps(existing))
    hooks = out.get("hooks", {})
    removed, left = [], []
    for event in list(hooks):
        kept = []
        for g in hooks[event]:
            hs = g.get("hooks")
            if not hs:
                kept.append(g)
                continue
            rest = []
            for x in hs:
                if ours_here(x, repo):
                    removed.append(x["command"])
                else:
                    if owned(x):
                        left.append(x["command"])
                    rest.append(x)
            if rest:
                kept.append(dict(g, hooks=rest))
        if kept:
            hooks[event] = kept
        elif hooks[event]:
            del hooks[event]  # emptied by the removal
    if "hooks" in out and not out["hooks"] and removed:
        del out["hooks"]
    return out, removed, left


def render(data):
    return json.dumps(data, indent=2) + "\n"


def refresh(path, launcher, dry_run=False, boot_bytes=None):
    """Merge into `path`. Returns (changed, diff_text). Writes unless dry_run, keeping a
    .bak-session-notes copy of an existing file. A symlink is written through (its target
    is replaced) and the file keeps its mode."""
    path = os.path.realpath(path)
    text, existing = "", {}
    if os.path.exists(path):
        with open(path) as fh:
            text = fh.read()
        if text.strip():
            existing = json.loads(text)
            if not isinstance(existing, dict):
                raise ValueError("top level is not an object")
    new = render(merge(existing, launcher, boot_bytes))
    if text.strip() and json.loads(new) == existing:
        return False, ""
    diff = "".join(difflib.unified_diff(text.splitlines(True), new.splitlines(True),
                                        path, path + " (after)"))
    if not dry_run:
        folder = os.path.dirname(path)
        os.makedirs(folder, exist_ok=True)
        mode = os.stat(path).st_mode & 0o7777 if os.path.exists(path) else None
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak-session-notes")
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".hooks.")
        with os.fdopen(fd, "w") as fh:
            fh.write(new)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    return True, diff


def _baked_repo(launcher):
    """The checkout a generated launcher runs hooks from, or None."""
    try:
        with open(os.path.expanduser(launcher)) as fh:
            for line in fh:
                if line.startswith("REPO="):
                    toks = _split(line[len("REPO="):].strip())
                    return toks[0] if toks else None
    except (OSError, UnicodeDecodeError):
        pass
    return None


def missing_scripts(path):
    """Every handler in the hooks file (ours or not) that cannot run: a script file that is
    gone, a launcher file that is gone, or a launcher whose checkout lacks hooks/<name>.py.
    Codex BLOCKS every prompt on a hook whose script is missing ("can't open file"), and a
    running Codex session keeps the hooks it loaded at start."""
    try:
        with open(path) as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return []
    out = []
    for groups in (doc.get("hooks") or {}).values() if isinstance(doc, dict) else []:
        for g in groups if isinstance(groups, list) else []:
            for h in (g.get("hooks") or []) if isinstance(g, dict) else []:
                cmd = str(h.get("command", "")) if isinstance(h, dict) else ""
                try:
                    words = shlex.split(cmd)
                except ValueError:
                    continue
                lh = _launcher_hook(words)
                if lh:
                    launcher, name = lh
                    repo = _baked_repo(launcher)
                    if repo is None or not re.fullmatch(r"[a-z_]+", name) \
                            or not os.path.exists(os.path.join(repo, "hooks", name + ".py")):
                        if cmd not in out:
                            out.append(cmd)
                    continue
                for w in words:
                    if "/" in w and w.endswith((".py", ".sh")):
                        if not os.path.exists(os.path.expanduser(w)) and cmd not in out:
                            out.append(cmd)
                        break
    return out


def missing_warning(path, cmd):
    """The warning for one entry missing_scripts() reported. A launcher-form hook whose
    launcher exists is skipped with a warning (info) or fails closed (guard); anything else
    is a command the shell cannot run, which Codex treats as a failed hook."""
    lh = _launcher_hook(_split(cmd))
    if lh and _baked_repo(lh[0]) is not None:
        if lh[1] in GUARDS:
            return ("codex_hooks: WARNING: %s: guard hook %s will fail closed (exit 2) because "
                    "its script is missing from the checkout: %s" % (path, lh[1], cmd))
        return ("codex_hooks: WARNING: %s: hook %s will be skipped with a warning because its "
                "script is missing from the checkout: %s" % (path, lh[1], cmd))
    return ("codex_hooks: WARNING: %s runs a missing file; Codex blocks every prompt "
            "until it is fixed: %s" % (path, cmd))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("show")
    p.add_argument("--launcher")
    p = sub.add_parser("merge")
    p.add_argument("--repo", required=True)
    p.add_argument("--file", required=True)
    p.add_argument("--launcher")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("launcher")
    p.add_argument("--repo", required=True)
    p.add_argument("--path")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("check-repo")
    p.add_argument("--repo", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "show":
        try:
            sys.stdout.write(render({"hooks": desired(os.path.abspath(a.launcher or default_launcher()))}))
        except notes_config.ConfigError as e:
            print("codex_hooks: the session-notes config is not usable (%s)" % e, file=sys.stderr)
            return 1
        return 0
    repo = os.path.abspath(a.repo)
    problem = worktree_problem(repo)
    if problem:
        print(problem, file=sys.stderr)
        return 1
    if a.cmd == "check-repo":
        return 0
    if a.cmd == "launcher":
        path = os.path.abspath(a.path or default_launcher())
        try:
            status, text = write_launcher(repo, path, dry_run=a.dry_run)
        except (ValueError, OSError) as e:
            print("codex_hooks: %s; left untouched" % e, file=sys.stderr)
            return 1
        if a.dry_run:
            sys.stdout.write(text)
            print("would write the launcher %s (%s)" % (path, status))
        else:
            print("launcher %s: %s" % (path, status))
        return 0
    launcher = os.path.abspath(a.launcher or default_launcher())
    try:
        changed, diff = refresh(a.file, launcher, dry_run=a.dry_run)
    except notes_config.ConfigError as e:
        print("codex_hooks: the session-notes config is not usable (%s); %s left untouched" % (e, a.file),
              file=sys.stderr)
        return 1
    except (ValueError, json.JSONDecodeError) as e:
        print("codex_hooks: %s is not usable (%s); left untouched" % (a.file, e), file=sys.stderr)
        return 1
    if not changed:
        print("%s already up to date" % a.file)
    else:
        sys.stdout.write(diff)
        print(("would update %s" if a.dry_run else "updated %s") % a.file)
    for name in OWNED:
        if not os.path.exists(os.path.join(repo, "hooks", name)):
            print("codex_hooks: WARNING: %s has no hooks/%s" % (repo, name), file=sys.stderr)
    for cmd in missing_scripts(a.file):
        print(missing_warning(a.file, cmd), file=sys.stderr)
    return 0


def selftest():
    fails = []

    def check(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    # Nothing below may read the caller's own config: every default-derived value is the default.
    _empty_cfg = os.path.join(tempfile.mkdtemp(prefix="codex-hooks-selftest-"), "config.toml")
    open(_empty_cfg, "w").close()
    os.environ["SESSION_NOTES_CONFIG"] = _empty_cfg
    launcher = "/opt/bin/session-notes"
    pre = PREFIX + " "
    oldpre = pre + "python3 "

    def new(name, lc=launcher):
        return "%s%s hook %s" % (pre, shlex.quote(lc), name)

    def quiet(argv):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return main(argv)

    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def sh(argv, cwd=None, env=None, stdin=None):
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, input=stdin,
                              env=env if env is not None else clean_env, timeout=120)

    def git(cwd, *args):
        r = sh(["git", "-c", "user.name=t", "-c", "user.email=selftest",
                "-c", "commit.gpgsign=false"] + list(args), cwd=cwd)
        if r.returncode != 0:
            raise RuntimeError("git %s: %s" % (args, r.stderr))
        return r

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "codex", "hooks.json")

        def load():
            with open(path) as fh:
                return json.load(fh)

        def cmds(data, event):
            return [x["command"] for g in data["hooks"].get(event, []) for x in g["hooks"]]

        # fresh file
        changed, _ = refresh(path, launcher)
        d = load()
        check("fresh: file written", changed and os.path.exists(path))
        check("fresh: SessionStart keeps the exact boot command", d["hooks"]["SessionStart"][0] == {
            "matcher": "startup|resume|compact",
            "hooks": [{"type": "command",
                       "command": "SESSION_NOTES_AGENT=codex /opt/bin/session-notes hook codex_session_start",
                       "statusMessage": "Loading session notes", "timeout": 10,
                       "additionalContextLimit": context_tokens(
                           notes_config.DEFAULTS["agent"]["codex_boot_bytes"])}]})
        # the project handler's limit is derived from codex_boot_bytes (one source: notes_config)
        def proj_limit(data):
            return next(x["additionalContextLimit"] for g in data["hooks"]["SessionStart"]
                        for x in g["hooks"] if x["command"].endswith("hook codex_session_start"))
        default_bytes = notes_config.DEFAULTS["agent"]["codex_boot_bytes"]
        check("derived: the fresh limit is ceil(default codex_boot_bytes / 3) tokens",
              proj_limit(d) == context_tokens(default_bytes) == -(-default_bytes // BYTES_PER_TOKEN))
        check("derived: a non-default codex_boot_bytes gives a matching limit",
              context_tokens(30000) == 10000 and context_tokens(30001) == 10001
              and proj_limit({"hooks": desired(launcher, 9000)}) == 3000
              and proj_limit({"hooks": desired(launcher, 9001)}) == 3001)
        # a stale limit on OUR entry is updated; a foreign entry (even one with a limit) is not
        stale_foreign = {"type": "command", "command": "/usr/local/bin/other-start", "additionalContextLimit": 4000}
        stale = json.loads(json.dumps(d))
        for g in stale["hooks"]["SessionStart"]:
            for x in g["hooks"]:
                if x["command"].endswith("hook codex_session_start"):
                    x["additionalContextLimit"] = 4000
        stale["hooks"]["SessionStart"].append({"hooks": [stale_foreign]})
        merged = merge(stale, launcher)
        check("stale: our old 4000 limit is updated on re-merge, the foreign entry untouched",
              proj_limit(merged) == context_tokens(default_bytes)
              and stale_foreign in [x for g in merged["hooks"]["SessionStart"] for x in g["hooks"]])
        check("stale: merge with an explicit boot_bytes follows it",
              proj_limit(merge(stale, launcher, 6000)) == 2000)
        check("fresh: prompt hooks", [c.rsplit(" ", 1)[1] for c in cmds(d, "UserPromptSubmit")]
              == ["time_sense", "session_bus_hook", "merge_consent"])
        check("fresh: stop hooks", [c.rsplit(" ", 1)[1] for c in cmds(d, "Stop")]
              == ["session_bus_hook"])
        check("fresh: the pane registry hook is on SessionStart only", [
            e for e in d["hooks"] if any(c.endswith(" session_pane_registry")
                                         for c in cmds(d, e))] == ["SessionStart"])
        check("fresh: em dash guard on apply_patch",
              d["hooks"]["PostToolUse"][0]["matcher"] == "apply_patch")
        check("fresh: checkout guard on PreToolUse for the recorded tool names Bash and apply_patch",
              d["hooks"]["PreToolUse"][0]["matcher"] == "Bash|apply_patch"
              and [c.rsplit(" ", 1)[1] for c in cmds(d, "PreToolUse")] == ["checkout_guard"]
              and all(re.search(d["hooks"]["PreToolUse"][0]["matcher"], t) for t in ("Bash", "apply_patch"))
              and not re.search("^(?:%s)$" % d["hooks"]["PreToolUse"][0]["matcher"], "Read"))
        check("fresh: every command carries the agent prefix", all(
            c.startswith("SESSION_NOTES_AGENT=codex ")
            for e in d["hooks"] for c in cmds(d, e)))
        check("fresh: no command names a checkout or python3", all(
            "/hooks/" not in c and "python3" not in c for e in d["hooks"] for c in cmds(d, e)))

        # idempotence: byte-identical, no rewrite, no new backup
        before = open(path, "rb").read()
        changed, _ = refresh(path, launcher)
        check("rerun: reports unchanged", not changed)
        check("rerun: byte-identical", open(path, "rb").read() == before)

        # upgrade: an existing file whose PreToolUse holds ONLY the user's own groups (no entry of
        # ours yet, the state of every install before this hook was registered)
        up = os.path.join(tmp, "upgrade", "hooks.json")
        os.makedirs(os.path.dirname(up))
        priv = [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 /opt/p1.py"}]},
                {"hooks": [{"type": "command", "command": "python3 /opt/p2.py"}]}]
        with open(up, "w") as fh:
            fh.write(render({"hooks": {"PreToolUse": priv, "Stop": [{"hooks": [
                {"type": "command", "command": "python3 /opt/s.py"}]}]}, "model": "keep-me"}))
        refresh(up, launcher)
        with open(up) as fh:
            u = json.load(fh)
        check("upgrade: the user's PreToolUse groups survive, first and unchanged, with one checkout guard beside them",
              u["hooks"]["PreToolUse"][:2] == priv and len(u["hooks"]["PreToolUse"]) == 3
              and sum(c.endswith(" checkout_guard") for c in cmds(u, "PreToolUse")) == 1
              and cmds(u, "Stop")[0] == "python3 /opt/s.py" and u["model"] == "keep-me")
        before = open(up, "rb").read()
        check("upgrade: a second refresh is a no-op", refresh(up, launcher)[0] is False
              and open(up, "rb").read() == before)

        # foreign entries preserved, ours refreshed in place
        foreign = {"type": "command", "command": "python3 /opt/other/private_hook.py"}
        d = load()
        d["hooks"]["Stop"].append({"hooks": [foreign]})
        d["hooks"]["UserPromptSubmit"][0]["hooks"].insert(0, foreign)
        d["hooks"]["PermissionRequest"] = [{"matcher": "Bash", "hooks": [foreign]}]
        # now that PreToolUse is ours too: a user's own PreToolUse group must survive beside it
        d["hooks"]["PreToolUse"].append({"matcher": "Bash", "hooks": [foreign]})
        d["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] = 99  # a stale edit of ours
        d["model"] = "keep-me"
        with open(path, "w") as fh:
            fh.write(render(d))
        changed, diff = refresh(path, launcher, dry_run=True)
        check("dry run: shows a diff and writes nothing", changed and "timeout" in diff
              and load()["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] == 99)
        refresh(path, launcher)
        n = load()
        check("foreign: other events and keys untouched", n["hooks"]["PermissionRequest"] == d["hooks"]["PermissionRequest"]
              and n["model"] == "keep-me")
        check("foreign: Stop keeps the private hook", foreign["command"] in cmds(n, "Stop"))
        check("foreign: a private PreToolUse group survives beside the checkout guard",
              {"matcher": "Bash", "hooks": [foreign]} in n["hooks"]["PreToolUse"]
              and sum(c.endswith(" checkout_guard") for c in cmds(n, "PreToolUse")) == 1)
        check("foreign: mixed group keeps the private hook", foreign["command"] in cmds(n, "UserPromptSubmit"))
        check("foreign: our hooks restored once, not duplicated", sum(
            "session_bus_hook" in c for c in cmds(n, "UserPromptSubmit")) == 1
            and n["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] == 10)
        check("backup kept", os.path.exists(path + ".bak-session-notes"))
        again = open(path, "rb").read()
        refresh(path, launcher)
        check("foreign: rerun byte-identical", open(path, "rb").read() == again)

        # ownership: prefix + launcher form or hooks/<name>.py form; old and moved entries are cleaned up
        old = load()
        old["hooks"]["Stop"] = [
            {"hooks": [{"type": "command", "command": oldpre + "/old/worktree/hooks/session_bus_hook.py"}]},
            {"hooks": [{"type": "command", "command": new("session_bus_hook", "/moved/bin/session-notes")}]},
            {"hooks": [{"type": "command", "command": "python3 /opt/session-notes/hooks/session_bus_hook.py"}]},
            {"hooks": [{"type": "command", "command": "python3 /backup/x/hooks/foo.py"}]},
            {"hooks": [{"type": "command", "command": oldpre + "/p/hooks/private_a.py"},
                       {"type": "command", "command": oldpre + "/p/hooks/private_b.py"},
                       {"type": "command", "command": oldpre + "/p/hooks/private_c.py"},
                       {"type": "command", "command": new("private_a", "/x/session-notes")},
                       {"type": "command", "command": new("session_bus_hook", "/x/other-launcher")},
                       {"type": "command", "command": new("em_dash_guard.py")}]},
            {"hooks": [{"type": "command", "command": oldpre + "/p/nothooks/time_sense.py"}]}]
        with open(path, "w") as fh:
            fh.write(render(old))
        refresh(path, launcher)
        stop = cmds(load(), "Stop")
        check("old: a stale entry from another checkout is replaced",
              oldpre + "/old/worktree/hooks/session_bus_hook.py" not in stop
              and stop.count(new("session_bus_hook")) == 1)
        check("old: a launcher at another path is replaced",
              new("session_bus_hook", "/moved/bin/session-notes") not in stop)
        check("old: no prefix means not ours", "python3 /opt/session-notes/hooks/session_bus_hook.py" in stop
              and "python3 /backup/x/hooks/foo.py" in stop)
        check("old: private hooks with the prefix are kept", all(
            oldpre + "/p/hooks/" + n in stop for n in ("private_a.py", "private_b.py", "private_c.py"))
            and new("private_a", "/x/session-notes") in stop
            and new("session_bus_hook", "/x/other-launcher") in stop
            and new("em_dash_guard.py") in stop)
        check("old: path-component boundary, not substring", oldpre + "/p/nothooks/time_sense.py" in stop)
        bus_cmd = new("session_bus_hook")
        check("bus hook carries additionalContextLimit 6000 on UserPromptSubmit", any(
            x.get("additionalContextLimit") == 6000 for g in load()["hooks"]["UserPromptSubmit"]
            for x in g["hooks"] if x["command"] == bus_cmd))
        check("bus hook on Stop has no additionalContextLimit", all(
            "additionalContextLimit" not in x for g in load()["hooks"]["Stop"]
            for x in g["hooks"] if x["command"] == bus_cmd))

        # migration: a whole old-form file (entries from worktree paths) moves to the launcher form
        legacy_checkout = "/gone/worktrees/old-change"
        mig = {"hooks": json.loads(json.dumps(desired(launcher)))}
        for groups in mig["hooks"].values():
            for g in groups:
                for x in g["hooks"]:
                    name = x["command"].rsplit(" ", 1)[1]
                    x["command"] = "%spython3 %s/hooks/%s.py" % (pre, legacy_checkout, name)
        mig["hooks"]["Stop"].append({"hooks": [foreign]})
        mig["hooks"]["PermissionRequest"] = [{"hooks": [foreign]}]
        mig["model"] = "keep-me"
        with open(path, "w") as fh:
            fh.write(render(mig))
        refresh(path, launcher)
        m = load()
        fresh_cmds = {e: [x["command"] for g in groups for x in g["hooks"]]
                      for e, groups in desired(launcher).items()}
        check("migrate: every old entry replaced in place by the launcher form",
              all(cmds(m, e)[:len(v)] == v for e, v in fresh_cmds.items() if e != "Stop")
              and cmds(m, "Stop") == fresh_cmds["Stop"] + [foreign["command"]]
              and not any(legacy_checkout in c for e in m["hooks"] for c in cmds(m, e)))
        check("migrate: foreign and private entries untouched, no duplicates",
              m["hooks"]["PermissionRequest"] == [{"hooks": [foreign]}] and m["model"] == "keep-me"
              and sum(c == new("session_bus_hook") for e in m["hooks"] for c in cmds(m, e)) == 2
              and all(len(cmds(m, e)) == len(set(cmds(m, e)))
                      for e in ("SessionStart", "PostToolUse")))
        mbytes = open(path, "rb").read()
        check("migrate: second run is a no-op", refresh(path, launcher)[0] is False
              and open(path, "rb").read() == mbytes)

        # the hooks.json bytes do not depend on the checkout it is installed from
        ra, rb = os.path.join(tmp, "repo-a"), os.path.join(tmp, "repo-b")
        os.makedirs(os.path.join(ra, "hooks"))
        os.makedirs(os.path.join(rb, "hooks"))
        fa, fb = os.path.join(tmp, "a.json"), os.path.join(tmp, "b.json")
        lc = os.path.join(tmp, "lc", "session-notes")
        ca = quiet(["merge", "--repo", ra, "--file", fa, "--launcher", lc])
        cb = quiet(["merge", "--repo", rb, "--file", fb, "--launcher", lc])
        check("merge from two different checkouts gives byte-identical hooks.json",
              ca == 0 and cb == 0 and open(fa, "rb").read() == open(fb, "rb").read()
              and lc in open(fa).read())

        # foreign empty events survive; unexpected shapes are refused untouched
        e = load()
        e["hooks"]["PermissionRequest"] = []
        with open(path, "w") as fh:
            fh.write(render(e))
        refresh(path, launcher)
        check("foreign empty event preserved", load()["hooks"].get("PermissionRequest") == [])
        for bad in ({"hooks": {"Stop": {"a": 1}}}, {"hooks": {"Stop": ["x"]}},
                    {"hooks": {"Stop": [{"hooks": ["x"]}]}}, {"hooks": []}):
            with open(path, "w") as fh:
                json.dump(bad, fh)
            raw = open(path).read()
            check("refused untouched: %s" % json.dumps(bad),
                  quiet(["merge", "--repo", ra, "--file", path, "--launcher", lc]) == 1
                  and open(path).read() == raw)

        # symlink target written through, mode kept
        real = os.path.join(tmp, "real.json")
        link = os.path.join(tmp, "link.json")
        with open(real, "w") as fh:
            fh.write("{}")
        os.chmod(real, 0o600)
        os.symlink(real, link)
        refresh(link, launcher)
        check("symlink: still a link, target updated", os.path.islink(link)
              and "SessionStart" in json.load(open(real))["hooks"])
        check("mode preserved", os.stat(real).st_mode & 0o777 == 0o600)

        # the generated launcher, run for real
        lrepo = os.path.join(tmp, "my repo 'q'")
        os.makedirs(os.path.join(lrepo, "hooks"))
        with open(os.path.join(lrepo, "hooks", "info_hook.py"), "w") as fh:
            fh.write("import sys\nprint('got:' + sys.stdin.read() + '|' + ','.join(sys.argv[1:]))\n"
                     "sys.exit(int(__import__('os').environ.get('RC', '0')))\n")
        lpath = os.path.join(tmp, "bin dir", "session-notes")
        status, _ = write_launcher(lrepo, lpath)
        check("launcher: created, mode 0755", status == "created"
              and os.stat(lpath).st_mode & 0o777 == 0o755)
        first = open(lpath, "rb").read()
        check("launcher: rewrite with the same repo is byte-identical",
              write_launcher(lrepo, lpath)[0] == "unchanged" and open(lpath, "rb").read() == first)
        check("launcher: dry run writes nothing",
              write_launcher(lrepo + "x", lpath, dry_run=True)[0] == "updated"
              and open(lpath, "rb").read() == first)
        check("launcher: guards come from the one constant",
              "GUARDS=' %s '" % " ".join(GUARDS) in first.decode())
        r = sh([lpath, "hook", "info_hook", "x", "y"], stdin="payload")
        check("launcher: runs the repo's hook with stdin and args passed through",
              r.returncode == 0 and r.stdout.strip() == "got:payload|x,y")
        r = sh([lpath, "hook", "info_hook"], stdin="", env=dict(clean_env, RC="3"))
        check("launcher: the hook's own exit code passes through", r.returncode == 3)
        for bad in ("Bad", "a-b", "../x", "a.b", "", "x y"):
            r = sh([lpath, "hook", bad])
            check("launcher: bad name %r exits 2" % bad, r.returncode == 2 and r.stderr.strip() != "")
        for argv in ([], ["hook"], ["bogus"], ["repo", "x"]):
            check("launcher: usage %s exits 2" % argv, sh([lpath] + argv).returncode == 2)
        r = sh([lpath, "repo"])
        check("launcher: repo prints the baked path", r.returncode == 0 and r.stdout == lrepo + "\n")
        r = sh([lpath, "hook", "other_info"])
        check("launcher: a missing info script warns and passes",
              r.returncode == 0 and "other_info" in r.stderr and "missing" in r.stderr)
        for g in GUARDS:
            r = sh([lpath, "hook", g])
            check("launcher: missing %s script fails closed" % g,
                  r.returncode == 2 and "%s/hooks/%s.py" % (lrepo, g) in r.stderr
                  and "could not run" in r.stderr)
        gone_launcher = os.path.join(tmp, "gone-bin", "session-notes")
        gone_repo = os.path.join(tmp, "no such repo")
        write_launcher(gone_repo, gone_launcher)
        r = sh([gone_launcher, "hook", "time_sense"])
        check("launcher: missing repo, info hook warns and exits 0",
              r.returncode == 0 and gone_repo in r.stderr and r.stdout == "")
        check("launcher: missing repo, guard hooks exit 2", all(
            sh([gone_launcher, "hook", g]).returncode == 2 for g in GUARDS))
        foreign_file = os.path.join(tmp, "not-ours")
        with open(foreign_file, "w") as fh:
            fh.write("#!/bin/sh\necho mine\n")
        raw = open(foreign_file).read()
        check("launcher: a file without the marker is refused untouched",
              quiet(["launcher", "--repo", lrepo, "--path", foreign_file]) == 1
              and open(foreign_file).read() == raw)

        # hooks.json commands resolve through that launcher
        with open(os.path.join(lrepo, "hooks", "time_sense.py"), "w") as fh:
            fh.write("print('time')\n")
        r = sh(shlex.split(_cmd(lpath, "time_sense.py").split(" ", 1)[1]))
        check("launcher: the command merge writes runs", r.returncode == 0 and r.stdout == "time\n")

        # missing_scripts understands both forms
        live = os.path.join(tmp, "live.py")
        open(live, "w").close()
        hj = os.path.join(tmp, "missing.json")
        with open(hj, "w") as fh:
            json.dump({"hooks": {"Stop": [{"hooks": [
                {"type": "command", "command": "python3 %s" % live},
                {"type": "command", "command": "python3 %s/gone/hooks/private_a.py" % tmp},
                {"type": "command", "command": "python3 /x/private_d.py hook"},
                {"type": "command", "command": new("info_hook", lpath)},
                {"type": "command", "command": new("nope_hook", lpath)},
                {"type": "command", "command": new("info_hook", gone_launcher)},
                {"type": "command", "command": new("info_hook", os.path.join(tmp, "no-launcher", "session-notes"))},
            ]}]}}, fh)
        check("missing script reported, present one not",
              missing_scripts(hj) == ["python3 %s/gone/hooks/private_a.py" % tmp,
                                      "python3 /x/private_d.py hook",
                                      new("nope_hook", lpath),
                                      new("info_hook", gone_launcher),
                                      new("info_hook", os.path.join(tmp, "no-launcher", "session-notes"))])

        em_cmd = new("em_dash_guard", lpath)
        check("missing warning: a launcher-form info hook is skipped with a warning",
              "will be skipped with a warning" in missing_warning(hj, new("nope_hook", lpath))
              and "blocks every prompt" not in missing_warning(hj, new("nope_hook", lpath)))
        check("missing warning: a launcher-form guard hook fails closed",
              not os.path.exists(os.path.join(lrepo, "hooks", "em_dash_guard.py"))
              and "will fail closed" in missing_warning(hj, em_cmd)
              and "blocks every prompt" not in missing_warning(hj, em_cmd))
        check("missing warning: an old-form entry keeps the old wording",
              "Codex blocks every prompt" in missing_warning(hj, "python3 /x/private_d.py hook"))

        # a linked worktree is refused by merge, launcher and check-repo; main checkout and
        # a plain directory are accepted. Real git, GIT_* stripped.
        grepo = os.path.join(tmp, "gitrepo")
        os.makedirs(os.path.join(grepo, "hooks"))
        git(grepo, "init", "-q", "-b", "main")
        open(os.path.join(grepo, "hooks", "x"), "w").close()
        git(grepo, "add", "-A")
        git(grepo, "commit", "-q", "-m", "init")
        gwt = os.path.join(tmp, "gitwt")
        git(grepo, "worktree", "add", "-q", "-b", "side", gwt)
        plain = os.path.join(tmp, "plain")
        os.makedirs(plain)
        wf, wl = os.path.join(tmp, "wt.json"), os.path.join(tmp, "wtbin", "session-notes")
        import io
        import contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rm = main(["merge", "--repo", gwt, "--file", wf, "--launcher", wl])
            rl = main(["launcher", "--repo", gwt, "--path", wl])
            rc = main(["check-repo", "--repo", gwt])
        check("worktree: merge, launcher and check-repo refuse", rm == 1 and rl == 1 and rc == 1)
        check("worktree: nothing written", not os.path.exists(wf) and not os.path.exists(wl)
              and not os.path.exists(os.path.dirname(wl)))
        check("worktree: the message names the main checkout",
              "main checkout" in err.getvalue() and os.path.realpath(grepo) in err.getvalue())
        os.environ["GIT_DIR"] = os.path.join(grepo, ".git")  # as a git hook would export
        try:
            check("worktree: GIT_* in the environment does not hide it", worktree_problem(gwt) is not None
                  and worktree_problem(plain) is None)
        finally:
            del os.environ["GIT_DIR"]
        check("worktree: the main checkout of the same repo is accepted",
              quiet(["launcher", "--repo", grepo, "--path", wl]) == 0 and os.path.exists(wl)
              and quiet(["merge", "--repo", grepo, "--file", wf, "--launcher", wl]) == 0)
        # git < 2.31 echoes the unknown --path-format flag as its first output line: a fake
        # git on PATH simulates it. A main checkout is still accepted, a worktree refused.
        oldgit = os.path.join(tmp, "oldgit")
        os.makedirs(oldgit)
        with open(os.path.join(oldgit, "git"), "w") as fh:
            fh.write('#!/bin/sh\nreal=%s\nfor a in "$@"; do\n  if [ "$a" = --path-format=absolute ]; then\n'
                     '    echo "$a"\n    set -- $(for b in "$@"; do [ "$b" = "$a" ] || printf "%%s " "$b"; done)\n'
                     '    break\n  fi\ndone\nexec "$real" "$@"\n' % shlex.quote(shutil.which("git")))
        os.chmod(os.path.join(oldgit, "git"), 0o755)
        saved_path = os.environ["PATH"]
        os.environ["PATH"] = oldgit + os.pathsep + saved_path
        try:
            check("worktree: git < 2.31 (flag echoed): main checkout accepted, worktree refused",
                  worktree_problem(grepo) is None and worktree_problem(gwt) is not None)
        finally:
            os.environ["PATH"] = saved_path
        # a bare repository's linked worktree has no main checkout to name
        bare = os.path.join(tmp, "bare.git")
        git(tmp, "clone", "-q", "--bare", grepo, bare)
        bwt = os.path.join(tmp, "barewt")
        git(bare, "worktree", "add", "-q", "-b", "bside", bwt)
        bmsg = worktree_problem(bwt) or ""
        check("worktree: a bare repository's worktree says so and names no main checkout",
              "linked worktree of a bare repository" in bmsg and "not a worktree" in bmsg
              and "from the main checkout" not in bmsg)
        check("worktree: a plain non-git directory is accepted",
              quiet(["check-repo", "--repo", plain]) == 0)
        check("worktree: a path that does not exist is accepted",
              quiet(["check-repo", "--repo", os.path.join(tmp, "nowhere")]) == 0)

        # install.sh --codex. Run from a copy of this repo with no .git (so a worktree
        # checkout can run the suite). The closing text must not EXECUTE the backticked
        # `codex` it quotes, and a corrupt hooks.json skips only the hooks step. A stub
        # codex on PATH logs any call. HOME and CODEX_HOME are temp dirs.
        repo_root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        copy = os.path.join(tmp, "copy")
        shutil.copytree(repo_root, copy, ignore=shutil.ignore_patterns(
            ".git", "worktrees", "__pycache__", "node_modules"))
        stubdir = os.path.join(tmp, "stub")
        os.makedirs(stubdir)
        calls_log = os.path.join(tmp, "codex-called")
        with open(os.path.join(stubdir, "codex"), "w") as fh:
            fh.write('#!/bin/sh\necho "$@" >> "%s"\nexit 9\n' % calls_log)
        os.chmod(os.path.join(stubdir, "codex"), 0o755)
        # install.sh offers LaunchAgents on macOS and launch_agents.py runs `launchctl load -w`.
        # launchd is not sandboxed by a temp HOME, so a stub first on PATH takes every call.
        lc_log = os.path.join(tmp, "launchctl-called")
        with open(os.path.join(stubdir, "launchctl"), "w") as fh:
            fh.write('#!/bin/sh\necho "$@" >> "%s"\nexit 0\n' % lc_log)
        os.chmod(os.path.join(stubdir, "launchctl"), 0o755)

        def install_env(home, ch):
            return dict(clean_env, HOME=home, CODEX_HOME=ch,
                        PATH=stubdir + os.pathsep + os.environ["PATH"])

        def run_install(*extra, home_hooks=None, root=copy, homename="home"):
            home = os.path.join(tmp, homename)
            ch = os.path.join(home, ".codex")
            os.makedirs(ch, exist_ok=True)
            hj = os.path.join(ch, "hooks.json")
            if os.path.exists(hj):
                os.remove(hj)
            if home_hooks is not None:
                with open(hj, "w") as fh:
                    fh.write(home_hooks)
            r = subprocess.run(["sh", os.path.join(root, "install.sh"), "--codex"] + list(extra),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               env=install_env(home, ch), timeout=120)
            return r, hj
        r, hj = run_install()
        check("install --codex: the stub codex is never invoked", not os.path.exists(calls_log))
        check("install --codex: closing text prints the backticked command", "`codex --no-daemon`" in r.stdout
              and "daemon_auto_start" in r.stdout and r.returncode == 0)
        check("install --codex: offers the launcher and points hooks.json at it",
              "session-notes" in r.stdout and "--launcher" in r.stdout)
        r, hj = run_install("--dry-run", home_hooks="{broken")
        check("install --codex: corrupt hooks.json skips the hooks step and continues",
              "Hooks step skipped" in r.stdout and "Trust new or changed hooks" in r.stdout
              and open(hj).read() == "{broken" and not os.path.exists(calls_log))
        home = os.path.join(tmp, "home")
        check("install --codex: a dry run writes no launcher",
              not os.path.exists(os.path.join(home, ".local")))
        r, hj = run_install("--yes")
        lp = os.path.join(home, ".local", "bin", "session-notes")
        check("install --codex --yes: writes the launcher under HOME and hooks.json that uses it",
              os.path.isfile(lp) and os.access(lp, os.X_OK) and os.path.isfile(hj)
              and ("%s hook codex_session_start" % lp) in open(hj).read()
              and ("REPO=%s" % shlex.quote(copy)) in open(lp).read())
        check("install --codex --yes: nothing missing, no warning", "WARNING" not in r.stderr)
        lc_calls = open(lc_log).read().splitlines() if os.path.exists(lc_log) else []
        lc_paths = [w for line in lc_calls for w in line.split() if w.endswith(".plist")]
        check("install --codex --yes: launchctl went to the stub, every plist under the temp HOME",
              (len(lc_calls) == 2 if sys.platform == "darwin" else not lc_calls)
              and all(c.startswith("load -w ") for c in lc_calls)
              and all(x.startswith(os.path.join(home, "Library", "LaunchAgents") + os.sep)
                      for x in lc_paths) and len(lc_paths) == len(lc_calls))
        hj_first = open(hj).read()
        r, hj = run_install("--yes")
        check("install --codex --yes again: the launcher is current, not shown or asked, hooks.json refreshed",
              "The launcher is current." in r.stdout and "#!/bin/sh" not in r.stdout
              and "Write it?" not in r.stdout and "Hooks step skipped" not in r.stdout
              and os.path.isfile(hj) and open(hj).read() == hj_first)
        # a launcher path that holds a file that is not ours: refused, so the hooks step is skipped
        os.makedirs(os.path.join(tmp, "home3", ".local", "bin"))
        with open(os.path.join(tmp, "home3", ".local", "bin", "session-notes"), "w") as fh:
            fh.write("#!/bin/sh\necho mine\n")
        r, hj = run_install("--yes", homename="home3")
        check("install --codex --yes: a foreign file at the launcher path skips the hooks step",
              "Hooks step skipped: no launcher" in r.stdout and not os.path.exists(hj)
              and open(os.path.join(tmp, "home3", ".local", "bin", "session-notes")).read()
              == "#!/bin/sh\necho mine\n")
        # a launcher write that fails after the dry run passed (read-only bin dir)
        bindir = os.path.join(tmp, "home2", ".local", "bin")
        os.makedirs(bindir)
        os.chmod(bindir, 0o555)
        try:
            if os.geteuid() != 0:
                r, hj = run_install("--yes", homename="home2")
                check("install --codex --yes: a failed launcher write skips the hooks step",
                      "Hooks step skipped: no launcher" in r.stdout and not os.path.exists(hj)
                      and not os.path.exists(os.path.join(bindir, "session-notes")))
        finally:
            os.chmod(bindir, 0o755)

        # install.sh --codex from a linked worktree: refused before any step or prompt
        irepo = os.path.join(tmp, "irepo")
        os.makedirs(os.path.join(irepo, "bin"))
        shutil.copy(os.path.join(repo_root, "install.sh"), irepo)
        shutil.copy(os.path.join(repo_root, "bin", "codex_hooks.py"), os.path.join(irepo, "bin"))
        shutil.copy(os.path.join(repo_root, "bin", "notes_config.py"), os.path.join(irepo, "bin"))
        git(irepo, "init", "-q", "-b", "main")
        git(irepo, "add", "-A")
        git(irepo, "commit", "-q", "-m", "init")
        iwt = os.path.join(tmp, "iwt")
        git(irepo, "worktree", "add", "-q", "-b", "side", iwt)
        ihome = os.path.join(tmp, "ihome")
        ich = os.path.join(ihome, ".codex")
        os.makedirs(ich)
        r = subprocess.run(["sh", os.path.join(iwt, "install.sh"), "--codex", "--yes"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env=install_env(ihome, ich), timeout=120)
        check("install --codex from a linked worktree: refused up front, nothing written",
              r.returncode != 0 and "linked git worktree" in r.stderr
              and "Codex skills to link" not in r.stdout and r.stdout == ""
              and os.listdir(ich) == [] and ".local" not in os.listdir(ihome))
        r = subprocess.run(["sh", os.path.join(irepo, "install.sh"), "--codex", "--dry-run"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env=install_env(ihome, ich), timeout=120)
        check("install --codex from the main checkout of that repo: not refused",
              "linked git worktree" not in r.stderr and "Codex skills to link" in r.stdout)
        lc_all = open(lc_log).read().splitlines() if os.path.exists(lc_log) else []
        check("install --codex: no install run reached launchctl outside the stub's log of temp-HOME plists",
              all(("%s" % os.sep) + "Library" + os.sep + "LaunchAgents" + os.sep in c and tmp in c
                  for c in lc_all))

        # an older file that registers the pane registry on UserPromptSubmit and Stop is cleaned
        reg_cmd = lambda r: oldpre + r + "/hooks/session_pane_registry.py"
        legacy = {"hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": reg_cmd("/old")},
                                            {"type": "command", "command": "python3 /opt/mine.py"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": reg_cmd("/old")}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": reg_cmd("/old")}]}]}}
        with open(path, "w") as fh:
            fh.write(render(legacy))
        refresh(path, launcher)
        n = load()
        check("legacy: registry entry removed from UserPromptSubmit and Stop",
              not any("session_pane_registry" in c for c in cmds(n, "UserPromptSubmit"))
              and not any("session_pane_registry" in c for c in cmds(n, "Stop")))
        check("legacy: registry entry kept (refreshed) on SessionStart, foreign hook kept",
              cmds(n, "SessionStart").count(new("session_pane_registry")) == 1
              and "python3 /opt/mine.py" in cmds(n, "UserPromptSubmit"))
        with open(path, "w") as fh:
            fh.write("")
        check("empty file treated as fresh", refresh(path, launcher)[0] and "SessionStart" in load()["hooks"])
        with open(path, "w") as fh:
            fh.write("{broken")
        check("corrupt file refused untouched",
              quiet(["merge", "--repo", ra, "--file", path, "--launcher", lc]) == 1
              and open(path).read() == "{broken")
        # unmerge: only entries that provably run THIS checkout go; everything else stays
        um = os.path.join(tmp, "um")
        os.makedirs(um)
        repo_a, repo_b = os.path.join(um, "a"), os.path.join(um, "b")
        for r in (repo_a, repo_b):
            os.makedirs(r)
        la, lb = os.path.join(um, "bin-a", "session-notes"), os.path.join(um, "bin-b", "session-notes")
        for r, l in ((repo_a, la), (repo_b, lb)):
            write_launcher(r, l)
        base = merge({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python3 /opt/mine.py"}]}]}}, la)
        base["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": new("session_bus_hook", lb)}]})
        base["hooks"]["PreToolUse"].append(
            {"hooks": [{"type": "command", "command": oldpre + os.path.join(repo_b, "hooks", "checkout_guard.py")}]})
        got, removed, left = unmerge(base, repo_a)
        gcmds = [h["command"] for gs in got["hooks"].values() for g in gs for h in g["hooks"]]
        check("unmerge: this checkout's launcher entries are removed", removed and not any(la in c for c in gcmds))
        check("unmerge: the user's own hook survives", "python3 /opt/mine.py" in gcmds)
        check("unmerge: an entry whose launcher bakes another checkout survives and is reported",
              new("session_bus_hook", lb) in gcmds and new("session_bus_hook", lb) in left)
        check("unmerge: an old-form entry naming another checkout survives and is reported",
              any(c.endswith(os.path.join(repo_b, "hooks", "checkout_guard.py")) for c in left))
        got2, removed2, _ = unmerge(got, repo_a)
        check("unmerge: a second pass removes nothing", removed2 == [] and got2 == got)
        gone = os.path.join(um, "gone", "session-notes")
        _, removed3, left3 = unmerge({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": new("session_bus_hook", gone)}]}]}}, repo_a)
        check("unmerge: a launcher that is gone cannot prove the entry is ours", removed3 == [] and len(left3) == 1)
        check("unmerge: a hooks object that holds only our entries is dropped",
              "hooks" not in unmerge(merge({}, la), repo_a)[0])
        # project_handler_limit: reads OUR entry only, never raises
        ch = os.path.join(tmp, "limit-home")
        os.makedirs(ch)
        hj = os.path.join(ch, "hooks.json")
        check("limit: no hooks.json is None", project_handler_limit(ch) is None)
        with open(hj, "w") as fh:
            fh.write(render({"hooks": desired(launcher, 12000)}))
        check("limit: our entry's registered limit is read", project_handler_limit(ch) == 4000)
        with open(hj, "w") as fh:
            fh.write(render({"hooks": {"SessionStart": [{"hooks": [
                {"type": "command", "command": "/usr/bin/other codex_session_start", "additionalContextLimit": 7}]}]}}))
        check("limit: a foreign handler is not ours (None)", project_handler_limit(ch) is None)
        for junk in ("not json", "[]", '{"hooks": 3}', '{"hooks": {"SessionStart": [3]}}'):
            with open(hj, "w") as fh:
                fh.write(junk)
            check("limit: unreadable hooks.json %r is None, no crash" % junk, project_handler_limit(ch) is None)
        # F3: a bad config is reported as a config error, and `show` does not traceback
        badcfg = os.path.join(tmp, "bad.toml")
        with open(badcfg, "w") as fh:
            fh.write("[agent]\ncodex_boot_bytes = 0\n")
        benv = dict(clean_env, SESSION_NOTES_CONFIG=badcfg)
        r = sh([sys.executable, os.path.abspath(__file__), "show", "--launcher", launcher], env=benv)
        check("show with a bad config: one config error line, no traceback, rc 1",
              r.returncode == 1 and "Traceback" not in r.stderr and "config is not usable" in r.stderr
              and "codex_boot_bytes" in r.stderr)
        mrepo = os.path.join(tmp, "mrepo")
        os.makedirs(mrepo)
        r = sh([sys.executable, os.path.abspath(__file__), "merge", "--repo", mrepo, "--file",
                os.path.join(tmp, "bad-hooks.json"), "--launcher", launcher], env=benv)
        check("merge with a bad config: names the config, not hooks.json",
              r.returncode == 1 and "config is not usable" in r.stderr and "hooks.json is not usable" not in r.stderr)
    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    sys.exit(main())
