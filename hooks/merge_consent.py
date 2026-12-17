#!/usr/bin/env python3
"""UserPromptSubmit hook: record the user's yes to ONE specific merge.

`wt merge` records whether the human said yes to that merge (audit mode, #240: it logs a merge with no
recorded yes instead of refusing it). The session ends its reply with a
question naming exactly one PR and its repo, `merge #N in owner/repo?`, and the user answers with a bare
affirmative ("yes", "y", "yep", "yeah", "ok", "go", "do it", "merge it", any case; the reply may go on after
it) or types `merge #N` or `merge #N in owner/repo`. This hook turns that human prompt into a grant `wt merge` consumes.
It only RECORDS: it never blocks, alters or answers a prompt, and exits 0 on any error of its own
(a message to stderr). It prints nothing, except one additionalContext JSON line when a yes carries
text after the affirmative (see "Grant rules").

Limits (docs/tools.md, "What the gate does and does not protect"): the record is not enforced, and a
forged grant is indistinguishable from a real one. Any same-user process can write the grant file; a session can
type into its own pane, preset CLAUDE_CODE_ENTRYPOINT, `--resume <id> "merge #N"` or `codex exec`;
any session can spend a grant.

A prompt is NOT a human answer, and grants nothing, when it is:
  * the first prompt this hook sees in a session (a handoff launch passes its task as argv);
  * a bus nudge (contains the bus_nudge marker) or a bcast line (contains the bcast prefix);
  * a headless run (CLAUDE_CODE_ENTRYPOINT starting with "sdk");
  * an injected prompt: the hook input carries a structured origin/kind that is not human, or the text
    starts with `<task-notification>`, `[SYSTEM NOTIFICATION` or `Another Claude session sent a message`
    or contains `<agent-message `. Otherwise, when unsure, nothing.

Grant rules:
  * Claude Code: the hook input carries `transcript_path`; the last assistant text in that
    JSONL is the question. Its FINAL SENTENCE must BE the ask: `merge #N?`, optionally after a
    short lead-in ending in `:` or followed by ` in owner/repo`, no other `#N`, no negation.
    The prompt must be an affirmative, and no human prompt may sit between that reply and now.
    A yes to a sentence naming two PRs, none, or asking something else grants nothing.
  * A yes the user queued while the session was still working, before the assistant entry holding the
    ask was written, answers nothing (`typed_before_ask`; needs the transcript's queue entry and both
    timestamps, else nothing is refused for it).
  * The affirmative is the prompt's FIRST word(s) (word boundary, case-insensitive; `yes?` and `ok?` with
    the `?` glued on are questions and refused, `yes ?` is not); anything may
    follow on the same line or later lines ("yes, and update the docs"). The grant stores the whole
    reply (capped at 500 characters, newlines kept) and `wt merge` prints it. When the reply has text
    after the yes, the hook prints one JSON line with additionalContext telling the session to do what
    it asks and honor any condition before merging; a bare yes prints nothing.
  * Either harness: a prompt that STARTS with `merge #N` or `merge #N in owner/repo` (case-insensitive,
    backticks ok; N and the repo token end at a boundary) grants #N, even with no prior question. Text
    after that is handled like the text after a leading yes: stored in the reply (500-character cap), and the
    hook prints the same additionalContext. Text that names another PR number (`merge #140 and #141`), or a
    repo token that is not a clean `owner/repo` (`in a`, `in a/b/c`, a second repo after it, or any repo or PR URL named in the rest when the head has none), grants\n    nothing. A typed merge that is a question (`merge #12?`) grants nothing. A typed repo is the grant's repo and beats the cwd, unless the
    reply's ask or a final-paragraph PR URL names another repo, or the ask names another N with a repo.
    The reply's last paragraph still gates it: a PR URL, or (from a scope root) an owner/repo
    token, naming a repo other than the grant's refuses it (see resolve_repo).
  * Codex: the UserPromptSubmit input carries `transcript_path` too (a rollout JSONL). The
    question is the newest `event_msg` / `task_complete` `last_agent_message`, falling back to
    the newest assistant `response_item` message. Same rules as Claude Code.
  * A human prompt that is not a grant leaves existing grants alone; grants expire after 30
    minutes and are single use (wt marks them used before it merges).

The grant records the repo, resolved in this order: the repo the ask names (`merge #N in
owner/repo?`) when its N matches the grant's N, even when it differs from the cwd's (two repos
named, a PR URL for another repo, or a different N, grant nothing); else owner/repo of the session cwd's `origin`;
else, for a Claude Code yes to a bare ask, the `origin` of the cwd the session had when it wrote the ask
(the transcript entry's `cwd`, #117); else the
one `owner/repo` or github PR URL the reply's final paragraph names; else the one git checkout
child of a configured scope root that the cwd is (its `origin` on github). A typed `merge #N`
uses the reply's repo hints only when the reply asks about that same N. When none resolves the repo is
null and `wt merge` does NOT accept that grant (it never matches by PR number alone; the merge is logged as having no recorded yes). Also the PR number, the time, the user's
reply (the whole prompt, newlines kept, capped at 500 characters) and the session id, in `~/.local/state/session-notes-consent/grants.json` under the passwd home of the user
(never $HOME, never the config). checkout_guard refuses the ordinary ways an agent could write it. `wt.py` imports this module for the
grant lookup, so the format has one definition.

When a prompt reads as a yes or a typed merge and earns no usable grant, a reason record (code, one line,
PR if known, time, session; never the prompt) goes to `refusals.json` beside the grants; `wt merge` prints it.

    python3 merge_consent.py --selftest
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin")
sys.path.insert(0, BIN)

TTL = 30 * 60
KEEP = 24 * 3600
NUDGE_MARKER_FALLBACK = "[bus-nudge]"
BCAST_PREFIX_FALLBACK = "[user via bcast]"
AFFIRMATIVES = {"yes", "y", "yep", "yeah", "ok", "go", "do it", "merge it"}
_EXPLICIT = re.compile(r"^merge\s+#(\d+)(?:\s+in\s+([\w.-]+/[\w.-]+))?$", re.I)
# The typed form followed by more text: `merge #N` or `merge #N in owner/repo` at the START, then a boundary
# (N must not run into a word character; the repo token ends before trailing `.`/`,`-style punctuation and
# whitespace), then anything. The text after it is handled like the text after a leading affirmative.
_EXPLICIT_HEAD = re.compile(r"^merge\s+#(\d+)(?![\w-])(?:\s+in\s+([\w.-]+/[\w.-]+?)(?=[.,;:!?]*(?:\s|$)))?", re.I)
_IN_WORD = re.compile(r"in\s+\S", re.I)
_IN_REPO = re.compile(r"\bin\s+[\w.-]+/[\w.-]+", re.I)
# A reply is an affirmative when it STARTS with one (word boundary, case-insensitive); anything may
# follow on the same line or later lines. `yesterday`, `y'all`, `yes-man` and `yes?` do not start one.
_AFFIRM_RE = re.compile(r"^(?:%s)(?![\w'\u2019?-])" % "|".join(
    re.escape(a_).replace(r"\ ", r"\s+") for a_ in sorted(AFFIRMATIVES, key=len, reverse=True)), re.I)
REPLY_CAP = 500
# Prompts the harness injects (a background task's notification, a message from another session or
# agent): never a human answer. Refusing a human who types one of these is the fail-safe side.
# Compared case-insensitively. The peer stem is deliberately short: the harness wording is not captured here
# (the #107 fixture reads "sent this message", the spec "sent a message"), so both must match.
_INJECTED_PREFIXES = ("<task-notification>", "[system notification", "another claude session sent")
_INJECTED_CONTAINS = ("<agent-message", "<task-notification", "[system notification", "another claude session sent")
_TAIL_PUNCT = re.compile(r"[\s.!,]+$")
_CLOSERS = "`*_\"')]>"
TRANSCRIPT_TAIL = 8 * 1024 * 1024


def _cfg(cfg=None):
    if cfg is not None:
        return cfg
    import notes_config
    return notes_config.load()


# Test-only: a selftest patches this module constant in-process. It is never read from the
# environment or the config, so no variable on a command line can move the grant store.
GRANTS_PATH_OVERRIDE = None
GRANTS_REL = (".local", "state", "session-notes-consent", "grants.json")


def grants_path():
    """The grant file: the real home of the running user (the passwd entry, NOT $HOME) plus a
    fixed relative path, independent of SESSION_NOTES_CONFIG and of the configured state_dir.
    The hook, `wt merge` and checkout_guard all call this one function."""
    if GRANTS_PATH_OVERRIDE:
        return GRANTS_PATH_OVERRIDE
    import pwd
    return os.path.join(pwd.getpwuid(os.getuid()).pw_dir, *GRANTS_REL)


def stamp(now, cfg=None):
    """Local time with a zone label, in the configured time.timezone (empty = system zone)."""
    name = (_cfg(cfg).get("time") or {}).get("timezone", "")
    if name:
        from zoneinfo import ZoneInfo
        t = datetime.fromtimestamp(now, ZoneInfo(name))
    else:
        t = datetime.fromtimestamp(now).astimezone()
    return t.strftime("%Y-%m-%d %H:%M ") + (t.tzname() or "local")


# ------------------------------------------------------------------ the grant file
class _Lock:
    def __init__(self, path):
        self.path = path + ".lock"
        self.fh = None

    def __enter__(self):
        import fcntl
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fh = open(self.path, "a")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        self.fh.close()


def _read(path, key="grants"):
    try:
        with open(path) as fh:
            d = json.load(fh)
        g = d.get(key)
        return [x for x in g if isinstance(x, dict)] if isinstance(g, list) else []
    except (OSError, ValueError, AttributeError):
        return []


def _write(path, grants, key="grants"):
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w") as fh:
        json.dump({key: grants}, fh, indent=1)
    os.replace(tmp, path)


def _live(g, now):
    return not g.get("used") and now - float(g.get("ts") or 0) <= TTL


def _matches(g, repo, pr):
    gr = g.get("repo")
    return g.get("pr") == pr and bool(gr) and bool(repo) and gr.lower() == repo.lower()


def add_grant(grant, now, clear_other_repos=False):
    """Record `grant`. A live grant for the same (repo, PR) is replaced. With clear_other_repos (the
    yes came from an ask that NAMED the repo), the same session's live grants for that PR on any
    other repo are dropped too: a stale one must not stay usable."""
    path = grants_path()
    with _Lock(path):
        def stale(g):
            if not (_live(g, now) and g.get("pr") == grant["pr"]):
                return False
            if g.get("repo") == grant["repo"]:
                return True
            return (clear_other_repos and bool(grant.get("session"))
                    and g.get("session") == grant["session"])
        keep = [g for g in _read(path) if now - float(g.get("ts") or 0) <= KEEP and not stale(g)]
        keep.append(grant)
        _write(path, keep)


REASONS_CAP = 200


def reasons_path():
    """The refusal-reason file, beside the grants (same directory, own file, same lock discipline)."""
    return os.path.join(os.path.dirname(grants_path()), "refusals.json")


def add_reason(pr, code, now, session):
    """Record why a yes or typed merge earned no usable grant: code, one-line text, pr (or None),
    time, session. Never the prompt text. Pruned like grants (KEEP) and capped."""
    path = reasons_path()
    with _Lock(path):
        keep = [r for r in _read(path, "reasons") if now - float(r.get("ts") or 0) <= KEEP]
        keep.append({"pr": pr, "code": code, "text": REASON_TEXT.get(code, code), "ts": now,
                     "session": session})
        _write(path, keep[-REASONS_CAP:], "reasons")


def newest_grant(pr, repo=None):
    """The newest grant for `pr` (any state, used or not), restricted to `repo` when given, or None."""
    hits = [g for g in _read(grants_path()) if g.get("pr") == pr
            and (repo is None or (g.get("repo") or "").lower() == repo.lower())]
    return max(hits, key=lambda g: g.get("ts") or 0) if hits else None


def newest_reason(pr, now=None, repo=None, session=None, prless_session=None):
    """The newest unexpired (TTL) refusal reason for `pr`, else the newest one recorded with no PR
    (the refusal happened before a PR was known), else None. A reason older than the newest grant
    for that PR (and `repo`, when given) described an earlier yes and is dropped; with a `session`,
    reasons of other sessions are dropped. `prless_session` narrows only the PR-less fallback to that
    session (a caller that knows its own session but has no live grant to take one from), so another
    session's "ok thanks" cannot explain this PR's refusal."""
    now = time.time() if now is None else now
    live = [r for r in _read(reasons_path(), "reasons") if now - float(r.get("ts") or 0) <= TTL]
    if session:
        live = [r for r in live if r.get("session") == session]
    g = newest_grant(pr, repo)
    if g:
        live = [r for r in live if float(r.get("ts") or 0) >= float(g.get("ts") or 0)]
    hit = [r for r in live if r.get("pr") == pr] or [
        r for r in live if r.get("pr") is None and (not prless_session or r.get("session") == prless_session)]
    return max(hit, key=lambda r: r.get("ts") or 0) if hit else None


def find_grant(repo, pr, now=None):
    """The newest unused, unexpired grant for (repo, pr), or None. Does not consume it."""
    now = time.time() if now is None else now
    hits = [g for g in _read(grants_path()) if _live(g, now) and _matches(g, repo, pr)]
    return max(hits, key=lambda g: g.get("ts") or 0) if hits else None


def find_null_repo_grant(pr, now=None):
    """A live grant for `pr` whose repo could not be resolved (wt treats it as no recorded yes, audit mode)."""
    now = time.time() if now is None else now
    return next((g for g in _read(grants_path()) if _live(g, now) and g.get("pr") == pr
                 and not g.get("repo")), None)


def consume_grant(repo, pr, head, now=None):
    """Mark the newest live grant for (repo, pr) used and bind it to `head`. Returns the entry,
    or None when there is none (so a second call with the same grant gets None)."""
    now = time.time() if now is None else now
    path = grants_path()
    with _Lock(path):
        grants = _read(path)
        hits = [g for g in grants if _live(g, now) and _matches(g, repo, pr)]
        if not hits:
            return None
        g = max(hits, key=lambda x: x.get("ts") or 0)
        g["used"] = True
        g["used_at"] = now
        g["head"] = head
        _write(path, grants)
        return dict(g)


# ------------------------------------------------------------------ reading the prompt
def repo_identity(cwd, github_only=False):
    """owner/repo (lowercase) from the cwd's `origin`, or None."""
    try:
        r = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    url = r.stdout.strip()
    if github_only and "github.com" not in url:
        return None
    m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", url) if r.returncode == 0 else None
    return ("%s/%s" % (m.group(1), m.group(2))).lower() if m else None


