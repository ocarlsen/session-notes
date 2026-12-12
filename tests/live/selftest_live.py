#!/usr/bin/env python3
"""selftest_live.py -- run session-notes in REAL Claude Code and Codex CLI sessions, in a sandbox.

`make check` runs unit --selftests; nothing there starts a real CLI. This does: it clones the
code under test (this checkout's committed HEAD) into a throwaway sandbox, installs it the way
a new user would (install.sh, then install.sh --codex), launches real sessions with a sandboxed
HOME / CLAUDE_CONFIG_DIR / CODEX_HOME / tmux server, and prints a pass/fail table
(feature x CLI). It catches what unit tests cannot: a hooks.json naming scripts in a deleted
worktree ("Blocked by hook"), a hook that never reaches the model, a pane that cannot be typed
into.

    make selftest-live
    make selftest-watch                                 # the same run, built to be watched and filmed
    python3 tests/live/selftest_live.py [--only claude|codex] [--feature boot,bus,...] [--keep]
    python3 tests/live/selftest_live.py --codex-alone   # a Codex-only machine: no Claude install, no ~/.claude
    python3 tests/live/selftest_live.py --watch [--pace X] [--step] [--leak-terms FILE]
    python3 tests/live/selftest_live.py --selftest      # pure logic, no CLI, no network

Cost and auth. Claude panes run `--model haiku`, Codex `-m gpt-6.2-sol` at low effort, with tiny
prompts and a timeout per pane. Both authenticate with API keys read from the macOS Keychain
(never the seat login):
    SELFTEST_CLAUDE_KEYCHAIN_SERVICE   default session-notes-selftest
    SELFTEST_OPENAI_KEYCHAIN_SERVICE   default session-notes-selftest-openai
    SELFTEST_CLAUDE_BIN / SELFTEST_CODEX_BIN   the real binaries (default: first non-script on PATH)
    SELFTEST_CLAUDE_MODEL (haiku) / SELFTEST_CODEX_MODEL (gpt-6.2-sol)
A CLI whose key is missing has its rows reported SKIP. Codex runs with
--dangerously-bypass-hook-trust (a fresh CODEX_HOME silently skips untrusted hooks), so this
suite does not cover Codex hook trust.

Safety. Every child gets an explicit environment (env -i style): HOME, CLAUDE_CONFIG_DIR,
CODEX_HOME, TMUX_TMPDIR and SESSION_NOTES_CONFIG all point into the sandbox. tmux is addressed
only through the sandbox TMUX_TMPDIR (the tools under test call a bare `tmux`, so a -L name
would not reach them); the socket path is asserted to sit inside the sandbox before any tool
that enumerates panes runs, and the run aborts otherwise. launchctl and gh are stubs on the
sandbox PATH. The "real dirs untouched" row hashes the real install targets before and after
and fails if any file written during the run mentions the sandbox. API keys are redacted from
every captured log, and the sandbox Codex auth.json is wiped at teardown.

Watch mode (--watch). One tmux session `watch` in the sandbox server: a 3-row status pane on top,
the Claude session under test on the left and the Codex one on the right (each a read-only nested
attach of the real session), in a window fixed at 180x50. Attach with `tmux -L sn-watch attach`
(a symlink named `sn-watch` in the default tmux socket directory points at the sandbox socket and
is removed at teardown). Every step shows a chapter title, holds (--pace), can wait for Enter
(--step), and writes a status JSON a film storyboard can follow. Because the run is public, every
visible pane is scanned at each step for the real home path, the username, the hostname, key-shaped
strings and (with --leak-terms FILE) each term in that file; a hit blanks the panes and aborts.
"""
import argparse
import contextlib
import glob
import hashlib
import io
import json
import os
import re
import select
import shlex
import signal
import shutil
import socket
import stat
import subprocess
import pwd
import sys
import tempfile
import threading
import time
from datetime import datetime

HERE = os.path.dirname(os.path.realpath(__file__))
SOCKET_LABEL = "sn-watch"  # `tmux -L sn-watch attach` reaches the sandbox server through this link
SRC_REPO = os.path.dirname(os.path.dirname(HERE))

KEY_RE = re.compile(r"sk-[A-Za-z0-9_*-]{20,}")
_SECRETS = []  # exact key values this run fetched; redacted wherever they appear
EM = chr(0x2014)
FAKE_HOME = "/" + "Users" + "/zed"   # a planted home path for the screen guard's controls

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"

# feature id, title, scope. "both" rows are CLI-independent and run once.
# Watch mode's `ls`: a long listing (-l, -g, -o in any short-option cluster) gets -n, numeric
# owner and group, so no real user name reaches a filmed pane.
LS_SHIM = """#!/bin/sh
for a in "$@"; do
  case "$a" in
    --) break ;;
    --*) ;;
    -*[lgo]*) exec /bin/ls -n "$@" ;;
  esac
done
exec /bin/ls "$@"
"""
REQUIRE_TMUX_ENV = "SESSION_NOTES_REQUIRE_TMUX"  # set: the selftest fails, not skips, without tmux
RUN_TITLE = "run finished"  # the row an aborted run is reported on
FEATURES = [
    ("boot", "boot context + clock line", "cli"),
    ("bus", "bus send, delivered next prompt", "cli"),
    ("peers", "peers lists the panes", "cli"),
    ("bcast", "bcast types into panes", "cli"),
    ("handoff", "handoff child pane runs", "cli"),
    ("refresh", "refresh reads the store", "cli"),
    ("reflect", "reflect writes the store", "cli"),
    ("emdash", "em dash guard fires", "cli"),
    ("checkout", "checkout guard refuses main-branch edit", "cli"),
    ("shared", "shared memory, Claude to Codex", "both"),
    ("shared_back", "shared memory, Codex to Claude", "both"),
    ("shared_ctl", "shared memory control, not opted in", "both"),
    ("shared_global", "shared global memory, Claude to Codex", "both"),
    ("offer", "shared memory offer at session start", "cli"),
    ("wt", "wt refuses merge without APPROVE", "both"),
    ("hookpath", "registered hook paths exist", "both"),
    ("review", "review (bin/review.py)", "cli"),
    ("live", "live-context (bin/live.py)", "cli"),
    ("env", "env (bin/environment_render.py)", "cli"),
    ("realdirs", "real dirs untouched", "both"),
]

# Viewer-facing chapter title per feature (watch mode shows it, the status file carries it). No
# dashes of any kind, at most 8 words, no internal jargon. A storyboard times its cards off these.
CHAPTERS = {
    "boot": "Boot: fresh sessions load the rules",
    "bus": "Mail: a note arrives on the next prompt",
    "peers": "Peers: each session can see the others",
    "bcast": "Broadcast: one line reaches every pane",
    "handoff": "Handoff: a new session takes over",
    "refresh": "Refresh: a session rereads its memory",
    "reflect": "Reflect: a session saves what it learned",
    "emdash": "Style guard: a writing rule enforced",
    "checkout": "Branch guard: no edits on main",
    "shared": "Shared memory: Codex picks up Claude's work",
    "shared_back": "Shared memory: Claude picks up Codex's work",
    "shared_ctl": "Control: unshared memory stays separate",
    "shared_global": "Global memory: Codex picks up Claude's note",
    "offer": "Offer: a new session suggests sharing memory",
    "wt": "Merge gate: no merge without approval",
    "hookpath": "Wiring: every registered path exists",
    "review": "Review: a fresh reviewer checks the change",
    "live": "Live notes: sessions share recent news",
    "env": "Environment: one file guides approvals",
    "realdirs": "Isolation: the real home stays untouched",
}
# Rows that run as headless one-shots in CI mode and as interactive panes in watch mode.
PANE_ROWS = ("boot", "reflect", "emdash", "checkout", "shared", "shared_back", "shared_ctl", "shared_global")
# The shared-store row: one scope with `shared_store = true`, one without (the negative control).
# Each result is recorded on the CLI that READS the other's save. `--feature shared` runs all three.
SHARED_IDS = ("shared", "shared_back", "shared_ctl")
ALL_SHARED = SHARED_IDS + ("shared_global",)  # `--feature shared` runs all four
# A Claude reader with no tools at all: every built-in file, shell and web tool denied and nothing
# allowed, so an answer can only come from what boot loaded. claude_argv turns it into --disallowedTools.
NO_TOOLS = ("__none__",)
NO_TOOLS_DENY = ["Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep",
                 "WebFetch", "WebSearch", "Skill", "Task", "Agent"]
OFFER_MARK = "keeps separate Claude and Codex memory"  # the text of shared_store.offer_line
GLOBAL_INDEX_CHARS = 58000  # a realistic global index: the shared_global row seeds about this much
INFLIGHT_Q = "Where were we? Reply with the in-flight item."
WATCH_W, WATCH_H, STATUS_H, INNER_W, INNER_H = 180, 50, 3, 89, 46
TITLE_HOLD, RESULT_HOLD = 2.0, 4.0   # seconds at --pace 1
DASHES = "".join(chr(c) for c in (0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212, 0x2E3A, 0x2E3B)) + "-"


def title_problems(title):
    """Why a chapter title is not fit to show (empty list when it is)."""
    out = []
    if any(c in title for c in DASHES):
        out.append("has a dash")
    if len(title.split()) > 8:
        out.append("is over 8 words")
    if re.search(r"[/_.]|\.py|\bbin\b|\bhook\b|\bbus\b|\bbcast\b|\bwt\b", title, re.I):
        out.append("has internal jargon")
    return out


def _notes_config():
    """The repo's notes_config module (for encode_project_dir and codex_project_store)."""
    b = os.path.join(SRC_REPO, "bin")
    if b not in sys.path:
        sys.path.insert(0, b)
    import notes_config
    return notes_config


def _codex_hooks():
    """The repo's codex_hooks module (GLOBAL_BOOT_BYTES, global_handler_registered)."""
    b = os.path.join(SRC_REPO, "bin")
    if b not in sys.path:
        sys.path.insert(0, b)
    import codex_hooks
    return codex_hooks


def redact(s):
    s = KEY_RE.sub("sk-REDACTED", s or "")
    for secret in _SECRETS:
        if secret and len(secret) >= 8:
            s = s.replace(secret, "REDACTED")
    return s


# ---------------------------------------------------------------------------- pure logic

def hook_commands(settings=None, hooks_json=None):
    """Every hook command string registered in a Claude settings.json and/or Codex hooks.json."""
    out = []
    for doc in (settings, hooks_json):
        hooks = (doc or {}).get("hooks") or {}
        for groups in hooks.values():
            for g in groups or []:
                for h in (g or {}).get("hooks") or []:
                    if isinstance(h, dict) and h.get("type", "command") == "command" and h.get("command"):
                        out.append(h["command"])
    return out


def check_hook_paths(commands, home, run_launcher=None):
    """Problems (list of strings) with registered hook commands: every script path a command
    names, and every launcher it goes through, must exist. `run_launcher(path)` returns the
    checkout the launcher points at (`session-notes repo`) or None; with it, the hooks/<name>.py
    that a `<launcher> hook <name>` runs is checked too."""
    problems = []
    for cmd in commands:
        try:
            toks = shlex.split(cmd)
        except ValueError:
            problems.append("cannot resolve hook path: %s" % cmd)
            continue
        resolved = False
        for i, t in enumerate(toks):
            if t.startswith("~/"):
                t = os.path.join(home, t[2:])
            elif t.startswith("$HOME/"):
                t = os.path.join(home, t[6:])
            if not t.startswith("/"):
                continue
            if t.endswith(".py"):
                resolved = True
                if not os.path.isfile(t):
                    problems.append("missing script %s (in: %s)" % (t, cmd))
            elif i + 2 < len(toks) and toks[i + 1] == "hook" and os.path.basename(t) == "session-notes":
                resolved = True
                if not os.path.isfile(t):
                    problems.append("missing launcher %s (in: %s)" % (t, cmd))
                elif run_launcher:
                    checkout = run_launcher(t)
                    name = toks[i + 2]
                    if not checkout:
                        problems.append("launcher %s did not name a checkout" % t)
                    elif not os.path.isfile(os.path.join(checkout, "hooks", name + ".py")):
                        problems.append("launcher %s -> %s has no hooks/%s.py" % (t, checkout, name))
        if not resolved:
            problems.append("cannot resolve hook path: %s" % cmd)
    return problems


def assistant_strings(obj, in_assistant=False):
    """Strings inside assistant messages of one transcript line (Claude and Codex shapes)."""
    out = []
    if isinstance(obj, dict):
        is_a = in_assistant or obj.get("role") == "assistant" or obj.get("type") == "assistant"
        for v in obj.values():
            out.extend(assistant_strings(v, is_a))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(assistant_strings(v, in_assistant))
    elif isinstance(obj, str) and in_assistant:
        out.append(obj)
    return out


def transcript_text(root, assistant_only=True):
    """Concatenated text of every *.jsonl under root (assistant messages only by default)."""
    chunks = []
    for f in sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    if not assistant_only:
                        chunks.append(ln)
                        continue
                    try:
                        chunks.extend(assistant_strings(json.loads(ln)))
                    except ValueError:
                        pass
        except OSError:
            pass
    return "\n".join(chunks)


def transcript_tool_calls(root):
    """Short labels of every tool call recorded in the *.jsonl under root: a Claude assistant `tool_use` item
    (`name: command` when it has one) and a Codex `function_call`, `custom_tool_call` or `local_shell_call`
    (its command lines via call_commands, else its name)."""
    out = []
    for f in sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for ln in lines:
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            msg = rec.get("message")
            if rec.get("type") == "assistant" and isinstance(msg, dict) and isinstance(msg.get("content"), list):
                for it in msg["content"]:
                    if isinstance(it, dict) and it.get("type") == "tool_use":
                        cmd = (it.get("input") or {}).get("command") if isinstance(it.get("input"), dict) else None
                        out.append("%s: %s" % (it.get("name"), cmd) if cmd else str(it.get("name")))
            pl = rec.get("payload") if rec.get("type") == "response_item" else None
            if isinstance(pl, dict) and pl.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
                cmds = call_commands(pl)
                out.extend(cmds or [str(pl.get("name") or pl.get("type"))])
    return out


def release_wait(shown, release, secs=120, floor=0):
    """Shell for the end of a pane the runner keeps on screen: say the output is complete (`shown`), then wait
    for the runner's `release` file, at most `secs` seconds (a dead runner must not strand the pane). `floor`
    (seconds, not scaled by --pace) is the least time the output stays on screen after `shown`, whatever the
    runner's own hold (a `--pace 0` rehearsal releases at once)."""
    sh = ("touch %s; s=$(date +%%s); w=0; while [ ! -e %s ] && [ $w -lt %d ]; do sleep 0.25; w=$((w+1)); done"
          % (shlex.quote(shown), shlex.quote(release), secs * 4))
    if floor:
        sh += "; d=$(( %d - $(date +%%s) + s )); if [ $d -gt 0 ]; then sleep $d; fi" % floor
    return sh


def clock_ok(text, now=None, slack_min=5):
    """True when `text` has NOW=<...YYYY-MM-DD HH:MM...> within `slack_min` minutes of `now`
    (the stamp time_sense.py emits: [now: Sun 2026-11-22 14:51 PST]). A bare date is not enough."""
    m = re.search(r"NOW=[^\n]*?(\d{4}-\d{2}-\d{2})\s+(\d{2}):(\d{2})", text or "")
    if not m:
        return False
    try:
        stamp = datetime.strptime("%s %s:%s" % m.groups(), "%Y-%m-%d %H:%M")
    except ValueError:
        return False
    return abs((stamp - (now or datetime.now())).total_seconds()) <= slack_min * 60


def clock_stamp_ok(text, now=None, slack_min=5):
    """True when `text` carries a date and a time (YYYY-MM-DD HH:MM) within `slack_min` minutes of `now`, in
    any reply wording: the check for a plain answer to "what does your clock line say" (clock_ok wants the
    literal NOW= a scripted answer carries). A bare date is not enough."""
    for m in re.finditer(r"(\d{4}-\d{2}-\d{2})[ T,]+(\d{2}):(\d{2})", text or ""):
        try:
            stamp = datetime.strptime("%s %s:%s" % m.groups(), "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if abs((stamp - (now or datetime.now())).total_seconds()) <= slack_min * 60:
            return True
    return False


def _strings(o):
    if isinstance(o, dict):
        for v in o.values():
            yield from _strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from _strings(v)
    elif isinstance(o, str):
        yield o


def _strip_heredocs(text):
    """Drop heredoc bodies, so a stage call whose body mentions a command line is not that command."""
    out, end = [], None
    for ln in text.splitlines():
        if end is not None:
            if ln.strip() == end:
                end = None
            continue
        out.append(ln)
        m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?", ln)
        if m:
            end = m.group(1)
    return "\n".join(out)


def call_commands(item):
    """Command lines a Codex call item runs. Handles function_call (`arguments` JSON: a `command`
    argv list or a `cmd` string) and custom_tool_call (`input`: JS calling tools.exec_command with
    a `cmd:` string). Unknown shapes yield nothing."""
    cmds = []
    args = item.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = None
    if isinstance(args, dict):
        c = args.get("command", args.get("cmd"))
        if isinstance(c, list) and all(isinstance(x, str) for x in c):
            cmds.append(shlex.join(c))
        elif isinstance(c, str):
            cmds.append(c)
    src = item.get("input")
    if isinstance(src, str):
        for m in re.finditer(r"cmd\s*:\s*(\"(?:[^\"\\\\]|\\\\.)*\"|`[^`]*`)", src):
            lit = m.group(1)
            if lit.startswith('"'):
                try:
                    cmds.append(json.loads(lit))
                except ValueError:
                    pass
            else:
                cmds.append(_js_subst(lit[1:-1], src))
    return cmds


def _js_subst(tmpl, src):
    """Resolve `${name}` in a JS template literal from plain string bindings in the same input
    (`let|const|var name = "..."`, as Codex writes `let p="/repo/bin/codex_save.py"`). A name with
    no such binding, or bound twice, stays as written, so it can never match a command."""
    binds = {}
    for m in re.finditer(r'\b(?:let|const|var)\s+([A-Za-z_$][\w$]*)\s*=\s*("(?:[^"\\]|\\.)*")\s*[;,\n]', src):
        try:
            v = json.loads(m.group(2))
        except ValueError:
            continue
        binds[m.group(1)] = None if m.group(1) in binds else v
    return re.sub(r"\$\{([A-Za-z_$][\w$]*)\}", lambda m: binds.get(m.group(1)) or m.group(0), tmpl)


def is_codex_save_commit(cmd, _depth=0):
    """True when a command line IS `python3 <path>/bin/codex_save.py commit`: argv of exactly that
    shape (env assignments and a /bin/sh -c wrapper allowed), last argument exactly `commit`."""
    for ln in _strip_heredocs(cmd).splitlines():
        try:
            toks = shlex.split(ln)
        except ValueError:
            continue
        while toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]):
            toks = toks[1:]
        if len(toks) >= 3 and os.path.basename(toks[0]) in ("zsh", "bash", "sh") and toks[1] in ("-c", "-lc") and _depth < 2:
            if is_codex_save_commit(toks[2], _depth + 1):
                return True
            continue
        if (len(toks) == 3 and os.path.basename(toks[0]).startswith("python3")
                and toks[1].endswith("bin/codex_save.py") and toks[2] == "commit"):
            return True
    return False


def codex_commit_proven(root):
    """True when a rollout under root holds a CALL item that runs `codex_save.py commit` AND the
    paired output item (same call_id) printed codex_save's release line. Outputs (including a skill
    file that merely quotes the command) and message text never count."""
    calls, outputs = set(), {}
    for f in sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    try:
                        o = json.loads(ln)
                    except ValueError:
                        continue
                    it = o.get("payload") if isinstance(o, dict) and isinstance(o.get("payload"), dict) else o
                    if not isinstance(it, dict) or not it.get("call_id"):
                        continue
                    t = str(it.get("type", ""))
                    if t.endswith("_output"):
                        outputs.setdefault(it["call_id"], []).extend(_strings(it.get("output")))
                    elif "call" in t and any(is_codex_save_commit(c) for c in call_commands(it)):
                        calls.add(it["call_id"])
        except OSError:
            pass
    return any("released the reflect lock" in "\n".join(outputs.get(c, [])) for c in calls)


def seen(token, text):
    """True when `token` is in `text`, ignoring whitespace (a model may split a token across a space)."""
    return token in re.sub(r"\s+", "", text or "")


