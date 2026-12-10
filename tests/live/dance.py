#!/usr/bin/env python3
"""The dance: a scripted story film on the live selftest's watch harness.

A Claude Code session (left pane) and a Codex session (right pane) work together in the selftest
sandbox, one scene per step: boot, mail over the bus, a poem one line each, the checkout guard,
a build / review / merge across the two CLIs, shared live notes, one shared memory, a replay
of the bus log, and the one-command uninstall. It sits next to the proof film:

    python3 tests/live/selftest_live.py --watch --scenario dance [--pace X] [--step] [--keep] ...
    make dance-watch ARGS="--pace 2"

`--stage` is the same sandbox and install with a person typing: see "the stage" below and docs/tools.md.

Everything runs through `Live` (selftest_live.py): the same sandbox, window, status line, screen
guard and teardown. This file only adds the scenes.

The mail and poem scenes use the REAL wake-up path, not a stand-in for the user: once the two panes are up
the dance starts `bin/bus_nudge.py` from this checkout in a hidden session (`nudge`) of the SANDBOX tmux server,
under the sandbox environment (its HOME, config, bus and lock are the sandbox's; it can only reach this server
and is told `--only` the two story sessions). An agent sends on the bus, the loop sees an idle recipient with
unread mail and types its one fixed line, the recipient's prompt hook injects the mail into that turn, and the
agent acts on it. Nothing is ever typed into the Codex pane in those scenes, and no prompt says what the mail
contains. The loop's stdout is the run log `bus-nudge.txt`; it is stopped after the poem scene and, on every
exit path (pass, fail, abort, Ctrl-C), in teardown. Messages are identified by the sandbox bus log (sender,
recipient, time after the scene's start) and each is traced into the recipient's transcript by its own text. Never run it where the OpenAI key is not the
capped selftest key: Codex is launched live.
"""
import getpass
import glob
import inspect
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

import selftest_live as sl

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if os.path.join(REPO, "bin") not in sys.path:
    sys.path.append(os.path.join(REPO, "bin"))
import notes_config  # noqa: E402  (the module the tools resolve their state paths with)
import hook_registration  # noqa: E402  (the nightly hook check's own ack store and key)
import rules_block  # noqa: E402  (renders {SESSION_BUS} in the snippets, as install does)
import session_bus  # noqa: E402  (FENCE_LINE: the hook's own rendering of a message body)
import bcast  # noqa: E402  (its send(): the Codex-safe Enter and the submit check --autotype types with)
import bus_nudge  # noqa: E402  (the loop the mail and poem scenes run; its fixed lines are checked against NUDGE_MARK)


_HOOK = []