def _blocks_text(content, kinds):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") in kinds)
    return ""


# `origin.kind` values Claude Code writes on user entries it injects itself (a background task's
# notification, a message from another session). A match is an ALLOWLIST on a structured field the
# harness writes, never on the entry's text: any other kind, a missing origin or a non-dict origin
# still counts as a human prompt (and so still voids an earlier question, #107).
_INJECTED_KINDS = ("task-notification", "peer")


def _human_claude(e):
    """The text of a Claude Code transcript entry that is a human prompt, else None (tool
    results, injected meta entries, task notifications, peer messages and non-message entries
    are not)."""
    if e.get("type") != "user" or e.get("isMeta") or e.get("isSidechain"):
        return None
    origin = e.get("origin")
    if isinstance(origin, dict) and origin.get("kind") in _INJECTED_KINDS:
        return None
    c = (e.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list) and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
        return _blocks_text(c, ("text",)) or "[non-text prompt]"
    return None


def last_assistant_text(path, prompt=None):
    """The text of last_assistant(): the previous reply, or None."""
    return last_assistant(path, prompt)[0]


def last_assistant(path, prompt=None):
    """(text, cwd) of scan_reply()."""
    return scan_reply(path, prompt)[:2]


def scan_reply(path, prompt=None, ignore_human=False):
    """(text, cwd, why): the previous assistant reply of a Claude Code transcript or Codex rollout, or None. None
    too when a human prompt (or a second Codex turn start) sits between that reply and now: the
    yes then answers something else. `prompt` is the current prompt, skipped when the harness
    already wrote it to the transcript. Position decides, newest first: a Codex task_complete
    and an assistant response_item are the same reply, whichever is newer is taken. `cwd` is the
    working directory the Claude Code entry carries (where the session was when it wrote the reply),
    else None (a Codex rollout). `why` is "voided" when a human prompt sat in between, else None."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            fh.seek(max(0, size - TRANSCRIPT_TAIL))
            raw = fh.read().decode("utf-8", "replace")
    except OSError:
        return None, None, None
    lines = raw.splitlines()
    if size > TRANSCRIPT_TAIL:
        lines = lines[1:]
    cur = (prompt or "").strip()
    started = 0
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        kind, pl = e.get("type"), e.get("payload")
        h = _human_claude(e)
        if h is not None:
            if ignore_human or h.strip() == cur:
                continue
            return None, None, "voided"
        if kind == "assistant" and not e.get("isSidechain"):
            msg = e.get("message")
            text = _blocks_text(msg.get("content") if isinstance(msg, dict) else None, ("text",))
            if text.strip():
                return text, (e["cwd"] if isinstance(e.get("cwd"), str) else None), None
        if not isinstance(pl, dict):
            continue
        ptype = pl.get("type")
        if kind == "event_msg" and ptype == "task_complete":
            text = pl.get("last_agent_message")
            if isinstance(text, str) and text.strip():
                return text, None, None
        elif kind == "event_msg" and ptype == "task_started":
            started += 1
            if started > 1 and not ignore_human:
                return None, None, "voided"
        elif (kind == "event_msg" and ptype == "user_message") or (
                kind == "response_item" and ptype == "message" and pl.get("role") == "user"):
            text = pl.get("message") if ptype == "user_message" else _blocks_text(
                pl.get("content"), ("input_text", "text"))
            text = (text or "").strip()
            if ignore_human or text == cur or text.startswith("<") or injected_text(text) or not text:
                continue  # the current prompt, or injected context
            return None, None, "voided"
        elif kind == "response_item" and ptype == "message" and pl.get("role") == "assistant":
            text = _blocks_text(pl.get("content"), ("output_text", "text"))
            if text.strip():
                return text, None, None
    return None, None, None


def _iso(ts):
    """Epoch seconds of a transcript ISO-8601 timestamp, or None when it is missing or unreadable."""
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def typed_before_ask(path, prompt):
    """True when the current prompt was queued (typed while the session was still working) BEFORE the
    assistant entry that holds the ask was written: the user cannot have been answering that ask.
    Claude Code records a prompt typed during a turn as a `queue-operation` `enqueue` entry with its
    own timestamp; it is compared with the ask entry's timestamp. False when the transcript has no
    such entry or either timestamp is missing or unreadable (no timestamp is ever invented). An enqueue
    that a later `remove` or `popAll` of the same content, timestamped before the ask, consumed or
    withdrew no longer counts: only a prompt still queued when the ask was written is refused. A
    `dequeue` records no content, so it is never read as taking this prompt."""
    cur = (prompt or "").strip()
    if not path or not cur:
        return False
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            fh.seek(max(0, size - TRANSCRIPT_TAIL))
            raw = fh.read().decode("utf-8", "replace")
    except OSError:
        return False
    lines = raw.splitlines()
    if size > TRANSCRIPT_TAIL:
        lines = lines[1:]
    ask_ts = None
    cleared = 0  # remove / popAll entries met walking back: each cancels one earlier enqueue
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        h = _human_claude(e)
        if h is not None:
            if ask_ts is None and h.strip() == cur:
                continue  # the harness already wrote the current prompt
            return False  # the turn's own start: nothing queued earlier belongs to this ask
        if ask_ts is None:
            if e.get("type") == "assistant" and not e.get("isSidechain"):
                msg = e.get("message")
                if _blocks_text(msg.get("content") if isinstance(msg, dict) else None, ("text",)).strip():
                    ask_ts = _iso(e.get("timestamp"))
                    if ask_ts is None:
                        return False
            continue
        if e.get("type") != "queue-operation":
            continue
        op = e.get("operation")
        body = e.get("content")
        if op in ("remove", "popAll") and isinstance(body, str) and body.strip() == cur:
            t = _iso(e.get("timestamp"))
            if t is None or t < ask_ts:  # a missing timestamp keeps the file-order reading
                cleared += 1  # a queued copy was used or withdrawn before the ask: it no longer counts
        elif op == "enqueue" and isinstance(body, str) and body.strip() == cur:
            if cleared:
                cleared -= 1
                continue
            t = _iso(e.get("timestamp"))
            if t is not None and t < ask_ts:
                return True
    return False


def final_question(text):
    """The last sentence of the message when the message ends in a question, else None."""
    t = (text or "").strip().rstrip(_CLOSERS + " \t\r\n")
    if not t.endswith("?"):
        return None
    para = re.split(r"\n\s*\n", t)[-1].strip()
    sentences = [s for s in re.split(r"(?<=[.!?])\s+|\n", para) if s.strip()]
    return sentences[-1] if sentences else None


_ASK = re.compile(r"^(?:(?P<lead>[^:?#]{1,60}):\s*)?merge\s+#(?P<n>\d+)"
                  r"(?:\s+in\s+(?P<repo>[\w.-]+/[\w.-]+))?\s*\?$", re.I)
_NEGATION = re.compile(r"\b(not|no|never|don'?t|do not|hold|wait|skip|without)\b|n't", re.I)


def parse_ask(text):
    """(N, repo or None) when the reply's FINAL sentence IS the ask: `merge #N?`, optionally
    preceded by a short lead-in ending in `:` (no negation) or followed by ` in owner/repo`,
    with no other `#N` in it. Else None."""
    q = final_question(text)
    if not q:
        return None
    # code and bold marks go anywhere; an underscore (emphasis) only at a word edge, so my_repo survives
    q = re.sub(r"[`*]", "", q)
    q = re.sub(r"(?:^|(?<=\s))_+(?=\S)|(?<=\S)_+(?=\s|$)", "", q).strip().strip("_\"'()[] ").strip()
    m = _ASK.match(q)
    if not m or len(re.findall(r"#\d+", q)) != 1:
        return None
    if m.group("lead") and _NEGATION.search(m.group("lead")):
        return None
    repo = m.group("repo")
    return int(m.group("n")), (repo.lower() if repo else None)


def asked_pr(text):
    a = parse_ask(text)
    return a[0] if a else None


_PR_URL = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/pull/\d+", re.I)
_OWNER_REPO = re.compile(r"(?<![\w/.:-])([\w-]+)/([\w][\w.-]*)(?![\w/-])")


def _body(text):
    """The reply without trailing closing marks and blank space, so a paragraph of only `**` or a
    code fence after the ask is not taken for the last paragraph (as final_question does)."""
    return (text or "").strip().rstrip(_CLOSERS + " \t\r\n")


def _final_para(text):
    return re.split(r"\n\s*\n", _body(text))[-1] if final_question(text) else ""


def _last_para(text):
    """The last paragraph of the reply, whether or not it ends in a question."""
    return re.split(r"\n\s*\n", _body(text))[-1]


# Tokens shaped like owner/repo that cannot be one: a date or fraction (`11/28`), a stock phrase
# (`and/or`), a file path (`bin/wt.py`). `.js`, `.ts`, `.io`, `.dev` and the like are NOT here: a
# real repo can end that way (next.js), and treating such a token as a repo fails safe (it refuses).
_NOT_REPOS = {"and/or", "either/or", "yes/no", "on/off", "n/a", "w/o", "he/she", "s/he",
              "client/server", "read/write", "ci/cd", "i/o", "a/b", "true/false", "input/output", "tests/lint"}
# git remote and branch prefixes: `origin/main`, `feat/x` are refs, not repos.
_NOT_REPO_OWNERS = {"origin", "upstream", "feat"}
_FILE_EXTS = {"py", "sh", "bash", "zsh", "md", "txt", "json", "toml", "yaml", "yml", "html", "htm",
              "css", "c", "h", "cc", "cpp", "hpp", "go", "rb", "java", "kt", "swift", "rs", "pl",
              "php", "lua", "sql", "csv", "xml", "ini", "cfg", "conf", "lock", "log", "tsx", "jsx",
              "mjs", "cjs", "pdf", "png", "jpg", "jpeg", "gif", "svg"}


def _could_be_repo(owner, name):
    if "%s/%s" % (owner, name) in _NOT_REPOS or owner in _NOT_REPO_OWNERS:
        return False
    if re.fullmatch(r"[\d.]+", owner) or re.fullmatch(r"[\d.]+", name):
        return False
    ext = name.rsplit(".", 1)[1] if "." in name else ""
    return ext not in _FILE_EXTS


def _bare_repos(para):
    """The lowercase bare owner/repo mentions in `para`, PR URLs removed, and tokens that cannot
    be a repo (dates, `and/or`, file paths) dropped."""
    para = _PR_URL.sub(" ", para)
    out = set()
    for o, n in _OWNER_REPO.findall(para):
        o, n = o.lower(), n.lower().rstrip(".")
        if _could_be_repo(o, n):
            out.add("%s/%s" % (o, n))
    return out


def explicit_repo(text):
    """The repo the reply states outright: `merge #N in owner/repo?` or one github PR URL in the
    final paragraph. None when absent or when it names two."""
    ask = parse_ask(text)
    urls = {("%s/%s" % m).lower() for m in _PR_URL.findall(_final_para(text))}
    named = ({ask[1]} if ask and ask[1] else set()) | urls
    return next(iter(named)) if len(named) == 1 else None


def repo_from_reply(text):
    """Fallback when the cwd has no repo: the explicit repo, else the one bare owner/repo in the
    final paragraph."""
    e = explicit_repo(text)
    if e:
        return e
    bare = _bare_repos(_final_para(text))
    return bare.pop() if len(bare) == 1 else None


def repo_from_scope(cwd, cfg):
    """The one git checkout child of the configured scope root `cwd` is, on github, else None."""
    real = os.path.realpath(cwd)
    for sc in cfg.get("scopes") or []:
        root = sc.get("root")
        if not root or os.path.realpath(root) != real:
            continue
        try:
            kids = [os.path.join(real, n) for n in sorted(os.listdir(real))
                    if os.path.exists(os.path.join(real, n, ".git"))]
        except OSError:
            return None
        return repo_identity(kids[0], github_only=True) if len(kids) == 1 else None
    return None


def _reply_urls(reply):
    """The repos (lowercase) of the github PR URLs in the reply's last paragraph, question or not."""
    return {("%s/%s" % m).lower() for m in _PR_URL.findall(_last_para(reply))}


def resolve_repo(cwd, reply, cfg, n=None, ask_cwd=None, typed_repo=None):
    """(repo, ok, named) for a grant on PR `n`. ok False means no grant; named is True when the
    repo came from an ask that named it. The one place the rules live.

    The reply's ask is parse_ask(reply). When the ask names a repo (`merge #N in owner/repo?`):
      * a grant for a different PR number than the ask's grants nothing;
      * the ask's repo and the PR URLs in the final paragraph must be ONE repo, else nothing;
      * otherwise the grant's repo is the ask's repo, even when the cwd's origin differs.
    When the ask names no repo (bare `merge #N?`): the cwd's origin wins; any PR URL naming another
    repo grants nothing; with no git cwd, the origin of `ask_cwd` (the cwd the session had when it
    wrote the ask, #117) stands in for it, and PR URLs naming another repo conflict the same way;
    with neither, two PR URLs naming different repos grant nothing, else the
    one owner/repo or PR URL in the reply, then the scope root's one child; none resolves to repo
    null (`wt merge` treats it as no recorded yes, audit mode #240). A URL never beats the cwd.
    A typed `merge #N` when the reply has no ask, or asks about a different PR (bare), ignores the
    reply's bare owner/repo hints from a repo cwd: the repo is the cwd's origin, else the scope
    root's child, else null; but a PR URL in the reply's last paragraph (question or not) naming any
    other repo grants nothing, and from a scope root so does any bare owner/repo token naming
    another (tokens that cannot be a repo, like dates and file paths, are ignored).
    A typed `merge #N in owner/repo` (`typed_repo`) names the repo itself and beats the cwd; it
    grants nothing when the ask or a PR URL in the reply's last paragraph names another repo, or
    when the ask names another N together with a repo."""
    if typed_repo:
        if _reply_urls(reply) - {typed_repo}:
            return None, False, False
        ask = parse_ask(reply) if reply else None
        if ask and ask[1] and (ask[1] != typed_repo or (n is not None and ask[0] != n)):
            return None, False, False
        return typed_repo, True, True
    here = repo_identity(cwd)
    urls = _reply_urls(reply)
    ask = parse_ask(reply) if reply else None
    if ask is None or (n is not None and ask[0] != n):
        if ask and ask[1]:
            return None, False, False
        cand = here or repo_from_scope(cwd, cfg)
        if cand and urls - {cand}:
            return None, False, False
        if cand and not here:  # scope-root cwd: one bare owner/repo naming another repo conflicts too
            bare = _bare_repos(_last_para(reply)) if reply else set()
            if bare - {cand}:
                return None, False, False
        return cand, True, False
    if ask[1]:
        if len({ask[1]} | urls) > 1:
            return None, False, False
        return ask[1], True, True
    if not here and ask_cwd and os.path.isdir(ask_cwd):
        here = repo_identity(ask_cwd)  # the session's folder when it asked, not where it drifted to
    if ((urls - {here}) if here else len(urls) > 1):
        return None, False, False
    return here or repo_from_reply(reply) or repo_from_scope(cwd, cfg), True, False