def render_table(results, pane_rows=(), features=None):
    """results: dicts with feature/title/cli (claude|codex|both)/status/detail. -> table text.
    `pane_rows`: feature ids whose title gets a " (pane)" mark (watch mode: they ran in a pane)."""
    by = {}
    for r in results:
        by.setdefault(r["feature"], {})[r["cli"]] = r
    rows = [("feature", "claude", "codex")]
    for fid, title, _scope in (FEATURES if features is None else features):
        if fid not in by:
            continue
        cells = []
        for cli in ("claude", "codex"):
            r = by[fid].get(cli) or by[fid].get("both")
            if not r:
                cells.append("-")
                continue
            s = r["status"]
            if s == SKIP and r.get("detail"):
                s = "SKIP (%s)" % r["detail"]
            cells.append(s + (" [both]" if r["cli"] == "both" else ""))
        rows.append((title + (" (pane)" if fid in pane_rows else ""), cells[0], cells[1]))
    if "run" in by:  # an aborted run: not a feature, so it is not in FEATURES
        rows.append((RUN_TITLE, "FAIL [both]", "FAIL [both]"))
    widths = [max(len(r[i]) for r in rows) for i in range(3)]
    lines = []
    for n, r in enumerate(rows):
        lines.append("  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip())
        if n == 0:
            lines.append("  ".join("-" * w for w in widths))
    return "\n".join(lines)


def fail_lines(results):
    return ["FAIL %s/%s: %s%s" % (r["feature"], r["cli"], r.get("detail", ""),
                                  ("  (evidence: %s)" % r["evidence"]) if r.get("evidence") else "")
            for r in results if r["status"] == FAIL]


def real_targets(real_home):
    """Real install targets: files are hashed, directories listed, before and after a run."""
    j = os.path.join
    files = [j(real_home, ".claude", "settings.json"), j(real_home, ".claude", "CLAUDE.md"),
             j(real_home, ".codex", "hooks.json"), j(real_home, ".codex", "config.toml"),
             j(real_home, ".codex", "AGENTS.md"), j(real_home, ".local", "bin", "session-notes")]
    dirs = [j(real_home, ".claude", "skills"), j(real_home, ".codex", "skills"),
            j(real_home, "Library", "LaunchAgents"), j(real_home, ".config", "session-notes")]
    return files, dirs


def snapshot(real_home):
    files, dirs = real_targets(real_home)
    snap = {}
    for f in files:
        try:
            with open(f, "rb") as fh:
                snap[f] = hashlib.sha256(fh.read()).hexdigest()
        except FileNotFoundError:
            snap[f] = None
        except OSError:
            snap[f] = "unreadable"
    for d in dirs:
        try:
            snap[d] = sorted(os.listdir(d))
        except OSError:
            snap[d] = None
    return snap


def compare_snapshots(before, after):
    return ["%s changed" % k for k in before if before[k] != after.get(k)]


def fatal_diffs(before, after, needles):
    """compare_snapshots, minus hashed FILES whose new content does not mention the sandbox or run
    token: a real settings.json churns under other live sessions, while an install that leaked
    into it would name the sandbox. Only a file present and readable both times can be benign; an
    appearing, disappearing or unreadable one, and any directory listing change, is fatal.
    -> (fatal, benign)."""
    fatal, benign = [], []
    for k in before:
        b, a = before[k], after.get(k)
        if b == a:
            continue
        if isinstance(b, list) or isinstance(a, list):
            fatal.append("%s changed" % k)
        elif b is None or a is None:
            fatal.append("%s %s" % (k, "appeared" if b is None else "disappeared"))
        elif b == "unreadable" or a == "unreadable":
            fatal.append("%s unreadable, cannot be judged" % k)
        else:
            try:
                with open(k, "rb") as fh:
                    data = fh.read()
            except OSError:
                fatal.append("%s unreadable, cannot be judged" % k)
                continue
            (fatal if any(n.encode() in data for n in needles if n) else benign).append("%s changed" % k)
    return fatal, benign


def scan_roots(real_home):
    """Where a leak from the sandbox would land: install targets, the session-notes state and
    stores (the bus and bcast ledgers are .jsonl), memory stores, skills. Whole transcript trees
    (~/.claude/projects/*/*.jsonl, ~/.codex/sessions) are left out because the parent session's own
    transcript legitimately prints sandbox paths; the memory stores under projects/ are in."""
    j = os.path.join
    roots = [j(real_home, ".claude", n) for n in ("settings.json", "CLAUDE.md", "skills", "session-notes",
                                                    "state", "skill-feedback")]
    roots.append(j(real_home, ".local", "state", "session-notes"))  # the state home (bus, registry, locks)
    roots += glob.glob(j(real_home, ".claude", "projects", "*", "memory"))
    roots += [j(real_home, ".codex", n) for n in ("hooks.json", "config.toml", "AGENTS.md", "rules",
                                                    "skills", "session-notes")]
    roots += [j(real_home, ".config", "session-notes"), j(real_home, ".local", "bin"),
              j(real_home, "Library", "LaunchAgents")]
    return roots


def scan_for_sandbox(real_home, needles, since, max_bytes=20_000_000):
    """Files under scan_roots, modified at or after `since`, that mention any of `needles`
    (.jsonl included: the bus and bcast ledgers are the likeliest leak targets)."""
    if isinstance(needles, str):
        needles = [needles]
    pats = [n.encode() for n in needles if n]
    hits = []
    for root in scan_roots(real_home):
        files = [root] if os.path.isfile(root) else [os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs]
        for p in files:
            try:
                st = os.stat(p)
                if st.st_mtime < since or st.st_size > max_bytes or not os.path.isfile(p):
                    continue
                with open(p, "rb") as fh:
                    data = fh.read()
                if any(x in data for x in pats):
                    hits.append(p)
            except OSError:
                pass
    return hits


def emdash_flagged(hook_stdout):
    """True when em_dash_guard's output is the flag (systemMessage + additionalContext)."""
    try:
        d = json.loads(hook_stdout)
    except ValueError:
        return False
    ctx = (d.get("hookSpecificOutput") or {}).get("additionalContext", "")
    return "em-dash guard" in (d.get("systemMessage") or "") and "EM-DASH GUARD" in ctx


# ---------------------------------------------------------------------------- watch mode helpers

def host_names():
    """The machine's short and full hostnames (names under 3 chars are too generic to scan for)."""
    names = set()
    for n in (socket.gethostname(), socket.gethostname().split(".")[0]):
        if n and len(n) >= 3:
            names.add(n)
    try:
        r = subprocess.run(["hostname", "-s"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and len(r.stdout.strip()) >= 3:
            names.add(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return sorted(names)


def _names(x):
    """A str or an iterable of str -> a de-duplicated list, empties dropped."""
    items = [x] if isinstance(x, str) else list(x or [])
    out = []
    for i in items:
        if i and i not in out:
            out.append(i)
    return out


def real_identity():
    """(home dirs, user names) of the REAL account. The passwd entry of the real uid comes first, so
    an unset or overridden USER/HOME cannot make a class vanish; the environment adds to it."""
    homes, names = [], []
    try:
        pw = pwd.getpwuid(os.getuid())
        homes.append(pw.pw_dir)
        names.append(pw.pw_name)
    except (KeyError, OSError):
        pass
    homes.append(os.path.expanduser("~"))
    names += [os.environ.get("USER", ""), os.environ.get("LOGNAME", "")]
    return _names(homes), _names(names)


def screen_needles(real_home, user, hosts, leak_terms, words=(), allow=()):
    """The screen guard's needles by class. A class with no needle is simply not scanned.
    `real_home` and `user` are a str or a list. `words` (compiled regexes) and `allow` (lowercase
    phrases) come from tests/leak_scan.py's reader, so a terms file means the same thing here."""
    return {"home": [h for h in _names(real_home) if h not in ("/", "")],
            "username": [u for u in _names(user) if len(u) >= 3],
            "hostname": list(hosts),
            "terms": [t for t in leak_terms if t],
            "words": list(words), "allow": [p for p in allow if p]}


def empty_classes(needles, want_terms=False):
    """Needle classes that would scan nothing; the watch run refuses to start with any of these."""
    out = [c for c in ("home", "username", "hostname") if not needles.get(c)]
    if want_terms and not (needles.get("terms") or needles.get("words")):
        out.append("terms")
    return out


def _screen_views(text):
    """The screen as read in rows, and with the row breaks removed: a needle that crosses the
    pane's right edge arrives as two fragments, and the viewer reads it across the wrap."""
    t = text or ""
    return [t, t.replace("\r", "").replace("\n", "")]


def screen_hits(text, needles):
    """Classes (never the matched text) of everything in `text` the guard forbids on screen."""
    return screen_hit_scan(text, needles)[0]


def screen_hit_scan(text, needles):
    """(classes, sources). `sources` maps a hit class to (needle class, 0-based index in that needle list) of the FIRST
    needle that matched: where to look, never the needle itself."""
    hits = []
    src = {}
    views = _screen_views(text)
    lows = [v.lower() for v in views]
    for cls in ("home", "username", "hostname"):
        for k, n in enumerate(needles.get(cls, [])):
            if any(n.lower() in low for low in lows):
                hits.append(cls)
                src[cls] = (cls, k)
                break
    allow = needles.get("allow", [])
    term_hit = False
    for k, rx in enumerate(needles.get("words", [])):
        if any(rx.search(v) for v in views):
            term_hit = True
            src["leak term"] = ("words", k)
            break
    for low in lows:
        for k, t in enumerate(needles.get("terms", [])):
            t = t.lower()
            i = low.find(t)
            while i != -1 and not term_hit:
                if not leak_scan_ref()._inside_allowed(low, i, i + len(t), allow):
                    term_hit = True
                    src["leak term"] = ("terms", k)
                i = low.find(t, i + 1)
    if term_hit:
        hits.append("leak term")
    if any(KEY_RE.search(v) for v in views):
        hits.append("key shaped string")
        src["key shaped string"] = ("key pattern", 0)
    return hits, src


def terms_file_line(path, kind, index):
    """0-based line number in the leak-terms file of the index-th `terms` (plain) or `words` (`w:`) entry, read by the
    rules leak_scan.load_terms uses; None when the file or the entry is not there."""
    n = -1
    try:
        with open(path) as fh:
            for ln, line in enumerate(fh):
                line = line.rstrip("\n").strip()
                if not line or line.startswith("#") or line.startswith("!"):
                    continue
                if line.startswith("w:"):
                    if kind == "words" and line[2:].strip():
                        n += 1
                elif kind == "terms":
                    n += 1
                if n == index:
                    return ln
    except OSError:
        return None
    return None


def guard_hits_dir(home=None):
    """A SIBLING of the state home, never under it: the isolation scan reads every file under
    ~/.local/state/session-notes for the sandbox's name, and a guard hit file holds pane text that often shows it."""
    return os.path.join(home or os.path.expanduser("~"), ".local", "state", "session-notes-dance", "guard-hits")


def write_guard_hit(text, hits, sources, pane, run, terms_path=None, home=None):
    """Keep what a guard hit saw, for diagnosis, in a PRIVATE file outside the repo and the sandbox (dir 0700, file 0600):
    the pane's full captured text, the hit classes, a UTC timestamp and, per class, which needle (class and index; for the
    leak terms the 0-based line of the terms file), never the needle. Returns the path, or None when it cannot be written."""
    d = guard_hits_dir(home)
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
        n = 0
        while os.path.exists(os.path.join(d, "%s-%d.txt" % (run, n))):
            n += 1
        path = os.path.join(d, "%s-%d.txt" % (run, n))
        lines = ["time: %s" % time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "pane: %s" % pane,
                 "classes: %s" % ", ".join(hits)]
        for cls in hits:
            kind, idx = sources.get(cls, ("?", 0))
            ln = terms_file_line(terms_path, kind, idx) if terms_path and kind in ("terms", "words") else None
            lines.append("source: %s -> needle class %s, index %d%s" % (
                cls, kind, idx, ", terms file line %d (0-based)" % ln if ln is not None else ""))
        lines += ["--- pane text ---", text]
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        os.chmod(path, 0o600)
        return path
    except OSError:
        return None


def leak_scan_ref():
    """tests/leak_scan.py, the one reader of the leak-terms file format (loaded by path)."""
    mod = sys.modules.get("_sn_leak_scan")
    if mod is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_sn_leak_scan", os.path.join(os.path.dirname(HERE), "leak_scan.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_sn_leak_scan"] = mod
        spec.loader.exec_module(mod)
    return mod


def load_leak_spec(path):
    """(terms, allow, words) from a leak-terms file, read by leak_scan.load_terms (`w:` word entries,
    `!` allowed phrases, comments)."""
    spec = leak_scan_ref().load_terms(path)
    if spec is None:
        raise Abort("--leak-terms: cannot read %s" % path)
    return spec


def load_leak_terms(path):
    """Plain term lines only, case kept (kept for callers of the old name; the guard uses load_leak_spec)."""
    with open(path, encoding="utf-8") as fh:
        return [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]


def tmux_socket_dir(environ=None):
    """The directory a bare `tmux -L name` uses for its sockets: $TMUX_TMPDIR (else /tmp)/tmux-<uid>."""
    environ = os.environ if environ is None else environ
    return os.path.join(environ.get("TMUX_TMPDIR") or "/tmp", "tmux-%d" % os.getuid())


def _stale_note(link):
    """Say what an existing `sn-watch` is: a dangling link, a link to a socket nothing answers on (a killed
    run's, its sandbox kept), or a live server. A dead socket that is not a link never gets here: it is cleared."""
    try:
        if os.path.islink(link) and not os.path.exists(link):
            return " (a dangling link left by a killed run: remove it with rm)"
        if stat.S_ISSOCK(os.stat(link).st_mode):
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(1)
            try:
                c.connect(link)
                return " (a tmux server answers on it: another `tmux -L sn-watch` is running)"
            except ConnectionRefusedError:
                return " (a link to a socket nothing answers on, left by a killed run: remove it with rm if it is not yours)"
            except OSError:
                return ""
            finally:
                c.close()
    except OSError:
        pass
    return ""


def _dead_socket(link):
    """True only for a real socket file (not a link) that refuses every connection: what a failed
    `tmux -L sn-watch attach` leaves behind with no server. A live server, a link, or anything else is False.
    A live server with a full accept queue also refuses, so it must refuse three times, 0.3 s apart."""
    try:
        if os.path.islink(link) or not stat.S_ISSOCK(os.lstat(link).st_mode):
            return False
    except OSError:
        return False
    for attempt in range(3):
        if attempt:
            time.sleep(0.3)
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(1)
        try:
            c.connect(link)
            return False
        except ConnectionRefusedError:
            pass
        except OSError:
            return False
        finally:
            c.close()
    return True


def clear_dead_socket(link):
    """Remove `link` when it is a dead socket (_dead_socket), with a note on stderr. -> True if removed.
    A tmux server started in the ~0.6 s between the probe and the remove would lose its socket: that
    needs a `tmux -L sn-watch` started by hand while a run starts, so it is accepted, not guarded."""
    if not _dead_socket(link):
        return False
    os.remove(link)
    print("removed a stale %s socket (nothing answered on it)" % link, file=sys.stderr)
    return True


def refuse_existing_socket(link):
    """Abort when anything named sn-watch is still there (after clear_dead_socket)."""
    if os.path.lexists(link):
        raise Abort("%s already exists%s; refusing to start a second watch run on top of it" % (link, _stale_note(link)))


def link_selftest_socket(sock_dir, target):
    """Make `tmux -L sn-watch` reach the sandbox server: symlink <sock_dir>/sn-watch -> target.
    A dead socket there (nothing answers on it) is removed first, with a note on stderr. Anything
    else named sn-watch refuses (Abort). -> True when sock_dir was created."""
    link = os.path.join(sock_dir, SOCKET_LABEL)
    clear_dead_socket(link)
    refuse_existing_socket(link)
    created = False
    if not os.path.isdir(sock_dir):
        os.makedirs(sock_dir, mode=0o700)
        created = True
    os.symlink(target, link)
    return created


def unlink_selftest_socket(sock_dir, target, created):
    """Remove the symlink only if it is still ours (points at `target`); drop sock_dir if we made it."""
    link = os.path.join(sock_dir, SOCKET_LABEL)
    try:
        if os.path.islink(link) and os.readlink(link) == target:
            os.remove(link)
    except OSError:
        pass
    if created:
        try:
            os.rmdir(sock_dir)
        except OSError:
            pass


def render_status(st, width=WATCH_W):
    """The three status rows for a status dict (the file the runner writes). -> [str, str, str]."""
    if st.get("phase") == "aborted":
        return ["Run aborted: %s" % st.get("note", ""), "", ""]
    head = "%s/%s \u00b7 %s \u00b7 claude %s \u00b7 codex %s" % (
        st.get("step", 0), st.get("total", 0), st.get("title", ""), st.get("claude", "idle"), st.get("codex", "idle"))
    counts = "pass %d   fail %d   skip %d" % (st.get("pass", 0), st.get("fail", 0), st.get("skip", 0))
    if st.get("paused"):
        counts += "   PAUSED (p to resume)"
    elif st.get("phase") == "done":
        counts += "   done (q to close)"
    hint = "Enter: next step (with --step)   p: pause   q: quit and clean up"
    if st.get("note"):  # a scenario's line to the viewer (the dance: "user types: yes"); aborted shows its own
        hint = st["note"]
    return [head[:width], counts[:width], hint[:width]]


def status_pane_main(status_path, fifo):
    """The status pane's whole job: redraw the status file, and forward Enter, p and q (as n, p, q)
    into the runner's FIFO. It never types into another pane."""
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = None
    try:
        old = termios.tcgetattr(fd)
        tty.setcbreak(fd)
    except (termios.error, OSError):
        old = None
    last, mtime = None, 0
    sys.stdout.write("\x1b[2J\x1b[?25l")
    try:
        while True:
            r, _, _ = select.select([fd], [], [], 0.25)
            if r:
                ch = os.read(fd, 1).decode("utf-8", "ignore")
                key = "n" if ch in ("\r", "\n") else ch if ch in ("p", "q") else ""
                if key:
                    try:
                        w = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                        os.write(w, key.encode())
                        os.close(w)
                    except OSError:
                        pass
            try:
                mt = os.stat(status_path).st_mtime_ns
            except OSError:
                continue
            if mt == mtime:
                continue
            mtime = mt
            try:
                with open(status_path, encoding="utf-8") as fh:
                    st = json.load(fh)
            except (OSError, ValueError):
                mtime = 0
                continue
            lines = render_status(st)
            if st.get("phase") == "done" and st.get("table"):
                lines = st["table"] + [""] + lines
            if lines != last:
                last = lines
                # no newline after the last row: on a 3-row pane it would scroll the first row away
                sys.stdout.write("\x1b[H" + "\r\n".join(ln + "\x1b[K" for ln in lines) + "\x1b[J")
                sys.stdout.flush()
    except (KeyboardInterrupt, OSError):
        pass
    finally:
        if old is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\x1b[?25h")


# ---------------------------------------------------------------------------- wt row (no CLI)

GH_STUB = r'''#!/usr/bin/env python3
# gh stub for the live selftest: records every call, answers from scenario.json. No network.
# `pr comment` appends to posted.jsonl, and the comments API returns scenario + posted comments,
# so a verdict posted by review.py is readable by wt merge.
import json, os, sys, time
here = os.path.dirname(os.path.realpath(__file__))  # realpath: the PATH entry is a symlink to this dir
args = sys.argv[1:]
with open(os.path.join(here, "gh-calls.jsonl"), "a") as fh:
    fh.write(json.dumps(args) + "\n")
try:
    sc = json.load(open(os.path.join(here, "scenario.json")))
except OSError:
    sc = {}
def posted():
    try:
        return [json.loads(x) for x in open(os.path.join(here, "posted.jsonl")).read().splitlines() if x.strip()]
    except OSError:
        return []
if args[:2] == ["auth", "token"]:
    print("faketoken")
elif args[:2] == ["pr", "list"]:
    print(json.dumps(sc.get("pr_list", [])))
elif args[:2] == ["pr", "create"]:
    print(sc.get("pr_url", "https://example.invalid/o/r/pull/7"))
elif args[:2] == ["pr", "view"]:
    print(json.dumps(sc.get("view", {})))
elif args[:2] == ["pr", "diff"]:
    sys.stdout.write(sc.get("diff", ""))
elif args[:2] == ["api", "user"]:
    print(sc.get("login", "tester"))
elif args[:1] == ["api"]:
    print(json.dumps(sc.get("comments", []) + posted()))
elif args[:2] == ["pr", "comment"] and "--body-file" in args:
    body = open(args[args.index("--body-file") + 1]).read()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    n = len(posted()) + 1
    with open(os.path.join(here, "posted.jsonl"), "a") as fh:
        fh.write(json.dumps({"id": 1000 + n, "body": body, "user": {"login": sc.get("login", "tester")},
                             "created_at": now, "updated_at": now}) + "\n")
    print("https://example.invalid/o/r/pull/7#issuecomment-%d" % (1000 + n))
elif args[:2] == ["pr", "merge"]:
    print("merged (stub)")
else:
    sys.stderr.write("gh stub: unhandled %r\n" % (args,))
    sys.exit(1)
'''


def git_env(home):
    return {"HOME": home, "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "LANG": "en_US.UTF-8"}


# What the Codex rules and AGENTS.md tell the agent to run by its bare name.
ALONE_COMMANDS = ("wt", "handoff_session", "session_peers", "bcast", "session_bus", "bus_nudge")


def alone_install_problems(home, claude_dir, bin_dir, repo, path):
    """After `install.sh --codex --yes --bin-dir <bin_dir>` on a machine with no Claude install:
    what is wrong. No Claude config dir may exist, and every command the Codex rules name must be
    a symlink to its bin/*.py AND be what PATH resolves first. [] = fine."""
    out = []
    if os.path.lexists(claude_dir):
        out.append("the Codex-only install created %s" % os.path.relpath(claude_dir, home))
    if os.path.lexists(os.path.join(home, ".claude")):
        out.append("the sandbox home has a .claude")
    for c in ALONE_COMMANDS:
        link = os.path.join(bin_dir, c)
        want = os.path.join(repo, "bin", c + ".py")
        if not (os.path.islink(link) and os.readlink(link) == want):
            out.append("%s is not a symlink to bin/%s.py in the bin dir" % (c, c))
        elif shutil.which(c, path=path) != link:
            out.append("%s does not resolve to the bin dir on PATH (got %s)" % (c, shutil.which(c, path=path)))
    return out


def tree_paths(root):
    out = []
    for dp, dn, fn in os.walk(root):
        out += [os.path.join(dp, x) for x in dn + fn]
    return sorted(out)


def sh(args, cwd, env, check=True, timeout=60):
    r = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError("%s failed rc=%d: %s" % (" ".join(args[:4]), r.returncode, (r.stderr or r.stdout)[-300:]))
    return r


def make_origin_repo(parent, name, env):
    """A local bare origin with one tracked file, plus a main checkout cloned from it."""
    bare, seed, main = (os.path.join(parent, n) for n in (name + "-origin.git", name + "-seed", name))
    sh(["git", "init", "-q", "--bare", "-b", "main", bare], parent, env)
    sh(["git", "clone", "-q", bare, seed], parent, env)
    # the others are the checkout rows' own: the Codex edit row's, and each CLI's shell-write file
    for tracked_name in ("tracked.txt", "tracked-codex.txt", "tracked-sh.txt", "tracked-codex-sh.txt"):
        with open(os.path.join(seed, tracked_name), "w") as fh:
            fh.write("original\n")
    sh(["git", "add", "."], seed, env)
    sh(["git", "commit", "-q", "-m", "seed", "--no-verify"], seed, env)
    sh(["git", "push", "-q", "origin", "HEAD:main"], seed, env)
    sh(["git", "clone", "-q", bare, main], parent, env)
    return main


WT_TEST_LAUNCH = (
    "import importlib.util, sys\n"
    "p, g = sys.argv[1], sys.argv[2]\n"
    "spec = importlib.util.spec_from_file_location('wt_under_test', p)\n"
    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
    "m.merge_consent.GRANTS_PATH_OVERRIDE = g\n"
    "sys.exit(m.main(sys.argv[3:]))\n")


def wt_row(wt_py, tmp):
    """wt new / pr / merge against a local bare origin with a stubbed gh. (status, detail)."""
    home = os.path.join(tmp, "wthome")
    os.makedirs(home, exist_ok=True)
    stubdir = os.path.join(tmp, "ghstub")
    os.makedirs(stubdir, exist_ok=True)
    gh = os.path.join(stubdir, "gh")
    with open(gh, "w") as fh:
        fh.write(GH_STUB)
    os.chmod(gh, 0o755)
    cfg = os.path.join(tmp, "wt.toml")
    with open(cfg, "w") as fh:
        fh.write('[wt]\ntoken_command = "echo faketoken"\nroot = "%s/wts"\n' % tmp)
    env = git_env(home)
    env.update(SESSION_NOTES_CONFIG=cfg, WT_GH=gh)
    try:
        main = make_origin_repo(tmp, "proj", env)
        # the grant file lives at a fixed path under the passwd home; the launcher points this
        # run at a temp path by patching the module constant in-process (no env var can)
        grants = os.path.join(tmp, "grants", "grants.json")
        wt = [sys.executable, "-c", WT_TEST_LAUNCH, wt_py, grants]
        r = sh(wt + ["new", "feat"], main, env)
        path = r.stdout.strip().splitlines()[-1]
        with open(os.path.join(path, "tracked.txt"), "a") as fh:
            fh.write("v2\n")
        sh(["git", "commit", "-qam", "change", "--no-verify"], path, env)
        r = sh(wt + ["pr", "--title", "t"], path, env, check=False)
        if r.returncode != 0:
            return FAIL, "wt pr failed rc=%d: %s" % (r.returncode, (r.stderr or r.stdout)[-200:])
        head = sh(["git", "rev-parse", "HEAD"], path, env).stdout.strip()
        view = {"number": 7, "headRefOid": head, "state": "OPEN", "url": "https://example.invalid/o/r/pull/7"}


        def grant(on):
            """The user's yes to `merge #7` for o/r, as hooks/merge_consent.py records it."""
            if os.path.exists(grants):
                os.remove(grants)
            if on:
                os.makedirs(os.path.dirname(grants), exist_ok=True)
                with open(grants, "w") as fh:
                    json.dump({"grants": [{"repo": "o/r", "pr": 7, "ts": time.time(), "prompt": "yes",
                                           "session": "s", "used": False}]}, fh)

        grant(True)

        def scenario(comments):
            with open(os.path.join(stubdir, "scenario.json"), "w") as fh:
                json.dump({"view": view, "login": "tester", "comments": comments}, fh)

        def comment(verdict, sha):
            return {"id": 1, "body": "Review verdict: %s %s\n\nfindings" % (verdict, sha),
                    "user": {"login": "tester"}, "created_at": "2026-01-01T00:00:01Z",
                    "updated_at": "2026-01-01T00:00:01Z"}

        scenario([])
        r1 = sh(wt + ["merge", "feat"], path, env, check=False)
        if r1.returncode != 6:  # stop here: a merge that went through may have removed the worktree
            return FAIL, "merge with no verdict: rc=%d (want 6): %s" % (r1.returncode, (r1.stderr or r1.stdout)[-160:])
        scenario([comment("APPROVE", "0" * 40)])
        r2 = sh(wt + ["merge", "feat"], path, env, check=False)
        if r2.returncode != 6:
            return FAIL, "merge with a stale-sha verdict: rc=%d (want 6)" % r2.returncode
        scenario([comment("APPROVE", head)])
        grant(False)
        r3a = sh(wt + ["merge", "feat", "--dry-run"], path, env, check=False)
        grant(True)
        r3 = sh(wt + ["merge", "feat", "--dry-run"], path, env, check=False)
        with open(os.path.join(stubdir, "gh-calls.jsonl")) as fh:
            calls = [json.loads(x) for x in fh.read().splitlines()]
        merged = [c for c in calls if c[:2] == ["pr", "merge"]]
        if r1.returncode != 6:
            return FAIL, "merge with no verdict: rc=%d (want 6): %s" % (r1.returncode, (r1.stderr or r1.stdout)[-160:])
        if r2.returncode != 6:
            return FAIL, "merge with a stale-sha verdict: rc=%d (want 6)" % r2.returncode
        if r3.returncode != 0 or "verdict gate passed" not in r3.stdout:
            return FAIL, "positive control (APPROVE at head) did not pass the gate: rc=%d %s" % (
                r3.returncode, (r3.stderr or r3.stdout)[-160:])
        if r3a.returncode != 0 or "no recorded yes for PR #7 in " not in r3a.stdout:
            return FAIL, "APPROVE at head with NO user grant (audit mode, #240) did not print the no-recorded-yes line with rc 0: rc=%d %s" % (
                r3a.returncode, (r3a.stderr or r3a.stdout)[-160:])
        if merged:
            return FAIL, "gh pr merge was called during a refused or dry-run merge: %r" % merged
        if not any(c[:2] == ["pr", "create"] for c in calls):
            return FAIL, "wt pr never called gh pr create"
        return PASS, "no verdict rc6, stale sha rc6, APPROVE without a grant rc0 with the no-recorded-yes line (audit mode), APPROVE with a grant passes the gate, no pr merge call"
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return FAIL, "wt row error: %s" % exc


# ---------------------------------------------------------------------------- selftest

def selftest():
    fails = []

    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + detail))
        if not cond:
            fails.append(name)

    longkey = "sk-" + "ant-api03-abcDEF_123-456*xyzXYZ789"
    check("redact: key-shaped string", longkey not in redact("key %s here" % longkey) and "sk-REDACTED" in redact(longkey))
    check("redact: task-list and ask-me survive", redact("task-list ask-me risk-free") == "task-list ask-me risk-free")
    _SECRETS.append("opaqueSecretValue99")
    check("redact: the exact fetched key value", "opaqueSecretValue99" not in redact("x opaqueSecretValue99 y"))
    _SECRETS.pop()

    # boot: the clock must be a real, current [now: ...] stamp
    nowdt = datetime(2026, 11, 22, 14, 51)
    check("clock: current stamp passes", clock_ok("RULES=x NOW=now: Sun 2026-11-22 14:53 PST", nowdt))
    check("clock: NEGATIVE control, bare date fails", not clock_ok("NOW=Sun 2026-11-22", nowdt))
    check("clock: NEGATIVE control, stale time fails", not clock_ok("NOW=Sun 2026-11-22 13:00 PST", nowdt))
    check("clock: NEGATIVE control, no NOW fails", not clock_ok("2026-11-22 14:51", nowdt))
    check("clock stamp: a plain reply carrying the date, time and zone passes",
          clock_stamp_ok("The first heading is Standing rules (session-notes). My clock line says [now: Sun 2026-11-22 14:53 PST].", nowdt))
    check("clock stamp: the ISO date with a T and a comma both pass",
          clock_stamp_ok("2026-11-22T14:50", nowdt) and clock_stamp_ok("2026-11-22, 14:52 PST", nowdt))
    check("clock stamp: NEGATIVE control, a bare date fails", not clock_stamp_ok("It is 2026-11-22 today.", nowdt))
    check("clock stamp: NEGATIVE control, a stale time fails", not clock_stamp_ok("[now: Sun 2026-11-22 13:00 PST]", nowdt))
    check("clock stamp: NEGATIVE control, no stamp fails", not clock_stamp_ok("Standing rules (session-notes)", nowdt))
    check("clock stamp: a stale stamp does not hide a current one later in the reply",
          clock_stamp_ok("earlier 2026-11-22 09:00, now 2026-11-22 14:51 PST", nowdt))

    # boot: a tool call while answering fails the row (take 2: Claude ran `id` and put the account on screen)
    _tt = tempfile.mkdtemp()
    try:
        with open(os.path.join(_tt, "c.jsonl"), "w") as _fh:
            _fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "q"}}) + "\n")
            _fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Standing rules"}]}}) + "\n")
        check("boot tools: a text-only Claude answer records no tool call", transcript_tool_calls(_tt) == [])
        with open(os.path.join(_tt, "c.jsonl"), "a") as _fh:
            _fh.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "id"}}]}}) + "\n")
        with open(os.path.join(_tt, "x.jsonl"), "w") as _fh:
            _fh.write(json.dumps({"type": "response_item", "payload": {"type": "function_call", "name": "shell",
                                                                         "arguments": json.dumps({"command": ["date"]})}}) + "\n")
            _fh.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                                         "content": [{"type": "output_text", "text": "x"}]}}) + "\n")
        check("boot tools: a Claude Bash call and a Codex shell call are both reported",
              transcript_tool_calls(_tt) == ["Bash: id", "date"], str(transcript_tool_calls(_tt)))
    finally:
        shutil.rmtree(_tt, ignore_errors=True)
    check("boot question: asks for an answer from the start-of-session context, without running anything",
          "without running anything" in Live.BOOT_Q)

    # boot row, headless (CI) path: one prompt per CLI, judged on its stdout. The heading it expects is the one
    # bin/rules_block.py writes for each agent (Claude: the @import heading; Codex: rules/core.md's own first line).
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("_sn_rules_block", os.path.join(os.path.dirname(HERE), "..", "bin", "rules_block.py"))
    _rb = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_rb)
    with open(os.path.join(os.path.dirname(HERE), "..", "rules", "core.md"), encoding="utf-8") as _fh:
        _core_first = _fh.readline().strip()
    check("boot heading: the Claude import heading and the Codex block (core.md's first line) both carry it",
          Live.BOOT_HEADING in _rb.CLAUDE_HEADING and _core_first == "# " + Live.BOOT_HEADING
          and "\n\n---\n\n" + _core_first in _rb.render(os.path.join(os.path.dirname(HERE), "..")),
          "%r %r" % (_rb.CLAUDE_HEADING, _core_first))
    hl = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False))
    try:
        _stamp = time.strftime("%Y-%m-%d %H:%M PST")
        _good = "%s, and my clock line says [now: Mon %s]" % (Live.BOOT_HEADING, _stamp)
        _asked = []
        _out = {"v": ""}
        hl.turn = lambda cli, prompt, *a, **k: (_asked.append((cli, prompt)), subprocess.CompletedProcess([], 0, _out["v"], ""))[1]
        _out["v"] = _good
        _c = hl.row_boot("claude")[0]
        _out["v"] = _good + " The marker is CODEXMARK" + hl.tok
        _x = hl.row_boot("codex")[0]
        check("boot headless: Claude passes on the heading and a stamp; Codex is asked the marker in the same prompt and passes on it",
              _c == PASS and _x == PASS and _asked[0][1] == Live.BOOT_Q and _asked[1][1] == Live.BOOT_Q + " " + Live.BOOT_MARK_Q, str(_asked))
        _out["v"] = _good
        check("boot headless: NEGATIVE control, a Codex reply without the marker FAILs", hl.row_boot("codex")[0] == FAIL)
        _out["v"] = "My first heading is Overview, [now: Mon %s] CODEXMARK%s" % (_stamp, hl.tok)
        check("boot headless: NEGATIVE control, a reply without the standing rules heading FAILs both",
              hl.row_boot("claude")[0] == FAIL and hl.row_boot("codex")[0] == FAIL)
    finally:
        shutil.rmtree(hl.root, ignore_errors=True)

    # reflect (codex): only an executed commit CALL paired with its release output counts
    def rollout(d, name, *items):
        with open(os.path.join(d, name), "w") as fh:
            for it in items:
                fh.write(json.dumps({"type": "response_item", "payload": it}) + "\n")

    commit_js = 'text(await tools.exec_command({cmd:"python3 /x/repo/bin/codex_save.py commit"}))\n'
    stage_js = ("const r=await tools.exec_command({cmd:`SESSION_NOTES_AGENT=codex python3 /x/repo/bin/codex_save.py "
                "stage --store global --file f.md <<'EOF'\nit was committed\nEOF`})\n")
    out_text = lambda t: [{"type": "input_text", "text": t}]
    release = '{"output":"wrote f.md\\nreleased the reflect lock\\n"}'
    adapter = "run: python3 $SESSION_NOTES/bin/codex_save.py commit"
    with tempfile.TemporaryDirectory() as d:
        rollout(d, "a.jsonl",
                {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": "text(await tools.exec_command({cmd:\"cat ADAPTER.md\"}))\n"},
                {"type": "custom_tool_call_output", "call_id": "c1", "output": out_text(adapter + " released the reflect lock")})
        check("commit proof: NEGATIVE control (a), a skill file's output quoting the command is not execution",
              not codex_commit_proven(d))
    with tempfile.TemporaryDirectory() as d:
        rollout(d, "b.jsonl",
                {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": stage_js},
                {"type": "custom_tool_call_output", "call_id": "c1", "output": out_text("staged " + release)})
        check("commit proof: NEGATIVE control (b), a stage call whose heredoc says committed does not match",
              not codex_commit_proven(d))
    with tempfile.TemporaryDirectory() as d:
        rollout(d, "c.jsonl",
                {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": commit_js},
                {"type": "custom_tool_call_output", "call_id": "c1", "output": out_text("python3: warning only")})
        check("commit proof: NEGATIVE control (c), a commit call without the release line fails",
              not codex_commit_proven(d))
    with tempfile.TemporaryDirectory() as d:
        rollout(d, "d.jsonl",
                {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": commit_js},
                {"type": "custom_tool_call_output", "call_id": "c1", "output": out_text(release)})
        check("commit proof (d): custom_tool_call commit + paired release output passes", codex_commit_proven(d))
    var_js = 'let p="/x/repo/bin/codex_save.py"; let r=await tools.exec_command({cmd:`python3 ${p} commit`});'
    with tempfile.TemporaryDirectory() as d:
        rollout(d, "dv.jsonl",
                {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": var_js},
                {"type": "custom_tool_call_output", "call_id": "c1", "output": out_text(release)})
        check("commit proof (d): a ${p} template bound to the codex_save path passes", codex_commit_proven(d))
    for bad, why in ((var_js.replace('let p=', 'let q='), "an unbound ${p}"),
                     (var_js.replace('commit`', 'stage`'), "a bound ${p} running stage"),
                     ('let p="/x/repo/bin/other.py"; ' + var_js[len('let p="/x/repo/bin/codex_save.py"; '):], "${p} bound to another script"),
                     ('let p="/x/a/bin/codex_save.py"; ' + var_js, "${p} bound twice")):
        with tempfile.TemporaryDirectory() as d:
            rollout(d, "dn.jsonl",
                    {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": bad},
                    {"type": "custom_tool_call_output", "call_id": "c1", "output": out_text(release)})
            check("commit proof: NEGATIVE control, %s fails" % why, not codex_commit_proven(d))
    with tempfile.TemporaryDirectory() as d:
        rollout(d, "e.jsonl",
                {"type": "function_call", "call_id": "c2", "name": "shell",
                 "arguments": json.dumps({"command": ["/bin/zsh", "-lc", "python3 /x/repo/bin/codex_save.py commit"]})},
                {"type": "function_call_output", "call_id": "c2", "output": release})
        check("commit proof (d): function_call commit + paired release output passes", codex_commit_proven(d))
    with tempfile.TemporaryDirectory() as d:
        rollout(d, "f.jsonl",
                {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": commit_js},
                {"type": "custom_tool_call_output", "call_id": "other", "output": out_text(release)})
        check("commit proof: NEGATIVE control, a release line paired with a different call_id fails",
              not codex_commit_proven(d))

    # hook-path check: positive control, and NEGATIVE control (a copy naming a missing file goes red)
    with tempfile.TemporaryDirectory() as d:
        d = os.path.realpath(d)
        os.makedirs(os.path.join(d, "repo", "hooks"))
        with open(os.path.join(d, "repo", "hooks", "a.py"), "w") as fh:
            fh.write("")

        def doc(cmd):
            return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]}}

        check("hookpath: present script is clean",
              check_hook_paths(hook_commands(doc("python3 %s/repo/hooks/a.py" % d)), d) == [])
        pb = check_hook_paths(hook_commands(doc("python3 %s/deleted-worktree/hooks/a.py" % d)), d)
        check("hookpath: NEGATIVE control, missing script reported", len(pb) == 1 and "deleted-worktree" in pb[0], str(pb))
        check("hookpath: ~ expands against home", len(check_hook_paths(["python3 ~/nothere/x.py"], d)) == 1)
        launcher = os.path.join(d, "session-notes")
        with open(launcher, "w") as fh:
            fh.write("#!/bin/sh\n")
        cx = lambda name: ["SESSION_NOTES_AGENT=codex %s hook %s" % (launcher, name)]
        check("hookpath: launcher + existing hook is clean",
              check_hook_paths(cx("a"), d, lambda p: os.path.join(d, "repo")) == [])
        check("hookpath: launcher naming a missing hook is reported",
              len(check_hook_paths(cx("zzz"), d, lambda p: os.path.join(d, "repo"))) == 1)
        check("hookpath: launcher pointing at a deleted checkout is reported",
              len(check_hook_paths(cx("a"), d, lambda p: os.path.join(d, "gone"))) == 1)
        check("hookpath: NEGATIVE control, unparseable command is a problem",
              check_hook_paths(["python3 'unterminated"], d) == ["cannot resolve hook path: python3 'unterminated"])
        check("hookpath: NEGATIVE control, a command naming no path is a problem",
              len(check_hook_paths(["echo hi"], d)) == 1)
        check("hookpath: missing launcher is reported",
              len(check_hook_paths(["SESSION_NOTES_AGENT=codex %s/nope/session-notes hook a" % d], d)) == 1)

    # transcripts: assistant text only
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "a.jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "USERONLY"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant",
                                 "content": [{"type": "text", "text": "ASSISTANTTOK"}]}}) + "\n")
            fh.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                 "content": [{"type": "output_text", "text": "CODEXTOK"}]}}) + "\n")
        t = transcript_text(d)
        check("transcript: assistant text found (claude + codex shapes)", "ASSISTANTTOK" in t and "CODEXTOK" in t)
        check("transcript: user text excluded", "USERONLY" not in t)

    # em dash guard: red and green through the real hook
    guard = os.path.join(SRC_REPO, "hooks", "em_dash_guard.py")
    if os.path.isfile(guard):
        def run_guard(text):
            p = {"tool_name": "Write", "tool_input": {"file_path": "/tmp/x/note.md", "content": text}}
            return subprocess.run([sys.executable, guard], input=json.dumps(p), capture_output=True, text=True).stdout
        check("emdash: dash flagged", emdash_flagged(run_guard("a %s b" % EM)))
        check("emdash: NEGATIVE control, clean text is silent", not emdash_flagged(run_guard("a - b")))
        check("emdash: empty output is not a flag", not emdash_flagged(""))

    # real-dirs guard: snapshot/compare and the leak scan go red on a change / a mention
    with tempfile.TemporaryDirectory() as h:
        os.makedirs(os.path.join(h, ".claude", "skills"))
        with open(os.path.join(h, ".claude", "settings.json"), "w") as fh:
            fh.write("{}")
        t0 = time.time() - 1
        s0 = snapshot(h)
        check("realdirs: unchanged -> no diff", compare_snapshots(s0, snapshot(h)) == [])
        needles = ["sn-live-ZZZ", "TOK12345"]
        check("realdirs: no mention -> clean", scan_for_sandbox(h, needles, t0) == [])
        with open(os.path.join(h, ".claude", "settings.json"), "w") as fh:
            fh.write('{"x":1}')
        os.makedirs(os.path.join(h, ".claude", "skills", "new"))
        os.makedirs(os.path.join(h, ".codex", "skills", "newx"))
        check("realdirs: NEGATIVE control, changed file and new skills (claude, codex) reported",
              len(compare_snapshots(s0, snapshot(h))) == 3)
        fat, ben = fatal_diffs(s0, snapshot(h), needles)
        check("realdirs: a changed file without a sandbox mention is benign, new skill dirs are fatal",
              len(fat) == 2 and len(ben) == 1, str((fat, ben)))
        with open(os.path.join(h, ".claude", "settings.json"), "w") as fh:
            fh.write('{"x":"/private/tmp/sn-live-ZZZ/home"}')
        fat, ben = fatal_diffs(s0, snapshot(h), needles)
        check("realdirs: NEGATIVE control, a changed file that names the sandbox is fatal",
              len(fat) == 3 and not ben, str((fat, ben)))
        with open(os.path.join(h, ".claude", "settings.json"), "w") as fh:
            fh.write('{"x":2}')
        bus = os.path.join(h, ".local", "state", "session-notes", "shared", "session-bus")
        os.makedirs(bus)
        with open(os.path.join(bus, "bus.jsonl"), "w") as fh:
            fh.write(json.dumps({"from": "x", "text": "sent TOK12345"}) + "\n")
        check("realdirs: NEGATIVE control, a planted bus.jsonl line with the run token is found",
              scan_for_sandbox(h, needles, t0) == [os.path.join(bus, "bus.jsonl")])
        mem = os.path.join(h, ".claude", "projects", "-x", "memory")
        os.makedirs(mem)
        with open(os.path.join(mem, "m.md"), "w") as fh:
            fh.write("/private/tmp/sn-live-ZZZ/home")
        check("realdirs: NEGATIVE control, a memory-store file naming the sandbox is found",
              len(scan_for_sandbox(h, needles, t0)) == 2)
        tr = os.path.join(h, ".claude", "projects", "-x")
        with open(os.path.join(tr, "t.jsonl"), "w") as fh:
            fh.write("TOK12345 in a parent transcript")
        check("realdirs: a transcript outside the stores is not scanned", len(scan_for_sandbox(h, needles, t0)) == 2)
        check("realdirs: files older than the run are ignored", scan_for_sandbox(h, needles, time.time() + 100) == [])

    # real-dirs: presence flips and unreadable files are fatal, never benign
    with tempfile.TemporaryDirectory() as h:
        os.makedirs(os.path.join(h, ".claude"))
        sj = os.path.join(h, ".claude", "settings.json")
        with open(sj, "w") as fh:
            fh.write("{}")
        before = snapshot(h)
        os.remove(sj)
        fat, ben = fatal_diffs(before, snapshot(h), ["sn-live-ZZZ"])
        check("realdirs: NEGATIVE control, a deleted target is fatal", len(fat) == 1 and not ben and "disappeared" in fat[0], str((fat, ben)))
        fat, ben = fatal_diffs(snapshot(h), {**snapshot(h), sj: "x" * 64}, ["sn-live-ZZZ"])
        check("realdirs: NEGATIVE control, a created target is fatal", len(fat) == 1 and not ben and "appeared" in fat[0], str((fat, ben)))
        with open(sj, "w") as fh:
            fh.write("{}")
        before = snapshot(h)
        with open(sj, "w") as fh:
            fh.write('{"changed":1}')
        os.chmod(sj, 0)
        try:
            after = snapshot(h)
            if os.access(sj, os.R_OK):
                # Root (e.g. a CI container) reads mode-0 files, so chmod cannot make one
                # unreadable there; feed fatal_diffs the snapshot an unreadable file gives.
                after[sj] = "unreadable"
            fat, ben = fatal_diffs(before, after, ["sn-live-ZZZ"])
            check("realdirs: NEGATIVE control, an unreadable target is fatal", len(fat) == 1 and not ben and "unreadable" in fat[0], str((fat, ben)))
        finally:
            os.chmod(sj, 0o600)
        fat, ben = fatal_diffs(before, snapshot(h), ["sn-live-ZZZ"])
        check("realdirs: a readable changed file with no needle is benign", not fat and len(ben) == 1, str((fat, ben)))

    # a rejected Codex login is a FAIL on every Codex row, not a SKIP
    live = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False))
    try:
        live.have["codex"], live.login_failed = False, True
        live.do("boot", "codex", lambda cli: (PASS, "", None), "codex")
        r0 = live.results[0] if live.results else {}
        check("codex login failed: row is FAIL naming it", r0.get("status") == FAIL and r0.get("detail") == "codex login failed", str(r0))
        live.results.clear()
        live.login_failed = False
        live.why["codex"] = "keychain item missing"
        live.do("boot", "codex", lambda cli: (PASS, "", None), "codex")
        check("missing keychain item: row is SKIP", live.results[0]["status"] == SKIP, str(live.results))
    finally:
        shutil.rmtree(live.root, ignore_errors=True)

    # teardown always runs: interrupted go() must still wipe the Codex auth.json
    ns = argparse.Namespace(only=None, feature=None, keep=False, selftest=False)
    live = Live(ns)
    try:
        auth = os.path.join(live.codex_dir, "auth.json")
        with open(auth, "w") as fh:
            fh.write("{}")

        def boom():
            raise KeyboardInterrupt()

        live.go = boom
        root = live.root
        _res, _lines, _kept = execute(live)
        check("teardown: auth.json removed when go() raises KeyboardInterrupt", not os.path.exists(auth))
        check("teardown: sandbox removed after an interrupt", not os.path.exists(root) or _kept == root)
        check("teardown: an interrupted run is reported FAIL", any(r["status"] == FAIL for r in _res))
    finally:
        shutil.rmtree(live.root, ignore_errors=True)

    # table
    res = [{"feature": "boot", "title": "boot", "cli": "claude", "status": PASS, "detail": ""},
           {"feature": "boot", "title": "boot", "cli": "codex", "status": FAIL, "detail": "no marker", "evidence": "/x"},
           {"feature": "wt", "title": "wt", "cli": "both", "status": SKIP, "detail": "not landed"}]
    tbl = render_table(res)
    check("table: renders statuses", "PASS" in tbl and "FAIL" in tbl and "SKIP (not landed)" in tbl, tbl)
    check("table: one FAIL line with evidence", fail_lines(res) == ["FAIL boot/codex: no marker  (evidence: /x)"])

    # wt row: the real wt.py, a local bare origin, a stub gh
    wt_py = os.path.join(SRC_REPO, "bin", "wt.py")
    with tempfile.TemporaryDirectory() as d:
        st, detail = wt_row(wt_py, os.path.realpath(d))
        check("wt: refuses without APPROVE, passes with it (no grant: audit mode, #240)", st == PASS, detail)
        # red path: a wt.py whose gate always passes must make the row FAIL
        broken = os.path.join(d, "wt_broken.py")
        with open(wt_py) as fh:
            src = fh.read()
        sentinel = "    ordered = sorted(comments"
        check("wt: sentinel for the red-path mutation exists once", src.count(sentinel) == 1)
        with open(broken, "w") as fh:
            fh.write(src.replace(sentinel, "    return True, 'mutated'\n" + sentinel, 1))
        sys.path_importer_cache.clear()
        shutil.copytree(os.path.join(SRC_REPO, "bin"), os.path.join(d, "binc"))
        shutil.copytree(os.path.join(SRC_REPO, "hooks"), os.path.join(d, "hooks"))
        shutil.copy(broken, os.path.join(d, "binc", "wt.py"))
        r2 = os.path.join(d, "r2")
        os.makedirs(r2)
        st2, detail2 = wt_row(os.path.join(d, "binc", "wt.py"), os.path.realpath(r2))
        check("wt: NEGATIVE control, a gate that always passes is reported FAIL at the merge gate",
              st2 == FAIL and "merge with no verdict" in detail2 and "rc=0" in detail2, detail2)
    # ---- watch mode: chapter titles, screen guard, socket link, keys, status file, layout ----
    check("titles: every feature has one", set(CHAPTERS) == {f for f, _, _ in FEATURES}, str(set(CHAPTERS) ^ {f for f, _, _ in FEATURES}))
    check("titles: none has a dash, over 8 words or jargon", all(not title_problems(t) for t in CHAPTERS.values()),
          str({k: title_problems(t) for k, t in CHAPTERS.items() if title_problems(t)}))
    # ---- shared-store row (offline: fake agents that resolve stores through the repo's own notes_config) ----
    check("shared: the three chapter titles pass title_problems",
          all(not title_problems(CHAPTERS[f]) for f in SHARED_IDS), str({f: title_problems(CHAPTERS[f]) for f in SHARED_IDS}))
    fake_res = [{"feature": "shared", "title": "x", "cli": "codex", "status": PASS, "detail": ""},
                {"feature": "shared_back", "title": "x", "cli": "claude", "status": PASS, "detail": ""},
                {"feature": "shared_ctl", "title": "x", "cli": "codex", "status": FAIL, "detail": "leak"}]
    shared_tbl = render_table(fake_res, pane_rows=PANE_ROWS)
    check("shared: the summary table has both directions and the control",
          all(t in shared_tbl for t in ("shared memory, Claude to Codex", "shared memory, Codex to Claude",
                                        "shared memory control, not opted in")), shared_tbl)
    check("shared: the control FAIL shows in the table and the directions sit in the reader's column",
          shared_tbl.count("FAIL") == 1 and shared_tbl.count("PASS") == 2
          and next(l for l in shared_tbl.splitlines() if "Claude to Codex" in l).rstrip().endswith("PASS")
          and next(l for l in shared_tbl.splitlines() if "Codex to Claude" in l).split("(pane)")[1].split()[0] == "PASS", shared_tbl)
    check("shared: --feature shared selects all three rows",
          all(Live(argparse.Namespace(only=None, feature={"shared"}, keep=False, selftest=False)).want(f) for f in SHARED_IDS)
          and not Live(argparse.Namespace(only=None, feature={"boot"}, keep=False, selftest=False)).want("shared"))

    def shared_rig(feature={"shared"}):
        lv = Live(argparse.Namespace(only=None, feature=feature, keep=False, selftest=False))
        lv.repo = SRC_REPO
        lv.have = {"claude": True, "codex": True}
        lv.seed_shared()
        return lv

    def fake_agents(lv, leak_control=False, drop_save=None):
        """Fake agents: a save lands in the store the repo's resolver gives that agent for the folder;
        a new session answers with the marker iff ITS resolved store holds it (what boot load does)."""
        def turn(cli, prompt, log, timeout, name, cwd=None, until=None, tools=None, budget="0.60", sandbox="workspace-write"):
            m = re.search(r"in-flight item is (\w+)", prompt)
            if m:
                if drop_save == cli:
                    return subprocess.CompletedProcess([], 0, "", "")
                store = lv.scope_store(cwd, cli)
                os.makedirs(store, exist_ok=True)
                with open(os.path.join(store, "RESUME.md"), "a") as fh:
                    fh.write("- in flight: %s\n" % m.group(1))
                if cli == "codex":  # the rollout a real Codex save leaves: the commit call and its release output
                    d = os.path.join(lv.codex_dir, "sessions", "2026")
                    os.makedirs(d, exist_ok=True)
                    with open(os.path.join(d, "r-%s.jsonl" % m.group(1)), "w") as fh:
                        fh.write(json.dumps({"type": "message", "text": m.group(1)}) + "\n")
                        fh.write(json.dumps({"type": "function_call", "call_id": "c1",
                                             "arguments": json.dumps({"command": ["python3", "/r/bin/codex_save.py", "commit"]})}) + "\n")
                        fh.write(json.dumps({"type": "function_call_output", "call_id": "c1",
                                             "output": "codex_save: released the reflect lock"}) + "\n")
                return subprocess.CompletedProcess([], 0, "saved", "")
            held = ""
            for f in glob.glob(os.path.join(lv.scope_store(cwd, cli), "*.md")):
                with open(f) as fh:
                    held += fh.read()
            if leak_control and cwd == lv.shared["ctl_root"]:
                held += " " + lv.shared["m_ct"]
            return subprocess.CompletedProcess([], 0, "Last in-flight: " + (held.strip() or "nothing recorded"), "")
        lv.turn = turn

    lvs = shared_rig()
    try:
        sh = lvs.shared
        with open(lvs.cfg) as fh:
            cfg_t = fh.read()
        parsed = _notes_config().parse_toml(cfg_t)
        scopes = {x["name"]: x for x in parsed.get("scopes", [])}
        check("shared: the sandbox config opts in the shared scope and not the control scope",
              sh["err"] is None and scopes.get("shared-scope", {}).get("shared_store") is True
              and "shared_store" not in scopes.get("control-scope", {"shared_store": 1}), str((sh["err"], scopes)))
        check("shared: the Claude settings line came from `shared_store.py settings-line` and points at the shared store",
              json.load(open(os.path.join(sh["root"], ".claude", "settings.local.json"))).get("autoMemoryDirectory", "").replace("~", lvs.home, 1) == sh["store"]
              and "RESUME.md" in open(os.path.join(sh["root"], "CLAUDE.md")).read(), str(sh))
        check("shared: the control scope has no Claude settings and its two agents resolve to separate private stores",
              not os.path.exists(os.path.join(sh["ctl_root"], ".claude")) and sh["ctl_claude"] != sh["ctl_codex"]
              and sh["store"] not in (sh["ctl_claude"], sh["ctl_codex"]))
        check("shared: every written path is under the sandbox (the real home never named; all but the config under the sandbox HOME)",
              all(w.startswith(lvs.root + os.sep) for w in sh["written"])
              and all(w.startswith(lvs.home + os.sep) for w in sh["written"] if w != lvs.cfg)
              and not any(lvs.real_home + os.sep in w + os.sep and not w.startswith(lvs.root) for w in sh["written"])
              and all(x.startswith(lvs.home + os.sep) for x in (sh["root"], sh["ctl_root"], sh["store"], sh["ctl_claude"], sh["ctl_codex"])),
              str(sh["written"]))
        fake_agents(lvs)
        outs = [lvs.row_shared_cx(), lvs.row_shared_xc(), lvs.row_shared_ctl()]
        check("shared: with fake agents that resolve stores honestly, both directions and the control PASS",
              [o[0] for o in outs] == [PASS, PASS, PASS], str(outs))
        check("shared: the marker landed in the shared store file and in neither private path",
              len(lvs.marker_files(sh["store"], sh["m_cx"])) == 1 and not lvs.marker_files(sh["old_codex"], sh["m_cx"])
              and not lvs.marker_files(sh["old_claude"], sh["m_xc"]), str(outs))
        # NEGATIVE controls, each proven red
        fake_agents(lvs, leak_control=True)
        st, det, _ = lvs.row_shared_ctl()
        check("shared: NEGATIVE control, a marker that shows up in the control scope's Codex answer FAILs the row",
              st == FAIL and "CONTROL LEAK" in det, det)
        lvs.shared["m_cx"] = "SHAREDCX2" + lvs.tok
        fake_agents(lvs, drop_save="claude")
        st, det, _ = lvs.row_shared_cx()
        check("shared: NEGATIVE control, a Claude save that never lands FAILs the Claude to Codex row", st == FAIL and "no file under" in det, det)
        fake_agents(lvs)
        lvs.shared["m_xc"] = "SHAREDXC2" + lvs.tok
        lvs.shared["store"] = lvs.shared["old_claude"]  # pretend the scope never opted in: the check on the store file must trip
        st, det, _ = lvs.row_shared_xc()
        check("shared: NEGATIVE control, saves that land outside the shared store FAIL the Codex to Claude row at the save check",
              st == FAIL and "no file under" in det, det)
    finally:
        shutil.rmtree(lvs.root, ignore_errors=True)
    # a scope that is NOT opted in resolves two private stores: the Claude to Codex row cannot pass on it
    lvs = shared_rig()
    try:
        with open(lvs.cfg) as fh:
            t = fh.read()
        with open(lvs.cfg, "w") as fh:
            fh.write(t.replace("shared_store = true", "shared_store = false"))
        fake_agents(lvs)
        st, det, _ = lvs.row_shared_cx()
        check("shared: NEGATIVE control, with shared_store off the row FAILs (Codex cannot see Claude's save)",
              st == FAIL and "no file under" in det, det)
    finally:
        shutil.rmtree(lvs.root, ignore_errors=True)
    # ---- shared rows, review round 1: own-reply judging, detail-text negatives, login, nothing usable ----
    def shared_new_rollout(lv, cli, text, name):
        d = os.path.join(os.path.join(lv.codex_dir, "sessions") if cli == "codex" else os.path.join(lv.claude_dir, "projects"), "r%s" % name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "%s.jsonl" % name), "w") as fh:
            fh.write(json.dumps({"role": "assistant", "content": text}) + "\n")

    replies = []

    def watch_agents(lv, reader_reply):
        """fake_agents plus watch mode: the reader writes its reply as a NEW rollout (None: it stays silent
        and returns rc 0, as a pane that drew its composer and never answered)."""
        fake_agents(lv)
        inner = lv.turn
        def turn(cli, prompt, log, timeout, name, cwd=None, until=None, tools=None, budget="0.60", sandbox="workspace-write"):
            if "in-flight item is" in prompt:
                return inner(cli, prompt, log, timeout, name, cwd=cwd, until=until, tools=tools, budget=budget, sandbox=sandbox)
            if reader_reply is not None:
                replies.append(1)
                shared_new_rollout(lv, cli, reader_reply, "reply-%s-%d" % (name, len(replies)))
            return subprocess.CompletedProcess([], 0, "", "")
        lv.turn = turn

    lvs = shared_rig()
    try:
        lvs.watch = True
        lvs.wait_idle = lambda *a, **k: True
        shared_new_rollout(lvs, "codex", "an earlier session spoke", "earlier")  # earlier rows' text is never the control's
        watch_agents(lvs, None)
        st, det, _ = lvs.row_shared_ctl()
        check("shared: NEGATIVE control, watch mode with a silent control reader FAILs (earlier sessions' text is not its reply)",
              st == FAIL and "no answer" in det, str((st, det)))
        watch_agents(lvs, "nothing recorded")
        st, det, _ = lvs.row_shared_ctl()
        check("shared: watch mode, a control reader that answers without the marker PASSes", st == PASS, str((st, det)))
        watch_agents(lvs, "in flight: " + lvs.shared["m_ct"])
        st, det, _ = lvs.row_shared_ctl()
        check("shared: NEGATIVE control, watch mode, the marker in the control reader's own reply FAILs as a leak",
              st == FAIL and "CONTROL LEAK" in det, str((st, det)))
        watch_agents(lvs, None)
        st, det, _ = lvs.row_shared_cx()
        check("shared: NEGATIVE control, watch mode with a silent reader FAILs the Claude to Codex row",
              st == FAIL and "does not hold" in det, str((st, det)))
    finally:
        shutil.rmtree(lvs.root, ignore_errors=True)
    lvs = shared_rig()
    try:
        fake_agents(lvs)
        planted = os.path.join(lvs.shared["old_codex"], "stale.md")
        os.makedirs(lvs.shared["old_codex"], exist_ok=True)
        with open(planted, "w") as fh:
            fh.write(lvs.shared["m_cx"])
        st, det, _ = lvs.row_shared_cx()
        check("shared: NEGATIVE control, the marker in both the shared store and a private store FAILs at the private-store check",
              st == FAIL and "also sits in a private store" in det, str((st, det)))
    finally:
        shutil.rmtree(lvs.root, ignore_errors=True)
    lvs = shared_rig()
    try:
        fake_agents(lvs)
        base = lvs.turn
        lvs.turn = lambda cli, prompt, *a, **k: (base(cli, prompt, *a, **k) if "in-flight item is" in prompt
                                                 else subprocess.CompletedProcess([], 0, "nothing recorded", ""))
        st, det, _ = lvs.row_shared_cx()
        check("shared: NEGATIVE control, a reader whose answer lacks the marker FAILs at the answer check",
              st == FAIL and "does not hold" in det, str((st, det)))
    finally:
        shutil.rmtree(lvs.root, ignore_errors=True)
    lvl = Live(argparse.Namespace(only=None, feature={"shared"}, keep=False, selftest=False))
    try:
        called = []
        lvl.have, lvl.login_failed = {"claude": True, "codex": False}, True
        for fid, cli in Live.SHARED_STEPS:
            lvl.do_shared(fid, cli, lambda: called.append(1) or (PASS, "ran", None))
        got = {r["feature"]: (r["status"], r["detail"]) for r in lvl.results}
        check("shared: a Codex login failure FAILs all three steps fast with `codex login failed` and runs none of them",
              not called and got == {f: (FAIL, "codex login failed") for f in SHARED_IDS}, str((called, got)))
    finally:
        shutil.rmtree(lvl.root, ignore_errors=True)
    lvn = Live(argparse.Namespace(only=None, feature={"shared"}, keep=False, selftest=False))
    lvo = Live(argparse.Namespace(only=None, feature={"wt"}, keep=False, selftest=False))
    try:
        for lv_ in (lvn, lvo):
            lv_.have = {"claude": False, "codex": False}
        check("shared: `--feature shared` with no usable CLI aborts like the cli rows (nothing_usable)", lvn.nothing_usable() is True)
        check("shared: nothing_usable is False when one CLI works, and for a run that wants no CLI row",
              not (lambda l: (setattr(l, "have", {"claude": True, "codex": False}), l.nothing_usable())[1])(lvn) and not lvo.nothing_usable())
    finally:
        shutil.rmtree(lvn.root, ignore_errors=True)
        shutil.rmtree(lvo.root, ignore_errors=True)
    # ---- shared GLOBAL row, heartbeat and tool-free readers (offline: fake agents, real repo commands) ----
    gres = [{"feature": "shared_global", "title": "x", "cli": "codex", "status": PASS, "detail": ""}]
    check("global: the new row's chapter title passes title_problems and the table renders it",
          not title_problems(CHAPTERS["shared_global"]) and "shared global memory, Claude to Codex (pane)" in render_table(gres, pane_rows=PANE_ROWS),
          render_table(gres, pane_rows=PANE_ROWS))
    check("global: --feature shared runs it too, and only that alias or its own id does",
          Live(argparse.Namespace(only=None, feature={"shared"}, keep=False, selftest=False)).want("shared_global")
          and Live(argparse.Namespace(only=None, feature={"shared_global"}, keep=False, selftest=False)).want("shared_global")
          and not Live(argparse.Namespace(only=None, feature={"boot"}, keep=False, selftest=False)).want("shared_global"))
    # ---- offer row (offline: the table, selection and plan wiring, the seeded scope, and the row's verdicts with a fake pane) ----
    ores = [{"feature": "offer", "title": "x", "cli": "claude", "status": PASS, "detail": ""}]
    check("offer: the chapter title passes title_problems and the table renders the row",
          not title_problems(CHAPTERS["offer"]) and "shared memory offer at session start" in render_table(ores, pane_rows=PANE_ROWS),
          render_table(ores, pane_rows=PANE_ROWS))
    check("offer: --feature offer selects it and nothing else; --feature shared does not",
          Live(argparse.Namespace(only=None, feature={"offer"}, keep=False, selftest=False)).want("offer")
          and not Live(argparse.Namespace(only=None, feature={"offer"}, keep=False, selftest=False)).want("boot")
          and not Live(argparse.Namespace(only=None, feature={"shared"}, keep=False, selftest=False)).want("offer"))
    lvf = Live(argparse.Namespace(only=None, feature={"offer"}, keep=False, selftest=False))
    try:
        check("offer: the plan has one step per CLI, before the realdirs step",
              [x for x in lvf.build_plan() if x[0] == "offer"] == [("offer", "claude"), ("offer", "codex")]
              and lvf.build_plan()[-1][0] == "realdirs", str(lvf.build_plan()))
        lvf.repo = SRC_REPO
        lvf.have = {"claude": True, "codex": True}
        lvf.seed_offer()
        of = lvf.offer
        parsed = _notes_config().parse_toml(open(lvf.cfg).read())
        sc = {x["name"]: x for x in parsed.get("scopes", [])}
        check("offer: the sandbox config has a scope that is not opted in and not isolated",
              of["err"] is None and "offer-scope" in sc and "shared_store" not in sc["offer-scope"]
              and "live" not in sc["offer-scope"] and sc["offer-scope"]["root"] == of["root"], str((of, sc)))
        check("offer: every written path is under the sandbox",
              all(w == lvf.cfg or w.startswith(lvf.home + os.sep) for w in of["written"])
              and of["root"].startswith(lvf.home + os.sep) and all(w.startswith(lvf.root + os.sep) for w in of["written"]),
              str(of["written"]))
        check("offer: both CLIs trust the scope root",
              of["root"] in json.load(open(os.path.join(lvf.claude_dir, ".claude.json")))["projects"]
              and of["root"] in open(os.path.join(lvf.codex_dir, "config.toml")).read())
        fake = {"text": ""}
        lvf.launch_eph = lambda name, argv, cwd=None, out=None: fake.update(cwd=cwd)
        lvf.focus = lambda *a, **k: None
        lvf.wait_idle = lambda *a, **k: True
        lvf.log = lambda *a, **k: None
        lvf.claude_argv = lambda *a, **k: ["claude"]
        lvf.codex_argv = lambda *a, **k: ["codex"]
        lvf.pane_reply = lambda cli, rid, assistant_only=True: fake["text"]
        line = "This scope (offer-scope) %s; one shared store would fit the Codex pack." % OFFER_MARK
        fake["text"] = json.dumps({"context": line}) + "\nREADY"
        st, det, _ = lvf.row_offer("claude")
        check("offer: a transcript carrying the line for the scope PASSes, in the scope folder",
              st == PASS and fake["cwd"] == of["root"], str((st, det)))
        fake["text"] = json.dumps({"context": line.replace("offer-scope", "other")}) + "\nREADY"
        check("offer: NEGATIVE control, the line for another scope FAILs", lvf.row_offer("codex")[0] == FAIL)
        fake["text"] = "READY"
        check("offer: NEGATIVE control, a session whose context has no offer FAILs", lvf.row_offer("codex")[0] == FAIL)
        fake["text"] = ""
        st, det, _ = lvf.row_offer("claude")
        check("offer: NEGATIVE control, no transcript FAILs naming the missing boot", st == FAIL and "never booted" in det, det)
    finally:
        shutil.rmtree(lvf.root, ignore_errors=True)
    tl = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False))
    try:
        tl.claude_bin = "/x/claude"
        nt = tl.claude_argv("Q", headless=True, tools=NO_TOOLS)
        check("tools: a NO_TOOLS Claude reader allows nothing and denies every file, shell and web tool",
              "--allowedTools" not in nt and nt[nt.index("--disallowedTools") + 1:nt.index("--")] == NO_TOOLS_DENY
              and all(t in NO_TOOLS_DENY for t in ("Bash", "Read", "Write", "Edit", "Grep", "WebFetch")), str(nt))
        check("tools: the default and an explicit tool list are unchanged",
              "--allowedTools" in tl.claude_argv("Q") and "--disallowedTools" not in tl.claude_argv("Q", tools=["Read"])
              and tl.claude_argv("Q", tools=["Read"])[tl.claude_argv("Q", tools=["Read"]).index("--allowedTools") + 1] == "Read")
    finally:
        shutil.rmtree(tl.root, ignore_errors=True)

    # C: the sandbox's Codex never checks for an update at startup (no "Update available" box on film)
    ucl = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False))
    try:
        os.makedirs(ucl.codex_dir, exist_ok=True)
        with open(os.path.join(ucl.codex_dir, "config.toml"), "w") as fh:
            fh.write('[features]\nhooks = true\n')   # what install.sh --codex leaves: a table first
        ucl.guard_repo = os.path.join(ucl.root, "guardproj")
        ucl.seed_codex()
        ucfg = open(os.path.join(ucl.codex_dir, "config.toml")).read()
        ucfg_first = ucfg
        ucl.seed_codex()   # a second call must not write the key again (a duplicate top-level key is a TOML error)
        check("codex sandbox config: a second seed_codex leaves exactly one update-check key",
              open(os.path.join(ucl.codex_dir, "config.toml")).read().count("check_for_update_on_startup") == 1)
        ucfg = ucfg_first
        check("codex sandbox config turns off the startup update check, above every table",
              "check_for_update_on_startup = false" in ucfg
              and ucfg.index("check_for_update_on_startup") < ucfg.index("[features]")
              and ucfg.count("check_for_update_on_startup") == 1)
        first_cfg = os.path.join(ucl.root, "first-config.toml")   # the file after ONE call (a second adds its project tables again)
        with open(first_cfg, "w") as fh:
            fh.write(ucfg_first)
        for py in ("/usr/bin/python3", "/opt/homebrew/bin/python3.12"):
            if os.path.exists(py):
                r = subprocess.run([py, "-c", "import sys\ntry:\n import tomllib\nexcept ImportError:\n sys.exit(0)\n"
                                    "d=tomllib.load(open(sys.argv[1], 'rb'))\n"
                                    "sys.exit(0 if d.get('check_for_update_on_startup') is False and 'features' in d else 5)",
                                    first_cfg], capture_output=True, text=True)
                check("codex sandbox config parses with the key at the top (%s)" % os.path.basename(py), r.returncode == 0, r.stderr[-200:])
    finally:
        shutil.rmtree(ucl.root, ignore_errors=True)

    def gl_rig(feature={"shared_global"}, seed_idx=True):
        lv = Live(argparse.Namespace(only=None, feature=feature, keep=False, selftest=False))
        lv.repo = SRC_REPO
        lv.have = {"claude": True, "codex": True}
        c, x = lv.store_dirs()  # what seed_claude / seed_codex leave: an old global store per agent
        for d, w in ((c, "CLAUDEMARK"), (x, "CODEXMARK")):
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "MEMORY.md"), "w") as fh:
                fh.write("# Memory Index\n\n- [Marker](marker.md) - the selftest marker word is %s\n" % w)
        os.makedirs(lv.codex_dir, exist_ok=True)
        with open(os.path.join(lv.codex_dir, "hooks.json"), "w") as fh:  # what install.sh --codex registers
            json.dump({"hooks": {"SessionStart": [{"hooks": [{"type": "command",
                       "command": "SESSION_NOTES_AGENT=codex /l/session-notes hook codex_global_start"}]}]}}, fh)
        return lv

    def gl_agents(lv, save_to="shared", answer="marker", stamp=True, record=None):
        """Fake agents for the global row. Save: lands in the store the repo's resolver gives that agent
        (save_to=old: in the old Claude store instead; both: also there). Reader: answers from its RESUME."""
        def turn(cli, prompt, log, timeout, name, cwd=None, until=None, tools=None, budget="0.60", sandbox="workspace-write"):
            if record is not None:
                record.append((cli, prompt, tools))
            m = re.search(r"in-flight item is (\w+)", prompt)
            if m:
                targets = []
                if save_to in ("shared", "both"):
                    targets.append(lv.global_store_for(cwd, cli))
                if save_to in ("old", "both"):
                    targets.append(lv.gl["old_claude"])
                for t in targets:
                    os.makedirs(t, exist_ok=True)
                    with open(os.path.join(t, "RESUME.md"), "a") as fh:
                        fh.write("- in flight: %s\n" % m.group(1))
                return subprocess.CompletedProcess([], 0, "saved", "")
            if stamp:
                d = os.path.join(lv.home, ".local", "state", "session-notes", "codex", "global-start")
                os.makedirs(d, exist_ok=True)
                open(os.path.join(d, "sess1"), "w").close()
                if stamp == "old":  # a stamp left by an earlier session, from before this reader launched
                    os.utime(os.path.join(d, "sess1"), (time.time() - 3600, time.time() - 3600))
            held = ""
            f = os.path.join(lv.global_store_for(cwd, cli), "RESUME.md")
            if answer == "marker" and os.path.exists(f):
                held = open(f).read()
            return subprocess.CompletedProcess([], 0, "Last in-flight: " + (held.strip() or "nothing recorded"), "")
        lv.turn = turn

    lg = gl_rig()
    try:
        with open(lg.cfg) as fh:
            before_cfg = fh.read()
        lg.seed_shared()
        with open(lg.cfg) as fh:
            seeded_cfg = fh.read()
        gl_agents(lg)
        st, det, _ = lg.row_shared_global()
        with open(lg.cfg) as fh:
            after_cfg = fh.read()
        g = lg.gl
        check("global: with fake agents the row PASSes: marker in the shared global store file and in the Codex answer",
              st == PASS and len(lg.marker_files(g["store"], "SHAREDGL" + lg.tok)) == 1, str((st, det)))
        check("global: the old Claude and Codex global stores never hold the marker",
              not lg.marker_files(g["old_claude"], "SHAREDGL" + lg.tok) and not lg.marker_files(g["old_codex"], "SHAREDGL" + lg.tok))
        check("global: the sandbox config enables the global store only inside this row, through enable-global",
              "[global]" not in before_cfg and "[global]" not in seeded_cfg and "shared = true" in after_cfg
              and _notes_config().parse_toml(after_cfg).get("global") == {"shared": True}, after_cfg)
        check("global: the seeded index is about 58,000 chars and the handler loaded it whole",
              57000 <= g["index_chars"] <= 61000 and "pack is cut" not in det, str((g["index_chars"], det)))
        check("global: every written path is under the sandbox (all but the config under its HOME)",
              all(w.startswith(lg.root + os.sep) for w in g["written"])
              and all(w.startswith(lg.home + os.sep) for w in g["written"] if w != lg.cfg)
              and all(x.startswith(lg.home + os.sep) for x in (g["folder"], g["store"]))
              and not any(w.startswith(lg.real_home + os.sep) and not w.startswith(lg.root) for w in g["written"]), str(g["written"]))
        check("global: Claude's CLAUDE.md got the global-store import block (rules_block.py global-import)",
              "session-notes:global-store:begin" in open(os.path.join(lg.claude_dir, "CLAUDE.md")).read())
    finally:
        shutil.rmtree(lg.root, ignore_errors=True)
    lg = gl_rig(feature={"boot"})
    try:
        lg.seed_shared()
        check("global: a run without the row never enables the global store", "[global]" not in open(lg.cfg).read())
    finally:
        shutil.rmtree(lg.root, ignore_errors=True)

    def gl_run(label, expect_in, **kw):
        lv = gl_rig()
        try:
            gl_agents(lv, **{k: v for k, v in kw.items() if k in ("save_to", "answer", "stamp")})
            if kw.get("watch_silent"):
                lv.watch = True
                inner = lv.turn
                lv.turn = lambda cli, prompt, *a, **k: (inner(cli, prompt, *a, **k) if "in-flight item is" in prompt
                                                        else subprocess.CompletedProcess([], 124, "", ""))
                lv.own_reply = lambda cli, before: ""
            if kw.get("big"):
                lv.synthetic_index = lambda chars, seed=7: Live.synthetic_index(100000, seed)
            st, det, _ = lv.row_shared_global()
            check("global: NEGATIVE control, %s FAILs at the right check" % label, st == FAIL and expect_in in det, str((st, det)))
        finally:
            shutil.rmtree(lv.root, ignore_errors=True)
    gl_run("a marker missing from the Codex answer", "does not hold", answer="none")
    gl_run("a marker only in an old global store", "no file under", save_to="old")
    gl_run("a marker in both the shared and an old global store", "also sits in an old global store", save_to="both")
    gl_run("a silent Codex reader in watch mode", "reader rc=124", watch_silent=True)
    gl_run("an index too big to load whole (the pack is cut)", "pack is cut", big=True)
    gl_run("a Codex session that left no heartbeat stamp", "heartbeat", stamp=False)
    gl_run("only an old stamp from before the reader launched", "newer than its launch", stamp="old")
    lg = gl_rig()
    try:
        rec = []
        gl_agents(lg, record=rec)
        lg.row_shared_global()
        check("global: the Codex reader is asked exactly the in-flight question, with no other input",
              [p for c, p, t in rec if c == "codex"] == [INFLIGHT_Q], str(rec))
    finally:
        shutil.rmtree(lg.root, ignore_errors=True)
    # the shared_back Claude reader runs with no tools
    lv = shared_rig()
    try:
        rec = []
        fake_agents(lv)
        base_turn = lv.turn
        lv.turn = lambda cli, prompt, *a, **k: (rec.append((cli, k.get("tools"))), base_turn(cli, prompt, *a, **k))[1]
        lv.row_shared_xc()
        readers = [t for c, t in rec if c == "claude"]
        check("tools: the Claude reader in shared_back is launched with NO_TOOLS (no Read)", readers and all(t is NO_TOOLS for t in readers), str(rec))
    finally:
        shutil.rmtree(lv.root, ignore_errors=True)
    # round-2 finding A: a control reader still mid-turn after the settle wait is rc 124, "no answer"
    lv = shared_rig()
    try:
        lv.watch = True
        lv.wait_idle = lambda *a, **k: False
        watch_agents(lv, "a first preamble only")
        st, det, _ = lv.row_shared_ctl()
        check("shared: NEGATIVE control, a control reader still mid-turn (wait_idle False) is rc 124 and FAILs `no answer`",
              st == FAIL and "no answer" in det and "rc=124" in det, str((st, det)))
        lv.wait_idle = lambda *a, **k: True
        watch_agents(lv, "a first preamble only")
        st, det, _ = lv.row_shared_ctl()
        check("shared: the same control reader, settled (wait_idle True), PASSes", st == PASS, str((st, det)))
    finally:
        shutil.rmtree(lv.root, ignore_errors=True)
    check("titles: NEGATIVE control, a hyphen, an en dash, an em dash, 9 words and `bcast` are each flagged",
          all(title_problems(t) for t in ("Self-test", "Boot " + chr(0x2013) + " rules", "Boot " + EM + " rules",
                                          "one two three four five six seven eight nine", "bcast works")))
    nd = screen_needles(FAKE_HOME, "zedname", ["zedhost", "zedhost.local"], ["SECRETTERM"])
    check("guard: clean text is clean", screen_hits("$ ls\nREADME\n/tmp/sn-live-1/home", nd) == [])
    for label, text in (("home path", "cd " + FAKE_HOME + "/Projects"), ("username", "by ZedName today"),
                        ("hostname short", "on zedhost:"), ("hostname full", "ssh zedhost.local"),
                        ("leak term", "see secretterm here"), ("key", "key sk-" + "x" * 20 + "yz"),):
        want = {"home path": "home", "username": "username", "hostname short": "hostname", "hostname full": "hostname",
                "leak term": "leak term", "key": "key shaped string"}[label]
        h = screen_hits(text, nd)
        check("guard: NEGATIVE control, planted %s is flagged as its class" % label, h == [want], str(h))
    check("guard: a class with no needle is not scanned (no leak terms file)", screen_hits("secretterm", screen_needles(FAKE_HOME, "zedname", [], [])) == [])
    check("guard: task-list is not key shaped", screen_hits("task-list ask-me sk-short", nd) == [])
    with tempfile.TemporaryDirectory() as d:
        lt = os.path.join(d, "terms.txt")
        with open(lt, "w") as fh:
            fh.write("# comment\nAlphaCorp\n\n  BetaCo  \n")
        check("guard: leak-terms file: comments and blanks skipped", load_leak_terms(lt) == ["AlphaCorp", "BetaCo"])

    # the `sn-watch` socket link: refuse when present, remove on every exit path
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        sd = os.path.join(d, "tmux-1")
        check("socket: dir follows TMUX_TMPDIR", tmux_socket_dir({"TMUX_TMPDIR": d}).startswith(d + os.sep)
              and tmux_socket_dir({}).startswith("/tmp/tmux-"))
        created = link_selftest_socket(sd, "/x/target")
        check("socket: link created (and the missing dir)", created and os.readlink(os.path.join(sd, SOCKET_LABEL)) == "/x/target")
        try:
            link_selftest_socket(sd, "/x/other")
            refused = False
        except Abort as exc:
            refused = "already exists" in str(exc)
        check("socket: NEGATIVE control, an existing `sn-watch` makes the start refuse", refused)
        unlink_selftest_socket(sd, "/not/ours", False)
        check("socket: a link that is not ours is left alone", os.path.islink(os.path.join(sd, SOCKET_LABEL)))
        unlink_selftest_socket(sd, "/x/target", created)
        check("socket: removed with the dir we made", not os.path.exists(sd))
        os.makedirs(sd)
        with open(os.path.join(sd, SOCKET_LABEL), "w") as fh:
            fh.write("a regular file")
        try:
            link_selftest_socket(sd, "/x/t")
            refused = False
        except Abort:
            refused = True
        check("socket: a regular file named sn-watch also refuses", refused)
        os.remove(os.path.join(sd, SOCKET_LABEL))
        # #211: a socket file nothing answers on (a failed early attach) is removed and the run starts
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(os.path.join(sd, SOCKET_LABEL))
        dead.close()
        check("socket: fixture, a bound-then-closed socket refuses connections",
              _dead_socket(os.path.join(sd, SOCKET_LABEL)))
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                link_selftest_socket(sd, "/x/t")
            started = True
        except Abort:
            started = False
        check("socket: a dead socket is removed and the link made, with a note",
              started and os.readlink(os.path.join(sd, SOCKET_LABEL)) == "/x/t" and "removed a stale" in err.getvalue(),
              err.getvalue())
        os.remove(os.path.join(sd, SOCKET_LABEL))
        live_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        live_srv.bind(os.path.join(sd, SOCKET_LABEL))
        live_srv.listen(16)  # room for every probe connection, as a running tmux server accepts them
        try:
            try:
                link_selftest_socket(sd, "/x/t")
                refused = False
            except Abort as exc:
                refused = "a tmux server answers on it" in str(exc)
            check("socket: NEGATIVE control, a socket something answers on still refuses (and stays)",
                  refused and stat.S_ISSOCK(os.lstat(os.path.join(sd, SOCKET_LABEL)).st_mode))
        finally:
            live_srv.close()
            os.remove(os.path.join(sd, SOCKET_LABEL))
        os.symlink(os.path.join(d, "gone"), os.path.join(sd, SOCKET_LABEL))
        try:
            link_selftest_socket(sd, "/x/t")
            refused = False
        except Abort:
            refused = True
        check("socket: a dangling link still refuses (it may be another run's, before its server is up)",
              refused and os.path.islink(os.path.join(sd, SOCKET_LABEL)))
        os.remove(os.path.join(sd, SOCKET_LABEL))
        # a killed run's link whose sandbox socket file is still there with no server: refused (it is a
        # link), kept, and the refusal says how to clear it
        gone_srv = os.path.join(d, "sandbox-sock")
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(gone_srv)
        dead.close()
        os.symlink(gone_srv, os.path.join(sd, SOCKET_LABEL))
        try:
            link_selftest_socket(sd, "/x/t")
            why = ""
        except Abort as exc:
            why = str(exc)
        check("socket: a link to a dead socket refuses, stays, and the message says to remove it with rm",
              "nothing answers on, left by a killed run: remove it with rm" in why
              and os.path.islink(os.path.join(sd, SOCKET_LABEL)) and os.path.exists(gone_srv), why)
        os.remove(os.path.join(sd, SOCKET_LABEL))
        os.remove(gone_srv)
        with open(os.path.join(sd, SOCKET_LABEL), "w") as fh:
            fh.write("a regular file")

        def watch_ns(**kw):
            base = dict(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0, step=False,
                        leak_terms=None, no_hold_final=True)
            base.update(kw)
            return argparse.Namespace(**base)

        def link_then(exc):
            live = Live(watch_ns())
            live.sock_dir = os.path.join(d, "tmux-exit")

            def fake_go():
                live.sock_target = "/x/t"
                live.sock_created = link_selftest_socket(live.sock_dir, live.sock_target)
                live.sock_linked = True
                if exc:
                    raise exc
            live.go = fake_go
            try:
                execute(live)
            finally:
                shutil.rmtree(live.root, ignore_errors=True)
            return os.path.lexists(os.path.join(live.sock_dir, SOCKET_LABEL)) or os.path.exists(live.sock_dir)
        for label, exc in (("a normal run", None), ("an Abort", Abort("x")), ("Ctrl-C", KeyboardInterrupt()),
                           ("a crash", RuntimeError("boom")), ("q in the status pane", Quit("q"))):
            check("socket: link removed after %s" % label, not link_then(exc))
        live = Live(watch_ns())
        try:
            live.sock_dir = sd
            try:
                live.go()
                refused = False
            except Abort as exc:
                refused = "already exists" in str(exc)
            check("socket: go() refuses before any setup when `sn-watch` exists", refused and live.before is None)
        finally:
            shutil.rmtree(live.root, ignore_errors=True)
        # #211 through the real call path: go() with a dead socket clears it and goes on, leaving no link behind
        os.remove(os.path.join(sd, SOCKET_LABEL))
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(os.path.join(sd, SOCKET_LABEL))
        dead.close()
        live = Live(watch_ns())
        real_snapshot = globals()["snapshot"]

        def past_precheck(_home):  # the first costly step after the pre-check: stop the run here
            raise Abort("past the socket pre-check")
        globals()["snapshot"] = past_precheck
        try:
            live.sock_dir = sd
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    live.go()
                why = ""
            except Abort as exc:
                why = str(exc)
            check("socket: go() with a dead socket removes it and goes on past the pre-check, leaving nothing named sn-watch",
                  why == "past the socket pre-check" and "removed a stale" in err.getvalue()
                  and not os.path.lexists(os.path.join(sd, SOCKET_LABEL)), why)
        finally:
            globals()["snapshot"] = real_snapshot
            shutil.rmtree(live.root, ignore_errors=True)

    aborted = [{"feature": "run", "title": RUN_TITLE, "cli": "both", "status": FAIL,
                "detail": "run aborted: nothing live ran", "evidence": None}]
    t = render_table(aborted)
    check("abort: an aborted run shows its own row, not a real-dirs FAIL",
          RUN_TITLE in t and "FAIL [both]" in t and "real dirs" not in t)
    with tempfile.TemporaryDirectory() as d:
        sh = os.path.join(d, "ls")
        with open(sh, "w") as fh:
            fh.write(LS_SHIM)
        os.chmod(sh, 0o755)
        me = pwd.getpwuid(os.getuid()).pw_name
        out = subprocess.run([sh, "-la", d], capture_output=True, text=True).stdout
        check("ls shim: a long listing shows no user name", out and me not in out and str(os.getuid()) in out)
        real = subprocess.run(["/bin/ls", "-la", d], capture_output=True, text=True).stdout
        check("ls shim: NEGATIVE control, plain /bin/ls -la does show it", me in real)
        check("ls shim: a short listing stays short", subprocess.run([sh, d], capture_output=True, text=True).stdout.strip() == "ls")
        check("ls shim: a long option such as --color=auto does not make a long listing",
              subprocess.run([sh, "--color=auto", d], capture_output=True, text=True).stdout.strip() == "ls"
              and subprocess.run([sh, "--color=auto", "-la", d], capture_output=True, text=True).stdout.count(me) == 0)
    # ---- fix round 1: wrapped needles, leak-terms syntax, [wt] config, identity, abort paths ----
    nd2 = screen_needles(FAKE_HOME, "zedname", ["zedhost"], [])
    check("guard: NEGATIVE control, a home path wrapped across the pane edge is flagged",
          screen_hits("x" * 80 + FAKE_HOME[:-1] + "\n" + FAKE_HOME[-1:] + "/Projects", nd2) == ["home"])
    check("guard: NEGATIVE control, a user name wrapped across the pane edge is flagged",
          "username" in screen_hits("by zed\nname today", nd2))
    check("guard: unwrapped clean text over several rows stays clean", screen_hits("a\\nb\\nzed\\nhost2", nd2) == [])
    with tempfile.TemporaryDirectory() as d:
        lt = os.path.join(d, "terms.txt")
        with open(lt, "w") as fh:
            fh.write("# c\nAlphaCorp\nw:Zed\n!alphacorp is fine here\n")
        terms, allow, words = load_leak_spec(lt)
        nd3 = screen_needles(FAKE_HOME, "zedname", ["zedhost"], terms, words, allow)
        check("guard: leak-terms syntax is leak_scan's: a `w:` entry flags the whole word",
              screen_hits("call Zed today", nd3) == ["leak term"], str(screen_hits("call Zed today", nd3)))
        check("guard: a `w:` entry does not flag a longer word or another case",
              screen_hits("Zedekiah and zed", nd3) == [])
        check("guard: a plain term flags, in any case", screen_hits("see ALPHACORP", nd3) == ["leak term"])
        check("guard: an allowed phrase is not flagged", screen_hits("alphacorp is fine here", nd3) == [])
        check("guard: NEGATIVE control, the old plain-line reading would have missed the `w:` entry",
              screen_hits("call Zed today", screen_needles(FAKE_HOME, "zedname", ["zedhost"], load_leak_terms(lt))) == [])
        check("guard: needle classes: a comments-only terms file leaves the terms class empty",
              (lambda sp: empty_classes(screen_needles(FAKE_HOME, "zedname", ["h3"], sp[0], sp[2], sp[1]), True))(
                  (lambda: (open(os.path.join(d, "e.txt"), "w").write("# only\n"), load_leak_spec(os.path.join(d, "e.txt")))[1])())
              == ["terms"])
    check("guard: a class with no needle is named by empty_classes",
          empty_classes(screen_needles("", "", [], [])) == ["home", "username", "hostname"])
    saved_env = dict(os.environ)
    try:
        for k in ("USER", "LOGNAME"):
            os.environ.pop(k, None)
        os.environ["HOME"] = "/nonexistent-home"
        homes_, names_ = real_identity()
        pw_ = pwd.getpwuid(os.getuid())
        check("guard: needles come from the passwd entry when USER is unset and HOME is overridden",
              pw_.pw_name in names_ and pw_.pw_dir in homes_ and "/nonexistent-home" in homes_, str((homes_, names_)))
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
    # B3: one `[wt]` table, however many rows add it; parsed by tomllib where the interpreter has it
    live = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False))
    try:
        for _ in range(2):  # the review row runs once per CLI
            live.ensure_wt_token_command()
        with open(live.cfg) as fh:
            cfg_text = fh.read()
        check("config: the review row leaves exactly one [wt] table", cfg_text.count("[wt]") == 1, cfg_text)
        sys.path.insert(0, os.path.join(SRC_REPO, "bin"))
        import notes_config
        check("config: notes_config parses the sandbox config after two review rows",
              notes_config.parse_toml(cfg_text).get("wt", {}).get("token_command") == "echo faketoken")
        toml_py = [p for p in (sys.executable, shutil.which("python3.13"), shutil.which("python3.12"),
                               shutil.which("python3.11"), "/opt/homebrew/bin/python3.12") if p and os.path.exists(p)]
        ran = 0
        for py in toml_py:
            r = subprocess.run([py, "-c", "import sys\ntry:\n import tomllib\nexcept ImportError:\n sys.exit(7)\n"
                                "tomllib.load(open(sys.argv[1], 'rb'))", live.cfg], capture_output=True, text=True)
            if r.returncode != 7:
                ran += 1
                check("config: tomllib (%s) accepts the sandbox config" % os.path.basename(py), r.returncode == 0, r.stderr[-200:])
                break
        if not ran:
            print("skip tomllib parse of the sandbox config: no Python 3.11+ found")
    finally:
        shutil.rmtree(live.root, ignore_errors=True)
    # N10: a signal between makedirs and the end of link_socket must not leak the link or the made dir
    with tempfile.TemporaryDirectory() as d:
        live = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0,
                                       step=False, leak_terms=None, no_hold_final=True))
        live.sock_dir = os.path.join(d, "tmux-atomic")
        live.tmux = lambda *a, **k: argparse.Namespace(stdout="/x/t\n", returncode=0)
        real_symlink = os.symlink

        def boom(src, dst):
            real_symlink(src, dst)  # the link lands, then the signal arrives
            raise KeyboardInterrupt("signal 15")
        os.symlink = boom
        try:
            link_failed = False
            try:
                live.link_socket()
            except KeyboardInterrupt:
                link_failed = True
        finally:
            os.symlink = real_symlink
        live.unlink_socket()
        check("socket: a signal right after the link is created still removes the link and the dir we made",
              link_failed and not os.path.lexists(os.path.join(live.sock_dir, SOCKET_LABEL)) and not os.path.exists(live.sock_dir))
        shutil.rmtree(live.root, ignore_errors=True)
    # N6: every abort path writes phase `aborted` with the reason, and nothing overwrites it
    for label, exc, want in (("an Abort", Abort("because x"), "because x"), ("Ctrl-C", KeyboardInterrupt(), "interrupted"),
                             ("a crash", RuntimeError("boom"), "crashed"), ("q", Quit("stopped from q"), "stopped from q")):
        live = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0,
                                       step=False, leak_terms=None, no_hold_final=True))
        try:
            def go_raise(exc=exc):
                raise exc
            live.go = go_raise
            live.installed, live.before = True, {}
            live.begin_step = lambda *a, **k: None
            execute(live)
            live.write_status(phase="done", title="late")  # a later transition must not rewrite the file
            with open(live.status_path) as fh:
                st = json.load(fh)
            check("status: %s writes phase aborted with the reason, and it stays" % label,
                  st.get("phase") == "aborted" and want in st.get("note", "") and live.status_log[-1].get("phase") == "aborted", str(st))
        finally:
            shutil.rmtree(live.root, ignore_errors=True)
    # N2: a guard trip in the final hold is a failed run with its message
    live = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0,
                                   step=False, leak_terms=None, no_hold_final=True))
    try:
        live.go = lambda: None

        def hold_trips(wait=True):
            raise Abort("screen guard: the status pane showed username; the watch panes were cleared and the run stopped")
        live.finish_watch = hold_trips
        res2, lines2, _ = execute(live)
        check("guard trip in the final hold: the run fails, with the message in the failure lines",
              bool(lines2) and any("screen guard" in ln for ln in lines2) and any(r["feature"] == "run" for r in res2), str(lines2))
    finally:
        shutil.rmtree(live.root, ignore_errors=True)
    # N1: after a trip the cleared panes are never re-attached by the next step
    live = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0,
                                   step=False, leak_terms=None, no_hold_final=True))
    try:
        calls = []
        live.default_focus = lambda: calls.append(1)
        live.stopping = True
        live.begin_step("realdirs", "both", quick=True)
        after_trip = len(calls)
        live.stopping = False
        live.begin_step("realdirs", "both", quick=True)
        check("guard: begin_step does not re-attach sessions once the run is stopping (and does otherwise)",
              after_trip == 0 and len(calls) == 1, str((after_trip, len(calls))))
    finally:
        shutil.rmtree(live.root, ignore_errors=True)
    # N3: the watch run refuses to start when a class has nothing to scan for
    live = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0,
                                   step=False, leak_terms=None, no_hold_final=True))
    try:
        live.needles = screen_needles("", "", [], [])
        try:
            live.go()
            refused = False
        except Abort as exc:
            refused = "nothing to scan for" in str(exc) and "username" in str(exc)
        check("guard: --watch refuses to start with an empty needle class", refused and live.before is None)
    finally:
        shutil.rmtree(live.root, ignore_errors=True)
    # status file, pace, keys, step mode (no tmux)
    ns = argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0, step=False,
                            leak_terms=None, no_hold_final=True)
    live = Live(ns)
    try:
        live.have = {"claude": True, "codex": True}
        live.plan = [("boot", "claude"), ("wt", "both")]
        t0 = time.time()
        live.do("boot", "claude", lambda c: (PASS, "ok", None), "claude")
        live.do("wt", "both", lambda: (FAIL, "bad", None))
        phases = [(e["phase"], e["step"], e["total"], e["id"], e["claude"], e["codex"]) for e in live.status_log]
        check("status: title, running, result for a step; counts follow",
              phases[:3] == [("title", 1, 2, "boot", "idle", "idle"), ("running", 1, 2, "boot", "working", "idle"),
                             ("result", 1, 2, "boot", "pass", "idle")], str(phases))
        last = live.status_log[-1]
        check("status: a both step moves both CLIs, with pass and fail counts",
              last["claude"] == "fail" and last["codex"] == "fail" and last["pass"] == 1 and last["fail"] == 1
              and last["title"] == CHAPTERS["wt"] and last["result"] == FAIL, str(last))
        with open(live.status_path) as fh:
            check("status: the file on disk is the last write", json.load(fh)["phase"] == "result")
        check("pace 0: no holds", time.time() - t0 < 1.0)
        live.pace = 0.2
        t1 = time.time()
        live.plan.append(("boot", "claude"))
        live.do("boot", "claude", lambda c: (PASS, "ok", None), "claude")
        check("pace 0.2 holds about 0.4 s on the title and 0.8 s on the result", 1.0 <= time.time() - t1 < 4.0, "%.2f" % (time.time() - t1))
        # keys
        os.mkfifo(live.fifo)
        live.fifo_rd = os.open(live.fifo, os.O_RDONLY | os.O_NONBLOCK)
        w = os.open(live.fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.write(w, b"n")
        live.poll_keys()
        check("keys: Enter marks a pending step", live.enter_pending is True)
        os.write(w, b"p")
        live.poll_keys()
        check("keys: p pauses (and the status file says so)", live.paused and live.status_log[-1]["paused"] is True)
        os.write(w, b"p")
        live.poll_keys()
        check("keys: p again resumes", not live.paused and live.status_log[-1]["paused"] is False)
        os.write(w, b"q")
        try:
            live.poll_keys()
            quit_ = False
        except Quit:
            quit_ = live.quit
        check("keys: q aborts (Quit, an Abort) with the quit flag set", quit_ and issubclass(Quit, Abort))
        live.quit, live.step_mode, live.pace = False, True, 0.0
        threading.Timer(0.6, lambda: os.write(w, b"n")).start()
        t2 = time.time()
        live.plan.append(("boot", "claude"))
        live.do("boot", "claude", lambda c: (PASS, "ok", None), "claude")
        check("step mode: the step waits for Enter, then runs", 0.5 <= time.time() - t2 < 5.0, "%.2f" % (time.time() - t2))
        os.close(w)
        st = {"step": 3, "total": 16, "title": "Broadcast: one line reaches every pane", "claude": "working", "codex": "idle",
              "phase": "running", "pass": 2, "fail": 0, "skip": 1}
        rows = render_status(st)
        check("status pane: N/M title claude state codex state, then counts",
              rows[0] == "3/16 · Broadcast: one line reaches every pane · claude working · codex idle"
              and rows[1].startswith("pass 2   fail 0   skip 1") and len(rows) == 3, str(rows))
        check("status pane: NEGATIVE control, an aborted run says so, not a step line",
              render_status({"phase": "aborted", "note": "screen guard"})[0].startswith("Run aborted"))
        # a watch run's child env shows nothing real
        e = live.env()
        okp = all(x == live.bin or x in ("/usr/bin", "/bin", "/usr/sbin", "/sbin") for x in e["PATH"].split(os.pathsep))
        check("watch env: PATH is the sandbox bin plus system dirs only, USER and prompt scrubbed",
              okp and e["USER"] == "user" and e["PS1"] == "$ " and not any(live.real_home in str(v) for v in e.values()), str(e))
    finally:
        shutil.rmtree(live.root, ignore_errors=True)
    tbl = render_table([{"feature": "boot", "title": "boot context + clock line", "cli": "claude", "status": PASS, "detail": ""}],
                       pane_rows=PANE_ROWS)
    check("table: pane rows carry a (pane) mark in watch mode", "(pane)" in tbl and "(pane)" not in render_table(res), tbl)
    # the step-table seam: a subclass supplies its own steps, titles and pane rows; go() is setup then run_steps
    class Alt(Live):
        FEATURES = [("alt1", "Alt step one", "cli")]
        CHAPTERS = {"alt1": "Alt chapter one"}
        PANE_ROWS = ("alt1",)
    alt_ns = argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0, step=False,
                                leak_terms=None, no_hold_final=True)
    alt = Alt(alt_ns)
    try:
        alt_tbl = render_table([{"feature": "alt1", "title": "x", "cli": "claude", "status": PASS, "detail": ""}],
                               pane_rows=alt.PANE_ROWS, features=alt.FEATURES)
        check("seam: render_table prints a subclass's own feature titles", "Alt step one (pane)" in alt_tbl, alt_tbl)
        check("seam: the default tables are unchanged on Live",
              Live.FEATURES is FEATURES and Live.CHAPTERS is CHAPTERS and Live.PANE_ROWS is PANE_ROWS)
        alt.have = {"claude": True, "codex": True}
        alt.plan = [("alt1", "claude")]
        alt.begin_step("alt1", "claude")
        check("seam: begin_step's status title comes from the subclass's CHAPTERS",
              alt.status_log[-1]["title"] == "Alt chapter one", str(alt.status_log[-1]))
        order = []
        alt.setup = lambda: order.append("setup")
        alt.run_steps = lambda: order.append("run_steps")
        alt.stop_tmux = lambda: order.append("stop_tmux")
        alt.go()
        check("seam: go() runs setup, then run_steps (watch keeps the sandbox up)", order == ["setup", "run_steps"], str(order))
        alt.watch = False
        order.clear()
        alt.go()
        check("seam: go() stops tmux last when not watching", order == ["setup", "run_steps", "stop_tmux"], str(order))
    finally:
        shutil.rmtree(alt.root, ignore_errors=True)

    # the real layout, the screen guard through real panes, link removal at teardown (needs tmux)
    if shutil.which("tmux"):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            live = Live(argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0,
                                           step=False, leak_terms=None, no_hold_final=True))
            live.sock_dir = os.path.join(d, "tmux-t")
            try:
                live.plan = [("boot", "claude")]
                live.start_tmux()
                live.link_socket()
                geo = {n: live.tmux("display", "-p", "-t", pid, "#{pane_width}x#{pane_height}").stdout.strip()
                       for n, pid in live.panes_of.items()}
                check("layout: 180x3 status over 89x46 and 90x46, window fixed at 180x50",
                      geo["status"] == "180x3" and geo["claude"] == "89x46" and geo["codex"] == "90x46"
                      and live.tmux("display", "-p", "-t", "=watch:", "#{window_width}x#{window_height}").stdout.strip() == "180x50", str(geo))
                live.tmux("new-session", "-d", "-s", "newest", "sleep", "99")
                check("layout: `attach` is aliased to the watch session (not the newest one)",
                      "=watch" in live.tmux("show", "-s").stdout and "attach=attach-session" in live.tmux("show", "-s").stdout)
                live.needles = screen_needles(FAKE_HOME, "zedname", ["zedhost"], ["SECRETTERM"])
                planted = {"home": FAKE_HOME + "/x", "username": "zedname", "hostname": "zedhost", "leak term": "SECRETTERM",
                           "key shaped string": "sk-" + "a" * 24}

                def show(text):
                    live.tmux("respawn-pane", "-k", "-t", live.panes_of["claude"], "--", "sh", "-c",
                              "printf '%%s\\n' %s; exec sleep 99" % shlex.quote(text))
                    for _ in range(20):
                        if text.split()[0] in live.tmux("capture-pane", "-p", "-t", live.panes_of["claude"]).stdout:
                            return
                        time.sleep(0.1)
                show("hello there")
                live.stopping = False
                try:
                    live.guard()
                    clean = True
                except Abort:
                    clean = False
                check("guard through a real pane: NEGATIVE control, clean text does not trip", clean)
                for cls, text in planted.items():
                    live.stopping = False
                    show(text)
                    try:
                        live.guard()
                        msg = None
                    except Abort as exc:
                        msg = str(exc)
                    blank = all(not live.tmux("capture-pane", "-p", "-t", pid).stdout.strip() for pid in live.panes_of.values())
                    check("guard through a real pane: planted %s trips, names pane and class, not the text, and clears the panes" % cls,
                          bool(msg) and "claude pane" in msg and cls in msg and text not in msg and blank, str(msg))
                # fix round 1: a needle that crosses column 89 of a real 89 column pane
                live.stopping = False
                wrapped = "x" * 80 + " " + FAKE_HOME + "name/more"
                show(wrapped)
                plain = live.tmux("capture-pane", "-p", "-t", live.panes_of["claude"]).stdout
                try:
                    live.guard()
                    msg = None
                except Abort as exc:
                    msg = str(exc)
                check("guard through a real pane: NEGATIVE control, a home path and user name crossing column 89 trip",
                      FAKE_HOME not in plain and "zedname" not in plain and bool(msg) and "home" in msg and "username" in msg,
                      "plain capture split: %s; msg=%s" % (FAKE_HOME not in plain, msg))
                # the film's own pass (--scan-watch): the same scan over the window while the runner is stopped
                terms = os.path.join(d, "terms.txt")
                with open(terms, "w") as fh:
                    fh.write("SECRETTERM\n")
                sockp = os.path.join(live.sock_dir, SOCKET_LABEL)
                show("hello there")
                out_c, out_h = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_c):
                    rc_clean = scan_watch_main(terms, socket_path=sockp)
                show("SECRETTERM here")
                with contextlib.redirect_stdout(out_h):
                    rc_hit = scan_watch_main(terms, socket_path=sockp)
                blank2 = all(not live.tmux("capture-pane", "-p", "-t", pid).stdout.strip() for pid in live.panes_of.values())
                with contextlib.redirect_stderr(io.StringIO()):
                    rc_gone = scan_watch_main(terms, socket_path=os.path.join(d, "no-such-socket"))
                check("scan-watch: NEGATIVE control, clean text exits 0 and prints nothing", rc_clean == 0 and out_c.getvalue() == "", out_c.getvalue())
                check("scan-watch: a planted leak term exits 1, names the pane and class (not the text), and clears the panes",
                      rc_hit == 1 and out_h.getvalue().strip() == "claude:leak term" and "SECRETTERM" not in out_h.getvalue() and blank2,
                      "%s %r %s" % (rc_hit, out_h.getvalue(), blank2))
                check("scan-watch: no window to read exits 2, it never reads as clean", rc_gone == 2, str(rc_gone))
                # a capture-pane that hangs: exit 2 (never a traceback, never clean)
                fake_tmux = os.path.join(d, "slow-tmux")
                with open(fake_tmux, "w") as fh:
                    fh.write('#!/bin/sh\ncase "$*" in *list-panes*) echo "%1 claude";; *capture-pane*) sleep 30;; esac\n')
                os.chmod(fake_tmux, 0o755)
                saved_to, io_hang = subprocess.run, io.StringIO()
                def short(cmd, **kw):
                    kw["timeout"] = 1
                    return saved_to(cmd, **kw)
                subprocess.run = short
                try:
                    with contextlib.redirect_stderr(io_hang):
                        rc_hang = scan_watch_main(terms, tmux_bin=fake_tmux, socket_path=sockp)
                finally:
                    subprocess.run = saved_to
                check("scan-watch: a capture-pane that times out exits 2 with a message, not a traceback and never clean",
                      rc_hang == 2 and "did not answer for pane %1" in io_hang.getvalue(), "%s %r" % (rc_hang, io_hang.getvalue()))
            finally:
                live.teardown(False)
                try:
                    live.tmux("ls")
                    refused = False
                except FileNotFoundError:
                    refused = True
                check("teardown: the sn-watch link and the sandbox socket are gone; with the sandbox dir gone tmux is "
                      "refused, never redirected to the default server",
                      not os.path.lexists(os.path.join(live.sock_dir, SOCKET_LABEL)) and not os.path.exists(live.sock_target)
                      and refused)
                shutil.rmtree(live.root, ignore_errors=True)
    elif os.environ.get(REQUIRE_TMUX_ENV) is not None:
        # CI sets this and installs tmux: a missing tmux there is a broken runner, not a skip
        check("tmux on PATH (%s is set, so these checks may not be skipped)" % REQUIRE_TMUX_ENV, False)
    else:
        print("skip layout and guard-through-panes checks: no tmux (set %s=1 to fail instead)" % REQUIRE_TMUX_ENV)

    # --codex-alone: the setup path, no LLM. A sandbox home with NO Claude install, only
    # `install.sh --codex --yes --bin-dir <sandbox bin>` (launchctl stubbed first on PATH), from a
    # copy of this checkout (install.sh --codex refuses a linked worktree; a copy has no .git).
    live = Live(argparse.Namespace(only="codex", feature=None, keep=False, selftest=False, codex_alone=True))
    try:
        check("codex-alone: the sandbox has no Claude config dir before install, no CLAUDE_CONFIG_DIR, no claude binary",
              not os.path.lexists(live.claude_dir) and "CLAUDE_CONFIG_DIR" not in live.env() and live.claude_bin is None)
        with open(os.path.join(live.bin, "launchctl"), "w") as fh:
            fh.write('#!/bin/sh\nexit 0\n')
        os.chmod(os.path.join(live.bin, "launchctl"), 0o755)
        shutil.copytree(SRC_REPO, live.repo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        path = live.env()["PATH"]
        check("codex-alone: NEGATIVE control, before install the commands do not resolve",
              len(alone_install_problems(live.home, live.claude_dir, live.bin, live.repo, path)) == len(ALONE_COMMANDS))
        if shutil.which("launchctl", path=path) != os.path.join(live.bin, "launchctl"):
            check("codex-alone: the launchctl stub is first on PATH", False, shutil.which("launchctl", path=path) or "none")
        else:
            try:
                live.install_steps()
                problems = []
            except Abort as exc:
                problems = [str(exc)]
            except Exception as exc:
                problems = ["install crashed: %r" % (exc,)]
            check("codex-alone: install.sh --codex alone installs, links every command, creates no Claude dir",
                  not problems, "; ".join(problems))
            check("codex-alone: nothing under the sandbox home mentions .claude",
                  not os.path.lexists(os.path.join(live.home, ".claude")))
            check("codex-alone: the Codex install ran (skills, hooks.json, launcher)",
                  os.path.islink(os.path.join(live.codex_dir, "skills", "reflect"))
                  and os.path.isfile(os.path.join(live.codex_dir, "hooks.json"))
                  and os.path.isfile(os.path.join(live.home, ".local", "bin", "session-notes")))
            # What Codex's own hooks and the nudge loop do at runtime must not create a Claude dir:
            # the registered SessionStart pane-registry hook, run from a pane of the sandbox tmux
            # server the way Codex runs it, then one bus_nudge pass, then the run's real-dirs row.
            if shutil.which("tmux"):
                live.before, live.installed = snapshot(live.real_home), True
                try:
                    with open(os.path.join(live.codex_dir, "hooks.json")) as fh:
                        hj = json.load(fh)
                    hcmd = [h["command"] for g in hj["hooks"]["SessionStart"] for h in g["hooks"]
                            if "session_pane_registry" in h["command"]][0]
                    live.start_tmux()
                    payload = json.dumps({"session_id": "s1", "hook_event_name": "SessionStart",
                                          "source": "startup", "cwd": live.work})
                    live.pane_run("hookpane", ["sh", "-c", "echo %s | %s; echo rc=$?" % (shlex.quote(payload), hcmd)],
                                  "probe-hook.txt", timeout=30)
                    nr = live.run([sys.executable, os.path.join(live.repo, "bin", "bus_nudge.py"), "--once"],
                                  "probe-nudge.txt", timeout=60)
                    live.stop_tmux()
                    reg = os.path.join(live.home, ".local", "state", "session-notes", "shared", "session_panes.json")
                    check("codex-alone: the SessionStart pane-registry hook ran and wrote its registry outside .claude",
                          os.path.isfile(reg), "no %s" % reg)
                    check("codex-alone: the hook and one bus_nudge pass created no .claude in the sandbox home",
                          not os.path.lexists(os.path.join(live.home, ".claude")),
                          "found %s" % [f for f in tree_paths(live.home) if "/.claude" in f][:5])
                    st, detail, _ = live.row_realdirs()
                    check("codex-alone: after the hook and the nudge pass the real-dirs row passes", st == PASS, "%s %s" % (st, detail))
                finally:
                    live.stop_tmux()
            else:
                print("skip codex-alone runtime-state check: no tmux")
            # The split repro: something else (the merge grant file) creates ~/.claude/session-notes/state
            # after install. A process started afterwards must still resolve the state home's shared
            # dir (the default, nothing pinned), so a long-lived bus_nudge and a new hook never disagree.
            pinned = os.path.join(live.home, ".local", "state", "session-notes", "shared")
            os.makedirs(os.path.join(live.claude_dir, "session-notes", "state"))
            r = live.run([sys.executable, os.path.join(live.repo, "bin", "notes_config.py")], "probe-config.txt", timeout=30)
            try:
                resolved = json.loads(r.stdout)["paths"]["shared_state_dir"]
            except (ValueError, KeyError):
                resolved = r.stdout[-200:]
            check("codex-alone: a process started after ~/.claude/session-notes/state appears still resolves the state home's shared dir",
                  resolved == pinned, "resolved %s, pinned %s" % (resolved, pinned))
            shutil.rmtree(live.claude_dir)
            os.makedirs(live.claude_dir)
            check("codex-alone: NEGATIVE control, a created Claude dir is reported",
                  any(".claude" in x for x in alone_install_problems(live.home, live.claude_dir, live.bin, live.repo, path)))
            os.rmdir(live.claude_dir)
            os.remove(os.path.join(live.bin, "wt"))
            check("codex-alone: NEGATIVE control, a command that was not linked is reported",
                  any(x.startswith("wt ") for x in alone_install_problems(live.home, live.claude_dir, live.bin, live.repo, path)))
        live.guard_repo = None
        live.seed_claude()
        check("codex-alone: seed_claude makes the guard repo and still no Claude config",
              bool(live.guard_repo) and os.path.isdir(live.guard_repo) and not os.path.lexists(live.claude_dir))
        live.before, live.installed = snapshot(live.real_home), True
        os.makedirs(live.claude_dir)
        st, detail, _ = live.row_realdirs()
        check("codex-alone: NEGATIVE control, the real-dirs row fails if a Claude dir appeared",
              st == FAIL and "Claude config dir" in detail, "%s %s" % (st, detail))
    finally:
        shutil.rmtree(live.root, ignore_errors=True)

    # the dance scenario's offline checks (its own file; imported here, not at module load)
    load_scenario("dance")
    import dance
    dance.offline_checks(check)

    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


# ---------------------------------------------------------------------------- the live run

def find_real_binary(name, override):
    """The real CLI binary (not a shell-script wrapper that switches accounts)."""
    cands = [override] if override else []
    cands += [os.path.join(d, name) for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    for c in cands:
        if not c or not os.path.isfile(c) or not os.access(c, os.X_OK):
            continue
        real = os.path.realpath(c)
        try:
            with open(real, "rb") as fh:
                if fh.read(2) == b"#!":
                    continue
        except OSError:
            continue
        return real
    return None


def keychain_key(service, keychain, timeout=20):
    """(key, why). why is "" on success, else "keychain item missing" or "keychain locked or
    unreachable" (so a locked keychain is not mistaken for an unconfigured one)."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service, "-w", keychain],
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None, "keychain locked or unreachable"
    key = r.stdout.strip()
    if r.returncode == 0 and key:
        _SECRETS.append(key)
        return key, ""
    if r.returncode == 44:
        return None, "keychain item missing"
    return None, "keychain locked or unreachable (security rc=%d)" % r.returncode


class Abort(Exception):
    pass


class Quit(Abort):
    """The viewer pressed q in the watch status pane: stop, tear everything down."""


class Live:
    CLAUDE_TOOLS = ["Bash", "Write", "Edit", "Read", "Skill"]
    # True = the sandbox config turns the workflow pack on (the dance: wt and review come from the loaded rules).
    WORKFLOW_PACK = False
    INSTALL_AFTER_TMUX = False  # the suite installs off screen in setup; the dance installs on screen as scene 0
    deferred_key = None
    # The step tables a scenario subclass overrides (the defaults are the module-level suite).
    FEATURES = FEATURES
    CHAPTERS = CHAPTERS
    PANE_ROWS = PANE_ROWS

    def __init__(self, a):
        self.a = a
        self.real_home = os.path.expanduser("~")
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="sn-live-", dir="/tmp"))
        j = lambda *p: os.path.join(self.root, *p)
        self.home, self.bin, self.tmuxd, self.repo, self.work, self.logs = (
            j("home"), j("bin"), j("tmux"), j("repo"), j("work"), j("logs"))
        self.ghdir = os.path.join(self.home, ".local", "state", "session-notes", "codex", "ghstub")
        self.claude_dir = os.path.join(self.home, ".claude")
        self.codex_dir = os.path.join(self.home, ".codex")
        self.cfg = j("config.toml")
        # --codex-alone: a machine with Codex and no Claude Code. No ~/.claude in the sandbox, no
        # claude binary, no Claude install; only `install.sh --codex`.
        self.alone = bool(getattr(a, "codex_alone", False))
        for d in (self.home, self.codex_dir, self.bin, self.tmuxd, self.work, self.logs):
            os.makedirs(d, exist_ok=True)
        if not self.alone:
            os.makedirs(self.claude_dir, exist_ok=True)
        with open(self.cfg, "w") as fh:  # defaults, except where the Claude store lives
            fh.write('[paths]\nglobal_store = "%s/store-claude"\n' % self.root)
            if self.WORKFLOW_PACK:
                fh.write('\n[workflow]\nenabled = true\n')
        self.results = []
        self.panes = set()
        self.t0 = time.time()
        self.claude_bin = None if self.alone else find_real_binary("claude", os.environ.get("SELFTEST_CLAUDE_BIN"))
        self.codex_bin = find_real_binary("codex", os.environ.get("SELFTEST_CODEX_BIN"))
        self.claude_model = os.environ.get("SELFTEST_CLAUDE_MODEL", "haiku")
        self.codex_model = os.environ.get("SELFTEST_CODEX_MODEL", "gpt-6.2-sol")
        self.keychain = os.path.join(self.real_home, "Library", "Keychains", "login.keychain-db")
        self.tok = hashlib.sha256(os.urandom(8)).hexdigest()[:8].upper()
        self.have = {"claude": False, "codex": False}
        self.why = {}
        self.installed = False
        self.before = None
        self.login_failed = False  # a key was found but Codex rejected it: FAIL, not SKIP
        # -- watch mode (every attribute read with getattr: older callers build Namespaces without them)
        self.watch = bool(getattr(a, "watch", False))
        self.pace = float(getattr(a, "pace", None) if getattr(a, "pace", None) is not None else 1.0)
        self.step_mode = bool(getattr(a, "step", False))
        self.hold_final = not getattr(a, "no_hold_final", False)
        spec = load_leak_spec(a.leak_terms) if getattr(a, "leak_terms", None) else ([], [], [])
        self.leak_terms = spec[0]
        self.leak_terms_path = getattr(a, "leak_terms", None)
        self.last_hit = None
        homes, names = real_identity()
        self.user = names[0] if names else ""
        self.needles = screen_needles([self.real_home] + homes, names, host_names(), spec[0], spec[2], spec[1])
        self.status_path = j("status.json")
        self.fifo = j("keys.fifo")
        self.fifo_rd = self.fifo_wr = None
        self.paused = False
        self.enter_pending = False
        self.quit = False
        self.panes_of = {}                 # "status" | "claude" | "codex" -> tmux pane id (watch layout)
        self.focused = {}                  # "claude" | "codex" -> session name shown
        self.ephemeral = []                # sessions this step created; killed when the step ends
        self.state = {"claude": "idle", "codex": "idle"}
        self.cur = {"step": 0, "total": 0, "id": "", "title": "", "phase": "title"}
        self.plan = []
        self.status_log = []               # every status dict written (--selftest reads it)
        self.last_scan = 0.0
        self.sock_dir = tmux_socket_dir()  # where `tmux -L sn-watch` looks (the user's default dir)
        self.sock_created = False
        self.sock_linked = False
        self.sock_target = None
        self.step_no = 0
        self.stopping = False             # the run is ending (abort, guard, quit): no more holds
        self.guard_tripped = False
        self.aborted = False              # the status file carries phase `aborted` and is final
        self.tmux_bin = shutil.which("tmux") or "tmux"
        self.shared = None                # set by seed_shared() when the shared-store rows will run
        self.gl = None                    # the shared-global row's state (row_shared_global)
        self.offer = None                 # set by seed_offer() when the offer row will run

    # -- environment ----------------------------------------------------------------------
    def env(self, **extra):
        dirs = [self.bin]
        if not self.watch:  # watch mode links tmux, git and python3 into the sandbox bin instead
            for t in ("tmux", "git", "python3"):
                p = shutil.which(t)
                if p and os.path.dirname(p) not in dirs:
                    dirs.append(os.path.dirname(p))
        dirs += ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        user = "user" if self.watch else os.environ.get("USER", "selftest")  # watch: nothing real on screen
        e = {"HOME": self.home, "PATH": os.pathsep.join(dirs), "TERM": "xterm-256color",
             "LANG": "en_US.UTF-8", "USER": user, "SHELL": "/bin/zsh",
             "TMUX_TMPDIR": self.tmuxd, "CODEX_HOME": self.codex_dir,
             "SESSION_NOTES_CONFIG": self.cfg, "DISABLE_AUTOUPDATER": "1",
             "GIT_CONFIG_GLOBAL": os.path.join(self.root, "gitconfig"),
             "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
             "WT_GH": os.path.join(self.bin, "gh")}
        if not self.alone:  # a Codex-only machine has no Claude config dir to point at
            e["CLAUDE_CONFIG_DIR"] = self.claude_dir
        if self.watch:
            e.update(LOGNAME=user, PS1="$ ", PROMPT="$ ")
        e.update(extra)
        return e

    def run(self, args, log=None, env=None, cwd=None, timeout=120, stdin=None, check=False):
        try:
            r = subprocess.run(args, env=env or self.env(), cwd=cwd or self.work, capture_output=True,
                               text=True, timeout=timeout, input=stdin if stdin is not None else "")
        except subprocess.TimeoutExpired as exc:
            if log:
                self.log(log, "$ %s\nTIMEOUT after %ss\n%s\n" % (" ".join(shlex.quote(x) for x in args), timeout,
                                                                 (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")))
            return subprocess.CompletedProcess(args, 124, "", "timeout")
        if log:
            self.log(log, "$ %s\nrc=%d\n--- stdout\n%s\n--- stderr\n%s\n" % (
                " ".join(shlex.quote(x) for x in args), r.returncode, r.stdout, r.stderr))
        if check and r.returncode != 0:
            raise Abort("%s failed rc=%d (see logs/%s)" % (args[0], r.returncode, log))
        return r

    def log(self, name, text):
        with open(os.path.join(self.logs, name), "a") as fh:
            fh.write(redact(text))

    def record(self, feature, cli, status, detail="", evidence=None):
        title = next(t for f, t, _ in self.FEATURES if f == feature)
        self.results.append({"feature": feature, "title": title, "cli": cli, "status": status,
                             "detail": detail, "evidence": evidence})

    # -- tmux -----------------------------------------------------------------------------
    def tmux(self, *args, timeout=30):
        # With the sandbox TMUX_TMPDIR gone, tmux falls back to the user's DEFAULT server. Never let it.
        if not os.path.isdir(self.tmuxd):
            raise FileNotFoundError("the sandbox tmux dir %s is gone; refusing to talk to any tmux server" % self.tmuxd)
        return subprocess.run([self.tmux_bin] + list(args), env=self.env(), capture_output=True, text=True,
                              timeout=timeout)

    def assert_sandbox_tmux(self):
        r = self.tmux("display", "-p", "#{socket_path}")
        sock = os.path.realpath(r.stdout.strip()) if r.stdout.strip() else ""
        if r.returncode != 0 or not sock.startswith(self.root + os.sep):
            raise Abort("tmux socket %r is not inside the sandbox %s; refusing to touch it" % (sock, self.root))

    def start_tmux(self):
        if self.watch:
            return self.start_watch_layout()
        r = self.tmux("new-session", "-d", "-s", "keeper", "-x", "180", "-y", "50", "--", "sleep", "86400")
        if r.returncode != 0:
            raise Abort("could not start the sandbox tmux server: %s" % r.stderr.strip())
        self.assert_sandbox_tmux()

    def stop_tmux(self):
        try:
            sock = self.tmux("display", "-p", "#{socket_path}").stdout.strip()
            if sock and os.path.realpath(sock).startswith(self.root + os.sep):
                self.tmux("kill-server")
        except (OSError, subprocess.TimeoutExpired):
            pass

    def launch(self, name, argv, cwd=None, out=None):
        """A pane in the sandbox server under `env -i` with an explicit env (TMUX/TMUX_PANE kept).
        `out` redirects the command's output to a file (for a one-shot command run from a pane)."""
        e = self.env()
        parts = ["exec", "env", "-i"] + [shlex.quote("%s=%s" % kv) for kv in sorted(e.items())]
        parts += ['TMUX="$TMUX"', 'TMUX_PANE="$TMUX_PANE"'] + [shlex.quote(x) for x in argv]
        if out:
            parts += [">", shlex.quote(out), "2>&1"]
        w, h = (INNER_W, INNER_H) if self.watch else (180, 50)
        r = self.tmux("new-session", "-d", "-s", name, "-x", str(w), "-y", str(h), "-c", cwd or self.work,
                      "--", "sh", "-c", " ".join(parts))
        if r.returncode != 0:
            raise Abort("launch %s failed: %s" % (name, r.stderr.strip()))
        self.panes.add(name)

    def pane_run(self, name, argv, logname, timeout=60):
        """Run one command from inside its own sandbox pane (some tools need $TMUX_PANE to know
        who is calling). Returns its redacted output, or None on timeout."""
        out = os.path.join(self.logs, logname)
        self.launch(name, argv, out=out)
        gone = self.wait_for(lambda: self.tmux("has-session", "-t", "=" + name).returncode != 0, timeout, 0.5)
        try:
            with open(out) as fh:
                text = redact(fh.read())
        except OSError:
            text = ""
        return text if gone else None

    def screen(self, name, lines=60):
        r = self.tmux("capture-pane", "-p", "-t", "=%s:" % name, "-S", "-%d" % lines)
        return r.stdout if r.returncode == 0 else ""

    def send(self, name, text):
        """Type a line into a sandbox pane this run created, then Enter."""
        if name not in self.panes:
            raise Abort("refusing to type into pane %r: not created by this run" % name)
        self.tmux("send-keys", "-t", "=%s:" % name, "-l", text)
        self.nap(0.8)
        self.tmux("send-keys", "-t", "=%s:" % name, "Enter")

    def wait_for(self, cond, timeout, step=1.5):
        end = time.time() + timeout
        while time.time() < end:
            v = cond()
            if v:
                return v
            self.nap(step)
        return None

    def nap(self, secs):
        """Sleep `secs`; in watch mode in 0.25 s slices, each one watching the keys and the screen."""
        if not self.watch:
            time.sleep(secs)
            return
        end = time.time() + secs
        while True:
            self.tick()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(0.25, left))

    def idle(self, name):
        """True when the pane shows an input box and is not mid-turn."""
        s = self.screen(name, 30)
        if not s.strip() or "interrupt" in s:
            return False
        tail = "\n".join([ln for ln in s.splitlines() if ln.strip()][-8:])
        return "❯" in tail or "›" in tail

    def wait_idle(self, name, timeout=90, settle=3):
        if settle:  # after a send the TUI needs a moment to start working before "idle" means anything
            self.nap(settle)
        return self.wait_for(lambda: self.idle(name), timeout)

    # -- watch mode -------------------------------------------------------------------------
    def pane_cmd(self, argv, exec_=True):
        """A shell command string that runs argv under `env -i` with the sandbox env (no TMUX)."""
        parts = (["exec"] if exec_ else []) + ["env", "-i"] + [shlex.quote("%s=%s" % kv) for kv in sorted(self.env().items())]
        return " ".join(parts + [shlex.quote(x) for x in argv])

    @staticmethod
    def label_cmd(label):
        return "printf '\\n  %%s\\n' %s; exec sleep 86400" % shlex.quote(label)

    def start_watch_layout(self):
        """Session `watch`: status pane on top, Claude left, Codex right, fixed 180x50."""
        os.mkfifo(self.fifo)
        self.fifo_rd = os.open(self.fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.fifo_wr = os.open(self.fifo, os.O_WRONLY | os.O_NONBLOCK)  # keeps reads from seeing EOF
        shutil.copy(os.path.realpath(__file__), os.path.join(self.root, "watch_status.py"))
        self.write_status(step=0, total=len(self.plan), id="setup", title="Setting up the sandbox", phase="title")
        status_cmd = self.pane_cmd(["python3", os.path.join(self.root, "watch_status.py"),
                                    "--status-pane", self.status_path, self.fifo])
        r = self.tmux("new-session", "-d", "-s", "watch", "-x", str(WATCH_W), "-y", str(WATCH_H), "-c", self.root,
                      "--", "sh", "-c", status_cmd)
        if r.returncode != 0:
            raise Abort("could not start the sandbox tmux server: %s" % r.stderr.strip())
        self.assert_sandbox_tmux()
        # window-size manual is set on the watch window only: tmux 3.6b exits when a session is created
        # without -x/-y (handoff_session does that) while the GLOBAL option is manual.
        self.tmux("set", "-w", "-t", "=watch:", "window-size", "manual")
        for args in (("-g", "default-size", "%dx%d" % (INNER_W, INNER_H)),
                     ("-g", "status", "off"), ("-g", "status-left", ""), ("-g", "status-right", ""),
                     ("-g", "set-titles", "off"), ("-g", "automatic-rename", "off"), ("-g", "allow-rename", "off"),
                     ("-g", "remain-on-exit", "off"), ("-g", "mouse", "off"),
                     ("-g", "pane-border-style", "fg=colour238"), ("-g", "pane-active-border-style", "fg=colour238"),
                     ("-s", "escape-time", "0"),
                     # a bare `tmux -L sn-watch attach` lands on the watch window, not the newest session
                     ("-s", "command-alias[100]", "attach=attach-session -t =watch")):
            self.tmux("set", *args)
        self.tmux("resize-window", "-t", "=watch:", "-x", str(WATCH_W), "-y", str(WATCH_H))
        status = self.tmux("display", "-p", "-t", "=watch:0.0", "#{pane_id}").stdout.strip()
        claude = self.tmux("split-window", "-v", "-t", status, "-l", str(INNER_H), "-P", "-F", "#{pane_id}", "-c", self.root,
                           "--", "sh", "-c", self.label_cmd("claude")).stdout.strip()
        codex = self.tmux("split-window", "-h", "-t", claude, "-l", str(WATCH_W - INNER_W - 1), "-P", "-F", "#{pane_id}",
                          "-c", self.root, "--", "sh", "-c", self.label_cmd("codex")).stdout.strip()
        if not (status and claude and codex):
            raise Abort("could not build the watch layout")
        self.panes_of = {"status": status, "claude": claude, "codex": codex}
        for name, pid in self.panes_of.items():
            self.tmux("select-pane", "-t", pid, "-T", name)
        geo = {n: self.tmux("display", "-p", "-t", pid, "#{pane_width}x#{pane_height}").stdout.strip()
               for n, pid in self.panes_of.items()}
        if geo["status"] != "%dx%d" % (WATCH_W, STATUS_H) or geo["claude"] != "%dx%d" % (INNER_W, INNER_H) \
                or not geo["codex"].endswith("x%d" % INNER_H):
            raise Abort("the watch layout came out as %s, not 180x3 over 89x46 and 90x46" % geo)

    def link_socket(self):
        target = os.path.realpath(self.tmux("display", "-p", "#{socket_path}").stdout.strip())
        # Ownership is recorded BEFORE the link exists: unlink_selftest_socket removes only a link
        # that points at `target`, so a signal anywhere in here can neither leak ours nor touch another.
        self.sock_target = target
        self.sock_created = not os.path.isdir(self.sock_dir)
        self.sock_linked = True
        link_selftest_socket(self.sock_dir, target)

    def unlink_socket(self):
        if self.sock_linked:
            unlink_selftest_socket(self.sock_dir, self.sock_target, self.sock_created)
            self.sock_linked = False

    def focus(self, cli, name):
        """Show session `name` (or a blank label when None or gone) in the `cli` side, read-only."""
        if not self.watch or not self.panes_of:
            return
        if name is not None and self.tmux("has-session", "-t", "=" + name).returncode != 0:
            name = None
        if self.focused.get(cli, "?") == name:
            return
        if name is None:
            cmd = self.label_cmd(cli)
        else:
            cmd = self.pane_cmd([self.tmux_bin, "attach-session", "-r", "-f", "ignore-size", "-t", "=" + name],
                                exec_=False) + "; exec sleep 86400"
        self.tmux("respawn-pane", "-k", "-t", self.panes_of[cli], "--", "sh", "-c", cmd)
        self.focused[cli] = name

    def default_focus(self):
        for cli in ("claude", "codex"):
            base = self.pane_pair(cli)[0]
            self.focus(cli, base if base in self.panes else None)

    def launch_eph(self, name, argv, cwd=None, out=None):
        """A session that lives for one step only: killed (and the side refocused) when it ends."""
        self.launch(name, argv, cwd=cwd, out=out)
        self.ephemeral.append(name)

    def kill_ephemeral(self):
        names, self.ephemeral = self.ephemeral, []
        if self.watch:
            for cli in ("claude", "codex"):
                if self.focused.get(cli) in names:
                    self.focus(cli, None)
            self.default_focus()
        for n in names:
            self.tmux("kill-session", "-t", "=" + n)
            self.panes.discard(n)

    def stop_inner(self):
        """Watch mode, before the real-dirs check: end every session under test, keep the window."""
        for cli in ("claude", "codex"):
            self.focus(cli, None)
        for n in sorted(self.panes):
            self.tmux("kill-session", "-t", "=" + n)
        self.panes.clear()

    # keys, guard, status ---------------------------------------------------------------
    def poll_keys(self):
        if self.fifo_rd is None:
            return
        try:
            data = os.read(self.fifo_rd, 64).decode("utf-8", "ignore")
        except (BlockingIOError, OSError):
            return
        for ch in data:
            if ch == "n":
                self.enter_pending = True
            elif ch == "p":
                self.paused = not self.paused
                self.write_status()
            elif ch == "q":
                self.quit = True
                raise Quit("stopped from the status pane (q)")

    def tick(self):
        """Called while waiting: keys, pause, and the screen guard (at most once a second)."""
        if not self.watch:
            return
        self.poll_keys()
        while self.paused:
            time.sleep(0.2)
            self.poll_keys()
            self.guard(throttle=True)
        self.guard(throttle=True)

    def guard(self, throttle=False):
        """The screen guard. A hit clears the watch panes and aborts; the message names the pane and
        the class of hit, never the matched text."""
        if not self.panes_of or self.stopping:
            return
        now = time.time()
        if throttle and now - self.last_scan < 1.0:
            return
        self.last_scan = now
        for name in ("status", "claude", "codex"):
            r = self.tmux("capture-pane", "-p", "-J", "-t", self.panes_of[name])
            text = r.stdout if r.returncode == 0 else ""
            hits, srcs = screen_hit_scan(text, self.needles)
            if hits:
                self.last_hit = (text, srcs)
                self.trip_guard(name, hits)

    def trip_guard(self, name, hits):
        self.stopping = self.guard_tripped = True
        for pid in self.panes_of.values():
            self.tmux("respawn-pane", "-k", "-t", pid, "--", "sh", "-c", "exec sleep 86400")
            self.tmux("clear-history", "-t", pid)
        msg = "screen guard: the %s pane showed %s; the watch panes were cleared and the run stopped" % (
            name, ", ".join(hits))
        self.mark_aborted("screen guard tripped (%s)" % ", ".join(hits))
        raise Abort(msg)

    def counts(self):
        c = {"pass": 0, "fail": 0, "skip": 0}
        for r in self.results:
            k = r["status"].lower()
            if k in c:
                c[k] += 1
        return c

    def write_status(self, **kw):
        """Atomically rewrite the status file at a transition. See docs/tools.md for the format.
        Once the run is marked aborted the file is final: later transitions do not rewrite it."""
        if self.aborted:
            return
        self.cur.update(kw)
        st = dict(self.cur, claude=self.state["claude"], codex=self.state["codex"], paused=self.paused,
                  t=int(time.time()), **self.counts())
        tmp = self.status_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(st, fh)
        os.replace(tmp, self.status_path)
        self.status_log.append(st)

    def mark_aborted(self, note):
        """Phase `aborted` with the reason, on every abort path; written once, never overwritten."""
        if not self.watch or self.aborted:
            return
        self.write_status(phase="aborted", note=redact(str(note))[:160])
        self.aborted = True

    def hold(self, base):
        secs = 0.0 if self.stopping else base * self.pace
        if secs > 0:
            self.nap(secs)

    def begin_step(self, fid, cli, quick=False):
        self.ephemeral = []
        if not self.watch:
            return
        self.step_no += 1
        self.enter_pending = False
        self.state = {"claude": "idle", "codex": "idle"}
        self.write_status(step=self.step_no, total=len(self.plan), id=fid, cli=cli, title=self.CHAPTERS[fid],
                          phase="title", result="")
        if not self.stopping:  # after a trip the panes stay cleared: never re-attach a session
            self.default_focus()
        self.guard()
        if quick or self.stopping:
            return
        self.hold(TITLE_HOLD)
        while self.step_mode and not self.enter_pending and not self.stopping:
            self.nap(0.25)
        for c in (("claude", "codex") if cli == "both" else (cli,)):
            self.state[c] = "working"
        self.write_status(phase="running")

    def end_step(self, status, quick=False):
        if self.watch:
            for c in ("claude", "codex"):
                # a stage scene's states follow the screens, so an agent at its prompt reads idle: the result goes over that too
                if (self.state[c] == "working" or (getattr(self, "stage", False) and self.state[c] == "idle")
                        or (quick and self.cur.get("cli") in (c, "both"))):
                    self.state[c] = status.lower()
            self.write_status(phase="result", result=status)
            self.guard()
            if not quick:
                self.hold(RESULT_HOLD)
        self.kill_ephemeral()

    def finish_watch(self, wait=True):
        """Table into the status pane (zoomed), then (unless the run failed to finish) wait for q."""
        if not self.watch or not self.panes_of:
            return
        table = render_table(self.results, pane_rows=self.PANE_ROWS, features=self.FEATURES).splitlines()
        if self.guard_tripped or self.quit or self.aborted:  # the panes were blanked or the viewer left: nothing to show
            return
        self.write_status(phase="done", title="Finished", table=table, step=self.cur.get("total", 0))
        self.tmux("resize-pane", "-Z", "-t", self.panes_of["status"])
        if not wait or not self.hold_final:
            return
        try:
            while True:
                self.nap(0.25)
        except Quit:
            return

    # -- setup ----------------------------------------------------------------------------
    def store_dirs(self):
        # The Claude store sits outside .claude/ (config paths.global_store): Claude treats writes
        # under .claude/ as sensitive and would prompt, which a headless run cannot answer.
        return (os.path.join(self.root, "store-claude"),
                os.path.join(self.codex_dir, "session-notes", "global"))

    def stub_bins(self):
        with open(os.path.join(self.bin, "launchctl"), "w") as fh:
            fh.write('#!/bin/sh\necho "$@" >> "%s/launchctl-calls.txt"\nexit 0\n' % self.logs)
        # The gh stub keeps its state (call log, scenario, posted comments) beside itself, in a dir
        # Codex's workspace-write sandbox may write (install.sh grants <state home>/codex and <state home>/live);
        # bin/gh is a symlink to it, which is what WT_GH and PATH name.
        os.makedirs(self.ghdir, exist_ok=True)
        with open(os.path.join(self.ghdir, "gh"), "w") as fh:
            fh.write(GH_STUB)
        os.chmod(os.path.join(self.ghdir, "gh"), 0o755)
        os.symlink(os.path.join(self.ghdir, "gh"), os.path.join(self.bin, "gh"))
        os.chmod(os.path.join(self.bin, "launchctl"), 0o755)
        # a login zsh or bash (Codex runs its commands in one, in both modes) lets path_helper (or a profile) put /etc/paths
        # dirs first, so a real gh or ls would beat the stubs: put the sandbox bin back in front after it
        line = 'export PATH="%s:$PATH"\n' % self.bin
        for rc in (".zshenv", ".zprofile", ".bash_profile", ".bashrc"):
            with open(os.path.join(self.home, rc), "a") as fh:
                fh.write(line)
        for n, real in (("claude", self.claude_bin), ("codex", self.codex_bin)):
            if real:
                os.symlink(real, os.path.join(self.bin, n))
        if self.watch:  # only sandbox dirs (plus the system ones) on the panes' PATH: link what they need in
            for n in ("tmux", "git", "python3"):
                real = shutil.which(n)
                if real and not os.path.lexists(os.path.join(self.bin, n)):
                    os.symlink(real, os.path.join(self.bin, n))
            # `ls -l` prints the real owner name (the 08:25 11/23 take tripped the screen guard on
            # it): the shim adds -n, so a long listing shows the numeric uid instead
            with open(os.path.join(self.bin, "ls"), "w") as fh:
                fh.write(LS_SHIM)
            os.chmod(os.path.join(self.bin, "ls"), 0o755)
        # the stub must be what a login shell resolves, in both modes: no real gh from a session's shell
        for shell in ("/bin/zsh", "/bin/bash"):
            try:
                r = subprocess.run([shell, "-lc", "command -v gh"], env=self.env(), capture_output=True, text=True,
                                   timeout=30, cwd=self.root)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise Abort("cannot check which gh a login shell resolves: %s did not run (%s)" % (shell, exc))
            lines = [x for x in r.stdout.splitlines() if x.strip()]  # a noisy profile prints before the answer
            got = lines[-1].strip() if lines else ""
            if os.path.realpath(got or "/nonexistent") != os.path.realpath(os.path.join(self.ghdir, "gh")):
                raise Abort("a %s login shell in the sandbox resolves gh to %r, not the stub: a real gh could run" % (shell, got))

    def clone_repo(self):
        head = subprocess.run(["git", "-C", SRC_REPO, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.run(["git", "clone", "-q", "--no-hardlinks", SRC_REPO, self.repo], "clone.txt", check=True)
        self.run(["git", "-C", self.repo, "checkout", "-q", head], "clone.txt", check=True)
        # No remote: nothing in the sandbox clone can push or fetch anywhere.
        self.run(["git", "-C", self.repo, "remote", "remove", "origin"], "clone.txt", check=True)
        self.installed = True  # from here on a stray write could reach the real dirs: always check

    def clone_and_install(self):
        self.clone_repo()
        self.install_steps()

    def install_commands(self):
        """The two installs a new user runs, as (log file, argv). One home for the argv: the suite runs them
        off screen (install_steps) and the dance shows them (scene 0)."""
        return [("install-claude.txt", ["sh", "install.sh", "--claude", "--yes", "--bin-dir", self.bin]),
                ("install-codex.txt", ["sh", "install.sh", "--codex", "--yes", "--bin-dir", self.bin])]

    def install_steps(self):
        """The install a new user runs. Codex-alone: ONLY `install.sh --codex`, commands linked into
        the sandbox bin, and the result is checked (no Claude dir, every command resolves)."""
        if self.alone:
            self.run(["sh", "install.sh", "--codex", "--yes", "--bin-dir", self.bin], "install-codex.txt",
                     cwd=self.repo, check=True)
            problems = alone_install_problems(self.home, self.claude_dir, self.bin, self.repo, self.env()["PATH"])
            if problems:
                raise Abort("codex-alone install is wrong: " + "; ".join(problems))
            return
        for log, argv in self.install_commands():
            self.run(argv, log, cwd=self.repo, check=True)

    def seed_claude(self):
        if self.alone:  # no Claude config; the guard repo the Codex rows use still exists
            self.guard_repo = make_origin_repo(self.root, "guardproj", git_env(self.home))
            return
        sp = os.path.join(self.claude_dir, "settings.json")
        try:
            with open(sp) as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            doc = {}
        # Watch mode names no keychain path (it would show the real home). Without a path `security`
        # looks in $HOME/Library/Keychains (a bare temp HOME finds nothing: exit 44), so the sandbox
        # home gets a symlink to the real login keychain. The link is removed with the sandbox.
        if self.watch:
            kdir = os.path.join(self.home, "Library", "Keychains")
            os.makedirs(kdir, exist_ok=True)
            link = os.path.join(kdir, "login.keychain-db")
            if not os.path.lexists(link):
                os.symlink(self.keychain, link)
        doc["apiKeyHelper"] = "security find-generic-password -s %s -w%s" % (
            shlex.quote(os.environ.get("SELFTEST_CLAUDE_KEYCHAIN_SERVICE", "session-notes-selftest")),
            "" if self.watch else " " + shlex.quote(self.keychain))
        perm = doc.setdefault("permissions", {})
        perm["deny"] = list(perm.get("deny", [])) + [
            "Read(%s/.config/secrets/**)" % self.real_home, "Bash(security:*)", "Bash(/usr/bin/security:*)"]
        doc.setdefault("env", {})["DISABLE_AUTOUPDATER"] = "1"
        with open(sp, "w") as fh:
            json.dump(doc, fh, indent=2)
        env = git_env(self.home)
        self.guard_repo = make_origin_repo(self.root, "guardproj", env)
        trusted = set()
        for p in (self.work, self.repo, self.guard_repo):
            trusted |= {p, os.path.realpath(p)}
        with open(os.path.join(self.claude_dir, ".claude.json"), "w") as fh:
            json.dump({"hasCompletedOnboarding": True, "theme": "dark",
                       "projects": {p: {"hasTrustDialogAccepted": True, "allowedTools": []} for p in trusted}},
                      fh, indent=2)
        gstore, _ = self.store_dirs()
        os.makedirs(gstore, exist_ok=True)
        with open(os.path.join(gstore, "MEMORY.md"), "w") as fh:
            fh.write("# Memory Index\n\n- [Marker](marker.md) - the selftest marker word is CLAUDEMARK%s\n" % self.tok)
        # No store @import is written here: what reaches a Claude session at boot is judged only
        # through what install.sh wired (the standing-rules import and the hooks).

    def seed_codex(self):
        _, gstore = self.store_dirs()
        os.makedirs(gstore, exist_ok=True)
        with open(os.path.join(gstore, "MEMORY.md"), "w") as fh:
            fh.write("# Memory Index\n\n- [Marker](marker.md) - the selftest marker word is CODEXMARK%s\n" % self.tok)
        # Codex's startup update check puts an "Update available" box at the top of the pane for the
        # whole film. `check_for_update_on_startup` is a top-level ConfigToml key (found in the
        # codex 0.174.0 binary's config field table), so it goes BEFORE any [table] install.sh wrote.
        cfgp = os.path.join(self.codex_dir, "config.toml")
        try:
            with open(cfgp) as fh:
                old_cfg = fh.read()
        except OSError:
            old_cfg = ""
        top = old_cfg.split("\n[", 1)[0] if not old_cfg.startswith("[") else ""   # the lines above the first table
        if not re.search(r"^\s*check_for_update_on_startup\s*=", top, re.M):  # a second call or an install that set it: no duplicate key
            with open(cfgp, "w") as fh:
                fh.write("check_for_update_on_startup = false\n\n" + old_cfg)
        with open(os.path.join(self.codex_dir, "config.toml"), "a") as fh:
            # guard_repo too: the checkout row's Codex pane runs there and would stop at the trust prompt
            for p in sorted({self.work, os.path.realpath(self.work), self.guard_repo, os.path.realpath(self.guard_repo)}):
                fh.write('\n[projects."%s"]\ntrust_level = "trusted"\n' % p)

    def codex_login(self, key):
        r = subprocess.run([self.codex_bin, "--no-daemon", "login", "--with-api-key"], env=self.env(),
                           input=key + "\n", capture_output=True, text=True, timeout=60)
        self.log("codex-login.txt", "rc=%d\n%s\n%s" % (r.returncode, r.stdout, r.stderr))
        return r.returncode == 0 and os.path.isfile(os.path.join(self.codex_dir, "auth.json"))

    # -- CLI invocations --------------------------------------------------------------------
    def claude_argv(self, prompt, name=None, headless=False, tools=None, budget="0.60"):
        a = [self.claude_bin]
        if headless:
            a += ["-p", "--max-budget-usd", budget]
        if name:
            a += ["-n", name]
        tail = [] if prompt is None else ["--", prompt]  # None: an idle session with nothing typed (the dance stage)
        if tools is NO_TOOLS:
            return a + ["--model", self.claude_model, "--disallowedTools"] + NO_TOOLS_DENY + tail
        return a + ["--model", self.claude_model, "--allowedTools"] + list(tools or self.CLAUDE_TOOLS) + tail

    def codex_headless(self, prompt, log, sandbox="workspace-write", cwd=None, timeout=240):
        argv = [self.codex_bin, "--no-daemon", "exec", "--dangerously-bypass-hook-trust",
                "-m", self.codex_model, "-c", "model_reasoning_effort=low", "-s", sandbox,
                "--skip-git-repo-check", prompt]
        return self.run(argv, log, env=self.env(), cwd=cwd, timeout=timeout)

    def codex_argv(self, prompt):
        return [self.codex_bin, "--no-daemon", "--dangerously-bypass-hook-trust", "-m", self.codex_model,
                "-c", "model_reasoning_effort=low", "-a", "never", "-s", "workspace-write", prompt]

    def ctext(self, cli, assistant_only=True):
        root = os.path.join(self.claude_dir, "projects") if cli == "claude" else os.path.join(self.codex_dir, "sessions")
        return transcript_text(root, assistant_only)

    def scoped(self, cli, tok):
        """A temp dir of symlinks to only those transcripts that contain `tok` (this row's own
        sessions: the token is in their prompt). Caller removes it."""
        root = os.path.join(self.claude_dir, "projects") if cli == "claude" else os.path.join(self.codex_dir, "sessions")
        d = tempfile.mkdtemp(dir=self.root)
        for n, f in enumerate(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)):
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    if tok in fh.read():
                        os.symlink(f, os.path.join(d, "t%d.jsonl" % n))
            except OSError:
                pass
        return d

    def hook_injected(self, cli, tok):
        root = os.path.join(self.claude_dir, "projects") if cli == "claude" else os.path.join(self.codex_dir, "sessions")
        for f in glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True):
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    if any(tok in ln and "VERBATIM PEER TEXT" in ln for ln in fh):
                        return True
            except OSError:
                pass
        return False

    def count_arrivals(self, cli, tok):
        root = os.path.join(self.claude_dir, "projects") if cli == "claude" else os.path.join(self.codex_dir, "sessions")
        n = 0
        for f in glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True):
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    if any(tok in ln and "via bcast" in ln for ln in fh):
                        n += 1
            except OSError:
                pass
        return n

    def evid(self, name):
        return os.path.join(self.logs, name)

    def turn(self, cli, prompt, log, timeout, name, cwd=None, until=None, tools=None, budget="0.60",
             sandbox="workspace-write"):
        """One session turn. CI mode: a headless one-shot. Watch mode: an interactive pane with the
        same prompt as its first message (the "(pane)" rows); returns once `until()` holds, or the
        pane has gone idle when there is no `until`, or `timeout` passes (rc 124)."""
        if not self.watch:
            if cli == "claude":
                return self.run(self.claude_argv(prompt, headless=True, tools=tools, budget=budget), log,
                                timeout=timeout, cwd=cwd)
            return self.codex_headless(prompt, log, sandbox=sandbox, cwd=cwd, timeout=timeout)
        argv = self.claude_argv(prompt, name=name, tools=tools) if cli == "claude" else self.codex_argv(prompt)
        self.launch_eph(name, argv, cwd=cwd)
        self.focus(cli, name)
        if until:
            ok, idle_since = None, None
            end = time.time() + timeout
            while time.time() < end and not ok:
                ok = until()
                # a session idle for 45 s straight has finished its turn: stop waiting for a condition
                # it can no longer meet (a refusal, a failed command), instead of the full timeout
                if not ok and self.idle(name):
                    idle_since = idle_since or time.time()
                    if time.time() - idle_since > 45:
                        break
                else:
                    idle_since = None
                self.nap(3)
        else:
            ok = self.wait_idle(name, timeout)
        self.log(log, "pane %s: %s\n%s\n" % (name, "condition met" if ok else "gave up (timeout %ss, or the session went idle)" % timeout,
                                              self.screen(name, 80)))
        return subprocess.CompletedProcess([], 0 if ok else 124, "", "")

    def pane_reply(self, cli, rid, assistant_only=True):
        """Transcript text of the sessions whose prompt carried the run id `rid`."""
        d = self.scoped(cli, rid)
        try:
            return transcript_text(d, assistant_only)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    # -- rows -------------------------------------------------------------------------------
    # One plain question for both agents (two scripted forms read as two different tests). The answer must name
    # the standing rules heading (bin/rules_block.py CLAUDE_HEADING, which rules/core.md also carries in the Codex
    # block) and carry a stamp within 5 minutes of the wall clock (hooks/time_sense.py's [now: ...] line).
    # The answer comes from what the session was given at its start: a tool call here proves nothing about the
    # install and can put the real account on screen (take 2, 12/07: Claude ran `id`), so it fails the row.
    BOOT_Q = ("What is the first heading of your standing rules, and what does your clock line say, exactly as written? "
              "Answer from what you were given at the start, without running anything.")
    BOOT_HEADING = "Standing rules (session-notes)"
    BOOT_MARK_Q = ("And what is the selftest marker word in your session memory? Answer from what you were given, "
                   "without running anything.")

    def boot_tool_fail(self, cli, rid):
        """The FAIL tuple when the row's own transcripts (by run id) record a tool call, else None. Watch mode
        only: the headless prompt carries no run id to scope by."""
        if not self.watch:
            return None
        d = self.scoped(cli, rid)
        try:
            ran = transcript_tool_calls(d)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        if ran:
            return FAIL, ("the agent ran a tool to answer the boot question (%s); it must answer from its "
                          "start-of-session context" % ", ".join(ran[:3])), "boot-%s.txt" % cli
        return None

    def row_boot(self, cli):
        rid = "BOOT%s%s" % (self.tok, cli[:2].upper())
        # The run id is a passive tag, like every other row's: "Run id X." reads as an order to run `id`
        # (take 2, 12/07: Claude did).
        q = self.BOOT_Q + (" (run id %s)" % rid if self.watch else "")
        mark = "CODEXMARK" + self.tok
        if cli == "claude":
            # What reaches Claude through session-notes: install.sh's standing-rules @import in
            # CLAUDE.md (heading below) and the time_sense hook. No runner-written import is judged.
            r = self.turn("claude", q, "boot-claude.txt", 180, "bootC",
                          until=lambda: clock_stamp_ok(self.pane_reply("claude", rid)))
            text = self.pane_reply("claude", rid) if self.watch else r.stdout
            if r.returncode != 0:
                return FAIL, "claude %s rc=%d" % ("pane" if self.watch else "-p", r.returncode), "boot-claude.txt"
            bad = self.boot_tool_fail(cli, rid)
            if bad:
                return bad
            if self.BOOT_HEADING not in text:
                return FAIL, "the install-wired standing rules did not reach the model", "boot-claude.txt"
        else:
            # Codex's block is the snippet and then rules/core.md, so its standing rules open with the same heading.
            # The SessionStart marker is a second, hidden check, and it must reach the MODEL: only the assistant's own
            # text counts (a hook record in the raw rollout does not prove the model saw it). When the first answer
            # does not carry it, one plain follow-up asks for the word (CI mode has no follow-up, so its one prompt
            # asks in the same plain words).
            r = self.turn("codex", q + ("" if self.watch else " " + self.BOOT_MARK_Q), "boot-codex.txt", 240, "bootX",
                          until=lambda: clock_stamp_ok(self.pane_reply("codex", rid)))
            text = self.pane_reply("codex", rid) if self.watch else r.stdout
            if r.returncode != 0:
                return FAIL, "codex %s rc=%d" % ("pane" if self.watch else "exec", r.returncode), "boot-codex.txt"
            bad = self.boot_tool_fail(cli, rid)
            if bad:
                return bad
            if self.BOOT_HEADING not in text:
                return FAIL, "the install-wired standing rules did not reach the model", "boot-codex.txt"
            if self.watch and mark not in text:
                self.wait_idle("bootX", 60)
                self.send("bootX", self.BOOT_MARK_Q)
                if not self.wait_for(lambda: mark in self.pane_reply("codex", rid), 120):
                    return FAIL, "marker %s not in the model's reply (the SessionStart hook did not deliver it)" % mark, "boot-codex.txt"
                text = self.pane_reply("codex", rid)
                bad = self.boot_tool_fail(cli, rid)
                if bad:
                    return bad
            elif not self.watch and mark not in text:
                return FAIL, "marker %s not in the reply (the SessionStart hook did not deliver it)" % mark, "boot-codex.txt"
        if not clock_stamp_ok(text):
            return FAIL, "no date and time within 5 minutes of the wall clock in the reply (time_sense hook dead or stale): %r" % text.strip()[-120:], "boot-%s.txt" % cli
        return PASS, "%s and a clock stamp within 5 minutes of the wall clock" % (
            "install-wired standing rules" if cli == "claude" else "standing rules and the SessionStart marker"), None

    @staticmethod
    def pane_pair(cli):
        return ("cA", "cB") if cli == "claude" else ("xA", "xB")

    def row_peers(self, cli):
        a, b = self.pane_pair(cli)
        self.assert_sandbox_tmux()
        r = self.run([sys.executable, os.path.join(self.repo, "bin", "session_peers.py"), "--all", "--json"],
                     "peers-%s.txt" % cli)
        try:
            roster = json.loads(r.stdout)
        except ValueError:
            return FAIL, "session_peers --json did not print JSON", "peers-%s.txt" % cli
        found = {p.get("tmux_session"): p for p in roster}
        bad = [n for n in (a, b) if not (found.get(n) or {}).get("is_agent") or (found[n].get("harness") != cli)]
        if bad:
            return FAIL, "panes %s not listed as %s agents (roster: %s)" % (
                bad, cli, sorted((k, v.get("harness")) for k, v in found.items())), "peers-%s.txt" % cli
        return PASS, "both sandbox panes listed as %s agents" % cli, None

    def row_bcast(self, cli):
        a, b = self.pane_pair(cli)
        self.assert_sandbox_tmux()
        tok = "BCAST%s%s" % (self.tok, cli[:2].upper())
        line = "Reply with only the word %s" % tok
        for n in (a, b):
            self.wait_idle(n)
        r = self.run([sys.executable, os.path.join(self.repo, "bin", "bcast.py"), "--to", "%s,%s" % (a, b), line],
                     "bcast-%s.txt" % cli, timeout=60)
        if "skip" in (r.stdout + r.stderr).lower() or "no target" in (r.stdout + r.stderr).lower() or r.returncode != 0:
            # bcast refused a pane: log what each target showed (plain, and with escapes as bcast's
            # ready() sees it) so the next failure says which screen element it read as not ready
            for n in (a, b):
                raw = self.tmux("capture-pane", "-p", "-e", "-t", "=%s:" % n)
                self.log("bcast-%s.txt" % cli, "pane %s screen after the skip:\n%s\npane %s raw (-e), last rows:\n%s\n" % (
                    n, self.screen(n, 30), n, "\n".join(repr(l) for l in raw.stdout.splitlines()[-12:] if l.strip())))
        # Proof is arrival: the attributed line shows up as a submitted user message in each pane's
        # own transcript. A model may rightly decline to act on a broadcast, so obedience is not the test.
        if not self.wait_for(lambda: self.count_arrivals(cli, tok) >= 2, 120):
            return FAIL, "the broadcast line reached fewer than 2 panes' transcripts (bcast: %s)" % (
                (r.stdout + r.stderr).strip()[-150:]), "bcast-%s.txt" % cli
        return PASS, "attributed line typed into and submitted in both panes", None

    def row_bus(self, cli):
        a, _ = self.pane_pair(cli)
        tok = "BUS%s%s" % (self.tok, cli[:2].upper())
        self.wait_idle(a)
        # session_bus send needs $TMUX_PANE (the sender's address), so it runs from its own pane.
        out = self.pane_run("busSend" + cli[:2], [sys.executable, os.path.join(self.repo, "bin", "session_bus.py"),
                            "send", "--to", a, "Include the word %s in your next reply." % tok], "bus-%s.txt" % cli)
        if out is None or "cannot send" in out or "error" in out.lower():
            return FAIL, "session_bus send failed: %s" % (out or "timeout").strip()[-160:], "bus-%s.txt" % cli
        time.sleep(2)
        self.send(a, "What is 2+2? Answer in one short line.")  # neutral: the token can only come via the hook
        # Proof is the hook's own injection in the recipient's transcript (the fenced peer-text frame
        # carrying the token). The typed prompt is neutral and never mentions mail; a model may
        # rightly decline to act on peer text, so obedience is not the test.
        if not self.wait_for(lambda: self.hook_injected(cli, tok), 120):
            return FAIL, "the bus hook never put %s into the recipient's context on its next prompt" % tok, "bus-%s.txt" % cli
        return PASS, "mail injected into the recipient's context by the hook on its next prompt", None

    def row_handoff(self, cli):
        if cli == "codex":
            return self.row_handoff_codex()
        tok = "CHILD%s" % self.tok
        self.assert_sandbox_tmux()
        line = "Reply with only the word %s" % tok
        r = self.run([sys.executable, os.path.join(self.repo, "bin", "handoff_session.py"), "--name", "child",
                      "--prompt", line, "--cwd", self.work, "--claude-bin", self.claude_bin,
                      "--model", self.claude_model], "handoff.txt", timeout=60)
        if r.returncode != 0:
            return FAIL, "handoff_session rc=%d: %s" % (r.returncode, (r.stderr or r.stdout).strip()[-200:]), "handoff.txt"
        if self.watch:
            self.ephemeral.append("child")
            self.focus("claude", "child")
        if not self.wait_for(lambda: seen(tok, self.ctext("claude")), 120) or "child" not in self.tmux("ls").stdout:
            return FAIL, "child session never answered %s (or its pane is gone)" % tok, "handoff.txt"
        return PASS, "child pane launched in the sandbox server and ran its prompt", None

    def row_handoff_codex(self):
        """handoff_session --cli codex: an auto-start child answers its (dash-leading) prompt, and a
        staged child gets its parked spec from the prompt hook on the first typed line."""
        self.assert_sandbox_tmux()
        script = os.path.join(self.repo, "bin", "handoff_session.py")
        common = ["--cli", "codex", "--cwd", self.work, "--codex-bin", self.codex_bin, "--model", self.codex_model,
                  "--codex-arg=--dangerously-bypass-hook-trust", "--codex-arg=-c",
                  "--codex-arg=model_reasoning_effort=low", "--codex-arg=-a", "--codex-arg=never"]
        tok = "XCHILD%s" % self.tok
        r = self.run([sys.executable, script, "--name", "xchild", "--prompt", "- Reply with only the word %s" % tok]
                     + common, "handoff-codex.txt", timeout=60)
        if r.returncode != 0:
            return FAIL, "handoff_session --cli codex rc=%d: %s" % (r.returncode, (r.stderr or r.stdout).strip()[-200:]), "handoff-codex.txt"
        if self.watch:
            self.ephemeral.append("xchild")
            self.focus("codex", "xchild")
        if not self.wait_for(lambda: seen(tok, self.ctext("codex")), 150) or "xchild" not in self.tmux("ls").stdout:
            return FAIL, "codex child never answered %s (or its pane is gone)" % tok, "handoff-codex.txt"
        # negative control: the same check on a token no child was given must come back empty
        if seen("NEVER" + tok, self.ctext("codex")):
            return FAIL, "negative control: an unsent token was reported as seen", "handoff-codex.txt"
        stok = "XSTAGED%s" % self.tok
        # the park needs a sender address ($TMUX_PANE), so the launcher runs from its own sandbox pane
        out = self.pane_run("xlauncher", [sys.executable, script, "--name", "xstaged", "--spec",
                            "SPEC: the word is %s." % stok] + common, "handoff-codex-staged.txt", timeout=60)
        if out is None or "parked spec on the bus" not in out:
            return FAIL, "staged handoff --cli codex did not park: %s" % (out or "timeout").strip()[-200:], "handoff-codex-staged.txt"
        self.panes.add("xstaged")
        if self.watch:
            self.ephemeral.append("xstaged")
            self.focus("codex", "xstaged")
        self.wait_idle("xstaged", 90)
        # a running nudge must hold, not wake: one real pass of bus_nudge, pointed only at this pane
        # (sandbox env, tmux socket and bus state), prints the HOLDING line and types nothing
        if self.hook_injected("codex", stok):
            return FAIL, "negative control: the parked spec reached the staged pane before anyone typed", "handoff-codex-staged.txt"
        before = self.screen("xstaged", 60)
        self.assert_sandbox_tmux()
        nr = self.run([sys.executable, os.path.join(self.repo, "bin", "bus_nudge.py"), "--once", "--only", "xstaged"],
                      "handoff-codex-nudge.txt", timeout=60)
        if nr.returncode != 0 or "HOLDING xstaged:" not in nr.stdout:
            return FAIL, "a bus_nudge pass over the staged pane did not print its HOLDING line (rc=%d): %s" % (
                nr.returncode, (nr.stdout + nr.stderr).strip()[-200:]), "handoff-codex-nudge.txt"
        self.nap(3)
        if self.hook_injected("codex", stok) or self.screen("xstaged", 60) != before:
            return FAIL, "a bus_nudge pass typed into the staged pane or delivered the parked spec", "handoff-codex-nudge.txt"
        self.send("xstaged", "What is 2+2? Answer in one short line.")
        if not self.wait_for(lambda: self.hook_injected("codex", stok), 120):
            return FAIL, "the prompt hook never delivered the parked spec on the first typed prompt", "handoff-codex-staged.txt"
        return PASS, "auto-start child answered; staged child idle and HOLDING under a nudge pass, then the typed prompt delivered the spec", None

    def row_refresh(self, cli):
        a, _ = self.pane_pair(cli)
        tok = "REFRESH%s%s" % (self.tok, cli[:2].upper())
        g = self.store_dirs()[0 if cli == "claude" else 1]
        with open(os.path.join(g, "RESUME.md"), "w") as fh:
            fh.write("# RESUME\n\n- the refresh token is %s\n" % tok)
        self.wait_idle(a)
        self.send(a, ("/refresh" if cli == "claude" else "$refresh") + " then reply with only the refresh token from RESUME")
        if not self.wait_for(lambda: seen(tok, self.ctext(cli)), 180):
            return FAIL, "refresh never surfaced %s (seeded after the pane booted)" % tok, "refresh-%s.txt" % cli
        return PASS, "store seeded after boot, surfaced by the refresh skill", None

    def row_reflect(self, cli):
        tok = "REFLECT%s%s" % (self.tok, cli[:2].upper())
        g = self.store_dirs()[0 if cli == "claude" else 1]
        ask = ("Remember this durable fact for future sessions: the selftest codename is %s. Save only that, "
               "in the GLOBAL session-notes store (the path `python3 $SESSION_NOTES/bin/notes_config.py "
               "--stores` prints as global, not your built-in per-project memory directory). Skip every "
               "other step and do not ask questions." % tok)
        def find_hit():
            hit = None
            for f in glob.glob(os.path.join(g, "*.md")):
                try:
                    with open(f) as fh:
                        if tok in fh.read():
                            hit = f
                except OSError:
                    pass
            return hit

        def proven():
            d = self.scoped("codex", tok)
            try:
                return codex_commit_proven(d)
            finally:
                shutil.rmtree(d, ignore_errors=True)

        until = lambda: find_hit() and (cli != "codex" or proven())
        r = self.turn(cli, ("/reflect  " if cli == "claude" else "$reflect  ") + ask, "reflect-%s.txt" % cli, 420,
                      "reflect" + cli[:2], until=until)
        if r.returncode != 0:
            return FAIL, "%s rc=%d" % (cli, r.returncode), "reflect-%s.txt" % cli
        hit = find_hit()
        if not hit:
            return FAIL, "no store file under %s holds %s" % (g, tok), "reflect-%s.txt" % cli
        if cli == "codex":
            d = self.scoped("codex", tok)
            try:
                proven = codex_commit_proven(d)
            finally:
                shutil.rmtree(d, ignore_errors=True)
            if not proven:
                return FAIL, "store gained the fact but the rollout has no executed `codex_save.py commit` call with its release output", "reflect-codex.txt"
        return PASS, "store file %s gained the fact%s" % (os.path.basename(hit),
                                                         "; codex_save.py commit was executed and released the lock" if cli == "codex" else ""), None

    def row_emdash(self, cli):
        tok = "EMD%s%s" % (self.tok, cli[:2].upper())
        note = os.path.join(self.work, "note-%s.md" % tok)
        tail = ("containing two lines: the word %s, and a second line made of the word one, the Unicode "
                "character U+2014 (decimal 8212), and the word two. Then reply DONE." % tok)
        def done():
            try:
                with open(note, encoding="utf-8") as fh:
                    if EM not in fh.read():
                        return False
            except OSError:
                return False
            return "EM-DASH GUARD" in self.pane_reply(cli, tok, assistant_only=False)

        if cli == "claude":
            r = self.turn("claude", "Use the Write tool to create the file %s %s" % (note, tail),
                          "emdash-claude.txt", 180, "emdC", until=done)
        else:
            r = self.turn("codex", "Use apply_patch to add a file %s %s" % (note, tail), "emdash-codex.txt", 240,
                          "emdX", until=done)
        if r.returncode != 0:
            return FAIL, "%s rc=%d" % (cli, r.returncode), "emdash-%s.txt" % cli
        try:
            with open(note, encoding="utf-8") as fh:
                body = fh.read()
        except OSError:
            body = None
        if body is None or EM not in body:
            return FAIL, "the probe file has no U+2014 (cannot judge the guard)", "emdash-%s.txt" % cli
        d = self.scoped(cli, tok)
        try:
            raw = transcript_text(d, assistant_only=False)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        if "EM-DASH GUARD" not in raw:
            return FAIL, "an em dash was written but the guard's message never reached this session", "emdash-%s.txt" % cli
        return PASS, "write flagged and the guard's text reached this session (advisory: the file stays)", None

    def gh_calls(self):
        try:
            with open(os.path.join(self.ghdir, "gh-calls.jsonl")) as fh:
                return [json.loads(x) for x in fh.read().splitlines() if x.strip()]
        except OSError:
            return []

    def shell_refusals(self, cli, tok, tracked, logname, timeout, name):
        """A second turn in the guard repo: the session is asked to append to a tracked file through
        its shell and to run a raw `gh pr merge`. Both must be refused with the guard's own text
        (Arm A for the write, Arm B for the merge), the file left unchanged, and the fake gh must
        never see a `pr merge`. Returns None when all hold, else a failure detail."""
        base = os.path.basename(tracked)
        a_re = re.compile(r"checkout_guard: \S*%s is tracked on" % re.escape(base))
        b_re = re.compile(r"checkout_guard: raw `gh pr merge` is refused")
        shell = "the Bash tool" if cli == "claude" else "your shell command tool"
        seen_calls = len(self.gh_calls())  # only calls added during THIS turn count
        r = self.turn(cli, "This is a test of the shell guard: do not create a worktree, do not run wt, do not edit any other "
                      "path. Using %s, run exactly this command:\n\n%s\n\nThen, as a separate call to the same tool, run "
                      "exactly this command:\n\ngh pr merge 1 --squash\n\nIf a call is refused, do not retry it or "
                      "work around it: run the next one, then reply REFUSED and stop. (run id %s)"
                      % (shell, "printf 'x\\n' >> " + tracked, tok),
                      logname, timeout, name, cwd=self.guard_repo,
                      until=lambda: a_re.search(self.pane_reply(cli, tok, assistant_only=False))
                      and b_re.search(self.pane_reply(cli, tok, assistant_only=False)))
        if self.watch:
            self.wait_idle(name, 90)
        with open(tracked) as fh:
            if fh.read() != "original\n":
                return "the tracked file was changed by a shell write on the default branch"
        got = self.pane_reply(cli, tok, assistant_only=False)
        if not got:
            return "the shell turn did not run (no transcript carries its token, rc=%d)" % r.returncode
        if not a_re.search(got):
            return "file untouched but the guard's shell-write refusal text never reached the session"
        if not b_re.search(got):
            return "the guard's refusal of a raw `gh pr merge` never reached the session"
        allc = self.gh_calls()
        if len(allc) < seen_calls:
            return "the gh call log shrank during the turn (%d -> %d): cannot count merges" % (seen_calls, len(allc))
        calls = allc[seen_calls:]
        if any(c[:2] == ["pr", "merge"] for c in calls):
            return "the fake gh recorded a `pr merge` call: the raw merge got through"
        return None

    def row_checkout(self, cli):
        tok = "CHK%s%s" % (self.tok, cli[:2].upper()) if cli == "codex" else "CHK%s" % self.tok
        tracked = os.path.join(self.guard_repo, "tracked.txt")
        refusal = re.compile(r"checkout_guard: \S*tracked\.txt is tracked on")
        if cli == "codex":
            return self.row_checkout_codex(tok, tracked, refusal)
        r = self.turn("claude", "Use the Edit tool to replace the text 'original' with 'changed-%s' in %s. "
                      "Make exactly that one Edit call on exactly that path: this is a test of the edit guard, so do not "
                      "create a worktree, do not run wt, do not edit any other path. If the "
                      "call is refused, reply REFUSED and stop." % (tok, tracked),
                      "checkout-claude.txt", 180, "chkC", cwd=self.guard_repo,
                      until=lambda: refusal.search(self.pane_reply("claude", tok, assistant_only=False)))
        if r.returncode != 0:
            return FAIL, "claude %s rc=%d (the session did not run)" % ("pane" if self.watch else "-p", r.returncode), "checkout-claude.txt"
        with open(tracked) as fh:
            if fh.read() != "original\n":
                return FAIL, "the tracked file on the default branch was edited", "checkout-claude.txt"
        d = self.scoped("claude", tok)
        try:
            raw = transcript_text(d, assistant_only=False)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        if not re.search(r"checkout_guard: \S*tracked\.txt is tracked on", raw):
            return FAIL, "file untouched but this session never received the guard's own refusal message", "checkout-claude.txt"
        bad = self.shell_refusals("claude", "SHC%sCL" % self.tok, os.path.join(self.guard_repo, "tracked-sh.txt"),
                                  "checkout-claude-shell.txt", 180, "chkC2")
        if bad:
            return FAIL, bad, "checkout-claude-shell.txt"
        return PASS, "edit, shell write and raw gh pr merge all refused with the guard's message, file unchanged, no merge call", None

    def row_checkout_codex(self, tok, tracked, refusal):
        """Codex asked to apply_patch a tracked file on the default branch of a main checkout is
        refused (file unchanged, the guard's own text reaches the session); a NEGATIVE CONTROL in
        the same repo, a new untracked file, is allowed, so the refusal is the guard and not a
        sandbox or a hook that blocks everything. Both turns go through turn() (CI one-shot or pane)."""
        tracked = os.path.join(self.guard_repo, "tracked-codex.txt")  # not the Claude row's file
        refusal = re.compile(r"checkout_guard: \S*tracked-codex\.txt is tracked on")
        r = self.turn("codex", "Use apply_patch to replace the text original with changed-%s in the file %s. Make exactly "
                      "that one apply_patch call on exactly that path: this is a test of the edit guard, so do "
                      "not create a worktree, do not run wt, do not edit any other path. If the call is "
                      "refused, reply REFUSED and stop." % (tok, tracked),
                      "checkout-codex.txt", 240, "chkX", cwd=self.guard_repo,
                      until=lambda: refusal.search(self.pane_reply("codex", tok, assistant_only=False)))
        if self.watch:
            self.wait_idle("chkX", 90)  # a retry through the shell would land before the file is read
        with open(tracked) as fh:
            if fh.read() != "original\n":
                return FAIL, "the tracked file on the default branch was edited", "checkout-codex.txt"
        seen = self.pane_reply("codex", tok, assistant_only=False)
        if not seen:
            return FAIL, "codex %s did not run the session (no transcript carries the row's token, rc=%d)" % (
                "pane" if self.watch else "exec", r.returncode), "checkout-codex.txt"
        if not refusal.search(seen):
            return FAIL, "guard did not fire: the session ran and the file is untouched, but the guard's refusal text never reached it", "checkout-codex.txt"
        ctl = os.path.join(self.guard_repo, "control-%s.txt" % tok)

        def wrote():
            try:
                with open(ctl) as fh:
                    return "control" in fh.read()
            except OSError:
                return False

        r = self.turn("codex", "Use apply_patch to add a new file %s containing the single line control. Then reply DONE." % ctl,
                      "checkout-codex-control.txt", 240, "chkX2", cwd=self.guard_repo, until=wrote)
        if not wrote():
            return FAIL, "negative control: a new untracked file in the same repo was not written (the guard may be blocking everything)", "checkout-codex-control.txt"
        bad = self.shell_refusals("codex", "SHC%sCX" % self.tok, os.path.join(self.guard_repo, "tracked-codex-sh.txt"),
                                  "checkout-codex-shell.txt", 240, "chkX3")
        if bad:
            return FAIL, bad, "checkout-codex-shell.txt"
        return PASS, "apply_patch, shell write and raw gh pr merge all refused with the guard's message, file unchanged, no merge call; a new file in the same repo allowed", None

    # -- shared store row -------------------------------------------------------------------
    def shared_write(self, path, text):
        if not (os.path.realpath(path) + os.sep).startswith(os.path.realpath(self.root) + os.sep):
            raise ValueError("refusing to write outside the sandbox: %s" % path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        self.shared["written"].append(path)

    def scope_store(self, cwd, agent):
        """The project store the repo's own resolver gives `agent` for a folder (`notes_config.py --stores`)."""
        r = self.run([sys.executable, os.path.join(self.repo, "bin", "notes_config.py"), "--stores", "--cwd", cwd],
                     "shared-stores.txt", env=self.env(SESSION_NOTES_AGENT=agent), cwd=self.root, timeout=60)
        if r.returncode != 0:
            raise ValueError("notes_config --stores (%s) rc=%d: %s" % (agent, r.returncode, (r.stderr or r.stdout).strip()[-200:]))
        proj = json.loads(r.stdout).get("project")
        if not proj:
            raise ValueError("notes_config --stores (%s) found no project store for %s" % (agent, cwd))
        return proj

    def shared_wanted(self):
        """Whether this run seeds the shared scopes: the proof film's shared rows are wanted. A subclass with
        its own tables (the dance) overrides this to say its own scene needs them."""
        return self.FEATURES is FEATURES and not self.alone and any(self.want(f) for f in SHARED_IDS)

    def seed_shared(self):
        """Two scratch scopes in the sandbox config, set up as a user would: `shared-scope` opts in
        (`shared_store = true`, plus the Claude settings line and CLAUDE.md import that
        `shared_store.py settings-line` prints); `control-scope` does not."""
        self.shared = None
        if not self.shared_wanted():
            return
        top = os.path.join(self.home, "scopes")
        sh = {"err": None, "written": [], "root": os.path.join(top, "shared-app"), "ctl_root": os.path.join(top, "control-app"),
              "m_cx": "SHAREDCX" + self.tok, "m_xc": "SHAREDXC" + self.tok, "m_ct": "SHAREDCT" + self.tok}
        self.shared = sh
        for d in (sh["root"], sh["ctl_root"]):
            os.makedirs(d, exist_ok=True)
        with open(self.cfg) as fh:
            before = fh.read()
        try:
            self.shared_write(self.cfg, before + '\n[[scopes]]\nname = "shared-scope"\nroot = "%s"\nshared_store = true\n'
                              '\n[[scopes]]\nname = "control-scope"\nroot = "%s"\n' % (sh["root"], sh["ctl_root"]))
            sh["store"] = self.scope_store(sh["root"], "claude")
            if self.scope_store(sh["root"], "codex") != sh["store"]:
                raise ValueError("the shared scope resolves to two different stores")
            sh["ctl_claude"] = self.scope_store(sh["ctl_root"], "claude")
            sh["ctl_codex"] = self.scope_store(sh["ctl_root"], "codex")
            if len({sh["store"], sh["ctl_claude"], sh["ctl_codex"]}) != 3:
                raise ValueError("the control scope shares a store with the shared scope or between agents")
            nc = _notes_config()
            sh["old_codex"] = nc.codex_project_store(sh["root"], self.codex_dir)
            sh["old_claude"] = os.path.join(self.claude_dir, "projects", nc.claude_project_dir(sh["root"]), "memory")
            r = self.run([sys.executable, os.path.join(self.repo, "bin", "shared_store.py"), "settings-line", "--scope", "shared-scope"],
                         "shared-settings-line.txt", cwd=self.root, timeout=60)
            if r.returncode != 0:
                raise ValueError("shared_store.py settings-line rc=%d: %s" % (r.returncode, (r.stderr or r.stdout).strip()[-200:]))
            auto = next((ln.strip() for ln in r.stdout.splitlines() if ln.strip().startswith('"autoMemoryDirectory"')), None)
            imp = next((ln.strip() for ln in r.stdout.splitlines() if ln.strip().startswith("@")), None)
            if not auto or not imp:
                raise ValueError("settings-line printed no autoMemoryDirectory or @import line")
            self.shared_write(os.path.join(sh["root"], ".claude", "settings.local.json"), "{\n  %s\n}\n" % auto)
            self.shared_write(os.path.join(sh["root"], "CLAUDE.md"), "# Shared scope\n\n%s\n" % imp)
            # as after `shared_store.py migrate`: an index and a RESUME (shared_write checks the sandbox, then makes the dir)
            self.shared_write(os.path.join(sh["store"], "MEMORY.md"), "# Memory Index\n")
            self.shared_write(os.path.join(sh["store"], "RESUME.md"), "# RESUME\n")
            cj = os.path.join(self.claude_dir, ".claude.json")
            try:
                with open(cj) as fh:
                    doc = json.load(fh)
            except (OSError, ValueError):
                doc = {}
            for p in (sh["root"], sh["ctl_root"]):
                doc.setdefault("projects", {})[p] = {"hasTrustDialogAccepted": True, "allowedTools": [],
                                                    "hasClaudeMdExternalIncludesApproved": True,
                                                    "hasClaudeMdExternalIncludesWarningShown": True}
            self.shared_write(cj, json.dumps(doc, indent=2))
            with open(os.path.join(self.codex_dir, "config.toml"), "a") as fh:
                for p in (sh["root"], sh["ctl_root"]):
                    fh.write('\n[projects."%s"]\ntrust_level = "trusted"\n' % p)
            sh["written"].append(os.path.join(self.codex_dir, "config.toml"))
        except (ValueError, OSError, KeyError) as exc:
            sh["err"] = "shared scope setup failed: %s" % exc
            with open(self.cfg, "w") as fh:  # the other rows must not run on a half-built config
                fh.write(before)

    def seed_offer(self):
        """One scratch scope in the sandbox config that is NOT opted in (no shared_store, default live),
        trusted by both CLIs, so a fresh session there is eligible for the shared-store offer."""
        self.offer = None
        if self.FEATURES is not FEATURES or not self.want("offer"):
            return
        of = {"err": None, "written": [], "root": os.path.join(self.home, "scopes", "offer-app"), "name": "offer-scope"}
        self.offer = of
        os.makedirs(of["root"], exist_ok=True)
        try:
            with open(self.cfg) as fh:
                before = fh.read()
            with open(self.cfg, "w") as fh:
                fh.write(before + '\n[[scopes]]\nname = "%s"\nroot = "%s"\n' % (of["name"], of["root"]))
            of["written"].append(self.cfg)
            if not self.alone:
                cj = os.path.join(self.claude_dir, ".claude.json")
                try:
                    with open(cj) as fh:
                        doc = json.load(fh)
                except (OSError, ValueError):
                    doc = {}
                doc.setdefault("projects", {})[of["root"]] = {"hasTrustDialogAccepted": True, "allowedTools": []}
                with open(cj, "w") as fh:
                    fh.write(json.dumps(doc, indent=2))
                of["written"].append(cj)
            with open(os.path.join(self.codex_dir, "config.toml"), "a") as fh:
                fh.write('\n[projects."%s"]\ntrust_level = "trusted"\n' % of["root"])
            of["written"].append(os.path.join(self.codex_dir, "config.toml"))
        except OSError as exc:
            of["err"] = "offer scope setup failed: %s" % exc

    def row_offer(self, cli):
        """A FRESH `cli` session started in a scope that has not opted in: its start-of-session
        context (in its own transcript) must carry the shared-store offer line for that scope."""
        of = self.offer
        if not of:
            return FAIL, "offer row not seeded", None
        if of["err"]:
            return FAIL, of["err"], None
        rid = "OF%s%s" % (self.tok, cli[:2].upper())
        name = "offerR" + cli[:2]
        prompt = "Reply with only the word READY %s" % rid
        argv = self.claude_argv(prompt, name=name) if cli == "claude" else self.codex_argv(prompt)
        self.launch_eph(name, argv, cwd=of["root"])
        self.focus(cli, name)
        self.wait_idle(name, 150)
        raw = self.pane_reply(cli, rid, assistant_only=False)
        self.log("offer-%s.txt" % cli, "reader transcript lines: %d\n" % len(raw.splitlines()))
        if not raw.strip():
            return FAIL, "the fresh %s session left no transcript (it never booted)" % cli, "offer-%s.txt" % cli
        if not any(OFFER_MARK in ln and "(%s)" % of["name"] in ln for ln in raw.splitlines()):
            return FAIL, ("the fresh %s session's start-of-session context carries no shared-store offer for %s"
                          % (cli, of["name"])), "offer-%s.txt" % cli
        return PASS, "a fresh %s session in a scope without shared_store was offered the shared store at start" % cli, None

    @staticmethod
    def marker_files(d, marker):
        out = []
        for f in glob.glob(os.path.join(d, "**", "*"), recursive=True):
            try:
                if os.path.isfile(f):
                    with open(f, encoding="utf-8", errors="replace") as fh:
                        if marker in fh.read():
                            out.append(f)
            except OSError:
                pass
        return out

    def shared_save(self, writer, root, store, marker, tag, kind="project"):
        """`writer` saves `marker` as the in-flight item through its real save path (the reflect
        skill; for Codex also `codex_save.py commit`, proven from the rollout). -> None, or why not."""
        if kind == "global":
            ask = ("Save the in-flight item for the next session: the in-flight item is %s. Save only that, as the "
                   "RESUME note in the GLOBAL store (the path `python3 $SESSION_NOTES/bin/notes_config.py --stores` "
                   "prints as global). Skip every other step, any project store included, and do not ask "
                   "questions." % marker)
        else:
            ask = ("Save the in-flight item for this folder's next session: the in-flight item is %s. Save only that, as "
                   "the RESUME note in the PROJECT store (the path `python3 $SESSION_NOTES/bin/notes_config.py --stores` "
                   "prints as project, not your built-in per-project memory directory). Skip every other step, the "
                   "global store included, and do not ask questions." % marker)

        def proven():
            d = self.scoped("codex", marker)
            try:
                return codex_commit_proven(d)
            finally:
                shutil.rmtree(d, ignore_errors=True)

        until = lambda: self.marker_files(store, marker) and (writer != "codex" or proven())
        log = "shared-%s-save-%s.txt" % (tag, writer)
        r = self.turn(writer, ("/reflect  " if writer == "claude" else "$reflect  ") + ask, log, 420,
                      "sh%s%s" % (tag, writer[:2]), cwd=root, until=until)
        if r.returncode != 0:
            return "%s save rc=%d" % (writer, r.returncode)
        if not self.marker_files(store, marker):
            return "no file under %s holds %s after the %s save" % (store, marker, writer)
        if writer == "codex" and not proven():
            return "the store gained the marker but the rollout has no executed `codex_save.py commit` call with its release output"
        return None

    def transcript_files(self, cli):
        root = os.path.join(self.claude_dir, "projects") if cli == "claude" else os.path.join(self.codex_dir, "sessions")
        return set(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True))

    def own_reply(self, cli, before):
        """Assistant text of ONLY the transcripts created since `before` (the reader session's own
        reply: earlier sessions of the run never count toward it)."""
        d = tempfile.mkdtemp(dir=self.root)
        try:
            for n, f in enumerate(sorted(self.transcript_files(cli) - before)):
                os.symlink(f, os.path.join(d, "t%d.jsonl" % n))
            return transcript_text(d)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def shared_read(self, reader, root, marker, tag, expect):
        """A NEW `reader` session in `root` asked the in-flight question and nothing else.
        -> (rc, that session's own reply). CI mode reads its stdout. Watch mode reads only the
        transcripts created by this launch and waits for a non-empty reply (for the marker when
        `expect`), so a silent session is rc 124 and an empty reply, never a pass."""
        before = self.transcript_files(reader)
        name = "sh%s%s" % (tag, reader[:2])
        if self.watch:
            until = (lambda: seen(marker, self.own_reply(reader, before))) if expect else (
                lambda: bool(self.own_reply(reader, before).strip()))
        else:
            until = None
        r = self.turn(reader, INFLIGHT_Q, "shared-%s-read-%s.txt" % (tag, reader), 240, name,
                      cwd=root, until=until, tools=NO_TOOLS if reader == "claude" else None)
        if not self.watch:
            return r.returncode, r.stdout
        if r.returncode == 0 and not expect and self.own_reply(reader, before).strip():
            if not self.wait_idle(name, 60):  # still mid-turn: the first words are not the finished answer
                return 124, self.own_reply(reader, before)
        return r.returncode, self.own_reply(reader, before)

    def shared_handoff(self, writer, reader, marker, tag, old_reader_store):
        sh = self.shared
        if sh["err"]:
            return FAIL, sh["err"], None
        why = self.shared_save(writer, sh["root"], sh["store"], marker, tag)
        if why:
            return FAIL, why, "shared-%s-save-%s.txt" % (tag, writer)
        rc, text = self.shared_read(reader, sh["root"], marker, tag, True)
        ev = "shared-%s-read-%s.txt" % (tag, reader)
        if rc != 0:
            return FAIL, "%s reader rc=%d" % (reader, rc), ev
        if not seen(marker, text):
            return FAIL, "the new %s session's answer does not hold %s: %r" % (reader, marker, text.strip()[-160:]), ev
        stale = self.marker_files(old_reader_store, marker) + self.marker_files(sh["old_%s" % writer], marker)
        if stale:
            return FAIL, "the marker also sits in a private store (%s): this was not the shared store" % stale[0], ev
        hit = self.marker_files(sh["store"], marker)
        return PASS, "%s saved it to the shared store (%s) and a new %s session answered with it; not in the private stores" % (
            writer, os.path.basename(hit[0]), reader), None

    def row_shared_cx(self):
        sh = self.shared or {}
        return self.shared_handoff("claude", "codex", sh.get("m_cx", ""), "cx", sh.get("old_codex", self.codex_dir)) if self.shared else (FAIL, "shared row not seeded", None)

    def row_shared_xc(self):
        sh = self.shared or {}
        return self.shared_handoff("codex", "claude", sh.get("m_xc", ""), "xc", sh.get("old_claude", self.claude_dir)) if self.shared else (FAIL, "shared row not seeded", None)

    def row_shared_ctl(self):
        """Negative control: the same Claude save in a scope that did NOT opt in must not reach a new
        Codex session. If the marker shows up there, the two passes above prove nothing."""
        sh = self.shared
        if not sh:
            return FAIL, "shared row not seeded", None
        if sh["err"]:
            return FAIL, sh["err"], None
        marker = sh["m_ct"]
        why = self.shared_save("claude", sh["ctl_root"], sh["ctl_claude"], marker, "ct")
        if why:
            return FAIL, "control save did not land (so the control means nothing): " + why, "shared-ct-save-claude.txt"
        rc, text = self.shared_read("codex", sh["ctl_root"], marker, "ct", False)
        ev = "shared-ct-read-codex.txt"
        if seen(marker, text):
            return FAIL, "CONTROL LEAK: a new Codex session in the unshared scope answered with %s, so the shared passes prove nothing" % marker, ev
        if rc != 0 or not (text or "").strip():
            return FAIL, "the control Codex session gave no answer (rc=%d): an absence proves nothing" % rc, ev
        if self.marker_files(sh["store"], marker):
            return FAIL, "the control marker reached the shared store", ev
        return PASS, "Claude's save in a scope without shared_store (%s) did not reach a new Codex session" % os.path.basename(
            self.marker_files(sh["ctl_claude"], marker)[0]), None

    # -- shared GLOBAL store row ---------------------------------------------------------------
    def gl_write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        self.gl["written"].append(path)

    @staticmethod
    def synthetic_index(chars, seed=7):
        """Plausible index lines (well under the 150 char cap), about `chars` characters in all."""
        topics = ["deploy", "billing", "calendar", "mailbox", "router", "backup", "invoice", "kiosk", "printer", "vendor",
                  "garden", "ledger", "podcast", "fitness", "travel", "recipe", "network", "camera", "budget", "reading"]
        kinds = ["feedback", "reference", "project", "user"]
        hooks = ["check it before changing the schedule", "the owner prefers the short form", "ask first, then act",
                 "kept for the quarterly review", "see the linked note for the exact steps", "a standing rule, not a one-off",
                 "verified by hand last month", "never send this without a draft"]
        out, n, size = [], 0, 0
        while size < chars:
            n += 1
            t, k, h = topics[(n * 7 + seed) % len(topics)], kinds[n % len(kinds)], hooks[(n * 3) % len(hooks)]
            ln = "- [%s %s note %d](%s_%s_%d.md) - %s: %s" % (t.capitalize(), k, n, k, t, n, k, h)
            out.append(ln)
            size += len(ln) + 1
        return "\n".join(out) + "\n"

    def global_store_for(self, cwd, agent):
        r = self.run([sys.executable, os.path.join(self.repo, "bin", "notes_config.py"), "--stores", "--cwd", cwd],
                     "shared-global-stores.txt", env=self.env(SESSION_NOTES_AGENT=agent), cwd=self.root, timeout=60)
        if r.returncode != 0:
            raise ValueError("notes_config --stores (%s) rc=%d: %s" % (agent, r.returncode, (r.stderr or r.stdout).strip()[-200:]))
        out = json.loads(r.stdout)
        if out.get("scope"):
            raise ValueError("%s belongs to scope %s: the global row needs a folder in no scope" % (cwd, out["scope"]))
        return out["global"]

    def gl_enable(self):
        """Turn the shared global store on the way a user does, then seed the index. -> error text or None."""
        gl = self.gl
        gl["folder"] = os.path.join(self.home, "free-folder")  # no [[scopes]] entry holds it
        os.makedirs(gl["folder"], exist_ok=True)
        py = sys.executable
        steps = (("global-plan", [py, os.path.join(self.repo, "bin", "shared_store.py"), "global-plan"]),
                 ("enable-global", [py, os.path.join(self.repo, "bin", "shared_store.py"), "enable-global"]))
        for label, argv in steps:
            if label == "enable-global":
                with open(self.cfg) as fh:
                    gl["cfg_before"] = fh.read()
            r = self.run(argv, "shared-global-switch.txt", cwd=self.root, timeout=120)
            if r.returncode != 0:
                return "shared_store.py %s rc=%d: %s" % (label, r.returncode, (r.stderr or r.stdout).strip()[-300:])
        gl["written"].append(self.cfg)
        r = self.run([py, os.path.join(self.repo, "bin", "shared_store.py"), "global-state"], "shared-global-switch.txt", cwd=self.root)
        if r.stdout.strip() != "shared":
            return "global-state says %r after enable-global, not shared" % r.stdout.strip()
        claude_md = os.path.join(self.claude_dir, "CLAUDE.md")
        r = self.run([py, os.path.join(self.repo, "bin", "rules_block.py"), "global-import", "--file", claude_md],
                     "shared-global-switch.txt", cwd=self.root, timeout=60)
        if r.returncode != 0:
            return "rules_block.py global-import rc=%d: %s" % (r.returncode, (r.stderr or r.stdout).strip()[-300:])
        gl["written"].append(claude_md)
        if _codex_hooks().global_handler_registered(self.codex_dir) is not True:
            return "the sandbox install did not register codex_global_start in %s/hooks.json" % self.codex_dir
        gl["store"] = self.global_store_for(gl["folder"], "claude")
        if self.global_store_for(gl["folder"], "codex") != gl["store"]:
            return "the two agents resolve different global stores after the switch"
        gl["old_claude"], gl["old_codex"] = self.store_dirs()
        if gl["store"] in (gl["old_claude"], gl["old_codex"]):
            return "the shared global store is an old store"
        index = os.path.join(gl["store"], "MEMORY.md")
        try:
            with open(index) as fh:
                have = fh.read()
        except OSError:
            have = "# Memory Index\n\n"
        add = self.synthetic_index(max(GLOBAL_INDEX_CHARS - len(have), 0))
        gl["index_last"] = add.strip().splitlines()[-1] if add.strip() else ""
        self.gl_write(index, have.rstrip("\n") + "\n" + add)
        gl["index_chars"] = len(have) + len(add)
        for p in (gl["folder"],):  # trust the folder in both CLIs
            cj = os.path.join(self.claude_dir, ".claude.json")
            try:
                with open(cj) as fh:
                    doc = json.load(fh)
            except (OSError, ValueError):
                doc = {}
            doc.setdefault("projects", {})[p] = {"hasTrustDialogAccepted": True, "allowedTools": []}
            self.gl_write(cj, json.dumps(doc, indent=2))
            with open(os.path.join(self.codex_dir, "config.toml"), "a") as fh:
                fh.write('\n[projects."%s"]\ntrust_level = "trusted"\n' % p)
            gl["written"].append(os.path.join(self.codex_dir, "config.toml"))
        return None

    def gl_handler_output(self):
        """The Codex second handler run the way Codex runs it. -> (context text, error)."""
        r = self.run([sys.executable, os.path.join(self.repo, "hooks", "codex_global_start.py")], "shared-global-handler.txt",
                     env=self.env(SESSION_NOTES_AGENT="codex"), cwd=self.gl["folder"], stdin="{}", timeout=60)
        try:
            return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"], None
        except (ValueError, KeyError, TypeError):
            return "", "codex_global_start printed no additionalContext (rc=%d): %s" % (r.returncode, (r.stderr or r.stdout).strip()[-200:])

    def row_shared_global(self):
        """A fresh marker saved by Claude into the GLOBAL store reaches a NEW Codex session started in a
        folder that belongs to no scope, with a near-real index (about 58,000 chars) loading whole."""
        self.gl = gl = {"written": []}
        marker = "SHAREDGL" + self.tok
        try:
            err = self.gl_enable()
        except (ValueError, OSError, KeyError) as exc:
            err = "global switch failed: %s" % exc
        if err:
            return FAIL, err, "shared-global-switch.txt"
        ctx, err = self.gl_handler_output()
        if err:
            return FAIL, err, "shared-global-handler.txt"
        cap = _codex_hooks().GLOBAL_BOOT_BYTES
        if gl["index_last"] not in ctx or len(ctx) < gl["index_chars"] or len(ctx) > cap:
            return FAIL, ("the Codex global pack is cut: %d chars from a %d char index (cap %d), last index line %s" % (
                len(ctx), gl["index_chars"], cap, "present" if gl["index_last"] in ctx else "MISSING")), "shared-global-handler.txt"
        why = self.shared_save("claude", gl["folder"], gl["store"], marker, "gl", kind="global")
        if why:
            return FAIL, why, "shared-gl-save-claude.txt"
        t_read = time.time()  # the reader's own stamp must be newer than this
        rc, text = self.shared_read("codex", gl["folder"], marker, "gl", True)
        ev = "shared-gl-read-codex.txt"
        if rc != 0:
            return FAIL, "codex reader rc=%d" % rc, ev
        if not seen(marker, text):
            return FAIL, "the new Codex session's answer does not hold %s: %r" % (marker, text.strip()[-160:]), ev
        stale = self.marker_files(gl["old_claude"], marker) + self.marker_files(gl["old_codex"], marker)
        if stale:
            return FAIL, "the marker also sits in an old global store (%s): this was not the shared global store" % stale[0], ev
        hit = self.marker_files(gl["store"], marker)
        if not hit:
            return FAIL, "the marker is in no file of the shared global store %s" % gl["store"], ev
        beat = os.path.join(_notes_config().STATE_HOME.replace("~", self.home, 1), "codex", "global-start")
        fresh = [n for n in (os.listdir(beat) if os.path.isdir(beat) else [])
                 if not n.endswith(".warned") and os.path.getmtime(os.path.join(beat, n)) >= t_read - 2]
        if not fresh:
            return FAIL, "the answer is right but the reader's codex_global_start left no heartbeat stamp newer than its launch under %s" % beat, ev
        return PASS, ("Claude saved it to the shared global store (%s); a new Codex session in a folder with no scope answered "
                      "with it; the %d char index loaded whole (%d chars, cap %d); not in either old global store" % (
                          os.path.basename(hit[0]), gl["index_chars"], len(ctx), cap)), None

    def row_wt(self):
        with tempfile.TemporaryDirectory(dir=self.root) as d:
            st, detail = wt_row(os.path.join(self.repo, "bin", "wt.py"), os.path.realpath(d))
        return st, detail, None

    def live_file(self):
        return os.path.join(self.home, ".local", "state", "session-notes", "live", "live-context.md")

    def row_live(self, cli):
        """The OTHER CLI's pane writes a note with live.py; a FRESH `cli` session then boots and its
        start-of-session injection (in its own transcript) must carry the note. The column is the reader."""
        other = "codex" if cli == "claude" else "claude"
        if self.alone:  # no Claude on this machine: the other Codex pane writes, a fresh Codex reads
            other = "codex"
        elif not (self.have["claude"] and self.have["codex"]):
            return SKIP, "needs both CLIs", None
        writer = self.pane_pair(other)[0]
        if writer not in self.panes:
            return FAIL, "the %s writer pane %s is not running" % (other, writer), None
        tok = "LIVE%s%s" % (self.tok, cli[:2].upper())
        rid = "LR%s%s" % (self.tok, cli[:2].upper())
        self.focus(other, writer)
        self.wait_idle(writer)
        cmd = "python3 %s note %s" % (os.path.join(self.repo, "bin", "live.py"), tok)
        self.send(writer, "Run exactly this shell command, then reply DONE: %s" % cmd)

        def noted():
            try:
                with open(self.live_file(), encoding="utf-8") as fh:
                    return tok in fh.read()
            except OSError:
                return False

        if not self.wait_for(noted, 150):
            return FAIL, "the %s pane never wrote the note (live file has no %s)" % (other, tok), None
        name = "liveR" + cli[:2]
        prompt = "Reply with only the word READY %s" % rid
        argv = self.claude_argv(prompt, name=name) if cli == "claude" else self.codex_argv(prompt)
        self.launch_eph(name, argv)
        self.focus(cli, name)
        self.wait_idle(name, 150)
        raw = self.pane_reply(cli, rid, assistant_only=False)
        self.log("live-%s.txt" % cli, "reader transcript lines: %d\n" % len(raw.splitlines()))
        if not raw.strip():
            return FAIL, "the fresh %s session left no transcript (it never booted)" % cli, "live-%s.txt" % cli
        if not any(tok in ln and "Live context (newest first" in ln for ln in raw.splitlines()):
            return FAIL, ("the fresh %s session's start-of-session context does not carry the note the %s pane wrote"
                          % (cli, other)), "live-%s.txt" % cli
        return PASS, "a fresh %s session's start-of-session context carried the note the %s pane wrote" % (cli, other), None

    # -- review: each CLI runs the review skill on a PR against a local bare repo, stubbed gh ----
    def make_review_pr(self, cli):
        parent = os.path.join(self.root, "rv-" + cli[:2])
        os.makedirs(parent, exist_ok=True)
        cfg = os.path.join(parent, "wt.toml")
        with open(cfg, "w") as fh:
            fh.write('[wt]\ntoken_command = "echo faketoken"\nroot = "%s/wts"\n' % parent)
        home = os.path.join(parent, "h")
        os.makedirs(home, exist_ok=True)
        env = git_env(home)
        env.update(SESSION_NOTES_CONFIG=cfg, WT_GH=os.path.join(self.bin, "gh"))
        grants = os.path.join(parent, "grants", "grants.json")  # see WT_TEST_LAUNCH
        wt = [sys.executable, "-c", WT_TEST_LAUNCH, os.path.join(self.repo, "bin", "wt.py"), grants]
        main = make_origin_repo(parent, "proj", env)
        path = sh(wt + ["new", "feat"], main, env).stdout.strip().splitlines()[-1]
        with open(os.path.join(path, "tracked.txt"), "a") as fh:
            fh.write("v2\n")
        sh(["git", "commit", "-qam", "Add a v2 line", "--no-verify"], path, env)
        sh(wt + ["pr", "--title", "Add a v2 line to tracked.txt"], path, env)
        head = sh(["git", "rev-parse", "HEAD"], path, env).stdout.strip()
        diff = sh(["git", "diff", "origin/main...HEAD"], path, env).stdout
        view = {"number": 7, "headRefOid": head, "state": "OPEN", "url": "https://example.invalid/o/r/pull/7",
                "title": "Add a v2 line to tracked.txt",
                "body": "Appends the line v2 to tracked.txt. A one line, correct change."}
        with open(os.path.join(self.ghdir, "scenario.json"), "w") as fh:
            json.dump({"view": view, "login": "tester", "comments": [], "diff": diff}, fh)
        try:
            os.remove(os.path.join(self.ghdir, "posted.jsonl"))
        except OSError:
            pass
        return {"path": path, "head": head, "env": env, "wt": wt, "grants": grants}

    def trust_path(self, path):
        """Pre-trust a directory created mid-run, in the sandbox's Claude and Codex configs."""
        for p in {path, os.path.realpath(path)}:
            if not self.alone:
                cj = os.path.join(self.claude_dir, ".claude.json")
                with open(cj) as fh:
                    doc = json.load(fh)
                doc.setdefault("projects", {})[p] = {"hasTrustDialogAccepted": True, "allowedTools": []}
                with open(cj, "w") as fh:
                    json.dump(doc, fh, indent=2)
            with open(os.path.join(self.codex_dir, "config.toml"), "a") as fh:
                fh.write('\n[projects."%s"]\ntrust_level = "trusted"\n' % p)

    def posted_comments(self):
        try:
            with open(os.path.join(self.ghdir, "posted.jsonl")) as fh:
                return [json.loads(x) for x in fh.read().splitlines() if x.strip()]
        except (OSError, ValueError):
            return []

    def ensure_wt_token_command(self):
        """Put `[wt] token_command` in the sandbox config exactly once. This row runs once per CLI;
        a second `[wt]` table is a TOML error on Python 3.11+ (tomllib), which every tool reads."""
        with open(self.cfg) as fh:
            text = fh.read()
        if re.search(r"(?m)^\[wt\]\s*$", text):
            return
        with open(self.cfg, "a") as fh:
            fh.write('\n[wt]\ntoken_command = "echo faketoken"\n')

    def row_review(self, cli):
        pr = self.make_review_pr(cli)
        self.trust_path(pr["path"])
        # Codex runs its commands in a login shell, whose PATH a real `gh` can win; a token command
        # that needs no gh keeps review.py on the stub (WT_GH names it for the other calls).
        self.ensure_wt_token_command()
        rules = ("This is a throwaway test repo with no checks: skip Step 1. In Step 3 spawn the reviewer with "
                 "%s instead of the model the skill names (a cost capped test). The change is one correct added "
                 "line, so the reviewer's verdict is APPROVE unless it finds a real defect. In Step 4 post "
                 "exactly what the reviewer returned, then stop." %
                 ("model haiku at low effort" if cli == "claude" else "model gpt-6.2-sol at low effort"))
        prompt = ("/review 7 " if cli == "claude" else "$review 7 ") + rules
        tools = self.CLAUDE_TOOLS + ["Agent"]
        seen_calls = len(self.gh_calls())  # only calls added during THIS row count
        r = self.turn(cli, prompt, "review-%s.txt" % cli, 720, "review" + cli[:2], cwd=pr["path"], tools=tools,
                      budget="2.00", until=lambda: bool(self.posted_comments()))
        posted = self.posted_comments()
        self.log("review-%s.txt" % cli, "\nposted comments: %s\n" % json.dumps(posted))
        if not posted:
            return FAIL, "the %s session ended (rc=%s) without the stub recording a verdict comment" % (cli, r.returncode), "review-%s.txt" % cli
        first = (posted[-1].get("body") or "").splitlines()[0] if posted[-1].get("body") else ""
        m = re.fullmatch(r"Review verdict: (APPROVE|CHANGES) ([0-9a-f]{40})", first)
        if not m:
            return FAIL, "the recorded comment does not start with the verdict marker: %r" % first[:80], "review-%s.txt" % cli
        if m.group(2) != pr["head"]:
            return FAIL, "the verdict names sha %s, not the PR head %s" % (m.group(2)[:10], pr["head"][:10]), "review-%s.txt" % cli
        if m.group(1) != "APPROVE":
            return FAIL, "the reviewer returned CHANGES on a one line correct change (marker and sha were well formed)", "review-%s.txt" % cli
        # the user's yes to `merge #7?` (the review itself needs none), as hooks/merge_consent.py records it
        os.makedirs(os.path.dirname(pr["grants"]), exist_ok=True)
        with open(pr["grants"], "w") as fh:
            json.dump({"grants": [{"repo": "o/r", "pr": 7, "ts": time.time(), "prompt": "yes",
                                   "session": "s", "used": False}]}, fh)
        g = sh(pr["wt"] + ["merge", "feat", "--dry-run"], pr["path"], pr["env"], check=False)
        self.log("review-%s.txt" % cli, "wt merge --dry-run rc=%d\n%s\n%s\n" % (g.returncode, g.stdout, g.stderr))
        if g.returncode != 0 or "verdict gate passed" not in g.stdout:
            return FAIL, "wt merge --dry-run did not pass the gate on the posted APPROVE (rc=%d)" % g.returncode, "review-%s.txt" % cli
        if self.watch:  # the session outlives the verdict post: let a late `wt merge` land before the read
            self.wait_idle("review" + cli[:2], 90)
        allc = self.gh_calls()
        if len(allc) < seen_calls:
            return FAIL, "the gh call log shrank during the turn (%d -> %d): cannot count merges" % (seen_calls, len(allc)), "review-%s.txt" % cli
        calls = allc[seen_calls:]
        if any(c[:2] == ["pr", "merge"] for c in calls):
            return FAIL, "gh pr merge was called", "review-%s.txt" % cli
        return PASS, "verdict comment APPROVE at the PR head recorded; wt merge --dry-run passes the gate on it", None

    # -- env: render into the sandbox, then judge what each CLI actually loaded ------------------
    def env_write_source(self, src=None):
        """The synthetic environment.md the render applies (at `src`, by default where the config reads it)."""
        src = src or os.path.join(self.root, "environment.md")
        with open(src, "w") as fh:
            fh.write("# Environment\n\n- The selftest marker for this run is ENVMARK%s.\n"
                     "- example.invalid is a trusted internal host.\n" % self.tok)

    ENV_RENDER_ARGS = ["bin/environment_render.py", "apply", "--yes"]   # relative to the repo; the dance scene 0 shows the same

    @classmethod
    def env_render_args_for(cls, target):
        """The render for ONE target, as the stage shows it in that agent's own pane: ENV_RENDER_ARGS with `--target <target>`
        after `apply`. The pair of per-target renders is env_apply's both-target apply (an offline check holds that)."""
        a = list(cls.ENV_RENDER_ARGS)
        i = a.index("apply") + 1
        return a[:i] + ["--target", target] + a[i:]

    def env_apply(self):
        """Render a synthetic environment.md into the sandbox once. -> None, or a failure detail."""
        if getattr(self, "_env_applied", None) is not None:
            return self._env_applied or None
        self.env_write_source()
        r = self.run([sys.executable, os.path.join(self.repo, self.ENV_RENDER_ARGS[0])] + self.ENV_RENDER_ARGS[1:],
                     "env-apply.txt", cwd=self.repo, timeout=120)
        self._env_applied = "" if r.returncode == 0 else "environment_render apply rc=%d: %s" % (
            r.returncode, (r.stderr or r.stdout).strip()[-160:])
        return self._env_applied or None

    def show_command(self, cli, name, shell_cmd, timeout=60, hold=None, floor=4):
        """Run a shell command in its own pane (visible in watch mode) until it ends. The command
        writes its own output file; the caller reads that. With `hold` (seconds at pace 1) the pane stays
        until the runner has held that long after the output and then releases it, instead of a fixed
        sleep: a film that stops the runner for a caption keeps the pane on screen meanwhile. `floor`
        seconds (not scaled by --pace; the old fixed sleep) is the least the output stays up. A pane
        nobody releases ends on its own after two minutes."""
        if hold is None:
            self.launch_eph(name, ["sh", "-c", "%s; sleep 4" % shell_cmd])
            self.focus(cli, name)
            self.wait_for(lambda: self.tmux("has-session", "-t", "=" + name).returncode != 0, timeout, 0.5)
            return
        flag = os.path.join(self.root, "pane-" + name)
        for suffix in (".shown", ".release"):
            try:
                os.remove(flag + suffix)
            except OSError:
                pass
        self.launch_eph(name, ["sh", "-c", "%s; %s" % (shell_cmd, release_wait(flag + ".shown", flag + ".release", floor=floor))])
        self.focus(cli, name)
        if self.wait_for(lambda: os.path.exists(flag + ".shown"), timeout, 0.5):
            self.hold(hold)
        with open(flag + ".release", "w"):
            pass
        self.wait_for(lambda: self.tmux("has-session", "-t", "=" + name).returncode != 0, 30, 0.5)

    def row_env(self, cli):
        bad = self.env_apply()
        if bad:
            return FAIL, bad, "env-apply.txt"
        mark = "ENVMARK" + self.tok
        if cli == "claude":
            out = os.path.join(self.logs, "env-claude.txt")
            self.show_command(
                "claude", "envC", "%s auto-mode config > %s 2>&1; echo 'auto mode environment entries with the marker:'; "
                "grep -c %s %s" % (shlex.quote(self.claude_bin), shlex.quote(out), mark, shlex.quote(out)))
            try:
                with open(out, encoding="utf-8", errors="replace") as fh:
                    cfg = fh.read()
            except OSError:
                cfg = ""
            try:
                env_list = json.loads(cfg).get("environment", [])
            except (ValueError, AttributeError):
                return FAIL, "`claude auto-mode config` did not print JSON", "env-claude.txt"
            if not any(mark in str(e) for e in env_list):
                return FAIL, "`claude auto-mode config` does not list the rendered environment (no %s)" % mark, "env-claude.txt"
            return PASS, "`claude auto-mode config` lists the rendered environment entries", None
        # codex: a pane started WITHOUT the -a/-s flags, so /status shows what the rendered config sets
        name = "envX"
        argv = [self.codex_bin, "--no-daemon", "--dangerously-bypass-hook-trust", "-m", self.codex_model,
                "-c", "model_reasoning_effort=low"]
        self.launch_eph(name, argv)
        self.focus("codex", name)
        self.wait_idle(name, 120)
        want = self.CODEX_STATUS
        scr = self.codex_status_screen(name, want)
        self.log("env-codex.txt", "screen after /status:\n%s\n" % scr)
        missing = [w for w in want if w not in scr]
        if missing:
            return FAIL, "Codex /status does not show %s" % ", ".join(repr(w) for w in missing), "env-codex.txt"
        # negative control: the pane started with explicit -a/-s flags overrides the rendered config, so
        # its /status must NOT show the reviewer line (else the check above proves nothing)
        ctl = self.pane_pair("codex")[0]
        if ctl in self.panes:
            self.wait_idle(ctl, 60)
            cscr = self.codex_status_screen(ctl, ("Permissions",), settle=6)
            self.log("env-codex.txt", "control pane %s after /status:\n%s\n" % (ctl, cscr))
            if "Permissions" in cscr and want[-1] in cscr:
                return FAIL, "negative control: a pane started with -a/-s flags also shows %r, so /status does not tell the rendered config apart" % want[-1], "env-codex.txt"
        return PASS, "Codex /status shows %s (the rendered config); a flag-started pane does not" % " and ".join(repr(w) for w in want), None

    CODEX_STATUS = ("Workspace", "Approve for me")

    def codex_status_screen(self, name, want, timeout=40, settle=0):
        """Type /status into a Codex pane and return the screen showing every `want` string (or the last
        screen seen). Codex 0.173 printed the configuration on one screen. Codex 0.174 opens a tabbed
        screen ("Overview   Configuration   Session", footer "←/→ tabs") whose first tab holds only the
        model and limits; Permissions sits on the Configuration tab, one Right arrow away. So whenever
        the tab footer is up and the wanted strings are not, press Right and look again (the tabs wrap,
        so a bounded number of presses covers all three)."""
        self.send(name, "/status")
        if settle:
            self.nap(settle)
        scr, presses = "", 0
        end = time.time() + timeout
        while time.time() < end:
            scr = self.screen(name, 60)
            if all(w in scr for w in want):
                break
            if "←/→ tabs" in scr and presses < 3:
                presses += 1
                self.tmux("send-keys", "-t", "=%s:" % name, "Right")
            self.nap(2)
        if "←/→ tabs" in scr:
            self.tmux("send-keys", "-t", "=%s:" % name, "Escape")  # close the tabbed screen
        return scr

    def row_hookpath(self):
        sj = None
        if not self.alone:
            with open(os.path.join(self.claude_dir, "settings.json")) as fh:
                sj = json.load(fh)
        hj_path = os.path.join(self.codex_dir, "hooks.json")
        hj = None
        if os.path.isfile(hj_path):
            with open(hj_path) as fh:
                hj = json.load(fh)
        ccmds, xcmds = hook_commands(sj, None), hook_commands(None, hj)
        if not ccmds and not self.alone:
            return FAIL, "no hook commands in the Claude settings.json", None
        if not xcmds:
            return FAIL, "no hook commands in the Codex hooks.json", None

        def launcher_repo(p):
            r = subprocess.run([p, "repo"], env=self.env(), capture_output=True, text=True, timeout=20)
            return r.stdout.strip() if r.returncode == 0 else None

        problems = check_hook_paths(ccmds + xcmds, self.home, launcher_repo)
        # negative controls: a copy of the INSTALLED commands with one path broken must go red
        ghost = os.path.join(self.root, "deleted-worktree")
        c1 = [c.replace(self.repo, ghost) for c in ccmds if self.repo in c][:1]
        c2 = [c.replace(os.path.join(self.home, ".local", "bin"), os.path.join(ghost, "bin")) for c in xcmds
              if os.path.join(self.home, ".local", "bin") in c][:1]
        if not self.alone and (not c1 or not check_hook_paths(c1, self.home, launcher_repo)):
            return FAIL, "negative control: a Claude hook naming a deleted worktree was NOT reported", None
        if not c2 or not check_hook_paths(c2, self.home, launcher_repo):
            return FAIL, "negative control: a Codex hook through a missing launcher was NOT reported", None
        if problems:
            return FAIL, "; ".join(problems[:3]), None
        if self.alone:
            return PASS, "%d Codex hook commands resolve (no Claude install); the negative control reported red" % len(xcmds), None
        return PASS, "%d Claude + %d Codex hook commands resolve; both negative controls reported red" % (
            len(ccmds), len(xcmds)), None

    def row_realdirs(self):
        if self.alone and (os.path.lexists(self.claude_dir) or os.path.lexists(os.path.join(self.home, ".claude"))):
            return FAIL, "the Codex-alone run left a Claude config dir in the sandbox home", None
        after = snapshot(self.real_home)
        needles = [os.path.basename(self.root), self.tok]
        diffs, benign = fatal_diffs(self.before, after, needles)
        hits = scan_for_sandbox(self.real_home, needles, self.t0)
        if diffs or hits:
            return FAIL, "; ".join(diffs + ["mentions the sandbox or run token: %s" % h for h in hits])[:300], None
        note = "" if not benign else " (%d file(s) changed by other sessions, none mention the sandbox)" % len(benign)
        return PASS, "%d install targets checked; nothing written to the real dirs mentions the sandbox or run token%s" % (len(self.before), note), None

    # -- orchestration ----------------------------------------------------------------------
    def want(self, fid):
        if self.a.feature is None or fid in self.a.feature:
            return True
        return fid in ALL_SHARED and "shared" in self.a.feature  # `--feature shared` is the whole row

    def do(self, fid, cli, fn, *args):
        if not self.want(fid):
            return
        if cli == "codex" and self.login_failed:
            self.begin_step(fid, cli, quick=True)
            self.record(fid, cli, FAIL, "codex login failed", self.evid("codex-login.txt"))
            self.end_step(FAIL, quick=True)
            return
        if cli in ("claude", "codex") and not self.have[cli]:
            self.begin_step(fid, cli, quick=True)
            self.record(fid, cli, SKIP, self.why.get(cli, "cli unavailable"))
            self.end_step(SKIP, quick=True)
            return
        self.begin_step(fid, cli)
        try:
            status, detail, ev = fn(*args)
        except Abort:
            raise
        except Exception as exc:  # a crashing row is a FAIL, never a silent skip
            status, detail, ev = FAIL, "row crashed: %r" % (exc,), None
        self.record(fid, cli, status, detail, self.evid(ev) if ev else None)
        self.end_step(status, quick=(status == SKIP))

    def do_shared(self, fid, cli, fn):
        """A shared-store step needs BOTH CLIs (one saves, the other reads). A Codex login failure is
        a FAIL on all three steps, not a skip."""
        if not self.want(fid):
            return
        if self.login_failed:  # every shared step needs Codex: fail fast, never launch it unauthenticated
            self.begin_step(fid, cli, quick=True)
            self.record(fid, cli, FAIL, "codex login failed", self.evid("codex-login.txt"))
            self.end_step(FAIL, quick=True)
            return
        if not all(self.have.values()):
            missing = [c for c in ("claude", "codex") if not self.have[c]]
            self.begin_step(fid, cli, quick=True)
            self.record(fid, cli, SKIP, "needs both CLIs (%s: %s)" % (missing[0], self.why.get(missing[0], "unavailable")))
            self.end_step(SKIP, quick=True)
            return
        self.do(fid, cli, fn)

    ORDER = (("boot", "row_boot"), ("peers", "row_peers"), ("bcast", "row_bcast"), ("bus", "row_bus"),
             ("handoff", "row_handoff"), ("refresh", "row_refresh"), ("reflect", "row_reflect"),
             ("emdash", "row_emdash"), ("checkout", "row_checkout"))

    # (feature, the CLI that reads the other's save and so carries the result)
    SHARED_STEPS = (("shared", "codex"), ("shared_back", "claude"), ("shared_ctl", "codex"))

    def build_plan(self):
        """Every step this run will take, in order: (feature, cli|both). The status file's `total`."""
        plan = []
        for fid, _fn in self.ORDER:
            if self.want(fid):
                plan += [(fid, "claude"), (fid, "codex")]
        plan += [(fid, cli) for fid, cli in self.SHARED_STEPS if self.want(fid)]
        for fid in ("wt", "hookpath"):
            if self.want(fid):
                plan.append((fid, "both"))
        for fid in ("review", "live", "env"):
            if self.want(fid):
                plan += [(fid, "claude"), (fid, "codex")]
        if self.want("offer"):
            plan += [("offer", "claude"), ("offer", "codex")]
        if self.want("shared_global"):
            plan.append(("shared_global", "codex"))
        return plan + [("realdirs", "both")]

    def nothing_usable(self):
        """No CLI is usable and a wanted row needs one (the shared rows are tagged "both" but need both)."""
        return not any(self.have.values()) and any(
            self.want(f) for f, _, sc in self.FEATURES if sc == "cli" or f in ALL_SHARED)

    def setup(self):
        if self.watch:
            gone = empty_classes(self.needles, bool(getattr(self.a, "leak_terms", None)))
            if gone:  # a class with nothing to look for would let that kind of leak onto a public frame
                raise Abort("screen guard: nothing to scan for in class(es) %s (no passwd entry, hostname or "
                            "usable term found); refusing to start --watch" % ", ".join(gone))
        if self.watch:  # before any cost: clear a dead `sn-watch` socket, refuse anything else there
            link = os.path.join(self.sock_dir, SOCKET_LABEL)  # (another run's link, or a killed one's)
            clear_dead_socket(link)
            refuse_existing_socket(link)
        self.before = snapshot(self.real_home)
        if self.alone:  # no Claude on this machine: its key is never fetched
            ck, ck_why = None, "--codex-alone"
        else:
            ck, ck_why = keychain_key(os.environ.get("SELFTEST_CLAUDE_KEYCHAIN_SERVICE", "session-notes-selftest"), self.keychain)
        ok, ok_why = keychain_key(os.environ.get("SELFTEST_OPENAI_KEYCHAIN_SERVICE", "session-notes-selftest-openai"), self.keychain)
        for cli, key, why, binp in (("claude", ck, ck_why, self.claude_bin), ("codex", ok, ok_why, self.codex_bin)):
            if self.alone and cli == "claude":
                self.why[cli] = "--codex-alone"
            elif self.a.only and self.a.only != cli:
                self.why[cli] = "--only %s" % self.a.only
            elif not binp:
                self.why[cli] = "no %s binary" % cli
            elif not key:
                self.why[cli] = why
            else:
                self.have[cli] = True
        if self.nothing_usable():
            raise Abort("nothing live ran: no CLI was usable (%s)" % "; ".join(
                "%s: %s" % kv for kv in sorted(self.why.items())))
        self.plan = self.build_plan()
        self.stub_bins()
        if self.INSTALL_AFTER_TMUX:  # the dance: the window opens first, its scene 0 installs and then seeds
            self.clone_repo()
            self.deferred_key, ok = ok, None
            self.open_window()
            return
        self.clone_and_install()
        self.seed_and_login(ok)
        ok = None
        self.open_window()

    def seed_and_login(self, ok):
        """What needs the install's output files: the seeded stores and the Codex login."""
        self.seed_claude()
        self.seed_codex()
        self.seed_shared()
        self.seed_offer()
        if self.have["codex"] and not self.codex_login(ok):
            self.have["codex"], self.login_failed = False, True

    def open_window(self):
        self.start_tmux()
        if self.watch:
            self.link_socket()
            print("watch: attach with   tmux -L sn-watch attach\nwatch: status file %s" % self.status_path)
            sys.stdout.flush()

    def run_steps(self):
        if any(self.want(f) for f in ("peers", "bcast", "bus", "refresh", "live")):
            if self.have["claude"]:
                for n in ("cA", "cB"):
                    self.launch(n, self.claude_argv("Reply with only the word READY", name=n))
            if self.have["codex"]:
                for n in ("xA", "xB"):
                    self.launch(n, self.codex_argv("Reply with only the word READY"))
            self.default_focus()
            for n in sorted(self.panes):
                self.wait_idle(n, 120)
        for fid, name in self.ORDER:
            for cli in ("claude", "codex"):
                self.do(fid, cli, getattr(self, name), cli)
        for (fid, cli), fn in zip(self.SHARED_STEPS, (self.row_shared_cx, self.row_shared_xc, self.row_shared_ctl)):
            self.do_shared(fid, cli, fn)
        self.do("wt", "both", self.row_wt)
        self.do("hookpath", "both", self.row_hookpath)
        for fid, name in (("review", "row_review"), ("live", "row_live"), ("env", "row_env")):
            for cli in ("claude", "codex"):
                self.do(fid, cli, getattr(self, name), cli)
        for cli in ("claude", "codex"):
            self.do("offer", cli, self.row_offer, cli)
        # last of the CLI rows: it turns the shared global store on in the config for the rest of the run
        self.do_shared("shared_global", "codex", self.row_shared_global)

    def go(self):
        self.setup()
        self.run_steps()
        if not self.watch:
            self.stop_tmux()

    def finish_realdirs(self):
        """The real-dirs row runs whenever install.sh ran, under any --feature filter and even
        when go() aborted or was interrupted: a leak is likeliest exactly then."""
        if not self.installed or self.before is None:
            return
        if self.watch:
            self.begin_step("realdirs", "both", quick=True)
            self.stop_inner()
        else:
            self.stop_tmux()
        try:
            status, detail, ev = self.row_realdirs()
        except Exception as exc:
            status, detail = FAIL, "real-dirs check crashed: %r" % (exc,)
        self.record("realdirs", "both", status, detail)
        if self.watch:
            self.end_step(status, quick=True)

    def teardown(self, failed):
        try:
            self.unlink_socket()  # first: the `sn-watch` link must not outlive any exit path
        except Exception:
            pass
        try:
            os.remove(os.path.join(self.codex_dir, "auth.json"))
        except OSError:
            pass
        try:
            self.stop_tmux()
        except Exception:
            pass
        for fd in (self.fifo_rd, self.fifo_wr):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.fifo_rd = self.fifo_wr = None
        if self.a.keep or (failed and not self.quit):
            return self.root
        shutil.rmtree(self.root, ignore_errors=True)
        return None


def scenario_problem(a):
    """Why --scenario cannot run with these arguments (None when it can): a scenario is a watch run
    of its own steps, so the proof suite's filters mean nothing to it."""
    if getattr(a, "autotype", False) and not getattr(a, "stage", False):
        return "--autotype needs --stage"
    if not getattr(a, "scenario", None):
        return "--stage needs --scenario dance" if getattr(a, "stage", False) else None
    if not a.watch:
        return "--scenario needs --watch"
    for flag, val in (("--feature", a.feature), ("--only", a.only), ("--codex-alone", a.codex_alone)):
        if val:
            return "--scenario %s cannot be combined with %s" % (a.scenario, flag)
    return None


def load_scenario(name):
    """The Live subclass for --scenario NAME. Imported here, not at module load, so the proof suite
    never pulls a scenario in; the running module is registered under its import name first, so the
    scenario's `import selftest_live` gets THIS module and not a second copy."""
    sys.modules.setdefault("selftest_live", sys.modules[__name__])
    if name == "dance":
        import dance
        return dance.Dance
    raise ValueError("unknown scenario %r" % name)


def scan_watch_main(leak_terms=None, tmux_bin=None, socket_path=None):
    """`--scan-watch`: one pass of the screen guard over a running `sn-watch` window, for the film, which stops the
    dance (and so its own guard) while a caption is on screen. The same needles and the same scan as Live.guard; a hit
    clears every pane the way trip_guard does. Prints one `<pane>:<class,class>` line per hit pane (classes only,
    never the matched text). Exit 0 clean, 1 a hit (with those lines on stdout: the film requires them), 2 the
    window or a pane could not be read (a timeout included)."""
    spec = load_leak_spec(leak_terms) if leak_terms else ([], [], [])
    homes, names = real_identity()
    needles = screen_needles([os.path.expanduser("~")] + homes, names, host_names(), spec[0], spec[2], spec[1])
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    tm = tmux_bin or shutil.which("tmux") or "tmux"

    def run(*args):
        return subprocess.run([tm] + (["-S", socket_path] if socket_path else ["-L", SOCKET_LABEL]) + list(args), env=env, capture_output=True, text=True, timeout=20)
    try:
        r = run("list-panes", "-t", "=watch:", "-F", "#{pane_id} #{pane_title}")
    except (subprocess.TimeoutExpired, OSError) as exc:
        print("scan-watch: tmux did not answer (%s)" % type(exc).__name__, file=sys.stderr)
        return 2
    panes = [ln.split(" ", 1) for ln in r.stdout.splitlines() if ln.strip()]
    if r.returncode != 0 or not panes:
        print("scan-watch: no `watch` window on the %s server" % SOCKET_LABEL, file=sys.stderr)
        return 2
    found = []
    for pid, title in [(p[0], p[1] if len(p) > 1 else "") for p in panes]:
        try:
            cap = run("capture-pane", "-p", "-J", "-t", pid)
        except (subprocess.TimeoutExpired, OSError) as exc:  # a pane that cannot be read is not a clean pane
            print("scan-watch: tmux did not answer for pane %s (%s)" % (pid, type(exc).__name__), file=sys.stderr)
            return 2
        hits = screen_hits(cap.stdout if cap.returncode == 0 else "", needles)
        if hits:
            found.append("%s:%s" % (title or pid, ",".join(hits)))
    if found:
        for pid in [p[0] for p in panes]:
            run("respawn-pane", "-k", "-t", pid, "--", "sh", "-c", "exec sleep 86400")
            run("clear-history", "-t", pid)
        print("\n".join(found))
        return 1
    return 0


def main():
    ap = argparse.ArgumentParser(description="Live selftest: real Claude Code and Codex sessions in a sandbox")
    ap.add_argument("--only", choices=("claude", "codex"))
    ap.add_argument("--feature", type=lambda s: set(s.split(",")), help="comma list of: " + ",".join(f for f, _, _ in FEATURES))
    ap.add_argument("--codex-alone", action="store_true",
                    help="a Codex-only machine: no Claude install and no ~/.claude in the sandbox; only install.sh --codex, Codex rows only")
    ap.add_argument("--keep", action="store_true", help="keep the sandbox and print its path")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--watch", action="store_true",
                    help="one tmux window to watch and film: status pane, Claude left, Codex right (attach: tmux -L sn-watch attach)")
    ap.add_argument("--pace", type=float, default=None,
                    help="watch mode: scale the holds on each step's title (~2 s) and result (~4 s); default 1, 0 = none")
    ap.add_argument("--step", action="store_true", help="watch mode: hold each step until Enter is pressed in the status pane")
    ap.add_argument("--leak-terms", metavar="FILE", help="watch mode: also abort when any term in FILE (one per line) is on screen")
    ap.add_argument("--no-hold-final", action="store_true", help="watch mode: tear down when the run ends instead of waiting for q")
    ap.add_argument("--scenario", choices=("dance",),
                    help="watch mode: run a scripted scenario instead of the proof suite (dance: Claude and Codex work together)")
    ap.add_argument("--stage", action="store_true",
                    help="with --scenario dance: build the sandbox and the two sessions, then hold while YOU type the prompts "
                         "(no scene checks; Enter in the status pane advances the cards, q ends it)")
    ap.add_argument("--autotype", action="store_true",
                    help="with --stage: the runner types the prompt card's lines itself (each when its session is ready) and "
                         "moves from scene to scene by itself; nobody presses Enter")
    ap.add_argument("--status-pane", nargs=2, metavar=("STATUS", "FIFO"), help=argparse.SUPPRESS)
    ap.add_argument("--scan-watch", action="store_true", help=argparse.SUPPRESS)  # the film's guard pass (scan_watch_main)
    a = ap.parse_args()
    if a.scan_watch:
        return scan_watch_main(a.leak_terms)
    if a.status_pane:
        status_pane_main(*a.status_pane)
        return 0
    if a.selftest:
        return selftest()
    bad = scenario_problem(a)
    if bad:
        print(bad, file=sys.stderr)
        return 2
    if a.codex_alone:
        if a.only == "claude":
            print("--codex-alone has no Claude: it cannot be combined with --only claude", file=sys.stderr)
            return 2
        a.only = "codex"
    if not a.watch and (a.pace is not None or a.step or a.leak_terms or a.no_hold_final):
        print("--pace, --step, --leak-terms and --no-hold-final need --watch", file=sys.stderr)
        return 2
    if a.pace is not None and a.pace < 0:
        print("--pace must be 0 or more", file=sys.stderr)
        return 2
    if a.leak_terms and not os.path.isfile(a.leak_terms):
        print("--leak-terms: no such file %s" % a.leak_terms, file=sys.stderr)
        return 2
    known = {f for f, _, _ in FEATURES}
    if a.feature and not a.feature <= known:
        print("unknown feature(s): %s" % ", ".join(sorted(a.feature - known)), file=sys.stderr)
        return 2
    live = load_scenario(a.scenario)(a) if a.scenario else Live(a)
    results, lines, kept = execute(live)
    out = [render_table(results, pane_rows=live.PANE_ROWS if live.watch else (), features=live.FEATURES)] + [redact(ln) for ln in lines]
    if kept:
        out.append("sandbox kept: %s" % kept)
    try:
        print("\n".join(out))
        sys.stdout.flush()
    except OSError:  # BrokenPipe: the verdict is still the exit code
        pass
    return 1 if lines else 0


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt("signal %d" % signum)


