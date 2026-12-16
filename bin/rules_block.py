#!/usr/bin/env python3
"""rules_block.py -- put the standing rules (rules/core.md) in front of both agents.

Codex has no @import, so the rules are written into a MARKED block in ~/.codex/AGENTS.md
and the block is rewritten on every install: a user who installed an older snippet gets the
newer sections too. Claude Code gets @import lines in ~/.claude/CLAUDE.md instead.

The block holds, in order: AGENTS.snippet.md, rules/core.md, the opt-in workflow pack
(rules/workflow.md, rules/review-contract.md) only when the config key workflow.enabled is true,
and the user's private addendum (config key rules.local, default
~/.config/session-notes/rules.local.md) if that file exists. Claude's @import lines follow the same
split. claude-apply is add-only: with the pack off it adds no pack lines and leaves any pack
import lines already in the file alone (it says so on stderr).

    rules_block.py render [--agent codex|claude]      print the block (or the Claude lines)
    rules_block.py apply --file PATH [--dry-run]      rewrite the block in PATH
    rules_block.py claude-lines                       the @import lines for a CLAUDE.md
    rules_block.py claude-apply --file PATH [--dry-run]
    rules_block.py global-import --file PATH [--dry-run]   @import the global store (marked block)
    rules_block.py codex-defaults --config PATH [--dry-run]   set model + effort if unset
    rules_block.py codex-features --config PATH [--dry-run|--status]   set [features] daemon_auto_start = false if unset
    rules_block.py profiles --dir CODEX_DIR [--dry-run]       create build/review profiles
    rules_block.py --selftest

`apply` cases: (a) the markers are present: replace everything between them, keep every other
byte; (b) no markers but an old install of the snippet: drop each section whose heading is one
of the snippet's headings and put the block where the first one was; (c) neither: append the
block. The file is created if missing, a copy named PATH.bak-session-notes-YYYYmmdd-HHMMSS is kept
before any change (an existing backup is never overwritten; only the newest 3 of these are kept),
and a second run changes nothing.
Codex's project_doc_max_bytes (32 KiB default) caps PROJECT AGENTS.md files: its docs say "Codex
skips empty files and stops adding files once the combined size reaches the limit". Verified in the
installed codex-cli 0.171.0 binary: "The total includes global and thread instructions. The limit
applies only to project files." and, past the cap, "project doc exceeds remaining budget;
truncating". The "total" there is only an advisory warning: Codex warns at load when global, thread
and project instructions together pass project_doc_max_bytes, and drops nothing for it. The budget
that truncates is the project chain's alone, and the global file uses none of it. A global file over
32768 bytes would trip that warning on its own, so it is refused. "32768" is the default: Codex
compares against the CONFIGURED project_doc_max_bytes, which apply reads from the config.toml
beside the AGENTS.md (bin/codex_config.py, the reader the memory canary also uses). A negative or
malformed value is refused naming key=value; a cap of 0 is valid and sized as the default; a cap smaller than the session-notes
block itself is refused as too small for the block. Size is measured on the stripped text, as
Codex trims the file before measuring.
"""
import argparse
import difflib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import notes_config  # noqa: E402  (the one home of model names)
import codex_config  # noqa: E402  (one reader for project_doc_max_bytes)
from environment_render import CODEX_END  # noqa: E402  (one source for the marker)

BEGIN = "<!-- session-notes:begin (install.sh rewrites this block; edit outside it) -->"
END = "<!-- session-notes:end -->"
ADDENDUM_HEADING = "## Local addendum (private rules)"
CLAUDE_HEADING = "## Standing rules (session-notes)"
BAK = ".bak-session-notes"   # prefix; the backup name adds a timestamp
MAX_BYTES = 32768   # Codex project_doc_max_bytes default
WARN_BYTES = 28000   # at the default cap; warn_bytes() scales it with the configured cap
BLOCK_WARN_BYTES = 12000   # absolute: a block this large is heavy at any cap
# Lines of the snippet in versions older than the current one: a legacy section is removed only
# while its lines are known wording, so text the user wrote after it survives.
OLD_WORDING = (
    "`session_bus.py send` fails, tell the user what you wanted to send instead of finding",
    "another way to reach that session.",
)
CORE = os.path.join("rules", "core.md")
WORKFLOW = os.path.join("rules", "workflow.md")
REVIEW = os.path.join("rules", "review-contract.md")

# Codex defaults and profiles come from config `[models].codex` (defaults in
# notes_config.DEFAULTS["models"]): the default model is the `session` role, the build profile is
# `builder`, the review profile is `reviewer_large`. The module constants below are the DEFAULT
# values (read from DEFAULTS, not copied); the functions read the live config unless a caller
# passes a models dict (the test seam).
_CODEX_DEFAULTS = notes_config.DEFAULTS["models"]["codex"]
PROFILE_WHY = {
    "build": ("builder", "writes the code (codex -p build)"),
    "review": ("reviewer_large", "refutes a change with fresh context (codex -p review)"),
}


def _profiles(codex):
    return {n: (codex[role]["model"], codex[role]["effort"], why)
            for n, (role, why) in PROFILE_WHY.items()}


DEFAULT_MODEL = _CODEX_DEFAULTS["session"]["model"]
DEFAULT_EFFORT = _CODEX_DEFAULTS["session"]["effort"]
PROFILES = _profiles(_CODEX_DEFAULTS)


def codex_models(models=None):
    """The `[models].codex` table: `models` if a caller passes one, else the loaded config."""
    if models is not None:
        return models
    try:
        return notes_config.load()["models"]["codex"]
    except notes_config.ConfigError as exc:
        raise RulesError("config: %s" % exc)


class RulesError(Exception):
    pass


def split_lines(text):
    """Lines with their endings, split on \\n only (str.splitlines also splits on U+2028,
    form feed and others, which TOML and Markdown do not treat as line breaks)."""
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def tilde(path):
    home = os.path.expanduser("~")
    if path == home or path.startswith(home.rstrip(os.sep) + os.sep):
        return "~" + path[len(home):]
    return path


def read_text(path):
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise RulesError("cannot read %s: %s" % (path, exc))


def addendum_path(local=None):
    if local is not None:
        return os.path.expanduser(local) if local else ""
    import notes_config
    try:
        return notes_config.load()["rules"]["local"]
    except notes_config.ConfigError as exc:
        raise RulesError("config: %s" % exc)


def workflow_enabled(workflow=None):
    """The [workflow] enabled config value, unless a caller passes one."""
    if workflow is not None:
        return bool(workflow)
    import notes_config
    try:
        return notes_config.load()["workflow"]["enabled"]
    except notes_config.ConfigError as exc:
        raise RulesError("config: %s" % exc)


def rule_files(workflow=None):
    """Relative paths of the rules to load: core always, the pack only when enabled."""
    return (CORE, WORKFLOW, REVIEW) if workflow_enabled(workflow) else (CORE,)


SESSION_BUS_TOKEN = "{SESSION_BUS}"


def session_bus_cmd(repo=REPO):
    """The send command as the Codex allow rule spells it: python3 <realpath repo>/bin/session_bus.py.
    The one place the path is built; snippets carry SESSION_BUS_TOKEN and every installer renders it here."""
    return "python3 " + shlex.quote(os.path.join(os.path.realpath(repo), "bin", "session_bus.py"))


def snippet_text(path, repo=REPO):
    """A snippet file's text with SESSION_BUS_TOKEN replaced by this checkout's send command."""
    return read_text(path).replace(SESSION_BUS_TOKEN, session_bus_cmd(repo))


def ensure_nl(text):
    return text if text.endswith("\n") else text + "\n"


SEP = "\n---\n\n"


def render(repo=REPO, local=None, workflow=None):
    snippet = snippet_text(os.path.join(repo, "AGENTS.snippet.md"), repo)
    docs = []
    for rel in rule_files(workflow):
        path = os.path.join(repo, rel)
        if not os.path.exists(path):
            raise RulesError("missing %s" % path)
        docs.append(ensure_nl(read_text(path)))
    parts = [BEGIN + "\n", ensure_nl(snippet), SEP.join([""] + docs)]
    add = addendum_path(local)
    if add and os.path.exists(add):
        text = read_text(add)
        if any(ln.rstrip("\r\n") in (BEGIN, END) for ln in split_lines(text)):
            raise RulesError("%s contains a session-notes marker line; remove it" % tilde(add))
        parts += ["\n", ADDENDUM_HEADING + "\n\n", ensure_nl(text)]
    parts.append(END + "\n")
    return "".join(parts)


def snippet_headings(repo=REPO):
    text = read_text(os.path.join(repo, "AGENTS.snippet.md"))
    return {ln.rstrip("\r\n") for ln in split_lines(text) if ln.startswith("## ")}


def known_lines(repo=REPO):
    text = snippet_text(os.path.join(repo, "AGENTS.snippet.md"), repo)
    return {ln.strip() for ln in split_lines(text) if ln.strip()} | set(OLD_WORDING)


def _is_heading(s):
    return s.startswith("# ") or s.startswith("## ")


def compute(old, block, headings, known=()):
    """The new file text. old is None for a missing file."""
    if old is None:
        return block
    lines = split_lines(old)
    bare = [ln.rstrip("\r\n") for ln in lines]
    nb, ne = bare.count(BEGIN), bare.count(END)
    if nb or ne:
        if nb != 1 or ne != 1:
            raise RulesError("expected exactly one begin and one end marker, found %d begin and "
                             "%d end; fix the file by hand" % (nb, ne))
        b, e = bare.index(BEGIN), bare.index(END)
        if e < b:
            raise RulesError("the end marker comes before the begin marker; fix the file by hand")
        return "".join(lines[:b]) + block + "".join(lines[e + 1:])
    # A legacy section is its heading plus the lines after it that are known snippet wording
    # (blank lines too). It ends at the next `# ` or `## ` heading, or at the first line that is
    # not known wording: that line and everything after it belongs to the user.
    def legacy_heading(i):
        """A snippet heading is ours only if known wording follows (or nothing does): a heading
        followed directly by the user's own text keeps its heading and body."""
        if bare[i] not in headings:
            return False
        for j in range(i + 1, len(lines)):
            t = bare[j].strip()
            if t:
                return _is_heading(bare[j]) or t in known
        return True

    out, skipping, at = [], False, None
    for i, (ln, s) in enumerate(zip(lines, bare)):
        if _is_heading(s):
            skipping = legacy_heading(i)
            if skipping:
                if at is None:
                    at = len(out)
                continue
        elif skipping:
            if not s.strip() or s.strip() in known:
                continue
            skipping = False
        out.append(ln)
    if at is not None:
        before, after = out[:at], out[at:]
        if before and before[-1].strip():
            before.append("\n")
        tail = ["\n"] if after and after[0].strip() else []
        return "".join(before) + block + "".join(tail) + "".join(after)
    if not old:
        return block
    text = ensure_nl(old)
    if text.strip():
        text += "\n"
    return text + block


def diff_text(path, old, new):
    return "".join(difflib.unified_diff(
        split_lines(old or ""), split_lines(new),
        fromfile=path if old is not None else "/dev/null", tofile=path + " (new)"))