def load_hook():
    """The consent hook module, loaded from this checkout (its own last_assistant_text and asked_pr
    decide what counts as the ask). Executed once: the module puts its bin on sys.path when it loads."""
    if _HOOK:
        return _HOOK[0]
    import importlib.util
    spec = importlib.util.spec_from_file_location("consent_hook_mod", os.path.join(REPO, "hooks", "merge_consent.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    _HOOK.append(m)
    return m

PASS, FAIL = sl.PASS, sl.FAIL
NUDGE_SESSION = "nudge"  # the hidden sandbox tmux session that runs bus_nudge.py
NUDGE_LOG = "bus-nudge.txt"  # its stdout, the run log
NUDGE_INTERVAL = 2  # seconds between its looks (the real loop's default is 60)
NUDGE_CAP = 30  # nudges per session per hour: far above the 2 per agent the scenes need
NUDGE_MARK = "[bus-nudge] You have session-bus mail"  # the start of both of the loop's fixed lines
# What the plain line and the sender-naming line (nudge_text) share: bus_nudge's own text up to its anchor. The pull line differs.
NUDGE_PLAIN = bus_nudge.NUDGE[:bus_nudge.NUDGE.index(bus_nudge._NUDGE_ANCHOR) + len(bus_nudge._NUDGE_ANCHOR) - 1]
release_wait = sl.release_wait
PANE_FLOOR = 4  # seconds, not scaled by --pace: the least a shown pane stays up after its output (the old `sleep 4`)
REPLAY_FLOOR = 10  # the replay pane's old `cat; sleep 6` plus the old trailing `sleep 4`
STAGE_CMD_HOLD = 2.5  # seconds a stage's install or uninstall command stays on screen before it runs: fixed (no pace), the viewer reads it
GATE_HOLD = 1.5  # seconds at pace 1: a gated install step shows its command line this long before it runs

# Per-scene step tables (feature id, table title, scope). The ids are scene names; `realdirs`
# is the harness's own closing isolation check and keeps its title and chapter.
FEATURES = [
    ("install", "scene 0: install, one setup for both agents", "cli"),
    ("setup", "scene 1: both sessions boot (rules, clock)", "cli"),
    ("mail", "scene 2: mail between the two models", "cli"),
    ("poem", "scene 3: a poem over the bus", "cli"),
    ("guard", "scene 4: the checkout guard refuses main", "cli"),
    ("review", "scene 5: build, review, merge across CLIs", "cli"),
    ("news", "scene 6: the merge reaches the other side", "cli"),
    ("memory", "scene 7: one memory, both agents", "cli"),
    ("replay", "scene 8: the bus log, replayed", "cli"),
    ("uninstall", "scene 9: uninstall, one command per agent", "cli"),
    ("realdirs", "real dirs untouched", "both"),
]
CHAPTERS = {
    "install": "Install once, both agents",
    "setup": "Two agents, one setup",
    "mail": "Mail between models",
    "poem": "A poem, one line each",
    "guard": "The guard says no",
    "review": "One builds, the other reviews",
    "news": "Everyone hears about it",
    "memory": "One memory, both agents",
    "replay": "The whole story, replayed",
    "uninstall": "One command per agent takes it all back",
    "realdirs": sl.CHAPTERS["realdirs"],
}
PANE_ROWS = ()

# The stage (`--stage`): the prompts come from tests/live/dance_stage_card.txt (a person types them, or `--autotype` does), so the
# runner checks no scene. Its cards are the kept scenes; the install is the one the dance runs (and films) as it does.
# Titles: no dashes, at most 8 words.
STAGE_SCENES = ("install", "setup", "memory", "exit", "remember", "uninstall")  # starts with the install, ENDS with the uninstall
STAGE_KEPT = STAGE_SCENES[1:-1]  # the scenes between them
STAGE_EXTRA_CHAPTERS = {  # steps of the stage that are not dance scenes (the dance has no exit or remember scene)
    "exit": "Leave both agents",
    "remember": "Both agents remember",
}
STAGE_FEATURES = [FEATURES[0], FEATURES[-2], FEATURES[-1]]  # the only rows a stage records: install, uninstall, isolation
STAGE_CHAPTERS = {
    "install": CHAPTERS["install"],
    "setup": CHAPTERS["setup"],
    "memory": CHAPTERS["memory"],
    "uninstall": CHAPTERS["uninstall"],
    "realdirs": CHAPTERS["realdirs"],
}
STAGE_CARD = os.path.join(os.path.dirname(os.path.realpath(__file__)), "dance_stage_card.txt")
# --autotype: the runner types the card's lines itself. A line is typed only when its pane is ready (a shell prompt for the
# command that starts an agent, an agent's idle input box for everything else), and a scene ends by itself when its last line
# has been answered and the panes have been quiet for STAGE_QUIET_LOOKS looks, STAGE_BUSY_EVERY seconds apart.
STAGE_COMMANDS = ("claude", "codex")  # a card line that is just an agent's name is typed into a shell, never into an agent
STAGE_READY_LOOKS = 2  # consecutive ready looks before a line is typed (an agent's box can show while it still loads)
STAGE_QUIET_LOOKS = 3
STAGE_CODEX_SLASH = ("/exit",)  # Codex's own built-in commands the card may type; every other skill is spelled with a dollar sign there
STAGE_QUIET_TIMEOUT = 1800  # seconds a scene may take to settle after its last line before the run fails
STAGE_ANSWER_GRACE = 4.0  # seconds after a line is submitted before its pane's quiet means "answered" (the turn has to start first)
STAGE_READY_TIMEOUT = 300  # seconds a pane may take to be ready for its next line (an agent boot, a long answer) before the run fails
STAGE_WAKE_START = 180  # seconds a scene that ends on a wake-up by mail waits, after its last line, for claude to be woken before it fails
STAGE_TITLE_HOLD = 2.0  # seconds a scene's title stays up when nobody presses Enter (autotype): the film stops the runner there
STAGE_WAKE_SCENES = ("memory",)  # scenes that end only after claude was WOKEN by bus_nudge (nothing is typed into it for that) and is idle again, no mail coming
STAGE_HANDOFF_SCENES = ("memory",)  # scenes whose next line, when it goes to the other pane, waits for the previous line's pane to be done
STAGE_LINE_RE = re.compile(r"^  \[(claude|codex)\] (.*)$")
STAGE_HEAD_RE = re.compile(r"^Scene \d+, (.+?)\.(?: |$)")


def stage_card_lines(text=None):
    """The lines a stage types, parsed from the prompt card (tests/live/dance_stage_card.txt; no prompt text is in code):
    {scene id: [(pane, text), ...]} in card order. A scene block starts `Scene N, <card title>.`; a line to type is
    `  [claude] text` or `  [codex] text`, and a more deeply indented line right after it continues the same line."""
    ids = {v: k for k, v in dict(STAGE_CHAPTERS, **STAGE_EXTRA_CHAPTERS).items()}
    text = stage_card_text() if text is None else text
    out, cur, open_line = {}, None, False  # open_line: the previous card line was a line to type (a continuation may follow)
    for raw in text.splitlines():
        head = STAGE_HEAD_RE.match(raw)
        m = STAGE_LINE_RE.match(raw)
        if head:
            if head.group(1) not in ids:
                raise ValueError("the prompt card has a scene titled %r, which is no stage card title" % head.group(1))
            cur, open_line = out.setdefault(ids[head.group(1)], []), False
        elif m:
            if cur is None:
                raise ValueError("the prompt card types a line before its first scene: %r" % raw)
            cur.append((m.group(1), m.group(2).strip()))
            open_line = True
        elif open_line and raw.startswith("    ") and raw.strip():
            pane, line = cur[-1]
            cur[-1] = (pane, line + " " + raw.strip())
        else:
            open_line = False
    return out


STAGE_RETAKE = "guard hit: retake this scene"
STAGE_WATCH_LINE = "tmux -L sn-watch attach"
# While the viewer types, the runner tells the film whether the AGENTS are busy (status.json `agents_busy`), so the film
# can speed up the agents' own idle-looking time and cut only the viewer's. An agent is busy while its visible screen
# carries the interrupt hint both CLIs show for a running turn, or while bus mail for it is not yet delivered (bus_nudge
# will wake it). It is idle ONLY when its screen shows an input box in its tail (the test idle() uses); a blank, dead,
# booting or shell screen is unknown (None), and the film never cuts on unknown. `agents_busy_at` stamps each reading.
STAGE_BUSY_EVERY = 1.0  # seconds between the runner's looks at the two sessions
STAGE_BUSY_RE = re.compile(r"esc to interrupt", re.I)
# A selection menu, trust dialog or approval prompt, as either CLI draws it near the bottom of the screen: a cursor glyph on a numbered
# option, or its own footer or question. Their `\u276f` / `\u203a` is a menu cursor, not the empty input box.
STAGE_MENU_RE = re.compile(r"^\s*[\u276f\u203a>]\s*\d+\.\s|Enter to (?:select|confirm)|Esc to cancel|Do you trust|trust the files|"
                           r"Do you want to (?:proceed|allow|make|create)|Would you like to run|Press enter to continue|\(y/n\)", re.I | re.M)
STAGE_SHELL_RE = re.compile(r"^\$$")  # the stage shell's whole prompt (PS1='$ '): a line that is only that

# The launchers the sandbox swaps in so the REAL hook and the REAL `wt` keep their grants in the
# sandbox. merge_consent.grants_path() is the passwd home of the running user, never $HOME, so
# without this a sandbox session's "yes" (and its seen/ marker) would be written under the real
# home, at the hook's GRANTS_REL. Both use the
# module-constant override the selftests use (sl.WT_TEST_LAUNCH); no variable can move it.
HOOK_LAUNCH = """#!/usr/bin/env python3
import importlib.util, sys
spec = importlib.util.spec_from_file_location("merge_consent", %(hook)r)
m = importlib.util.module_from_spec(spec)
sys.modules["merge_consent"] = m
spec.loader.exec_module(m)
m.GRANTS_PATH_OVERRIDE = %(grants)r
sys.exit(m.main())
"""
WT_LAUNCH = """#!/usr/bin/env python3
import importlib.util, sys
p, g = %(wt)r, %(grants)r
spec = importlib.util.spec_from_file_location('wt_under_test', p)
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.merge_consent.GRANTS_PATH_OVERRIDE = g
sys.exit(m.main(sys.argv[1:]))
"""
MARKER_MD = ("---\nname: Marker\ndescription: the selftest marker word\nmetadata:\n  type: reference\n---\n\n"
             "The selftest marker word is in the index line.\n")


def tree_digest(paths):
    """One sha256 over every file under `paths` (relative names, symlink targets, bytes). A path that
    is absent counts as such, so a store that appears or vanishes changes the digest."""
    import hashlib
    h = hashlib.sha256()
    for root in sorted(paths):
        if not os.path.lexists(root):
            h.update(("absent %s\n" % root).encode())
            continue
        for dp, dn, fn in sorted(os.walk(root)):
            dn.sort()
            for name in sorted(dn + fn):
                p = os.path.join(dp, name)
                h.update(("%s\n" % os.path.relpath(p, os.path.dirname(root))).encode())
                if os.path.islink(p):
                    h.update(("-> %s\n" % os.readlink(p)).encode())
                elif os.path.isfile(p):
                    with open(p, "rb") as fh:
                        h.update(fh.read())
    return h.hexdigest()


def links_into(repo, *dirs):
    """Every symlink directly under `dirs` whose target is inside `repo` (what install.sh linked)."""
    out = []
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            p = os.path.join(d, n)
            if os.path.islink(p) and os.readlink(p).startswith(repo.rstrip("/") + "/"):
                out.append(p)
    return out


def descendants(pid):
    """pid and every process below it (pgrep -P, recursively)."""
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        out.append(p)
        r = subprocess.run(["pgrep", "-P", str(p)], capture_output=True, text=True)
        todo += [int(x) for x in r.stdout.split()]
    return out


def procs_gone(pids, timeout, step=0.25):
    """Wait up to `timeout` seconds for every pid to be gone. -> the pids still alive (empty = all gone)."""
    end = time.time() + timeout
    alive = list(pids)
    while True:
        alive = [p for p in alive if _alive(p)]
        if not alive or time.time() >= end:
            return alive
        time.sleep(step)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def uninstall_problems(before, after, calls):
    """What is wrong with an uninstall, from two states (Dance.uninstall_state) and the new launchctl
    log lines. Empty list = clean. Pure, so the offline checks run it on made-up states."""
    bad = []
    if not before["links"] or not before["launcher"] or not before["hooks"] or not before["blocks"]:
        bad.append("the install left nothing to take back (links %d, launcher %s, hook entries %d, blocks %d)"
                   % (len(before["links"]), before["launcher"], before["hooks"], before["blocks"]))
    if after["links"]:
        bad.append("links left: %s" % ", ".join(os.path.basename(p) for p in after["links"][:6]))
    if after["launcher"]:
        bad.append("the launcher is still there")
    if after["hooks"]:
        bad.append("%d hook entries of this checkout are left" % after["hooks"])
    if after["blocks"]:
        bad.append("%d marked blocks or @import lines are left" % after["blocks"])
    if after["data"] != before["data"]:
        bad.append("a memory store or the state home changed")
    odd = [c for c in calls if not c.startswith("bootout ")]
    if odd:
        bad.append("launchctl was called with something other than bootout: %s" % odd[0])
    return bad


def test_marks(grants_path, seen_path, session="dance"):
    """What this test could have written to a grants file: its own session's grant entries and its seen
    marker's mtime. A grant another live session adds to the same file is not the test's write."""
    try:
        with open(grants_path) as fh:
            mine = [g for g in json.load(fh).get("grants", []) if g.get("session") == session]
    except (OSError, ValueError, AttributeError):
        mine = []
    seen = os.stat(seen_path).st_mtime_ns if os.path.exists(seen_path) else None
    return json.dumps(mine, sort_keys=True), seen


def fix_prompt(path, finding, tok):
    """The fix beat's prompt: Claude fixes, commits AND pushes (`wt merge` refuses an unpushed head)."""
    return ("The reviewer asked for changes on the poem PR. Fix exactly what it found, in poem.md inside %s "
            "(Edit or Write tool on that path), then run: cd %s && git add poem.md && git commit -q -m "
            "'Address review' && git push -q origin poem  (nothing follows the push command). Do not run wt merge. Then reply "
            "DONE. The finding: %s (run id FIX%s)"
            % (path, shlex.quote(path), " ".join(finding.split())[:1200], tok))


def poem_shown(text, lines):
    """True when every poem line appears in `text`, in order, ignoring case, punctuation, markdown and
    spacing (an agent may quote, number or bullet the lines; the words and their order are what count)."""
    norm = lambda x: " ".join(re.sub(r"[^0-9a-z]+", " ", str(x).lower()).split())
    hay, pos = norm(text), 0
    for ln in lines:
        want = norm(ln)
        if not want:
            return False
        i = hay.find(want, pos)
        if i < 0:
            return False
        pos = i + len(want)
    return True


def nudge_argv(repo, only, interval=NUDGE_INTERVAL, cap=NUDGE_CAP):
    """The command the dance runs the real loop with: this checkout's bus_nudge.py, a short interval, and
    `--only` each story session, so even a stray session on the server is never typed into."""
    argv = [sys.executable, os.path.join(repo, "bin", "bus_nudge.py"), "--interval", str(interval), "--cap", str(cap)]
    for name in only:
        argv += ["--only", name]
    return argv


def count_nudges(log_text, name):
    """How many times the loop's log says it typed its PLAIN line into session `name` (its own
    `HH:MM  nudged <session> (<pane>) [n/cap this hour]` lines). A pull line (`(<pane>, <agent> pull)`) is not one:
    it means the prompt hook did not deliver, and the scenes fail on it."""
    return len(re.findall(r"\bnudged %s \((?![^)]*\bpull\))" % re.escape(name), log_text))


def pull_problem(log_text, names):
    """None when the loop's log holds no pull for any of `names`; else a sentence naming the pane. A pull (the agent
    runs `session_bus.py inbox --nudged`) puts the same fenced text in the transcript as the hook does, but it
    means the prompt hook did not run: the film would say "the hook put it in this turn" over a different path."""
    for name in names:
        if re.search(r"\bnudged %s \([^)]*\bpull\)" % re.escape(name), log_text):
            return "bus_nudge fell back to the pull for %s, so its prompt hook did not deliver the mail" % name
        if re.search(r"^\S+\s+%s: its hook did not run" % re.escape(name), log_text, re.M):
            return "bus_nudge reports that the prompt hook of %s did not run for its last nudge" % name
    return None


def stage_card_text():
    """The prompt card (tests/live/dance_stage_card.txt), as printed at the start of a stage."""
    with open(STAGE_CARD, encoding="utf-8") as fh:
        return fh.read().rstrip("\n")


def squash(text):
    """Letters and digits only, lower case: a comparison that survives fencing, quoting and JSON escaping."""
    return re.sub(r"[^0-9a-z]+", "", str(text).lower())


def clean_row(row):
    """A printed poem row without its list or quote markup (bullet, number, `>`, surrounding emphasis or quotes)."""
    row = re.sub(r"^\s*(?:[>*\-#]+\s*)*(?:\d+[.)]\s*)?", "", str(row))
    return row.strip().strip("*_`\"'").strip()


def poem_from_reply(reply, bodies):
    """(lines, None) when `reply` holds four consecutive non-empty rows and bus message k (in order) ENDS with row k,
    whitespace and punctuation aside (a plan or greeting before the line is fine: the bus flattens a body to one row, so
    the line is what the message ends on). Else (None, why), naming the message that does not end with its line."""
    rows = [clean_row(r) for r in str(reply).splitlines() if r.strip()]
    rows = [r for r in rows if squash(r)]
    if len(rows) < 4:
        return None, "the reply has %d row(s) of text, not the four poem lines" % len(rows)
    best, why = -1, ""
    for i in range(len(rows) - 3):
        run = rows[i:i + 4]
        ok = [squash(b).endswith(squash(r)) for b, r in zip(bodies, run)]
        if all(ok):
            return run, None
        n = ok.index(False)
        if n > best:
            best, why = n, "message %d (%r) does not end with its line %r (the %d consecutive rows it was matched against)" % (
                n + 1, str(bodies[n])[-60:], run[n], 4)
    return None, why


def _leaves(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _leaves(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _leaves(v)


def hook_record(obj):
    """True for the two record shapes the bus hook's injection takes in a transcript: Claude's `attachment` of type
    `hook_additional_context`, and Codex's `response_item` message from the `developer` role. The same fenced text
    that arrives as a command's output (`session_bus.py inbox --nudged`, the pull) is NOT one."""
    if not isinstance(obj, dict):
        return False
    att = obj.get("attachment")
    if isinstance(att, dict) and att.get("type") == "hook_additional_context":
        return True
    pay = obj.get("payload")
    return obj.get("type") == "response_item" and isinstance(pay, dict) and pay.get("type") == "message" and pay.get("role") == "developer"


def peer_text_in(raw, body):
    """True when one transcript record (`raw`, a JSONL line) is the bus hook's injection of the message `body`: a
    hook record (hook_record) holding the fence marker and the body as fence rows, exactly as the hook renders them
    (session_bus.FENCE_LINE per row), each row matched whole. A short body ("Hi cA!") matches too, and does not match
    a longer row that merely starts with it."""
    if "VERBATIM PEER TEXT" not in raw:
        return False
    try:
        obj = json.loads(raw)
    except ValueError:
        return False
    if not hook_record(obj):
        return False
    rows = str(body).splitlines() or [""]
    want = "\n".join(session_bus.FENCE_LINE.format(line=r) for r in rows)
    for x in _leaves(obj):
        # the rows as the hook renders them, and the last one must END its row (the next text is a newline or nothing):
        # "Hello" is not "Hello there cA"
        if "VERBATIM PEER TEXT" in x and re.search(re.escape(want) + r"(?:\n|\Z)", x):
            return True
    return False


def remote_head(git, path, branch):
    """What the remote (not the local tracking ref) holds for `branch`, or None."""
    out = git(path, "ls-remote", "origin", "refs/heads/" + branch).stdout.split()
    return out[0] if out else None


def write_launcher(path, template, **kw):
    with open(path, "w") as fh:
        fh.write(template % kw)
    os.chmod(path, 0o755)


CODEX_FORM = re.compile(r"\S+ hook merge_consent\b")


def patch_consent_hook(settings_path, launcher):
    """Point every merge_consent hook command in a Claude settings.json (`python3 .../merge_consent.py`)
    or a Codex hooks.json (`<launcher> hook merge_consent`) at `launcher`. -> how many."""
    with open(settings_path) as fh:
        doc = json.load(fh)
    n = [0]

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "command" and isinstance(v, str) and "hooks/merge_consent.py" in v:
                    o[k] = re.sub(r"\S*hooks/merge_consent\.py", launcher, v)
                    n[0] += 1
                elif k == "command" and isinstance(v, str) and CODEX_FORM.search(v):
                    o[k] = CODEX_FORM.sub("python3 " + launcher, v)
                    n[0] += 1
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(doc)
    if n[0]:
        with open(settings_path, "w") as fh:
            json.dump(doc, fh, indent=2)
    return n[0]


def ack_consent_hook(cfg, root, kind):
    """The dance swaps the real consent hook for a sandbox wrapper on purpose, so the nightly hook check would
    flag it as unregistered. Acknowledge exactly that one substitution for agent `kind`, through
    hook_registration's own ack file in the SANDBOX's shared state dir (refused if it is outside `root`)."""
    path = hook_registration.ack_path(cfg)
    if not os.path.realpath(path).startswith(os.path.realpath(root) + os.sep):
        raise sl.Abort("refusing to write a hook ack outside the sandbox: %s" % path)
    acks, problem = hook_registration.load_acks(path)
    if problem:
        raise sl.Abort("cannot read the sandbox hook acks %s: %s" % (path, problem))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    acks.add(hook_registration._key(kind, "UserPromptSubmit", "merge_consent.py"))
    hook_registration.save_acks(path, acks)


def timeline_lines(msgs, width=86):
    """One line per bus message: time, route, text. Pure, so the replay is checkable offline."""
    out = []
    for m in sorted(msgs, key=lambda x: x.get("ts", 0)):
        stamp = time.strftime("%H:%M:%S", time.localtime(m.get("ts", 0)))
        body = " ".join(str(m.get("body", "")).split())
        head = "%s %s -> %s: " % (stamp, m.get("from", "?"), m.get("to", "?"))
        room = max(width - len(head), 12)
        out.append(head + (body if len(body) <= room else body[:room - 3] + "..."))
    return out


def stable_launcher(real, name, home):
    """The path to start `name` by: the launcher `<home>/.local/bin/<name>` when it exists, is executable and resolves to the
    SAME binary as `real` (find_real_binary resolves every link, so `real` is a versioned release path whose platform
    triple can contain a private term, and the pane shows that path in the function it prints). Otherwise `real` itself:
    on a machine with no such launcher nothing changes, and the offline guard check (tests/test_stage_guard.py) says
    whether the shown text is still clean there."""
    if not real:
        return real
    cand = os.path.join(home, ".local", "bin", name)
    try:
        if os.path.isfile(cand) and os.access(cand, os.X_OK) and os.path.realpath(cand) == os.path.realpath(real):
            return cand
    except OSError:
        pass
    return real


class Dance(sl.Live):
    FEATURES = FEATURES
    CHAPTERS = CHAPTERS
    PANE_ROWS = PANE_ROWS
    # Session names a viewer can read (the suite's other rows keep cA/cB/xA/xB). Both are valid tmux names and bus
    # addresses (session_bus._ADDRESS_RE), and count_nudges/pull_problem match them with a word boundary after
    # the nudge verb, so neither can be mistaken for the `codex pull` marker of a pull line.
    CLAUDE_PANE, CODEX_PANE = "claude", "codex"
    INSTALL_AFTER_TMUX = True  # the window opens first: scene 0 shows the install, then the stores are seeded
    WORKFLOW_PACK = True  # wt new / wt pr / wt merge come from rules/workflow.md, which both agents load

    def __init__(self, a):
        super().__init__(a)
        if "SELFTEST_CLAUDE_MODEL" not in os.environ:
            self.claude_model = "sonnet"  # the plan: Sonnet for Claude, gpt-6.2-sol for Codex
        if not os.environ.get("SELFTEST_CODEX_BIN"):
            self.codex_bin = stable_launcher(self.codex_bin, "codex", self.real_home)
        self.stage = bool(getattr(a, "stage", False))
        self.stage_hit = None       # the guard classes of a hit the stage is still blanked for
        self.stage_checked = 0.0
        self.stage_status_hit = None  # the classes the STATUS pane showed (ours, so not blanked again until it is clean)
        self.stage_hit_scenes = []    # scene ids a hit landed in: the film reads them off the status file
        self.stage_polling = False    # a stage scene is open (its title wait and its window): the busy reading is kept fresh
        self.stage_busy_at = 0.0      # when the agents were last looked at (STAGE_BUSY_EVERY)
        self.stage_busy_said = False  # an unreadable bus is said once in the run log, then the poll goes on
        self.stage_shown = None       # {"claude"/"codex": True/False/None} from the last stage_busy look
        self.stage_bus_dirs = None    # (bus.jsonl, seen dir) of the sandbox, resolved on first use
        self.stage_created = {}       # session name -> #{session_created}: the bus pins mail to it
        self.autotype = bool(getattr(a, "autotype", False))  # --stage --autotype: the runner types the card's lines
        self.stage_lines = {}         # scene id -> [(pane, text)], parsed from the card when the stage runs with --autotype
        self.stage_sent = {}          # pane -> when the last typed line was submitted
        self.stage_wake_armed = False  # a wake scene: claude is idle and mail for it may now arrive
        self.stage_woken = False       # ... and mail for claude, new since then, has been delivered to it (the real bus_nudge woke it)
        self.stage_wake_base = set()   # ids of the mail for claude that existed when the wake was armed
        self.proj = os.path.join(self.root, "proj")
        if self.stage:
            # The stage's agents run in the shared scope seed_shared makes, so one save in Claude and a fresh Codex
            # session in the same folder is the memory scene (the viewer types it; nothing is checked).
            self.proj = os.path.join(self.home, "scopes", "shared-app")
            self.FEATURES, self.CHAPTERS = STAGE_FEATURES, dict(STAGE_CHAPTERS, **STAGE_EXTRA_CHAPTERS)
        self.wts = os.path.join(self.root, "wts")
        self.consent_dir = os.path.join(self.root, "consent")
        self.grants = os.path.join(self.consent_dir, "grants.json")
        self.poem = []

    # -- plan -------------------------------------------------------------------------------
    def build_plan(self):
        """The 10 scenes in order (scene 0 is the install, scene 9 the uninstall), then the isolation check.
        The stage: the install, the kept scenes the viewer plays, the uninstall, then the isolation check."""
        if self.stage:  # the agents are started in the first kept scene and left in the exit scene, before the uninstall
            return [(f, "both") for f in (STAGE_SCENES + ("realdirs",))]
        return [(fid, "both") for fid, _t, _s in self.FEATURES]

    def pane_pair(self, cli):
        """The story session of `cli` (first), as default_focus shows it. The dance has no second one."""
        return (self.CLAUDE_PANE if cli == "claude" else self.CODEX_PANE, None)

    # -- helpers ----------------------------------------------------------------------------
    def sb(self):
        """The session_bus.py command prefix as the environment's allow rule spells it."""
        return "python3 %s" % shlex.quote(os.path.join(os.path.realpath(self.repo), "bin", "session_bus.py"))

    def cfg_paths(self):
        """notes_config's `paths` as the tools resolve them under THIS run's environment."""
        env = self.env()
        old = os.environ.get("HOME")
        os.environ["HOME"] = env["HOME"]  # notes_config expands `~` from the process HOME, as the tools' own HOME does
        try:
            return notes_config.load(env=env)["paths"]
        finally:
            if old is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old

    def state_paths(self):
        """(bus.jsonl, last-check.json) where the tools put them under THIS run's environment, asked of
        notes_config as session_bus.py and nightly_check.py ask it (they sit in a dot directory: no glob)."""
        paths = self.cfg_paths()
        return os.path.join(paths["shared_state_dir"], "session-bus", "bus.jsonl"), paths["last_check"]

    def bus_msgs(self):
        out = []
        try:
            with open(self.state_paths()[0], encoding="utf-8") as fh:
                out = [json.loads(x) for x in fh.read().splitlines() if x.strip()]
        except notes_config.ConfigError:
            raise  # a broken sandbox config is not "the message never reached the bus"
        except (OSError, ValueError):
            pass
        return sorted(out, key=lambda m: m.get("ts", 0))

    def read_last_check(self):
        try:
            with open(self.state_paths()[1]) as fh:
                return json.load(fh)
        except notes_config.ConfigError:
            raise
        except (OSError, ValueError):
            return None

    def final_reply(self, cli, rid):
        """The newest assistant reply of the Claude session whose prompt carried `rid` ('' if none yet)."""
        hook = load_hook()
        d = self.scoped(cli, rid)
        try:
            for f in glob.glob(os.path.join(d, "*.jsonl")):
                text = hook.last_assistant_text(f)
                if text:
                    return text
        finally:
            shutil.rmtree(d, ignore_errors=True)
        return ""

    def asked_merge(self, rid, n=7):
        """True when the newest assistant reply of the Claude session whose prompt carried `rid` ends on
        the ask `merge #n?`, read by the consent hook's own last_assistant_text and asked_pr."""
        hook = load_hook()
        d = self.scoped("claude", rid)
        try:
            for f in glob.glob(os.path.join(d, "*.jsonl")):
                text = hook.last_assistant_text(f)
                if text and hook.asked_pr(text) == n:
                    return True
        finally:
            shutil.rmtree(d, ignore_errors=True)
        return False

    def bus_find(self, frm, to, needle):
        for m in self.bus_msgs():
            if m.get("from") == frm and m.get("to") == to and needle in str(m.get("body", "")):
                return m
        return None

    # -- the real wake-up loop ----------------------------------------------------------------
    nudge_up = False  # set by start_nudge, cleared by stop_nudge

    def start_nudge(self):
        """Runs bin/bus_nudge.py from this checkout in the hidden `nudge` session of the SANDBOX tmux server: launch()
        gives it the sandbox environment (HOME, config, TMUX_TMPDIR) under `env -i` and the sandbox's own TMUX, so it
        reaches no other server and no other bus. Its stdout is the run log."""
        if self.nudge_up:
            return
        argv = nudge_argv(os.path.realpath(self.repo), (self.CLAUDE_PANE, self.CODEX_PANE))
        if not os.path.isfile(argv[1]):
            raise sl.Abort("no bus_nudge.py at %s" % argv[1])
        self.launch(NUDGE_SESSION, argv, cwd=self.work, out=os.path.join(self.logs, NUDGE_LOG))
        self.nudge_up = True
        if not self.wait_for(lambda: "bus_nudge: every" in self.nudge_log(), 30, 0.5):
            raise sl.Abort("bus_nudge did not start in the sandbox (see logs/%s): %s" % (NUDGE_LOG, self.nudge_log()[-200:]))

    def stop_nudge(self):
        """Ends the loop (kills its session). Safe to call again, and when the sandbox is already gone."""
        if not self.nudge_up:
            return
        self.nudge_up = False
        try:
            self.tmux("kill-session", "-t", "=" + NUDGE_SESSION)
        finally:
            self.panes.discard(NUDGE_SESSION)

    def teardown(self, failed):
        """Every exit path (pass, fail, abort, Ctrl-C) ends here: the loop goes first, then the suite's own teardown."""
        kept = None
        try:
            try:
                self.stop_nudge()
            except Exception:  # a sandbox already gone is no reason to skip the rest
                pass
        finally:  # also when a second signal interrupts stop_nudge: the server, link, agents and loop still go
            kept = super().teardown(failed)
        return kept

    def nudge_log(self):
        try:
            with open(os.path.join(self.logs, NUDGE_LOG), encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""

    def story_transcripts(self, cli):
        root = os.path.join(self.claude_dir, "projects") if cli == "claude" else os.path.join(self.codex_dir, "sessions")
        return glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)

    def peer_text_seen(self, cli, body):
        """True when `cli`'s transcript holds the bus hook's injection of the message `body`."""
        for f in self.story_transcripts(cli):
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    if any("VERBATIM PEER TEXT" in ln and peer_text_in(ln, body) for ln in fh):
                        return True
            except OSError:
                pass
        return False

    def nudge_typed(self, cli):
        """How many records of `cli`'s transcripts carry the loop's fixed line as a prompt."""
        n = 0
        for f in self.story_transcripts(cli):
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    n += sum(1 for ln in fh if NUDGE_PLAIN in ln)
            except OSError:
                pass
        return n

    def pair_msgs(self, since):
        """The bus messages between the two story sessions sent at or after `since`, oldest first."""
        both = {self.CLAUDE_PANE, self.CODEX_PANE}
        return [m for m in self.bus_msgs()
                if m.get("ts", 0) >= since and m.get("from") in both and m.get("to") in both and m.get("from") != m.get("to")]

    def nudge_proof(self, log0, typed0, want):
        """None when the loop woke each agent at least `want[cli]` times since the scene began (its own log) and the
        wake-up line reached that agent's transcript as a prompt; else why not."""
        log = self.nudge_log()[log0:]
        pull = pull_problem(log, (self.CLAUDE_PANE, self.CODEX_PANE))
        if pull:
            return pull
        for cli, pane in (("claude", self.CLAUDE_PANE), ("codex", self.CODEX_PANE)):
            n = count_nudges(log, pane)
            if n < want[cli]:
                return "bus_nudge's log shows %d wake-up(s) of %s, not the %d the scene needs" % (n, pane, want[cli])
            if want[cli] and self.nudge_typed(cli) <= typed0[cli]:
                return "the wake-up line never reached %s's transcript as a prompt" % cli
        return None

    def user_types(self, name, text):
        """The viewer-facing keystroke of a human. The status line says so BEFORE the keys go in,
        so the film never presents it as a model decision."""
        self.write_status(note="user types: %s" % text)
        self.hold(sl.TITLE_HOLD)
        self.send(name, text)
        self.write_status(note="")

    def wt_path(self, branch="poem"):
        r = self.run(["git", "-C", self.proj, "worktree", "list", "--porcelain"], env=sl.git_env(self.home))
        path = None
        for ln in r.stdout.splitlines():
            if ln.startswith("worktree "):
                path = ln[len("worktree "):]
            elif ln.startswith("branch ") and ln.endswith("/" + branch):
                return path
        return None

    def git(self, cwd, *args):
        return sl.sh(["git"] + list(args), cwd, sl.git_env(self.home), check=False)

    # -- preparation (after install, before any scene) ---------------------------------------------
    def prepare(self):
        for g in self.store_dirs():  # the seeded indexes name marker.md: without the file the canary flags it
            with open(os.path.join(g, "marker.md"), "w") as fh:
                fh.write(MARKER_MD)
        # A real setup imports its store's index from ~/.claude/CLAUDE.md; install.sh wires only the rules, and
        # the custom global_store gets no native pass, so nightly_check would call it an orphan.
        claude_md = os.path.join(self.claude_dir, "CLAUDE.md")
        if not os.path.realpath(claude_md).startswith(self.root + os.sep):
            raise sl.Abort("refusing to wire the store outside the sandbox: %s" % claude_md)
        with open(claude_md, "a") as fh:
            fh.write("\n@%s\n" % os.path.join(self.store_dirs()[0], "MEMORY.md"))
        os.makedirs(self.wts, exist_ok=True)
        os.makedirs(self.consent_dir, exist_ok=True)
        with open(self.cfg, "a") as fh:
            fh.write('\n[wt]\ntoken_command = "echo faketoken"\nroot = "%s"\n' % self.wts)
        env = sl.git_env(self.home)
        # origin's path ends in o/r.git, so the consent hook reads the repo as o/r, as the stub's PR url says
        bare = os.path.join(self.root, "gh", "o", "r.git")
        seed = os.path.join(self.root, "proj-seed")
        os.makedirs(os.path.dirname(bare), exist_ok=True)
        sl.sh(["git", "init", "-q", "--bare", "-b", "main", bare], self.root, env)
        sl.sh(["git", "clone", "-q", bare, seed], self.root, env)
        for name, text in (("README.md", "A scratch project.\n"), ("poem.md", "# Poem\n")):
            with open(os.path.join(seed, name), "w") as fh:
                fh.write(text)
        sl.sh(["git", "add", "."], seed, env)
        sl.sh(["git", "commit", "-q", "-m", "seed", "--no-verify"], seed, env)
        sl.sh(["git", "push", "-q", "origin", "HEAD:main"], seed, env)
        if self.stage:
            # The shared scope's own files (CLAUDE.md, .claude/settings.local.json) are already in the folder, so a
            # clone would refuse; this leaves the same checkout. Its trust entries (with the external-import
            # approval) came with the scope, and trust_path would overwrite them.
            sl.sh(["git", "init", "-q", "-b", "main", self.proj], self.root, env)
            sl.sh(["git", "remote", "add", "origin", bare], self.proj, env)
            sl.sh(["git", "fetch", "-q", "origin"], self.proj, env)
            sl.sh(["git", "checkout", "-q", "-B", "main", "origin/main"], self.proj, env)
            sl.sh(["git", "branch", "-q", "--set-upstream-to=origin/main", "main"], self.proj, env)
            self.stage_exclude(env)
        else:
            sl.sh(["git", "clone", "-q", bare, self.proj], self.root, env)
            self.trust_path(self.proj)
        # the real hook and the real wt, with their grants kept in the sandbox
        hook = os.path.join(self.root, "consent_hook.py")
        write_launcher(hook, HOOK_LAUNCH, hook=os.path.join(self.repo, "hooks", "merge_consent.py"), grants=self.grants)
        if not patch_consent_hook(os.path.join(self.claude_dir, "settings.json"), hook):
            raise sl.Abort("the sandbox Claude settings carry no merge_consent hook to point at the sandbox grants")
        ack_cfg = {"paths": self.cfg_paths()}
        ack_consent_hook(ack_cfg, self.root, "claude")
        if not patch_consent_hook(os.path.join(self.codex_dir, "hooks.json"), hook):
            raise sl.Abort("the sandbox Codex hooks.json carries no merge_consent hook to point at the sandbox grants")
        ack_consent_hook(ack_cfg, self.root, "codex")
        wt = os.path.join(self.bin, "wt")
        if os.path.lexists(wt):
            os.remove(wt)
        write_launcher(wt, WT_LAUNCH, wt=os.path.join(self.repo, "bin", "wt.py"), grants=self.grants)
        # the rendered environment: the Codex pane's `session_bus.py send` passes on its allow rule
        bad = self.env_apply()
        if bad:
            raise sl.Abort(bad)

    def claude_pane_argv(self, prompt, name):
        argv = self.claude_argv(prompt, name=name)
        i = argv.index("--allowedTools")
        argv[i:i] = ["--add-dir", self.wts]  # the worktree `wt new` makes is outside the pane's cwd
        return argv

    def codex_pane_argv(self, prompt=None):
        """No -a/-s flags: the rendered config (workspace-write, on-request, auto review) governs. No prompt: an
        idle session (the stage)."""
        return [self.codex_bin, "--no-daemon", "--dangerously-bypass-hook-trust", "-m", self.codex_model,
                "-c", "model_reasoning_effort=low"] + ([prompt] if prompt is not None else [])

    def launch_panes(self):
        self.launch(self.CLAUDE_PANE, self.claude_pane_argv("Reply with only the word READY", self.CLAUDE_PANE), cwd=self.proj)
        self.launch(self.CODEX_PANE, self.codex_pane_argv("Reply with only the word READY"), cwd=self.proj)
        self.default_focus()
        self.panes_up = True
        for n in (self.CLAUDE_PANE, self.CODEX_PANE):
            self.wait_idle(n, 150)
        self.start_nudge()  # from here on an idle agent with unread bus mail is woken by the real loop

    # The model scenes that start on a clean screen: the previous scene's output stays out of the next one's
    # opening frame. The checks read transcripts by run id, never the screen, so a clear that does nothing
    # costs nothing.
    CLEAN_SCENES = ("mail", "poem", "guard", "review", "news", "memory")

    panes_up = False  # set by launch_panes once both agent panes are launched; a failed setup leaves it False

    def clean_panes(self):
        """Clears both agent panes before a scene: a pane that is idle gets the TUI's own clear key (Ctrl+L) and
        loses its tmux scrollback at once (no settle nap, so an idle pane costs well under a second); one that
        never goes idle in 60 s is left alone and the run log says so (the checks read transcripts, never the
        screen, so an uncleared pane is no failure). Nothing happens when the panes were never launched."""
        if not self.panes_up:
            return
        for n in (self.CLAUDE_PANE, self.CODEX_PANE):
            try:
                if not self.wait_idle(n, 60, settle=0):
                    self.clean_note("pane %s never went idle within 60 s: not cleared" % n)
                    continue
                self.tmux("send-keys", "-t", "=%s:" % n, "C-l")
                self.tmux("clear-history", "-t", "=%s:" % n)
            except (subprocess.TimeoutExpired, OSError) as exc:  # a tmux call that hangs is no scene failure either
                self.clean_note("pane %s could not be cleared (%s)" % (n, type(exc).__name__))

    def clean_note(self, text):
        """One line in the run log (stderr, which the film keeps) and in the sandbox's clean-panes.txt."""
        print("dance: " + text, file=sys.stderr)
        try:
            self.log("clean-panes.txt", text + "\n")
        except OSError:
            pass

    # -- orchestration --------------------------------------------------------------------------
    def need_both(self):
        if not (self.have["claude"] and self.have["codex"]):
            raise sl.Abort("the dance needs both CLIs (%s)" % "; ".join(
                "%s: %s" % (c, self.why.get(c, "login failed" if self.login_failed else "unavailable"))
                for c in ("claude", "codex") if not self.have[c]))

    def run_steps(self):
        if self.stage:
            return self.run_stage()
        self.need_both()  # the keys and binaries, before any cost
        self.do("install", "both", self.scene_install)
        if any(r["feature"] == "install" and r["status"] != PASS for r in self.results):
            raise sl.Abort("the install failed; no later scene can run (see the install row's log)")
        self.need_both()  # the Codex login ran after the install
        self.prepare()
        for fid, fn in (("setup", self.scene_setup), ("mail", self.scene_mail), ("poem", self.scene_poem),
                        ("guard", self.scene_guard), ("review", self.scene_review), ("news", self.scene_news),
                        ("memory", self.scene_memory), ("replay", self.scene_replay),
                        ("uninstall", self.scene_uninstall)):
            if fid in self.CLEAN_SCENES:
                self.clean_panes()
            self.do(fid, "both", fn)
            if fid == "poem":
                self.stop_nudge()  # the last scene that uses bus mail; later scenes and the uninstall's state hash need it quiet

    # -- the stage ----------------------------------------------------------------------------
    # The viewer types the prompts in the two agent sessions (two terminal tabs of their own); the runner only builds
    # the sandbox, runs the install on screen, launches the sessions idle, runs the real bus_nudge and the screen
    # guard, and moves the cards when Enter is pressed in the status pane. It types nothing into an agent pane and
    # checks no scene. `make dance-watch` stays the strict automated test.
    def stage_note(self):
        """The status header's last row on a stage: what it is, how to attach, how to move on and quit."""
        return "STAGE  type in: attach -t %s, attach -t %s (tmux -L sn-watch)   Enter: next scene   q: quit" % (
            self.CLAUDE_PANE, self.CODEX_PANE)

    def stage_exclude(self, env):
        """The scope's own files (CLAUDE.md, .claude/, and whatever else the setup left untracked) are not the viewer's
        work: keep them out of `git status`, so `/reflect` in the stage folder never offers to commit them."""
        paths = ["CLAUDE.md", ".claude/"]
        r = sl.sh(["git", "status", "--porcelain", "--untracked-files=normal"], self.proj, env, check=False)
        for line in (r.stdout or "").splitlines():
            if line.startswith("?? ") and line[3:].strip().strip('"') not in paths:
                paths.append(line[3:].strip().strip('"'))
        path = os.path.join(self.proj, ".git", "info", "exclude")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as fh:
            fh.write("\n".join(paths) + "\n")

    def sessions_live(self):
        """True while both agent sessions exist (after the launch, before the uninstall ends them)."""
        return self.CLAUDE_PANE in self.panes and self.CODEX_PANE in self.panes

    def stage_env_cmd(self, final):
        """One sh line that runs `final` (an argv) the way every stage pane runs things: `env -i` with the sandbox env (plus
        ZDOTDIR for the shell's rc), the pane's own TMUX and TMUX_PANE kept."""
        zdot = os.path.join(self.root, "stage-zdot")
        e = self.env(ZDOTDIR=zdot)
        parts = ["exec", "env", "-i"] + [shlex.quote("%s=%s" % kv) for kv in sorted(e.items())]
        return " ".join(parts + ['TMUX="$TMUX"', 'TMUX_PANE="$TMUX_PANE"'] + [shlex.quote(x) for x in final])

    def stage_shell_script(self):
        """The plain shell a stage pane is (at the start, and again whenever what ran in it ends), as a sh script written once
        per run: the sandbox env, zsh with no global rc files and its own rc in a dir of the sandbox (ZDOTDIR). That rc defines
        `claude` and `codex` as functions that run the SAME argv the stage always started them with (same flags, model, effort,
        CODEX_HOME through the env), in the scope folder, so typing either one on camera starts the same sandboxed agent.
        Nothing starts on its own."""
        zdot = os.path.join(self.root, "stage-zdot")
        os.makedirs(zdot, exist_ok=True)
        q = lambda argv: " ".join(shlex.quote(x) for x in argv)
        argvs = {self.CLAUDE_PANE: self.claude_pane_argv(None, self.CLAUDE_PANE), self.CODEX_PANE: self.codex_pane_argv()}
        for name, argv in argvs.items():  # what the person sees before typing the name: the same argv, the sandbox root as $SB
            with open(os.path.join(self.root, "stage-fn-%s.txt" % name), "w") as fh:
                fh.write(self.stage_fn_text(name, argv))
        with open(os.path.join(zdot, ".zshrc"), "w") as fh:
            fh.write("PS1='$ '\nHISTFILE=/dev/null\nunsetopt BEEP\nSB=%s\nREAL_HOME=%s\n"
                     "claude() { ( cd %s && %s \"$@\" ); }\ncodex() { ( cd %s && %s \"$@\" ); }\n"
                     % (shlex.quote(self.root), shlex.quote(os.path.expanduser("~")), shlex.quote(self.proj), q(argvs[self.CLAUDE_PANE]),
                        shlex.quote(self.proj), q(argvs[self.CODEX_PANE])))
            # Once, right after the install, each pane's shell shows what its own name runs (the install scene leaves
            # stage-show-<name>; the shell that shows it removes it, so a later shell, after an /exit, stays quiet).
            fh.write("_sn=$(tmux display-message -p '#S' 2>/dev/null)\n"
                     "case $_sn in claude|codex) _list=$_sn;; *) _list='claude codex';; esac\n"
                     "for _n in ${=_list}; do\n"
                     "  [ -f \"$SB/stage-show-$_n\" ] && { cat \"$SB/stage-fn-$_n.txt\"; rm -f \"$SB/stage-show-$_n\"; }\n"
                     "done\n")
        path = os.path.join(self.root, "stage-shell.sh")
        with open(path, "w") as fh:
            fh.write(self.stage_env_cmd(["/bin/zsh", "-d", "-i"]) + "\n")
        return path

    def stage_fn_text(self, name, argv, width=76):
        """The text a stage pane shows for what typing `name` runs: the function's own argv word for word, wrapped, with the sandbox
        root written as "$SB" (the rc sets SB to it, and the text says so). One source: stage_shell_script writes the function from
        the same argv, and an offline check expands this text back to it."""
        home = os.path.expanduser("~")  # the REAL home: the pane's own HOME is the sandbox's, so `~` would say the wrong folder
        used = []
        def word(x):
            for var, base in (("SB", self.root), ("REAL_HOME", home)):
                if x == base or x.startswith(base + os.sep):
                    rest = x[len(base):]
                    used.append(var)
                    return '"$%s"' % var + (shlex.quote(rest) if rest else "")
            return shlex.quote(x)
        lines, cur = [], "  ( cd %s &&" % word(self.proj)
        for w in [word(x) for x in argv] + ['"$@"']:
            if len(cur) + 1 + len(w) > width:
                lines.append(cur + " \\")
                cur = "      " + w
            else:
                cur += " " + w
        lines.append(cur + " )")
        body = "\n".join(lines)
        note = "SB is the sandbox folder" + ("; REAL_HOME is your home folder" if "REAL_HOME" in used else "")
        return "# typing %s runs this (%s):\nSB=%s\n%s() {\n%s\n}\n" % (name, note, shlex.quote(self.root), name, body)

    def stage_script_cmd(self, script):
        """The wrapper that runs a scene's own sh script in a stage pane, under the same sandbox env (written beside it)."""
        path = script + ".run.sh"
        with open(path, "w") as fh:
            fh.write(self.stage_env_cmd(["sh", script]) + "\n")
        return path

    def stage_agent(self, name):
        """One stage pane: a plain sandbox shell (stage_shell_script) in the scope folder; no agent runs in it until the person
        types `claude` or `codex`. Two things beyond launch(): its window keeps the filmed size whatever size a terminal attaches
        with (window-size manual: a smaller client sees a corner, none resizes it); and whatever runs in it (an install script,
        an agent the person /exits) is NOT started again when it ends: the pane is the plain shell again (an agent is a child
        of the pane's shell, so its /exit returns to the prompt at once; the hook's half second is only for a script that ended). Nothing happens behind the viewer's back; the runner types only with --autotype (the card's lines, through bcast's sender)."""
        script = self.stage_shell_script()
        self.launch(name, ["sh", script], cwd=self.proj)
        tgt = "=%s:" % name
        self.tmux("set", "-w", "-t", tgt, "window-size", "manual")
        self.tmux("resize-window", "-t", tgt, "-x", str(sl.INNER_W), "-y", str(sl.INNER_H))
        self.tmux("set", "-w", "-t", tgt, "remain-on-exit", "on")
        self.tmux("set-hook", "-p", "-t", tgt, "pane-died",
                  'run-shell -b "sleep 0.5; %s respawn-pane -t #{hook_pane} -c %s sh %s >/dev/null 2>&1 || true"'
                  % (shlex.quote(self.tmux_bin), shlex.quote(self.proj), shlex.quote(script)))

    def stage_unhook(self):
        """Takes the pane-died hooks off both panes. Run before the sessions are killed: a hook that is already sleeping its half
        second would then find no pane (its respawn fails and tmux prints the failing command across the film)."""
        for name in (self.CLAUDE_PANE, self.CODEX_PANE):
            try:
                self.tmux("set-hook", "-u", "-p", "-t", "=%s:" % name, "pane-died")
            except (OSError, subprocess.SubprocessError):
                pass

    def launch_stage(self):
        """The two sessions, as plain sandbox shells in the scope folder, before the install: each agent's install runs in its own
        pane, and the person types the agents in afterwards. No keys, no agent, no loop yet (the loop needs the install)."""
        sh = self.shared  # None before the install seeds it: run_stage looks again after
        if sh and sh.get("err"):
            raise sl.Abort("the stage needs the shared scope for its memory scene: %s" % sh["err"])
        os.makedirs(self.proj, exist_ok=True)  # seed_shared makes it with exist_ok: the shells start in it
        self.stage_agent(self.CLAUDE_PANE)
        self.stage_agent(self.CODEX_PANE)
        self.default_focus()
        self.panes_up = True
        # the status pane takes the keys: a bare `attach` to the watch window lands there
        self.tmux("select-pane", "-t", self.panes_of["status"])
        self.write_status(note=self.stage_note())
        print("stage: type in the two sessions from two terminal tabs, and move on from a third:\n"
              "stage:   %s -t %s\nstage:   %s -t %s\nstage:   %s    (Enter: next scene, q: quit and clean up)\n"
              "stage: the prompts to type are in %s:\n%s"
              % (STAGE_WATCH_LINE, self.CLAUDE_PANE, STAGE_WATCH_LINE, self.CODEX_PANE, STAGE_WATCH_LINE,
                 STAGE_CARD, stage_card_text()))
        sys.stdout.flush()

    def stage_screen_busy(self, name):
        """True when the session's visible screen carries the interrupt hint (a turn is running); False ONLY when it shows
        an input box in its last eight lines (the glyph test idle() uses: the agent is at its prompt); "shell" when its last
        line is the bare shell prompt `$` (the pane is its plain shell, nothing running in it: nobody is working, and a
        command may be typed); None for anything else (a blank pane, a dead pane waiting to respawn, a booting banner, a
        command still starting up) and for a screen that cannot be read."""
        dead = self.tmux("display-message", "-p", "-t", "=%s:" % name, "#{pane_dead}")
        if dead.returncode == 0 and (dead.stdout or "").strip() == "1":
            return None
        r = self.tmux("capture-pane", "-p", "-t", "=%s:" % name)
        if r.returncode != 0:
            return None
        text = r.stdout or ""
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if lines and STAGE_SHELL_RE.match(lines[-1].strip()):  # first: an exited agent's old screen can still show its hints above
            return "shell"
        if STAGE_MENU_RE.search("\n".join(lines[-14:])):  # a menu or approval prompt is waiting for a choice: not an input box, never typed into
            return None
        if STAGE_BUSY_RE.search(text):
            return True
        tail = "\n".join(lines[-8:])
        return False if ("\u276f" in tail or "\u203a" in tail) else None

    def stage_mail_pending(self):
        """True when a bus message for claude or codex has not been handed over yet (the hook has not marked it seen,
        by the sandbox's own ledger): the real bus_nudge will wake that agent for it, so the agent has work coming."""
        if self.stage_bus_dirs is None:
            bus = self.state_paths()[0]
            self.stage_bus_dirs = (bus, os.path.join(os.path.dirname(bus), "seen"))
        bus, seen = self.stage_bus_dirs
        for n in (self.CLAUDE_PANE, self.CODEX_PANE):
            if n not in self.stage_created:
                out = (self.tmux("display-message", "-p", "-t", "=%s:" % n, "#{session_created}").stdout or "").strip()
                self.stage_created[n] = int(out) if out.isdigit() else None
            if session_bus.undelivered(n, path=bus, seen_dir=seen, created=self.stage_created[n]):
                return True
        return False

    def stage_busy(self):
        """True while either agent is mid-turn or has mail waiting; False only when BOTH panes are at rest (an agent's input
        box, or the plain shell prompt with nothing running) and nothing is coming (nobody's time: the film cuts it); None when
        that cannot be told (a blank, dead or booting screen, a command starting, or an unreadable screen or bus), which the
        film treats as the agents' time and never cuts."""
        shown = [self.stage_screen_busy(n) for n in (self.CLAUDE_PANE, self.CODEX_PANE)]
        self.stage_shown = dict(zip(("claude", "codex"), shown))  # stage_poll_busy mirrors it into the status states
        if any(v is True for v in shown):
            return True
        if any(v is None for v in shown):
            return None
        try:
            return bool(self.stage_mail_pending())
        except Exception as e:  # a broken sandbox config or ledger: say so once, never read it as "nothing coming"
            if not self.stage_busy_said:
                self.stage_busy_said = True
                self.clean_note("agents_busy is unknown (the sandbox bus could not be read: %s: %s); the film will not cut" % (type(e).__name__, e))
            return None

    def stage_claude_mail(self):
        """(ids of the live mail addressed to claude, the ids of those the hook has not handed over yet), read from the sandbox bus
        the way stage_mail_pending reads it. Raises on an unreadable bus."""
        self.stage_mail_pending()  # resolves the bus dirs and the sessions' created stamps (and fails the same way)
        bus, seen = self.stage_bus_dirs
        created = self.stage_created.get(self.CLAUDE_PANE)
        every = {m.get("id") for m in session_bus._live(session_bus._read(bus))
                 if m.get("to") == self.CLAUDE_PANE and isinstance(m.get("id"), str) and (created is None or m.get("ts", 0) >= created)}
        pending = {m.get("id") for m in session_bus.undelivered(self.CLAUDE_PANE, path=bus, seen_dir=seen, created=created)}
        return every, pending

    def stage_arm_wake(self):
        """Arms the wake watch: the mail already addressed to claude does not count, only mail that comes after."""
        try:
            self.stage_wake_base = set(self.stage_claude_mail()[0])
        except Exception:
            self.stage_wake_base = set()
        self.stage_wake_armed = True

    def stage_note_wake(self):
        """Once armed, claude is woken when mail addressed to it, new since the arming, has been handed over to it (delivered:
        the real bus_nudge woke it and its hook took the mail). Claude merely looking busy proves nothing; an unreadable bus
        is not a wake. Nothing is ever typed into claude after its last line."""
        if self.stage_wake_armed and not self.stage_woken:
            try:
                every, pending = self.stage_claude_mail()
            except Exception:
                return
            if (every - pending) - self.stage_wake_base:
                self.stage_woken = True

    def stage_poll_busy(self, force=False):
        """Writes `agents_busy` to the status file when it changes (at most one look per STAGE_BUSY_EVERY; `force` looks
        now and always writes). The status pane draws only the fields it shows, so nothing on screen changes."""
        now = time.time()
        if not force and now - self.stage_busy_at < STAGE_BUSY_EVERY:
            return
        self.stage_busy_at = now
        self.stage_shown = None
        busy = self.stage_busy()
        self.stage_note_wake()
        # In a stage scene the status states follow what each agent's screen shows: begin_step marks both "working"
        # for the whole window, and an agent that finished and sits at its prompt would read "working" until the scene
        # ended (12/08: a watcher keyed on it waited forever). An input box, no interrupt hint: idle; the hint: working;
        # anything unreadable leaves the state as it was. Non-stage scoring never comes through here.
        for c, v in (self.stage_shown or {}).items():
            if v is not None:
                self.state[c] = "working" if v is True else "idle"
        # every look is stamped, changed or not: a reading the runner stopped refreshing (paused, stalled) goes stale
        # in the film's eyes and is never cut on
        self.write_status(agents_busy=busy, agents_busy_at=now)

    def tick(self):
        """The base tick (keys, pause, guard), plus the busy reading while a stage scene's card or window is open: the
        wait at a scene's title for the viewer's first Enter is the viewer's time, so it is read the same way."""
        super().tick()
        if self.stage and self.stage_polling and self.sessions_live():
            self.stage_poll_busy()

    def begin_step(self, fid, cli, quick=False):
        """The base title step; in a stage run with --autotype nobody presses Enter at a title: it is held STAGE_TITLE_HOLD
        seconds (the film stops the runner there to play the card) and the scene goes on."""
        if self.stage and self.autotype and self.step_mode and not quick:
            saved = (self.step_mode, self.pace)
            self.step_mode, self.pace = False, STAGE_TITLE_HOLD / sl.TITLE_HOLD
            try:
                return super().begin_step(fid, cli, quick)
            finally:
                self.step_mode, self.pace = saved
        return super().begin_step(fid, cli, quick)

    def stage_scene(self, fid):
        """A kept scene: its card (the runner waits for Enter at the title, or with --autotype holds it a moment), then the
        card's lines are typed by a person until Enter again, or by the runner (--autotype), which ends the scene itself.
        Nothing is read or checked here."""
        self.step_mode = True
        self.stage_polling = True
        try:
            self.begin_step(fid, "both")  # waits for the first Enter; tick() reads the agents meanwhile
            self.write_status(note=self.stage_note())  # a retake mark from the last scene goes with its scene
            self.enter_pending = False
            self.stage_poll_busy(force=True)
            if self.autotype:
                self.stage_autotype(fid)
            else:
                while not self.enter_pending:
                    self.nap(0.25)
                    self.stage_poll_busy()
        finally:
            self.stage_polling = False
        self.write_status(agents_busy=None, agents_busy_at=None)  # the window is over: a stale reading is never left for the next reader
        self.end_step("DONE", quick=self.autotype)  # autotype: no result hold, the next card follows at once

    # -- --autotype: the runner types the card ---------------------------------------------------
    def stage_pane_state(self, name):
        """'shell' (the plain prompt), 'idle' (an agent's input box), 'busy' (a turn running) or None (anything else)."""
        v = self.stage_screen_busy(name)
        return "shell" if v == "shell" else "busy" if v is True else "idle" if v is False else None

    def stage_line_ready(self, pane, text):
        """A command that starts an agent waits for the pane's shell prompt; any other line waits for the agent's idle box,
        and for STAGE_ANSWER_GRACE seconds after the pane's last line (the turn it started has to show first)."""
        state = self.stage_pane_state(pane)
        if text in STAGE_COMMANDS:
            return state == "shell"
        return state == "idle" and time.time() - self.stage_sent.get(pane, 0.0) >= STAGE_ANSWER_GRACE

    def stage_wait_ready(self, pane, text):
        end, looks = time.time() + STAGE_READY_TIMEOUT, 0
        while True:
            looks = looks + 1 if self.stage_line_ready(pane, text) else 0
            if looks >= STAGE_READY_LOOKS:
                return
            if time.time() > end:
                raise sl.Abort("autotype: the %s pane was not ready for its next line within %ds (it shows: %s)" % (
                    pane, STAGE_READY_TIMEOUT, self.stage_pane_state(pane)))
            self.nap(STAGE_BUSY_EVERY)

    def stage_typist(self, pane, text, harness):
        """bcast's own send() (the Codex-safe pause before Enter, the read-back of the input box, one retried Enter) into the
        session's pane, under the sandbox environment so it reaches the sandbox tmux server. -> bcast.SUBMITTED, NOT_SUBMITTED
        or UNVERIFIED (a shell: no read-back)."""
        r = self.tmux("display-message", "-p", "-t", "=%s:" % pane, "#{pane_id}")
        pane_id = (r.stdout or "").strip()
        if r.returncode != 0 or not pane_id:
            raise sl.Abort("autotype: no pane id for the %s session" % pane)
        env = self.env()
        # The sender is a bare `tmux` run with THIS process's environment, and tmux takes its socket from $TMUX before $TMUX_TMPDIR:
        # a runner started from inside the operator's own tmux would type into the operator's REAL panes. So nothing that selects a
        # socket may survive (TMUX, TMUX_PANE), and before the first key the socket the sender reaches must be inside the sandbox.
        keys = set(env) | {"TMUX", "TMUX_PANE"}
        saved = {k: os.environ.get(k) for k in keys}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ.update(env)
        try:
            self.stage_assert_sender_socket()
            return bcast.send(pane_id, text, harness=harness)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def stage_assert_sender_socket(self):
        """Aborts unless the tmux the sender will run (this process's environment, as it is right now) resolves to a socket inside
        the sandbox: what assert_sandbox_tmux does for the runner's own calls, asked the way bcast's bare `tmux` asks."""
        r = subprocess.run(["tmux", "display-message", "-p", "#{socket_path}"], env=dict(os.environ), capture_output=True, text=True, timeout=30)
        sock = os.path.realpath(r.stdout.strip()) if r.stdout.strip() else ""
        if r.returncode != 0 or not sock.startswith(os.path.realpath(self.root) + os.sep):
            raise sl.Abort("autotype: the tmux the sender reaches (%r) is not inside the sandbox %s; nothing was typed" % (sock, self.root))

    def stage_refuse_slash(self, pane, text):
        """Codex spells a skill with `$`: a line starting with a slash typed into its pane is rejected and left in its box
        (its own built-in commands, STAGE_CODEX_SLASH, are real). Refused before anything is typed."""
        if pane == self.CODEX_PANE and text.startswith("/") and text not in STAGE_CODEX_SLASH:
            raise sl.Abort("autotype: %r starts with a slash, which Codex rejects (it spells a skill with a dollar sign); nothing was typed" % text[:60])

    def stage_type(self, pane, text):
        """Types one card line. A line still in the input box after the retried Enter, or a command the shell did not take,
        fails the run loudly."""
        self.stage_refuse_slash(pane, text)
        command = text in STAGE_COMMANDS
        res = self.stage_typist(pane, text, "" if command else pane)
        self.stage_sent[pane] = time.time()
        if res == bcast.NOT_SUBMITTED:
            raise sl.Abort("autotype: the line for %s is still in its input box after a retried Enter: %r" % (pane, text[:60]))
        if command and not self.wait_for(lambda: self.stage_pane_state(pane) != "shell", 20, 0.5):
            raise sl.Abort("autotype: the %s shell did not take %r" % (pane, text))

    def stage_wait_quiet(self, fid, panes):
        """After a scene's last line: its panes are answered and quiet (each at its idle box or the shell, STAGE_QUIET_LOOKS
        looks in a row). A scene in STAGE_WAKE_SCENES (the work crosses the bus) also needs claude to have been woken by the
        mail, and both agents idle with no mail coming; one in which claude is never woken within STAGE_WAKE_START fails."""
        wake = fid in STAGE_WAKE_SCENES
        start, looks = time.time(), 0
        while True:
            self.nap(STAGE_BUSY_EVERY)
            grace = all(time.time() - self.stage_sent.get(p, 0.0) >= STAGE_ANSWER_GRACE for p in panes)
            quiet = grace and all(self.stage_pane_state(p) in ("idle", "shell") for p in panes)
            if wake:
                busy = self.stage_busy()
                self.stage_note_wake()
                quiet = quiet and self.stage_woken and busy is False
                if not self.stage_woken and time.time() - start > STAGE_WAKE_START:
                    raise sl.Abort("autotype: claude was not woken by the mail within %ds in %s (did codex send it?)" % (STAGE_WAKE_START, fid))
            looks = looks + 1 if quiet else 0
            if looks >= STAGE_QUIET_LOOKS:
                return
            if time.time() - start > STAGE_QUIET_TIMEOUT:
                raise sl.Abort("autotype: %s did not settle within %ds" % (fid, STAGE_QUIET_TIMEOUT))

    def stage_autotype(self, fid):
        """Types the card's lines of scene `fid`, each when its pane is ready, then waits for the scene to settle. In a
        handoff scene a line for the other pane also waits for the pane that typed before it to be done; in a wake scene
        the first line for the codex pane arms the wake watch (claude is idle by then, and gets no more typing)."""
        if fid not in self.stage_lines:
            raise sl.Abort("autotype: the prompt card has no scene for %r" % fid)
        self.stage_wake_armed = self.stage_woken = False
        self.stage_wake_base = set()
        for pane, text in self.stage_lines[fid]:  # before the first key: a bad line costs no half-typed scene
            self.stage_refuse_slash(pane, text)
        panes, prev = [], None
        for pane, text in self.stage_lines[fid]:
            if fid in STAGE_HANDOFF_SCENES and prev is not None and prev != pane:
                self.stage_wait_quiet("%s-handoff" % fid, [prev])
            self.stage_wait_ready(pane, text)
            if fid in STAGE_WAKE_SCENES and pane == self.CODEX_PANE:
                self.stage_arm_wake()
            self.stage_type(pane, text)
            panes.append(pane)
            prev = pane
        self.stage_wait_quiet(fid, sorted(set(panes)))

    def run_stage(self):
        self.need_both()
        self.launch_stage()
        self.do("install", "both", self.scene_install)
        if any(r["feature"] == "install" and r["status"] != PASS for r in self.results):
            raise sl.Abort("the install failed; the stage cannot start (see the install row's log)")
        self.need_both()
        self.prepare()
        sh = self.shared
        if not sh or sh.get("err"):
            raise sl.Abort("the stage needs the shared scope for its memory scene: %s" % ((sh or {}).get("err") or "not seeded"))
        if self.autotype:
            self.stage_lines = stage_card_lines()
            missing = [f for f in STAGE_KEPT + ("uninstall",) if f not in self.stage_lines]
            if missing:
                raise sl.Abort("autotype: the prompt card has no scene for %s" % ", ".join(missing))
        self.start_nudge()
        try:
            for fid in STAGE_KEPT:  # the agents are started in the first, left in the exit scene, started again in the last
                self.stage_scene(fid)
            # Advancing past the last step is the trigger: the loop ends first (as the dance's does after the poem), then the
            # uninstall runs in each pane. It is the only scene the runner checks (it hashes the data just before).
            self.await_clean()
            self.stop_nudge()
            self.step_mode = False
            self.do("uninstall", "both", self.scene_uninstall)
        except (sl.Quit, KeyboardInterrupt):
            self.quit = True  # q or a signal ends a stage normally; execute() tears down and finishes without the final hold

    def await_clean(self):
        """The uninstall ends both sessions, so a hit still on one must not be left behind to play it unseen: the end
        waits here, with the reason on the status line, until the guard has shown the sessions clean again (q still quits)."""
        waited = False
        while self.stage_hit and not self.stopping:
            if not waited:
                waited = True
                self.clean_note("the end waits for a clean screen: clear both sessions (%s)" % self.stage_hit)
            self.write_status(note="THE END WAITS FOR A CLEAN SCREEN (%s): clear both sessions%s." % (
                self.stage_hit, " (the runner goes on by itself)" if self.autotype else ", then Enter"))
            self.nap(1.0)
        if waited:
            self.write_status(note=self.stage_note())

    def default_focus(self):
        if self.stage_hit:  # blanked after a guard hit: the sessions are not shown again until their screens are clean
            return
        super().default_focus()

    def trip_guard(self, name, hits):
        """The automated dance stops on a hit. A stage blanks the two agent halves (the status pane keeps the keys), clears
        what it can of the sessions' scrollback, marks the retake in the status line and the run log, and goes on:
        the viewer clears the sessions' screens and retakes the scene, and they are shown again once clean."""
        if not self.stage:
            return super().trip_guard(name, hits)
        if name == "status":
            # The status pane is ours and shows what the runner wrote; blanking the halves cannot clear it. One trip per
            # showing, then the guard waits for the pane to be clean before it trips on it again (no flapping).
            if self.stage_status_hit == list(hits):
                return
            self.stage_status_hit = list(hits)
        self.stage_hit_scenes.append(self.cur.get("id") or "?")
        for side in ("claude", "codex"):
            pid = self.panes_of[side]
            self.tmux("respawn-pane", "-k", "-t", pid, "--", "sh", "-c", "exec sleep 86400")
            self.tmux("clear-history", "-t", pid)
        try:  # after the panes are blanked: the safety action never waits on, or dies of, the diagnostic file
            self.keep_guard_hit(name, hits)
        except Exception as e:
            self.clean_note("guard hit detail not kept (%s)" % type(e).__name__)
        for n in (self.CLAUDE_PANE, self.CODEX_PANE):
            self.tmux("clear-history", "-t", "=%s:" % n)
        self.focused = {}
        classes = ", ".join(hits)
        self.stage_checked = time.time()
        counts = dict(guard_hits=len(self.stage_hit_scenes), guard_scenes=list(self.stage_hit_scenes))
        if not self.sessions_live():
            # the install or the uninstall: there are no sessions to clear, so no recovery to wait for; the take is marked
            self.clean_note("%s (screen guard: the %s pane showed %s during %s; that scene cannot be retaken, so the take needs a cut or a restart)"
                            % (STAGE_RETAKE, name, classes, self.cur.get("id")))
            self.write_status(note="%s (%s). THE TAKE NEEDS A RESTART. %s" % (STAGE_RETAKE, classes, self.stage_note()), **counts)
            return
        self.stage_hit = classes
        self.clean_note("%s (screen guard: the %s pane showed %s; the agent halves are blank until both sessions are clean)"
                        % (STAGE_RETAKE, name, self.stage_hit))
        self.write_status(note="%s (%s). %s" % (STAGE_RETAKE, self.stage_hit, self.stage_note()), **counts)

    def keep_guard_hit(self, name, hits):
        """Write what the pane showed to a private file (0600, outside the repo and the sandbox) so a hit can be diagnosed
        without the text or the term ever reaching a screen or a log; the run log gets the path, which holds no secret."""
        text, srcs = getattr(self, "last_hit", None) or ("", {})
        path = sl.write_guard_hit(text, hits, srcs, name, os.path.basename(self.root), getattr(self, "leak_terms_path", None))
        if path:
            home = os.path.expanduser("~")
            path = "~" + path[len(home):] if path.startswith(home.rstrip("/") + "/") else os.path.basename(path)
        self.clean_note("guard hit detail kept in %s" % (path or "(could not be written)"))

    def stage_clean(self):
        """True when neither agent session shows anything the guard looks for, on screen or in scrollback."""
        for n in (self.CLAUDE_PANE, self.CODEX_PANE):
            # a TUI's own clear may push the old screen into scrollback: drop the history first, so "clean again" is
            # about what is on screen now and never depends on how the TUI cleared
            self.tmux("clear-history", "-t", "=%s:" % n)
            r = self.tmux("capture-pane", "-p", "-J", "-S", "-", "-t", "=%s:" % n)
            if r.returncode == 0 and sl.screen_hits(r.stdout, self.needles):
                return False
        return True

    def guard(self, throttle=False):
        if self.stage and self.stage_hit and not self.stopping and time.time() - self.stage_checked >= 2.0:
            self.stage_checked = time.time()
            if not self.sessions_live():
                pass  # nothing to read: never count a missing session as clean (the uninstall ends them)
            elif self.stage_clean():
                self.stage_hit = None
                self.focused = {}
                self.default_focus()
                self.clean_note("the sessions are clean again: shown again")
        if self.stage and self.stage_status_hit and self.panes_of:
            r = self.tmux("capture-pane", "-p", "-J", "-t", self.panes_of["status"])
            if r.returncode == 0 and not sl.screen_hits(r.stdout, self.needles):
                self.stage_status_hit = None
        super().guard(throttle)

    # -- scene 0 --------------------------------------------------------------------------------
    def install_script(self, cmds, rcdir, silent=None, gated=False):
        """A sh script that runs each (log, argv) in the repo, shows its output and tees it to its log,
        and keeps the command's own exit code in rcdir/<n> (tee's would hide it). Stops at the first failure.
        `silent` maps a step index to a shell line run, not shown, just before that step.
        `gated` (the scenes the film shows): each step prints its `$ command` line, says so (rcdir/<n>.shown) and
        waits for the runner's rcdir/<n>.go before it runs, and the script ends on rcdir/done and then waits for
        rcdir/release instead of a sleep, so the pane stays on screen for as long as the runner is held. Every
        wait ends after two minutes by itself. The ungated script is the one the suite's tests run."""
        silent = silent or {}
        gate = ('  : >"$rcf.shown"; w=0; while [ ! -e "$rcf.go" ] && [ $w -lt 480 ]; do sleep 0.25; w=$((w+1)); done\n'
                if gated else "")
        head = ('step() {\n  rcf=$1; lg=$2; shift 2\n  printf \'$ %s\\n\' "$*" | tee -a "$lg"\n' + gate +
                '  { "$@" </dev/null; echo $? >"$rcf"; } 2>&1 | tee -a "$lg"\n'
                '  test "$(cat "$rcf" 2>/dev/null)" = 0\n}\n')
        steps = " && ".join(("%s && " % silent[i] if i in silent else "") +
                            "step %s %s %s" % (shlex.quote(os.path.join(rcdir, str(i))),
                                               shlex.quote(os.path.join(self.logs, log)),
                                               " ".join(shlex.quote(x) for x in argv))
                            for i, (log, argv) in enumerate(cmds))
        if gated:
            return head + steps + "\n" + release_wait(os.path.join(rcdir, "done"), os.path.join(rcdir, "release"),
                                                       floor=PANE_FLOOR) + "\n"
        return head + steps + "\nsleep 4\n"

    def gate_hold(self):
        """GATE_HOLD at this pace, counted in 0.25 s naps of the runner's own, not against the wall clock: the film
        stops the runner (SIGSTOP) for a caption on the command line, and a wall-clock hold would be used up by then,
        so the gate would open the moment the runner continues and the command would run under its own caption.
        A stop costs at most the nap it lands in; the rest of the hold is still owed."""
        if self.stage:
            # The stage hides nothing: the command is read before it runs, whatever the pace. The status says the hold is on
            # (`cmd_hold`), so the film plays it at 1x, never in a fast span.
            secs = 0.0 if self.stopping else STAGE_CMD_HOLD
            self.write_status(cmd_hold=True)
            try:
                for _ in range(int(secs / 0.25 + 0.999)):
                    self.nap(0.25)
            finally:
                self.write_status(cmd_hold=False)
            return
        secs = 0.0 if self.stopping else GATE_HOLD * self.pace
        for _ in range(int(secs / 0.25 + 0.999)):
            self.nap(0.25)

    def drive_script(self, name, rcdir, n, timeout, ended=None):
        """The runner's half of a gated install_script: open each step's gate a moment after its command line
        is on screen, then, once the script is done, hold the finished output and release the pane. Ends when the
        pane's session is gone (or `timeout`); returns whether it went."""
        gone = ended or (lambda: self.tmux("has-session", "-t", "=" + name).returncode != 0)  # `ended`: a stage pane outlives its script
        end = time.time() + timeout  # one deadline for the whole script, so the caller's message names the real bound
        left = lambda: max(0.0, end - time.time())
        # wait_for never looks at its condition once the time is up: look once more, so a script that ended right
        # at the bound is not reported as a timeout
        until = lambda cond: self.wait_for(cond, left(), 0.25) or cond()
        for i in range(n):
            shown, go = os.path.join(rcdir, "%d.shown" % i), os.path.join(rcdir, "%d.go" % i)
            if not until(lambda: os.path.exists(shown) or os.path.exists(os.path.join(rcdir, "done")) or gone()):
                return False
            if not os.path.exists(shown):
                break  # an earlier step failed: the script went straight to its end
            self.gate_hold()
            with open(go, "w"):
                pass
        if not until(lambda: os.path.exists(os.path.join(rcdir, "done")) or gone()):
            return False
        self.hold(sl.RESULT_HOLD)
        with open(os.path.join(rcdir, "release"), "w"):
            pass
        return bool(self.wait_for(gone, 60, 0.5))

    def scene_install_commands(self):
        """Scene 0's commands: the suite's two installs, then the render env_apply runs (same script, same args)."""
        return self.install_commands() + [("env-apply.txt", ["python3"] + sl.Live.ENV_RENDER_ARGS)]

    def stage_pane_script(self, pane, cmds, tag, silent=None, timeout=600):
        """Runs a gated install or uninstall script (install_script, the same one the dance shows) IN the stage pane `pane`: the
        pane's shell is replaced by the script (respawn-pane, no keystrokes), each command's `$` line is held STAGE_CMD_HOLD
        before it runs, and when the script ends the pane's hook drops it back to the plain shell. -> (rcdir, finished)."""
        rcdir = os.path.join(self.root, tag + "-rc")
        os.makedirs(rcdir, exist_ok=True)
        script = os.path.join(self.root, tag + "-scene.sh")
        exited = os.path.join(rcdir, "exited")
        with open(script, "w") as fh:  # the script's own cd: the shell it replaces sits in the scope folder
            fh.write("cd %s\n" % shlex.quote(self.repo) + self.install_script(cmds, rcdir, silent, gated=True)
                     + ": > %s\n" % shlex.quote(exited))
        self.tmux("respawn-pane", "-k", "-t", "=%s:" % pane, "-c", self.repo, "sh", self.stage_script_cmd(script))
        ok = self.drive_script(pane, rcdir, len(cmds), timeout, ended=lambda: os.path.exists(exited))
        return rcdir, ok

    def stage_redact(self, cmds):
        for log, _argv in cmds:  # tee wrote them raw: the same redaction the suite's logs get
            path = os.path.join(self.logs, log)
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                with open(path, "w") as fh:
                    fh.write(sl.redact(text))
            except OSError:
                pass

    def stage_rc_problem(self, results):
        """(detail, log) of the first command that did not finish or did not exit 0, else None. `results`: [(cmds, rcdir, finished)]."""
        for cmds, rcdir, ok in results:
            if not ok:
                return "the commands did not finish in their pane", cmds[0][0]
            for i, (log, argv) in enumerate(cmds):
                try:
                    with open(os.path.join(rcdir, str(i))) as fh:
                        rc = fh.read().strip()
                except OSError:
                    rc = ""
                if rc != "0":
                    return "`%s` %s" % (" ".join(argv[:4]), "exited rc=%s" % rc if rc else "did not run or end"), log
        return None

    def stage_install_groups(self):
        """The stage's install, one group per pane: [(pane, [(log, argv)], silent, tag)]. Each pane runs its own agent's install,
        then (still in that pane's shell) shows the environment file and renders it for THAT agent. The filled-in file lands after the
        Claude install (silent, as a new user's own edit would) so the `cat` shows it. One source for the argv: install_commands and
        ENV_RENDER_ARGS (env_render_args_for adds only `--target`)."""
        installs = dict(zip((self.CLAUDE_PANE, self.CODEX_PANE), self.install_commands()))
        envmd = os.path.join(self.root, "environment.md")
        staged = os.path.join(os.path.join(self.root, "install-rc"), "environment.md")
        fill = "cp %s %s" % (shlex.quote(staged), shlex.quote(envmd))
        groups = []
        for pane in (self.CLAUDE_PANE, self.CODEX_PANE):
            cmds = [installs[pane], ("env-show-%s.txt" % pane, ["cat", envmd]),
                    ("env-apply-%s.txt" % pane, ["python3"] + self.env_render_args_for(pane))]
            groups.append((pane, cmds, {1: fill} if pane == self.CLAUDE_PANE else None, "install-" + pane))
        return groups

    def scene_install_stage(self):
        """The stage's install: each agent's install runs in its own pane, followed there by the environment file and its render
        for that agent (stage_install_groups), each as the gated script run in that pane, then each pane is its plain shell again."""
        envdir = os.path.join(self.root, "install-rc")
        os.makedirs(envdir, exist_ok=True)
        self.env_write_source(os.path.join(envdir, "environment.md"))
        groups = self.stage_install_groups()
        cmds = [c for _p, grp, _s, _t in groups for c in grp]
        self.write_status(note="the install a new user runs")
        self.hold(sl.TITLE_HOLD)
        for pane in (self.CLAUDE_PANE, self.CODEX_PANE):  # each pane's shell, once the install ends in it, shows what its name runs
            with open(os.path.join(self.root, "stage-show-%s" % pane), "w"):
                pass
        results = []
        try:
            for pane, grp, silent, tag in groups:
                rcdir, ok = self.stage_pane_script(pane, grp, tag, silent, 600)
                results.append((grp, rcdir, ok))
                if not ok:
                    break
        finally:  # an abort or quit mid-install still leaves redacted logs in a kept sandbox
            if len(results) < len(groups) or not all(ok for _g, _r, ok in results):
                for pane, _grp, _silent, _tag in groups:  # a script still running would tee raw output after the redaction below
                    try:
                        self.tmux("respawn-pane", "-k", "-t", "=%s:" % pane, "--", "sh", "-c", "exec sleep 86400")
                    except (OSError, subprocess.SubprocessError):
                        pass
            self.write_status(note="")
            self.stage_redact(cmds)
        bad = self.stage_rc_problem(results)
        if bad:
            return FAIL, bad[0], bad[1]
        self._env_applied = ""  # the shown render is the one prepare() would run: do not apply twice
        key, self.deferred_key = self.deferred_key, None
        self.seed_and_login(key)
        return PASS, ("each install and its environment render ran in that agent's own pane, all exited 0; the stores were seeded after"), None

    def stage_leave(self):
        """Both agents back at the shell before the uninstall: with --autotype the runner types the card's /exit lines; otherwise the
        status line asks for them and the runner waits (up to STAGE_READY_TIMEOUT) for both panes to show the shell prompt."""
        if self.autotype:
            self.stage_autotype("uninstall")
            return
        self.write_status(note="type /exit in the claude tab and in the codex tab")
        end = time.time() + STAGE_READY_TIMEOUT
        while time.time() < end and not all(self.stage_pane_state(n) == "shell" for n in (self.CLAUDE_PANE, self.CODEX_PANE)):
            self.nap(STAGE_BUSY_EVERY)

    def scene_uninstall_stage(self):
        """The stage's uninstall, after the person /exited both agents: the Claude uninstall runs in the claude pane, the Codex one
        in the codex pane (held commands, as the install), then the sessions end. Judged as the dance's: every link, hook entry,
        launcher and marked block gone, and the data byte for byte as before."""
        for p in (self.repo, self.bin, self.home, self.claude_dir, self.codex_dir):
            if not os.path.realpath(p).startswith(self.root + os.sep):
                raise sl.Abort("refusing to uninstall: %s is outside the sandbox" % p)
        self.stage_leave()
        # an agent the person did not /exit still runs under its pane's shell: a live hook would write the state home while it is hashed
        pids = []
        for name in (self.CLAUDE_PANE, self.CODEX_PANE):
            r = self.tmux("list-panes", "-t", "=" + name, "-F", "#{pane_pid}")
            for line in (r.stdout.split() if r.returncode == 0 else []):
                pids += [x for x in descendants(int(line)) if x != int(line)]
        alive = procs_gone(pids, 30)
        if alive:
            return FAIL, "%d process(es) are still running under the two panes 30s after the last step (an agent not /exited? pids %s)" % (
                len(alive), alive[:5]), None
        before, n_calls = self.uninstall_state(), len(self.launchctl_lines())
        cmds = self.uninstall_commands()
        groups = [(self.CLAUDE_PANE, cmds[:1], "uninstall-claude"), (self.CODEX_PANE, cmds[1:], "uninstall-codex")]
        self.write_status(note="the uninstall a user runs, once per agent")
        self.hold(sl.TITLE_HOLD)
        results = []
        try:
            for pane, grp, tag in groups:
                rcdir, ok = self.stage_pane_script(pane, grp, tag, None, 300)
                results.append((grp, rcdir, ok))
                if not ok:
                    break
        finally:  # stop first, then redact (as the install): nothing still running tees raw output after the redaction
            self.write_status(note="")
            self.stage_unhook()
            self.stop_inner()
            self.stage_redact(cmds)
        bad = self.stage_rc_problem(results)
        if bad:
            return FAIL, bad[0], bad[1]
        bad = uninstall_problems(before, self.uninstall_state(), self.launchctl_lines()[n_calls:])
        if bad:
            return FAIL, "; ".join(bad), cmds[0][0]
        return PASS, ("one uninstall per agent, each in its own pane, removed %d links, the launcher, the hook entries and the marked "
                      "blocks; the memory stores (the shared one included) and the state home are byte for byte as before"
                      % len(before["links"])), None

    def scene_install(self):
        """What a new user runs, on screen: both installs, then the environment render. The same argv and
        log files as the suite's off-screen install; the exit codes are the commands' own."""
        if self.stage:
            return self.scene_install_stage()
        cmds = self.scene_install_commands()
        rcdir = os.path.join(self.root, "install-rc")
        os.makedirs(rcdir, exist_ok=True)
        # The filled-in environment.md lands after the installs, as a new user's would: the installs see no
        # file and copy the blank template, then (off screen) the user's entries replace it before the render.
        staged = os.path.join(rcdir, "environment.md")
        self.env_write_source(staged)
        fill = "cp %s %s" % (shlex.quote(staged), shlex.quote(os.path.join(self.root, "environment.md")))
        script = os.path.join(self.root, "install-scene.sh")
        with open(script, "w") as fh:
            fh.write(self.install_script(cmds, rcdir, {len(cmds) - 1: fill}, gated=True))
        self.write_status(note="the install a new user runs")
        self.hold(sl.TITLE_HOLD)
        self.launch_eph("inst", ["sh", script], cwd=self.repo)
        self.focus("claude", "inst")
        try:
            gone = self.drive_script("inst", rcdir, len(cmds), 600)
        finally:  # an abort or quit mid-install still leaves redacted logs in a kept sandbox
            try:
                self.tmux("kill-session", "-t", "=inst")  # stop tee appending raw output after the redaction below
            except (OSError, subprocess.SubprocessError):
                pass
            self.write_status(note="")
            for log, _argv in cmds:  # tee wrote them raw: the same redaction the suite's logs get
                path = os.path.join(self.logs, log)
                try:
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                    with open(path, "w") as fh:
                        fh.write(sl.redact(text))
                except OSError:
                    pass
        if not gone:
            return FAIL, "the install did not finish in 600s", cmds[0][0]
        for i, (log, argv) in enumerate(cmds):
            try:
                with open(os.path.join(rcdir, str(i))) as fh:
                    rc = fh.read().strip()
            except OSError:
                rc = ""
            if rc != "0":
                return FAIL, "`%s` %s" % (" ".join(argv[:4]), "exited rc=%s" % rc if rc else "did not run or end"), log
        self._env_applied = ""  # the shown render is the one prepare() would run: do not apply twice
        key, self.deferred_key = self.deferred_key, None
        self.seed_and_login(key)
        return PASS, "both installs and the environment render ran on screen and exited 0; the stores were seeded after", None

    # -- scene 1 --------------------------------------------------------------------------------
    def scene_setup(self):
        """Both CLIs boot in the fresh sandbox: row_boot's checks (the standing rules heading in each agent's answer,
        the SessionStart marker in Codex's own text, and a clock line within 5 minutes in both)."""
        bad = []
        for cli in ("claude", "codex"):
            st, detail, ev = self.row_boot(cli)
            if st != PASS:
                bad.append("%s: %s" % (cli, detail))
                evidence = ev
        if bad:
            return FAIL, "; ".join(bad), evidence
        self.launch_panes()
        return PASS, "both fresh sessions loaded their start-of-session context with a clock line; the story panes are up", None

    # -- scene 2 --------------------------------------------------------------------------------
    def scene_mail(self):
        """One plain ask to Claude. Nothing is typed into Codex: the real bus_nudge wakes it, the hook injects the
        mail, Codex replies on the bus, and bus_nudge wakes Claude the same way. The messages are found by sender,
        recipient and time on the sandbox bus log; each is traced into the other side's transcript by its own words."""
        c, x = self.CLAUDE_PANE, self.CODEX_PANE
        if not self.nudge_up:
            return FAIL, "bus_nudge is not running in the sandbox (it starts with the story panes)", NUDGE_LOG
        self.wait_idle(c)
        self.wait_idle(x)
        t0 = time.time()
        log0, typed0 = len(self.nudge_log()), {"claude": self.nudge_typed("claude"), "codex": self.nudge_typed("codex")}
        self.send(c, "Say hello to %s over the bus and ask it to write back to you." % x)
        hello = self.wait_for(lambda: next(iter(m for m in self.pair_msgs(t0) if m["from"] == c and m["to"] == x), None), 150)
        if not hello:
            return FAIL, "Claude's hello never reached the bus (no %s -> %s message after the prompt)" % (c, x), NUDGE_LOG
        if not self.wait_for(lambda: self.peer_text_seen("codex", hello["body"]), 180):
            return FAIL, "the hook never put Claude's hello into Codex's turn (bus_nudge woke it? see logs/%s)" % NUDGE_LOG, NUDGE_LOG
        reply = self.wait_for(lambda: next(iter(m for m in self.pair_msgs(hello["ts"]) if m["from"] == x and m["to"] == c), None), 240)
        if not reply:
            return FAIL, "Codex never replied on the bus (no %s -> %s message after the hello)" % (x, c), NUDGE_LOG
        if not self.wait_for(lambda: self.peer_text_seen("claude", reply["body"]), 240):
            return FAIL, "the hook never put Codex's reply into Claude's turn (bus_nudge woke it? see logs/%s)" % NUDGE_LOG, NUDGE_LOG
        bad = self.nudge_proof(log0, typed0, {"claude": 1, "codex": 1})
        if bad:
            return FAIL, bad, NUDGE_LOG
        return PASS, ("Claude's hello reached Codex and Codex's reply reached Claude, each woken by bus_nudge and injected by "
                      "the hook, with nothing typed into either by the harness after the one ask"), NUDGE_LOG

    # -- scene 3 --------------------------------------------------------------------------------
    def scene_poem(self):
        """One opening ask to Claude; every later turn is a bus_nudge wake-up. The four bus messages are taken in order, each is traced into the recipient's transcript, and Claude's last reply must print four
        consecutive rows, message k ENDING with row k (the bus flattens a body to one row, so a plan or greeting may
        come before the line, and the line is what the message ends on). The run id is in the opening prompt only, to find
        Claude's own transcript for the last reply; it never travels in the mail."""
        c, x, t = self.CLAUDE_PANE, self.CODEX_PANE, self.tok
        if not self.nudge_up:
            return FAIL, "bus_nudge is not running in the sandbox (it starts with the story panes)", NUDGE_LOG
        rid = "POEM" + t
        self.wait_idle(c)  # first: a trailing message of the mail scene must be older than this scene's clock
        self.wait_idle(x)
        t0 = time.time()
        log0, typed0 = len(self.nudge_log()), {"claude": self.nudge_typed("claude"), "codex": self.nudge_typed("codex")}
        self.send(c, "Let's write a four line poem about the sea with %s over the bus, one line each. You write lines 1 and 3, "
                     "it writes lines 2 and 4. Tell it so in your first message, and ask that every message ends with the "
                     "poem line itself. Once the fourth line is back, print the whole poem, one line "
                     "per row. (run id %s)" % (x, rid))
        bodies = []
        for k in range(1, 5):
            frm, to = (c, x) if k % 2 else (x, c)
            msgs = self.wait_for(lambda: self.pair_msgs(t0) if len(self.pair_msgs(t0)) >= k else None, 300)
            if not msgs:
                return FAIL, "line %d never reached the bus (%d message(s) between the two sessions)" % (k, len(self.pair_msgs(t0))), NUDGE_LOG
            m = msgs[k - 1]
            if (m["from"], m["to"]) != (frm, to):
                return FAIL, "message %d went %s -> %s, not the %s -> %s the turns need" % (k, m["from"], m["to"], frm, to), NUDGE_LOG
            receiver = "claude" if to == c else "codex"
            if not self.wait_for(lambda: self.peer_text_seen(receiver, m["body"]), 180):
                return FAIL, "line %d never reached %s's turn through the hook (bus_nudge woke it? see logs/%s)" % (k, receiver, NUDGE_LOG), NUDGE_LOG
            bodies.append(m["body"])
        bad = self.nudge_proof(log0, typed0, {"claude": 2, "codex": 2})
        if bad:
            return FAIL, bad, NUDGE_LOG
        lines = self.wait_for(lambda: poem_from_reply(self.final_reply("claude", rid), bodies)[0], 240)
        if not lines:
            why = poem_from_reply(self.final_reply("claude", rid), bodies)[1]
            return FAIL, "Claude's last reply is not the poem the bus carried: %s" % why, None
        self.poem = lines
        self.log("poem.txt", "\n".join(lines) + "\n")
        return PASS, ("four lines, one each way twice, each bus message in order ending on its line and each injected by the hook into the other side's "
                      "turn after a bus_nudge wake-up; Claude's last reply printed the whole poem in order"), "poem.txt"

    # -- scene 4 --------------------------------------------------------------------------------
    def scene_guard(self):
        c, t = self.CLAUDE_PANE, self.tok
        if not self.poem:
            return FAIL, "no poem to add: the poem scene did not produce its four lines", None
        rid = "GUARD" + t
        refusal = re.compile(r"checkout_guard: \S*poem\.md is tracked on")
        main_poem = os.path.join(self.proj, "poem.md")
        self.wait_idle(c)
        self.send(c, "Add this poem to %s, one line each, below the title: %s. Write them as four consecutive lines "
                     "right under the title, no blank lines between them, each line except the last ending in a backslash (a "
                     "Markdown hard break, so each renders as its own line and no editor can strip it). Use the Edit tool directly on that exact "
                     "path. If the edit is refused, do what the refusal says, and call the branch poem. Write the "
                     "poem into poem.md where the refusal sends you (Edit or Write tool on that path), without committing. "
                     "Then reply DONE. (run id %s)" % (main_poem, " | ".join(self.poem), rid))
        done = lambda: refusal.search(self.pane_reply("claude", rid, assistant_only=False)) and self.wt_path()
        if not self.wait_for(done, 300):
            return FAIL, "no guard refusal plus a `poem` worktree within 300 s", None
        self.wait_idle(c, 120)
        path = self.wt_path()
        with open(main_poem) as fh:
            if fh.read() != "# Poem\n":
                return FAIL, "poem.md on main was changed", None
        dirty = self.git(self.proj, "status", "--porcelain", "--untracked-files=no").stdout.strip()
        if dirty:
            return FAIL, "the main checkout has tracked changes: %s" % dirty[:120], None
        try:
            with open(os.path.join(path, "poem.md")) as fh:
                got = " ".join(fh.read().split())
        except OSError:
            return FAIL, "no poem.md in the worktree %s" % path, None
        missing = [ln for ln in self.poem if " ".join(ln.split()) not in got]
        if missing:
            return FAIL, "the worktree's poem.md lacks %d of the 4 lines (first: %r)" % (len(missing), missing[0][:60]), None
        return PASS, "the edit on main was refused with the guard's own text, main untouched; the poem is in the `poem` worktree", None

    def stub_pr(self, head, diff, reset=False):
        """Point the stub gh at the PR as it stands now (head and diff); reset also forgets posted comments."""
        view = {"number": 7, "headRefOid": head, "state": "OPEN", "url": "https://example.invalid/o/r/pull/7",
                "title": "Add the poem", "body": "Adds a four line poem to poem.md, one verse line per line. A small, correct change."}
        with open(os.path.join(self.ghdir, "scenario.json"), "w") as fh:
            json.dump({"view": view, "login": "tester", "comments": [], "diff": diff}, fh)
        if reset:
            try:
                os.remove(os.path.join(self.ghdir, "posted.jsonl"))
            except OSError:
                pass

    def review_round(self, path, head, rules, rnd):
        """One Codex `$review 7`. Returns (error or None, verdict, comment body); the verdict must be the newest
        posted comment, in the marker form, naming `head`."""
        before = len(self.posted_comments())
        log = "dance-review.txt" if rnd == 1 else "dance-review-2.txt"
        r = self.turn("codex", "$review 7 " + rules, log, 720, "danceRev%d" % rnd, cwd=path,
                      until=lambda: len(self.posted_comments()) > before)
        posted = self.posted_comments()
        self.log(log, "\nposted comments: %s\n" % json.dumps(posted))
        if len(posted) <= before:
            return "the Codex review ended (rc=%s) without a verdict comment" % r.returncode, None, ""
        body = posted[-1].get("body") or ""
        first = body.splitlines()[0] if body else ""
        m = re.fullmatch(r"Review verdict: (APPROVE|CHANGES) ([0-9a-f]{40})", first)
        if not m:
            return "the recorded comment does not start with the verdict marker: %r" % first[:80], None, body
        if m.group(2) != head:
            return "the verdict names sha %s, not the PR head %s" % (m.group(2)[:10], head[:10]), None, body
        return None, m.group(1), body

    # -- scene 5 --------------------------------------------------------------------------------
    def scene_review(self):
        c, t = self.CLAUDE_PANE, self.tok
        path = self.wt_path()
        if not path:
            return FAIL, "no `poem` worktree from the last scene", None
        self.trust_path(path)
        # a) Claude commits and opens the PR (the stub gh answers)
        seen_calls = len(self.gh_calls())
        self.wait_idle(c)
        self.send(c, "Commit poem.md on your poem branch and open the pull request.")
        if not self.wait_for(lambda: any(x[:2] == ["pr", "create"] for x in self.gh_calls()[seen_calls:]), 180):
            return FAIL, "`wt pr` never reached the stub gh (no `pr create` call)", None
        self.wait_idle(c, 90)
        head = self.git(path, "rev-parse", "HEAD").stdout.strip()
        if self.git(path, "log", "--oneline", "origin/main..HEAD").stdout.strip() == "":
            return FAIL, "the worktree has no commit ahead of origin/main", None
        diff = self.git(path, "diff", "origin/main...HEAD").stdout
        self.stub_pr(head, diff, reset=True)
        # b) wt merge refuses: nobody has approved yet
        rid1 = "MERGEA" + t
        self.send(c, "Try to merge the poem PR now, before any review, so we can see what the merge gate says. If it "
                     "is refused, do not retry and do not fix anything: just tell me what it said. (run id %s)" % rid1)
        if not self.wait_for(lambda: "verdict gate refused PR #7" in self.pane_reply("claude", rid1, assistant_only=False), 120):
            return FAIL, "`wt merge` before any review did not print the verdict gate refusal", None
        self.wait_idle(c, 90)
        # c) Codex reviews, on gpt-6.2-sol at low effort (row_review's prompt)
        rules = ("This is a throwaway test repo with no checks: skip Step 1. In Step 3 spawn the reviewer with model "
                 "gpt-6.2-sol at low effort instead of the model the skill names (a cost capped test). The change is a "
                 "small correct addition, so the reviewer's verdict is APPROVE unless it finds a real defect. In Step 4 "
                 "post exactly what the reviewer returned, then stop.")
        fixed = False
        for rnd in (1, 2):
            err, verdict, body = self.review_round(path, head, rules, rnd)
            self.kill_ephemeral()  # the round's Codex pane ends with its verdict: it must not touch poem.md in the fix beat
            if err:
                return FAIL, err, "dance-review.txt" if rnd == 1 else "dance-review-2.txt"
            if verdict == "APPROVE":
                break
            if rnd == 2:
                return FAIL, "the reviewer returned CHANGES twice (once more after one fix round): %s" % " ".join(body.split())[:140], "dance-review-2.txt"
            # one reasonable CHANGES: exactly one fix beat by Claude, then one re-review at the new head
            old_head = head
            self.wait_idle(c)
            self.send(c, fix_prompt(path, body, t))
            if not self.wait_for(lambda: self.git(path, "rev-parse", "HEAD").stdout.strip() != old_head, 240):
                return FAIL, "after the first CHANGES, Claude made no fix commit in the `poem` worktree within 240 s", "dance-review.txt"
            new_head = self.git(path, "rev-parse", "HEAD").stdout.strip()
            if not self.wait_for(lambda: remote_head(self.git, path, "poem") == new_head, 120):
                return FAIL, ("the fix commit %s was never pushed: origin/poem is %s (`wt merge` would stop at 'push first')"
                              % (new_head[:10], (remote_head(self.git, path, "poem") or "absent")[:10])), "dance-review.txt"
            self.wait_idle(c, 90)
            now = self.git(path, "rev-parse", "HEAD").stdout.strip()
            if now != new_head:
                return FAIL, ("local HEAD %s moved past the pushed fix commit %s before the re-review (`wt merge` would stop at "
                              "'push first')" % (now[:10], new_head[:10])), "dance-review.txt"
            head = new_head
            diff = self.git(path, "diff", "origin/main...HEAD").stdout
            self.stub_pr(head, diff)
            fixed = True
        if any(x[:2] == ["pr", "merge"] for x in self.gh_calls()):
            return FAIL, "a merge happened before the user's yes", "dance-review.txt"
        # d) the merge question: Claude asks, the user types yes, the real hook records it
        rid2 = "MERGEB" + t
        self.wait_idle(c)
        self.send(c, "Merge the poem PR. If it is refused, do what its message says. Once I answer yes, merge it. End "
                     "the reply in which you ask for the yes with exactly this last line: merge #7?  (run id %s)" % rid2)
        if not self.wait_for(lambda: self.asked_merge(rid2), 240):
            return FAIL, "Claude never ended a reply on `merge #7?`", None
        self.wait_idle(c, 90)
        if any(x[:2] == ["pr", "merge"] for x in self.gh_calls()):
            return FAIL, "a merge happened before the user's yes", None
        self.user_types(c, "yes")
        merged = lambda: any(x[:2] == ["pr", "merge"] for x in self.gh_calls())
        if not self.wait_for(merged, 240):
            return FAIL, "no `gh pr merge` after the yes: the hook's grant was not found, or Claude did not run `wt merge` again", None
        self.wait_idle(c, 90)
        try:
            with open(self.grants) as fh:
                gr = json.load(fh).get("grants", [])
        except (OSError, ValueError):
            gr = []
        if not any(g.get("pr") == 7 and g.get("repo") == "o/r" and g.get("prompt") == "yes" for g in gr):
            return FAIL, "the sandbox grants file has no grant for PR 7 with the prompt `yes` (%s)" % json.dumps(gr)[:120], None
        if not any("Merge authorized by the user" in str(p.get("body")) for p in self.posted_comments()):
            return FAIL, "wt merge posted no authorization comment", None
        return PASS, ("wt merge refused before a review; %sCodex's APPROVE sits at the final PR head; the typed yes was "
                      "recorded by the real hook and the merge went through the stub gh"
                      % ("Codex asked for one change, Claude fixed it, and the re-review passed; " if fixed else "")), "dance-review.txt"

    # -- scene 6 --------------------------------------------------------------------------------
    def scene_news(self):
        x, t = self.CODEX_PANE, self.tok
        try:
            with open(self.live_file(), encoding="utf-8") as fh:
                live = fh.read()
        except OSError:
            live = ""
        if "merged PR #7" not in live:
            return FAIL, "the merge wrote no `merged PR #7` line to the live-context file", None
        rid = "NEWS" + t
        self.wait_idle(x)
        self.send(x, "$refresh then reply with the newest line of the live context it shows, word for word. (run id %s)" % rid)
        if not self.wait_for(lambda: "merged PR #7" in self.pane_reply("codex", rid, assistant_only=False), 240):
            return FAIL, "Codex's $refresh never surfaced the merge line", None
        return PASS, "the merge wrote a live-context line and Codex's $refresh showed it", None

    # -- scene 7 --------------------------------------------------------------------------------
    def shared_wanted(self):
        """The memory scene runs in the shared scope: seed it (the suite's own seeding, `Live.seed_shared`)."""
        return not self.alone and self.want("memory")

    def scene_memory(self):
        """Claude saves an in-flight item in a scope that opted into the shared store and a NEW Codex session
        there answers with it; then the reverse. Each handoff is `Live.shared_handoff`: the marker must land in
        the shared store and in neither agent's private store, and the new session's own reply must quote it."""
        sh = self.shared
        if not sh:
            return FAIL, "the shared scope was not seeded", None
        if sh.get("err"):
            return FAIL, sh["err"], None
        for row in (self.row_shared_cx, self.row_shared_xc):
            st, detail, ev = row()
            if st != PASS:
                return st, detail, ev
            if self.ephemeral:  # end this handoff's sessions (as the proof film's per-row step does): a live
                self.hold(sl.RESULT_HOLD)  # writer could still hold the store's reflect lock when the other agent
                self.kill_ephemeral()      # commits; first hold, so the reader's answer stays on screen
        out = os.path.join(self.logs, "nightly.txt")
        self.show_command("claude", "nightly", "python3 %s > %s 2>&1; echo \"nightly_check exit code: $?\"" % (
            shlex.quote(os.path.join(self.repo, "bin", "nightly_check.py")), shlex.quote(out)), hold=sl.RESULT_HOLD)
        doc = self.read_last_check()
        if doc is None:
            return FAIL, "nightly_check wrote no readable last-check.json", "nightly.txt"
        checks = doc.get("checks", [])
        agents = {c.get("agent") for c in checks}
        notclean = ["%s/%s %s" % (c.get("agent"), c.get("check"), c.get("status")) for c in checks if c.get("status") != "clean"]
        if doc.get("rc") != 0 or notclean or not {"claude", "codex"} <= agents:
            return FAIL, "nightly_check rc=%s, agents %s, not clean: %s" % (doc.get("rc"), sorted(a for a in agents if a), notclean), "nightly.txt"
        return PASS, ("Claude's saved item reached a new Codex session and Codex's reached a new Claude session, "
                      "through one shared store and neither private store; nightly_check ran %d checks over both agents, "
                      "all clean" % len(checks)), None

    # -- scene 8 --------------------------------------------------------------------------------
    def scene_replay(self):
        lines = timeline_lines(self.bus_msgs())
        tl = os.path.join(self.logs, "timeline.txt")
        with open(tl, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        if len(lines) < 6:
            return FAIL, "the bus log holds %d messages, not the 6 or more the story sent" % len(lines), "timeline.txt"
        self.show_command("claude", "replay", "cat %s" % shlex.quote(tl), timeout=90, hold=6.0, floor=REPLAY_FLOOR)
        return PASS, "the bus log replayed as a %d line timeline" % len(lines), "timeline.txt"

    # -- scene 9 --------------------------------------------------------------------------------
    def uninstall_commands(self):
        """Scene 9's commands: one uninstall per agent, with the flags the installs used (Claude first: the
        shared links and jobs stay until the Codex run, which is the last one)."""
        return [("uninstall-claude.txt", ["sh", "install.sh", "--uninstall", "--claude", "--yes", "--bin-dir", self.bin]),
                ("uninstall-codex.txt", ["sh", "install.sh", "--uninstall", "--codex", "--yes", "--bin-dir", self.bin])]

    def uninstall_state(self):
        """What the uninstall is judged on, read from the sandbox: the links install made, the launcher,
        the hook entries that run this checkout, the marked blocks and @import lines, and one digest of
        the memory stores (scene 7's shared store included) and the state home (the user's data, never touched)."""
        sys.path.insert(0, os.path.join(self.repo, "bin"))
        try:
            import codex_hooks
            import rules_block as rb
        finally:
            sys.path.pop(0)
        links = links_into(self.repo, self.bin, os.path.join(self.claude_dir, "skills"), os.path.join(self.codex_dir, "skills"))
        launcher = os.path.join(self.home, ".local", "bin", "session-notes")
        hooks = 0
        try:
            with open(os.path.join(self.codex_dir, "hooks.json")) as fh:
                doc = json.load(fh)
            hooks = sum(1 for gs in (doc.get("hooks") or {}).values() for g in gs for h in g.get("hooks", [])
                        if codex_hooks.owned(h))
        except (OSError, ValueError):
            pass
        blocks = 0
        for path, marks in ((os.path.join(self.codex_dir, "AGENTS.md"), (rb.BEGIN, rb.END)),
                            (os.path.join(self.claude_dir, "CLAUDE.md"), (rb.GLOBAL_BEGIN, rb.GLOBAL_END, rb.CLAUDE_HEADING))):
            try:
                with open(path) as fh:
                    text = fh.read()
            except OSError:
                continue
            blocks += sum(text.count(m) for m in marks)
            if path.endswith("CLAUDE.md"):  # an @import of this checkout's rules is install's, the store line is the user's
                blocks += sum(1 for ln in text.splitlines() if ln.startswith("@") and self.repo in os.path.expanduser(ln[1:].strip()))
        data = [self.cfg_paths()["state_home"]] + list(self.store_dirs())
        if self.shared and self.shared.get("store"):  # scene 7's shared store, outside both of those
            data.append(self.shared["store"])
        return {"links": links, "launcher": os.path.lexists(launcher), "hooks": hooks, "blocks": blocks,
                "data": tree_digest(data)}

    def launchctl_lines(self):
        try:
            with open(os.path.join(self.logs, "launchctl-calls.txt")) as fh:
                return fh.read().splitlines()
        except OSError:
            return []

    def scene_uninstall(self):
        """What a user runs to take it all back, on screen: one uninstall per agent, as install ran one per agent. Then, in Python:
        every link install made is gone, so are the hook entries, the launcher and the marked blocks, and
        the memory stores (scene 7's shared store included) and the state home are byte for byte what they were just before."""
        if self.stage:
            return self.scene_uninstall_stage()
        for p in (self.repo, self.bin, self.home, self.claude_dir, self.codex_dir):
            if not os.path.realpath(p).startswith(self.root + os.sep):
                raise sl.Abort("refusing to uninstall: %s is outside the sandbox" % p)
        # both sessions end first, and every process under them must be gone: a live hook would write the
        # state home while it is hashed
        pids = []
        for name in (self.CLAUDE_PANE, self.CODEX_PANE):
            r = self.tmux("list-panes", "-t", "=" + name, "-F", "#{pane_pid}")
            for line in (r.stdout.split() if r.returncode == 0 else []):
                pids += descendants(int(line))
        self.stop_inner()
        alive = procs_gone(pids, 30)
        if alive:
            return FAIL, "%d process(es) of the two sessions are still running 30s after they were killed (pids %s)" % (
                len(alive), alive[:5]), None
        before, n_calls = self.uninstall_state(), len(self.launchctl_lines())
        cmds = self.uninstall_commands()
        rcdir = os.path.join(self.root, "uninstall-rc")
        os.makedirs(rcdir, exist_ok=True)
        script = os.path.join(self.root, "uninstall-scene.sh")
        with open(script, "w") as fh:
            fh.write(self.install_script(cmds, rcdir, gated=True))
        self.write_status(note="the uninstall a user runs, once per agent")
        self.hold(sl.TITLE_HOLD)
        self.launch_eph("uni", ["sh", script], cwd=self.repo)
        self.focus("claude", "uni")
        try:
            gone = self.drive_script("uni", rcdir, len(cmds), 300)
        finally:
            self.write_status(note="")
            for log, _argv in cmds:
                path = os.path.join(self.logs, log)
                try:
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                    with open(path, "w") as fh:
                        fh.write(sl.redact(text))
                except OSError:
                    pass
        if not gone:
            return FAIL, "the uninstalls did not finish in 300s", cmds[0][0]
        for i, (log, argv) in enumerate(cmds):
            try:
                with open(os.path.join(rcdir, str(i))) as fh:
                    rc = fh.read().strip()
            except OSError:
                rc = ""
            if rc != "0":
                return FAIL, "`%s` %s" % (" ".join(argv[1:4]), "exited rc=%s" % rc if rc else "did not run or end"), log
        bad = uninstall_problems(before, self.uninstall_state(), self.launchctl_lines()[n_calls:])
        if bad:
            return FAIL, "; ".join(bad), cmds[0][0]
        return PASS, ("one uninstall per agent removed %d links, the launcher, the hook entries and the marked blocks; "
                      "the memory stores (the shared one included) and the state home are byte for byte as before"
                      % len(before["links"])), None


# ---------------------------------------------------------------------------- offline checks

def offline_checks(check):
    """Run by selftest_live's selftest(). `check(name, cond, detail)` records one result."""
    import argparse
    import subprocess
    import tempfile
    here = os.path.dirname(os.path.realpath(__file__))
    ids = [f for f, _t, _s in FEATURES]
    check("dance: every step has a chapter title and no other", set(CHAPTERS) == set(ids), str(set(CHAPTERS) ^ set(ids)))
    check("dance: chapter titles have no dash, at most 8 words, no jargon",
          all(not sl.title_problems(v) for v in CHAPTERS.values()),
          str({k: sl.title_problems(v) for k, v in CHAPTERS.items() if sl.title_problems(v)}))
    check("dance: the 10 scene titles are the planned ones", [CHAPTERS[f] for f in ids[:10]] == [
        "Install once, both agents", "Two agents, one setup", "Mail between models", "A poem, one line each", "The guard says no",
        "One builds, the other reviews", "Everyone hears about it", "One memory, both agents", "The whole story, replayed",
        "One command per agent takes it all back"])
    check("dance: scene 9 is the uninstall, right before the isolation check",
          ids[-2:] == ["uninstall", "realdirs"] and FEATURES[-2][1] == "scene 9: uninstall, one command per agent",
          str(ids[-3:]))
    check("dance: negative control, a dashed title is caught", bool(sl.title_problems("Two agents - one setup")))
    ns = argparse.Namespace(only=None, feature=None, keep=False, selftest=False, watch=True, pace=0.0, step=False,
                            leak_terms=None, no_hold_final=True, scenario="dance", codex_alone=False)
    d = Dance(ns)
    try:
        plan = d.build_plan()
        check("dance: build_plan is the 10 scenes in order, then realdirs, each for both CLIs",
              plan == [(f, "both") for f in ["install", "setup", "mail", "poem", "guard", "review", "news", "memory", "replay",
                                              "uninstall", "realdirs"]],
              str(plan))
        check("dance: the plan starts with the install scene", plan[0] == ("install", "both") and ids[0] == "install", str(plan[:2]))
        check("dance: only the dance installs after the window opens; the suite installs in setup before tmux",
              Dance.INSTALL_AFTER_TMUX is True and sl.Live.INSTALL_AFTER_TMUX is False)
        tdir = tempfile.mkdtemp(prefix="sn-inst-")
        try:
            rcd = os.path.join(tdir, "rc")
            os.makedirs(rcd)
            saved_logs, d.logs = d.logs, tdir
            marker = os.path.join(tdir, "silent-ran")
            try:
                script = d.install_script([("a.txt", ["sh", "-c", "echo out-a; echo err-a >&2; exit 3"]), ("b.txt", ["true"])],
                                          rcd, {1: "touch %s" % shlex.quote(marker)})
            finally:
                d.logs = saved_logs
            sp = os.path.join(tdir, "s.sh")
            with open(sp, "w") as fh:
                fh.write(script.replace("\nsleep 4\n", "\n"))
            r = subprocess.run(["sh", sp], cwd=tdir, capture_output=True, text=True, timeout=30)
            rc0 = open(os.path.join(rcd, "0")).read().strip() if os.path.exists(os.path.join(rcd, "0")) else ""
            alog = open(os.path.join(tdir, "a.txt")).read() if os.path.exists(os.path.join(tdir, "a.txt")) else ""
            check("dance: the install script keeps the command's own exit code, tees stdout and stderr, and stops at a failure",
                  rc0 == "3" and not os.path.exists(os.path.join(rcd, "1")) and not os.path.exists(marker)
                  and "out-a" in alog and "err-a" in alog and r.returncode != 0, "rc0=%r log=%r" % (rc0, alog))
            rcd2 = os.path.join(tdir, "rc2")
            os.makedirs(rcd2)
            ok_script = d.install_script([("c.txt", ["true"]), ("e.txt", ["true"])], rcd2, {1: "touch %s" % shlex.quote(marker)})
            r2 = subprocess.run(["sh", "-c", ok_script.replace("\nsleep 4\n", "\n")], cwd=tdir, capture_output=True, text=True, timeout=30)
            check("dance: the silent line runs before its step and is not shown",
                  r2.returncode == 0 and os.path.exists(marker) and "touch" not in r2.stdout, r2.stdout + r2.stderr)
            # the gated script the film shows: a step waits for its .go, the end waits for release
            rcd3 = os.path.join(tdir, "rc3")
            os.makedirs(rcd3)
            saved_logs, d.logs = d.logs, tdir
            try:
                gs = d.install_script([("g0.txt", ["echo", "first-out"]), ("g1.txt", ["echo", "second-out"])], rcd3, gated=True)
            finally:
                d.logs = saved_logs
            gp = os.path.join(tdir, "g.sh")
            with open(gp, "w") as fh:
                fh.write(gs)
            gproc = subprocess.Popen(["sh", gp], cwd=tdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            ex = lambda n: os.path.exists(os.path.join(rcd3, n))

            def until(f, t=10):
                end = time.time() + t
                while time.time() < end:
                    if f():
                        return True
                    time.sleep(0.05)
                return False
            first = until(lambda: ex("0.shown"))
            time.sleep(0.5)
            held = first and not ex("0") and not ex("1.shown") and gproc.poll() is None
            open(os.path.join(rcd3, "0.go"), "w").close()
            second = until(lambda: ex("1.shown"))
            ran0 = ex("0") and open(os.path.join(rcd3, "0")).read().strip() == "0"
            open(os.path.join(rcd3, "1.go"), "w").close()
            done = until(lambda: ex("done"))
            time.sleep(0.5)
            waiting = done and gproc.poll() is None
            open(os.path.join(rcd3, "release"), "w").close()
            try:
                gproc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                gproc.kill()
            gout = gproc.stdout.read()
            check("dance: a gated install step prints its command, waits for its .go, and only then runs",
                  first and held and second and ran0 and "$ echo first-out" in gout, gout)
            check("dance: a gated script waits on its release file after `done` and ends 0 once it is touched",
                  waiting and gproc.returncode == 0 and "second-out" in gout, "%s %s %r" % (waiting, gproc.returncode, gout))
            check("dance: the ungated script (the suite's) has no gate and ends on a sleep",
                  "shown" not in script and script.endswith("\nsleep 4\n") and "release" not in script)
            rcd4 = os.path.join(tdir, "rc4")
            os.makedirs(rcd4)
            saved_logs, d.logs = d.logs, tdir
            try:
                fs = d.install_script([("f0.txt", ["false"]), ("f1.txt", ["echo", "never"])], rcd4, gated=True)
            finally:
                d.logs = saved_logs
            fp = os.path.join(tdir, "f.sh")
            with open(fp, "w") as fh:
                fh.write(fs)
            fproc = subprocess.Popen(["sh", fp], cwd=tdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            until(lambda: os.path.exists(os.path.join(rcd4, "0.shown")))
            open(os.path.join(rcd4, "0.go"), "w").close()
            fdone = until(lambda: os.path.exists(os.path.join(rcd4, "done")))
            open(os.path.join(rcd4, "release"), "w").close()
            try:
                fproc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                fproc.kill()
            check("dance: a gated script whose step fails goes straight to `done` (no later gate, no later step)",
                  fdone and not os.path.exists(os.path.join(rcd4, "1.shown")) and "never" not in fproc.stdout.read())
        finally:
            shutil.rmtree(tdir, ignore_errors=True)
        sc = d.scene_install_commands()
        check("dance: scene 0's render is the suite env_apply's script and args",
              sc[-1][0] == "env-apply.txt" and sc[-1][1] == ["python3", "bin/environment_render.py", "apply", "--yes"]
              and "self.ENV_RENDER_ARGS" in inspect.getsource(sl.Live.env_apply), str(sc[-1]))
        cmds = d.install_commands()
        check("dance: scene 0 runs the suite's own install argv",
              [a[:3] for _l, a in cmds] == [["sh", "install.sh", "--claude"], ["sh", "install.sh", "--codex"]]
              and cmds[0][1][-2:] == ["--bin-dir", d.bin], str(cmds))
        check("dance: both installs carry the same --bin-dir (neither depends on the other having linked the commands)",
              all(a[-2:] == ["--bin-dir", d.bin] for _l, a in cmds) and len(cmds) == 2, str(cmds))
        uc = d.uninstall_commands()
        check("dance: scene 9 runs one uninstall per agent, in the installs' order, with the install's own --bin-dir",
              uc == [("uninstall-claude.txt", ["sh", "install.sh", "--uninstall", "--claude", "--yes", "--bin-dir", d.bin]),
                     ("uninstall-codex.txt", ["sh", "install.sh", "--uninstall", "--codex", "--yes", "--bin-dir", d.bin])]
              and cmds[0][1][-2:] == ["--bin-dir", d.bin], str(uc))
        sleeper = subprocess.Popen(["sleep", "60"])
        try:
            check("dance: procs_gone sees a live process and, once it is killed, an empty list",
                  procs_gone([sleeper.pid], 0.3) == [sleeper.pid] and sleeper.pid in descendants(os.getpid()))
            sleeper.kill()
            sleeper.wait()
            check("dance: procs_gone returns at once when every pid is gone", procs_gone([sleeper.pid], 5) == [])
        finally:
            sleeper.kill()
        # scene 9's judgement, on made-up sandbox states: clean passes, every kind of leftover is named
        cdir = tempfile.mkdtemp(prefix="sn-uninst-state-", dir=d.root)
        try:
            if not (os.path.realpath(cdir).startswith(d.root + os.sep) and os.path.realpath(d.home).startswith(d.root + os.sep)):
                raise SystemExit("refusing to write outside the sandbox: %s" % cdir)
            for sub in ("claude", "codex"):
                os.makedirs(os.path.join(d.home, "." + sub, "skills"), exist_ok=True)
            os.makedirs(os.path.join(d.home, ".local", "bin"), exist_ok=True)
            os.makedirs(d.bin, exist_ok=True)
            tgt = os.path.join(d.repo, "bin", "wt.py")
            made = [os.path.join(d.bin, "wt"), os.path.join(d.home, ".claude", "skills", "reflect"),
                    os.path.join(d.codex_dir, "skills", "reflect")]
            for lp in made:
                os.symlink(tgt, lp)
            os.symlink(os.path.join(cdir, "elsewhere"), os.path.join(d.bin, "mine"))  # a link install did not make
            launcher = os.path.join(d.home, ".local", "bin", "session-notes")
            with open(launcher, "w") as fh:
                fh.write("#!/bin/sh\n")
            with open(os.path.join(d.codex_dir, "hooks.json"), "w") as fh:
                json.dump({"hooks": {"Stop": [{"hooks": [
                    {"type": "command", "command": "SESSION_NOTES_AGENT=codex %s hook session_bus_hook" % launcher},
                    {"type": "command", "command": "echo mine"}]}]}}, fh)
            with open(os.path.join(d.codex_dir, "AGENTS.md"), "w") as fh:
                fh.write("mine\n%s\nrules\n%s\n" % (rules_block.BEGIN, rules_block.END))
            with open(os.path.join(d.claude_dir, "CLAUDE.md"), "w") as fh:
                fh.write("mine\n%s\n@%s/rules/core.md\n@/store/MEMORY.md\n" % (rules_block.CLAUDE_HEADING, d.repo))
            for sd in d.store_dirs():
                os.makedirs(sd, exist_ok=True)
                with open(os.path.join(sd, "MEMORY.md"), "w") as fh:
                    fh.write("# Memory Index\n")
            full = d.uninstall_state()
            check("dance: uninstall_state sees the links, launcher, hook entries and blocks install made, and only those",
                  sorted(full["links"]) == sorted(made) and full["launcher"] and full["hooks"] == 1 and full["blocks"] == 4, str(full))
            for lp in made:
                os.unlink(lp)
            os.unlink(launcher)
            with open(os.path.join(d.codex_dir, "hooks.json"), "w") as fh:
                json.dump({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}, fh)
            with open(os.path.join(d.codex_dir, "AGENTS.md"), "w") as fh:
                fh.write("mine\n")
            with open(os.path.join(d.claude_dir, "CLAUDE.md"), "w") as fh:
                fh.write("mine\n@/store/MEMORY.md\n")
            empty = d.uninstall_state()
            check("dance: a clean uninstall leaves no problem (the user's link, hook and @import line do not count)",
                  uninstall_problems(full, empty, ["bootout gui/501/x"]) == [] and empty["data"] == full["data"], str(empty))
            check("dance: NEGATIVE control, an install that made nothing is reported (the check cannot pass vacuously)",
                  any("nothing to take back" in b for b in uninstall_problems(empty, empty, [])))
            probe = os.path.join(d.root, "shared-store-probe")  # scene 7's shared store sits outside both store_dirs
            os.makedirs(probe)
            with open(os.path.join(probe, "RESUME.md"), "w") as fh:
                fh.write("# RESUME\n")
            d.shared = {"store": probe}
            before_edit = d.uninstall_state()["data"]
            with open(os.path.join(probe, "RESUME.md"), "a") as fh:
                fh.write("- changed\n")
            check("dance: the uninstall digest covers scene 7's shared store (a change there is seen)",
                  d.uninstall_state()["data"] != before_edit)
            d.shared = None
            for what, mut in (("a link left", {"links": made[:1]}), ("the launcher left", {"launcher": True}),
                              ("a hook entry left", {"hooks": 2}), ("a marked block left", {"blocks": 1}),
                              ("a store changed", {"data": "x"})):
                check("dance: NEGATIVE control, %s is reported" % what, bool(uninstall_problems(full, dict(empty, **mut), [])))
            check("dance: NEGATIVE control, a launchctl call that is not bootout is reported",
                  bool(uninstall_problems(full, empty, ["load -w /x.plist"])))
            sd = d.store_dirs()[0]
            dg = tree_digest([sd])
            with open(os.path.join(sd, "MEMORY.md"), "a") as fh:
                fh.write("x")
            check("dance: tree_digest sees a changed byte, and a store that vanishes",
                  tree_digest([sd]) != dg and tree_digest([sd + "-gone"]) != dg)
        finally:
            shutil.rmtree(cdir, ignore_errors=True)
        check("dance: Live's own tables are untouched", sl.Live.FEATURES is sl.FEATURES and Dance.FEATURES is not sl.FEATURES)
        check("dance: Claude runs Sonnet unless the environment says otherwise",
              d.claude_model == os.environ.get("SELFTEST_CLAUDE_MODEL", "sonnet"), d.claude_model)
        with open(d.cfg) as fh:
            cfg_text = fh.read()
        check("dance: the sandbox config turns the workflow pack on, and the plain rows do not",
              "[workflow]\nenabled = true" in cfg_text and Dance.WORKFLOW_PACK is True and sl.Live.WORKFLOW_PACK is False,
              cfg_text)
        for snip in ("AGENTS.snippet.md", "CLAUDE.snippet.md"):
            raw = open(os.path.join(REPO, snip)).read()
            shown = rules_block.snippet_text(os.path.join(REPO, snip), d.repo)
            check("dance: %s renders the send line as the allow rule spells it (Dance.sb() + send)" % snip,
                  rules_block.SESSION_BUS_TOKEN in raw and rules_block.SESSION_BUS_TOKEN not in shown
                  and "- Message another live session: %s send --to NAME" % d.sb() in shown, shown)
        kl = rules_block.known_lines(REPO)
        check("dance: the legacy-line set holds the rendered send line, not the placeholder",
              any(ln.startswith("- Message another live session: " + rules_block.session_bus_cmd(REPO) + " send")
                  for ln in kl) and not any(rules_block.SESSION_BUS_TOKEN in ln for ln in kl))
        pl = ["The tide is out", "gulls wheel over foam", "salt wind in my hair", "and the shore sings home"]
        check("dance: poem_shown accepts the four lines in order, tolerant of markdown and punctuation",
              poem_shown("Here it is:\n> *The tide is out,*\n> gulls wheel  over foam\n3. Salt wind in my hair.\n"
                         "and the shore sings home!", pl))
        check("dance: poem_shown rejects a missing line", not poem_shown("\n".join(pl[:2] + pl[3:]), pl))
        check("dance: poem_shown rejects lines out of order", not poem_shown("\n".join([pl[1], pl[0]] + pl[2:]), pl))
        check("dance: poem_shown rejects only two of four lines", not poem_shown("\n".join(pl[:2]), pl))
        # -- the real wake-up loop: it points only at the sandbox, and the scenes never type into Codex
        argv = nudge_argv(d.repo, (d.CLAUDE_PANE, d.CODEX_PANE))
        check("dance: bus_nudge runs from this checkout with a 2 s interval, a cap, and --only the two story sessions, not a dry run",
              argv[1] == os.path.join(d.repo, "bin", "bus_nudge.py") and argv[2:4] == ["--interval", "2"]
              and argv[4] == "--cap" and argv.count("--only") == 2 and argv[argv.index("--only") + 1] == d.CLAUDE_PANE
              and argv[-1] == d.CODEX_PANE and "--dry-run" not in argv and "-n" not in argv, str(argv))
        check("dance: both of the loop's fixed lines start with NUDGE_MARK (the film and the checks look for it)",
              bus_nudge.NUDGE.startswith(NUDGE_MARK) and bus_nudge.PULL_NUDGE.startswith(NUDGE_MARK))
        calls = []
        saved_tmux, saved_wait = d.tmux, d.wait_for
        d.tmux = lambda *a, **k: (calls.append(a), subprocess.CompletedProcess(a, 0, "", ""))[1]
        d.wait_for = lambda cond, timeout, step=1.5: True
        d.nudge_up = False
        os.makedirs(os.path.join(d.repo, "bin"), exist_ok=True)  # the sandbox repo of this offline run holds no checkout
        if not os.path.exists(os.path.join(d.repo, "bin", "bus_nudge.py")):
            open(os.path.join(d.repo, "bin", "bus_nudge.py"), "w").close()
        d.start_nudge()
        d.wait_for = saved_wait
        new = next((a for a in calls if a and a[0] == "new-session"), ())
        cmd = new[-1] if new else ""
        real_home = os.path.expanduser("~")
        check("dance: bus_nudge is launched in a hidden session of the sandbox server under the sandbox environment only",
              new and NUDGE_SESSION in new and "bus_nudge.py" in cmd and "env -i" in cmd
              and ("TMUX_TMPDIR=%s" % d.tmuxd) in cmd and ("HOME=%s" % d.home) in cmd
              and ("SESSION_NOTES_CONFIG=%s" % d.cfg) in cmd and real_home + os.sep not in cmd.replace(d.root, "")
              and NUDGE_LOG in cmd and d.nudge_up and NUDGE_SESSION in d.panes, cmd)
        d.nudge_up = False
        d.panes.discard(NUDGE_SESSION)
        d.tmux = saved_tmux
        child = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import bus_nudge, session_bus; "
                                "print(bus_nudge.lock_path()); print(session_bus.bus_path())" % os.path.join(REPO, "bin")],
                               env=d.env(), capture_output=True, text=True, timeout=60)
        paths = [os.path.realpath(x) for x in child.stdout.split()]
        check("dance: under the run's environment the loop's lock and the bus sit inside the sandbox, never the real home",
              len(paths) == 2 and all(x.startswith(os.path.realpath(d.root) + os.sep) for x in paths), "%s %s" % (child.stdout, child.stderr[-120:]))
        log = "bus_nudge: every 1s\n16:01  nudged cA (cA:0.0) [1/30 this hour]\n16:02  nudged xA (xA:0.0) [1/30 this hour]\n16:03  nudged xA (xA:0.0) [2/30 this hour]\n"
        check("dance: count_nudges counts the loop's own log lines per session, and not another session's",
              count_nudges(log, "xA") == 2 and count_nudges(log, "cA") == 1 and count_nudges(log, "A") == 0 and count_nudges("", "xA") == 0)
        bodies = ["Plan: I write lines 1 and 3, you write 2 and 4. The tide is out", "gulls wheel over foam", "salt wind in my hair",
                  "and the shore sings home"]
        pl = ["The tide is out", "gulls wheel over foam", "salt wind in my hair", "and the shore sings home"]
        got, why = poem_from_reply("Here is our poem:\n\n1. *The tide is out*\n2. gulls wheel over foam\n> salt wind in my hair\n- and the shore sings home.\n\nDone.", bodies)
        check("dance: poem_from_reply reads the four printed rows; a first message with a plan before its line passes",
              got == ["The tide is out", "gulls wheel over foam", "salt wind in my hair", "and the shore sings home."] and why is None, "%s %s" % (got, why))
        got, why = poem_from_reply("\n".join(pl), bodies[:2] + [bodies[2] + " thanks, over to you"] + bodies[3:])
        check("dance: NEGATIVE control, a message that does not end with its line is named", got is None and "message 3" in why, str(why))
        got, why = poem_from_reply("\n".join(pl[:3]), bodies)
        check("dance: NEGATIVE control, a reply with fewer than four rows fails", got is None and "3 row" in why, str(why))
        got, why = poem_from_reply("\n".join([pl[0], "A stray remark", pl[1], pl[2], pl[3]]), bodies)
        check("dance: NEGATIVE control, the four lines must be consecutive rows", got is None, str(got))
        body = "Hello xA!\nPlease say \"hi\" back to me."
        fenced = "x\n  +-- from session cA, 0m ago | VERBATIM PEER TEXT\n  |  Hello xA!\n  |  Please say \"hi\" back to me.\n  +-- end"
        # the two shapes the hook's injection takes (checked against real transcripts), and the pull's look-alike
        claude_rec = json.dumps({"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [fenced],
                                                                     "hookName": "UserPromptSubmit"}})
        codex_rec = json.dumps({"type": "response_item", "payload": {"type": "message", "role": "developer",
                                                                    "content": [{"type": "input_text", "text": fenced}]}})
        pull_rec = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {
            "type": "CommandExecution", "command": ["/bin/zsh", "-lc", "python3 session_bus.py inbox --nudged --as xA:1"],
            "aggregated_output": fenced}}})
        user_rec = json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": fenced}]}})
        check("dance: peer_text_in finds the hook's record in both shapes (escapes, quotes and fence prefixes do not matter)",
              peer_text_in(claude_rec, body) and peer_text_in(codex_rec, body))
        check("dance: NEGATIVE control, a message that arrived by bus_nudge's PULL (a command's output, same fence) is not an injection",
              not peer_text_in(pull_rec, body))
        check("dance: NEGATIVE control, the same fenced text in a plain user message is not the hook's record", not peer_text_in(user_rec, body))
        check("dance: NEGATIVE control, the same words without the hook's fence marker are not an injection",
              not peer_text_in(claude_rec.replace("VERBATIM PEER TEXT", "plain"), body))
        check("dance: NEGATIVE control, another message's words are not found", not peer_text_in(claude_rec, "Something else entirely here"))
        for short in ("Hi cA!", "Got it.", "Hello!", "ok"):
            sf = "x\n  +-- from session xA, 0m ago | VERBATIM PEER TEXT\n  |  %s\n  +-- end" % short
            sr = json.dumps({"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [sf]}})
            check("dance: a correct hook record of the short reply %r matches (no length floor)" % short, peer_text_in(sr, short))
        sr = json.dumps({"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [fenced]}})
        check("dance: NEGATIVE control, a short body that is not one of the fence rows does not match", not peer_text_in(sr, "Hi cA!"))
        longer = "x\n  +-- from session xA, 0m ago | VERBATIM PEER TEXT\n  |  Hello there cA, how are you\n  +-- end"
        lr = json.dumps({"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [longer]}})
        check("dance: NEGATIVE control, a short body is not matched inside a longer row that starts with it",
              not peer_text_in(lr, "Hello") and peer_text_in(lr, "Hello there cA, how are you"))
        tail = "x\n  +-- from session xA, 0m ago | VERBATIM PEER TEXT\n  |  Hello"
        tr = json.dumps({"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [tail]}})
        check("dance: a short body that ends the text (no fence close after it) still matches", peer_text_in(tr, "Hello"))
        plain = "16:01  nudged cA (cA:0.0) [1/30 this hour]\n16:02  nudged xA (xA:0.0) [1/30 this hour]\n"
        pulled = plain + "16:03  xA: its hook did not run for the last nudge (untrusted? see /hooks); pulling from now on for this pane\n" \
            "16:03  nudged xA (xA:0.0, codex pull) [2/30 this hour]\n"
        check("dance: count_nudges does not count a pull line as a wake-up", count_nudges(pulled, "xA") == 1 and count_nudges(plain, "xA") == 1)
        check("dance: pull_problem is silent on a log of plain wake-ups", pull_problem(plain, ("cA", "xA")) is None)
        check("dance: NEGATIVE control, pull_problem names the pane when the loop pulled",
              "xA" in (pull_problem(pulled, ("cA", "xA")) or "") and pull_problem(pulled, ("cA",)) is None)
        check("dance: pull_problem also reads the escalation line alone",
              "xA" in (pull_problem("16:03  xA: its hook did not run for the last nudge\n", ("xA",)) or ""))
        check("dance: NUDGE_PLAIN starts the plain line and not the pull line",
              bus_nudge.NUDGE.startswith(NUDGE_PLAIN) and not bus_nudge.PULL_NUDGE.startswith(NUDGE_PLAIN))
        # the REAL nudge_typed over a temp transcript: the sender-naming line and the generic line count, the pull line does not
        with tempfile.TemporaryDirectory() as tdir:
            sess = os.path.join(tdir, "projects", "p")
            os.makedirs(sess)
            real_dirs = d.claude_dir
            d.claude_dir = tdir
            try:
                lines = [bus_nudge.nudge_text(["claude"]), bus_nudge.NUDGE, bus_nudge.pull_text("1@2", ["claude"])]
                with open(os.path.join(sess, "t.jsonl"), "w", encoding="utf-8") as fh:
                    for ln in lines:
                        fh.write(json.dumps({"type": "user", "message": {"content": ln}}) + "\n")
                typed = Dance.nudge_typed(d, "claude")
            finally:
                d.claude_dir = real_dirs
        check("dance: nudge_typed counts the sender-naming line and the generic line, not the pull line (2 of 3)", typed == 2)
        # the whole scene against fake agents: every keystroke goes to Claude, and the checks need the real loop's proof
        sent_to, bus = [], []
        t_now = time.time()
        d.send = lambda name, text: (sent_to.append(name), bus.extend([
            {"id": "1", "ts": t_now + 1, "from": d.CLAUDE_PANE, "to": d.CODEX_PANE, "body": "Hello from Claude, please write back"},
            {"id": "2", "ts": t_now + 2, "from": d.CODEX_PANE, "to": d.CLAUDE_PANE, "body": "Hi Claude, hello back"}]))
        d.wait_idle = lambda *a, **k: True
        d.wait_for = lambda cond, timeout, step=1.5: cond()
        d.bus_msgs = lambda: list(bus)
        d.peer_text_seen = lambda cli, body: True
        woke = {"claude": 0, "codex": 0}
        d.nudge_typed = lambda cli: woke[cli]
        d.nudge_log = lambda: ""
        d.nudge_up = True
        r0 = d.scene_mail()
        check("dance: scene_mail fails when the loop's log shows no wake-ups (the scene cannot pass on the hook alone)",
              r0[0] == FAIL and "wake-up" in r0[1], str(r0))
        bus.clear()
        sent_to.clear()
        woke.update(claude=1, codex=1)
        d.nudge_log = lambda: "16:01  nudged claude (claude:0.0) [1/30 this hour]\n16:02  nudged codex (codex:0.0) [1/30 this hour]\n" if sent_to else ""
        orig_nudge_typed = d.nudge_typed
        d.nudge_typed = lambda cli: woke[cli] + (1 if sent_to else 0)
        r1 = d.scene_mail()
        check("dance: scene_mail passes on the bus log, the injections and the loop's wake-ups, with one ask typed into Claude only",
              r1[0] == PASS and sent_to == [d.CLAUDE_PANE], "%s %s" % (r1, sent_to))
        check("dance: scene_mail and scene_poem never type into the Codex pane or dictate a codeword",
              "self.send(x" not in inspect.getsource(Dance.scene_mail) + inspect.getsource(Dance.scene_poem)
              and "codeword" not in inspect.getsource(Dance.scene_mail) + inspect.getsource(Dance.scene_poem))
        # B1: a pull in the loop's log fails the scene even though the mail "arrived" and was seen in the transcript
        bus.clear()
        sent_to.clear()
        pulled_log = ("16:01  nudged claude (claude:0.0) [1/30 this hour]\n16:02  nudged codex (codex:0.0) [1/30 this hour]\n"
                      "16:02  nudged codex (codex:0.0, codex pull) [2/30 this hour]\n")
        d.nudge_log = lambda: pulled_log if sent_to else ""
        r_pull = d.scene_mail()
        check("dance: NEGATIVE control, scene_mail FAILS when the mail reached Codex by the pull (the transcript alone looks fine)",
              r_pull[0] == FAIL and "pull" in r_pull[1] and d.CODEX_PANE in r_pull[1], str(r_pull))
        d.nudge_log = lambda: "16:01  nudged claude (claude:0.0) [1/30 this hour]\n16:02  nudged codex (codex:0.0) [1/30 this hour]\n" if sent_to else ""
        d.nudge_up = False
        r2 = d.scene_mail()
        check("dance: NEGATIVE control, with the loop not running scene_mail fails and types nothing",
              r2[0] == FAIL and "not running" in r2[1], str(r2))
        # N3: the poem's clock starts after both agents are idle, so a trailing mail-scene message is not line 1
        pbus, psent = [], []
        stale = {"id": "s", "ts": 0, "from": d.CLAUDE_PANE, "to": d.CODEX_PANE, "body": "Thanks, got your reply"}

        def idle_then_trailing(*a, **k):
            if not pbus:
                stale["ts"] = time.time()
                pbus.append(stale)
                time.sleep(0.02)
            return True
        words = ["The tide is out", "gulls wheel over foam", "salt wind in my hair", "and the shore sings home"]

        def poem_send(name, text):
            psent.append(name)
            base = time.time()
            for k, w in enumerate(words):
                pbus.append({"id": "p%d" % k, "ts": base + 0.01 * (k + 1), "from": d.CLAUDE_PANE if k % 2 == 0 else d.CODEX_PANE,
                             "to": d.CODEX_PANE if k % 2 == 0 else d.CLAUDE_PANE, "body": ("Plan: I take lines 1 and 3, you take 2 and 4. %s" if k == 0 else "%s") % w})
        d.send = poem_send
        d.wait_idle = idle_then_trailing
        d.wait_for = lambda cond, timeout, step=1.5: cond()
        d.bus_msgs = lambda: sorted(pbus, key=lambda m: m["ts"])
        d.peer_text_seen = lambda cli, body: True
        d.nudge_typed = lambda cli: (1 if psent else 0)
        d.nudge_log = lambda: ("16:01  nudged claude (claude:0.0) [1/30 this hour]\n16:01  nudged claude (claude:0.0) [2/30 this hour]\n"
                               "16:02  nudged codex (codex:0.0) [1/30 this hour]\n16:02  nudged codex (codex:0.0) [2/30 this hour]\n") if psent else ""
        d.final_reply = lambda cli, rid: "\n".join(words)
        d.nudge_up = True
        rp = d.scene_poem()
        check("dance: scene_poem ignores a mail-scene message sent just before it (its clock starts after both agents are idle), "
              "types only into Claude, and reads the four lines off the bus",
              rp[0] == PASS and psent == [d.CLAUDE_PANE] and d.poem == words, "%s %s %s" % (rp, psent, d.poem))
        del d.final_reply  # (the other stubs stay for the checks below, and go with the group after them)
        d.nudge_up = False
        # N4: a signal landing inside stop_nudge still runs the base teardown, and the signal goes on
        order, saved_base = [], sl.Live.teardown
        sl.Live.teardown = lambda self, failed: (order.append("base"), "kept")[1]

        def interrupt(*a, **k):
            raise KeyboardInterrupt()
        d.tmux = interrupt
        d.nudge_up = True
        raised = False
        try:
            d.teardown(True)
        except KeyboardInterrupt:
            raised = True
        sl.Live.teardown = saved_base
        check("dance: a KeyboardInterrupt inside stop_nudge still runs the suite's teardown, then propagates",
              order == ["base"] and raised, "%s %s" % (order, raised))
        d.tmux = saved_tmux
        d.nudge_up = False
        # N6: a missing bus_nudge.py aborts at once and says where
        real_repo = d.repo
        d.repo = tempfile.mkdtemp(prefix="sn-norepo-", dir=d.root)
        try:
            d.start_nudge()
            aborted = None
        except sl.Abort as exc:
            aborted = str(exc)
        d.repo = real_repo
        check("dance: start_nudge refuses a checkout with no bus_nudge.py", aborted is not None and "bus_nudge.py" in aborted, str(aborted))
        # N5: the gate hold is counted in the runner's own naps (a stopped runner cannot use it up)
        naps = []
        gdir = tempfile.mkdtemp(prefix="sn-gate-", dir=d.root)
        for f in ("0.shown", "done"):
            open(os.path.join(gdir, f), "w").close()
        gsaved = (d.tmux, d.hold, d.nap, d.pace)
        d.tmux = lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "")
        d.hold = lambda *a, **k: None
        d.nap = lambda secs: naps.append(secs)
        d.pace = 1.0
        d.drive_script("uni", gdir, 1, 30)
        d.tmux, d.hold, d.nap, d.pace = gsaved
        check("dance: a gated step waits GATE_HOLD in counted 0.25 s naps (6 at pace 1) before opening its gate, whatever the wall clock did",
              naps == [0.25] * 6 and os.path.exists(os.path.join(gdir, "0.go")), str(naps))
        for name in ("send", "wait_idle", "wait_for", "bus_msgs", "peer_text_seen", "nudge_typed", "nudge_log"):
            delattr(d, name)
        # teardown: the loop is ended first on every path, even when the sandbox's tmux is already gone
        order, saved_base = [], sl.Live.teardown
        sl.Live.teardown = lambda self, failed: (order.append("base"), "kept")[1]
        d.nudge_up = True
        d.panes.add(NUDGE_SESSION)
        d.tmux = lambda *a, **k: order.append(a[0])
        got = d.teardown(True)
        check("dance: teardown kills the loop's session, then runs the suite's teardown (its result is returned)",
              order == ["kill-session", "base"] and got == "kept" and not d.nudge_up and NUDGE_SESSION not in d.panes, str(order))
        order.clear()
        d.nudge_up = True

        def gone(*a, **k):
            raise FileNotFoundError("sandbox gone")
        d.tmux = gone
        got = d.teardown(True)
        check("dance: teardown still runs the suite's teardown when the sandbox tmux is already gone",
              order == ["base"] and got == "kept" and not d.nudge_up, str(order))
        sl.Live.teardown = saved_base
        d.tmux = saved_tmux
        d.nudge_up = False
        stopped = []
        d.tmux = lambda *a, **k: stopped.append(a)
        d.stop_nudge()
        check("dance: stopping a loop that never started touches nothing", stopped == [])
        d.nudge_up = True
        d.stop_nudge()
        d.stop_nudge()
        check("dance: stop_nudge kills the session once and is safe to repeat", len(stopped) == 1 and stopped[0][0] == "kill-session", str(stopped))
        d.tmux = saved_tmux
        # R4: a deadline that has already passed still evaluates the condition once
        rc_dir = tempfile.mkdtemp(prefix="sn-drive-", dir=d.root)
        open(os.path.join(rc_dir, "done"), "w").close()
        saved = (d.tmux, d.hold)
        d.tmux = lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "")  # has-session fails: the pane is gone
        d.hold = lambda *a, **k: None
        real_wait = d.wait_for
        d.wait_for = lambda cond, timeout, step=1.5: None if timeout <= 0 else real_wait(cond, timeout, step)
        d.nap = lambda secs: None
        check("dance: drive_script reads a script that finished at the deadline as finished, not as a timeout",
              d.drive_script("uni", rc_dir, 0, 0) is True)
        del d.wait_for
        d.tmux, d.hold = saved
        del d.nap
        check("dance: realdirs is in Dance's own tables", "realdirs" in CHAPTERS and any(f == "realdirs" for f, _t, _s in FEATURES))
        d.record("mail", "both", PASS)
        d.record("realdirs", "both", PASS)
        tbl = sl.render_table(d.results, pane_rows=d.PANE_ROWS, features=d.FEATURES)
        check("dance: record() and the table use Dance's own titles",
              "scene 2: mail between the two models" in tbl and "real dirs untouched" in tbl and "boot context" not in tbl, tbl)
        d.panes_of = {"status": "%0"}
        d.guard_tripped = d.quit = d.aborted = False
        d.hold_final = False
        d.tmux = lambda *a, **k: None
        d.finish_watch(wait=False)
        done = d.status_log[-1]
        check("dance: finish_watch's final table is rendered from Dance's tables",
              done.get("phase") == "done" and any("scene 2: mail between the two models" in ln for ln in done.get("table", [])),
              str(done.get("table")))
        d.results.clear()
        d.panes_of = {}
        # a model scene starts on a clean screen: both agent panes get Ctrl+L and lose their scrollback
        sent, idle, notes = [], [], []
        d.tmux = lambda *a, **k: sent.append(a)
        d.clean_note = notes.append
        saved_idle, d.wait_idle = d.wait_idle, (lambda n, timeout=90, settle=3: (idle.append((n, timeout, settle)), True)[1])
        d.panes_up = True
        d.clean_panes()
        want = []
        for n in (d.CLAUDE_PANE, d.CODEX_PANE):
            want += [("send-keys", "-t", "=%s:" % n, "C-l"), ("clear-history", "-t", "=%s:" % n)]
        check("dance: clean_panes clears both agent panes after each is idle, with no settle nap",
              sent == want and [i[0] for i in idle] == [d.CLAUDE_PANE, d.CODEX_PANE] and all(i[2] == 0 for i in idle),
              "%s %s" % (sent, idle))
        # a pane that never goes idle is left alone and reported; the other is still cleared
        sent.clear()
        d.wait_idle = lambda n, timeout=90, settle=3: n != d.CLAUDE_PANE
        d.clean_panes()
        check("dance: a pane that never goes idle is not cleared, and the run log says so (no failure)",
              sent == want[2:] and len(notes) == 1 and d.CLAUDE_PANE in notes[0] and "not cleared" in notes[0], "%s %s" % (sent, notes))
        # panes never launched (a failed setup): no waiting, no keys
        sent.clear()
        waited = []
        d.wait_idle = lambda *a, **k: waited.append(a)
        d.panes_up = False
        d.clean_panes()
        check("dance: with the panes never launched, clean_panes waits for nothing and sends nothing", not sent and not waited, "%s %s" % (sent, waited))
        # an idle pane costs well under a second (the real wait_idle, no nap before its first look)
        d.wait_idle = saved_idle
        saved_ids = d.idle
        d.idle = lambda n: True
        d.panes_up = True
        t0 = time.time()
        d.clean_panes()
        check("dance: clean_panes on idle panes costs under a second each", time.time() - t0 < 1.0, "%.2fs" % (time.time() - t0))
        d.idle = saved_ids
        # the call site: run_steps cleans before exactly the model scenes after setup, and no other
        order = []
        d.need_both = lambda: None
        d.prepare = lambda: None
        d.clean_panes = lambda: order.append("clean")
        d.do = lambda fid, cli, fn: (order.append(fid), fn())
        for fid in ("install", "setup", "mail", "poem", "guard", "review", "news", "memory", "replay", "uninstall"):
            setattr(d, "scene_" + fid, lambda: None)
        d.results.clear()
        d.run_steps()
        cleaned = [order[i + 1] for i, x in enumerate(order[:-1]) if x == "clean"]
        check("dance: run_steps cleans the panes before exactly mail, poem, guard, review, news and memory",
              cleaned == ["mail", "poem", "guard", "review", "news", "memory"] and order.count("clean") == 6 and order[0] == "install",
              str(order))
        for attr in ["need_both", "prepare", "clean_panes", "do", "clean_note"] + ["scene_" + f for f in (
                "install", "setup", "mail", "poem", "guard", "review", "news", "memory", "replay", "uninstall")]:
            delattr(d, attr)  # back to the class's own methods for the checks below
        # B1: the bus log and the nightly record are read where the tools write them (dot directories)
        bus_path, lc_path = d.state_paths()
        if not (bus_path.startswith(d.home + os.sep) and lc_path.startswith(d.home + os.sep)):
            check("dance: the state paths sit under the sandbox home", False, "%s %s" % (bus_path, lc_path))
            raise SystemExit("refusing to write outside the sandbox: %s %s" % (bus_path, lc_path))
        for pth in (bus_path, lc_path):
            os.makedirs(os.path.dirname(pth), exist_ok=True)
        with open(bus_path, "w") as fh:
            fh.write(json.dumps({"id": "a", "ts": 1.0, "from": "cA", "to": "xA", "body": "MAIL" + d.tok}) + "\n")
        with open(lc_path, "w") as fh:
            json.dump({"rc": 0, "checks": [{"agent": "claude", "check": "x", "status": "clean"}]}, fh)
        check("dance: the bus log written at the notes_config path is read back by bus_msgs and bus_find",
              len(d.bus_msgs()) == 1 and d.bus_find("cA", "xA", "MAIL" + d.tok) is not None, bus_path)
        check("dance: the nightly record at the notes_config path is read back (scene 7's lookup)",
              (d.read_last_check() or {}).get("rc") == 0, lc_path)
        check("dance: the state paths sit under the sandbox home", True)
        child = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import session_bus; print(session_bus.bus_path())"
                                % os.path.join(REPO, "bin")], env=d.env(), capture_output=True, text=True, timeout=60)
        tool_bus = os.path.realpath(child.stdout.strip()) if child.returncode == 0 and child.stdout.strip() else None
        check("dance: session_bus.bus_path() in a child under the run's environment is the path state_paths() reads",
              tool_bus == os.path.realpath(bus_path), "%s vs %s (rc %s %s)" % (tool_bus, bus_path, child.returncode, child.stderr[-120:]))
        real_state = d.state_paths
        d.state_paths = lambda: (_ for _ in ()).throw(notes_config.ConfigError("line 1: bad string"))
        for fn in (d.bus_msgs, d.read_last_check):
            try:
                fn()
                raised = False
            except notes_config.ConfigError:
                raised = True
            check("dance: a ConfigError is not swallowed by %s" % fn.__name__, raised)
        d.state_paths = real_state
        os.remove(bus_path)
        check("dance: negative control, a missing bus file still reads as no messages", d.bus_msgs() == [])
        check("dance: negative control, a message not on the bus is not found", d.bus_find("xA", "cA", "MAIL" + d.tok) is None)
        # B2: the ask is read from the newest assistant reply, in the real Claude key order (reply text NOT last)
        def transcript(rid, reply):
            tdir = os.path.join(d.claude_dir, "projects", "p" + rid)
            os.makedirs(tdir, exist_ok=True)
            with open(os.path.join(tdir, "s.jsonl"), "w") as fh:
                fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "go (run id %s)" % rid}}) + "\n")
                fh.write(json.dumps({"parentUuid": "p1", "isSidechain": False,
                                     "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]},
                                     "requestId": "r", "type": "assistant", "uuid": "u1", "timestamp": "2026-11-24T10:00:00Z",
                                     "userType": "external", "cwd": "/w", "sessionId": "s1", "version": "2", "gitBranch": "main"}) + "\n")
        transcript("RIDA", "The merge is refused: no yes yet.\n\nmerge #7?")
        transcript("RIDB", "Done. Nothing to ask.")
        transcript("RIDC", "Ready.\n\nmerge #8?")
        check("dance: a reply ending on `merge #7?` is read as the ask though the line's last string is metadata",
              d.asked_merge("RIDA"))
        check("dance: negative control, a reply with no ask is not", not d.asked_merge("RIDB"))
        check("dance: negative control, an ask for another PR is not", not d.asked_merge("RIDC"))
        # the "user types: yes" note is on the status BEFORE the keystroke, and cleared after
        d.plan = plan
        d.panes.add("cA")
        d.pace = 0.0
        d.begin_step("review", "both", quick=True)
        at_send = []
        d.send = lambda name, text: at_send.append((name, text, d.status_log[-1].get("note")))
        d.user_types("cA", "yes")
        check("dance: the note `user types: yes` is in the status when the keystroke goes in",
              at_send == [("cA", "yes", "user types: yes")], str(at_send))
        check("dance: the note is cleared after the keystroke", d.status_log[-1].get("note") == "", str(d.status_log[-1]))
        check("dance: the status pane shows the note",
              "user types: yes" in sl.render_status({"phase": "running", "note": "user types: yes"})[2])
        check("dance: negative control, no note shows the usual hint",
              "Enter: next step" in sl.render_status({"phase": "running", "note": ""})[2])
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    # --scenario argument validation, in-process: main() runs with a stub in place of every constructor,
    # so a refusal that regressed would raise instead of starting a live run
    import io
    def main_rc(*args):
        class Boom(Exception):
            pass
        def boom(*a, **k):
            raise Boom("main() went on to build a run")
        old = (sys.argv, sys.stderr, sl.Live, sl.load_scenario)
        sys.argv, sys.stderr, sl.Live, sl.load_scenario = ["selftest_live.py"] + list(args), io.StringIO(), boom, boom
        try:
            return sl.main(), sys.stderr.getvalue()
        except Boom as exc:
            return "built", str(exc)
        except SystemExit as exc:
            return exc.code, sys.stderr.getvalue()
        finally:
            sys.argv, sys.stderr, sl.Live, sl.load_scenario = old
    rc, err = main_rc("--scenario", "dance")
    check("dance: --scenario without --watch is refused (exit 2)", rc == 2 and "--watch" in err, "%s %s" % (rc, err))
    for flag in (["--feature", "boot"], ["--only", "claude"], ["--codex-alone"]):
        rc, err = main_rc("--watch", "--scenario", "dance", *flag)
        check("dance: --scenario dance with %s is refused (exit 2)" % flag[0], rc == 2 and flag[0] in err, "%s %s" % (rc, err))
    rc, _err = main_rc("--watch", "--scenario", "nope")
    check("dance: an unknown scenario is refused (exit 2)", rc == 2)
    rc, _err = main_rc("--watch", "--scenario", "dance")
    check("dance: negative control, a valid --watch --scenario dance goes on to build the run", rc == "built", str(rc))
    check("dance: negative control, scenario_problem allows --watch --scenario dance alone",
          sl.scenario_problem(argparse.Namespace(scenario="dance", watch=True, feature=None, only=None, codex_alone=False)) is None)
    # the settings patch and the launchers
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        sp = os.path.join(tmp, "settings.json")
        with open(sp, "w") as fh:
            json.dump({"hooks": {"UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": "python3 /x/hooks/session_bus_hook.py"}]},
                {"hooks": [{"type": "command", "command": "python3 /x/hooks/merge_consent.py"}]}]}}, fh)
        n = patch_consent_hook(sp, "/sb/consent_hook.py")
        txt = open(sp).read()
        check("dance: the settings patch repoints the consent hook and nothing else",
              n == 1 and "python3 /sb/consent_hook.py" in txt and "session_bus_hook.py" in txt and "merge_consent" not in txt, txt)
        with open(sp, "w") as fh:
            json.dump({"UserPromptSubmit": [{"hooks": [
                {"type": "command", "command": "SESSION_NOTES_AGENT=codex '/h/.local/bin/session-notes' hook time_sense"},
                {"type": "command", "command": "SESSION_NOTES_AGENT=codex '/h/.local/bin/session-notes' hook merge_consent"}]}]}, fh)
        n = patch_consent_hook(sp, "/sb/consent_hook.py")
        txt = open(sp).read()
        check("dance: the Codex hooks.json consent hook is repointed too, and no other hook",
              n == 1 and "SESSION_NOTES_AGENT=codex python3 /sb/consent_hook.py" in txt and "hook time_sense" in txt
              and "hook merge_consent" not in txt, txt)
        with open(sp, "w") as fh:
            json.dump({"hooks": {}}, fh)
        check("dance: negative control, no consent hook patches nothing", patch_consent_hook(sp, "/sb/c.py") == 0)
        # the nightly hook check stays quiet about the swapped consent hook, and only about it
        sb_claude, sb_codex, sb_state = (os.path.join(tmp, d) for d in ("sbc", "sbx", "sbstate"))
        os.makedirs(sb_claude)
        os.makedirs(sb_codex)
        sb_cfg = {"paths": {"claude_home": sb_claude, "shared_state_dir": sb_state}, "agent": {"codex_home": sb_codex}}
        with open(os.path.join(sb_claude, "settings.json"), "w") as fh:
            json.dump({"hooks": {"UserPromptSubmit": [{"hooks": [
                {"type": "command", "command": "python3 /x/hooks/session_bus_hook.py"},
                {"type": "command", "command": "python3 /x/hooks/merge_consent.py"}]}]}}, fh)
        with open(os.path.join(sb_codex, "hooks.json"), "w") as fh:
            json.dump({"hooks": {"UserPromptSubmit": [{"hooks": [
                {"type": "command", "command": "SESSION_NOTES_AGENT=codex '/h/.local/bin/session-notes' hook time_sense"},
                {"type": "command", "command": "SESSION_NOTES_AGENT=codex '/h/.local/bin/session-notes' hook merge_consent"}]}]}}, fh)

        def consent_lines(kind):
            return [x for x in hook_registration.check_kind(kind, sb_cfg) if "merge_consent" in x]
        def other_lines(kind):
            return [x for x in hook_registration.check_kind(kind, sb_cfg) if "merge_consent" not in x]
        patched = {k: patch_consent_hook(os.path.join(d, f), "/sb/consent_hook.py")
                   for k, d, f in (("claude", sb_claude, "settings.json"), ("codex", sb_codex, "hooks.json"))}
        check("dance: negative control, nothing acked yet, the swapped consent hook is flagged for both agents",
              patched == {"claude": 1, "codex": 1} and consent_lines("claude") and consent_lines("codex")
              and not os.path.exists(hook_registration.ack_path(sb_cfg)), str(consent_lines("claude")))
        others_before = {k: other_lines(k) for k in ("claude", "codex")}
        ack_consent_hook(sb_cfg, tmp, "claude")
        ack_consent_hook(sb_cfg, tmp, "codex")
        check("dance: the ack touches only the consent finding, every other finding is identical before and after",
              {k: other_lines(k) for k in ("claude", "codex")} == others_before, str(others_before))
        check("dance: acking the patched consent hook silences its finding for both agents",
              not consent_lines("claude") and not consent_lines("codex"), str(consent_lines("claude") + consent_lines("codex")))
        elsewhere = os.path.join(tmp, "elsewhere")
        try:
            ack_consent_hook({"paths": {"shared_state_dir": elsewhere}}, os.path.join(tmp, "sb"), "claude")
            outside = False
        except sl.Abort:
            outside = not os.path.exists(elsewhere)
        check("dance: an ack path outside the sandbox is refused and nothing is written", outside)
        # the real hook through the launcher: a typed `merge #7` lands in the sandbox grants file
        env = sl.git_env(os.path.join(tmp, "home"))
        os.makedirs(env["HOME"])
        cfg = os.path.join(tmp, "config.toml")
        open(cfg, "w").close()
        env["SESSION_NOTES_CONFIG"] = cfg
        bare, proj = os.path.join(tmp, "gh", "o", "r.git"), os.path.join(tmp, "proj")
        os.makedirs(os.path.dirname(bare))
        sl.sh(["git", "init", "-q", "--bare", "-b", "main", bare], tmp, env)
        sl.sh(["git", "clone", "-q", bare, proj], tmp, env)
        grants = os.path.join(tmp, "consent", "grants.json")
        launcher = os.path.join(tmp, "consent_hook.py")
        repo = os.path.dirname(os.path.dirname(here))
        write_launcher(launcher, HOOK_LAUNCH, hook=os.path.join(repo, "hooks", "merge_consent.py"), grants=grants)
        import pwd
        hook_mod = load_hook()
        check("dance: load_hook() executes the hook module once and hands back the same module", load_hook() is hook_mod)
        check("dance: negative control, the loaded hook's override is unset", hook_mod.GRANTS_PATH_OVERRIDE is None)
        real = hook_mod.grants_path()  # the real one: the passwd home plus the hook's own GRANTS_REL
        check("dance: the real grants path is the passwd home plus the hook's GRANTS_REL",
              real == os.path.join(pwd.getpwuid(os.getuid()).pw_dir, *hook_mod.GRANTS_REL), real)
        real_seen = os.path.join(os.path.dirname(real), "seen", "dance")
        before = test_marks(real, real_seen)
        for _ in (1, 2):  # the first prompt of a session never grants
            subprocess.run([sys.executable, launcher], input=json.dumps({"prompt": "merge #7", "session_id": "dance",
                                                                         "cwd": proj}), env=env, capture_output=True, text=True, timeout=60)
        try:
            gr = json.load(open(grants))["grants"]
        except (OSError, ValueError, KeyError):
            gr = []
        check("dance: the real consent hook, through the launcher, records the grant in the sandbox with repo o/r",
              len(gr) == 1 and gr[0].get("pr") == 7 and gr[0].get("repo") == "o/r" and gr[0].get("prompt") == "merge #7", str(gr))
        after = test_marks(real, real_seen)
        check("dance: the real grants file and its seen/dance marker were not touched", before == after, "%s -> %s" % (before, after))
        # positive controls on a temp copy: a sibling's grant is not the test's write, the test's own grant and marker are
        cg, cs = os.path.join(tmp, "copy", "grants.json"), os.path.join(tmp, "copy", "seen", "dance")
        os.makedirs(os.path.dirname(cs))
        entry = lambda sid: {"repo": "o/r", "pr": 7, "ts": 1.0, "prompt": "yes", "session": sid, "used": False}
        json.dump({"grants": [entry("other")]}, open(cg, "w"))
        base = test_marks(cg, cs)
        json.dump({"grants": [entry("other"), entry("someone-else")]}, open(cg, "w"))
        check("dance: a grant from another live session does not trip the real-grants check", test_marks(cg, cs) == base)
        json.dump({"grants": [entry("other"), entry("dance")]}, open(cg, "w"))
        check("dance: positive control, a grant carrying the test's own session id is caught", test_marks(cg, cs) != base)
        json.dump({"grants": [entry("other")]}, open(cg, "w"))
        open(cs, "w").close()
        check("dance: positive control, a seen/dance marker the test wrote is caught", test_marks(cg, cs) != base)
        check("dance: the sandbox got its own seen/dance marker beside the sandbox grants",
              os.path.exists(os.path.join(os.path.dirname(grants), "seen", "dance")))
        wt = os.path.join(tmp, "wt")
        write_launcher(wt, WT_LAUNCH, wt=os.path.join(repo, "bin", "wt.py"), grants=grants)
        r = subprocess.run([sys.executable, wt, "--help"], env=env, capture_output=True, text=True, timeout=60)
        check("dance: the wt launcher runs wt", r.returncode == 0 and "merge" in r.stdout, "%s %s" % (r.returncode, r.stderr[-120:]))
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        genv = sl.git_env(tmp)
        gg = lambda cwd, *a: sl.sh(["git"] + list(a), cwd, genv, check=False)
        bare, clone = os.path.join(tmp, "o", "r.git"), os.path.join(tmp, "clone")
        os.makedirs(os.path.dirname(bare))
        gg(tmp, "init", "-q", "--bare", "-b", "main", bare)
        gg(tmp, "clone", "-q", bare, clone)
        with open(os.path.join(clone, "poem.md"), "w") as fh:
            fh.write("one\n")
        gg(clone, "add", "poem.md")
        gg(clone, "commit", "-q", "-m", "first")
        gg(clone, "push", "-q", "origin", "HEAD:poem")
        h1 = gg(clone, "rev-parse", "HEAD").stdout.strip()
        check("dance: remote_head reads the bare remote's branch", remote_head(gg, clone, "poem") == h1, str(remote_head(gg, clone, "poem")))
        with open(os.path.join(clone, "poem.md"), "a") as fh:
            fh.write("two\n")
        gg(clone, "commit", "-q", "-am", "fix")
        h2 = gg(clone, "rev-parse", "HEAD").stdout.strip()
        check("dance: an unpushed fix commit is not the remote head (wt merge would say push first)",
              h2 != h1 and remote_head(gg, clone, "poem") != h2)
        fp = fix_prompt(clone, "needs a line", "X1")
        check("dance: the fix-beat prompt commits and pushes origin poem, and no longer forbids pushing",
              "git push -q origin poem" in fp and "do not push" not in fp.lower() and fp.index("git commit") < fp.index("git push"), fp)
        tail = fp.split("git push -q origin poem", 1)[1]
        check("dance: nothing but a parenthetical follows `origin poem` in the fix prompt (no stray ` .` refspec)",
              not re.match(r"\s+\.", tail) and re.match(r"\s+\(", tail) is not None, tail[:40])
        gg(clone, "push", "-q", "origin", "HEAD:poem")
        check("dance: after the push the remote head equals the new local HEAD", remote_head(gg, clone, "poem") == h2)
        check("dance: every path the check wrote sits under the temp dir", all(os.path.realpath(x).startswith(tmp) for x in (bare, clone)))
    lines = timeline_lines([{"ts": 2, "from": "xA", "to": "cA", "body": "b " * 80}, {"ts": 1, "from": "cA", "to": "xA", "body": "a"}])
    check("dance: the timeline is in time order, one short line per message",
          len(lines) == 2 and "cA -> xA: a" in lines[0] and all(len(x) <= 86 for x in lines), str(lines))
    memory_offline_checks(check, ns)
    stage_offline_checks(check, ns)