def injected_text(text):
    """True when the text is the wrapper of an injected prompt (see _INJECTED_PREFIXES)."""
    t = (text or "").lstrip().lower()
    return t.startswith(_INJECTED_PREFIXES) or any(c in t for c in _INJECTED_CONTAINS)


def injected_payload(payload):
    """True when the hook input carries a structured origin field that is not exactly `human`: the
    origin itself (a string), origin.kind, origin.type, or a top-level kind or source. Default-deny:
    any value present other than the string `human` (an empty string, a list, a number) counts as injected."""
    o = payload.get("origin")
    vals = [payload.get("kind"), payload.get("source")]
    vals += [o.get("kind"), o.get("type")] if isinstance(o, dict) else [o]
    return any(v is not None and not (isinstance(v, str) and v.strip().lower() == "human") for v in vals)


def stored_reply(prompt):
    """The reply a grant stores: the whole prompt, stripped, newlines kept, capped at REPLY_CAP."""
    return (prompt or "").strip()[:REPLY_CAP]


def affirm_rest(prompt):
    """The text after the leading affirmative, with leading punctuation and blanks removed ("" for a
    bare yes), or None when the prompt does not start with an affirmative."""
    p = (prompt or "").lstrip()
    m = _AFFIRM_RE.match(p)
    return p[m.end():].strip(" \t\r\n.!,;:") if m else None


def public_reply(prompt):
    """The part of a stored reply that is safe to post as a public PR comment: the leading
    affirmative word(s) alone ("yes", "Merge it"), or the typed `merge #N ...` line itself. Whatever
    followed the affirmative stays local. "" when the prompt is neither."""
    p = (prompt or "").strip()
    m = _AFFIRM_RE.match(p)
    if m:
        return m.group(0).strip()
    if classify(p)[0] != "explicit":
        return ""
    if explicit_rest(p):
        c = _explicit_clean(p)
        return c[:_EXPLICIT_HEAD.match(c).end()]
    return p[:REPLY_CAP]


def _explicit_clean(prompt):
    return _TAIL_PUNCT.sub("", (prompt or "").strip().replace("`", ""))


def explicit_rest(prompt):
    """The text after a typed `merge #N [in owner/repo]` head, with leading punctuation and blanks removed
    ("" when there is none), or None when the prompt does not start with one."""
    p = _explicit_clean(prompt)
    m = _EXPLICIT_HEAD.match(p)
    return p[m.end():].strip(" \t\r\n.!,;:") if m else None


def explicit_problem(prompt):
    """The refusal code for a typed merge that is ambiguous, else None: it is a question (`?` glued to the
    head, or the head's own sentence, up to the first `.`, `!` or newline, ends in `?`; a later separate
    question is fine); the rest names another PR number; the rest names a repo (an `in <word>` that is
    not a clean owner/repo, a second repo-like token, a github PR URL) beside a typed repo or when the
    head named none (the grant would silently take the cwd's repo)."""
    c = _explicit_clean(prompt)
    m = _EXPLICIT_HEAD.match(c)
    if not m:
        return None
    if re.split(r"[.!\n]", c[m.end():], 1)[0].rstrip().endswith("?"):
        return "explicit_question"
    rest = explicit_rest(prompt)
    if not rest:
        return None
    if any(int(x) != int(m.group(1)) for x in re.findall(r"#(\d+)", rest)):
        return "explicit_multi_pr"
    if (not m.group(2) and (_IN_WORD.match(rest) or _IN_REPO.search(rest))) or _bare_repos(rest) or _PR_URL.search(rest):
        return "explicit_bad_repo"
    return None


def classify(prompt):
    """('affirm', None, None) | ('explicit', N, repo or None) | (None, None, None). An explicit
    prompt STARTS with `merge #N` or `merge #N in owner/repo` (case-insensitive, backticks and trailing
    punctuation ok), anything may follow (see explicit_rest); its repo is lowercase. decide() refuses an
    explicit prompt whose rest is ambiguous (explicit_problem)."""
    p = _explicit_clean(prompt)
    m = _EXPLICIT.match(p)
    if m:
        return "explicit", int(m.group(1)), (m.group(2).lower() if m.group(2) else None)
    m = _EXPLICIT_HEAD.match(p)
    if m:
        return "explicit", int(m.group(1)), (m.group(2).lower() if m.group(2) else None)
    if affirm_rest(prompt) is not None:
        return "affirm", None, None
    return None, None, None


def _markers(cfg):
    nudge, bcast = NUDGE_MARKER_FALLBACK, BCAST_PREFIX_FALLBACK
    try:
        bcast = cfg["bcast"]["prefix"] or bcast
    except (KeyError, TypeError):
        pass
    try:
        import bus_nudge
        nudge = bus_nudge.NUDGE.split("]", 1)[0] + "]"
    except Exception:
        pass
    return nudge, bcast


def _first_prompt(session, now, cfg):
    """True when this session has no prompt on record; records this one either way."""
    d = os.path.join(os.path.dirname(grants_path()), "seen")  # beside the grants, never the config state dir
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, session)
    first = not os.path.exists(p)
    with open(p, "w") as fh:
        fh.write(str(now))
    try:
        for e in os.scandir(d):
            if e.is_file() and now - e.stat().st_mtime > 30 * 86400:
                os.unlink(e.path)
    except OSError:
        pass
    return first


REASON_TEXT = {
    "injected": "the prompt was injected (a notification, peer or agent message), not typed by the user",
    "not_human": "the prompt carried a bus nudge or bcast marker, so it is not a human answer",
    "headless": "a headless run (CLAUDE_CODE_ENTRYPOINT sdk*) never grants",
    "first_prompt": "it was the first prompt this hook saw in the session; ask again after the user's next prompt",
    "no_reply": "no previous assistant reply could be read, so there was no ask to answer",
    "human_between": "a human prompt came between the ask and the yes, so the yes answers something else",
    "typed_before_ask": "the prompt was typed while the session was still working, before the ask was "
                        "written, so it does not answer the ask",
    "ask_not_single": "the reply's final sentence was not an ask naming exactly one PR (it named two or none, "
                      "or the ask was not the last sentence)",
    "repo_conflict": "the repo conflicts: the ask, a PR URL in the reply or the typed repo name different repos "
                     "or PR numbers",
    "explicit_multi_pr": "the typed merge was followed by text naming another PR, so it is ambiguous; "
                         "type one `merge #N in owner/repo`",
    "explicit_question": "the typed merge was a question (it ends in `?`), not a go-ahead; type "
                         "`merge #N in owner/repo` as a statement",
    "explicit_bad_repo": "the typed merge named a repo that is not a clean `owner/repo`, or a second repo "
                         "followed it, so it is ambiguous; type `merge #N in owner/repo`",
    "repo_unresolved": "no repo could be resolved (no checkout and the reply names none); name it: "
                       "`merge #N in owner/repo`",
}


def decide(payload, now, cfg=None, env=None, out=None):
    """The grant dict this prompt earns, or None. Records the session's prompt as seen. When `out`
    is a dict, out["named"] says whether the repo came from an ask or typed prompt that named it,
    and out["refused"] = {"pr", "code"} when the prompt was an affirmative or explicit merge that
    earned no usable grant (main() records it with add_reason; never the prompt text)."""
    cfg = _cfg(cfg)
    env = os.environ if env is None else env
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        return None
    session = str(payload.get("session_id") or "default")
    session = "".join(c for c in session if c.isalnum() or c in "-_")[:64] or "default"
    first = _first_prompt(session, now, cfg)
    nudge, bcast = _markers(cfg)
    kind, n, typed = classify(prompt)

    def merge_context():
        """A reason is worth recording only for a typed merge, or an affirmative whose newest
        assistant text (whatever human or injected entries follow it) mentions `merge #N`."""
        if kind == "explicit":
            return True
        if kind != "affirm" or not payload.get("transcript_path"):
            return False
        text = scan_reply(payload["transcript_path"], prompt, True)[0]
        return bool(text and re.search(r"merge\s+#\d+", text, re.I))

    def refuse(code, pr=None):
        if out is not None and kind and merge_context():
            out["refused"] = {"pr": pr or n, "code": code}
        return None

    if first:
        return refuse("first_prompt")
    if nudge in prompt or bcast in prompt:
        return refuse("not_human")
    if str(env.get("CLAUDE_CODE_ENTRYPOINT", "")).startswith("sdk"):
        return refuse("headless")
    if injected_payload(payload) or injected_text(prompt):
        return refuse("injected")
    if not kind:
        return None
    if kind == "explicit" and explicit_problem(prompt):
        return refuse(explicit_problem(prompt))
    reply, ask_cwd, why = (scan_reply(payload["transcript_path"], prompt)
                           if payload.get("transcript_path") else (None, None, None))
    if kind == "affirm":
        if reply is None:
            return refuse("human_between" if why == "voided" else "no_reply")
        n = asked_pr(reply)
        if not n:
            return refuse("ask_not_single")
        if payload.get("transcript_path") and typed_before_ask(payload["transcript_path"], prompt):
            return refuse("typed_before_ask")
    repo, ok, named = resolve_repo(payload.get("cwd") or os.getcwd(), reply, cfg, n, ask_cwd, typed)
    if not ok:
        return refuse("repo_conflict", n)
    if out is not None:
        out["named"] = named
        out["more"] = bool(affirm_rest(prompt) if kind == "affirm" else explicit_rest(prompt))
    if repo is None:
        refuse("repo_unresolved", n)
    return {"repo": repo, "pr": n, "ts": now,
            "prompt": stored_reply(prompt), "session": session, "used": False}


def more_context(grant):
    """The hook output (a JSON line) telling the session a yes carried more text, else ''."""
    text = ("Merge consent for #%s in %s recorded from the user's reply. The user's reply has more after the yes: "
            "do what it asks and honor any condition before running wt merge; if it takes the yes back "
            "or names a different PR, do not merge; if it is a question, or does not answer the merge "
            "question, answer it and ask the merge question again instead of merging."
            % (grant["pr"], grant.get("repo") or "an unresolved repo"))
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}})


def record_refusal(info, payload, now):
    """Write the reason decide() left in `info` (no-op when there is none)."""
    r = info.get("refused")
    if r:
        sess = str(payload.get("session_id") or "default")
        add_reason(r.get("pr"), r["code"], now, "".join(c for c in sess if c.isalnum() or c in "-_")[:64] or "default")


def main():
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        now = time.time()
        cfg = _cfg()
        info = {}
        g = decide(payload, now, cfg, None, info)
        if g:
            add_grant(g, now, bool(info.get("named")))
        record_refusal(info, payload, now)
        if g and info.get("more") and g.get("repo"):
            sys.stdout.write(more_context(g) + "\n")
    except Exception as exc:  # a crashing prompt hook disrupts the user
        sys.stderr.write("merge_consent: %s: %s\n" % (type(exc).__name__, exc))
    return 0