def backup_path(path):
    """PATH.bak-session-notes-YYYYmmdd-HHMMSS (UTC, so names never misorder across a DST change); on a same-second clash the next
    number after every existing one (-1, -2, ...), so a pruned name is never reused out of
    order. Never a name that exists."""
    base = "%s%s-%s" % (path, BAK, time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
    d, name = os.path.split(base)
    top = -1
    for other in os.listdir(d or "."):
        if other == name:
            top = max(top, 0)
        elif other.startswith(name + "-") and other[len(name) + 1:].isdigit():
            top = max(top, int(other[len(name) + 1:]))
    return base if top < 0 else "%s-%d" % (base, top + 1)


KEEP_BACKUPS = 3


FUTURE_SLACK = timedelta(days=1)


def _stamp_rank(stamp, n, now):
    """Sort key, higher = newer. A stamp more than a day ahead of `now` (a clock that was wrong,
    or a hand-made name) or one that is not a real date ranks OLDEST, so it cannot hold a slot
    forever. Names written before the UTC change carry local time, up to 14 hours off UTC. The
    one-day slack only stops those ranking as "future"; east of UTC they still outrank newer UTC
    names until the UTC clock passes them, so for the first hours after an upgrade each run can
    prune the previous run's backup (the one just written always survives). Transient."""
    try:
        when = datetime.strptime(stamp, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return (0, stamp, n)
    if when - now > FUTURE_SLACK:
        return (0, stamp, n)
    return (1, stamp, n)


def prune_backups(path, keep, bak=BAK, now=None):
    """Keep exactly KEEP_BACKUPS of this tool's own timestamped backups of PATH: `keep` (the one
    just written) plus the newest others. Newest is decided by the stamp in the NAME
    (YYYYmmdd-HHMMSS, then the -N suffix, which comes after the unsuffixed same-second name),
    never by file mtime: older releases copied with copy2, so a backup carries its source's
    old mtime. New names are UTC; a stamp more than a day in the future ranks oldest (see
    _stamp_rank). `keep` is matched by basename, so a bare name or a doubled slash still
    protects it. Only regular files of exactly that pattern are touched (a directory of that
    name is skipped); install.sh's PATH.bak-session-notes never matches. `bak` is the
    backup-name prefix (environment_render passes its own)."""
    d, base = os.path.split(path)
    d = d or "."
    now = now or datetime.now(timezone.utc)
    pat = re.compile(r"%s%s-(\d{8}-\d{6})(?:-(\d+))?\Z" % (re.escape(base), re.escape(bak)))
    found = []
    for n in os.listdir(d):
        m = pat.match(n)
        if m and os.path.isfile(os.path.join(d, n)):
            found.append((_stamp_rank(m.group(1), int(m.group(2) or 0), now), n))
    found.sort(reverse=True)
    keep_name = os.path.basename(keep)
    others = [n for _, n in found if n != keep_name]
    survivors = set(others[:max(0, KEEP_BACKUPS - (1 if any(n == keep_name for _, n in found) else 0))])
    for _, name in found:
        if name != keep_name and name not in survivors:
            os.unlink(os.path.join(d, name))


def write_with_backup(path, new, old):
    """Write new to path; returns the backup's path, or None for a file that did not exist."""
    target = os.path.realpath(path)
    bak = None
    if old is not None:
        bak = backup_path(path)
        shutil.copyfile(target, bak)   # not copy2: the backup's mtime is when it was made
        shutil.copymode(target, bak)
        prune_backups(path, bak)
    d = os.path.dirname(target) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".rules_block.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(new)
        if os.path.exists(target):
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return bak


def finish(path, old, new, dry, label):
    """Shared tail: unchanged / diff / write, for every file this tool edits."""
    if old == new:
        print("unchanged: %s" % tilde(path))
        return 0
    if dry:
        sys.stdout.write(diff_text(tilde(path), old, new))
        return 0
    bak = write_with_backup(path, new, old)
    print("%s %s%s" % (label, tilde(path), " (copy kept as %s)" % tilde(bak) if bak else ""))
    return 0


def load_existing(path):
    return read_text(path) if os.path.exists(path) else None


def configured_cap(path):
    """(cap, source): the project_doc_max_bytes that applies to the global AGENTS.md at `path`.
    The config.toml beside it is read; `source` is its path only when the KEY was read from it,
    else None and the cap is MAX_BYTES (absent key, absent file). 0 is valid Codex config ("read
    no project docs") and is sized against MAX_BYTES, source None. Raises RulesError for a
    config that does not parse ("cannot parse") and for a malformed or negative value (key=value
    and why)."""
    cfg = os.path.join(os.path.dirname(os.path.abspath(path)), "config.toml")
    try:
        with open(cfg, "rb") as fh:
            text = fh.read().decode("utf-8")   # read_settings skips a leading BOM
    except FileNotFoundError:
        return MAX_BYTES, None
    except (OSError, UnicodeDecodeError) as exc:
        raise RulesError("%s: cannot read it to find project_doc_max_bytes (%s); fix it or "
                         "move it aside" % (tilde(cfg), exc))
    values, problems = codex_config.read_settings(text)
    for prob in problems:
        if prob.startswith("config: "):
            raise RulesError("cannot parse %s: %s" % (tilde(cfg), prob[len("config: "):]))
    for prob in problems:
        if prob.startswith("project_doc_max_bytes"):
            raise RulesError("%s: project_doc_max_bytes is malformed: %s" % (tilde(cfg), prob))
    if "project_doc_max_bytes" not in values:
        return MAX_BYTES, None
    cap = values["project_doc_max_bytes"]
    if cap == 0:
        return MAX_BYTES, None
    return cap, cfg


def warn_bytes(cap):
    """The warn threshold for a cap: WARN_BYTES at the default cap, the same fraction otherwise."""
    return cap * WARN_BYTES // MAX_BYTES


def cmd_apply(path, dry, repo=REPO, local=None, workflow=None):
    old = load_existing(path)
    block = render(repo, local, workflow)
    new = compute(old, block, snippet_headings(repo), known_lines(repo))
    cap, cfg = configured_cap(path)
    # Codex trims the file before measuring (codex-rs instructions: contents.trim()).
    size = len(new.strip().encode("utf-8"))
    block_size = len(block.strip().encode("utf-8"))
    if block_size > cap:
        if cfg:
            raise RulesError("the session-notes block alone is %d bytes, over the configured cap "
                             "of %d (project_doc_max_bytes in %s): that cap is too small for the "
                             "session-notes block. Raise it to at least %d, or remove the key for "
                             "the 32 KiB default" % (block_size, cap, tilde(cfg), block_size))
        raise RulesError("the session-notes block alone is %d bytes, over the 32 KiB default cap "
                         "(%d): shorten the rules or the addendum" % (block_size, cap))
    if size > cap:
        where = ("project_doc_max_bytes = %d from %s" % (cap, tilde(cfg)) if cfg
                 else "32 KiB, Codex's default")
        raise RulesError("%s would be %d bytes, over %d bytes (%s). Codex's "
                         "project_doc_max_bytes (32 KiB by default) limits project AGENTS.md "
                         "files, not this global one, but past that size Codex warns at every load "
                         "that its instructions exceed it, so session-notes keeps the global file "
                         "at or under that size. Trim the file, or the addendum, and run again"
                         % (tilde(path), size, cap, where))
    if block_size > BLOCK_WARN_BYTES:
        print("warning: the session-notes block alone is %d bytes (over %d); it uses much of the "
              "%d bytes this file may hold" % (block_size, BLOCK_WARN_BYTES, cap), file=sys.stderr)
    if size > warn_bytes(cap):
        print("warning: %s is %d bytes, close to the %d this file may hold" % (
            tilde(path), size, cap), file=sys.stderr)
    return finish(path, old, new, dry, "wrote")


def claude_targets(repo=REPO, local=None, workflow=None):
    """[(line, target)]: the @import lines a CLAUDE.md needs and the real file each names."""
    out = [("@%s" % tilde(os.path.join(repo, rel)), os.path.join(repo, rel))
           for rel in rule_files(workflow)]
    add = addendum_path(local)
    if add and os.path.exists(add):
        read_text(add)  # an unreadable addendum is loud here too
        out.append(("@%s" % tilde(add), add))
    return out


def claude_lines(repo=REPO, local=None, workflow=None):
    return [line for line, _ in claude_targets(repo, local, workflow)]


def import_real(line, here):
    """Real file an `@path` line points at, resolved from the CLAUDE.md's own folder `here`
    (never the process cwd), or None when the line is not an import."""
    b = line.strip()
    if not (b.startswith("@") and len(b) > 1):
        return None
    p = os.path.expanduser(b[1:])
    return os.path.realpath(p if os.path.isabs(p) else os.path.join(here, p))


def cmd_claude_apply(path, dry, repo=REPO, local=None, workflow=None):
    """Add-only: appends the lines that are missing, never edits or removes an existing line.
    With the workflow pack off it adds no pack lines and leaves existing ones in place."""
    old = load_existing(path)
    lines = (old or "").splitlines(keepends=True)
    here = os.path.dirname(os.path.abspath(path))
    imported = set()   # real files the existing @ lines point at, resolved the way Claude does
    for ln in lines:
        r = import_real(ln, here)
        if r:
            imported.add(r)
    targets = claude_targets(repo, local, workflow)
    missing = [line for line, target in targets if os.path.realpath(target) not in imported]
    add = addendum_path(local)
    add_real = os.path.realpath(add) if add and os.path.exists(add) else None
    pack_missing = [line for line, target in targets
                    if os.path.realpath(target) not in imported and os.path.realpath(target) != add_real]
    if not workflow_enabled(workflow):
        left = [rel for rel in (WORKFLOW, REVIEW)
                if os.path.realpath(os.path.join(repo, rel)) in imported]
        if left:
            print("note: %s still imports %s although [workflow] enabled is false; left as is "
                  "(claude-apply never removes a line)"
                  % (tilde(path), ", ".join(left)), file=sys.stderr)
    if not missing:
        print("unchanged: %s" % tilde(path))
        return 0
    bare = [ln.rstrip("\r\n") for ln in lines]
    if CLAUDE_HEADING in bare:
        i = bare.index(CLAUDE_HEADING) + 1
        while i < len(lines) and not bare[i].startswith("## "):
            i += 1
        while i > 0 and not bare[i - 1].strip():
            i -= 1   # after the section's last non-blank line
        head = lines[:i]
        if head and not head[-1].endswith("\n"):
            head[-1] += "\n"
        # New pack lines go before an existing addendum import: the addendum loads last.
        start = bare.index(CLAUDE_HEADING) + 1
        j = next((k for k in range(i - 1, start - 1, -1)
                  if add_real and import_real(lines[k], here) == add_real), None)
        if j is not None and pack_missing:
            # the addendum import is present, so every missing line is a pack line
            new = ("".join(head[:j]) + "".join(m + "\n" for m in pack_missing)
                   + "".join(head[j:]) + "".join(lines[i:]))
        else:
            new = "".join(head) + "".join(m + "\n" for m in missing) + "".join(lines[i:])
    else:
        text = ensure_nl("".join(lines)) if old else ""
        if text.strip():
            text += "\n"
        new = text + CLAUDE_HEADING + "\n" + "".join(m + "\n" for m in missing)
    return finish(path, old, new, dry, "added the rules to")


GLOBAL_BEGIN = "<!-- session-notes:global-store:begin (install.sh rewrites this block; edit outside it) -->"
GLOBAL_END = "<!-- session-notes:global-store:end -->"


def global_import_targets(cfg=None):
    """[(line, file)]: the @import lines that put the global store's MEMORY.md and RESUME.md in
    Claude's boot set (REFERENCE.md stays the cold index and is never imported)."""
    if cfg is None:
        import notes_config
        try:
            cfg = notes_config.load(env=dict(os.environ, SESSION_NOTES_AGENT="claude"))
        except notes_config.ConfigError as exc:
            raise RulesError("config: %s" % exc)
    store = cfg["paths"]["global_store"]
    return [("@%s" % tilde(os.path.join(store, n)), os.path.join(store, n)) for n in ("MEMORY.md", "RESUME.md")]


def cmd_global_import(path, dry, cfg=None):
    """Wire the global store into a CLAUDE.md (issue #118): a MARKED block of @import lines. A
    store file the file already imports outside the block (any spelling, resolved the way Claude
    does) is not repeated, and a stale block is rewritten or removed. Only the block is ever
    touched; a hand-written line pointing at an OLD store is left for the user to remove."""
    old = load_existing(path)
    text = old or ""
    b, e = text.find(GLOBAL_BEGIN), text.find(GLOBAL_END)
    if (b < 0) != (e < 0) or e < b and b >= 0:
        raise RulesError("%s has a damaged session-notes global-store block (one marker, or out of order); "
                         "fix or remove it by hand" % tilde(path))
    outside = text if b < 0 else text[:b] + text[e + len(GLOBAL_END):]
    here = os.path.dirname(os.path.abspath(path))
    imported = set()
    for ln in outside.splitlines():
        t = ln.strip()
        if t.startswith("@") and len(t) > 1:
            p = os.path.expanduser(t[1:])
            imported.add(os.path.realpath(p if os.path.isabs(p) else os.path.join(here, p)))
    missing = [line for line, target in global_import_targets(cfg) if os.path.realpath(target) not in imported]
    block = "%s\n%s\n%s\n" % (GLOBAL_BEGIN, "\n".join(missing), GLOBAL_END) if missing else ""
    if b >= 0:
        tail = text[e + len(GLOBAL_END):]
        new = text[:b] + block + (tail[1:] if tail.startswith("\n") else tail)
    elif block:
        new = (ensure_nl(text) + "\n" if text.strip() else "") + block
    else:
        new = old
    if new == old or (old is None and not new):
        print("unchanged: %s" % tilde(path))
        return 0
    return finish(path, old, new, dry, "wired the global store into")


_KEY_RE = re.compile(r"""^(?:([A-Za-z0-9_-]+)|"([^"\\]*)"|'([^']*)')\s*(?:=|\.)""")


def _quote_run(ln, i, q):
    # Length of the closing delimiter at i: three quotes, plus up to two more that belong to
    # the string's content (a string x" closes as x followed by four quote characters).
    n = 0
    while i + n < len(ln) and ln[i + n] == q:
        n += 1
    return n if n >= 3 else 3


def scan_toml(lines):
    """(index of the first table header, set of top-level key names before it, clean) where
    clean[i] says line i starts at depth 0 outside any string. A small line
    scanner: it tracks multi-line strings and bracket depth, ignoring brackets in strings and
    comments, so only a real header at depth 0 outside a string counts. Raises RulesError when it
    cannot be sure (unterminated string, brackets that never balance)."""
    state, depth, keys, clean = None, 0, set(), []
    for idx, ln in enumerate(lines):
        clean.append(state is None and depth == 0)
        if state is None and depth == 0:
            body = ln.lstrip()
            if body.startswith("["):
                return idx, keys, clean
            m = _KEY_RE.match(body)
            if m:
                keys.add(next(g for g in m.groups() if g is not None))
        i, n = 0, len(ln)
        while i < n:
            c = ln[i]
            if state == '"""':
                if c == "\\":
                    i += 2
                elif ln.startswith('"""', i):
                    state, i = None, i + _quote_run(ln, i, '"')
                else:
                    i += 1
            elif state == "'''":
                if ln.startswith("'''", i):
                    state, i = None, i + _quote_run(ln, i, "'")
                else:
                    i += 1
            elif c == "#":
                break
            elif ln.startswith('"""', i):
                state, i = '"""', i + 3
            elif ln.startswith("'''", i):
                state, i = "'''", i + 3
            elif c == '"':
                j = i + 1
                while j < n and ln[j] != '"':
                    j += 2 if ln[j] == "\\" else 1
                if j >= n:
                    raise RulesError("config.toml line %d: unterminated string; fix it by hand" % (idx + 1))
                i = j + 1
            elif c == "'":
                j = ln.find("'", i + 1)
                if j < 0:
                    raise RulesError("config.toml line %d: unterminated string; fix it by hand" % (idx + 1))
                i = j + 1
            else:
                if c in "[{":
                    depth += 1
                elif c in "]}":
                    depth -= 1
                    if depth < 0:
                        raise RulesError("config.toml line %d: unbalanced bracket; fix it by hand" % (idx + 1))
                i += 1
    if state or depth:
        raise RulesError("config.toml: a string or bracket is never closed, so I cannot tell where "
                         "the top-level keys end; fix it by hand")
    return len(lines), keys, clean


def codex_defaults(old, models=None):
    """config.toml text with top-level model + model_reasoning_effort added if unset.
    Top-level keys must come before the first [table] line. The values are the `session` role
    of `[models].codex` (`models` overrides the config, for tests)."""
    sess = codex_models(models)["session"]
    lines = split_lines(old or "")
    first, keys, clean = scan_toml(lines)
    add = [ln for key, ln in (
        ("model", 'model = "%s"\n' % sess["model"]),
        ("model_reasoning_effort", 'model_reasoning_effort = "%s"\n' % sess["effort"]))
        if key not in keys]
    if not add:
        return old
    # A comment block right above the first table belongs to that table: go above it.
    at = first
    # Only lines the scanner saw at depth 0 outside a string may be stepped over.
    # Never past the end marker of environment_render's block: that block sits right above
    # the first table, and the next `environment_render.py apply` rewrites what is inside.
    while at > 0 and clean[at - 1] and lines[at - 1].strip() != CODEX_END and (
            not lines[at - 1].strip() or lines[at - 1].lstrip().startswith("#")):
        at -= 1
    before, after = lines[:at], lines[at:]
    if before and not before[-1].endswith("\n"):
        before[-1] += "\n"
    if before and clean[at - 1] and before[-1].strip() == CODEX_END:
        before.append("\n")
    new = before + ["# session-notes defaults (change freely)\n"] + add
    if after and after[0].strip():
        new.append("\n")
    return "".join(new + after)


def validate_defaults(text, added, models=None):
    """With tomllib (Python 3.11+): the result must parse and carry the values we set."""
    try:
        import tomllib
    except ImportError:
        return
    try:
        data = tomllib.loads(text)
    except Exception as exc:
        raise RulesError("the edited config.toml would not parse (%s); nothing written" % exc)
    sess = codex_models(models)["session"]
    for key, want in (("model", sess["model"]), ("model_reasoning_effort", sess["effort"])):
        if key in added and data.get(key) != want:
            raise RulesError("the edited config.toml would not have top-level %s = %r; nothing "
                             "written" % (key, want))


def cmd_codex_defaults(path, dry, models=None):
    models = codex_models(models)
    old = load_existing(path)
    new = codex_defaults(old, models)
    if new is not None and new != old:
        _, before, _ = scan_toml(split_lines(old or ""))
        validate_defaults(new, {k for k in ("model", "model_reasoning_effort") if k not in before},
                          models)
    return finish(path, old, new if new is not None else old, dry, "set defaults in")


FEATURES_TABLE = "[features]"
FEATURES_KEY = "daemon_auto_start"
FEATURES_COMMENT = "# session-notes: run Codex hooks in each pane so the session bus works (uninstall removes this line)"
_FEATURES_HEADER = re.compile(r"^\s*\[features\]\s*(#.*)?$")
_ANY_HEADER = re.compile(r"^\s*\[")
_FEATURES_KEY_LINE = re.compile(r"^\s*%s\s*=" % FEATURES_KEY)


_FEATURES_ODD_HEADER = re.compile(r"""^\s*\[\[?\s*["']?features["']?\s*[\].]""")
_FEATURES_ODD_KEY = re.compile(r"""^\s*["']?features["']?\s*[.=]""")


def refuse_unusual_features(old):
    """Raise unless `features` is spelled only as the plain [features] header (or not at all):
    a dotted key, inline table, spaced or quoted header or [features.x] sub-table would make a
    second [features] table invalid TOML, and without tomllib the scan cannot be sure what it is
    looking at. Refusing writes nothing."""
    for ln in split_lines(old or ""):
        if ln.lstrip().startswith("#") or _FEATURES_HEADER.match(ln):
            continue
        if _FEATURES_ODD_HEADER.match(ln) or _FEATURES_ODD_KEY.match(ln):
            raise RulesError("config.toml spells `features` in a form I do not edit (%r); set it by hand: "
                             "codex features disable daemon_auto_start" % ln.strip())


def features_state(old):
    """'false' / 'true' / 'other' when [features] daemon_auto_start is set, 'absent' when not.
    Reads the text (tomllib when available, else the line scan)."""
    refuse_unusual_features(old)
    try:
        import tomllib
    except ImportError:
        tomllib = None
    if tomllib is not None:
        try:
            data = tomllib.loads(old or "")
        except Exception as exc:
            raise RulesError("config.toml does not parse (%s); fix it by hand" % exc)
        feats = data.get("features")
        if isinstance(feats, dict) and FEATURES_KEY in feats:
            v = feats[FEATURES_KEY]
            return "true" if v is True else "false" if v is False else "other"
        return "absent"
    inside = False
    for ln in split_lines(old or ""):
        if _ANY_HEADER.match(ln):
            inside = bool(_FEATURES_HEADER.match(ln))
        elif inside and _FEATURES_KEY_LINE.match(ln):
            val = ln.split("=", 1)[1].split("#", 1)[0].strip()
            return val if val in ("true", "false") else "other"
    return "absent"


def codex_features(old):
    """config.toml text with [features] daemon_auto_start = false added, marker comment above the
    key. A key already set (to anything) is left alone: the text is returned unchanged."""
    if features_state(old) != "absent":
        return old
    lines = split_lines(old or "")
    add = [FEATURES_COMMENT + "\n", "%s = false\n" % FEATURES_KEY]
    for i, ln in enumerate(lines):
        if _FEATURES_HEADER.match(ln):
            j = i + 1
            while j < len(lines) and not _ANY_HEADER.match(lines[j]):
                j += 1
            end = i + 1   # just past the table's last key line (a trailing comment block stays below)
            for k in range(i + 1, j):
                if lines[k].strip() and not lines[k].lstrip().startswith("#"):
                    end = k + 1
            if end and not lines[end - 1].endswith("\n"):
                lines[end - 1] += "\n"
            return "".join(lines[:end] + add + lines[end:])
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    if lines and lines[-1].strip():
        lines.append("\n")
    return "".join(lines + [FEATURES_TABLE + "\n"] + add)


def cmd_codex_features(path, dry, status=False):
    old = load_existing(path)
    if status:
        print(features_state(old))
        return 0
    new = codex_features(old)
    if new == old:
        print("unchanged: %s (%s is already set; left as it is)" % (tilde(path), FEATURES_KEY))
        return 0
    try:
        import tomllib
    except ImportError:
        tomllib = None
    if tomllib is not None:
        try:
            ok = tomllib.loads(new).get("features", {}).get(FEATURES_KEY) is False
        except Exception as exc:
            raise RulesError("the edited config.toml would not parse (%s); nothing written" % exc)
        if not ok:
            raise RulesError("the edited config.toml would not have [features] %s = false; nothing "
                             "written" % FEATURES_KEY)
    return finish(path, old, new, dry, "set %s in" % FEATURES_KEY)


def profile_text(name, models=None):
    model, effort, why = _profiles(codex_models(models))[name]
    return '# Codex profile: %s\nmodel = "%s"\nmodel_reasoning_effort = "%s"\n' % (why, model, effort)


def cmd_profiles(codex_dir, dry, models=None):
    models = codex_models(models)
    todo = [n for n in PROFILE_WHY if not os.path.exists(os.path.join(codex_dir, n + ".config.toml"))]
    if not todo:
        print("unchanged: build and review profiles already exist in %s" % tilde(codex_dir))
        return 0
    for n in todo:
        path = os.path.join(codex_dir, n + ".config.toml")
        if dry:
            print("would create %s:" % tilde(path))
            sys.stdout.write("".join("  " + ln for ln in profile_text(n, models).splitlines(True)))
        else:
            os.makedirs(codex_dir, exist_ok=True)
            with open(path, "x", encoding="utf-8") as fh:  # never overwrites
                fh.write(profile_text(n, models))
            print("created %s" % tilde(path))
    return 0


def selftest():
    """Run the selftest pinned to an empty config, so an ambient SESSION_NOTES_CONFIG (which
    codex_models() reads on the default path) cannot change the results."""
    with tempfile.TemporaryDirectory() as pin:
        empty = os.path.join(pin, "empty.toml")
        open(empty, "w").close()
        saved = os.environ.get("SESSION_NOTES_CONFIG")
        os.environ["SESSION_NOTES_CONFIG"] = empty
        try:
            rc = _selftest()
            if not os.environ.get("_RULES_BLOCK_NESTED"):
                # Positive control: a config overriding [models.codex.session] must not matter.
                over = os.path.join(pin, "override.toml")
                with open(over, "w") as fh:
                    fh.write('[models.codex.session]\nmodel = "other"\neffort = "low"\n')
                env = dict(os.environ, SESSION_NOTES_CONFIG=over, HOME=pin, _RULES_BLOCK_NESTED="1")
                r = subprocess.run([sys.executable, os.path.realpath(__file__), "--selftest"],
                                   env=env, capture_output=True, text=True, timeout=600)
                ok = r.returncode == 0
                print(("ok   " if ok else "FAIL ") + "selftest ignores an ambient SESSION_NOTES_CONFIG "
                      "overriding [models.codex.session]")
                if not ok:
                    print(r.stdout[-2000:])
                    rc = 1
            return rc
        finally:
            if saved is None:
                os.environ.pop("SESSION_NOTES_CONFIG", None)
            else:
                os.environ["SESSION_NOTES_CONFIG"] = saved


def _selftest():
    import contextlib
    import io
    fails = []

    def check(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    def refuses(fn):
        try:
            fn()
        except RulesError:
            return True
        return False

    def quiet(fn):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = fn()
        return rc, buf.getvalue()

    # The cases below were written for core + review contract. They run with the pack ON by
    # default (wf=True); the pack-off cases further down pass wf=False.
    g = globals()
    _render, _claude_lines, _cmd_apply, _cmd_claude_apply = (
        g["render"], g["claude_lines"], g["cmd_apply"], g["cmd_claude_apply"])

    def render(repo=REPO, local=None, wf=True):
        return _render(repo, local, wf)

    def claude_lines(repo=REPO, local=None, wf=True):
        return _claude_lines(repo, local, wf)

    def cmd_apply(path, dry, repo=REPO, local=None, wf=True):
        return _cmd_apply(path, dry, repo, local, wf)

    def cmd_claude_apply(path, dry, repo=REPO, local=None, wf=True):
        return _cmd_claude_apply(path, dry, repo, local, wf)

    with tempfile.TemporaryDirectory() as tmp:
        repo = os.path.join(tmp, "repo")
        os.makedirs(os.path.join(repo, "rules"))
        with open(os.path.join(repo, "AGENTS.snippet.md"), "w") as fh:
            fh.write("## session-notes memory\n\nmem line\n\n## Session tools (session-notes)\n"
                     "- tools line\n\n## Codex and other sessions\n- codex line\n")
        with open(os.path.join(repo, "rules", "core.md"), "w") as fh:
            fh.write("# Standing rules\n\n## Rule one\n- do it\n")
        with open(os.path.join(repo, "rules", "review-contract.md"), "w") as fh:
            fh.write("# Review contract\n\n## Verdict\n- say APPROVE\n")
        with open(os.path.join(repo, "rules", "workflow.md"), "w") as fh:
            fh.write("# Workflow pack\n\n## Rule two\n- do that\n")
        local = os.path.join(tmp, "none.md")
        agents = os.path.join(tmp, "AGENTS.md")
        import glob

        def baks(p):
            return sorted(glob.glob(p + BAK + "-*"))

        def apply(path=agents, dry=False, loc=local):
            return quiet(lambda: cmd_apply(path, dry, repo, loc))

        # (c) missing file is created
        rc, out = apply()
        text = open(agents).read()
        check("missing file created with one block", rc == 0 and text.count(BEGIN) == 1
              and text.count(END) == 1 and "## Rule one" in text and not baks(agents))
        # idempotent: second run is a no-op and writes no .bak
        rc, out = apply()
        check("second apply unchanged, no .bak", "unchanged" in out and not baks(agents)
              and open(agents).read() == text)

        # (c) append to a file with no markers and no legacy sections
        mine = "# My notes\n\n## Uploads\nkeep me\n"
        open(agents, "w").write(mine)
        apply()
        text = open(agents).read()
        check("append keeps content, one blank line", text.startswith(mine + "\n" + BEGIN)
              and len(baks(agents)) == 1 and open(baks(agents)[0]).read() == mine)
        # (a) markers: only the block changes, outside bytes are untouched
        pre, post = "top line\n\n", "\n## Uploads\nuser text, no newline at end"
        open(agents, "w").write(pre + BEGIN + "\nOLD STUFF\n" + END + "\n" + post)
        apply()
        text = open(agents).read()
        check("markers replaced, outside byte-for-byte", text.startswith(pre + BEGIN)
              and text.endswith(END + "\n" + post) and "OLD STUFF" not in text
              and "## Rule one" in text)

        # (b) the real legacy case: old first section + the user's own Uploads section
        legacy = ("## session-notes memory\n\nmem line\n\n"
                  "## Uploads and files\nMy own hand-written rules.\nSecond line.\n")
        open(agents, "w").write(legacy)
        apply()
        text = open(agents).read()
        check("legacy: old section gone (only the block's copy remains)", text.count("mem line") == 1)
        check("legacy: block at the old position", text.startswith(BEGIN))
        check("legacy: later snippet sections present", "## Session tools (session-notes)" in text
              and "## Codex and other sessions" in text)
        check("legacy: user's Uploads section untouched",
              text.endswith(END + "\n\n## Uploads and files\nMy own hand-written rules.\nSecond line.\n"))
        before = open(agents).read()
        rc, out = apply()
        check("legacy: second apply unchanged", "unchanged" in out and open(agents).read() == before)

        # a legacy section in the middle: block goes where the first removed one was
        open(agents, "w").write("# Head\n\n## Codex and other sessions\n- codex line\n\n## Mine\nx\n"
                                "## Session tools (session-notes)\n- tools line\n")
        apply()
        text = open(agents).read()
        check("legacy middle: block at first removed section, both removed",
              text.startswith("# Head\n\n" + BEGIN) and text.count("tools line") == 1
              and text.endswith(END + "\n\n## Mine\nx\n"))

        # B1: the user's own text after the old section survives (H1 section, plain text)
        french = ("# Global\nintro\n\n## session-notes memory\n\nmem line\n\n# Work rules\n"
                  "- never push to main\n### details\n- more\n\nAlways answer in French.\n")
        open(agents, "w").write(french)
        apply()
        text = open(agents).read()
        check("legacy: H1 section and plain text after the old section survive",
              "# Work rules\n- never push to main\n### details\n- more\n\nAlways answer in French.\n"
              in text and "mem line" not in text.split(BEGIN)[0] and text.startswith("# Global\nintro\n\n" + BEGIN)
              and text.count("Always answer in French.") == 1)
        open(agents, "w").write("## session-notes memory\n\nmem line\nAlways answer in French.\n- tools line\n")
        apply()
        text = open(agents).read()
        check("legacy: first unknown line ends the removal, rest kept verbatim",
              text.endswith(END + "\n\nAlways answer in French.\n- tools line\n"))

        # B1b: backups are timestamped and never overwritten
        bk = os.path.join(tmp, "BK.md")
        open(bk, "w").write("one\n")
        apply(path=bk)
        open(bk, "w").write("two\n")
        apply(path=bk)
        got = [open(b).read() for b in baks(bk)]
        check("backups: two changed writes keep two distinct backups", sorted(got) == ["one\n", "two\n"]
              and len(set(baks(bk))) == 2)

        # N8/N9/N4
        evil = os.path.join(tmp, "evil.md")
        open(evil, "w").write("- x\n" + END + "\n- y\n")
        check("addendum with a marker line is refused", refuses(lambda: render(repo, evil)))
        check("empty local path means no addendum", ADDENDUM_HEADING not in render(repo, ""))
        import notes_config
        cfgp = os.path.join(tmp, "rules.toml")
        open(cfgp, "w").write('[rules]\nlocal = ""\n')
        check("config rules.local = empty is accepted as none",
              notes_config.load(cfgp)["rules"]["local"] == "")
        rtext = render(repo, local)
        check("review contract inlined after core with a separator",
              "\n---\n\n# Review contract" in rtext
              and rtext.index("# Standing rules") < rtext.index("# Review contract"))
        big2 = os.path.join(tmp, "big2.md")
        open(big2, "w").write("x" * (MAX_BYTES + 10) + "\n")
        try:
            cmd_apply(big2, False, repo, local)
            msg = ""
        except RulesError as exc:
            msg = str(exc)
        check("oversize message names the 32 KiB project-file cap",
              "32 KiB" in msg and "project_doc_max_bytes" in msg and "project AGENTS.md" in msg)
        check("oversize message does not claim a combined global+project cap",
              msg != "" and "combined size" not in msg and "global and project" not in msg)

        # duplicate markers refuse
        open(agents, "w").write(BEGIN + "\na\n" + END + "\n" + BEGIN + "\nb\n" + END + "\n")
        dup = open(agents).read()
        check("duplicate markers refused", refuses(lambda: cmd_apply(agents, False, repo, local))
              and open(agents).read() == dup)
        open(agents, "w").write(BEGIN + "\nonly begin\n")
        check("lone marker refused", refuses(lambda: cmd_apply(agents, False, repo, local)))

        # size refusal and warning
        big = os.path.join(tmp, "big.md")
        open(big, "w").write("x" * (MAX_BYTES + 10) + "\n")
        check("oversize refused, file untouched", refuses(lambda: cmd_apply(big, False, repo, local))
              and os.path.getsize(big) == MAX_BYTES + 11)
        mid = os.path.join(tmp, "mid.md")
        open(mid, "w").write("y" * 28000 + "\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(buf):
            cmd_apply(mid, False, repo, local)
        check("warning above 28000 but still written", "warning" in buf.getvalue()
              and BEGIN in open(mid).read())

        # dry-run writes nothing
        fresh = os.path.join(tmp, "fresh.md")
        rc, out = apply(path=fresh, dry=True)
        check("dry-run on missing file: diff, nothing written", BEGIN in out
              and not os.path.exists(fresh))
        open(agents, "w").write(legacy)
        rc, out = apply(dry=True)
        check("dry-run on existing file: diff, file and .bak untouched",
              "+" + BEGIN in out and open(agents).read() == legacy)

        # addendum present / absent
        add = os.path.join(tmp, "rules.local.md")
        open(add, "w").write("- my private rule\n")
        text = render(repo, add)
        check("addendum included under its heading", ADDENDUM_HEADING in text
              and "my private rule" in text and text.index("## Rule one") < text.index("my private"))
        check("addendum absent is silent", "my private" not in render(repo, local)
              and ADDENDUM_HEADING not in render(repo, local))
        os.mkdir(os.path.join(tmp, "isdir.md"))
        check("unreadable addendum is loud", refuses(lambda: render(repo, os.path.join(tmp, "isdir.md"))))

        # claude lines + claude-apply
        lines = claude_lines(repo, local)
        check("claude-lines: core, workflow and review contract without addendum", len(lines) == 3
              and lines[0].endswith("rules/core.md") and lines[0].startswith("@")
              and lines[1].endswith("rules/workflow.md")
              and lines[2].endswith("rules/review-contract.md"))
        check("claude-lines: addendum added when present", len(claude_lines(repo, add)) == 4)
        cm = os.path.join(tmp, "CLAUDE.md")
        orig = "# mine\nline\n@other/file.md\n"
        open(cm, "w").write(orig)
        quiet(lambda: cmd_claude_apply(cm, False, repo, local))
        text = open(cm).read()
        check("claude-apply appends section, keeps lines",
              text.startswith(orig) and CLAUDE_HEADING in text and "rules/core.md" in text
              and len(baks(cm)) == 1 and open(baks(cm)[0]).read() == orig)
        rc, out = quiet(lambda: cmd_claude_apply(cm, False, repo, local))
        check("claude-apply idempotent", "unchanged" in out and open(cm).read() == text
              and len(baks(cm)) == 1)
        rc, out = quiet(lambda: cmd_claude_apply(os.path.join(tmp, "new_claude.md"), True, repo, local))
        check("claude-apply dry-run writes nothing", not os.path.exists(os.path.join(tmp, "new_claude.md")))

        # addendum appears later: only its line is added, inside the existing section
        open(cm, "w").write("# mine\n\n" + CLAUDE_HEADING + "\n@" + tilde(os.path.join(
            repo, "rules", "core.md")) + "\n\n## Other\nz\n")
        rc, out = quiet(lambda: cmd_claude_apply(cm, False, repo, add))
        text = open(cm).read()
        check("claude-apply adds only the missing addendum line inside the section",
              text.count("rules/core.md") == 1 and text.count(CLAUDE_HEADING) == 1
              and text.index("@" + tilde(add)) < text.index("## Other")
              and text.index("@" + tilde(add)) > text.index(CLAUDE_HEADING)
              and text.endswith("## Other\nz\n"))
        rc, out = quiet(lambda: cmd_claude_apply(cm, False, repo, add))
        check("claude-apply addendum case idempotent", "unchanged" in out)
        check("render has --- between snippet and core",
              "\n\n---\n\n# Standing rules" in render(repo, local))

        # B3: add-only. A user's own, different core.md lines are never touched or replaced.
        real_home = os.environ.get("HOME")
        os.environ["HOME"] = tmp
        try:
            for rel in (".claude/rules", "dot/claude-rules"):
                os.makedirs(os.path.join(tmp, rel), exist_ok=True)
                open(os.path.join(tmp, rel, "core.md"), "w").write("mine\n")
            mine = "# mine\n@~/.claude/rules/core.md\n@~/dot/claude-rules/core.md\nkeep\n"
            open(cm, "w").write(mine)
            rc, out = quiet(lambda: cmd_claude_apply(cm, False, repo, local))
            text = open(cm).read()
            good = "@" + tilde(os.path.join(repo, "rules", "core.md"))
            check("claude-apply leaves the user's own core.md lines untouched and adds ours",
                  text.startswith(mine) and good in text and "replaced" not in out
                  and text.count("rules/core.md") == 3 and CLAUDE_HEADING in text)
            rc, out = quiet(lambda: cmd_claude_apply(cm, False, repo, local))
            check("claude-apply add-only run is idempotent", "unchanged" in out and open(cm).read() == text)
        finally:
            if real_home is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = real_home
        # a relative @ line resolves against the CLAUDE.md's own folder, never the cwd
        c_rel_line = "@" + tilde(os.path.join(repo, "rules", "core.md"))
        rel_cm = os.path.join(repo, "CLAUDE.md")
        open(rel_cm, "w").write("@rules/core.md\n")
        cwd = os.getcwd()
        os.chdir(tmp)
        try:
            rc, out = quiet(lambda: cmd_claude_apply(rel_cm, False, repo, local))
        finally:
            os.chdir(cwd)
        text = open(rel_cm).read()
        check("claude-apply: relative @rules/core.md beside it counts as present, whatever the cwd",
              text.startswith("@rules/core.md\n") and text.count("rules/core.md") == 1
              and "rules/review-contract.md" in text)
        elsewhere = os.path.join(tmp, "sub")
        os.makedirs(elsewhere)
        open(os.path.join(elsewhere, "CLAUDE.md"), "w").write("@rules/core.md\n")
        rc, out = quiet(lambda: cmd_claude_apply(os.path.join(elsewhere, "CLAUDE.md"), False, repo, local))
        check("claude-apply: the same relative line in another folder does not count",
              open(os.path.join(elsewhere, "CLAUDE.md")).read().count("rules/core.md") == 2)

        # a relative addendum import resolves from the file's folder, not the cwd
        pre = "# mine\n\n" + CLAUDE_HEADING + "\n" + c_rel_line + "\n"
        da = os.path.join(tmp, "dir_a")
        os.makedirs(da)
        ra = os.path.join(da, "CLAUDE.md")
        open(ra, "w").write(pre + "@" + os.path.basename(add) + "\n")   # real addendum only from cwd
        cwd = os.getcwd()
        os.chdir(os.path.dirname(add))
        try:
            quiet(lambda: cmd_claude_apply(ra, False, repo, add, True))
        finally:
            os.chdir(cwd)
        check("claude-apply: a relative line that is the addendum only from the cwd does not hide it",
              open(ra).read().count(tilde(add)) == 1)
        db = os.path.join(tmp, "dir_b")
        os.makedirs(db)
        shutil.copy(add, os.path.join(db, "add_here.md"))
        rb = os.path.join(db, "CLAUDE.md")
        open(rb, "w").write(pre.replace(c_rel_line, "@" + tilde(os.path.join(repo, "rules", "core.md")))
                            + "@add_here.md\n")
        os.chdir(tmp)
        try:
            quiet(lambda: cmd_claude_apply(rb, False, repo, os.path.join(db, "add_here.md"), True))
        finally:
            os.chdir(cwd)
        tb = open(rb).read()
        check("claude-apply: a relative addendum import (from the file's folder) stays last",
              tb.index("rules/workflow.md") < tb.index("@add_here.md")
              and tb.index("rules/review-contract.md") < tb.index("@add_here.md"))

        # workflow pack off: core only. These fail on the old code, which always loaded the
        # review contract and had no pack.
        off = render(repo, local, False)
        check("pack off: codex block has core, not workflow or review contract",
              "## Rule one" in off and "## Rule two" not in off and "# Review contract" not in off)
        on = render(repo, local, True)
        check("pack on: codex block has core, workflow, review contract, in that order",
              on.index("## Rule one") < on.index("## Rule two") < on.index("# Review contract"))
        check("pack off: claude-lines is core only",
              len(claude_lines(repo, local, False)) == 1
              and claude_lines(repo, local, False)[0].endswith("rules/core.md"))
        check("pack on: claude-lines is core, workflow, review contract",
              [l.rsplit("/", 1)[1] for l in claude_lines(repo, local, True)]
              == ["core.md", "workflow.md", "review-contract.md"])
        pk = os.path.join(tmp, "pack.md")
        open(pk, "w").write("# mine\n")
        quiet(lambda: cmd_claude_apply(pk, False, repo, local, False))
        text = open(pk).read()
        check("claude-apply pack off adds only core", text.count("rules/core.md") == 1
              and "workflow.md" not in text and "review-contract" not in text)
        rc, out = quiet(lambda: cmd_claude_apply(pk, False, repo, local, True))
        text = open(pk).read()
        check("claude-apply pack on later adds the pack lines once",
              text.count("rules/core.md") == 1 and text.count("workflow.md") == 1
              and text.count("review-contract.md") == 1)
        before = open(pk).read()
        ebuf = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(ebuf):
            _cmd_claude_apply(pk, False, repo, local, False)
        check("claude-apply pack off: existing pack lines are kept and reported, nothing removed",
              open(pk).read() == before and "left as is" in ebuf.getvalue())
        # The default path: no workflow argument, so the config decides. SESSION_NOTES_CONFIG
        # points at a temp config and HOME at a temp dir, and both are restored after.
        saved = {k: os.environ.get(k) for k in ("HOME", "SESSION_NOTES_CONFIG")}
        fhome = os.path.join(tmp, "fakehome")
        os.makedirs(fhome)
        os.environ["HOME"] = fhome
        try:
            cfgf = os.path.join(tmp, "default-path.toml")
            for label, body, pack in (("key absent", "", False),
                                      ("workflow.enabled = false", "[workflow]\nenabled = false\n", False),
                                      ("workflow.enabled = true", "[workflow]\nenabled = true\n", True)):
                open(cfgf, "w").write(body)
                os.environ["SESSION_NOTES_CONFIG"] = cfgf
                text = _render(repo, local)
                names = [l.rsplit("/", 1)[1] for l in _claude_lines(repo, local)]
                want = ["core.md", "workflow.md", "review-contract.md"] if pack else ["core.md"]
                check("no-flag render, %s: pack %s" % (label, "loaded" if pack else "not loaded"),
                      ("## Rule two" in text) == pack and ("# Review contract" in text) == pack
                      and "## Rule one" in text)
                check("no-flag claude-lines, %s: %s" % (label, ", ".join(want)), names == want)
            cmf = os.path.join(tmp, "default-cm.md")
            open(cfgf, "w").write("")
            quiet(lambda: _cmd_claude_apply(cmf, False, repo, local))
            check("no-flag claude-apply, key absent: only core imported",
                  open(cmf).read().count("@") == 1 and "workflow.md" not in open(cmf).read())
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        check("an explicit workflow flag wins over the config",
              workflow_enabled(True) is True and workflow_enabled(False) is False)

        # claude-apply upgrade with the pack on: pack lines land BEFORE an existing addendum
        # import (the addendum loads last, as core.md says); idempotent afterwards.
        up = os.path.join(tmp, "upgrade.md")
        c_line = "@" + tilde(os.path.join(repo, "rules", "core.md"))
        open(up, "w").write("# mine\n\n" + CLAUDE_HEADING + "\n" + c_line + "\n@" + tilde(add) + "\n\n## Other\nz\n")
        quiet(lambda: cmd_claude_apply(up, False, repo, add, True))
        text = open(up).read()
        order = [text.index(x) for x in ("rules/core.md", "rules/workflow.md",
                                         "rules/review-contract.md", tilde(add), "## Other")]
        check("claude-apply upgrade puts new pack lines before the existing addendum import",
              order == sorted(order) and text.endswith("## Other\nz\n"))
        rc, out = quiet(lambda: cmd_claude_apply(up, False, repo, add, True))
        check("claude-apply upgrade case idempotent", "unchanged" in out and open(up).read() == text)

        # codex-defaults
        cfg = os.path.join(tmp, "config.toml")
        open(cfg, "w").write('approval_policy = "on-request"\n\n# the tui\n[tui]\nx = 1\n')
        quiet(lambda: cmd_codex_defaults(cfg, True))
        check("defaults dry-run writes nothing", not baks(cfg))
        quiet(lambda: cmd_codex_defaults(cfg, False))
        text = open(cfg).read()
        top = text.split("[tui]")[0]
        check("defaults land before the first table", 'model = "%s"' % DEFAULT_MODEL in top
              and 'model_reasoning_effort = "%s"' % DEFAULT_EFFORT in top
              and text.count("model = ") == 1 and "# the tui\n[tui]" in text
              and 'approval_policy = "on-request"' in top)
        check("defaults keep a .bak", len(baks(cfg)) == 1)
        rc, out = quiet(lambda: cmd_codex_defaults(cfg, False))
        check("defaults idempotent", "unchanged" in out and open(cfg).read() == text)
        open(cfg, "w").write('model = "mine"\n[tui]\nmodel_reasoning_effort = "low"\n')
        quiet(lambda: cmd_codex_defaults(cfg, False))
        text = open(cfg).read()
        check("defaults: set key kept, table key does not count",
              text.count('model = "mine"') == 1 and DEFAULT_MODEL not in text
              and text.split("[tui]")[0].count("model_reasoning_effort") == 1)
        none = os.path.join(tmp, "sub", "config.toml")
        quiet(lambda: cmd_codex_defaults(none, False))
        check("defaults create a missing config", 'model = "%s"' % DEFAULT_MODEL in open(none).read())

        # codex-features
        try:
            import tomllib as _tl
        except ImportError:
            _tl = None
        fcfg = os.path.join(tmp, "features", "config.toml")
        quiet(lambda: cmd_codex_features(fcfg, False))
        ft = open(fcfg).read()
        check("features: a missing config gets the table, the marker above the key",
              ft == "[features]\n%s\n%s = false\n" % (FEATURES_COMMENT, FEATURES_KEY))
        rc, out = quiet(lambda: cmd_codex_features(fcfg, False))
        check("features: a second run is a no-op (already set)", "already set" in out and open(fcfg).read() == ft)
        open(fcfg, "w").write('model = "m"\n\n[tui]\nx = 1\n')
        quiet(lambda: cmd_codex_features(fcfg, True))
        check("features: dry run writes nothing", open(fcfg).read() == 'model = "m"\n\n[tui]\nx = 1\n' and not baks(fcfg))
        quiet(lambda: cmd_codex_features(fcfg, False))
        ft = open(fcfg).read()
        check("features: appended table after existing ones, one blank line between, backup kept",
              ft == 'model = "m"\n\n[tui]\nx = 1\n\n[features]\n%s\n%s = false\n' % (FEATURES_COMMENT, FEATURES_KEY)
              and len(baks(fcfg)) == 1)
        open(fcfg, "w").write('[features]\nother = true\n# note\n\n[tui]\nx = 1\n')
        quiet(lambda: cmd_codex_features(fcfg, False))
        ft = open(fcfg).read()
        check("features: an existing [features] table gets the key after its last key",
              ft == '[features]\nother = true\n%s\n%s = false\n# note\n\n[tui]\nx = 1\n' % (FEATURES_COMMENT, FEATURES_KEY))
        if _tl:
            d = _tl.loads(ft)
            check("features: result parses with both keys", d["features"] == {"other": True, FEATURES_KEY: False}
                  and d["tui"] == {"x": 1})
        for val in ("true", "false"):
            orig = '[features]\n%s = %s\n' % (FEATURES_KEY, val)
            open(fcfg, "w").write(orig)
            rc, out = quiet(lambda: cmd_codex_features(fcfg, False))
            check("features: an explicit %s is left untouched" % val, "already set" in out and open(fcfg).read() == orig)
        open(fcfg, "w").write('[features]\nother = 1')
        quiet(lambda: cmd_codex_features(fcfg, False))
        check("features: a table with no final newline still gets a clean edit",
              open(fcfg).read() == '[features]\nother = 1\n%s\n%s = false\n' % (FEATURES_COMMENT, FEATURES_KEY))
        rc, out = quiet(lambda: cmd_codex_features(fcfg, False, status=True))
        check("features: --status prints false", out.strip() == "false")
        for spelling in ('features.web_search = true\n', 'features.daemon_auto_start = true\n',
                         'features = { web_search = true }\n', '[ features ]\nx = 1\n',
                         '["features"]\nx = 1\n', "['features']\nx = 1\n", '[features.x]\ny = 1\n',
                         'a = 1\n\n[features.x]\ny = 1\n'):
            open(fcfg, "w").write(spelling)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = main(["codex-features", "--config", fcfg])
            check("features: refuses %r (rc nonzero, file untouched, says how to set it)" % spelling,
                  rc != 0 and open(fcfg).read() == spelling and "codex features disable daemon_auto_start" in err.getvalue())

        # F1: defaults never land inside environment_render's block (it is rewritten on apply)
        import environment_render as er
        ed = os.path.join(tmp, "envloop")
        os.makedirs(os.path.join(ed, "claude"))
        os.makedirs(os.path.join(ed, "codex"))
        esrc = os.path.join(ed, "environment.md")
        open(esrc, "w").write("- Organization: Example Co\n")
        ectx = er.Ctx(esrc, os.path.join(ed, "claude"), os.path.join(ed, "codex"),
                      bin_dirs=[os.path.join(ed, "bin")])
        for label, start in (("a comment above the table", '# about tui\n[tui]\nx = 1\n'),
                             ("no comment", '[tui]\nx = 1\n'),
                             ("approval key above", 'approval_policy_note = 1\n\n[tui]\nx = 1\n')):
            open(ectx.config_toml, "w").write(start)
            quiet(lambda: er.cmd_apply(ectx, "codex", True, allow_worktree=True))
            quiet(lambda: cmd_codex_defaults(ectx.config_toml, False))
            t1 = open(ectx.config_toml).read()
            end_at = t1.index(er.CODEX_END)
            check("env block + defaults (%s): defaults land after the block's end marker" % label,
                  'model = "%s"' % DEFAULT_MODEL in t1 and t1.index("model =") > end_at
                  and t1.count("model =") == 1 and t1.index("[tui]") > t1.index("model_reasoning_effort"))
            rc, out = quiet(lambda: er.cmd_diff(ectx, "codex"))
            check("env block + defaults (%s): environment_render diff is clean" % label, rc == 0 and out == "")
            quiet(lambda: er.cmd_apply(ectx, "codex", True, allow_worktree=True))
            check("env block + defaults (%s): re-apply keeps the defaults (no loop)" % label,
                  open(ectx.config_toml).read() == t1)
            rc, out = quiet(lambda: cmd_codex_defaults(ectx.config_toml, False))
            check("env block + defaults (%s): defaults second run unchanged" % label,
                  "unchanged" in out and open(ectx.config_toml).read() == t1)
            try:
                import tomllib
            except ImportError:
                tomllib = None
            if tomllib is None:
                if label == "no comment":   # one notice per run is enough
                    print("tomllib unavailable: TOML validity asserts skipped (run under python3.11+)")
            else:
                d1 = tomllib.loads(t1)
                check("env block + defaults (%s): parses, model and sandbox_mode top-level" % label,
                      d1["model"] == DEFAULT_MODEL and d1["sandbox_mode"] == "workspace-write"
                      and d1["tui"] == {"x": 1})
        # the reverse order: defaults first, then the block: the block goes above the defaults' neighbours
        open(ectx.config_toml, "w").write('# about tui\n[tui]\nx = 1\n')
        quiet(lambda: cmd_codex_defaults(ectx.config_toml, False))
        quiet(lambda: er.cmd_apply(ectx, "codex", True, allow_worktree=True))
        t2 = open(ectx.config_toml).read()
        quiet(lambda: cmd_codex_defaults(ectx.config_toml, False))
        check("defaults first, then the block: both survive, diff clean, defaults still top-level",
              open(ectx.config_toml).read() == t2 and t2.count("model =") == 1
              and t2.index("model =") < t2.index("[tui]") and t2.count(er.CODEX_BEGIN) == 1
              and quiet(lambda: er.cmd_diff(ectx, "codex"))[0] == 0
              and not (t2.index(er.CODEX_BEGIN) < t2.index("model =") < t2.index(er.CODEX_END)))

        # upgrade: 91c581a's codex-defaults put its group INSIDE the block, just before END
        open(ectx.config_toml, "w").write('# about tui\n[tui]\nx = 1\n')
        quiet(lambda: er.cmd_apply(ectx, "codex", True, allow_worktree=True))
        good = open(ectx.config_toml).read()
        stray = ("# session-notes defaults (change freely)\nmodel = \"%s\"\n"
                 "model_reasoning_effort = \"high\"\n\n" % DEFAULT_MODEL)   # 91c581a's text
        bad = good.replace(er.CODEX_END + "\n", stray + er.CODEX_END + "\n")
        check("upgrade: the bad state really has the keys inside the block", bad != good
              and bad.index("model_reasoning_effort") < bad.index(er.CODEX_END))
        open(ectx.config_toml, "w").write(bad)
        rc, out = quiet(lambda: er.cmd_diff(ectx, "codex"))
        check("upgrade: diff names the move", rc == 1 and "moves them" in out and "high" in out)
        quiet(lambda: er.cmd_apply(ectx, "codex", True, allow_worktree=True))
        t3 = open(ectx.config_toml).read()
        check("upgrade: comment and both keys (customized value kept) survive after the END marker",
              t3.count("model_reasoning_effort") == 1 and 'model_reasoning_effort = "high"' in t3
              and t3.count("# session-notes defaults (change freely)") == 1
              and t3.index("# session-notes defaults") > t3.index(er.CODEX_END)
              and t3.index("model =") < t3.index("[tui]") and "# about tui\n[tui]" in t3)
        try:
            import tomllib
        except ImportError:
            tomllib = None
        if tomllib:
            d3 = tomllib.loads(t3)
            check("upgrade: parses; model keys top-level",
                  d3["model_reasoning_effort"] == "high" and d3["model"] == DEFAULT_MODEL
                  and d3["tui"] == {"x": 1})
        check("upgrade: second apply is a no-op, diff clean, codex-defaults a no-op",
              quiet(lambda: er.cmd_apply(ectx, "codex", True, allow_worktree=True))[1].count("already match") == 1
              and open(ectx.config_toml).read() == t3 and quiet(lambda: er.cmd_diff(ectx, "codex")) == (0, "")
              and "unchanged" in quiet(lambda: cmd_codex_defaults(ectx.config_toml, False))[1]
              and open(ectx.config_toml).read() == t3)
        # a multi-line construct in that spot is refused, never deleted
        weird = good.replace(er.CODEX_END + "\n", 'extra = """\nx\n"""\n' + er.CODEX_END + "\n")
        open(ectx.config_toml, "w").write(weird)
        try:
            er.cmd_apply(ectx, "codex", True, allow_worktree=True)
            refused = False
        except er.EnvError:
            refused = True
        check("upgrade: a multi-line construct inside the block is refused and the file untouched",
              refused and open(ectx.config_toml).read() == weird)

        # prune ranks by the stamp in the NAME, not mtime (older releases made copy2 backups)
        pd = os.path.join(tmp, "prune")
        os.makedirs(pd)
        pf = os.path.join(pd, "f.toml")
        open(pf, "w").write("x")
        names = ["f.toml.bak-session-notes-20260101-000001", "f.toml.bak-session-notes-20260101-000002",
                 "f.toml.bak-session-notes-20260101-000002-1", "f.toml.bak-session-notes-20260101-000002-2",
                 "f.toml.bak-session-notes-20260101-000003", "f.toml.bak-session-notes-20250101-000009"]
        for i, n in enumerate(names):          # mtimes inverted: the newest name is the oldest file
            fp = os.path.join(pd, n)
            open(fp, "w").write(n)
            os.utime(fp, (1000000000 + (len(names) - i) * 1000,) * 2)
        keep_n = os.path.join(pd, names[2])    # the just-written one is a tie member, not the newest
        prune_backups(pf, keep_n)
        left = sorted(n for n in os.listdir(pd) if ".bak-" in n)
        check("prune by name: keep + the 2 newest others (3 total), whatever the mtimes",
              left == sorted([names[2], names[4], names[3]]))
        prune_backups(pf, os.path.join(pd, names[3]))
        check("prune by name: pruning again with the newest tie member as keep",
              sorted(n for n in os.listdir(pd) if ".bak-" in n) == sorted([names[2], names[3], names[4]]))
        env_names = ["g.json.bak-environment-20260101-000001-2", "g.json.bak-environment-20260101-000001",
                     "g.json.bak-environment-20260101-000001-1", "g.json.bak-environment-20260101-000000",
                     "g.json.bak-environment-20250101-000000"]
        for n in env_names:
            open(os.path.join(pd, n), "w").write("x")
        prune_backups(os.path.join(pd, "g.json"), os.path.join(pd, env_names[0]), ".bak-environment")
        check("prune by name: environment_render's name format, same rule",
              sorted(n for n in os.listdir(pd) if n.startswith("g.json")) == sorted(env_names[:3]))

        # --- #97: the global AGENTS.md is sized against the configured project_doc_max_bytes ---
        cd = os.path.join(tmp, "capdir")
        os.makedirs(cd)
        cap_agents = os.path.join(cd, "AGENTS.md")
        cap_cfg = os.path.join(cd, "config.toml")

        def cap_apply(cfg_text, body):
            if cfg_text is None:
                if os.path.exists(cap_cfg):
                    os.unlink(cap_cfg)
            else:
                open(cap_cfg, "w").write(cfg_text)
            open(cap_agents, "w").write(body)
            err = io.StringIO()
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    cmd_apply(cap_agents, False, repo, local)
                return None, err.getvalue()
            except RulesError as exc:
                return str(exc), err.getvalue()

        fat = "x" * (MAX_BYTES + 500) + "\n"
        refused, _ = cap_apply("project_doc_max_bytes = 65536\n", fat)
        check("cap: a raised configured cap accepts a file between 32768 and it",
              refused is None and os.path.getsize(cap_agents) > MAX_BYTES)
        refused, _ = cap_apply('model = "x"\n', fat)
        check("cap: an absent key keeps 32768 and the label says default, not config.toml",
              refused is not None and "32 KiB, Codex's default" in refused
              and "config.toml" not in refused)
        refused, _ = cap_apply(None, fat)
        check("cap: no config.toml keeps 32768", refused is not None)
        refused, _ = cap_apply("project_doc_max_bytes = 40000\n", "x" * 41000 + "\n")
        check("cap: a file over the raised cap is refused naming that cap",
              refused is not None and "40000" in refused and "config.toml" in refused)
        for bad, shown in (('"big"', "big"), ("true", "true"), ("-5", "-5")):
            refused, _ = cap_apply("project_doc_max_bytes = %s\n" % bad, "small\n")
            check("cap: project_doc_max_bytes = %s refuses naming key and value" % bad,
                  refused is not None and "project_doc_max_bytes" in refused and shown in refused.lower()
                  and open(cap_agents).read() == "small\n")
        refused, _ = cap_apply("project_doc_max_bytes = 0\n", "small\n")
        check("cap: project_doc_max_bytes = 0 is valid config and writes",
              refused is None and "session-notes" in open(cap_agents).read())
        refused, _ = cap_apply("project_doc_max_bytes = 0\n", fat)
        check("cap: 0 is sized against 32768, labelled default",
              refused is not None and "32 KiB, Codex's default" in refused and "config.toml" not in refused)
        refused, _ = cap_apply("project_doc_max_bytes = 0x10000\n", fat)
        check("cap: a hex integer is read on every Python", refused is None)
        for tl in (None, codex_config._tomllib):
            check("cap: read_settings reads hex 0x10000 as 65536 (scanner and tomllib)",
                  codex_config.read_settings("project_doc_max_bytes = 0x10000\n", tl)
                  == ({"project_doc_max_bytes": 65536}, []))
        check("cap: read_settings skips a BOM",
              codex_config.read_settings("\ufeffproject_doc_max_bytes = 7\n")[0]
              == {"project_doc_max_bytes": 7})
        for lit in ("0o200000", "0b10000000000000000", "0x1_0000"):
            refused, _ = cap_apply("project_doc_max_bytes = %s\n" % lit, fat)
            check("cap: integer form %s is read" % lit, refused is None)
        refused, _ = cap_apply("\ufeffproject_doc_max_bytes = 65536\n", fat)
        check("cap: a UTF-8 BOM before the config is skipped", refused is None)
        refused, _ = cap_apply('x = """\nunterminated\n', "small\n")
        check("cap: an unparseable config says cannot parse, not a malformed key",
              refused is not None and "cannot parse" in refused
              and "project_doc_max_bytes is malformed" not in refused)
        big_repo = os.path.join(tmp, "repo_big")
        shutil.copytree(repo, big_repo)
        with open(os.path.join(big_repo, "rules", "core.md"), "a") as fh:
            fh.write("z" * (MAX_BYTES + 100) + "\n")
        open(cap_agents, "w").write("")
        os.unlink(cap_cfg)
        try:
            cmd_apply(cap_agents, False, big_repo, local)
            refused = None
        except RulesError as exc:
            refused = str(exc)
        except Exception as exc:
            refused = "CRASH %r" % exc
        check("cap: a block over the default with no config.toml is a clean refusal",
              refused is not None and not refused.startswith("CRASH") and "config.toml" not in refused
              and "32 KiB default" in refused)
        refused, _ = cap_apply("project_doc_max_bytes = 100\n", "small\n")
        check("cap: a cap below the session-notes block says it is too small for the block",
              refused is not None and "too small for the session-notes block" in refused
              and open(cap_agents).read() == "small\n")
        refused, _ = cap_apply(None, "")
        applied = open(cap_agents).read()
        refused, _ = cap_apply(None, applied + "\n" * (MAX_BYTES + 50 - len(applied.encode())))
        check("cap: a file whose only overage is trailing whitespace is accepted",
              refused is None and len(open(cap_agents).read().encode()) > MAX_BYTES)
        refused, err = cap_apply("project_doc_max_bytes = 65536\n", "y" * 40000 + "\n")
        check("cap: the warning scales with the cap (40000 of 65536 is quiet)",
              refused is None and "close to" not in err and warn_bytes(MAX_BYTES) == WARN_BYTES)
        refused, err = cap_apply("project_doc_max_bytes = 65536\n", "y" * 60000 + "\n")
        check("cap: 60000 of 65536 warns, naming 65536",
              refused is None and "close to the 65536" in err)
        import memory_hygiene_canary as mhc
        for tl in (mhc._tomllib, None):
            open(cap_cfg, "w").write('project_doc_max_bytes = "big"\n')
            try:
                got_cap, _fb, prob = mhc._codex_doc_settings(cd)
            except Exception as exc:
                got_cap, prob = None, "RAISED %r" % exc
            if tl is None:
                saved_t, mhc._tomllib = mhc._tomllib, None
                try:
                    got_cap, _fb, prob = mhc._codex_doc_settings(cd)
                finally:
                    mhc._tomllib = saved_t
            check("cap: the canary reports a malformed value and never raises (%s)"
                  % ("scanner" if tl is None else "default parser"),
                  got_cap == MAX_BYTES and prob is not None and "project_doc_max_bytes" in prob
                  and "big" in prob)

        # --- #50.2 / #73.6: prune_backups ---
        pd2 = os.path.join(tmp, "prune2")
        os.makedirs(pd2)
        pf2 = os.path.join(pd2, "f.toml")
        open(pf2, "w").write("x")
        future = time.time() + 10 ** 7
        n2 = ["f.toml.bak-session-notes-20260101-00000%d" % i for i in (1, 2, 3, 4)]
        for n in n2:
            open(os.path.join(pd2, n), "w").write(n)
            os.utime(os.path.join(pd2, n), (future, future))   # future mtimes: mtime must not matter
        for spelling in (pd2 + "//" + n2[0], n2[0]):
            prune_backups(pf2, spelling)
            left = sorted(n for n in os.listdir(pd2) if ".bak-" in n)
            check("prune: the backup just written survives however its path is spelled (%s)"
                  % ("bare" if spelling == n2[0] else "double slash"),
                  n2[0] in left and len(left) == 3 and n2[3] in left and n2[2] in left)
            open(os.path.join(pd2, n2[1]), "w").write("x")
            os.utime(os.path.join(pd2, n2[1]), (future, future))
        for n in os.listdir(pd2):
            if ".bak-" in n:
                os.unlink(os.path.join(pd2, n))
        # a directory that matches the pattern is skipped, never unlinked
        dname = "f.toml.bak-session-notes-20200101-000000"
        os.mkdir(os.path.join(pd2, dname))
        for n in n2:
            open(os.path.join(pd2, n), "w").write(n)
        try:
            prune_backups(pf2, os.path.join(pd2, n2[3]))
            raised = False
        except OSError:
            raised = True
        check("prune: a directory matching the pattern is skipped, not raised on",
              not raised and os.path.isdir(os.path.join(pd2, dname))
              and sorted(n for n in os.listdir(pd2) if n.endswith(tuple("1234"))
                         and os.path.isfile(os.path.join(pd2, n)))[-3:] == n2[1:])
        os.rmdir(os.path.join(pd2, dname))
        # the pattern ends at \Z: a name with a trailing newline is not ours
        nl = n2[0] + "\n"
        open(os.path.join(pd2, nl), "w").write("x")
        prune_backups(pf2, os.path.join(pd2, n2[3]))
        check("prune: a name with a trailing newline is not a backup and is left alone",
              os.path.exists(os.path.join(pd2, nl)))
        if os.path.exists(os.path.join(pd2, nl)):
            os.unlink(os.path.join(pd2, nl))
        # a future-stamped name does not hold a slot: it ranks oldest
        for n in os.listdir(pd2):
            if ".bak-" in n:
                os.unlink(os.path.join(pd2, n))
        fut = "f.toml.bak-session-notes-29990101-000000"
        for n in n2[:3] + [fut]:
            open(os.path.join(pd2, n), "w").write(n)
        prune_backups(pf2, os.path.join(pd2, n2[2]))
        left = sorted(n for n in os.listdir(pd2) if ".bak-" in n)
        check("prune: a stamp more than a day in the future ranks oldest and is pruned first",
              left == sorted(n2[:3]))
        # new backup names are UTC, so they cannot misorder across a DST change
        import datetime as _dt
        saved_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Tokyo"
        time.tzset()
        try:
            utc_now = _dt.datetime.now(_dt.timezone.utc)
            stamp = backup_path(pf2).rsplit("-", 2)[-2:]
            got = _dt.datetime.strptime("-".join(stamp), "%Y%m%d-%H%M%S").replace(tzinfo=_dt.timezone.utc)
        finally:
            if saved_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = saved_tz
            time.tzset()
        check("prune: backup_path stamps UTC, whatever the local zone",
              abs((got - utc_now).total_seconds()) < 5)

        # B2: the scanner
        def defaults_of(text):
            f = os.path.join(tmp, "t.toml")
            open(f, "w").write(text)
            quiet(lambda: cmd_codex_defaults(f, False))
            return open(f).read()

        arr = defaults_of('rows = [\n  ["a", "b"],\n  ["c"]\n]\n[tui]\nx = 1\n')
        check("scanner: [a,b] rows in a top-level array are not tables",
              arr.index("model =") > arr.index('["c"]') and arr.index("model =") < arr.index("[tui]"))
        ml = defaults_of('s = """\n[important]\nmore\n"""\n[tui]\nx = 1\n')
        check("scanner: a [line] inside a triple-quoted string is not a table",
              ml.index("model =") > ml.index('more\n"""') and ml.index("model =") < ml.rindex("[tui]"))
        lit = defaults_of("s = '''\n[important]\n'''\n[tui]\nx = 1\n")
        check("scanner: same for a literal ''' string", lit.index("model =") > lit.index("[important]"))
        q = defaults_of('"model" = "mine"\n\'model_reasoning_effort\' = "low"\n[tui]\n')
        check("scanner: quoted keys count as set", "gpt-6.2" not in q and q.count("model") == 2)
        cm2 = defaults_of("# [x]\nfoo = 1\n[tui]\n")
        check("scanner: a comment line starting with # [x] is not a table",
              cm2.index("model =") < cm2.index("[tui]") and "# [x]" in cm2)
        for name, bad in (("unterminated string", 'a = "oops\n[tui]\n'),
                          ("unbalanced array", 'a = [\n1,\n')):
            f = os.path.join(tmp, "bad.toml")
            open(f, "w").write(bad)
            check("scanner refuses: " + name, refuses(lambda: cmd_codex_defaults(f, False))
                  and open(f).read() == bad and not baks(f))

        # R1: the walk-up never steps into a string
        def check_di(text, label):
            out1 = defaults_of(text)
            f = os.path.join(tmp, "t.toml")
            body = out1.split('"""')
            check(label + ": keys land outside the string",
                  len(body) == 3 and "model" not in body[1] and "# heading" in body[1]
                  and 'model = "%s"' % DEFAULT_MODEL in out1
                  and out1.index("model =") > out1.rindex('"""'))
            rc, out = quiet(lambda: cmd_codex_defaults(f, False))
            check(label + ": second run unchanged", "unchanged" in out and open(f).read() == out1)

        di_tail = 'di = """\ntext\n# heading"""\n'
        saved = sys.modules.get("tomllib", "absent")
        for mode in ("validation on (when available)", "validation skipped"):
            if mode == "validation skipped":
                sys.modules["tomllib"] = None   # makes `import tomllib` raise ImportError
            try:
                check_di(di_tail + "[tui]\nx=1\n", "R1 with table, " + mode)
                check_di(di_tail, "R1 no table, " + mode)
            finally:
                if saved == "absent":
                    sys.modules.pop("tomllib", None)
                else:
                    sys.modules["tomllib"] = saved

        # R2: up to two quotes before a closing delimiter, and no splitting on U+2028
        q4 = defaults_of('b = """x""""\n[tui]\nx = 1\n')
        check("scanner: a string ending in a quote before the closing triple quote",
              q4.index("model =") < q4.index("[tui]") and q4.index("model =") > q4.index('x""""'))
        q5 = defaults_of("c = '''y'''''\n[tui]\nx = 1\n")
        check("scanner: same for ''' with two quotes of content",
              q5.index("model =") < q5.index("[tui]") and q5.index("model =") > q5.index("y'''''"))
        ls = defaults_of('s = "a' + chr(0x2028) + 'b"\n[tui]\nx = 1\n')
        check("scanner: U+2028 inside a string is not a line break",
              ("a" + chr(0x2028) + "b") in ls and ls.index("model =") < ls.index("[tui]")
              and ls.index("model =") > ls.index("b\""))
        ls2 = defaults_of('s = """a' + chr(0x2028) + '[fake]\n"""\n[tui]\n')
        check("scanner: U+2028 then [fake] inside a multi-line string stays in the string",
              ls2.index("model =") > ls2.index('[fake]') + 12 and ls2.index("model =") < ls2.index("[tui]"))

        # R4: only the newest 3 of the tool's own backups are kept
        pr = os.path.join(tmp, "PRUNE.md")
        lookalike = pr + BAK + "-old"
        install_bak = pr + BAK
        open(lookalike, "w").write("keep\n")
        open(install_bak, "w").write("keep\n")
        for k in range(6):
            open(pr, "w").write("v%d\n" % k)
            apply(path=pr)
        mine_baks = baks(pr)
        mine_baks = [b for b in mine_baks if b != lookalike]
        check("prune: exactly 3 timestamped backups remain, the newest ones",
              len(mine_baks) == 3 and sorted(open(b).read() for b in mine_baks) == ["v3\n", "v4\n", "v5\n"])
        check("prune: install.sh's backup and a lookalike name are never touched",
              open(lookalike).read() == "keep\n" and open(install_bak).read() == "keep\n")

        # backups with names stamped later than now: the new backup is never the one pruned
        fut = os.path.join(tmp, "FUT.md")
        open(fut, "w").write("old\n")
        for k, stamp in enumerate(("29991231-235959", "29991231-235958", "29991231-235957")):
            b = "%s%s-%s" % (fut, BAK, stamp)
            open(b, "w").write("f%d\n" % k)
            os.utime(b, (time.time() - 100 * (k + 1), time.time() - 100 * (k + 1)))
        rc, out = apply(path=fut)
        kept = baks(fut)
        newest = [b for b in kept if "2999" not in b]
        check("prune: a fresh backup survives three future-named older ones, and its path is real",
              len(newest) == 1 and open(newest[0]).read() == "old\n" and len(kept) == 3
              and os.path.basename(newest[0]) in out)

        # R5: a snippet heading followed directly by the user's own text stays, body and all
        mine3 = "## Codex and other sessions\n- my own notes on codex\n"
        open(agents, "w").write(mine3)
        apply()
        text = open(agents).read()
        check("legacy R5: heading with the user's own body is kept in place",
              text.startswith(mine3) and text.count("- my own notes on codex") == 1
              and text.count(BEGIN) == 1)
        open(agents, "w").write("## Codex and other sessions\n\n## Uploads\nmine\n")
        apply()
        text = open(agents).read()
        check("legacy R5: an empty snippet section is removed",
              text.startswith(BEGIN) and text.endswith(END + "\n\n## Uploads\nmine\n")
              and text.count("## Codex and other sessions") == 1)

        # profiles
        cd = os.path.join(tmp, "codexdir")
        quiet(lambda: cmd_profiles(cd, True))
        check("profiles dry-run writes nothing", not os.path.exists(cd))
        os.makedirs(cd)
        open(os.path.join(cd, "build.config.toml"), "w").write("mine\n")
        quiet(lambda: cmd_profiles(cd, False))
        check("profiles: existing never overwritten, absent created",
              open(os.path.join(cd, "build.config.toml")).read() == "mine\n"
              and 'model = "%s"' % PROFILES["review"][0] in open(
                  os.path.join(cd, "review.config.toml")).read())
        rc, out = quiet(lambda: cmd_profiles(cd, False))
        check("profiles idempotent", "unchanged" in out)

        # the names come from [models].codex: a non-default dict flows through every path
        import copy
        mm = copy.deepcopy(notes_config.DEFAULTS["models"]["codex"])
        mm["session"] = {"model": "cx-session", "effort": "high"}
        mm["builder"] = {"model": "cx-build", "effort": "low"}
        mm["reviewer_large"] = {"model": "cx-review", "effort": "xhigh"}
        check("models seam: defaults follow the session role",
              'model = "cx-session"' in codex_defaults("", mm)
              and 'model_reasoning_effort = "high"' in codex_defaults("", mm)
              and "gpt-6.2" not in codex_defaults("", mm))
        check("models seam: build and review profiles follow builder and reviewer_large",
              'model = "cx-build"' in profile_text("build", mm)
              and 'model_reasoning_effort = "low"' in profile_text("build", mm)
              and 'model = "cx-review"' in profile_text("review", mm)
              and 'model_reasoning_effort = "xhigh"' in profile_text("review", mm)
              and "(codex -p build)" in profile_text("build", mm))
        cd2 = os.path.join(tmp, "codexdir2")
        quiet(lambda: cmd_profiles(cd2, False, mm))
        cf2 = os.path.join(tmp, "cfg-models.toml")
        quiet(lambda: cmd_codex_defaults(cf2, False, mm))
        check("models seam: cmd_profiles and cmd_codex_defaults write the dict's names",
              'model = "cx-build"' in open(os.path.join(cd2, "build.config.toml")).read()
              and 'model = "cx-session"' in open(cf2).read())
        check("default config is byte-identical to the old literals",
              PROFILES == {"build": ("gpt-6.2-sol", "medium", "writes the code (codex -p build)"),
                           "review": ("gpt-6.2-astra", "medium",
                                      "refutes a change with fresh context (codex -p review)")}
              and (DEFAULT_MODEL, DEFAULT_EFFORT) == ("gpt-6.2-astra", "medium"))

        # no em dash in what we render
        check("no em dash in output", chr(0x2014) not in render(repo, add))
    return 1 if fails else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="standing rules for Claude Code and Codex")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("render")
    p.add_argument("--agent", choices=("codex", "claude"), default="codex")
    for name in ("apply", "claude-apply"):
        p = sub.add_parser(name)
        p.add_argument("--file", required=True)
        p.add_argument("--dry-run", "-n", action="store_true")
        p.add_argument("--yes", "-y", action="store_true", help="accepted for install.sh; never prompts")
    sub.add_parser("claude-lines")
    p = sub.add_parser("snippet")
    p.add_argument("--file", required=True)
    p = sub.add_parser("global-import")
    p.add_argument("--file", required=True)
    p.add_argument("--dry-run", "-n", action="store_true")
    p.add_argument("--yes", "-y", action="store_true", help="accepted for install.sh; never prompts")
    p = sub.add_parser("codex-defaults")
    p.add_argument("--config", required=True)
    p.add_argument("--dry-run", "-n", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    p = sub.add_parser("codex-features")
    p.add_argument("--config", required=True)
    p.add_argument("--dry-run", "-n", action="store_true")
    p.add_argument("--status", action="store_true", help="print false, true, other or absent; change nothing")
    p.add_argument("--yes", "-y", action="store_true")
    p = sub.add_parser("profiles")
    p.add_argument("--dir", required=True)
    p.add_argument("--dry-run", "-n", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    try:
        if args.cmd == "render":
            if args.agent == "claude":
                print("\n".join(claude_lines()))
            else:
                sys.stdout.write(render())
            return 0
        if args.cmd == "apply":
            return cmd_apply(args.file, args.dry_run)
        if args.cmd == "claude-apply":
            return cmd_claude_apply(args.file, args.dry_run)
        if args.cmd == "snippet":
            sys.stdout.write(snippet_text(args.file))
            return 0
        if args.cmd == "claude-lines":
            print("\n".join(claude_lines()))
            return 0
        if args.cmd == "global-import":
            return cmd_global_import(args.file, args.dry_run)
        if args.cmd == "codex-defaults":
            return cmd_codex_defaults(args.config, args.dry_run)
        if args.cmd == "codex-features":
            return cmd_codex_features(args.config, args.dry_run, args.status)
        if args.cmd == "profiles":
            return cmd_profiles(args.dir, args.dry_run)
    except RulesError as exc:
        print("rules_block.py: %s" % exc, file=sys.stderr)
        return 2
    ap.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