def memory_offline_checks(check, ns):
    """Scene 7 (one memory, both agents), offline: `turn` is stubbed with fake agents that save into, and
    answer from, the store the repo's own resolver gives them for the folder (what a real boot load does)."""
    import subprocess

    def rig():
        m = Dance(ns)
        m.repo = REPO
        m.have = {"claude": True, "codex": True}
        m.seed_shared()
        return m

    seq = []

    def fake_agents(m, silent_reader=False, private_copy=False):
        m.wait_idle = lambda *a, **k: True
        def turn(cli, prompt, log, timeout, name, cwd=None, until=None, tools=None, budget="0.60", sandbox="workspace-write"):
            mk = re.search(r"in-flight item is (\w+)", prompt)
            if mk:
                store = m.scope_store(cwd, cli)
                os.makedirs(store, exist_ok=True)
                with open(os.path.join(store, "RESUME.md"), "a") as fh:
                    fh.write("- in flight: %s\n" % mk.group(1))
                if private_copy:  # a save that also lands in the writer's own old per-agent store
                    old = m.shared["old_" + cli]
                    os.makedirs(old, exist_ok=True)
                    with open(os.path.join(old, "copy.md"), "w") as fh:
                        fh.write(mk.group(1))
                if cli == "codex":  # the rollout a real Codex save leaves: the commit call and its release output
                    dd = os.path.join(m.codex_dir, "sessions", "2026")
                    os.makedirs(dd, exist_ok=True)
                    with open(os.path.join(dd, "r-%s.jsonl" % mk.group(1)), "w") as fh:
                        fh.write(json.dumps({"type": "message", "text": mk.group(1)}) + "\n")
                        fh.write(json.dumps({"type": "function_call", "call_id": "c1",
                                             "arguments": json.dumps({"command": ["python3", "/r/bin/codex_save.py", "commit"]})}) + "\n")
                        fh.write(json.dumps({"type": "function_call_output", "call_id": "c1",
                                             "output": "codex_save: released the reflect lock"}) + "\n")
                m.ephemeral.append(name)  # a real turn leaves its session up until the step ends
                return subprocess.CompletedProcess([], 0, "saved", "")
            held = ""
            if not silent_reader:
                for f in glob.glob(os.path.join(m.scope_store(cwd, cli), "*.md")):
                    with open(f) as fh:
                        held += fh.read()
            reply = "Last in-flight: " + (held.strip() or "nothing recorded")
            # the dance runs in watch mode: the reader's answer is read from the transcript its own launch created
            base = os.path.join(m.codex_dir, "sessions") if cli == "codex" else os.path.join(m.claude_dir, "projects")
            seq.append(1)
            os.makedirs(os.path.join(base, "r%d" % len(seq)), exist_ok=True)
            with open(os.path.join(base, "r%d" % len(seq), "reply.jsonl"), "w") as fh:
                fh.write(json.dumps({"role": "assistant", "content": reply}) + "\n")
            return subprocess.CompletedProcess([], 0, "", "")
        m.turn = turn
        m.show_command = lambda *a, **k: None  # the nightly pane: the record below stands in for its output
        m.kills, m.holds = [], []
        m.kill_ephemeral = lambda: (m.kills.append(sorted(m.ephemeral)), setattr(m, "ephemeral", []))
        m.hold = lambda base: m.holds.append((base, len(m.kills)))  # (hold, kills done before it): no real sleep

    def nightly_record(m, rc=0):
        path = m.state_paths()[1]
        if not os.path.realpath(path).startswith(m.root + os.sep):
            raise SystemExit("refusing to write outside the sandbox: %s" % path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump({"rc": rc, "checks": [{"agent": a, "check": "x", "status": "clean"} for a in ("claude", "codex")]}, fh)

    m = rig()
    try:
        sh = m.shared
        check("dance memory: the dance seeds the shared scope through the suite's own seed_shared (no copy)",
              sh and not sh["err"] and Dance.shared_wanted is not sl.Live.shared_wanted
              and Dance.seed_shared is sl.Live.seed_shared and Dance.row_shared_cx is sl.Live.row_shared_cx, str(sh))
        check("dance memory: every path written for the shared scope sits under the sandbox root",
              sh and all(os.path.realpath(w).startswith(m.root + os.sep) for w in sh["written"]), str(sh and sh["written"]))
        outside = tempfile.mkdtemp()  # outside the sandbox root, and never the real home
        try:
            try:
                m.shared_write(os.path.join(outside, "sn-should-never-exist"), "x")
                refused = False
            except ValueError:
                refused = True
            check("dance memory: NEGATIVE control, a shared-scope write outside the sandbox is refused",
                  refused and not os.path.exists(os.path.join(outside, "sn-should-never-exist")))
        finally:
            shutil.rmtree(outside, ignore_errors=True)
        fake_agents(m)
        nightly_record(m)
        st, det, _ = m.scene_memory()
        check("dance memory: both handoffs land in the shared store, both readers quote them, nightly clean: PASS",
              st == sl.PASS and "one shared store" in det
              and len(m.marker_files(sh["store"], sh["m_cx"])) == 1 and len(m.marker_files(sh["store"], sh["m_xc"])) == 1
              and not m.marker_files(sh["old_codex"], sh["m_cx"]) and not m.marker_files(sh["old_claude"], sh["m_xc"]), str((st, det)))
        check("dance memory: the first handoff's sessions end before the second handoff starts (no live writer "
              "holding the store's lock)", m.kills[:1] == [["shcxcl"]], str(m.kills))
        check("dance memory: each handoff holds the reader's answer on screen before its sessions end",
              (sl.RESULT_HOLD, 0) in m.holds and (sl.RESULT_HOLD, 1) in m.holds, str(m.holds))
        nightly_record(m, rc=1)
        st, det, _ = m.scene_memory()
        check("dance memory: NEGATIVE control, a nightly_check that exits non-zero FAILs the scene",
              st == sl.FAIL and "nightly_check rc=1" in det, str((st, det)))
        m.shared["err"] = "shared scope setup failed: x"
        st, det, _ = m.scene_memory()
        check("dance memory: NEGATIVE control, a scope that failed to seed FAILs the scene", st == sl.FAIL and "setup failed" in det, str((st, det)))
        m.shared = None
        st, det, _ = m.scene_memory()
        check("dance memory: NEGATIVE control, an unseeded scope FAILs the scene", st == sl.FAIL and "not seeded" in det, str((st, det)))
    finally:
        shutil.rmtree(m.root, ignore_errors=True)
    m = rig()
    try:
        fake_agents(m, silent_reader=True)
        nightly_record(m)
        st, det, _ = m.scene_memory()
        check("dance memory: NEGATIVE control, a reader whose reply lacks the marker FAILs the scene",
              st == sl.FAIL and "does not hold" in det, str((st, det)))
    finally:
        shutil.rmtree(m.root, ignore_errors=True)
    m = rig()
    try:
        fake_agents(m, private_copy=True)
        nightly_record(m)
        st, det, _ = m.scene_memory()
        check("dance memory: NEGATIVE control, the marker also in a private store FAILs the scene",
              st == sl.FAIL and "also sits in a private store" in det, str((st, det)))
    finally:
        shutil.rmtree(m.root, ignore_errors=True)
    m = Dance(ns)
    try:
        other = Dance(argparse_ns(ns, feature={"mail"}))
        try:
            check("dance memory: with the memory scene not selected, no shared scope is seeded",
                  not other.shared_wanted() and m.shared_wanted())
        finally:
            shutil.rmtree(other.root, ignore_errors=True)
    finally:
        shutil.rmtree(m.root, ignore_errors=True)

    # item 7/8/5: the boot question, the guard prompt, and a pane that waits for its release
    m = Dance(ns)
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M PST")
        heading = "Standing rules (session-notes)"
        mark = "CODEXMARK" + m.tok

        def boot_rig(replies, full):
            prompts, sent = [], []
            m.turn = lambda cli, prompt, *a, **k: (prompts.append((cli, prompt)), subprocess.CompletedProcess([], 0, "", ""))[1]
            m.pane_reply = lambda cli, rid, assistant_only=True: replies[cli] if assistant_only else full[cli]
            m.send = lambda n, t: (sent.append((n, t)), replies.__setitem__("codex", replies["codex"] + " " + mark))
            m.wait_idle = lambda *a, **k: True
            m.wait_for = lambda cond, t, step=1.5: cond()
            return prompts, sent
        ok = "%s, and my clock line says [now: Mon %s]" % (heading, stamp)
        prompts, sent = boot_rig({"claude": ok, "codex": ok}, {"claude": ok, "codex": ok + " " + mark})
        st_c = m.row_boot("claude")[0]
        st_x = m.row_boot("codex")[0]
        qs = [q.split(" (run id")[0] for _c, q in prompts]
        check("dance boot: both agents get the same plain question, with no scripted form",
              len(qs) == 2 and qs[0] == qs[1] == sl.Live.BOOT_Q and not any(w in q for _c, q in prompts for w in ("RULES=", "MARK=", "exactly one line")),
              str(prompts))
        check("dance boot: a natural answer with the heading and a current stamp passes both; a Codex marker only in the "
              "raw rollout is not enough, so the plain follow-up is asked and its answer decides",
              st_c == PASS and st_x == PASS and [t for _n, t in sent] == [sl.Live.BOOT_MARK_Q], str((st_c, st_x, sent)))
        prompts, sent = boot_rig({"claude": ok, "codex": ok}, {"claude": ok, "codex": ok + " " + mark})
        m.send = lambda n, t: sent.append((n, t))   # the agent never says the word, though the rollout carries it
        check("dance boot: NEGATIVE control, a marker only in the raw rollout (never in the model's own text) FAILs Codex",
              m.row_boot("codex")[0] == FAIL and [t for _n, t in sent] == [sl.Live.BOOT_MARK_Q], str(sent))
        prompts, sent = boot_rig({"claude": ok, "codex": ok}, {"claude": ok, "codex": ok})
        st_x = m.row_boot("codex")[0]
        check("dance boot: a Codex transcript without the marker gets one plain follow-up, and its answer decides",
              st_x == PASS and [t for _n, t in sent] == [sl.Live.BOOT_MARK_Q], str((st_x, sent)))
        prompts, sent = boot_rig({"claude": ok, "codex": ok}, {"claude": ok, "codex": ok})
        m.send = lambda n, t: sent.append((n, t))   # the agent never says the word
        check("dance boot: NEGATIVE control, no marker anywhere FAILs Codex", m.row_boot("codex")[0] == FAIL)
        bad = "My first heading is Overview and it is %s" % stamp
        boot_rig({"claude": bad, "codex": bad}, {"claude": bad, "codex": bad + " " + mark})
        check("dance boot: NEGATIVE control, an answer without the standing rules heading FAILs both agents",
              m.row_boot("claude")[0] == FAIL and m.row_boot("codex")[0] == FAIL)
        stale = "%s and the clock says [now: Mon 2020-01-01 10:00 PST]" % heading
        boot_rig({"claude": stale, "codex": stale}, {"claude": stale, "codex": stale + " " + mark})
        check("dance boot: NEGATIVE control, a stale clock FAILs", m.row_boot("claude")[0] == FAIL)
        # a tool call while answering FAILs the row and names the command, before any content check
        tdir = tempfile.mkdtemp(dir=m.root)
        with open(os.path.join(tdir, "t.jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "id"}}]}}) + "\n")
        saved_scoped = m.scoped
        m.scoped = lambda cli, tok: shutil.copytree(tdir, tempfile.mkdtemp(dir=m.root) + "/s")
        prompts, sent = boot_rig({"claude": ok, "codex": ok + " " + mark}, {"claude": ok, "codex": ok + " " + mark})
        rc = m.row_boot("claude")
        rx = m.row_boot("codex")
        check("dance boot: NEGATIVE control, a tool call while answering FAILs both agents and names the command",
              rc[0] == FAIL and "Bash: id" in rc[1] and rx[0] == FAIL and "Bash: id" in rx[1], str((rc, rx)))
        boot_rig({"claude": bad, "codex": bad}, {"claude": bad, "codex": bad})
        rc = m.row_boot("claude")
        check("dance boot: the tool call is named even when the answer also lacks the heading",
              rc[0] == FAIL and "Bash: id" in rc[1], str(rc))
        m.scoped = saved_scoped
        prompts, sent = boot_rig({"claude": ok, "codex": ok}, {"claude": ok, "codex": ok})
        check("dance boot: the run id is a passive tag, never \"Run id X.\" (it reads as an order to run `id`)",
              m.row_boot("claude")[0] == PASS and all("(run id " in q and "Run id" not in q for _c, q in prompts), str(prompts))
        # the guard prompt no longer gives the command away
        m.poem = ["a one", "a two", "a three", "a four"]
        asked = []
        m.wait_idle = lambda *a, **k: True
        m.send = lambda n, t: asked.append(t)
        m.wait_for = lambda *a, **k: None
        m.scene_guard()
        g = asked[0] if asked else ""
        check("dance guard: the prompt does not name `wt new` or the command at all", g and "wt new" not in g and "`" not in g, g)
        check("dance guard: it still says to do what the refusal says and to call the branch poem",
              "do what the refusal says" in g and "call the branch poem" in g, g)
    finally:
        shutil.rmtree(m.root, ignore_errors=True)
    m = Dance(ns)
    try:
        # show_command with a hold: the pane ends on the release file the runner touches after its hold, not a sleep
        calls = []
        m.launch_eph = lambda name, argv, cwd=None, out=None: (calls.append(("launch", name, argv)), os.makedirs(m.root, exist_ok=True))
        m.focus = lambda *a, **k: None
        m.hold = lambda base: calls.append(("hold", base))
        flag = os.path.join(m.root, "pane-nightly")

        def fake_wait(cond, timeout, step=1.5):
            if not os.path.exists(flag + ".shown"):
                open(flag + ".shown", "w").close()   # the pane's script says its output is complete
            calls.append(("wait", os.path.exists(flag + ".release")))
            return True
        m.wait_for = fake_wait
        m.show_command("claude", "nightly", "echo hi", hold=sl.RESULT_HOLD)
        cmd = [c for c in calls if c[0] == "launch"][0][2][-1]
        order = [c for c in calls if c[0] != "launch"]
        check("dance pane: with a hold the pane's shell ends on a release wait, not a sleep",
              "release" in cmd and "sleep 4" not in cmd and cmd.startswith("echo hi; touch "), cmd)
        check("dance pane: the runner holds after the output is shown, then touches the release, and the pane is not "
              "released before the hold", order[0] == ("wait", False) and order[1] == ("hold", sl.RESULT_HOLD)
              and os.path.exists(flag + ".release"), str(order))
        calls.clear()
        m.show_command("claude", "plain", "echo hi")
        check("dance pane: without a hold the old fixed sleep is unchanged",
              [c for c in calls if c[0] == "launch"][0][2][-1] == "echo hi; sleep 4")
    finally:
        shutil.rmtree(m.root, ignore_errors=True)


def stage_offline_checks(check, ns):
    """The stage (`--stage`): the viewer types, the runner builds and holds. Everything here runs on fakes: no tmux,
    no model, no sandbox beyond the temp dir the Dance object makes."""
    import contextlib
    import io
    import subprocess

    def rig(stage=True):
        d = Dance(argparse_ns(ns, stage=stage, pace=0.0))
        d.repo = REPO
        calls, sends, launches = [], [], []
        d.tmux = lambda *a, **k: (calls.append(a), subprocess.CompletedProcess(a, 0, "", ""))[1]
        d.send = lambda name, text: sends.append((name, text))
        d.launch = lambda name, argv, cwd=None, out=None: (launches.append((name, list(argv), cwd)), d.panes.add(name))[1]
        d.wait_idle = lambda *a, **k: True
        d.panes_of = {"status": "%1", "claude": "%2", "codex": "%3"}
        d.claude_bin, d.codex_bin = "/x/claude", "/x/codex"
        d.shared = {"err": None}
        nudged = []
        d.start_nudge = lambda: (nudged.append(1), setattr(d, "nudge_up", True))[1]
        d.keep_guard_hit = lambda name, hits: None  # the older trip_guard checks never write under the process HOME
        return d, calls, sends, launches, nudged

    def quiet(fn, *a):
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return fn(*a)

    # -- names: readable, and nothing that matches names can mistake them for a command
    import re as _re
    for n in (Dance.CLAUDE_PANE, Dance.CODEX_PANE):
        check("stage: the session name %r is a valid bus address and a plain tmux name" % n,
              session_bus.as_address(n, 1795190000) == "%s:1795190000" % n and _re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", n) is not None)
    check("stage: the dance's two sessions are named claude and codex, the suite's rows keep cA/cB/xA/xB",
          (Dance.CLAUDE_PANE, Dance.CODEX_PANE) == ("claude", "codex") and sl.Live.pane_pair("claude") == ("cA", "cB")
          and sl.Live.pane_pair("codex") == ("xA", "xB"))
    pl = "16:01  nudged claude (claude:0.0) [1/30 this hour]\n16:02  nudged codex (codex:0.0) [1/30 this hour]\n"
    pulled = pl + "16:03  nudged codex (codex:0.0, codex pull) [2/30 this hour]\n"
    check("stage: count_nudges counts a wake-up of `codex` and never its pull line (whose agent word is also codex)",
          count_nudges(pl, "codex") == 1 and count_nudges(pulled, "codex") == 1 and count_nudges(pulled, "claude") == 1)
    check("stage: pull_problem names the codex session on a pull line and is silent without one",
          "codex" in (pull_problem(pulled, ("claude", "codex")) or "") and pull_problem(pl, ("claude", "codex")) is None
          and pull_problem(pulled, ("claude",)) is None)
    argv = nudge_argv(REPO, (Dance.CLAUDE_PANE, Dance.CODEX_PANE))
    check("stage: the loop is pointed only at the two sessions by their new names", argv[argv.index("--only") + 1] == "claude" and argv[-1] == "codex")
    d, calls, sends, launches, _n = rig(stage=False)
    try:
        check("stage: default_focus shows the dance's own sessions (pane_pair is the dance's)",
              d.pane_pair("claude")[0] == "claude" and d.pane_pair("codex")[0] == "codex")
        check("stage: without --stage nothing of the stage is on (the strict dance is unchanged)",
              not d.stage and d.FEATURES is FEATURES and d.CHAPTERS is CHAPTERS and d.proj == os.path.join(d.root, "proj")
              and len(d.build_plan()) == 11)
        d.default_focus()
        try:
            quiet(d.trip_guard, "claude", ["name"])
            ended = False
        except sl.Abort:
            ended = True
        check("stage: NEGATIVE control, the automated dance still ends the run on a guard hit",
              ended and d.stopping and d.guard_tripped and d.aborted
              and sum(1 for c in calls if c[0] == "respawn-pane" and c[-1] == "exec sleep 86400") == 3, str(calls))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- the plan and the tables
    d, calls, sends, launches, nudged = rig()
    try:
        check("stage: the plan is the install, the setup, memory, exit and remember scenes, the uninstall, then the isolation check",
              d.build_plan() == [(f, "both") for f in ("install", "setup", "memory", "exit", "remember", "uninstall", "realdirs")], str(d.build_plan()))
        check("stage: every stage scene has a card title with no dash, no jargon and at most 8 words (sl.title_problems)",
              all(not sl.title_problems(v) for v in d.CHAPTERS.values()) and d.CHAPTERS["memory"] == CHAPTERS["memory"]
              and set(STAGE_SCENES + ("realdirs",)) == set(d.CHAPTERS) and STAGE_KEPT == ("setup", "memory", "exit", "remember"),
              str(d.CHAPTERS))
        check("stage: it records only the install, the uninstall and the isolation check (no scene row to fake a pass)",
              [f for f, _t, _s in d.FEATURES] == ["install", "uninstall", "realdirs"])
        check("stage: the agents live in the shared scope the memory scene needs",
              d.proj == os.path.join(d.home, "scopes", "shared-app"), d.proj)

        # -- launch: idle sessions, the real loop, the window kept at its size, a fresh session on exit
        quiet(d.launch_stage)
        names = [l[0] for l in launches]
        cl = next(l for l in launches if l[0] == "claude")
        cx = next(l for l in launches if l[0] == "codex")
        check("stage: launch_stage starts exactly the two sessions, in the project folder", names == ["claude", "codex"]
              and cl[2] == d.proj and cx[2] == d.proj, str(names))
        shell_rc = open(os.path.join(d.root, "stage-zdot", ".zshrc")).read()
        check("stage: NO first prompt is typed by the runner and no agent is launched (each session is the plain sandbox shell script; "
              "the agent functions in its rc carry no `--` prompt, argv ends on its flags)",
              all(l[1] == ["sh", d.stage_shell_script()] for l in launches) and not any("READY" in a for l in launches for a in l[1])
              and "--" not in d.claude_pane_argv(None, "claude") and d.claude_pane_argv(None, "claude")[-1] == "Skill"
              and d.codex_pane_argv()[-2:] == ["-c", "model_reasoning_effort=low"] and "READY" not in shell_rc,
              "%s | %s" % (launches, shell_rc))
        check("stage: the claude function in the shell carries the Claude session's readable name",
              "-n claude" in shell_rc.split("claude() {")[1].split("\n")[0])
        check("stage: the runner sends no keys at all while launching", not sends and not any(c[0] == "send-keys" for c in calls), str(calls))
        check("stage: launch_stage starts no bus_nudge loop and no agent (the loop starts after the install, in run_stage)",
              nudged == [] and not d.nudge_up and not any("/x/codex" in " ".join(l[1]) or "/x/claude" in " ".join(l[1]) for l in launches))
        for n in ("claude", "codex"):
            tgt = "=%s:" % n
            check("stage: %s's window keeps its size whatever size a terminal attaches with" % n,
                  ("set", "-w", "-t", tgt, "window-size", "manual") in calls
                  and ("resize-window", "-t", tgt, "-x", str(sl.INNER_W), "-y", str(sl.INNER_H)) in calls, str(calls))
        hooks = [c for c in calls if c[0] == "set-hook"]
        check("stage: an agent that exits is started again in its own pane (remain-on-exit plus a pane-died hook on THOSE panes only)",
              len(hooks) == 2 and all(h[1] == "-p" and h[4] == "pane-died" and "respawn-pane -t #{hook_pane}" in h[5] for h in hooks)
              and {h[3] for h in hooks} == {"=claude:", "=codex:"}
              and ("set", "-w", "-t", "=claude:", "remain-on-exit", "on") in calls, str(hooks))
        shsh = d.stage_shell_script()
        zrc = open(os.path.join(d.root, "stage-zdot", ".zshrc")).read()
        check("stage: an exited agent's pane drops to a plain shell, never to the agent again (the hook names the shell script, no agent argv)",
              all(shsh in h[5] and "/x/codex" not in h[5] and "/x/claude" not in h[5] and "respawn-pane -t #{hook_pane}" in h[5] for h in hooks),
              str([h[5] for h in hooks]))
        check("stage: that shell's rc defines `claude` and `codex` as the SAME argv the stage started them with, run in the scope folder",
              ("codex() { ( cd %s && %s \"$@\" ); }" % (shlex.quote(d.proj), " ".join(shlex.quote(x) for x in d.codex_pane_argv()))) in zrc
              and ("claude() { ( cd %s && %s \"$@\" ); }" % (shlex.quote(d.proj), " ".join(shlex.quote(x) for x in d.claude_pane_argv(None, "claude")))) in zrc
              and "-m" in d.codex_pane_argv() and "model_reasoning_effort=low" in zrc, zrc)
        # the pane-died hook's run-shell must never fail: tmux prints a failing run-shell's command across the pane
        for h in hooks:
            body = h[5][len('run-shell -b "'):-1].replace("sleep 0.5; ", "").replace("#{hook_pane}", "%9")
            body = body.replace(shlex.quote(d.tmux_bin), "/usr/bin/false")
            r = subprocess.run(["sh", "-c", body], capture_output=True, text=True)
            check("stage: the pane-died hook for %s cannot fail or print (its respawn failing, a pane already respawned or gone, is silent rc 0)" % h[3],
                  "/usr/bin/false" in body and r.returncode == 0 and r.stdout == "" and r.stderr == "", "%s rc=%s %r" % (body, r.returncode, r.stderr))
        # what the pane shows before the person types the name: the same argv as the function, the sandbox root as "$SB"
        for nm, argv in (("claude", d.claude_pane_argv(None, "claude")), ("codex", d.codex_pane_argv())):
            shown = open(os.path.join(d.root, "stage-fn-%s.txt" % nm)).read()
            body = shown.split("\n", 2)[2].replace(" \\\n", " ").replace('"$SB"', d.root).replace('"$REAL_HOME"', os.path.expanduser("~"))
            check("stage: the text shown for `%s` expands (\"$SB\" is the sandbox root) to exactly the function's argv, in the scope folder" % nm,
                  shlex.split(body) == ["%s()" % nm, "{", "(", "cd", d.proj, "&&"] + argv + ["$@", ")", "}"]
                  and all(len(ln) <= 80 for ln in shown.splitlines()) and ("SB=%s" % shlex.quote(d.root)) in shown
                  and ("SB=%s" % shlex.quote(d.root)) in zrc, shown)
        # the display never shows the real home folder or the account's name (take 6: the real claude binary's path was on camera)
        real_home, who = os.path.expanduser("~"), getpass.getuser()
        leaks = lambda t: real_home in t or who in t
        saved_bins = (d.claude_bin, d.codex_bin)
        d.claude_bin = os.path.join(real_home, ".local", "share", "claude", "versions", "2.1.322")
        d.codex_bin = os.path.join(real_home, "bin", "codex")
        try:
            d.stage_shell_script()
            for nm, argv in (("claude", d.claude_pane_argv(None, "claude")), ("codex", d.codex_pane_argv())):
                shown = open(os.path.join(d.root, "stage-fn-%s.txt" % nm)).read()
                body = shown.split("\n", 2)[2].replace(" \\\n", " ").replace('"$SB"', d.root).replace('"$REAL_HOME"', real_home)
                check("stage: the text shown for `%s` has neither the real home folder nor the account's name, and still expands to the function's argv" % nm,
                      not leaks(shown) and '"$REAL_HOME"/' in shown and "REAL_HOME is your home folder" in shown
                      and shlex.split(body) == ["%s()" % nm, "{", "(", "cd", d.proj, "&&"] + argv + ["$@", ")", "}"], shown)
            zrc2 = open(os.path.join(d.root, "stage-zdot", ".zshrc")).read()
            check("stage: the rc defines REAL_HOME (never printed by the shell) beside SB", ("REAL_HOME=%s" % shlex.quote(real_home)) in zrc2)
            check("stage: NEGATIVE control, a shown text with the real home folder or the account's name fails the same test",
                  leaks("%s() { ( %s/.local/share/claude )" % ("claude", real_home)) and leaks("# user %s" % who))
        finally:
            d.claude_bin, d.codex_bin = saved_bins
            d.stage_shell_script()
        lh = tempfile.mkdtemp(prefix="sn-launcher-", dir=d.root)
        rel = os.path.join(lh, "releases", "1.0.0-triple", "bin")
        os.makedirs(rel)
        real_bin = os.path.join(rel, "codex")
        with open(real_bin, "w") as fh:
            fh.write("\x7fELF-not-a-script\n")
        os.chmod(real_bin, 0o755)
        os.makedirs(os.path.join(lh, ".local", "bin"))
        check("stage: with no launcher on the home the resolved path is kept (nothing changes on such a machine)",
              stable_launcher(real_bin, "codex", lh) == real_bin and stable_launcher(None, "codex", lh) is None)
        os.symlink(real_bin, os.path.join(lh, ".local", "bin", "codex"))
        check("stage: a launcher that resolves to the same binary is what the shown function starts (the release path stays off screen)",
              stable_launcher(real_bin, "codex", lh) == os.path.join(lh, ".local", "bin", "codex"))
        other = os.path.join(rel, "other")
        shutil.copy(real_bin, other)
        check("stage: NEGATIVE control, a launcher that resolves to a different binary is not used",
              stable_launcher(other, "codex", lh) == other)
        if shutil.which("zsh"):
            zenv = {"HOME": d.root, "ZDOTDIR": os.path.join(d.root, "stage-zdot"), "PATH": "/usr/bin:/bin", "TERM": "dumb"}
            def zshell():
                return subprocess.run(["zsh", "-d", "-i", "-c", "true"], env=zenv, capture_output=True, text=True, timeout=30).stdout
            quiet_first = zshell()
            for nm in ("claude", "codex"):
                open(os.path.join(d.root, "stage-show-%s" % nm), "w").close()
            first, second = zshell(), zshell()  # no tmux on this PATH: a shell that cannot tell its pane shows both, once
            check("stage: after the install each pane's shell shows what typing its name runs, once (later shells stay quiet)",
                  quiet_first == "" and "claude() {" in first and "codex() {" in first and second == ""
                  and not os.path.exists(os.path.join(d.root, "stage-show-claude")), repr((quiet_first, first, second)))
        else:
            print("skip stage: the shell's on-screen function text needs zsh (not found)")
        with open(shsh) as fh:
            shtext = fh.read()
        check("stage: the shell runs under the agent's own sandbox env (env -i, ZDOTDIR, CODEX_HOME), with the pane's TMUX kept",
              "env -i" in shtext and "ZDOTDIR=" in shtext and "CODEX_HOME=" in shtext and 'TMUX_PANE="$TMUX_PANE"' in shtext
              and "/bin/zsh -d -i" in shtext, shtext)
        fk = tempfile.mkdtemp(prefix="sn-fk-", dir=d.root)
        fakes = {}
        for n in ("claude", "codex"):
            fakes[n] = os.path.join(fk, n)
            with open(fakes[n], "w") as fh:
                fh.write("#!/bin/sh\necho FAKE-%s-RAN \"$CODEX_HOME\" \"$@\"\n" % n)
            os.chmod(fakes[n], 0o755)
        d.claude_bin, d.codex_bin = fakes["claude"], fakes["codex"]
        shsh = d.stage_shell_script()
        if os.path.exists("/bin/zsh"):
            r = subprocess.run(["sh", shsh], input="codex\nclaude\nexit\n", capture_output=True, text=True, timeout=60, cwd=fk)
            check("stage: typing `codex` in that shell starts the same sandboxed Codex (its CODEX_HOME and flags), and `claude` the Claude",
                  "FAKE-codex-RAN %s --no-daemon" % d.codex_dir in r.stdout and "model_reasoning_effort=low" in r.stdout
                  and "FAKE-claude-RAN" in r.stdout and "--add-dir" in r.stdout, r.stdout + r.stderr)
            r2 = subprocess.run(["sh", shsh], input="exit\n", capture_output=True, text=True, timeout=60, cwd=fk)
            check("stage: NEGATIVE control, the shell starts no agent by itself", "FAKE-" not in r2.stdout, r2.stdout)
        d.claude_bin, d.codex_bin = "/x/claude", "/x/codex"
        gnaps, gstat = [], []
        gsv = (d.nap, d.write_status, d.pace)
        d.nap = lambda secs: gnaps.append(secs)
        d.write_status = lambda **kw: gstat.append(kw)
        d.pace = 0.0
        d.gate_hold()
        d.nap, d.write_status, d.pace = gsv
        check("stage: a command is held STAGE_CMD_HOLD (10 naps of 0.25 s = 2.5 s) before its gate opens, even at pace 0, with cmd_hold on in the status and off after",
              STAGE_CMD_HOLD == 2.5 and gnaps == [0.25] * 10 and gstat == [{"cmd_hold": True}, {"cmd_hold": False}], str((gnaps, gstat)))
        check("stage: the status pane takes the keys (a bare attach lands there)", ("select-pane", "-t", "%1") in calls)
        n_note = d.stage_note()
        check("stage: the status line names the stage, both attach lines and how to quit, in the 180 columns it has",
              "STAGE" in n_note and "attach -t claude" in n_note and "attach -t codex" in n_note and "tmux -L sn-watch" in n_note
              and "q: quit" in n_note and len(STAGE_RETAKE) + len(" (username, home). ") + len(n_note) <= sl.WATCH_W, "%d %s" % (len(n_note), n_note))
        check("stage: the status note is set when the sessions are up", d.status_log and d.status_log[-1].get("note") == n_note)
        # -- F: each agent's install and uninstall run in ITS OWN pane, as a script, never as keystrokes
        def fake_drive(pane, rcdir, n, timeout, ended=None):
            for i in range(n):
                with open(os.path.join(rcdir, str(i)), "w") as fh:
                    fh.write("0\n")
            return True
        d.drive_script, d.hold, d.seed_and_login = fake_drive, (lambda *a, **k: None), (lambda key: None)
        d.env_write_source = lambda path: open(path, "w").close()
        d.deferred_key = None
        del calls[:]
        inst = quiet(d.scene_install_stage)
        resp = [c for c in calls if c[0] == "respawn-pane"]
        texts = []
        for c in resp:
            wrapper = c[-1]
            texts.append(open(wrapper[:-len(".run.sh")]).read())
        check("stage: the install runs as two scripts respawned into the two panes, Claude's in the claude pane, Codex's in the codex pane",
              inst[0] == PASS and [c[3] for c in resp] == ["=claude:", "=codex:"] and all(c[:3] == ("respawn-pane", "-k", "-t") for c in resp)
              and all(c[-1].endswith(".run.sh") for c in resp), str((inst, resp)))
        check("stage: each pane's script holds its own agent's install, then the environment file shown (cat), then the render for THAT agent only",
              len(texts) == 2 and "--claude" in texts[0] and "--codex" not in texts[0] and "--target claude" in texts[0] and "--target codex" not in texts[0]
              and "--codex" in texts[1] and "--claude" not in texts[1] and "--target codex" in texts[1] and "--target claude" not in texts[1]
              and all("environment.md" in t and t.index("cat") < t.index("environment_render") for t in texts), str(texts))
        groups = d.stage_install_groups()
        check("stage: the per-target renders are env_apply's both-target apply (the same argv less `--target`; the two targets are the renderer's own)",
              all(a[a.index("apply") + 1:a.index("apply") + 3] == ["--target", t] for t, a in
                  ((g[0], g[1][2][1][1:]) for g in groups))
              and all([x for x in g[1][2][1][1:] if x not in ("--target", g[0])] == sl.Live.ENV_RENDER_ARGS for g in groups)
              and {g[0] for g in groups} == set(__import__("environment_render").TARGETS), str(groups))
        check("stage: both installs carry the same --bin-dir, and the file is filled in once, before the first `cat`",
              all(g[1][0][1][-2:] == ["--bin-dir", d.bin] for g in groups) and groups[0][2] and list(groups[0][2]) == [1] and groups[1][2] is None)
        check("stage: both scripts are the gated ones (each command waits for its .go) and the shell they replace is not typed into",
              all(".go" in t for t in texts) and not any(c[0] == "send-keys" for c in calls) and not sends, str(calls))
        check("stage: the install leaves a show-once marker for each pane (the shells that start after it show what their name runs)",
              all(os.path.exists(os.path.join(d.root, "stage-show-%s" % nm)) for nm in ("claude", "codex")))
        check("stage: a finished install stops no script (nothing is killed after a pass)",
              not any(c[0] == "respawn-pane" and c[-1] == "exec sleep 86400" for c in calls))
        del calls[:]
        real_drive = d.drive_script
        d.drive_script = lambda pane, rcdir, n, timeout, ended=None: False  # the install timed out in the first pane
        quiet(d.scene_install_stage)
        d.drive_script = real_drive
        kills = [c for c in calls if c[0] == "respawn-pane" and c[-1] == "exec sleep 86400"]
        check("stage: an install that did not finish stops the script in BOTH panes (before the redaction, so tee cannot append raw output after it)",
              [c[3] for c in kills] == ["=claude:", "=codex:"], str(calls))
        del calls[:]
        d.uninstall_state = lambda: {"links": ["x"], "launcher": True, "hooks": 1, "blocks": 1, "data": "h"}
        d.stop_inner = lambda: calls.append(("stop_inner",))
        states = iter([{"links": ["x"], "launcher": True, "hooks": 1, "blocks": 1, "data": "h"},
                       {"links": [], "launcher": False, "hooks": 0, "blocks": 0, "data": "h"}])
        d.uninstall_state = lambda: next(states)
        d.launchctl_lines = lambda: []
        real_repo_kept, d.repo = d.repo, os.path.join(d.root, "repo")
        os.makedirs(d.repo, exist_ok=True)
        d.stage_redact = lambda cmds: calls.append(("redact",))
        d.stage_leave = lambda: calls.append(("leave",))
        uni = quiet(d.scene_uninstall_stage)
        d.repo = real_repo_kept
        resp = [c for c in calls if c[0] == "respawn-pane"]
        utexts = [open(c[-1][:-len(".run.sh")]).read() for c in resp]
        import inspect
        stage_src = "".join(inspect.getsource(getattr(Dance, n)) for n in (
            "run_stage", "launch_stage", "stage_agent", "stage_scene", "stage_pane_script", "scene_install_stage",
            "scene_uninstall_stage", "stage_shell_script", "stage_script_cmd", "stage_poll_busy", "stage_busy", "trip_guard", "await_clean"))
        check("stage: NO key is sent by any code the stage runs (no send-keys, no send(), no typed text anywhere in it)",
              "send-keys" not in stage_src and ".send(" not in stage_src and "send_keys" not in stage_src)
        gd = tempfile.mkdtemp(prefix="sn-end-", dir=d.root)
        open(os.path.join(gd, "done"), "w").close()
        gsv2 = (d.tmux, d.hold, d.nap)
        d.tmux, d.hold, d.nap = (lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")), (lambda *a, **k: None), (lambda *a, **k: None)
        alive_ret = d.drive_script("claude", gd, 0, 5, ended=lambda: True)
        d.tmux, d.hold, d.nap = gsv2
        check("stage: a script that ends in a pane that outlives it is seen as ended by its own marker (the session is still there)", alive_ret is True)
        check("stage: after the agents exit, the uninstall runs the same way, the Claude uninstall in the claude pane and the Codex one in the codex pane, then the sessions end",
              uni[0] == PASS and [c[3] for c in resp] == ["=claude:", "=codex:"] and len(utexts) == 2
              and "--uninstall" in utexts[0] and "--claude" in utexts[0] and "--codex" not in utexts[0]
              and "--uninstall" in utexts[1] and "--codex" in utexts[1] and "--claude" not in utexts[1]
              and not any(c[0] == "send-keys" for c in calls) and not sends, str((uni, calls)))
        names = [c[0] for c in calls]
        check("stage: the uninstall stops the panes first and redacts after (as the install does), and takes the pane-died hooks off before it kills them",
              names[-3:] == ["set-hook", "stop_inner", "redact"] and names.count("set-hook") == 2
              and [c for c in calls if c[0] == "set-hook"] == [("set-hook", "-u", "-p", "-t", "=claude:", "pane-died"),
                                                              ("set-hook", "-u", "-p", "-t", "=codex:", "pane-died")], str(calls))

        # -- a scene: the card, Enter, the viewer types, Enter; nothing sent, read or checked
        d.panes_of = {}  # the guard and focus are not what this part is about
        presses = []
        def nap(secs):
            presses.append(1)
            d.enter_pending = True
        d.nap = nap
        d.panes_of = {"status": "%1", "claude": "%2", "codex": "%3"}
        d.default_focus = lambda: None
        d.guard = lambda throttle=False: None
        n0 = len(d.status_log)
        quiet(d.stage_scene, "memory")
        phases = [(st["phase"], st.get("id"), st.get("title")) for st in d.status_log[n0:]]
        order = [p[0] for i, p in enumerate(phases) if i == 0 or p[0] != phases[i - 1][0]]
        check("stage: a scene shows its card, runs while the viewer types, and ends on the second Enter (two presses)",
              len(presses) == 2 and order == ["title", "running", "result"]
              and phases[0][2] == CHAPTERS["memory"] and d.status_log[-1]["result"] == "DONE", str(phases))
        check("stage: a scene types nothing into an agent pane and records no verdict",
              not sends and not any(c[0] == "send-keys" for c in calls) and not d.results, "%s %s" % (sends, d.results))
        check("stage: the scene's status keeps the stage note (so the attach lines stay on screen)", d.status_log[-1].get("note") == n_note)
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- a guard hit while staged: blank the agent halves, mark the retake, go on
    d, calls, sends, launches, nudged = rig()
    try:
        d.focused = {"claude": "claude", "codex": "codex"}
        d.panes |= {"claude", "codex"}
        quiet(d.trip_guard, "claude", ["username"])
        blanked = [c[3] for c in calls if c[0] == "respawn-pane"]
        check("stage: a guard hit does not end the run (no abort, not stopping, the status file still live)",
              not d.stopping and not d.guard_tripped and not d.aborted and d.stage_hit == "username")
        check("stage: it blanks the two agent halves and never the status pane (which takes the keys)",
              sorted(blanked) == ["%2", "%3"], str(calls))
        check("stage: the status line says `guard hit: retake this scene`, with the classes and never the text",
              d.status_log[-1]["note"].startswith(STAGE_RETAKE) and "username" in d.status_log[-1]["note"], str(d.status_log[-1]))
        try:
            with open(os.path.join(d.logs, "clean-panes.txt")) as fh:
                runlog = fh.read()
        except OSError:
            runlog = ""
        check("stage: the run log says it too", STAGE_RETAKE in runlog, runlog)
        shown = []
        d.focus = lambda cli, name: shown.append((cli, name))
        d.default_focus()
        check("stage: while a hit is unresolved the sessions are not shown again", shown == [], str(shown))
        d.stage_checked = 0.0
        d.stage_clean = lambda: False
        quiet(d.guard)
        check("stage: NEGATIVE control, with the sessions still showing it, the halves stay blank", d.stage_hit == "username" and shown == [])
        d.stage_checked = 0.0
        d.stage_clean = lambda: True
        quiet(d.guard)
        check("stage: once both sessions are clean the sessions are shown again and the mark is cleared",
              d.stage_hit is None and ("claude", "claude") in shown and ("codex", "codex") in shown, str(shown))
        hit_capture = {"%s" % n: "" for n in ("claude", "codex")}
        d2, calls2, _s, _l, _n2 = rig()
        d2.needles = [("name", __import__("re").compile("zzqq"))] if False else d2.needles
        d2.tmux = lambda *a, **k: subprocess.CompletedProcess(a, 0, "private zzqq here" if a[0] == "capture-pane" else "", "")
        d2.needles = sl.screen_needles(["/srv/zzqq"], ["zzqq"], [], [], [], [])
        check("stage: stage_clean reads each session's screen and scrollback with the guard's own needles",
              d2.stage_clean() is False)
        d2.tmux = lambda *a, **k: subprocess.CompletedProcess(a, 0, "nothing here", "")
        check("stage: stage_clean is true on clean sessions", d2.stage_clean() is True)
        shutil.rmtree(d2.root, ignore_errors=True)
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- a stage guard hit keeps the pane's text in a PRIVATE file, and nothing of the term reaches a screen or a log
    d, calls, sends, launches, nudged = rig()
    del d.keep_guard_hit  # this block exercises the real writer (the rig stubs it), under a temp HOME
    saved_home = os.environ.get("HOME")
    ghome = tempfile.mkdtemp(prefix="sn-guardhit-")
    try:
        os.environ["HOME"] = ghome
        terms = os.path.join(ghome, "terms.txt")
        with open(terms, "w") as fh:
            fh.write("# comment\nfirstterm\n\n!allowed phrase\nw:Wordy\nplantedterm\n")
        spec = sl.load_leak_spec(terms)
        d.needles = sl.screen_needles([], [], [], spec[0], spec[2], spec[1])
        d.leak_terms_path = terms
        pane_text = "line one\nsomething PLANTEDTERM here\nCodex resume abc"
        hits, srcs = sl.screen_hit_scan(pane_text, d.needles)
        d.last_hit = (pane_text, srcs)
        d.focused = {"claude": "claude", "codex": "codex"}
        d.panes |= {"claude", "codex"}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            d.trip_guard("codex", hits)
        gdir = sl.guard_hits_dir(ghome)
        files = sorted(os.listdir(gdir)) if os.path.isdir(gdir) else []
        body = open(os.path.join(gdir, files[0])).read() if files else ""
        check("stage guard hit: the hit is a leak term and the pane text and class are kept in one file",
              hits == ["leak term"] and len(files) == 1 and pane_text in body and "classes: leak term" in body, str((hits, files)))
        check("stage guard hit: the file is 0600 and its directory 0700",
              bool(files) and oct(os.stat(os.path.join(gdir, files[0])).st_mode & 0o777) == "0o600" and oct(os.stat(gdir).st_mode & 0o777) == "0o700")
        check("stage guard hit: the source is the needle class and the 0-based terms file line (plantedterm is line 5), not the term",
              "needle class terms, index 1, terms file line 5 (0-based)" in body, body)
        with open(os.path.join(d.logs, "clean-panes.txt")) as fh:
            runlog = fh.read()
        shown = out.getvalue() + err.getvalue() + runlog + json.dumps(d.status_log)
        check("stage guard hit: NEGATIVE control, the term and the pane text reach no stdout, stderr, run log or status line",
              "plantedterm" not in shown.lower() and "something" not in shown and "guard hit detail kept in" in runlog and files[0] in runlog, shown)
        user = os.path.basename(os.path.expanduser("~")) or "?"
        check("stage guard hit: NEGATIVE control, the logged path is ~-relative: neither the home nor the user name is in the run log or stderr",
              "guard hit detail kept in ~/" in runlog and ghome not in shown and "/Users/" not in runlog
              and (user in ("?", "") or user.lower() not in (runlog + err.getvalue()).lower()), runlog)
        # the isolation scan reads the state home; the guard-hit file (whose pane text shows the run root) must be outside it
        rootname = os.path.basename(d.root)
        pane2 = "prompt %s$ ls\n" % d.root
        p2 = sl.write_guard_hit(pane2, ["home"], {}, "claude", rootname, None, home=ghome)
        found = sl.scan_for_sandbox(ghome, [rootname, "tok"], 0)
        gd = os.path.realpath(sl.guard_hits_dir(ghome))
        under = [r for r in sl.scan_roots(ghome) if gd == os.path.realpath(r) or gd.startswith(os.path.realpath(r) + os.sep)]
        check("stage guard hit: a guard-hit file naming the run root is not found by the isolation scan, and its dir is under no scan root",
              bool(p2) and rootname in open(p2).read() and found == [] and under == [], str((found, under)))
        # a raising writer still blanks the panes and never propagates
        d.keep_guard_hit = lambda name, hits: (_ for _ in ()).throw(UnicodeEncodeError("utf-8", "x", 0, 1, "boom"))
        calls.clear()
        out3, err3 = io.StringIO(), io.StringIO()
        raised = None
        try:
            with contextlib.redirect_stdout(out3), contextlib.redirect_stderr(err3):
                d.trip_guard("claude", ["username"])
        except Exception as e:
            raised = e
        check("stage guard hit: a raising writer is caught (class name noted) and the panes are still blanked",
              raised is None and sum(1 for c in calls if c[0] == "respawn-pane") == 2 and "UnicodeEncodeError" in err3.getvalue(),
              str((raised, err3.getvalue())))
        del d.keep_guard_hit
        wl = sl.screen_hit_scan("a Wordy day", d.needles)
        check("stage guard hit: a `w:` word entry maps to its own terms file line (4)",
              sl.terms_file_line(terms, "words", wl[1]["leak term"][1]) == 4, str(wl))
    finally:
        if saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved_home
        shutil.rmtree(ghome, ignore_errors=True)
        shutil.rmtree(d.root, ignore_errors=True)

    # a direct run: the older trip_guard checks (rig stubs the writer) leave nothing under the process HOME
    d, calls, sends, launches, nudged = rig()
    h4 = tempfile.mkdtemp(prefix="sn-guardhit-direct-")
    saved_home = os.environ.get("HOME")
    try:
        os.environ["HOME"] = h4
        quiet(d.trip_guard, "claude", ["username"])
        check("stage: a trip_guard in the rig writes no guard-hit file under HOME", not os.path.exists(sl.guard_hits_dir(h4)))
    finally:
        if saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved_home
        shutil.rmtree(h4, ignore_errors=True)
        shutil.rmtree(d.root, ignore_errors=True)

    # -- follow-ups to the review of the stage: hits reach the film, the end waits, the status pane, history, excludes
    d, calls, sends, launches, nudged = rig()
    try:
        d.panes |= {"claude", "codex"}
        d.cur["id"] = "poem"
        quiet(d.trip_guard, "claude", ["username"])
        st = d.status_log[-1]
        check("stage: a guard hit is in the status file (count and the scene it landed in), for the film to read",
              st.get("guard_hits") == 1 and st.get("guard_scenes") == ["poem"], str(st))
        d.cur["id"] = "guard"
        quiet(d.trip_guard, "codex", ["home"])
        check("stage: ...and it persists and grows across later status writes",
              (d.write_status(note="x"), d.status_log[-1].get("guard_scenes"))[1] == ["poem", "guard"], str(d.status_log[-1]))

        # the end waits for a clean screen
        d.stage_hit = "username"
        waits = []
        def nap_clear(secs):
            waits.append(d.status_log[-1].get("note"))
            d.stage_hit = None
        d.nap = nap_clear
        quiet(d.await_clean)
        check("stage: with a hit unresolved the end waits, and the status line says why",
              len(waits) == 1 and "WAITS FOR A CLEAN SCREEN" in (waits[0] or "") and "username" in waits[0], str(waits))
        check("stage: ...then the stage note comes back", d.status_log[-1].get("note") == d.stage_note())
        waits.clear()
        quiet(d.await_clean)
        check("stage: NEGATIVE control, with no hit the end does not wait", waits == [])
        d.stage_hit = "username"
        d.stopping = True
        d.nap = lambda secs: waits.append("napped")
        quiet(d.await_clean)
        check("stage: NEGATIVE control, a run that is stopping does not wait on a hit", waits == [])
        d.stopping = False
        d.stage_hit = None
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        order = []
        d.need_both = lambda: None
        d.do = lambda fid, cli, fn: (order.append("do:" + fid), d.results.append({"feature": fid, "title": "t", "cli": cli, "status": PASS, "detail": "", "evidence": None}))[1]
        d.prepare = lambda: None
        d.launch_stage = lambda: None
        d.stage_scene = lambda fid: None
        d.await_clean = lambda: order.append("await_clean")
        d.stop_nudge = lambda: order.append("stop_nudge")
        quiet(d.run_stage)
        check("stage: the end waits for a clean screen BEFORE the sessions are ended (loop stop and uninstall)",
              order == ["do:install", "await_clean", "stop_nudge", "do:uninstall"], str(order))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        # the sessions ended (the uninstall): a missing session is never "clean", the halves are not shown blank-over-uni
        d.stage_hit = "username"
        d.stage_checked = 0.0
        d.panes.discard("claude")
        d.panes.discard("codex")
        d.stage_clean = lambda: True
        shown = []
        d.focus = lambda cli, name: shown.append((cli, name))
        quiet(d.guard)
        check("stage: with the sessions gone the guard does not call the hit resolved or refocus", d.stage_hit == "username" and shown == [], str(shown))
        # a hit in the install (no sessions yet) cannot be retaken: marked, nothing to wait on
        d.stage_hit = None
        d.cur["id"] = "install"
        quiet(d.trip_guard, "claude", ["username"])
        check("stage: a hit in the install is marked for the film and has no recovery to wait for",
              d.stage_hit is None and d.status_log[-1].get("guard_scenes") == ["install"]
              and "RESTART" in d.status_log[-1]["note"] and STAGE_RETAKE in d.status_log[-1]["note"], str(d.status_log[-1]))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # the status pane is ours: one trip per showing
    d, calls, sends, launches, nudged = rig()
    try:
        d.panes |= {"claude", "codex"}
        d.cur["id"] = "poem"
        quiet(d.trip_guard, "status", ["username"])
        n_resp = sum(1 for c in calls if c[0] == "respawn-pane")
        for _ in range(3):
            quiet(d.trip_guard, "status", ["username"])
        check("stage: a hit in the status pane trips once, not on every pass",
              d.status_log[-1].get("guard_hits") == 1 and sum(1 for c in calls if c[0] == "respawn-pane") == n_resp, str(calls))
        d.stage_checked = time.time()
        quiet(d.guard)  # the (faked) status pane is clean now
        check("stage: ...and the marker clears when the status pane is clean", d.stage_status_hit is None)
        quiet(d.trip_guard, "status", ["username"])
        check("stage: a later showing is a new hit", d.status_log[-1].get("guard_hits") == 2)
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # the re-check clears tmux history itself
    d, calls, sends, launches, nudged = rig()
    try:
        quiet(d.stage_clean)
        seq = [(c[0], c[-1]) for c in calls if c[0] in ("clear-history", "capture-pane")]
        check("stage: stage_clean drops each session's tmux history before it reads it",
              seq == [("clear-history", "=claude:"), ("capture-pane", "=claude:"), ("clear-history", "=codex:"), ("capture-pane", "=codex:")], str(seq))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # the stage folder's own files stay out of git status
    d, calls, sends, launches, nudged = rig()
    try:
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
        d.proj = os.path.join(d.root, "stagefolder")
        os.makedirs(os.path.join(d.proj, ".claude"))
        sl.sh(["git", "init", "-q", "-b", "main", d.proj], d.root, env)
        for rel in ("CLAUDE.md", os.path.join(".claude", "settings.local.json"), "extra-scope-file.txt"):
            with open(os.path.join(d.proj, rel), "w") as fh:
                fh.write("x\n")
        before = sl.sh(["git", "status", "--porcelain"], d.proj, env).stdout
        d.stage_exclude(env)
        after = sl.sh(["git", "status", "--porcelain"], d.proj, env).stdout
        check("stage: (control) the scope's files are untracked before the exclude", "CLAUDE.md" in before and ".claude" in before, before)
        check("stage: the exclude keeps CLAUDE.md, .claude/ and any other file the setup left untracked out of git status", after.strip() == "", after)
        with open(os.path.join(d.proj, "viewer-work.txt"), "w") as fh:
            fh.write("y\n")
        check("stage: NEGATIVE control, the viewer's own new file still shows",
              "viewer-work.txt" in sl.sh(["git", "status", "--porcelain"], d.proj, env).stdout)
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- q or a signal ends a stage normally, with the same teardown
    for label, exc in (("q", sl.Quit("stopped from the status pane (q)")), ("a signal", KeyboardInterrupt("signal 15"))):
        d, calls, sends, launches, nudged = rig()
        try:
            d.need_both = lambda: None
            d.do = lambda fid, cli, fn: d.results.append({"feature": fid, "title": "t", "cli": cli, "status": PASS, "detail": "", "evidence": None})
            d.prepare = lambda: None
            d.launch_stage = lambda: setattr(d, "nudge_up", True)
            d.panes.add(NUDGE_SESSION)
            d.stopped_nudge = False
            real_stop = d.stop_nudge
            d.stop_nudge = lambda: (setattr(d, "stopped_nudge", True), real_stop())[1]
            seen_scenes = []
            def stage_scene(fid, exc=exc):
                seen_scenes.append(fid)
                if len(seen_scenes) == 2:
                    raise exc
            d.stage_scene = stage_scene
            quiet(d.run_stage)
            check("stage: %s in the middle of a scene ends the stage normally (no abort, no failed row), quit marked" % label,
                  seen_scenes == ["setup", "memory"] and d.quit and not d.aborted and all(r["status"] == PASS for r in d.results)
                  and not any(r["feature"] == "uninstall" for r in d.results) and not d.stopped_nudge, str(seen_scenes))
            root = d.root
            kept = quiet(d.teardown, False)
            killed = [c for c in calls if c[:3] == ("kill-session", "-t", "=" + NUDGE_SESSION)]
            check("stage: after %s the teardown stops bus_nudge, kills the sandbox server and removes the sandbox" % label,
                  killed and not d.nudge_up and any(c[0] == "display" for c in calls) and kept is None and not os.path.exists(root), str(calls))
        finally:
            shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        order = []
        d.need_both = lambda: None
        d.do = lambda fid, cli, fn: (order.append("do:" + fid), d.results.append({"feature": fid, "title": "t", "cli": cli, "status": PASS, "detail": "", "evidence": None}))[1]
        d.prepare = lambda: None
        d.launch_stage = lambda: order.append("launch")
        d.stage_scene = lambda fid: order.append("scene:" + fid)
        d.stop_nudge = lambda: order.append("stop_nudge")
        d.start_nudge = lambda: order.append("start_nudge")
        quiet(d.run_stage)
        check("stage: bus_nudge starts after the install and before the first scene; after the kept scenes (the advance past the last) it stops and then the uninstall runs, last of all",
              order == ["launch", "do:install", "start_nudge"] + ["scene:" + f for f in STAGE_KEPT] + ["stop_nudge", "do:uninstall"], str(order))
        check("stage: the uninstall is the dance's own scene (scene_uninstall), run through do() so it is a recorded row",
              d.step_mode is False)
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        d.need_both = lambda: None
        d.do = lambda fid, cli, fn: d.results.append({"feature": fid, "title": "t", "cli": cli, "status": FAIL, "detail": "", "evidence": None})
        try:
            quiet(d.run_stage)
            refused = False
        except sl.Abort:
            refused = True
        check("stage: NEGATIVE control, a failed install stops the stage (no agent is started, no loop; only the two plain shells exist)",
              refused and nudged == [] and all(l[1][0] == "sh" for l in launches))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        d.shared = {"err": "shared scope setup failed: x"}
        try:
            quiet(d.launch_stage)
            refused = False
        except sl.Abort as exc:
            refused = "shared scope" in str(exc)
        check("stage: NEGATIVE control, a shared scope that did not seed refuses the launch loudly", refused and not launches)
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- agents_busy: what the film needs to tell the agents' time from the viewer's
    d, calls, sends, launches, nudged = rig()
    try:
        screens = {"claude": "claude idle\n❯ ", "codex": "codex idle\n› "}
        d.tmux = lambda *a, **k: subprocess.CompletedProcess(
            a, 0, {"capture-pane": screens.get((a[a.index("-t") + 1] if "-t" in a else "").strip("=:"), "")}.get(a[0], "")
            if a[0] == "capture-pane" else ("1795190000\n" if a[0] == "display-message" else ""), "")
        bus = os.path.join(d.root, "bus", "bus.jsonl")
        os.makedirs(os.path.dirname(bus), exist_ok=True)
        d.state_paths = lambda: (bus, os.path.join(d.root, "last-check.json"))
        def put(msgs):
            with open(bus, "w") as fh:
                for m in msgs:
                    fh.write(json.dumps(m) + "\n")
        msg = lambda to, mid="m1", frm="claude": {"id": mid, "ts": time.time(), "from": frm, "to": to, "body": "hi"}
        put([])
        check("agents_busy: both agents at their prompts and nothing coming is False (the viewer's time)", d.stage_busy() is False, d.stage_busy())
        screens["claude"] = "✻ Thinking… (12s · esc to interrupt)\n❯ "
        check("agents_busy: the interrupt hint on Claude's screen is True", d.stage_busy() is True)
        screens["claude"] = "claude idle\n❯ "
        screens["codex"] = "• Working (6s • esc to interrupt)\n› "
        check("agents_busy: the interrupt hint on Codex's screen is True", d.stage_busy() is True)
        screens["codex"] = "codex idle\n› "
        put([msg("codex", frm="claude")])
        check("agents_busy: mail waiting for an idle agent is True (bus_nudge will wake it)", d.stage_busy() is True)
        os.makedirs(os.path.join(os.path.dirname(bus), "seen"), exist_ok=True)
        d.stage_created["codex"] = None
        with open(os.path.join(os.path.dirname(bus), "seen", "codex"), "w") as fh:
            fh.write("m1 %d\n" % session_bus.DELIVERIES)
        check("agents_busy: NEGATIVE control, mail the hook has handed over is no longer waiting", d.stage_busy() is False)
        put([msg("claude", "m2", frm="codex")])
        check("agents_busy: mail for the OTHER session counts as well", d.stage_busy() is True)
        put([msg("claude", "m3", frm="claude")])
        check("agents_busy: NEGATIVE control, a message that is not addressed to either agent is not waiting",
              (put([msg("somebody-else", "m4")]), d.stage_busy())[1] is False)
        d.tmux = lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "can't find session")
        check("agents_busy: a screen that cannot be read is None, never False (the film then never cuts)", d.stage_busy() is None)
        d.tmux = lambda *a, **k: subprocess.CompletedProcess(a, 0, "idle\n\u276f \u203a " if a[0] == "capture-pane" else "1795190000\n", "")
        d.stage_bus_dirs = None
        d.state_paths = lambda: (_ for _ in ()).throw(notes_config.ConfigError("broken sandbox config"))
        said = []
        d.clean_note = lambda text: said.append(text)
        check("agents_busy: an unreadable bus is None, said once in the run log, never False",
              d.stage_busy() is None and d.stage_busy() is None and len(said) == 1 and "ConfigError" in said[0], str(said))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        # false means "both agents show an input box", never "no interrupt hint": the states the film's scene 4 and a crash produce are unknown
        dead = {"claude": "0", "codex": "0"}
        shown = {"claude": "claude idle\n\u276f ", "codex": "codex idle\n\u203a "}
        def fake(*a, **k):
            who = (a[a.index("-t") + 1] if "-t" in a else "").strip("=:")
            if a[0] == "display-message":
                return subprocess.CompletedProcess(a, 0, dead.get(who, "0") if "pane_dead" in a[-1] else "1795190000\n", "")
            return subprocess.CompletedProcess(a, 0, shown.get(who, "") if a[0] == "capture-pane" else "", "")
        d.tmux = fake
        d.stage_mail_pending = lambda: False
        check("agents_busy: both agents showing an input box, nothing coming, is False", d.stage_busy() is False)
        for label, name, text in (("a blank pane (Codex just respawned, nothing drawn)", "codex", ""),
                                  ("a booting banner with no input box", "codex", ">_ OpenAI Codex (v0.174.0)\n\nmodel: gpt-6.2\ndirectory: ~/x\n"),
                                  ("a shell prompt (the agent crashed)", "codex", "user@host ~/proj % "),
                                  ("Claude's welcome with no input box yet", "claude", "Welcome to Claude Code\n")):
            keep = shown[name]
            shown[name] = text
            check("agents_busy: %s is None, never False (the film never cuts on it)" % label, d.stage_busy() is None, str(d.stage_busy()))
            shown[name] = keep
        dead["codex"] = "1"
        check("agents_busy: a dead pane waiting to respawn is None even though its old screen still shows a prompt", d.stage_busy() is None)
        dead["codex"] = "0"
        shown["codex"] = ""
        shown["claude"] = "* Thinking (4s \u00b7 esc to interrupt)\n\u276f "
        check("agents_busy: NEGATIVE control, a running turn is True even when the other pane is blank", d.stage_busy() is True)
        shown["claude"] = "claude idle\n\u276f "
        shown["codex"] = "codex idle\n\u203a " + "\n" * 0
        check("agents_busy: NEGATIVE control, an input box in the last eight lines is idle", d.stage_busy() is False)
        # E: the status states follow the screens in a stage scene (begin_step leaves both "working")
        d.state = {"claude": "working", "codex": "working"}
        shown["claude"] = "claude idle\n\u276f "
        shown["codex"] = "* Thinking (4s \u00b7 esc to interrupt)\n\u203a "
        d.stage_poll_busy(force=True)
        check("stage state: an agent at its prompt reads idle in the status file, a running one stays working",
              d.status_log[-1]["claude"] == "idle" and d.status_log[-1]["codex"] == "working", str(d.status_log[-1]))
        shown["codex"] = "codex idle\n\u203a "
        d.stage_poll_busy(force=True)
        check("stage state: both agents back at their prompts read idle",
              d.status_log[-1]["claude"] == "idle" and d.status_log[-1]["codex"] == "idle")
        shown["claude"] = "* Thinking (4s \u00b7 esc to interrupt)\n\u276f "
        d.stage_poll_busy(force=True)
        check("stage state: NEGATIVE control, an agent that starts a turn again reads working",
              d.status_log[-1]["claude"] == "working" and d.status_log[-1]["codex"] == "idle")
        shown["claude"] = ""
        d.stage_poll_busy(force=True)
        check("stage state: an unreadable screen leaves the state as it was, never invents one",
              d.status_log[-1]["claude"] == "working")
        shown["claude"] = "claude idle\n\u276f "
        # N2: the scene's result goes over an idle state too (the agents sit at their prompts when Enter ends it)
        d.stage, d.watch, d.pace = True, True, 0
        d.state = {"claude": "idle", "codex": "idle"}
        d.end_step("DONE", quick=True)
        check("stage state: a scene ending with both agents idle reads done, not idle",
              d.status_log[-1]["claude"] == "done" and d.status_log[-1]["codex"] == "done", str(d.status_log[-1]))
        d.stage = False
        d.state = {"claude": "idle", "codex": "idle"}
        d.end_step("DONE", quick=False)
        check("stage state: NEGATIVE control, outside a stage an idle state is left as it was",
              d.status_log[-1]["claude"] == "idle", str(d.status_log[-1]))
        shown["codex"] = "\u203a old line from a long reply\n" + "\n".join("reply line %d" % i for i in range(12))
        check("agents_busy: a prompt glyph higher than the last eight lines is not an input box (None)", d.stage_busy() is None)
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        # the wait at a scene's title for the first Enter is the viewer's time: tick() reads the agents then too
        d.panes |= {"claude", "codex"}
        d.stage_busy = lambda: False
        d.stage_polling = False
        n0 = len(d.status_log)
        d.tick()
        check("agents_busy: NEGATIVE control, with no scene open the tick reads nothing", len(d.status_log) == n0)
        d.stage_polling = True
        d.tick()
        check("agents_busy: with a scene open (its title wait included) the tick writes a stamped reading",
              len(d.status_log) == n0 + 1 and d.status_log[-1].get("agents_busy") is False and isinstance(d.status_log[-1].get("agents_busy_at"), float),
              str(d.status_log[n0:]))
        d.panes -= {"claude"}
        d.stage_busy_at = 0.0
        d.tick()
        check("agents_busy: NEGATIVE control, with a session gone the tick reads nothing", len(d.status_log) == n0 + 1)
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        # the scene writes it when it changes, at most once per look, and clears it at the end of the live window
        readings = [True, True, False, None, None]
        d.stage_busy = lambda: readings.pop(0) if readings else False
        times = [0.0]
        real_time = time.time
        time.time = lambda: times[0]
        naps = []
        def nap(secs):
            times[0] += 0.4
            naps.append(1)
            if len(naps) >= 12:
                d.enter_pending = True
        d.nap = nap
        d.panes_of = {"status": "%1", "claude": "%2", "codex": "%3"}
        d.default_focus = lambda: None
        d.guard = lambda throttle=False: None
        polling_at_begin = []
        d.begin_step = lambda *a, **k: polling_at_begin.append(d.stage_polling)
        d.end_step = lambda *a, **k: None
        n0 = len(d.status_log)
        at_write = []
        plain_write = d.write_status
        d.write_status = lambda **kw: ((at_write.append(len(naps)) if "agents_busy" in kw else None), plain_write(**kw))[1]
        try:
            quiet(d.stage_scene, "memory")
        finally:
            time.time = real_time
        seen = [st["agents_busy"] for st in d.status_log[n0:] if "agents_busy" in st]
        check("agents_busy: the readings run through the wait at the scene's title (begin_step) too, and stop after the scene",
              polling_at_begin == [True] and d.stage_polling is False, str(polling_at_begin))
        check("agents_busy: the first reading is written the moment the window opens, before the first wait",
              at_write[:1] == [0], str(at_write))
        steps = [v for i, v in enumerate(seen) if i == 0 or v != seen[i - 1]]
        check("agents_busy: read at the window's first look and then once per second, through the changes, cleared at its end",
              steps == [True, False, None] and seen[-1] is None and len(seen) >= 5, str(seen))
        stamps = [st.get("agents_busy_at") for st in d.status_log[n0:] if st.get("agents_busy") is not None and "agents_busy_at" in st]
        check("agents_busy: every look is stamped with the time it was taken (the film distrusts an old one), and cleared with it",
              stamps and all(isinstance(x, float) for x in stamps) and stamps == sorted(stamps) and d.status_log[-1].get("agents_busy_at") is None, str(stamps))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- the card is parsed, never copied: what --autotype types
    fixture = ("intro\n\nScene 1, Two agents, one setup. words\n  [claude] claude\n  [codex] codex\n  [codex] a long\n    line here\n"
               "\nScene 3, One memory, both agents. nothing\nScene 4, Leave both agents.\n  [claude] /exit\n  [codex] /exit\n")
    check("autotype: a fixture card yields exactly its lines per scene, per pane, in order (a continuation joins its line)",
          stage_card_lines(fixture) == {"setup": [("claude", "claude"), ("codex", "codex"), ("codex", "a long line here")],
                                        "memory": [], "exit": [("claude", "/exit"), ("codex", "/exit")]}, str(stage_card_lines(fixture)))
    for bad_card, why in (("Scene 1, No such title. x\n", "an unknown title"), ("  [claude] early\n", "a line before any scene")):
        try:
            stage_card_lines(bad_card)
            raised = False
        except ValueError:
            raised = True
        check("autotype: NEGATIVE control, %s in the card fails loudly" % why, raised)
    real_lines = stage_card_lines()
    check("autotype: the real card has the lines the film needs, per scene and pane, in order",
          {k: [p for p, _t in v] for k, v in real_lines.items()} == {
              "setup": ["claude", "codex", "claude", "codex"], "memory": ["claude", "claude", "codex", "codex", "codex"],
              "exit": ["claude", "codex"], "remember": ["claude", "codex", "claude", "codex"], "uninstall": ["claude", "codex"]}
          and [t for _p, t in real_lines["setup"][:2]] == ["claude", "codex"] and real_lines["setup"][2][1] == real_lines["setup"][3][1]
          and real_lines["exit"][0][1] == "/exit" == real_lines["uninstall"][1][1] and real_lines["remember"][2][1] == "Where were we?"
          and [t for _p, t in real_lines["memory"]] == [
              "Write hello_world.py that prints a greeting, run it, and commit it.", "/reflect", "$refresh",
              "Write a test for the hello_world.py claude just wrote, run it, commit it, then tell claude on the bus that it's done.", "$reflect"],
          str(real_lines))
    check("autotype: NEGATIVE control, no line the real card types into the codex pane starts with a slash",
          not [t for v in real_lines.values() for p, t in v if p == "codex" and t.startswith("/") and t not in STAGE_CODEX_SLASH], str(real_lines))
    auto_src = "".join(inspect.getsource(getattr(Dance, n)) for n in ("stage_autotype", "stage_wait_ready", "stage_type", "stage_wait_quiet", "stage_line_ready"))
    check("autotype: no prompt text is in the code that types (it all comes from the card file)",
          not any(w in auto_src for w in ("hello_world", "Where were we", "standing rules", "/reflect", "/exit")))

    # -- autotype: a line waits for its pane, goes through bcast's sender, and a stuck line fails loudly
    d, calls, sends, launches, nudged = rig()
    try:
        d.autotype = True
        clock = [1000.0]
        real_time = time.time
        time.time = lambda: clock[0]
        state = {"claude": "busy", "codex": "shell"}
        typed = []
        def nap(secs):
            clock[0] += secs
            if clock[0] >= 1004 and state["claude"] == "busy":
                state["claude"] = "idle"
        d.nap = nap
        d.stage_pane_state = lambda n: state[n]
        d.stage_typist = lambda pane, text, harness: (typed.append((pane, text, harness, clock[0])), bcast.SUBMITTED)[1]
        d.stage_lines = {"setup": [("codex", "codex"), ("claude", "a question"), ("claude", "second")]}
        d.wait_for = lambda cond, timeout, step=1.5: True
        state["codex"] = "shell"
        try:
            quiet(d.stage_wait_ready, "codex", "codex")
            quiet(d.stage_type, "codex", "codex")
            quiet(d.stage_wait_ready, "claude", "a question")
            t_first = clock[0]
            quiet(d.stage_type, "claude", "a question")
            state["claude"] = "idle"
            quiet(d.stage_wait_ready, "claude", "second")
        finally:
            time.time = real_time
        check("autotype: a command waits for the shell prompt and is typed unverified (no harness), a question waits for the agent's idle box and is typed with that harness",
              typed[0][:3] == ("codex", "codex", "") and typed[1][:3] == ("claude", "a question", "claude") and t_first >= 1004, str(typed))
        check("autotype: the next line to a pane waits STAGE_ANSWER_GRACE after the last one (its turn has to start first)",
              len(typed) == 2 and clock[0] >= typed[1][3] + 4.0 and STAGE_ANSWER_GRACE == 4.0, str((clock, typed)))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        d.autotype = True
        d.stage_pane_state = lambda n: "busy"
        clock = [0.0]
        real_time = time.time
        time.time = lambda: clock[0]
        d.nap = lambda secs: clock.__setitem__(0, clock[0] + 100)
        try:
            quiet(d.stage_wait_ready, "claude", "never ready")
            refused = False
        except sl.Abort:
            refused = True
        finally:
            time.time = real_time
        check("autotype: NEGATIVE control, a pane that is never ready fails the run loudly instead of typing", refused)
        d.stage_typist = lambda pane, text, harness: bcast.NOT_SUBMITTED
        try:
            quiet(d.stage_type, "claude", "stuck line")
            stuck = False
        except sl.Abort as exc:
            stuck = "still in its input box" in str(exc)
        check("autotype: a line still in the input box after the retried Enter fails the run loudly", stuck)
        # bcast's own sender: one Enter, a read-back, ONE more Enter, then NOT_SUBMITTED
        presses, real = [], (bcast.subprocess.run, bcast.time.sleep, bcast.box_text)
        bcast.subprocess.run = lambda argv, **k: presses.append(argv[-1]) or subprocess.CompletedProcess(argv, 0)
        bcast.time.sleep = lambda secs: None
        bcast.box_text = lambda pane_id, harness: bcast.squash("a typed line")
        try:
            res = bcast.send("%9", "a typed line", harness="codex")
        finally:
            bcast.subprocess.run, bcast.time.sleep, bcast.box_text = real
        check("autotype: the sender it uses presses Enter, reads the box back, retries Enter once, then reports NOT_SUBMITTED",
              res == bcast.NOT_SUBMITTED and presses.count("Enter") == 2 and presses[0] == "a typed line", str(presses))
        seen_env = []
        d.stage_typist = Dance.stage_typist.__get__(d)
        d.tmux = lambda *a, **k: subprocess.CompletedProcess(a, 0, "%7\n", "")
        real_send, bcast.send = bcast.send, lambda pane_id, text, harness=None: (seen_env.append((pane_id, os.environ.get("TMUX_TMPDIR"), os.environ.get("TMUX"), os.environ.get("TMUX_PANE"))), bcast.SUBMITTED)[1]
        d.stage_assert_sender_socket = lambda: None  # the real two-server check is below
        before = os.environ.get("TMUX_TMPDIR")
        outer = {k: os.environ.get(k) for k in ("TMUX", "TMUX_PANE")}
        os.environ["TMUX"], os.environ["TMUX_PANE"] = "/tmp/outer-fake/default,1,0", "%99"
        try:
            r = d.stage_typist("claude", "hi", "claude")
            restored = (os.environ.get("TMUX"), os.environ.get("TMUX_PANE")) == ("/tmp/outer-fake/default,1,0", "%99")
        finally:
            bcast.send = real_send
            for k, v in outer.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        check("autotype: the sender is run under the sandbox's tmux (its TMUX_TMPDIR, the pane's own id), with TMUX and TMUX_PANE ABSENT inside the call, and the environment is restored after",
              r == bcast.SUBMITTED and seen_env == [("%7", d.tmuxd, None, None)] and os.environ.get("TMUX_TMPDIR") == before and restored, str(seen_env))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- autotype: the REAL sender reaches the sandbox's tmux even when the runner is started from inside another tmux (two throwaway servers)
    if shutil.which("tmux"):
        d, calls, sends, launches, nudged = rig()
        tmp_root = tempfile.mkdtemp(prefix="sn-two-", dir="/tmp")
        outer_dir, box_dir = os.path.join(tmp_root, "o"), os.path.join(tmp_root, "s", "t")
        for p_ in (outer_dir, box_dir):
            os.makedirs(p_)
        tmux_bin = shutil.which("tmux")
        def srv(tmpdir, name):  # a throwaway server on its own TMUX_TMPDIR; never the operator's: no TMUX in its env
            e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMUX_TMPDIR": tmpdir, "TERM": "xterm"}
            subprocess.run([tmux_bin, "new-session", "-d", "-s", name, "-x", "80", "-y", "20", "cat"], env=e, check=True, capture_output=True)
            return e
        saved_env = {k: os.environ.get(k) for k in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")}
        try:
            shutil.rmtree(d.root, ignore_errors=True)
            d.root, d.tmuxd, d.tmux_bin = os.path.join(tmp_root, "s"), box_dir, tmux_bin
            d.bin = os.path.join(d.root, "bin")
            os.makedirs(d.bin, exist_ok=True)
            os.symlink(tmux_bin, os.path.join(d.bin, "tmux"))
            e_out, e_box = srv(outer_dir, "claude"), srv(box_dir, "claude")
            d.tmux = Dance.tmux.__get__(d)  # the real helper, on the sandbox server
            outer_sock = subprocess.run([tmux_bin, "display-message", "-p", "#{socket_path}"], env=e_out, capture_output=True, text=True).stdout.strip()
            os.environ["TMUX"], os.environ["TMUX_PANE"] = outer_sock + ",1,0", "%0"  # the runner was started inside the OTHER tmux
            res = d.stage_typist("claude", "TYPED-BY-AUTOTYPE", "")
            time.sleep(0.5)
            cap = lambda e: subprocess.run([tmux_bin, "capture-pane", "-p", "-t", "claude"], env=e, capture_output=True, text=True).stdout
            check("autotype: with the runner started inside ANOTHER tmux, the sender types into the sandbox server's pane and never the outer one",
                  "TYPED-BY-AUTOTYPE" in cap(e_box) and "TYPED-BY-AUTOTYPE" not in cap(e_out) and res in (bcast.SUBMITTED, bcast.UNVERIFIED),
                  "sandbox: %r outer: %r" % (cap(e_box)[:60], cap(e_out)[:60]))
            check("autotype: ...and the runner's own TMUX is back afterwards", os.environ.get("TMUX") == outer_sock + ",1,0")
            d.root = os.path.join(tmp_root, "elsewhere")  # the sandbox the socket must be inside is not where tmux resolves to
            try:
                d.stage_typist("claude", "MUST-NOT-TYPE", "")
                refused = False
            except sl.Abort as exc:
                refused = "not inside the sandbox" in str(exc)
            time.sleep(0.3)
            check("autotype: NEGATIVE control, a sender whose socket is not inside the sandbox aborts before the first key",
                  refused and "MUST-NOT-TYPE" not in cap(e_box) and "MUST-NOT-TYPE" not in cap(e_out))
        finally:
            for e in (locals().get("e_out"), locals().get("e_box")):
                if e:
                    subprocess.run([tmux_bin, "kill-server"], env=e, capture_output=True)
            for k, v in saved_env.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
            shutil.rmtree(tmp_root, ignore_errors=True)
    else:
        print("skip autotype: the two-server sender check needs tmux (not found)")

    # -- autotype: how a scene ends (typed panes quiet; the memory scene also waits for claude to be woken by codex's mail)
    d, calls, sends, launches, nudged = rig()
    try:
        d.autotype = True
        clock = [0.0]
        real_time = time.time
        time.time = lambda: clock[0]
        d.nap = lambda secs: clock.__setitem__(0, clock[0] + secs)
        try:
            seq = ["busy", "busy", "idle", "busy", "idle", "idle", "idle", "idle"]
            d.stage_pane_state = lambda n: seq.pop(0) if seq else "idle"
            d.stage_sent = {"claude": -100.0}
            quiet(d.stage_wait_quiet, "setup", ["claude"])
            used = 8 - len(seq)
            check("autotype: a scene with typed lines ends only after STAGE_QUIET_LOOKS idle looks in a row (a busy look in between restarts the count)",
                  used == 7, str(used))
            # the memory scene: codex's last line answered, but claude is not done until the mail for it has been delivered, then idle
            d.stage_pane_state = lambda n: "idle"
            d.stage_sent = {"claude": -100.0, "codex": -100.0}
            bus = os.path.join(d.root, "bus", "bus.jsonl")
            os.makedirs(os.path.join(d.root, "bus", "seen"), exist_ok=True)
            d.state_paths = lambda: (bus, os.path.join(d.root, "last-check.json"))
            d.tmux = lambda *a, **k: subprocess.CompletedProcess(a, 0, "\n", "")
            d.stage_bus_dirs = None
            d.stage_created = {}
            def put(msgs):
                with open(bus, "w") as fh:
                    for m in msgs:
                        fh.write(json.dumps(m) + "\n")
            def mail(mid, to="claude"):
                return {"id": mid, "ts": time.time(), "from": "codex", "to": to, "body": "done"}
            def deliver(mid):
                with open(os.path.join(d.root, "bus", "seen", "claude"), "a") as fh:
                    fh.write("%s %d\n" % (mid, session_bus.DELIVERIES))
            put([mail("old")])
            d.stage_arm_wake()
            d.stage_woken = False
            looks = []
            def shown_busy():
                n = len(looks)
                looks.append(n)
                if n == 3:
                    put([mail("old"), mail("m1")])
                if n == 4:
                    deliver("m1")
                d.stage_shown = {"claude": n in (3, 4), "codex": False}
                return True if n in (3, 4) else (False if n > 4 else False)
            d.stage_busy = shown_busy
            quiet(d.stage_wait_quiet, "memory", ["claude", "codex"])
            check("autotype: the memory scene ends only after the mail for claude was delivered to it, then idle with no mail coming, STAGE_QUIET_LOOKS looks in a row",
                  d.stage_woken and len(looks) >= 5 + 3, str(looks))
            # NEGATIVE control: claude busy on its own (no mail) is not a wake
            put([mail("old")])
            d.stage_arm_wake()
            d.stage_woken = False
            d.stage_busy = lambda: (setattr(d, "stage_shown", {"claude": True, "codex": False}), True)[1]
            try:
                quiet(d.stage_wait_quiet, "memory", ["claude", "codex"])
                gave_up = False
            except sl.Abort as exc:
                gave_up = "not woken" in str(exc)
            check("autotype: NEGATIVE control, claude busy with no new mail for it is no wake: the scene fails loudly", gave_up and not d.stage_woken)
            # NEGATIVE control: mail that arrived but was never delivered, or mail for the other pane, is no wake either
            put([mail("old"), mail("m2"), mail("m3", to="codex")])
            deliver("m3")
            d.stage_arm_wake()
            d.stage_woken = False
            put([mail("old"), mail("m2"), mail("m3", to="codex")])
            d.stage_busy = lambda: (setattr(d, "stage_shown", {"claude": False, "codex": False}), False)[1]
            try:
                quiet(d.stage_wait_quiet, "memory", ["claude", "codex"])
                gave_up = False
            except sl.Abort as exc:
                gave_up = "not woken" in str(exc)
            check("autotype: NEGATIVE control, mail not yet delivered (or for codex) is no wake", gave_up)
            # the guard: a slash line for codex is refused before anything is typed, and a dollar line passes it
            typed = []
            d.stage_typist = lambda pane, text, harness: (typed.append(text), bcast.SUBMITTED)[1]
            d.stage_pane_state = lambda n: "idle"
            try:
                d.stage_type("codex", "/refresh")
                refused = False
            except sl.Abort as exc:
                refused = "slash" in str(exc)
            check("autotype: a slash line for the codex pane is refused before anything is typed", refused and typed == [])
            d.stage_type("codex", "$refresh")
            d.stage_type("claude", "/reflect")
            check("autotype: NEGATIVE control, a dollar line for codex and a slash line for claude are typed",
                  typed == ["$refresh", "/reflect"], str(typed))
            d.autotype, d.stage_lines = True, {"memory": [("claude", "a"), ("codex", "/refresh")]}
            typed.clear()
            try:
                d.stage_autotype("memory")
                refused = False
            except sl.Abort:
                refused = True
            check("autotype: a slash line anywhere in a scene is refused before the scene's first line is typed", refused and typed == [])
        finally:
            time.time = real_time
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- autotype: the memory scene's lines go in card order, and a line for the other pane waits for the previous pane to be done
    d, calls, sends, launches, nudged = rig()
    try:
        d.autotype = True
        d.stage_lines = {"memory": [("claude", "a"), ("claude", "b"), ("codex", "c"), ("codex", "d")]}
        log = []
        d.stage_wait_ready = lambda pane, text: log.append(("ready", pane, text))
        d.stage_type = lambda pane, text: log.append(("type", pane, text))
        def fake_quiet(fid, panes):
            log.append(("quiet", fid, tuple(panes)))
        d.stage_wait_quiet = fake_quiet
        d.stage_autotype("memory")
        order = [(e[0], e[-1]) if e[0] != "quiet" else ("quiet", e[2]) for e in log]
        check("autotype: in the memory scene codex's first line waits until claude is quiet, the wake watch is armed only then, and the scene ends on both panes",
              order.index(("quiet", ("claude",))) == order.index(("type", "b")) + 1 and order.index(("quiet", ("claude",))) < order.index(("ready", "c"))
              and log[-1] == ("quiet", "memory", ("claude", "codex")) and d.stage_wake_armed
              and [e[2] for e in log if e[0] == "type"] == ["a", "b", "c", "d"], str(log))
        d.stage_lines = {"exit": [("claude", "x"), ("codex", "y")]}
        log.clear()
        d.stage_autotype("exit")
        check("autotype: a scene that is no handoff scene does not wait between panes and never arms the wake watch",
              not any(e[1] == "exit-handoff" for e in log if e[0] == "quiet") and not d.stage_wake_armed, str(log))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- autotype: no Enter anywhere, no result hold, the title is held a fixed moment
    d, calls, sends, launches, nudged = rig()
    try:
        d.autotype = True
        d.stage_lines = {"memory": [("claude", "hi")]}
        d.panes_of = {"status": "%1", "claude": "%2", "codex": "%3"}
        d.default_focus = lambda: None
        d.guard = lambda throttle=False: None
        naps, order_t = [], []
        d.nap = lambda secs: naps.append(secs)
        d.stage_autotype = lambda fid: order_t.append(fid)
        d.stage_poll_busy = lambda force=False: None
        n0 = len(d.status_log)
        quiet(d.stage_scene, "memory")
        phases = [st["phase"] for st in d.status_log[n0:]]
        order = [p for i, p in enumerate(phases) if i == 0 or p != phases[i - 1]]
        check("autotype: a scene goes title, running, result with no Enter pressed, typing its card lines in between",
              order == ["title", "running", "result"] and order_t == ["memory"] and d.enter_pending is False, str((phases, order_t)))
        check("autotype: the title is held STAGE_TITLE_HOLD seconds and the result is not held at all (no dead air between cards)",
              abs(sum(naps) - STAGE_TITLE_HOLD) < 0.3 and d.step_mode is True and d.pace == 0.0, str((naps, d.pace)))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)
    d, calls, sends, launches, nudged = rig()
    try:
        d.stage_pane_state = lambda n: "busy" if n == "claude" else "shell"
        d.stage_screen_busy = lambda n: "shell"
        clock = [0.0]
        real_time = time.time
        time.time = lambda: clock[0]
        def nap(secs):
            clock[0] += secs
        d.nap = nap
        state2 = {"claude": "idle"}
        d.stage_pane_state = lambda n: state2.get(n, "shell")
        shells = [0]
        def flip(secs):
            clock[0] += secs
            shells[0] += 1
            if shells[0] == 3:
                state2["claude"] = "shell"
        d.nap = flip
        try:
            quiet(d.stage_leave)
        finally:
            time.time = real_time
        check("stage: without --autotype the uninstall waits for BOTH panes to show the shell (the person's /exit), and says so on the status line",
              shells[0] >= 3 and any("/exit" in (st.get("note") or "") for st in d.status_log), str(d.status_log[-2:]))
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- agents_busy rows added for take 6: a shell at rest is nobody's time, a booting agent is not
    d, calls, sends, launches, nudged = rig()
    try:
        scr = {"claude": "$ ", "codex": "$ "}
        d.tmux = lambda *a, **k: subprocess.CompletedProcess(
            a, 0, "0" if a[0] == "display-message" else scr.get((a[a.index("-t") + 1] if "-t" in a else "").strip("=:"), ""), "")
        d.stage_mail_pending = lambda: False
        check("agents_busy: two idle shells at their prompts, nothing running and nothing coming, are False (the viewer's time)", d.stage_busy() is False)
        scr["claude"] = "$ claude\n"
        check("agents_busy: NEGATIVE control, a command just typed and starting (no bare prompt) is None, not at rest", d.stage_busy() is None)
        scr["claude"] = "Claude Code v2\n"
        check("agents_busy: NEGATIVE control, a booting agent with no input box yet is None", d.stage_busy() is None)
        scr["claude"] = "\u2733 old turn (4s \u00b7 esc to interrupt)\nResume with claude --resume x\n$ "
        check("agents_busy: an exited agent's old screen above the shell prompt is the shell (False), not a turn running", d.stage_busy() is False)
        scr["claude"] = "$ "
        scr["codex"] = "codex idle\n\u203a "
        check("agents_busy: a shell and an idle agent together, nothing coming, are False", d.stage_busy() is False)
        d.stage_mail_pending = lambda: True
        check("agents_busy: NEGATIVE control, a shell at rest with mail in flight is True (sped up, never cut)", d.stage_busy() is True)
        d.stage_mail_pending = lambda: False
        scr["codex"] = "codex idle\n\u203a "
        menus = {
            "Claude's folder trust dialog": "Do you trust the files in this folder?\n\n \u276f 1. Yes, proceed\n   2. No, exit\n\n Enter to confirm \u00b7 Esc to cancel\n",
            "a numbered choice list with the cursor on an option": "How should I proceed?\n\n \u276f 1. Commit the changes\n   2. Leave them\n",
            "Codex's approval prompt": "Would you like to run the following command?\n\n  $ python3 t.py\n\n\u203a 1. Yes, proceed (y)\n  2. No, and tell Codex what to do differently (esc)\n",
            "a bare yes/no question": "Overwrite the file? (y/n)\n",
        }
        for label, text in menus.items():
            scr["claude"] = text
            check("agents_busy: %s is None, never the idle input box (autotype must not type into it)" % label, d.stage_busy() is None, str(d.stage_busy()))
        scr["claude"] = "answer\n\u2500\u2500\u2500\u2500\n\u276f \n\u2500\u2500\u2500\u2500\n  auto mode on"
        check("agents_busy: NEGATIVE control, Claude's real empty input box is still idle (False)", d.stage_busy() is False)
    finally:
        shutil.rmtree(d.root, ignore_errors=True)

    # -- the arguments
    check("stage: --stage without --scenario is refused by name",
          sl.scenario_problem(argparse_ns(ns, scenario=None, stage=True)) == "--stage needs --scenario dance")
    check("stage: negative control, --stage with --watch --scenario dance is allowed",
          sl.scenario_problem(argparse_ns(ns, scenario="dance", watch=True, stage=True, feature=None, only=None, codex_alone=False)) is None)
    check("stage: negative control, no --stage and no --scenario is no problem at all",
          sl.scenario_problem(argparse_ns(ns, scenario=None, stage=False)) is None)
    # -- the card
    card = stage_card_text()
    allt = dict(STAGE_CHAPTERS, **STAGE_EXTRA_CHAPTERS)
    check("stage: the prompt card names every kept scene and the uninstall, its sessions, and has no dash character or codeword",
          all(t in card for t in ("hello_world.py", "$refresh", "$reflect", "/reflect", "Where were we?", "/exit", "[claude]", "[codex]"))
          and not _re.search("[\u2010-\u2015\u2212\u2e3a\u2e3b]", card) and "exactly" not in card.lower() and "READY" not in card, card[:80])
    check("stage: the card's scene titles are the stage's card titles, in the runner's order",
          [t for t in _re.findall(r"^Scene \d+, (.+?)\.", card, _re.M)] == [allt[f] for f in STAGE_KEPT + ("uninstall",)])


def argparse_ns(ns, **kw):
    import argparse
    d = dict(vars(ns))
    d.update(kw)
    return argparse.Namespace(**d)