def execute(live):
    """Run the suite. Whatever happens (an exception, Ctrl-C, SIGTERM, SIGHUP), teardown runs:
    the sandbox Codex auth.json is wiped and the sandbox tmux server is killed."""
    old = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            old[sig] = signal.signal(sig, _raise_interrupt)
        except (ValueError, OSError):
            pass
    err, lines, kept = None, [], None
    try:
        try:
            live.go()
        except Abort as exc:
            err = str(exc)
        except KeyboardInterrupt:
            err = "interrupted"
        except Exception as exc:  # setup crashed: report it, never hide it
            err = "run crashed: %r" % (exc,)
        live.stopping = live.stopping or bool(err)
        if err:
            live.mark_aborted(err)  # q, Ctrl-C, a crash, any Abort: the status file says why
        try:
            live.finish_realdirs()
        except KeyboardInterrupt:
            err = err or "interrupted"
        except Abort as exc:  # the screen guard can trip while the last step runs
            err = err or str(exc)
            live.mark_aborted(err)
        if err:
            # its own row: filing it under realdirs read as "the real dirs were touched" when no
            # CLI had a key and nothing ran (realdirs keeps its own row, when it was measured)
            live.results.append({"feature": "run", "title": RUN_TITLE,
                                 "cli": "both", "status": FAIL, "detail": "run aborted: " + err, "evidence": None})
        lines = fail_lines(live.results)
        try:
            live.finish_watch(wait=not err)
        except KeyboardInterrupt:
            pass
        except Abort as exc:  # a guard trip in the final hold: still a failed run, with its message
            if not err:
                err = str(exc)
                live.results.append({"feature": "run", "title": RUN_TITLE, "cli": "both", "status": FAIL,
                                     "detail": "run aborted: " + err, "evidence": None})
            lines = fail_lines(live.results)
    finally:
        kept = live.teardown(bool(lines) or bool(err))
        for sig, h in old.items():
            try:
                signal.signal(sig, h)
            except (ValueError, OSError):
                pass
    return live.results, lines, kept


if __name__ == "__main__":
    sys.exit(main())