# ------------------------------------------------------------------ selftest
def selftest():
    import tempfile
    fails = []

    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(detail)))
        if not cond:
            fails.append(name)

    import notes_config
    global GRANTS_PATH_OVERRIDE
    with tempfile.TemporaryDirectory() as t0:
        T = os.path.realpath(t0)
        GRANTS_PATH_OVERRIDE = os.path.join(T, "grants.json")
        cfgf = os.path.join(T, "config.toml")
        with open(cfgf, "w") as fh:
            fh.write('[paths]\nstate_dir = "%s"\n' % os.path.join(T, "state"))
        cfg = notes_config.load(cfgf)
        repo = os.path.join(T, "r")
        os.makedirs(repo)
        subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
        subprocess.run(["git", "-C", repo, "remote", "add", "origin",
                        "ssh://host.invalid/Example/Proj.git"], check=True)
        tp = os.path.join(T, "t.jsonl")

        def transcript(*texts):
            with open(tp, "w") as fh:
                fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n")
                for t in texts:
                    fh.write(json.dumps({"type": "assistant", "message": {
                        "role": "assistant", "content": [{"type": "text", "text": t}]}}) + "\n")
                    fh.write(json.dumps({"type": "assistant", "message": {
                        "role": "assistant", "content": [{"type": "tool_use", "name": "x"}]}}) + "\n")

        n = [0]

        def prompt(text, session="s1", env=None, now=1000.0, warm=True, tpath=True):
            """One human prompt after a warm-up prompt (the first prompt never grants)."""
            if warm:
                decide({"prompt": "hello", "session_id": session, "cwd": repo}, now - 1, cfg, env or {})
            n[0] += 1
            p = {"prompt": text, "session_id": session, "cwd": repo}
            if tpath:
                p["transcript_path"] = tp
            return decide(p, now, cfg, env or {})

        transcript("Done. Ready: merge #12?")
        g = prompt("yes")
        check("yes after `merge #12?` grants #12, repo from origin, prompt verbatim",
              g and g["pr"] == 12 and g["repo"] == "example/proj" and g["prompt"] == "yes"
              and g["session"] == "s1", g)
        for word in ("Yes!", "y", "YEP.", "yeah", "ok", "go", "do it", "Merge it."):
            check("affirmative %r grants" % word, (prompt(word, session="s-" + word) or {}).get("pr") == 12)
        check("not an affirmative: 'maybe' / 'no'",
              not any(prompt(w, session="s-x" + w) for w in ("maybe", "no")))
        check("leading affirmative grants even with a condition after it (the session honors the rest)",
              all((prompt(w, session="s-y" + w) or {}).get("pr") == 12 for w in ("yes but wait", "merge it now")))
        transcript("Both ready. merge #12 or merge #13?")
        check("yes to a final question naming two PRs: nothing", prompt("yes", session="s2") is None)
        transcript("Everything is done. Want anything else?")
        check("yes to a question naming no PR: nothing", prompt("yes", session="s3") is None)
        transcript("I think merge #12 is fine. Anything to change before then")
        check("a final message that is not a question: nothing", prompt("yes", session="s4") is None)
        transcript("Is merge #12 safe? Details below.\n\nShall I run the tests again?")
        check("the LAST question decides (merge #12 earlier, none last)", prompt("yes", session="s5") is None)
        transcript("Reviewed and APPROVED.\n\nmerge #12?")
        check("a final paragraph question grants", (prompt("y", session="s6") or {}).get("pr") == 12)
        transcript("Ready: `merge #12?`")
        check("code-span question grants", (prompt("y", session="s7") or {}).get("pr") == 12)
        check("explicit `merge #12` typed later grants without a transcript",
              (prompt("merge #12", session="s8", tpath=False) or {}).get("pr") == 12)
        check("explicit grants in codex mode", (prompt("Merge #14.", session="s9",
              env={"SESSION_NOTES_AGENT": "codex"}) or {}).get("pr") == 14)
        transcript("merge #12?")
        transcript("merge #12?")
        def rollout(*events):
            with open(tp, "w") as fh:
                for ev in events:
                    fh.write(json.dumps(ev) + "\n")
        asst = lambda t: {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                              "content": [{"type": "output_text", "text": t}]}}
        done = lambda t: {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1",
                                                           "last_agent_message": t}}
        started = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}
        cx = {"SESSION_NOTES_AGENT": "codex"}
        rollout(started, asst("Ready. merge #12?"), done("Ready. merge #12?"))
        check("codex rollout: a bare yes grants from task_complete.last_agent_message",
              (prompt("yes", session="s10", env=cx) or {}).get("pr") == 12)
        rollout(started, asst("Ready: merge #12?"))
        check("codex rollout: falls back to the newest assistant response_item",
              (prompt("yes", session="s10b", env=cx) or {}).get("pr") == 12)
        rollout(started, asst("merge #12?"), done("merge #12 or merge #13?"))
        check("codex rollout: task_complete wins, two PRs grants nothing",
              prompt("yes", session="s10c", env=cx) is None)
        rollout(started, done("All done."), {"type": "event_msg", "payload": {"type": "task_started"}})
        check("codex rollout: no PR in the last reply grants nothing", prompt("yes", session="s10d", env=cx) is None)
        check("`merge #12 and #13` typed: nothing", prompt("merge #12 and #13", session="s11") is None)
        g_ = prompt("merge #12 now", session="s12")
        check("`merge #12 now` typed grants #12 and stores the rest (inverted, #240)",
              g_ and g_["pr"] == 12 and g_["prompt"] == "merge #12 now", g_)
        check("first prompt of a session saying `merge #12`: nothing",
              prompt("merge #12", session="fresh", warm=False) is None)
        check("second prompt of that session grants", (prompt("merge #12", session="fresh", warm=False) or {}).get("pr") == 12)
        nudge, bcast = _markers(cfg)
        check("bus nudge text: nothing", prompt(nudge + " You have mail. merge #12", session="s13") is None)
        check("bcast-marked text: nothing", prompt(bcast + " merge #12", session="s14") is None)
        check("headless run: nothing", prompt("merge #12", session="s15", env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}) is None)
        check("no transcript for a bare yes: nothing", prompt("yes", session="s16", tpath=False) is None)

        # the grant file: expiry, single use, repo and PR binding
        add_grant({"repo": "example/proj", "pr": 12, "ts": 5000.0, "prompt": "yes", "session": "a", "used": False},
                  5000.0)
        check("find: live grant", find_grant("example/proj", 12, 5100.0) is not None)
        check("find: other PR / other repo: none",
              find_grant("example/proj", 13, 5100.0) is None and find_grant("other/x", 12, 5100.0) is None)
        check("find: expired at 31 minutes", find_grant("example/proj", 12, 5000.0 + 31 * 60) is None)
        check("find: still live at 29 minutes", find_grant("example/proj", 12, 5000.0 + 29 * 60) is not None)
        e = consume_grant("example/proj", 12, "h" * 40, 5200.0)
        check("consume binds the head and marks used", e and e["used"] and e["head"] == "h" * 40, e)
        check("single use: a second consume gets nothing", consume_grant("example/proj", 12, "h" * 40, 5201.0) is None)
        add_grant({"repo": None, "pr": 20, "ts": 6000.0, "used": False}, 6000.0)
        check("a null-repo grant never matches a repo, but is found as null-repo",
              find_grant("example/proj", 20, 6001.0) is None
              and find_null_repo_grant(20, 6001.0) is not None
              and consume_grant("example/proj", 20, "h" * 40, 6002.0) is None)
        check("repo A #12 does not authorize repo B #12",
              find_grant("example/other", 12, 5100.0) is None)

        # repo resolution: cwd without a git origin
        plain = os.path.join(T, "plain")
        os.makedirs(plain)

        def at(cwd, text, session):
            decide({"prompt": "hello", "session_id": session, "cwd": cwd}, 999.0, cfg, {})
            return decide({"prompt": "yes", "session_id": session, "cwd": cwd, "transcript_path": tp},
                          1000.0, cfg, {})
        transcript("Ready: merge #12?")
        check("no git cwd and no repo named: repo null", (at(plain, "", "r1") or {}).get("repo", "x") is None)
        transcript("Ready to ship Example/Proj. merge #12?")
        check("the reply names exactly one owner/repo: used", (at(plain, "", "r2") or {}).get("repo") == "example/proj")
        transcript("See https://github.com/Example/Other/pull/12. merge #12?")
        check("the reply names a github PR URL: used", (at(plain, "", "r3") or {}).get("repo") == "example/other")
        transcript("Compare Example/Proj and Example/Other. merge #12?")
        check("the reply names two repos: repo null", (at(plain, "", "r4") or {}).get("repo", "x") is None)
        transcript("Edited src/app.py. merge #12?")
        check("a bare path is not a repo (wt would refuse the mismatch anyway)",
              (at(plain, "", "r5") or {}).get("repo") in (None, "src/app.py"))
        scope = os.path.join(T, "scoperoot")
        kid = os.path.join(scope, "thing")
        os.makedirs(kid)
        subprocess.run(["git", "-C", kid, "init", "-q"], check=True)
        subprocess.run(["git", "-C", kid, "remote", "add", "origin", "https://github.com/Example/Thing.git"], check=True)
        os.makedirs(os.path.join(scope, "worktrees"))
        with open(cfgf, "a") as fh:
            fh.write('[[scopes]]\nname = "s"\nroot = "%s"\n' % scope)
        cfg2 = notes_config.load(cfgf)
        transcript("Ready: merge #12?")
        decide({"prompt": "hello", "session_id": "r6", "cwd": scope}, 999.0, cfg2, {})
        g6 = decide({"prompt": "yes", "session_id": "r6", "cwd": scope, "transcript_path": tp}, 1000.0, cfg2, {})
        check("scope root with exactly one git child on github resolves to that child", (g6 or {}).get("repo") == "example/thing", g6)
        os.makedirs(os.path.join(scope, "second", ".git"))
        decide({"prompt": "hello", "session_id": "r7", "cwd": scope}, 999.0, cfg2, {})
        g7 = decide({"prompt": "yes", "session_id": "r7", "cwd": scope, "transcript_path": tp}, 1000.0, cfg2, {})
        check("scope root with two git children: repo null", (g7 or {}).get("repo", "x") is None, g7)

        # B4: the final sentence must BE the ask
        for i_, last in enumerate(("CI is red on lint.\n\nWant me to fix the lint before merge #12?",
                                   "Should I hold off on merge #12?",
                                   "After merge #12 lands, should I start the follow-up?",
                                   "Both are approved. merge #12 and #13?",
                                   "Ready: merge #12 or hold: merge #13?",
                                   "Not ready, do not proceed: merge #12?",
                                   "Ready (see #9): merge #12?")):
            transcript(last)
            check("B4 negative: %r grants nothing" % last.split("\n")[-1], prompt("yes", session="b4-%d" % i_) is None)
        transcript("Approved at abc123, CI green: merge #12 in Example/Proj?")
        check("B4: a short lead-in and ` in owner/repo` are accepted",
              (prompt("yes", session="b4ok") or {}).get("repo") == "example/proj")

        # B5: a human prompt newer than the reply voids it
        with open(tp, "w") as fh:
            for e in ({"type": "assistant", "message": {"content": [{"type": "text", "text": "APPROVE recorded. merge #12?"}]}},
                      {"type": "user", "message": {"content": "no, not yet. first rebase and rerun the tests"}},
                      {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
                      {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
                      {"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}):
                fh.write(json.dumps(e) + "\n")
        check("B5 Claude: a human prompt after the question voids a later `go`", prompt("go", session="b5a") is None)
        with open(tp, "w") as fh:
            for e in ({"type": "assistant", "message": {"content": [{"type": "text", "text": "merge #12?"}]}},
                      {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
                      {"type": "user", "message": {"content": "yes"}}):
                fh.write(json.dumps(e) + "\n")
        check("B5 Claude (control): a tool_result and the CURRENT prompt already in the transcript do not void it",
              (prompt("yes", session="b5b") or {}).get("pr") == 12)
        rollout(started, done("Approved. merge #12?"),
                {"type": "event_msg", "payload": {"type": "user_message", "message": "no. rebase first"}},
                {"type": "event_msg", "payload": {"type": "task_started"}}, asst("Rebasing now."))
        check("B5 Codex: an older task_complete does not beat a newer turn", prompt("ok", session="b5c", env=cx) is None)
        rollout(started, done("Approved. merge #12?"),
                {"type": "event_msg", "payload": {"type": "user_message", "message": "no. rebase first"}})
        check("B5 Codex: a user message after the task_complete voids it", prompt("ok", session="b5d", env=cx) is None)
        rollout(started, done("Approved. merge #12?"), {"type": "event_msg", "payload": {"type": "task_started"}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": "ok"}})
        check("B5 Codex (control): the current turn's task_started and prompt do not void it",
              (prompt("ok", session="b5e", env=cx) or {}).get("pr") == 12)
        rollout(started, done("Approved. merge #12?"),
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                      "content": [{"type": "input_text", "text": "<environment_context>x"}]}})
        check("B5 Codex (control): injected context is not a human prompt",
              (prompt("ok", session="b5f", env=cx) or {}).get("pr") == 12)

        # N1: an underscore inside owner/repo survives; emphasis marks at the ends are stripped
        transcript("Ready: merge #12 in my-org/my_repo?")
        check("N1: `in my-org/my_repo` is read whole", (at(plain, "", "n1a") or {}).get("repo") == "my-org/my_repo")
        transcript("_Ready: merge #12 in my-org/my_repo?_")
        check("N1: emphasis at the ends is stripped, the repo is unchanged",
              (at(plain, "", "n1b") or {}).get("repo") == "my-org/my_repo")
        transcript("Ready: _merge #12?_")
        check("NB6: underscore emphasis after a lead-in still grants", (at(plain, "", "nb6a") or {}).get("pr") == 12)
        transcript("Ready: _merge #12 in my-org/my_repo?_")
        check("NB6: emphasis around a repo ask strips, my_repo survives",
              (at(plain, "", "nb6b") or {}).get("repo") == "my-org/my_repo")
        transcript("Ready: merge #12 in my-org/_dotfiles?")
        check("N2: a repo name that starts with an underscore is read whole",
              (at(plain, "", "n2a") or {}).get("repo") == "my-org/_dotfiles")
        transcript("Ready: merge #12 in my-org/repo_?")
        check("N2: a repo name that ends with an underscore is read whole",
              (at(plain, "", "n2b") or {}).get("repo") == "my-org/repo_")
        check("N3: the seen markers live beside the grants",
              os.path.isdir(os.path.join(os.path.dirname(grants_path()), "seen")))
        transcript("**Ready: `merge #12 in my-org/my_repo?`**")
        check("N1: bold and code marks are stripped", (at(plain, "", "n1c") or {}).get("repo") == "my-org/my_repo")

        # N2 (inverted for #120): the ask names another repo than the cwd's origin
        transcript("Ready: merge #12 in other-owner/other-repo?")
        g_n2 = prompt("yes", session="n2")
        check("N2 (#120): the repo named in the ask wins over the cwd origin",
              (g_n2 or {}).get("repo") == "other-owner/other-repo" and (g_n2 or {}).get("pr") == 12, g_n2)
        transcript("Ready: merge #12 in Example/Proj?")
        check("N2 (control): the same repo as the cwd origin grants", (prompt("yes", session="n2b") or {}).get("repo") == "example/proj")

        # #120: the repo named in the ask, the typed-prompt rules, stale-grant clearing, the decision table
        solo = os.path.join(T, "scoperoot2")
        solo_kid = os.path.join(solo, "solo")
        os.makedirs(solo_kid)
        subprocess.run(["git", "-C", solo_kid, "init", "-q"], check=True)
        subprocess.run(["git", "-C", solo_kid, "remote", "add", "origin", "https://github.com/Example/Solo.git"],
                       check=True)
        with open(cfgf, "a") as fh:
            fh.write('[[scopes]]\nname = "s2"\nroot = "%s"\n' % solo)
        cfg3 = notes_config.load(cfgf)

        def go(cwd, typed, session, use_tp=True):
            decide({"prompt": "hello", "session_id": session, "cwd": cwd}, 999.0, cfg3, {})
            p = {"prompt": typed, "session_id": session, "cwd": cwd}
            if use_tp:
                p["transcript_path"] = tp
            return decide(p, 1000.0, cfg3, {})

        OB = "other-owner/other-repo"
        transcript("Ready: merge #12 in %s?" % OB)
        g1 = go(repo, "merge #12", "x1")
        check("#120: typed `merge #12` after an ask naming another repo grants that repo",
              g1 and g1["repo"] == OB and g1["pr"] == 12, g1)
        transcript("Ready: merge #12?")
        g2 = go(repo, "yes", "x2")
        check("#120 (control): a bare ask from a repo cwd grants the cwd's repo",
              g2 and g2["repo"] == "example/proj" and g2["pr"] == 12, g2)
        transcript("See https://github.com/Third/Repo/pull/12. merge #12 in %s?" % OB)
        check("#120: ask names B, final-paragraph URL names C: nothing (repo cwd)", go(repo, "yes", "x3") is None)
        check("#120: ask names B, final-paragraph URL names C: nothing (no git cwd)", go(plain, "yes", "x3b") is None)
        transcript("See https://github.com/Other-Owner/Other-Repo/pull/12. merge #12 in %s?" % OB)
        g4 = go(repo, "yes", "x4")
        check("#120: ask and URL naming the same repo grant that repo", g4 and g4["repo"] == OB, g4)
        transcript("Ready: merge #5 in %s?" % OB)
        check("#120: typed `merge #7` after an ask for #5 naming a repo: nothing (no git cwd)",
              go(plain, "merge #7", "x5a") is None)
        check("#120: typed `merge #7` after an ask for #5 naming a repo: nothing (repo cwd)",
              go(repo, "merge #7", "x5b") is None)
        transcript("Ready: merge #5?")
        g6b = go(repo, "merge #7", "x6a")
        check("#120: typed `merge #7` after a bare ask for #5 ignores the reply: cwd repo",
              g6b and g6b["repo"] == "example/proj" and g6b["pr"] == 7, g6b)
        transcript("See https://github.com/Third/Repo/pull/7. Anything else?")
        g6c = go(plain, "merge #7", "x6b")
        check("#120: typed `merge #7`, no ask, a URL in the reply, no git cwd: repo null, not the URL's",
              g6c and g6c["pr"] == 7 and g6c["repo"] is None, g6c)
        # stale clearing: one session, same N, a different repo (PR 31: own grant; PR 32: another session's)
        for pr_, who, rp, ts_ in ((31, "sa", "example/proj", 2000.0), (31, "sa", OB, 2001.0),
                                  (32, "sb", "example/proj", 2002.0), (32, "sa", "third/repo", 2003.0),
                                  (32, "sa", OB, 2004.0)):
            add_grant({"repo": rp, "pr": pr_, "ts": ts_, "session": who, "used": False}, ts_, True)
        check("#120: a new grant for another repo drops the same session's older grant for that N",
              find_grant("example/proj", 31, 2005.0) is None and find_grant(OB, 31, 2005.0) is not None)
        check("#120: it drops the same session's other-repo grant too, and keeps another session's",
              find_grant("third/repo", 32, 2005.0) is None and find_grant(OB, 32, 2005.0) is not None
              and (find_grant("example/proj", 32, 2005.0) or {}).get("session") == "sb")

        # round 1 of the #120 review
        transcript("The fix is up at https://github.com/Other-Owner/Other-Repo/pull/12 and approved. Want it merged now?")
        check("#120: typed `merge #12` after a no-ask reply linking another repo's PR: nothing (repo cwd)",
              go(repo, "merge #12", "y1a") is None)
        check("#120: same from the scope root: nothing", go(solo, "merge #12", "y1b") is None)
        transcript("See https://github.com/Third/Repo/pull/12 and https://github.com/Fourth/Repo/pull/12. merge #12?")
        check("#120: a bare ask with two PR URLs to other repos grants nothing from a repo cwd",
              go(repo, "yes", "y4") is None)
        # a named-ask grant must not be clobbered by a later typed `merge #12` after a status reply
        transcript("Approved. merge #12 in %s?" % OB)
        decide({"prompt": "hello", "session_id": "y3", "cwd": repo}, 999.0, cfg3, {})
        info = {}
        gy = decide({"prompt": "yes", "session_id": "y3", "cwd": repo, "transcript_path": tp}, 3000.0, cfg3, {}, info)
        add_grant(gy, 3000.0, bool(info.get("named")))
        check("#120: the named-ask yes is recorded and flagged named",
              gy and gy["repo"] == OB and info.get("named") is True and find_grant(OB, 12, 3001.0) is not None, (gy, info))
        transcript("CI is still pending on other-owner/other-repo #12, I will retry in a minute.")
        info = {}
        gy2 = decide({"prompt": "merge #12", "session_id": "y3", "cwd": repo, "transcript_path": tp}, 3002.0, cfg3, {}, info)
        add_grant(gy2, 3002.0, bool(info.get("named")))
        check("#120: a later typed `merge #12` (cwd repo, not named) leaves the named-ask grant live",
              gy2 and gy2["repo"] == "example/proj" and info.get("named") is False
              and find_grant(OB, 12, 3003.0) is not None, (gy2, info))

        # round 2 of the #120 review: typed URL gate without a question, bare repo name from a scope root,
        # two-URL bare ask from a scope root
        transcript("The fix is up at https://github.com/Other-Owner/Other-Repo/pull/66 and approved.")
        check("#120: typed `merge #66` after a reply (no question mark) linking another repo's PR: nothing (repo cwd)",
              go(repo, "merge #66", "z1a") is None)
        transcript("Intro.\n\nSee https://github.com/Other-Owner/Other-Repo/pull/66.\n\nApproved and ready.")
        check("#120: a URL in a middle paragraph is not the last paragraph: the typed prompt grants the cwd's repo",
              (go(repo, "merge #66", "z1b") or {}).get("repo") == "example/proj")
        transcript("CI is pending on %s #12, I will retry in a minute." % OB)
        check("#120: typed `merge #12` from a scope root after a reply naming one other repo in prose: nothing",
              go(solo, "merge #12", "z2a") is None)
        check("#120 (control): the same reply from a repo cwd grants the cwd's repo (bare text ignored there)",
              (go(repo, "merge #12", "z2b") or {}).get("repo") == "example/proj")
        transcript("CI is pending on example/solo #12, I will retry in a minute.")
        check("#120 (control): a scope root and prose naming the scope child itself grants it",
              (go(solo, "merge #12", "z2c") or {}).get("repo") == "example/solo")
        transcript("See https://github.com/Third/Repo/pull/12 and https://github.com/Fourth/Repo/pull/12. merge #12?")
        check("#120: a bare ask with two PR URLs to other repos grants nothing from a scope root",
              go(solo, "yes", "z3") is None)

        # main() end to end: a named yes drops the session's other-repo grant for that N (the `named` wiring)
        gm = os.path.join(T, "gm", "grants.json")
        os.makedirs(os.path.dirname(gm))
        saved_override, GRANTS_PATH_OVERRIDE = GRANTS_PATH_OVERRIDE, gm
        add_grant({"repo": "example/proj", "pr": 12, "ts": time.time(), "session": "m1", "used": False}, time.time())
        transcript("Approved. merge #12 in %s?" % OB)
        envm = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_ENTRYPOINT"}
        envm["SESSION_NOTES_CONFIG"] = cfgf
        envm["CLAUDE_CODE_ENTRYPOINT"] = "cli"
        main_runs = []
        for ptxt in ("hello", "yes"):
            pl = {"prompt": ptxt, "session_id": "m1", "cwd": repo, "transcript_path": tp}
            main_runs.append(subprocess.run([sys.executable, "-c",
                            "import sys; sys.path.insert(0, %r); import merge_consent as m; "
                            "m.GRANTS_PATH_OVERRIDE = %r; sys.exit(m.main() or 0)"
                            % (os.path.dirname(os.path.realpath(__file__)), gm)],
                           input=json.dumps(pl), env=envm, capture_output=True, text=True))
        check("main(): both subprocess runs exit 0 with empty stderr",
              all(r_.returncode == 0 and r_.stderr == "" for r_ in main_runs),
              [(r_.returncode, r_.stderr) for r_ in main_runs])
        check("main(): a named yes drops the session's same-PR grant for the cwd repo and records the named one",
              find_grant("example/proj", 12) is None and find_grant(OB, 12) is not None,
              (find_grant("example/proj", 12), find_grant(OB, 12)))
        GRANTS_PATH_OVERRIDE = saved_override

        # the decision table: cwd kind x prompt kind x reply kind -> repo | "null" (repo null) | None (no grant)
        NONE = None
        T3 = "third/repo"
        replies = {
            "bare": "Ready: merge #12?",
            "ask-B": "Ready: merge #12 in %s?" % OB,
            "ask-B+url-C": "See https://github.com/Third/Repo/pull/12. merge #12 in %s?" % OB,
            "bare+url-C": "See https://github.com/Third/Repo/pull/12. merge #12?",
            "no-ask+url-C": "See https://github.com/Third/Repo/pull/12. Anything else?",
        }
        cwds = {"repo": repo, "plain": plain, "scope": solo}
        here = {"repo": "example/proj", "plain": "null", "scope": "example/solo"}
        # a typed prompt that ignores the reply's repo hints still refuses a PR URL naming another repo
        urlgate = {"repo": NONE, "plain": "null", "scope": NONE}
        table = {}
        for ck in cwds:
            for pk in ("yes", "typed-12", "typed-7"):
                for rk in replies:
                    if pk in ("yes", "typed-12"):
                        exp = {"bare": here[ck], "ask-B": OB, "ask-B+url-C": NONE,
                               "bare+url-C": {"repo": NONE, "plain": T3, "scope": T3}[ck],
                               "no-ask+url-C": NONE if pk == "yes" else urlgate[ck]}[rk]
                    else:  # a typed #7 against replies about #12: a named repo grants nothing, a URL to another repo too
                        exp = {"bare": here[ck], "ask-B": NONE, "ask-B+url-C": NONE,
                               "bare+url-C": urlgate[ck], "no-ask+url-C": urlgate[ck]}[rk]
                    table[(ck, pk, rk)] = exp
        bad = []
        for (ck, pk, rk), exp in sorted(table.items()):
            transcript(replies[rk])
            typed = {"yes": "yes", "typed-12": "merge #12", "typed-7": "merge #7"}[pk]
            got = go(cwds[ck], typed, "tbl-%s-%s-%s" % (ck, pk, rk))
            have = "NONE" if got is None else ("null" if got["repo"] is None else got["repo"])
            if have != ("NONE" if exp is None else exp):
                bad.append((ck, pk, rk, "want", exp, "got", have))
            elif got is not None and got["pr"] != (7 if pk == "typed-7" else 12):
                bad.append((ck, pk, rk, "pr", got["pr"]))
        check("#120: decision table (%d cases: cwd x prompt x reply)" % len(table), not bad, bad)

        # #107: an injected entry (task notification, peer message) between the ask and the yes
        def claude_tp(*entries):
            with open(tp, "w") as fh:
                for e_ in entries:
                    fh.write(json.dumps(e_) + "\n")

        def asst_at(text, cwd_=None):
            e_ = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
            if cwd_:
                e_["cwd"] = cwd_
            return e_

        def user_(text, kind=None, **extra):
            e_ = {"type": "user", "message": {"content": text}}
            if kind is not None:
                e_["origin"] = kind if not isinstance(kind, str) or kind == "bad-shape" else {"kind": kind}
            e_.update(extra)
            return e_

        ASK12 = "Approved. merge #12?"
        NOTIF = "<task-notification>\n<task-id>abc</task-id>\n<status>completed</status>\n</task-notification>"
        PEER = "Another Claude session sent this message: build finished."
        claude_tp(asst_at(ASK12), user_(NOTIF, "task-notification"))
        check("#107: a yes after the ask with a task notification in between grants",
              (prompt("yes", session="n107a") or {}).get("pr") == 12)
        claude_tp(asst_at(ASK12), user_(PEER, "peer"), user_(NOTIF, "task-notification"), user_("yes", "human"))
        check("#107: a peer message plus a notification, and the current prompt already in the transcript, still grant",
              (prompt("yes", session="n107b") or {}).get("pr") == 12)
        claude_tp(asst_at(ASK12), user_("no, rebase first", "human"), user_(NOTIF, "task-notification"))
        check("#107: a real human 'no' before a notification still voids the yes",
              prompt("yes", session="n107c") is None)
        claude_tp(asst_at(ASK12), user_(NOTIF, "task-notification"), user_("no, rebase first", "human"))
        check("#107: a real human 'no' after a notification still voids the yes",
              prompt("yes", session="n107d") is None)
        claude_tp(asst_at(ASK12), user_("no, rebase first"), user_(NOTIF, "task-notification"))
        check("#107: a human entry with no origin field counts as human and voids",
              prompt("yes", session="n107e") is None)
        # adversarial: injected-LOOKING text from a human never counts as injected; only the structured origin does
        claude_tp(asst_at(ASK12), user_(NOTIF))
        check("#107 adversarial: notification-shaped text with no origin voids (a human may have typed it)",
              prompt("yes", session="n107f") is None)
        claude_tp(asst_at(ASK12), user_(NOTIF, "human"))
        check("#107 adversarial: notification-shaped text with origin human voids",
              prompt("yes", session="n107g") is None)
        for bad_, nm_ in (("system", "an unknown origin kind"), ("bad-shape", "a non-dict origin"),
                          ("Task-Notification", "a different-case kind")):
            claude_tp(asst_at(ASK12), user_(NOTIF, bad_))
            check("#107 adversarial: %s voids" % nm_, prompt("yes", session="n107h" + nm_[:4]) is None)
        claude_tp(asst_at(ASK12), user_("hold on", None, origin={"kind": ["task-notification"]}))
        check("#107 adversarial: an unhashable origin kind voids and does not crash",
              prompt("yes", session="n107i") is None)
        # an injected entry is never itself a yes, and never undoes a human 'no'
        claude_tp(asst_at(ASK12), user_("no, rebase first", "human"), user_("yes", "task-notification"),
                  user_("yes", "peer"))
        check("#107 adversarial: injected entries reading 'yes' do not undo a human 'no'",
              prompt("go", session="n107j") is None)
        check("#107 adversarial: a peer message or notification text as the prompt itself grants nothing",
              prompt(PEER + " merge #12", session="n107k") is None and prompt(NOTIF, session="n107l") is None)
        claude_tp(asst_at(ASK12), user_("yes", "peer"))
        check("#107 adversarial: a prompt that is not a plain affirmative grants nothing even after injected 'yes' entries",
              prompt("merge #12 and #13", session="n107m") is None)

        # #117: the cwd the session had when it asked stands in when the cwd at the yes is no checkout
        claude_tp(asst_at("Ready: merge #12?", repo))
        check("#117: ask written in a checkout, yes typed from a non-git folder: the ask's repo is recorded",
              (at(plain, "", "n117a") or {}).get("repo") == "example/proj")
        claude_tp(asst_at("Ready: merge #12?", plain))
        check("#117 (control): the ask was not in a checkout either: repo null",
              (at(plain, "", "n117b") or {}).get("repo", "x") is None)
        claude_tp(asst_at("Ready: merge #12?", kid))
        check("#117: the cwd at the yes wins over the ask's cwd when it is a checkout",
              (prompt("yes", session="n117c") or {}).get("repo") == "example/proj")
        claude_tp(asst_at("See https://github.com/Third/Repo/pull/12. merge #12?", repo))
        check("#117: a PR URL for another repo against the ask's cwd repo grants nothing",
              at(plain, "", "n117d") is None)
        claude_tp(asst_at("Ready: merge #12 in other-owner/other-repo?", repo))
        check("#117: a repo named in the ask wins over the ask's cwd",
              (at(plain, "", "n117e") or {}).get("repo") == "other-owner/other-repo")
        claude_tp(asst_at("Ready: merge #12?", os.path.join(T, "gone")))
        check("#117: an ask cwd that no longer exists adds nothing: repo null",
              (at(plain, "", "n117f") or {}).get("repo", "x") is None)
        claude_tp(asst_at("Ready: merge #5?", repo))
        g117 = go(plain, "merge #7", "n117g")
        check("#117: a typed `merge #7` after an ask about #5 does not borrow the ask's cwd",
              g117 is not None and g117["repo"] is None, g117)
        claude_tp(asst_at("Ready: merge #12?", repo))
        check("#117: a typed `merge #12` after the ask for #12 uses the ask's cwd from a non-git folder",
              (go(plain, "merge #12", "n117h") or {}).get("repo") == "example/proj")

        # #134: bare owner/repo gate from a scope root; tokens that cannot be a repo are ignored
        check("#134: _bare_repos drops a date, and/or and a file path, keeps a real repo",
              _bare_repos("On 11/28 see bin/wt.py and/or src/x.json and Acme/Widget.") == {"acme/widget"}
              and _bare_repos("vercel/next.js") == {"vercel/next.js"}, _bare_repos("On 11/28 see bin/wt.py"))
        for i_, line_ in enumerate(("Fixed on 11/28. Want it merged?", "See bin/wt.py. Want it merged?",
                                    "Either this and/or that. Want it merged?",
                                    "Fixed on 11/28 in bin/wt.py and/or hooks/x.py. Want it merged?")):
            transcript(line_)
            check("#134: from a scope root %r does not block a typed `merge #12`" % line_.split(".")[0],
                  (go(solo, "merge #12", "n134a%d" % i_) or {}).get("repo") == "example/solo")
        transcript("Done on 11/28 and see %s. Want it merged?" % OB)
        check("#134: a date beside one other repo still refuses from a scope root", go(solo, "merge #12", "n134b") is None)
        transcript("See %s and bin/wt.py. Want it merged?" % OB)
        check("#134: another repo plus a path refuses (it skipped the gate when two tokens counted)",
              go(solo, "merge #12", "n134c") is None)
        transcript("See %s and third/repo. Want it merged?" % OB)
        check("#134: two other repos refuse from a scope root", go(solo, "merge #12", "n134d") is None)
        transcript("See example/solo and %s. Want it merged?" % OB)
        check("#134: the scope child plus another repo refuses", go(solo, "merge #12", "n134e") is None)
        transcript("See vercel/next.js. Want it merged?")
        check("#134: a repo whose name ends in .js is still a repo (fails safe)", go(solo, "merge #12", "n134f") is None)
        transcript("See https://github.com/Third/Repo/pull/12. merge #12?\n\n**")
        check("#134: a closers-only paragraph after the ask does not hide the ask's PR URL (repo cwd)",
              go(repo, "yes", "n134g") is None)
        transcript("See https://github.com/Third/Repo/pull/12 and https://github.com/Fourth/Repo/pull/12. merge #12?")
        check("#134: a bare ask with two PR URLs to other repos grants nothing with no git cwd",
              go(plain, "yes", "n134h") is None)
        transcript("Fixed in bin/wt.py. merge #12?")
        check("#134: a date and a path in a bare ask do not become the repo (no git cwd: null)",
              (go(plain, "yes", "n134i") or {}).get("repo", "x") is None)

        # ---- consent-phrasing: injected prompts, typed repo, first-line affirmatives, reasons, Codex parity
        check("the sandbox grants and reasons files sit under the sandbox",
              os.path.dirname(grants_path()).startswith(T) and os.path.dirname(reasons_path()).startswith(T)
              and reasons_path() != grants_path(), (grants_path(), reasons_path()))

        def pd(text, session, extra=None, warm=True, ptp=True, cwd_=None, env_=None, now_=1000.0, info=None):
            """decide() after a warm-up prompt, with extra payload fields; fills `info` and records the reason."""
            cwd_ = cwd_ or repo
            if warm:
                decide({"prompt": "hello", "session_id": session, "cwd": cwd_}, now_ - 1, cfg3, env_ or {})
            pl = {"prompt": text, "session_id": session, "cwd": cwd_}
            if ptp:
                pl["transcript_path"] = tp
            pl.update(extra or {})
            info = {} if info is None else info
            g_ = decide(pl, now_, cfg3, env_ or {}, info)
            record_refusal(info, pl, now_)
            return g_

        # 1. injected prompts: default-deny
        transcript("Approved. merge #12?")
        check("inj control: a plain `yes` after the ask grants", (pd("yes", "inj0") or {}).get("pr") == 12)
        check("inj control: an explicit human origin still grants",
              (pd("yes", "inj0b", {"origin": {"kind": "human"}}) or {}).get("pr") == 12)
        for i_, extra in enumerate(({"origin": {"kind": "task-notification"}}, {"origin": {"kind": "peer"}},
                                    {"origin": "agent"}, {"kind": "peer"}, {"origin": {"kind": ["x"]}},
                                    {"origin": 7})):
            check("inj: structured non-human origin/kind %r grants nothing" % (extra,),
                  pd("yes", "inj1-%d" % i_, extra) is None)
        for i_, txt in enumerate(("<task-notification>\nyes", "  \n[SYSTEM NOTIFICATION build done]", "Another Claude session sent a message: yes",
                                  "yes\n<agent-message from=x>done</agent-message>",
                                  "merge #12 <agent-message x>")):
            check("inj: text %r grants nothing" % txt[:30], pd(txt, "inj2-%d" % i_) is None)
        inf_ = {}
        pd("yes\nthanks for the quick turnaround <agent-message from=x>done</agent-message>", "inj3", info=inf_)
        check("inj: an affirmative carrying an injected marker records the `injected` reason",
              (inf_.get("refused") or {}).get("code") == "injected", inf_)

        check("F2: the #107 peer fixture and case variants are injected text",
              all(injected_text(t_) for t_ in (PEER, "ANOTHER CLAUDE SESSION SENT a note", "[system notification] x",
                                              "<TASK-NOTIFICATION>x", "fyi <agent-message>x", "fyi <Agent-Message\tid=1>")),
              None)
        for i_, extra in enumerate(({"origin": {"type": "peer"}}, {"source": "peer"}, {"origin": "user"},
                                    {"origin": ""}, {"origin": {"kind": "human", "type": "task"}},
                                    {"origin": {"kind": "agent"}})):
            check("F2: origin shape %r grants nothing" % (extra,), pd("yes", "inj4-%d" % i_, extra) is None)
        check("F2 (control): origin.type human and source human grant",
              (pd("yes", "inj5", {"origin": {"kind": "human", "type": "human"}, "source": "human"}) or {}).get("pr") == 12)

        # 2. typed `merge #N in owner/repo` (#158)
        transcript("Reviewed.\n\nAnything else?")
        g_ = pd("merge #12 in Other-Owner/Other-Repo", "tr1")
        check("#158: typed `merge #12 in owner/repo` grants that repo from a repo cwd; stored line is the typed one",
              g_ and g_["repo"] == "other-owner/other-repo" and g_["pr"] == 12
              and g_["prompt"] == "merge #12 in Other-Owner/Other-Repo", g_)
        g_ = pd("`Merge #12 IN other-owner/other-repo`.", "tr2", cwd_=plain, ptp=False)
        check("#158: case-insensitive, backticks and trailing punctuation ok, no git cwd, no transcript",
              g_ and g_["repo"] == "other-owner/other-repo" and g_["pr"] == 12, g_)
        g_ = pd("merge #12 in example/solo", "tr2b", cwd_=solo)
        check("#158: from a scope root the typed repo beats the scope child's",
              (g_ or {}).get("repo") == "example/solo", g_)
        for i_, txt in enumerate(("merge #12 in a/b and c/d", "merge #12 and #13 in a/b", "don't merge #12 in a/b",
                                  "merge #12 in a", "merge #12 in a/b/c")):
            check("#158: %r grants nothing" % txt, pd(txt, "tr3-%d" % i_) is None)
        inf_ = {}
        g_ = pd("merge #12 in a/b now", "tr3-g", info=inf_)
        check("#158: `merge #12 in a/b now` grants #12 for a/b and stores the rest (inverted, #240)",
              g_ and g_["pr"] == 12 and g_["repo"] == "a/b" and g_["prompt"] == "merge #12 in a/b now"
              and inf_.get("more") is True, (g_, inf_))
        transcript("Ready: merge #12 in %s?" % OB)
        check("#158: typed repo equal to the ask's repo and N grants",
              (pd("merge #12 in %s" % OB, "tr4") or {}).get("repo") == OB)
        check("#158: typed repo differing from the ask's repo grants nothing",
              pd("merge #12 in third/repo", "tr5") is None)
        check("#158: the ask names another N with a repo: typed `merge #7 in <that repo>` grants nothing",
              pd("merge #7 in %s" % OB, "tr6") is None)
        transcript("Ready: merge #5?")
        check("#158: a bare ask for another N does not stop a typed `merge #7 in owner/repo`",
              (pd("merge #7 in %s" % OB, "tr7") or {}).get("pr") == 7)
        transcript("See https://github.com/Third/Repo/pull/12. Anything else?")
        check("#158: a PR URL for another repo in the last paragraph grants nothing",
              pd("merge #12 in %s" % OB, "tr8") is None)
        check("#158 (control): a PR URL for the typed repo grants",
              (pd("merge #12 in third/repo", "tr9") or {}).get("repo") == "third/repo")

        # 3. the reply rule: the prompt STARTS with an affirmative, anything may follow; the whole reply is stored
        transcript("Approved. merge #12?")

        def reply(text, session, **kw):
            inf = {}
            g_ = pd(text, session, info=inf, **kw)
            return g_, inf

        for i_, txt in enumerate(("yes, and do xyz", "Yes. Also bump the version", "ok go", "yes\nrun the tests first",
                                  "Y! thanks", "do it, then update the docs", "Merge it.\nAnd tag the release.",
                                  "yes.\nok I want a standing rule to make feature branches for each change.",
                                  "yes but wait", "yes\nno wait", "yes\nis CI green?", "yes\nonce #86 lands",
                                  # round-2 review phrasings: the session must read and honor them (the hook cannot)
                                  "yes\nrun the full test suite again and then go ahead",
                                  "yes\nso long as the tests pass on all three versions",
                                  "yes\nI changed my mind please leave it alone for now",
                                  "yes\noops wrong window, please ignore that and do nothing",
                                  "yes\nlet me check with Dana and get back to you",
                                  "yes\nnevermind", "yes\nnope", "yes\ncancel that", "yes\nassuming Dana signed off",
                                  "yes\npending legal", "yes\nexcept the docs change", "yes\nhang on")):
            g_, inf = reply(txt, "rp-%d" % i_)
            check("reply: %r grants #12, stores the full reply and flags the extra text" % txt[:34],
                  g_ and g_["pr"] == 12 and g_["prompt"] == txt.strip() and inf.get("more") is True, (g_, inf))
        g_, inf = reply("yes", "rp-bare")
        check("reply: a bare yes grants, stores `yes` and flags nothing", g_ and g_["prompt"] == "yes" and inf.get("more") is False, (g_, inf))
        g_, inf = reply("Yep!!", "rp-bare2")
        check("reply: punctuation alone after the yes is not extra text", g_ and inf.get("more") is False, (g_, inf))
        long_ = "yes\n" + "\n".join("line %d of a long reply" % i_ for i_ in range(60))
        g_, inf = reply(long_, "rp-long")
        check("reply: the stored reply is capped at 500 characters and keeps its newlines",
              g_ and len(g_["prompt"]) == REPLY_CAP and g_["prompt"].count("\n") > 5 and g_["prompt"] == long_.strip()[:REPLY_CAP], g_)
        ctx_ = json.loads(more_context({"pr": 12, "repo": "example/proj"}))["hookSpecificOutput"]
        check("reply: the context text and shape",
              ctx_["hookEventName"] == "UserPromptSubmit" and ctx_["additionalContext"] == (
                  "Merge consent for #12 in example/proj recorded from the user's reply. The user's reply has more after the yes: "
                  "do what it asks and honor any condition before running wt merge; if it takes the yes back "
                  "or names a different PR, do not merge; if it is a question, or does not answer the merge "
                  "question, answer it and ask the merge question again instead of merging."), ctx_)
        check("N1: the context names the question case and says the USER's reply, never `your reply`",
              "if it is a question, or does not answer the merge question, answer it and ask the merge "
              "question again instead of merging" in ctx_["additionalContext"]
              and "your reply" not in ctx_["additionalContext"], ctx_)
        # N2 (#183 round 3): a prompt queued before the ask was written is not an answer to it
        def tsd(entry, ts):
            entry = dict(entry)
            if ts:
                entry["timestamp"] = ts
            return entry

        def enq(text, ts):
            e_ = {"type": "queue-operation", "operation": "enqueue", "content": text}
            if ts:
                e_["timestamp"] = ts
            return e_

        T1, T2, T3 = "2026-12-01T10:00:00.000Z", "2026-12-01T10:00:05.000Z", "2026-12-01T10:00:09.000Z"
        ask_ = "Approved. merge #12?"
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("ok now also update the docs", T1),
                  tsd(asst_at(ask_), T2))
        inf = {}
        g_ = pd("ok now also update the docs", "q1", info=inf)
        check("N2: a prompt queued before the ask entry is refused as typed_before_ask",
              g_ is None and (inf.get("refused") or {}).get("code") == "typed_before_ask", (g_, inf))
        check("N2: typed_before_ask has a reason text", "typed while the session was still working"
              in REASON_TEXT["typed_before_ask"])
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), tsd(asst_at(ask_), T2), enq("ok go", T3))
        check("N2 control: a prompt queued AFTER the ask entry still grants",
              (pd("ok go", "q2") or {}).get("pr") == 12)
        claude_tp(user_("hi"), tsd(asst_at(ask_), T2))
        check("N2 control: no queue entry: grants", (pd("ok go", "q3") or {}).get("pr") == 12)
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("ok go", T1), tsd(asst_at(ask_), None))
        check("N2: the ask entry has no timestamp: nothing is invented, the yes grants",
              (pd("ok go", "q4") or {}).get("pr") == 12)
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("ok go", None), tsd(asst_at(ask_), T2))
        check("N2: the queue entry has no timestamp: the yes grants", (pd("ok go", "q5") or {}).get("pr") == 12)
        claude_tp(user_("hi"), enq("ok go", T1), user_("ok go"), tsd(asst_at("done"), T1), user_("next"),
                  tsd(asst_at(ask_), T2))
        check("N2: an older queued copy of the same words from an earlier turn does not refuse",
              (pd("ok go", "q6") or {}).get("pr") == 12)
        check("N2: a typed `merge #12` is never refused for queue entries",
              (pd("merge #12", "q7") or {}).get("pr") == 12)
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("merge #12", T1), tsd(asst_at(ask_), T2))
        check("N2: a typed `merge #12` queued before the ask still grants (it names the PR itself)",
              (pd("merge #12", "q8") or {}).get("pr") == 12)

        def qop(op, text, ts):
            e_ = {"type": "queue-operation", "operation": op}
            if text is not None:
                e_["content"] = text
            if ts:
                e_["timestamp"] = ts
            return e_

        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("yes", T1), qop("remove", "yes", T1),
                  tsd(asst_at(ask_), T2))
        check("N2 (queue): enqueue, remove, ask, fresh yes: the consumed copy does not refuse",
              (pd("yes", "q9") or {}).get("pr") == 12)
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("yes", T1), qop("popAll", "yes", T1),
                  tsd(asst_at(ask_), T2))
        check("N2 (queue): enqueue, popAll, ask, fresh yes: the withdrawn copy does not refuse",
              (pd("yes", "q10") or {}).get("pr") == 12)
        # shape 1 (real): the prompt's own delivery dequeue is written before the ask line
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("yes", T1), qop("dequeue", None, T2),
                  tsd(asst_at(ask_), T2))
        inf = {}
        g_ = pd("yes", "q11", info=inf)
        check("N2 (queue): a dequeue written before the ask line does not cancel a prompt queued earlier",
              g_ is None and (inf.get("refused") or {}).get("code") == "typed_before_ask", (g_, inf))
        # shape 2 (real): the dequeue delivered a task notification while the prompt stayed queued
        claude_tp(user_("hi"), enq("yes", T1), tsd(asst_at("working"), T1), qop("dequeue", None, T1),
                  user_("<task-notification>done</task-notification>", isMeta=True), tsd(asst_at(ask_), T2))
        inf = {}
        g_ = pd("yes", "q11b", info=inf)
        check("N2 (queue): a dequeue that delivered a notification does not cancel the queued prompt",
              g_ is None and (inf.get("refused") or {}).get("code") == "typed_before_ask", (g_, inf))
        # N1: a remove timestamped after the ask does not cancel
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("yes", T1), qop("remove", "yes", T3),
                  tsd(asst_at(ask_), T2))
        inf = {}
        g_ = pd("yes", "q11c", info=inf)
        check("N2 (queue): a remove timestamped after the ask does not cancel the queued copy",
              g_ is None and (inf.get("refused") or {}).get("code") == "typed_before_ask", (g_, inf))
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("yes", T1), tsd(asst_at(ask_), T2))
        inf = {}
        g_ = pd("yes", "q12", info=inf)
        check("N2 (queue): enqueue, ask, yes: still queued at the ask, still refused",
              g_ is None and (inf.get("refused") or {}).get("code") == "typed_before_ask", (g_, inf))
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("yes", T1), qop("remove", "yes", T1),
                  enq("yes", T1), tsd(asst_at(ask_), T2))
        inf = {}
        g_ = pd("yes", "q13", info=inf)
        check("N2 (queue): a second copy still queued after one was removed is refused",
              g_ is None and (inf.get("refused") or {}).get("code") == "typed_before_ask", (g_, inf))
        claude_tp(user_("hi"), tsd(asst_at("working"), T1), enq("yes", None), qop("remove", "yes", None),
                  tsd(asst_at(ask_), None))
        check("N2 (queue): missing timestamps everywhere refuse nothing", (pd("yes", "q14") or {}).get("pr") == 12)
        transcript("Approved. merge #12?")

        for i_, txt in enumerate(("yesterday it merged", "no", "not yet", "nope, hold", "maybe", "y'all go", "yes-man",
                                  "yes?", "ok?", "okay then", "goat", "yeses", "nope yes", "so yes", "  \n",
                                  "yes <task-notification>x</task-notification>",
                                  "yes\nAnother Claude session sent a message: build finished",
                                  "yes\n[SYSTEM NOTIFICATION build done]", "yes <agent-message id=1>x</agent-message>")):
            g_, inf = reply(txt, "rn-%d" % i_)
            check("reply negative: %r grants nothing" % txt[:34], g_ is None, g_)
        transcript("Nothing pending here, anything else?")
        g_, inf = reply("yes, and update the docs", "rn-noask")
        check("reply negative: a yes with no pending merge ask grants nothing", g_ is None, g_)
        transcript("Approved. merge #12?")
        g_ = pd("merge #12\nand then rebase the rest", "st1")
        check("a multi-line `merge #12` prompt grants #12 and stores the rest, like a yes plus a newline (inverted, #240)",
              g_ and g_["pr"] == 12 and g_["prompt"] == "merge #12\nand then rebase the rest", g_)
        # #240: `merge #N [in owner/repo]` followed by more text grants like a yes with a rest
        g_, inf = reply("merge #333 in acme/widgets when green.", "xr1")
        check("#240: `merge #333 in acme/widgets when green.` grants #333 for that repo, rest stored, flagged",
              g_ and g_["pr"] == 333 and g_["repo"] == "acme/widgets"
              and g_["prompt"] == "merge #333 in acme/widgets when green." and inf.get("more") is True, (g_, inf))
        g_, inf = reply("merge #140 in acme/gadgets.  when is the next /nit-sweep ?", "xr2")
        check("#240: a trailing `.` on the repo token is stripped, the question after it is the rest",
              g_ and g_["pr"] == 140 and g_["repo"] == "acme/gadgets" and inf.get("more") is True, (g_, inf))
        g_, inf = reply("`Merge #140 in Acme/Gadgets` when green", "xr3")
        check("#240: case-insensitive, backticks ok, repo lowercased",
              g_ and g_["pr"] == 140 and g_["repo"] == "acme/gadgets", (g_, inf))
        g_, inf = reply("merge #12, after the docs build", "xr4")
        check("#240: `merge #12, ...` (no repo) grants #12 from the cwd and flags the rest",
              g_ and g_["pr"] == 12 and g_["repo"] == "example/proj" and inf.get("more") is True, (g_, inf))
        g_, inf = reply("merge #12", "xr5")
        check("#240 (control): the exact form still grants and flags nothing", g_ and g_["pr"] == 12 and inf.get("more") is False, (g_, inf))
        for i_, txt in enumerate(("merge #140x", "merge #14O", "merge #140x in a/b", "merge #12-ish later")):
            g_, inf = reply(txt, "xb-%d" % i_)
            check("#240: %r grants nothing (N must end at a boundary)" % txt, g_ is None, g_)
        for i_, txt in enumerate(("merge #140 and #141", "merge #140, then #141", "merge #140 in a/b and #141")):
            g_, inf = reply(txt, "xm-%d" % i_)
            check("#240: %r grants nothing for either PR and records explicit_multi_pr" % txt,
                  g_ is None and (inf.get("refused") or {}).get("code") == "explicit_multi_pr", (g_, inf))
        for i_, txt in enumerate(("merge #12 in a", "merge #12 in a/b/c later", "merge #12 in a/b and c/d")):
            g_, inf = reply(txt, "xp-%d" % i_)
            check("#240: %r grants nothing and records explicit_bad_repo" % txt,
                  g_ is None and (inf.get("refused") or {}).get("code") == "explicit_bad_repo", (g_, inf))
        for i_, txt in enumerate(("merge #12?", "merge #12 in a/b?", "merge #12 in a/b is that one ready?")):
            g_, inf = reply(txt, "xq-%d" % i_)
            check("#240 review B1: %r is a question and grants nothing (explicit_question)" % txt,
                  g_ is None and (inf.get("refused") or {}).get("code") == "explicit_question", (g_, inf))
        g_, inf = reply("merge #140 in acme/gadgets.  when is the next /nit-sweep ?", "xq-ok")
        check("#240 review B1: a later separate question sentence is only the rest and grants",
              g_ and g_["pr"] == 140 and g_["repo"] == "acme/gadgets" and inf.get("more") is True, (g_, inf))
        for i_, txt in enumerate(("merge #12 now in a/b", "merge #333 when green in acme/widgets",
                                  "merge #12 and https://github.com/a/b/pull/13")):
            g_, inf = reply(txt, "xn-%d" % i_)
            check("#240 review B2: %r (head names no repo, rest names one) grants nothing" % txt,
                  g_ is None and (inf.get("refused") or {}).get("code") == "explicit_bad_repo", (g_, inf))
        for i_, txt in enumerate(("merge #12 in a/b when tests/lint pass", "merge #12 in a/b when CI/CD is green")):
            g_, inf = reply(txt, "xo-%d" % i_)
            check("#240 review N1: %r grants (a slash word that cannot be a repo is not a second repo)" % txt,
                  g_ and g_["pr"] == 12 and g_["repo"] == "a/b", (g_, inf))
        check("#240: the same PR number repeated in the rest is not ambiguous",
              (reply("merge #12 once #12 is green", "xs1")[0] or {}).get("pr") == 12)
        check("#240: the retraction in the rest is left to the session, as after a yes (grants, flags)",
              (reply("merge #12 ... actually no, don't", "xs2")[1]).get("more") is True)
        check("#240: the more-context text for a typed rest is the shared one",
              json.loads(more_context({"pr": 12, "repo": "example/proj"}))["hookSpecificOutput"]["additionalContext"].startswith(
                  "Merge consent for #12 in example/proj recorded from the user's reply."))
        long_ = "merge #12 in a/b " + "x" * 600
        g_, inf = reply(long_, "xl1")
        check("#240: the stored reply is capped at 500 characters", g_ and len(g_["prompt"]) == REPLY_CAP, g_)
        for txt_, want_ in (("merge #333 in acme/widgets when green.", "merge #333 in acme/widgets"),
                            ("`Merge #12` now", "Merge #12"), ("merge #12\nand then rebase", "merge #12")):
            check("#240: public_reply(%r) is only the head" % txt_[:30], public_reply(txt_) == want_, public_reply(txt_))
        rollout(started, done("Approved. merge #12?"))
        g_, inf = reply("merge #12 in a/b when green", "xc1", env_=cx)
        check("#240 codex: the typed rest grants and flags the same way",
              g_ and g_["pr"] == 12 and g_["repo"] == "a/b" and inf.get("more") is True, (g_, inf))
        transcript("Approved. merge #12?")
        g_, inf = reply("merge #12 in other-owner/other-repo", "rx1")
        check("reply: the typed explicit path stores its line and flags nothing",
              g_ and g_["repo"] == "other-owner/other-repo" and g_["prompt"] == "merge #12 in other-owner/other-repo"
              and inf.get("more") is False, (g_, inf))
        rollout(started, done("Approved. merge #12?"))
        g_, inf = reply("yes, and run the docs build first", "rcx1", env_=cx)
        check("reply: the Codex rollout path stores the full reply and flags it",
              g_ and g_["pr"] == 12 and g_["prompt"] == "yes, and run the docs build first" and inf.get("more") is True, (g_, inf))
        rollout(started, done("Approved. merge #12?"),
                {"type": "event_msg", "payload": {"type": "user_message", "message": "no, rebase first"}})
        check("reply: a Codex human message between the ask and the yes still voids a long yes",
              reply("yes, and run the docs build first", "rcx2", env_=cx)[0] is None)
        transcript("Approved. merge #12 in %s?" % OB)

        def run_main(texts, session, gpath, cwd_=None):
            outs_ = []
            for ptxt in texts:
                pl = {"prompt": ptxt, "session_id": session, "cwd": cwd_ or repo, "transcript_path": tp}
                r_ = subprocess.run([sys.executable, "-c",
                                     "import sys; sys.path.insert(0, %r); import merge_consent as m; "
                                     "m.GRANTS_PATH_OVERRIDE = %r; sys.exit(m.main() or 0)"
                                     % (os.path.dirname(os.path.realpath(__file__)), gpath)],
                                    input=json.dumps(pl), env=envm, capture_output=True, text=True)
                outs_.append(r_)
            return outs_

        gm3 = os.path.join(T, "gm3", "grants.json")
        os.makedirs(os.path.dirname(gm3))
        o1_, o2_ = run_main(["hello", "yes, and bump the version first"], "m3", gm3)
        ctx3_ = json.loads(o2_.stdout)["hookSpecificOutput"]["additionalContext"] if o2_.stdout.strip() else ""
        check("main(): a yes with extra text prints exactly one additionalContext line naming the PR and repo",
              o1_.stdout == "" and o2_.returncode == 0 and o2_.stderr == "" and o2_.stdout.count("\n") == 1
              and "Merge consent for #12 in %s recorded from the user's reply." % OB in ctx3_, (o2_.stdout, o2_.stderr))
        check("main(): the stored grant holds the full reply",
              any(g_["prompt"] == "yes, and bump the version first"
                                                     for g_ in _read(gm3)), _read(gm3))
        gm4 = os.path.join(T, "gm4", "grants.json")
        os.makedirs(os.path.dirname(gm4))
        o1_, o2_ = run_main(["hello", "yes"], "m4", gm4)
        check("main(): a bare yes prints nothing", o2_.returncode == 0 and o2_.stdout == "" and o2_.stderr == ""
              and len(_read(gm4)) == 1, (o2_.stdout, o2_.stderr))
        # N6: a grant with no resolved repo counts as no recorded yes to wt (audit mode), so the hook must not tell the session it is recorded
        transcript("Approved. merge #12?")
        gm5 = os.path.join(T, "gm5", "grants.json")
        os.makedirs(os.path.dirname(gm5))
        o1_, o2_ = run_main(["hello", "yes, and bump the version first"], "m5", gm5, cwd_=plain)
        check("N6: a null-repo grant is stored but no `recorded` context line is printed",
              o2_.returncode == 0 and o2_.stdout == "" and o2_.stderr == ""
              and [g_.get("repo") for g_ in _read(gm5)] == [None], (o2_.stdout, o2_.stderr, _read(gm5)))

        # 5. reasons
        T0 = 20000.0
        tick = [0]

        def why(text, session, **kw):
            inf = {}
            tick[0] += 1
            g_ = pd(text, session, info=inf, now_=T0 + tick[0], **kw)
            return (inf.get("refused") or {}).get("code"), g_

        transcript("Approved. merge #91?")
        check("reason: first prompt of a session", why("yes", "rs1", warm=False)[0] == "first_prompt")
        claude_tp(asst_at("Shall I build it?"))
        check("reason: a bare yes after a non-merge question records nothing (even a first prompt)",
              why("yes", "rs1b", warm=False)[0] is None and why("yes", "rs1c")[0] is None)
        claude_tp(asst_at("Approved. merge #91?"), user_("<task-notification>x</task-notification>", "task-notification"))
        check("reason: a yes after a merge ask, voided by an injected entry, records the reason",
              why("yes\nthanks for the quick turnaround <agent-message x>", "rs1d")[0] == "injected")
        transcript("Approved. merge #91?")
        check("reason: injected", why("yes\nthanks for the quick turnaround <agent-message x>", "rs2")[0] == "injected")
        check("reason: no transcript, nothing to tie the yes to a merge: nothing recorded", why("yes", "rs3", ptp=False)[0] is None)
        with open(tp, "w") as fh:
            for e in (asst_at("Approved. merge #91?"), user_("no, rebase first")):
                fh.write(json.dumps(e) + "\n")
        check("reason: a human prompt between the ask and the yes", why("yes", "rs4")[0] == "human_between")
        transcript("Both: merge #91 and merge #92?")
        check("reason: the ask names two PRs", why("yes", "rs5")[0] == "ask_not_single")
        transcript("See https://github.com/Third/Repo/pull/91. merge #91 in %s?" % OB)
        check("reason: repo conflict (the ask names B, a URL names C)", why("yes", "rs6")[0] == "repo_conflict")
        transcript("Approved. merge #91?")
        code_, g_ = why("yes", "rs7", cwd_=plain)
        check("reason: repo unresolved still grants a null-repo grant, and records why",
              code_ == "repo_unresolved" and g_ and g_["repo"] is None, (code_, g_))
        check("reason: a prompt that is no yes and no merge records nothing", why("thanks", "rs8")[0] is None)
        check("reason: a granted yes records nothing", why("yes", "rs9")[0] is None)
        rs_ = newest_reason(91, T0 + 10)
        check("newest_reason: the newest for the PR (repo_unresolved came last)",
              rs_ and rs_["code"] == "repo_unresolved" and rs_["pr"] == 91 and rs_["session"] == "rs7", rs_)
        check("newest_reason: the newest PR-less reason answers for a PR with none of its own",
              (newest_reason(555, T0 + 10) or {}).get("code") == "ask_not_single", newest_reason(555, T0 + 10))
        # F3: a reason older than the newest grant for that PR and repo, or from another session, is not shown
        add_reason(77, "first_prompt", 100.0, "sA")
        add_grant({"repo": "example/proj", "pr": 77, "ts": 200.0, "session": "sA", "used": False}, 200.0)
        check("F3: a reason older than the newest grant for that PR and repo is dropped",
              (newest_reason(77, 300.0, "example/proj") or {}).get("session") != "sA"
              and (newest_reason(77, 300.0) or {}).get("session") != "sA")
        add_reason(77, "repo_conflict", 250.0, "sA")
        add_reason(77, "no_reply", 260.0, "sB")
        check("F3 (control): a reason newer than the grant shows; the newest wins without a session",
              (newest_reason(77, 300.0, "example/proj") or {}).get("code") == "no_reply")
        check("F3: with a session, other sessions' reasons are dropped",
              (newest_reason(77, 300.0, "example/proj", "sA") or {}).get("code") == "repo_conflict"
              and newest_reason(77, 300.0, "example/proj", "sC") is None)
        check("F3: a grant for another repo does not drop the reason",
              (newest_reason(77, 300.0, "other/repo") or {}).get("code") == "no_reply")
        # N5 (#183 round 3): a caller that knows its own session sees only its own PR-less reasons
        add_reason(None, "ask_not_single", T0 + 20, "sX")
        check("N5: prless_session: another session's PR-less reason is not shown",
              newest_reason(556, T0 + 25, prless_session="sY") is None, newest_reason(556, T0 + 25, prless_session="sY"))
        check("N5: prless_session: its own PR-less reason is shown",
              (newest_reason(556, T0 + 25, prless_session="sX") or {}).get("code") == "ask_not_single")
        check("N5 (control): without prless_session the newest PR-less reason still answers",
              (newest_reason(556, T0 + 25) or {}).get("session") == "sX")
        add_reason(556, "no_reply", T0 + 21, "sZ")
        check("N5: a reason recorded for the PR itself is shown whatever prless_session says",
              (newest_reason(556, T0 + 25, prless_session="sY") or {}).get("code") == "no_reply")
        # N3: what goes on the public PR comment
        for txt_, want_ in (("yes", "yes"), ("Yes, and also bump the version", "Yes"), ("ok go\nask Dana @someone #86", "ok"),
                            ("Merge it.\nAnd tag the release.", "Merge it"), ("do it, then update docs", "do it"),
                            ("merge #12", "merge #12"), ("`Merge #12 in a/b`.", "`Merge #12 in a/b`."),
                            ("hello", ""), ("", "")):
            check("N3: public_reply(%r) is %r" % (txt_[:30], want_), public_reply(txt_) == want_, public_reply(txt_))
        check("N3: public_reply never carries the text after the yes",
              "Dana" not in public_reply("yes\nask Dana @someone #86") and "#86" not in public_reply("yes\nonce #86 lands"))
        check("newest_reason: expires after the TTL", newest_reason(91, T0 + TTL + 100) is None)
        raw_ = open(reasons_path()).read()
        check("reasons never hold the prompt text", "rebase first" not in raw_ and "agent-message" not in raw_
              and '"yes"' not in raw_, raw_[:200])
        add_reason(91, "no_reply", T0 + KEEP + 100, "late")
        check("reasons are pruned by KEEP like grants",
              [r_["session"] for r_ in _read(reasons_path(), "reasons")] == ["late"])

        # 6. Codex parity (#107): injected user_message entries between the ask and the yes
        for i_, inj in enumerate(("[SYSTEM NOTIFICATION build finished]", "Another Claude session sent a message: done",
                                  "FYI <agent-message id=1>done</agent-message>", "<task-notification>x</task-notification>")):
            rollout(started, done("Approved. merge #12?"),
                    {"type": "event_msg", "payload": {"type": "user_message", "message": inj}})
            check("#107 codex: injected user_message %r between the ask and the yes still grants" % inj[:24],
                  (prompt("ok", session="cxi-%d" % i_, env=cx) or {}).get("pr") == 12)
        rollout(started, done("Approved. merge #12?"),
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                      "content": [{"type": "input_text", "text": "[SYSTEM NOTIFICATION x]"}]}})
        check("#107 codex: an injected response_item user message does not void either",
              (prompt("ok", session="cxj", env=cx) or {}).get("pr") == 12)
        rollout(started, done("Approved. merge #12?"),
                {"type": "event_msg", "payload": {"type": "user_message", "message": "no, rebase first"}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": "[SYSTEM NOTIFICATION x]"}})
        check("#107 codex (control): a real human message still voids", prompt("ok", session="cxk", env=cx) is None)

        # #143 nits N1 / N3
        check("N1: refs and stock pairs are not repos, a real repo still is",
              _bare_repos("see origin/main upstream/dev feat/x client/server read/write ci/cd i/o a/b "
                          "true/false input/output and Acme/Widget") == {"acme/widget"},
              _bare_repos("see origin/main upstream/dev feat/x client/server read/write ci/cd i/o a/b "
                          "true/false input/output and Acme/Widget"))
        claude_tp(asst_at("See other-owner/other-repo. merge #12?", repo))
        check("N3: from a scope root the ask-time cwd beats a bare repo in the reply",
              (go(solo, "yes", "n3a") or {}).get("repo") == "example/proj")
        claude_tp(asst_at("See other-owner/other-repo. merge #12?"))
        check("N3 (control): with no ask-time cwd the reply's bare repo beats the scope child",
              (go(solo, "yes", "n3b") or {}).get("repo") == "other-owner/other-repo")
        claude_tp(asst_at("Ready: merge #12?", repo))
        check("N3: the ask-time cwd beats the scope child",
              (go(solo, "yes", "n3c") or {}).get("repo") == "example/proj")
        claude_tp(asst_at("Ready: merge #12?"))
        check("N3 (control): with nothing else, the scope child",
              (go(solo, "yes", "n3d") or {}).get("repo") == "example/solo")

        # main(): a refused yes leaves a reason file beside the grants, exit 0, nothing printed
        gm2 = os.path.join(T, "gm2", "grants.json")
        os.makedirs(os.path.dirname(gm2))
        transcript("Both: merge #91 and merge #92?")
        for ptxt in ("hello", "yes"):
            pl = {"prompt": ptxt, "session_id": "m2", "cwd": repo, "transcript_path": tp}
            r_ = subprocess.run([sys.executable, "-c",
                                 "import sys; sys.path.insert(0, %r); import merge_consent as m; "
                                 "m.GRANTS_PATH_OVERRIDE = %r; sys.exit(m.main() or 0)"
                                 % (os.path.dirname(os.path.realpath(__file__)), gm2)],
                                input=json.dumps(pl), env=envm, capture_output=True, text=True)
        rr_ = _read(os.path.join(os.path.dirname(gm2), "refusals.json"), "reasons")
        check("main(): a yes to a two-PR ask leaves one reason record beside the grants, rc 0, silent",
              r_.returncode == 0 and r_.stdout == "" and r_.stderr == ""
              and [x_["code"] for x_ in rr_] == ["ask_not_single"] and not os.path.exists(gm2), (r_.returncode, r_.stderr, rr_))

        # B2: the grant file never moves with $HOME or SESSION_NOTES_CONFIG
        saved_override, GRANTS_PATH_OVERRIDE = GRANTS_PATH_OVERRIDE, None
        import pwd
        want = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, *GRANTS_REL)
        check("B2: grants_path() is the passwd home plus the fixed path", grants_path() == want, grants_path())
        for var, val in (("HOME", T), ("SESSION_NOTES_CONFIG", cfgf)):
            r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import merge_consent as m; print(m.grants_path())"
                                % os.path.dirname(os.path.realpath(__file__))],
                               env=dict(os.environ, **{var: val}), capture_output=True, text=True)
            check("B2: %s=... does not move the grant file" % var, r.stdout.strip() == want, r.stdout + r.stderr)
        GRANTS_PATH_OVERRIDE = saved_override

        # main(): never prints, never fails, even on garbage
        env = dict(os.environ, SESSION_NOTES_CONFIG=cfgf)
        for inp in ("not json", "[]", json.dumps({"prompt": "yes"}), json.dumps({"prompt": 5})):
            # run main() with the grant store pointed into the sandbox: the real one is never written
            r = subprocess.run([sys.executable, "-c",
                                "import sys; sys.path.insert(0, %r); import merge_consent as m; "
                                "m.GRANTS_PATH_OVERRIDE = %r; sys.exit(m.main() or 0)"
                                % (os.path.dirname(os.path.realpath(__file__)), os.path.join(T, "grants-main.json"))],
                               input=inp, env=env, capture_output=True, text=True)
            check("main on %r: rc 0, stdout empty" % inp[:12], r.returncode == 0 and r.stdout == "", (r.returncode, r.stdout))
    if fails:
        print("%d FAILED" % len(fails))
        return 1
    print("all merge_consent checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(selftest() if "--selftest" in sys.argv[1:] else main())
