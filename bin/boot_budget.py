#!/usr/bin/env python3
"""boot_budget.py -- the ONE home for Claude Code boot-prefix char budgets.

Claude Code loads a boot set of instruction files at session start: the global
`<CLAUDE_CONFIG_DIR>/CLAUDE.md`, plus the CLAUDE.md files from `~` down to the cwd's
scope root, each recursively `@import`-ing more files (memory indexes, RESUME notes,
running logs, ...). It warns when the TOTAL exceeds 150,000 chars. Separately,
Claude Code's NATIVE auto memory (the assumed default: on unless `autoMemoryEnabled` is
false in a project's `.claude/settings.json` / `settings.local.json` or in the user-level
`<CLAUDE_CONFIG_DIR>/settings.json`, or env `CLAUDE_CODE_DISABLE_AUTO_MEMORY` is one of
"1"/"true"/"yes") loads the project's MEMORY.md, cut at the first 200 lines (and
`NATIVE_AUTO_MEMORY_CAP` chars), for whatever scope a session starts in. Measured on
Claude Code 2.1.322:
  - `<config>/settings.local.json` is NOT a user-level settings source; the home folder's
    `~/.claude/settings.json` and `settings.local.json` are the PROJECT settings of `~`.
    Precedence: project local > project shared > user.
  - The native store is picked from the git repo root (a repo subfolder or a worktree
    reads the main repo's store); outside a repo it is the launch folder.
  - Dedup is by PATH STRING after `~` expansion, not realpath. A scope that @imports its
    native MEMORY.md by the very same path loads it ONCE, in full, as the import. Only a
    different spelling of the same file (a symlinked config dir's `projects/`) loads it
    TWICE: the full import plus the native copy.
So with auto memory on a scope needs no @import of its own MEMORY.md, and users who turn
auto memory off must @import each scope's MEMORY.md themselves.

This script is the single source of truth for:
  - what the boot set for a given scope root actually is (import resolution)
  - the per-file and total char budgets
  - whether a scope's native auto memory store really double-loads with its @import

Other scripts (`memory_hygiene_canary.py`, `memory_index_lint.py`, a pre-commit hook)
call into this module rather than re-deriving any of the above.

Scopes and budgets come from the config (see notes_config.py):
  - the home directory is always a scope ("~"), whose store is paths.global_store
  - every [[scopes]] entry adds its root, with its own store
  - budgets.* sets the per-file ceilings: the global CLAUDE.md and each scope's
    CLAUDE.md (claude_md_bytes), the global MEMORY.md (global_index_bytes), each scope's
    MEMORY.md (scope_index_bytes), and every store's RESUME.md (resume_bytes)
Nothing here is scope-specific beyond that list.

CLI:
  boot_budget.py report                 -- table per scope: file, chars, budget, flag
  boot_budget.py check                  -- exit 1 + one line per violation, silent+exit 0 clean
  boot_budget.py check-file <path> [--as <real-path>]
                                         -- exit 0 (ok/no budget) or 1 (over, message on stdout)
  boot_budget.py --selftest             -- hermetic selftest, never touches real files
  boot_budget.py --agent codex report|check
                                         -- the Codex boot load per scope (also the default
                                            when SESSION_NOTES_AGENT=codex / agent.kind = codex)

Codex mode measures what a Codex session loads at start, per configured scope:
  - the AGENTS.md chain (global, then the project files from the git root down to the scope
    root) against `project_doc_max_bytes` from <codex_home>/config.toml (32 KiB default).
    That cap counts BYTES. Codex stops adding project files at the cap: the file that
    crosses it is truncated, later ones are dropped. The path-level readers are the canary's
    (imported in `_canary()`); the TOML reader under them is bin/codex_config.py.
  - what hooks/codex_session_start.py prints, against `agent.codex_boot_bytes`. That cap is
    compared with `len(text)`, i.e. CHARS (the hook's pointer line says "bytes" and counts
    bytes, but the packing test counts chars). The packing is the hook's own `plan_context`.
`check` exits 1 with one FILE/SCOPE line per dropped or truncated file or scope over a cap.
`codex_boot_report()` is the importable form: per scope, `entries` is a list of
(file, bytes, "loaded"|"dropped"|"truncated", reason).

Character counting: `len()` of the file decoded as UTF-8 (errors="replace") -- the same
method used to measure the budget values, so a budget and a live count are always
comparable apples-to-apples. (The config keys say "bytes"; for ASCII text the two are
equal, and a char count is what Claude Code's own warning measures.)
"""

import argparse
import contextlib
import errno
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path

BIN = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, BIN)
import notes_config  # noqa: E402

# Run as a script this file is `__main__`; the canary and others `import boot_budget` and would get
# a SECOND copy, with its own blind-read record, so BLIND findings vanish. One module, one record.
if __name__ == "__main__":
    sys.modules.setdefault("boot_budget", sys.modules["__main__"])

# --- Test-overridable "constants" --------------------------------------------
# These are read via helper functions (never inlined as frozen constants) so --selftest
# can monkeypatch them to point at a temp tree without touching anything real.
HOME = os.path.expanduser("~")
CONFIG_DIR_OVERRIDE = None  # set by --selftest; normally None (use env/config default)

# Overrides layered on top of the config. SCOPES = None means "from config"; a list of
# roots replaces the config's scope list outright. BUDGETS holds extra or overriding
# per-file entries ({path: chars}) merged OVER the config-derived table, so a caller can
# budget one more file (or tighten one) without a config edit.
SCOPES = None
BUDGETS = {}
DISCOVERY_ROOTS = None  # None = budgets.sweep_roots from config

# --- Defaults for keys the config may not carry --------------------------------
# Ceilings, NOT reservations: a file under budget does not "earn" headroom for another
# file, and the scope/TOTAL_LIMIT check is independent of any single file being in
# budget. A file with no budget has no per-file ceiling but still counts toward the
# total.
DEFAULT_BUDGETS = {
    "global_index_bytes": 45_000,
    "scope_index_bytes": 30_000,
    "resume_bytes": 12_000,
    "claude_md_bytes": 20_000,
}

# CLAUDE.md files OUTSIDE the scope list (a repo a session happens to work in) are swept
# too, so a folder nobody registered still gets a ceiling. This exists because an
# empty-string str.replace() in an ad-hoc edit once inflated an unregistered folder's
# CLAUDE.md from 4KB to 1.8MB and nothing noticed. 40K sits well above normal growth
# for a real CLAUDE.md, so it catches corruption without firing on everyday edits.
DEFAULT_SWEEP_ROOTS = ["~/Projects"]
DISCOVERY_MAX_DEPTH = 3
UNLISTED_CLAUDE_MD_BUDGET = 40_000
_DISCOVERY_SKIP = {"node_modules", "__pycache__", "venv"}

TOTAL_LIMIT = 150_000
WARN_AT = 145_000

# Claude Code reports native auto memory's own cap as ~24.4KB; a file loaded natively
# never contributes more than this, even when its real @import'd size is larger.
# 24.4 KiB = 24,986 bytes.
NATIVE_AUTO_MEMORY_CAP = 24_986
NATIVE_AUTO_MEMORY_LINES = 200  # native auto memory also stops at the first 200 lines


def native_split(text):
    """THE way native auto memory's load is counted: one string, lines split on "\n" only (a CRLF
    file counts like an LF one, and nothing else splits a line). Returns
    (total_chars, loaded_chars, total_lines, full_lines, partial): the first NATIVE_AUTO_MEMORY_LINES
    lines, cut at NATIVE_AUTO_MEMORY_CAP chars; `full_lines` of them load whole, and `partial` is
    True when the char cap ends inside the next line."""
    rows = text.split("\n")
    if rows and rows[-1] == "":
        rows.pop()
    total_lines = len(rows)
    head = "".join(r + "\n" for r in rows[:NATIVE_AUTO_MEMORY_LINES])
    if len(text) < len(head):  # the last line has no newline
        head = head[:-1]
    loaded = head[:NATIVE_AUTO_MEMORY_CAP]
    full = loaded.count("\n")
    partial = bool(loaded) and not loaded.endswith("\n") and len(loaded) < len(head)
    return len(text), len(loaded), total_lines, full, partial


def native_load_chars(path):
    """Chars of `path` that native auto memory actually loads: the first 200 lines, at most
    NATIVE_AUTO_MEMORY_CAP chars (docs: "first 200 lines ... or the first 25KB, whichever comes
    first")."""
    try:
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return 0
    return native_split(text)[1]

# A line whose first non-whitespace char is "@" is a Claude Code import.
_IMPORT_RE = re.compile(r"^[ \t]*@(\S.*)$")
# An import mid-sentence ("See @~/notes.md for details"): "@" after whitespace, so an
# email address never matches. Trailing sentence punctuation is not part
# of the path.
_INLINE_IMPORT_RE = re.compile(r"(?<=\s)@(\S+)")

# A fenced code block delimiter (``` or ~~~, 3+ chars, optional leading whitespace and
# a language tag after). An @-line INSIDE a fence is markdown showing example syntax,
# not a real import -- resolve_imports() must not follow it.
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")


# --- Config (loaded lazily, cached; reload_config() drops the cache) ------------------
_CFG = None


def _cfg():
    global _CFG
    if _CFG is None:
        _CFG = notes_config.load()
    return _CFG


def reload_config():
    """Forget the cached config so the next lookup re-reads it (selftests use this).
    Also forgets the blind reads recorded so far."""
    global _CFG
    _CFG = None
    blind_reset()


# Every line a `check` mode prints as a finding starts with one of these; nightly_check imports the
# tuple (plus its own "HOOK ") to tell a finding from a crash. "WARN " and "NOTE " lines are NOT
# findings. A new finding line needs its prefix here (the selftest guard checks the known ones).
FINDING_PREFIXES = ("FILE ", "SCOPE ", "BLIND ", "SHARED STORE ", "GLOBAL STORE", "RESUME NOT LOADED ",
                    "MEMORY NOT LOADED ", "NATIVE CUT ", "DOUBLE LOAD ", "OLD STORE NAME ", "CODEX HOOKS")


# --- Blind reads: present but unreadable is loud, never a silent skip ------------------
# Under macOS launchd the privacy layer (TCC) lets stat succeed on a file under
# ~/Documents while open() raises PermissionError. A read that fails that way (or a
# settings file that is malformed JSON) must not be treated as "the file says nothing":
# every verdict that depended on it is blind. Read sites record (path, scope) -> reason
# here; `check` prints one BLIND line each and the canary refuses to judge from them.
# A file that is simply absent (FileNotFoundError / NotADirectoryError) stays silent.
_ABSENT = (FileNotFoundError, NotADirectoryError)
# A path the OS cannot even look up (an over-long or malformed "@token") names nothing.
_NOT_A_PATH = (errno.ENAMETOOLONG, errno.EINVAL)
_BLIND = {}
_PRIVACY = set()  # the _BLIND keys whose read was blocked by macOS privacy protection (below)

# macOS privacy protection (TCC) blocks a process without Full Disk Access from reading files
# under these folders: stat works, open() raises EPERM ("Operation not permitted"). That is not a
# memory problem and no memory edit fixes it, so it is reported as one NOTE per scope instead of a
# finding. EACCES (a chmod problem), EPERM anywhere else, a malformed file and any other platform
# stay ordinary BLIND findings. PLATFORM and HOME are module-level so selftests can patch them.
PLATFORM = sys.platform
PRIVACY_FOLDERS = ("Documents", "Desktop", "Downloads")


def privacy_folder(path, exc=None):
    """The protected folder ("~/Documents") `path` lies under when a read of it failing with `exc`
    is a macOS privacy block, else None. Needs darwin, an OSError with errno EPERM (when `exc` is
    given), and a path under $HOME/Documents, Desktop or Downloads. Looks at the spelling only;
    nothing is read."""
    if PLATFORM != "darwin":
        return None
    if exc is not None and not (isinstance(exc, OSError) and exc.errno == errno.EPERM):
        return None
    ap = os.path.normpath(os.path.abspath(_tilde(str(path))))
    home = os.path.normpath(os.path.abspath(HOME))
    for name in PRIVACY_FOLDERS:
        base = os.path.join(home, name)
        if ap == base or ap.startswith(base + os.sep):
            return "~/" + name
    return None


def privacy_blocked(path, exc):
    """True when this failed read is a macOS privacy (TCC) block. The one classifier."""
    return privacy_folder(path, exc) is not None


def blind_reset():
    _BLIND.clear()
    _PRIVACY.clear()


def blind_reads():
    """[(path, scope, reason)] recorded since the last reset, in first-seen order."""
    return [(p, sc, r) for (p, sc), r in _BLIND.items()]


def record_blind(path, exc, scope):
    """Note that `path` exists but could not be read; `scope` is the scope root the
    verdict is blind for, or "user settings" / "global"."""
    if isinstance(exc, OSError) and exc.strerror:
        reason = "%s: %s" % (type(exc).__name__, exc.strerror)
    else:
        reason = "%s: %s" % (type(exc).__name__, exc)
    key = (str(path), blind_scope(scope))
    if key not in _BLIND and privacy_blocked(path, exc):
        _PRIVACY.add(key)
    _BLIND.setdefault(key, reason)


def privacy_blind_scope(scope):
    """True when a read for `scope` was blocked by macOS privacy protection: every verdict that
    comes from reading that scope's files is withheld (the check cannot see them)."""
    label = blind_scope(scope)
    return any(sc == label for _, sc in _PRIVACY)


def blind_scope(scope):
    """The one label a blind read is recorded under, however the caller spelled the scope
    root (~, trailing slash). record_blind and every reader that filters blind_reads() by
    scope call this, so the two sides cannot disagree."""
    if scope in ("global", "user settings"):
        return scope
    return os.path.normpath(_tilde(scope))


def read_bytes_or_blind(path, scope):
    """The file's bytes, or None when it is absent (silent) or unreadable (recorded)."""
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except _ABSENT:
        return None
    except OSError as exc:
        if exc.errno not in _NOT_A_PATH:
            record_blind(path, exc, scope)
        return None


def read_text_or_blind(path, scope):
    data = read_bytes_or_blind(path, scope)
    return None if data is None else data.decode("utf-8", errors="replace")


def blind_lines():
    """The `check` report lines for every recorded blind read that is NOT a macOS privacy block
    (those are privacy_note_lines')."""
    return ["BLIND %s: cannot read (%s); the check is blind for scope %s"
            % (_display(p), r, _display(sc) if os.path.isabs(sc) else sc)
            for (p, sc), r in _BLIND.items() if (p, sc) not in _PRIVACY]


def privacy_blind_reads():
    """[(path, scope, reason)] for the recorded reads macOS privacy protection blocked."""
    return [(p, sc, r) for (p, sc), r in _BLIND.items() if (p, sc) in _PRIVACY]


def privacy_note_lines():
    """ONE `NOTE ` line per scope with privacy-blocked reads. A note never changes an exit code:
    the scope is simply not checked until the interpreter may read the folder."""
    by_scope = {}
    for p, sc, _r in privacy_blind_reads():
        by_scope.setdefault(sc, []).append(p)
    out = []
    for sc, paths in by_scope.items():
        folders = []
        for p in paths:
            f = privacy_folder(p)
            if f and f not in folders:
                folders.append(f)
        where = ", ".join(folders)
        label = _display(sc) if os.path.isabs(sc) else sc
        what = "the scope" if os.path.isabs(sc) and privacy_folder(sc) else "these files"
        out.append("NOTE %s: not checked: macOS privacy protection blocks %s from reading %s (%d file%s). "
                   "To check it, give that interpreter Full Disk Access (System Settings > Privacy & Security), "
                   "or move %s out of %s."
                   % (label, sys.executable, where, len(paths), "" if len(paths) == 1 else "s", what, where))
    return out


def _budget_setting(key):
    return _cfg().get("budgets", {}).get(key, DEFAULT_BUDGETS[key])


def unlisted_budget():
    return _cfg().get("budgets", {}).get("unlisted_claude_md_bytes", UNLISTED_CLAUDE_MD_BUDGET)


def discovery_roots():
    if DISCOVERY_ROOTS is not None:
        return list(DISCOVERY_ROOTS)
    return list(_cfg().get("budgets", {}).get("sweep_roots", DEFAULT_SWEEP_ROOTS))


def scope_roots():
    """Every scope root to check: "~" (the global scope) plus each configured scope."""
    if SCOPES is not None:
        return list(SCOPES)
    return ["~"] + [s["root"] for s in _cfg().get("scopes", [])]


def global_store():
    return _cfg()["paths"]["global_store"]


def budget_table(cfg=None):
    """{absolute path: char budget} for every budgeted boot file, BUDGETS merged last."""
    cfg = cfg or _cfg()
    budgets = cfg["budgets"]
    claude_md = budgets["claude_md_bytes"]
    resume = budgets["resume_bytes"]
    table = {os.path.join(_config_dir(cfg), "CLAUDE.md"): claude_md}
    gs = cfg["paths"]["global_store"]
    table[os.path.join(gs, "MEMORY.md")] = budgets["global_index_bytes"]
    table[os.path.join(gs, "RESUME.md")] = resume
    for s in cfg["scopes"]:
        table[os.path.join(s["root"], "CLAUDE.md")] = claude_md
        table[os.path.join(s["store"], "MEMORY.md")] = budgets["scope_index_bytes"]
        table[os.path.join(s["store"], "RESUME.md")] = resume
    # Per-file [[budget_file]] entries win over the per-kind defaults above.
    for b in cfg["budget_file"]:
        table[b["path"]] = b["bytes"]
    table.update(BUDGETS)
    return table


# --- "~" expansion using module HOME (NOT os.path.expanduser, which reads the real
#      $HOME env and is not test-overridable) ----------------------------------------
def _tilde(path):
    path = str(path)
    if path == "~":
        return HOME
    if path.startswith("~/"):
        return os.path.join(HOME, path[2:])
    return path


def _config_dir(cfg=None):
    """Claude Code's config dir: the selftest override, else $CLAUDE_CONFIG_DIR (what
    Claude Code itself honors), else paths.claude_home from the config."""
    if CONFIG_DIR_OVERRIDE:
        return CONFIG_DIR_OVERRIDE
    return os.environ.get("CLAUDE_CONFIG_DIR") or (cfg or _cfg())["paths"]["claude_home"]


def _display(path):
    """Render an absolute path back in '~'-relative form for the report, else as-is."""
    ap = os.path.abspath(path)
    home = os.path.abspath(HOME)
    if ap == home:
        return "~"
    if ap.startswith(home + os.sep):
        return "~" + ap[len(home):]
    return path


def char_count(path, scope="global"):
    """Chars in the file; 0 when absent (silent) or unreadable (recorded as blind for `scope`)."""
    text = read_text_or_blind(path, scope)
    return 0 if text is None else len(text)


# --- Import resolution ---------------------------------------------------------------
def resolve_imports(path, visited=None, order=None, scope="global"):
    """Recursively resolve @imports starting at `path`. Dedupe by realpath.

    `visited` / `order` are shared across a whole scope's chain resolution so the same
    file reached via two different CLAUDE.md files in the chain is only counted once.
    Returns `order` (list of the original path strings, in first-visit order).
    A file that exists but cannot be read is recorded as a blind read for `scope`.
    """
    if visited is None:
        visited = set()
    if order is None:
        order = []
    rp = os.path.realpath(path)
    if rp in visited:
        return order
    visited.add(rp)
    try:
        st = os.stat(path)
    except _ABSENT:
        return order
    except OSError as exc:
        if exc.errno not in _NOT_A_PATH:
            record_blind(path, exc, scope)
        return order
    if not stat.S_ISREG(st.st_mode):
        return order
    order.append(path)
    text = read_text_or_blind(path, scope)
    if text is None:
        return order
    base_dir = os.path.dirname(os.path.abspath(path))
    in_fence = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _IMPORT_RE.match(line)
        if m:
            raws = [m.group(1).strip()]  # line-leading: the rest of the line is the path
        else:
            raws = [r.rstrip(".,;:!?)]}'\"") for r in _INLINE_IMPORT_RE.findall(line)]
        for raw in raws:
            if not raw:
                continue
            expanded = _tilde(raw)
            if not os.path.isabs(expanded):
                expanded = os.path.join(base_dir, expanded)
            expanded = os.path.normpath(expanded)
            resolve_imports(expanded, visited, order, scope)
    return order


def boot_files_for_scope(root):
    """The boot set for a scope root: the global <CLAUDE_CONFIG_DIR>/CLAUDE.md + the
    scope's own CLAUDE.md + CLAUDE.md files of parent dirs strictly between ~ and the
    scope root, each recursively @import-resolved and deduped by realpath across the
    whole chain.

    Claude Code auto-loads BOTH <dir>/CLAUDE.md and <dir>/.claude/CLAUDE.md at every
    level of the chain, so each level below HOME contributes its .claude/CLAUDE.md right
    after its own CLAUDE.md, in that load order. This is how a project can keep its
    CLAUDE.md gitignored (a .claude/CLAUDE.md that @imports its memory store) without
    losing boot-budget coverage. The HOME level is the exception: its
    ".claude/CLAUDE.md" IS the global file already first in `chain`, so it is never
    appended a second time (resolve_imports' shared `visited` set would dedupe it by
    realpath anyway, but not adding it is the clearer fix).

    The global file is read from _config_dir(), NOT a hardcoded ~/.claude -- under a
    second CLAUDE_CONFIG_DIR (e.g. a separate login's config dir) that's the file Claude
    Code actually boots from, even when it's a symlink back to the same canonical content (realpath
    dedup in budget_for()/scope_report() still matches it correctly either way). A
    scope's OWN CLAUDE.md is always a real project file under HOME, independent of
    config dir, so only the global lookup changes.
    """
    root = os.path.normpath(_tilde(root))
    home = os.path.normpath(HOME)
    global_claude = os.path.join(_config_dir(), "CLAUDE.md")
    # ~/CLAUDE.md loads in every session started under HOME, so it is budgeted for every
    # scope (deduped by realpath if the config dir is HOME/.claude and it is the same file).
    chain = [global_claude, os.path.join(home, "CLAUDE.md")]

    if os.path.abspath(root) != os.path.abspath(home):
        rel = os.path.relpath(root, home)
        if rel.startswith(".."):
            # Scope root isn't under HOME at all (unusual for a configured scope, but
            # don't silently drop it): just add its own CLAUDE.md + .claude/CLAUDE.md.
            chain.append(os.path.join(root, "CLAUDE.md"))
            chain.append(os.path.join(root, ".claude", "CLAUDE.md"))
        else:
            parts = [] if rel in ("", ".") else rel.split(os.sep)
            cur = home
            for part in parts:
                cur = os.path.join(cur, part)
                chain.append(os.path.join(cur, "CLAUDE.md"))
                chain.append(os.path.join(cur, ".claude", "CLAUDE.md"))

    visited = set()
    order = []
    for f in chain:
        resolve_imports(f, visited, order, root)
    return order


def scope_slug(root):
    """Claude Code's projects/ folder name for a scope root (a Claude folder)."""
    return notes_config.claude_project_dir(os.path.abspath(_tilde(root)))


def shared_scope_for(root):
    """The configured scope at `root` that opted into a shared store (`shared_store = true`),
    else None."""
    rp = os.path.realpath(os.path.abspath(_tilde(root)))
    for s in _cfg().get("scopes", []):
        if s.get("shared_store") and os.path.realpath(os.path.abspath(_tilde(s["root"]))) == rp:
            return s
    return None


def _repo_root(root):
    """The git repo root that native auto memory keys its store on, for a folder inside a
    repo or a linked worktree (a worktree resolves to the MAIN repo). Walks up for `.git`;
    a `.git` file is followed through its `gitdir:` and that dir's `commondir`. Never
    spawns git. None when there is no repo or anything is unreadable."""
    cur = os.path.abspath(_tilde(root))
    while True:
        dot = os.path.join(cur, ".git")
        try:
            if os.path.isdir(dot):
                return cur
            if os.path.isfile(dot):
                with open(dot, encoding="utf-8", errors="replace") as fh:
                    first = fh.readline().strip()
                if not first.startswith("gitdir:"):
                    return None
                gitdir = os.path.normpath(os.path.join(cur, first[len("gitdir:"):].strip()))
                with open(os.path.join(gitdir, "commondir"), encoding="utf-8", errors="replace") as fh:
                    common = os.path.normpath(os.path.join(gitdir, fh.readline().strip()))
                if os.path.basename(common) != ".git":
                    return None
                return os.path.dirname(common)
        except OSError:
            return None
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def native_memory_path(root):
    """Where Claude Code's native auto memory reads MEMORY.md for sessions started at `root`.
    An `autoMemoryDirectory` setting decides first; else a scope that opted into a shared
    store reads the shared store (shared_store_findings() checks the setting is there);
    else <config>/projects/<slug>/memory, where the slug names the git repo root when `root`
    is inside a repo or worktree, else the launch folder."""
    custom = _auto_memory_directory(root)
    if custom:
        return os.path.join(custom, "MEMORY.md")
    shared = shared_scope_for(root)
    if shared:
        return os.path.join(shared["store"], "MEMORY.md")
    base = _repo_root(root) or root
    return os.path.join(_config_dir(), "projects", scope_slug(base), "memory", "MEMORY.md")


def unmigrated_findings():
    """One finding per shared-store scope that is unmigrated (the old per-agent stores hold
    content and the shared store has no completed migration): its writes are refused until
    `shared_store.py migrate` runs. Agent-independent, so both check modes report it."""
    import shared_store
    out = []
    for s in _cfg().get("scopes", []):
        if s.get("shared_store") and shared_store.scope_state(_cfg(), s) == "unmigrated":
            out.append(f"SHARED STORE {s['name']}: unmigrated: the old per-agent stores hold content and the "
                       f"shared store has no completed migration, so writes to it are refused. "
                       f"{shared_store.remedy_text(s['name'], _cfg(), s, include_existing=shared_store.has_content(s['store']))}")
    return out


def _memory_files(folder):
    """Names of the regular, non-hidden files directly in `folder` (empty when it is absent)."""
    try:
        return sorted(n for n in os.listdir(folder)
                      if not n.startswith(".") and os.path.isfile(os.path.join(folder, n)))
    except OSError:
        return []


def old_name_claude_store_findings(cfg=None):
    """One finding per configured scope whose Claude store sits under the OLD folder name
    (notes_config.encode_project_dir, '/' and '.' only) while Claude Code names it by
    claude_project_dir, and the old folder's memory/ holds any file (MEMORY.md, RESUME.md, topic
    files): native auto memory reads the new folder, so the old files are never loaded. A scope
    with `shared_store = true` gets its own wording: migration reads the new-name folder, so it
    will not pick the old files up either. Silent when the two names agree (the common case) and
    for a scope with a custom Claude `store`. Mode-independent: it keys on the Claude default
    store, never on the current agent's store. Nothing is moved."""
    cfg = cfg or _cfg()
    home = cfg["paths"]["claude_home"]
    out = []
    for s in cfg.get("scopes", []):
        if s.get("custom_claude_store"):
            continue  # the user named the folder
        new = notes_config.store_for({"root": s["root"]}, "claude", cfg)
        old = os.path.join(home, "projects", notes_config.encode_project_dir(s["root"]), "memory")
        if os.path.abspath(old) == os.path.abspath(new):
            continue
        if s.get("shared_store"):
            import shared_store
            if shared_store._read_migration_manifest(s["store"]) is not None:
                continue  # already migrated: the files are in the shared store, nothing to move
        manifest = s.get("manifest") or ""
        kept = ""
        if manifest and os.path.realpath(os.path.dirname(manifest)) == os.path.realpath(old):
            kept = os.path.basename(manifest)  # the config's `manifest` key points at it: not a file to move
        files = [f for f in _memory_files(old) if f != kept]
        if not files:
            continue
        shown = ", ".join(files[:3]) + (f" (+{len(files) - 3} more)" if len(files) > 3 else "")
        verb = "is" if len(files) == 1 else "are"
        leave = (f" Leave {kept} where it is, or update the scope's `manifest` key in the config if you move it."
                 if kept else "")
        if s.get("shared_store"):
            out.append(f"OLD STORE NAME {s['name']}: the old-name Claude store {_display(old)} holds {shown}, but "
                       f"migration to the shared store reads {_display(new)} and will not pick those files up. "
                       f"Move them from {_display(old)} to {_display(new)} before migrating.{leave}")
        else:
            out.append(f"OLD STORE NAME {s['name']}: Claude Code reads auto memory from {_display(new)}, but "
                       f"{shown} {verb} in {_display(old)}. Move the files from {_display(old)} to {_display(new)}.{leave}")
    out.extend(_old_name_global_finding(cfg))
    return out


def _old_name_global_finding(cfg):
    """The same finding for the default global Claude store (the home folder). Silent for a custom
    [paths] global_store (claude_global_store then differs from the default), a shared global
    store, equal names, or an old folder with no files."""
    if notes_config.global_shared(cfg):
        return []
    home = cfg["paths"]["claude_home"]
    new = os.path.join(home, "projects", notes_config.claude_project_dir("~"), "memory")
    old = os.path.join(home, "projects", notes_config.encode_project_dir("~"), "memory")
    if os.path.abspath(str(cfg["paths"].get("claude_global_store", new))) != os.path.abspath(new):
        return []
    if os.path.abspath(old) == os.path.abspath(new) or not _memory_files(old):
        return []
    return [f"OLD STORE NAME global: Claude Code reads the home folder's auto memory from {_display(new)}, but "
            f"the files are in {_display(old)}. Move the files from {_display(old)} to {_display(new)}, then "
            f"rerun `rules_block.py global-import` so the global import block points at the new folder."]


LATE_LIST_MAX = 5


def late_write_findings():
    """One finding per shared store (an opted-in scope, or the shared global store) whose old
    per-agent stores hold a file NEWER than the store's completed-migration record: a session
    wrote there after the switch (one alive across it, native auto memory with the settings line
    missing, a session started from ~ or a nested folder), where no agent boots from, so the
    memory is saved and never read or merged. Agent-independent: both check modes report it."""
    import shared_store
    cfg = _cfg()
    targets = [("SHARED STORE %s" % s["name"], s, s["name"]) for s in cfg.get("scopes", [])
               if s.get("shared_store")]
    if notes_config.global_shared(cfg):
        targets.append(("GLOBAL STORE", shared_store.global_scope(cfg), "global"))
    out = []
    for label, scope, name in targets:
        record, late, errors = shared_store.late_writes(cfg, scope)
        for e in errors:
            out.append(f"{label}: cannot read an old per-agent store, so late writes there cannot be checked: {e}")
        if not late:
            continue
        shown = ", ".join(_display(p) for p in late[:LATE_LIST_MAX])
        more = f" (+{len(late) - LATE_LIST_MAX} more)" if len(late) > LATE_LIST_MAX else ""
        out.append(f"{label}: {len(late)} .md file(s) in an old per-agent store are newer than the migration "
                   f"record in {_display(scope['store'])}, so they were written where no agent boots from: "
                   f"{shown}{more}. Fold them in: {shared_store.fold_late_command(name)} (copies a file the "
                   f"shared store lacks; for one that differs it prints a diff, never overwrites, and you merge by "
                   f"hand then re-run with --done FILE; each folded original moves to <old store>/.folded/).")
    return out


# Where a hard-coded store path lives: the agent homes' and the scope roots' tool and skill folders
# (one level of nesting under a root too, for a checkout kept inside its scope folder), plus every
# opted-in scope's boot set (its @imported RESUME.md and MEMORY.md included: a session follows those
# too, which is how a stale prose pointer sends it to the old store). Memory notes outside the boot
# set are not scanned: a note nobody boots that MENTIONS an old path is history.
OLD_PATH_HOME_DIRS = ("bin", "skills", "hooks", "commands", "agents")
OLD_PATH_ROOT_GLOBS = ("bin", os.path.join(".claude", "skills"), os.path.join(".claude", "commands"),
                       os.path.join("*", "bin"), os.path.join("*", ".claude", "skills"))
OLD_PATH_SKIP_DIRS = {".git", ".folded", ".backups", "__pycache__", "node_modules", "state"}
OLD_PATH_MAX_BYTES = 2_000_000


def _old_store_needles(cfg):
    """{needle regex: (label, old store, shared store)} for each MIGRATED shared store (a
    completed-migration record exists). The needle is the old store path's last three components
    (`projects/<slug>/memory` for Claude), so any spelling that keeps them matches (absolute, `~/`,
    `$HOME/` when those three sit below home). It must end at a path boundary: a Codex store ends in
    the bare slug, and a sibling scope's slug can extend it (`app` / `app-infra`). A path built from
    separate segments (os.path.join("projects", slug, "memory")) is not matched."""
    import shared_store
    targets = [("SHARED STORE %s" % s["name"], s) for s in cfg.get("scopes", []) if s.get("shared_store")]
    if notes_config.global_shared(cfg):
        targets.append(("GLOBAL STORE", shared_store.global_scope(cfg)))
    out = {}
    for label, scope in targets:
        if shared_store._read_migration_manifest(scope["store"]) is None:
            continue
        for old in shared_store.legacy_stores(cfg, scope).values():
            parts = os.path.normpath(old).split(os.sep)
            if len(parts) >= 3:
                # not followed by a slug character, or by a dot that starts a suffix (`.bak`): a
                # sentence-final full stop still matches (slugs never contain dots)
                needle = re.compile(re.escape("/".join(parts[-3:])) + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")
                out[needle] = (label, old, scope["store"])
    return out


def _old_path_scan_files(cfg, include_boot):
    import glob
    dirs = []
    for home in (cfg["paths"].get("claude_home"), cfg.get("agent", {}).get("codex_home")):
        if home:
            dirs += [os.path.join(_tilde(home), d) for d in OLD_PATH_HOME_DIRS]
    for s in cfg.get("scopes", []):
        for pat in OLD_PATH_ROOT_GLOBS:
            dirs += glob.glob(os.path.join(glob.escape(_tilde(s["root"])), pat))
    files = []
    for d in dirs:
        for dp, dn, fn in os.walk(d):
            dn[:] = [x for x in dn if x not in OLD_PATH_SKIP_DIRS]
            files += [os.path.join(dp, x) for x in fn]
    if include_boot:
        for s in cfg.get("scopes", []):
            if s.get("shared_store"):
                files += boot_files_for_scope(s["root"])
    seen, out = set(), []
    for f in files:
        real = os.path.realpath(f)
        if real not in seen and os.path.isfile(real):
            seen.add(real)
            out.append(f)
    return sorted(out)


def old_store_path_findings(include_boot=True):
    """One finding per migrated store whose OLD per-agent path is still named by a tool, skill, hook
    or boot file: the next session or job that follows it reads a frozen snapshot or writes where no
    agent boots from (late_write_findings catches the write after the fact; this catches the pointer
    before it fires). Silent when clean. Binary and unreadable files are skipped."""
    cfg = _cfg()
    needles = _old_store_needles(cfg)
    if not needles:
        return []
    hits = {}
    for f in _old_path_scan_files(cfg, include_boot):
        try:
            if os.path.getsize(f) > OLD_PATH_MAX_BYTES:
                continue
            with open(f, encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            for needle, (label, old, shared) in needles.items():
                if needle.search(line):
                    hits.setdefault((label, old, shared), []).append("%s:%d" % (_display(f), n))
    out = []
    for (label, old, shared), where in sorted(hits.items()):
        shown = ", ".join(where[:LATE_LIST_MAX])
        more = f" (+{len(where) - LATE_LIST_MAX} more)" if len(where) > LATE_LIST_MAX else ""
        out.append(f"{label}: {len(where)} line(s) in tools, skills or boot files still name the old store "
                   f"{_display(old)}: {shown}{more}. Point them at {_display(shared)}; a frozen copy is read or "
                   f"a write lands where no agent boots from.")
    return out


def shared_store_findings():
    """One finding per shared-store scope whose Claude settings do not point native auto memory
    at the shared store: until `autoMemoryDirectory` is set in the scope's
    .claude/settings.local.json (the only project file Claude Code honors it from), Claude
    keeps reading and writing the old per-harness store. [] when clean or no scope opted in."""
    out = []
    for s in _cfg().get("scopes", []):
        if not s.get("shared_store"):
            continue
        p = os.path.join(_tilde(s["root"]), ".claude", "settings.local.json")
        data = _read_settings(p, s["root"])
        boot = [os.path.realpath(f) for f in boot_files_for_scope(s["root"])]
        if privacy_blind_scope(s["root"]):
            continue  # settings or CLAUDE.md could not be read (macOS privacy): no verdict from them
        val = data.get("autoMemoryDirectory") if data else None
        want = os.path.realpath(s["store"])
        if not isinstance(val, str) or os.path.realpath(os.path.expanduser(val)) != want:
            out.append(f"SHARED STORE {s['name']}: {_display(p)} does not set autoMemoryDirectory to "
                       f"{_display(s['store'])} (got {val!r}); Claude would keep using the old store. "
                       f"Run: shared_store.py settings-line --scope {s['name']}")
        # Claude's boot set (CLAUDE.md @imports) must reach the shared RESUME.md and nothing under
        # an old per-harness store, or Claude boots stale files while /reflect writes the new one.
        import shared_store
        shared_resume = os.path.join(s["store"], "RESUME.md")
        if os.path.isfile(shared_resume) and os.path.realpath(shared_resume) not in boot:
            out.append(f"SHARED STORE {s['name']}: Claude's boot set does not import {_display(shared_resume)}. "
                       f"Add `@{_display(shared_resume)}` to the scope's CLAUDE.md "
                       f"(shared_store.py settings-line --scope {s['name']} prints it)")
        for old in shared_store.legacy_stores(_cfg(), s).values():
            stale = [f for f in boot if notes_config._under(f, old)]
            for f in stale:
                out.append(f"SHARED STORE {s['name']}: Claude's boot set still imports {_display(f)} from the "
                           f"old store; replace it with the shared store's file (settings-line prints the line)")
    return out


def _scope_claude_md(root):
    return _display(os.path.join(_tilde(root), "CLAUDE.md"))


def scope_resume_findings():
    """One finding per configured (non-shared) Claude scope whose store holds a non-empty RESUME.md
    that the scope's boot set does not import. Native auto memory reads MEMORY.md only, so a
    RESUME.md loads only through an @import. Shared scopes have their own finding
    (shared_store_findings). Names the exact line to add. Nothing is written."""
    out = []
    for s in _cfg().get("scopes", []):
        if s.get("shared_store") or not os.path.isdir(_tilde(s["root"])):
            continue
        resume = os.path.join(s["store"], "RESUME.md")
        text = read_text_or_blind(resume, s["root"]) if os.path.isfile(resume) else None
        if not text or not text.strip():
            continue
        boot = {os.path.realpath(f) for f in boot_files_for_scope(s["root"])}
        if privacy_blind_scope(s["root"]):
            continue  # the scope's CLAUDE.md could not be read, so its @imports are unknown
        if os.path.realpath(resume) in boot:
            continue
        out.append(f"RESUME NOT LOADED {s['name']}: {_display(resume)} is never loaded (native auto memory reads "
                   f"MEMORY.md only, and no CLAUDE.md in the scope's boot set imports it). Add the line "
                   f"`@{_display(resume)}` to {_scope_claude_md(s['root'])}.")
    return out


def native_cut_findings():
    """One finding per MEMORY.md that native auto memory loads (not @imported) and cuts: more than
    NATIVE_AUTO_MEMORY_LINES lines, or past NATIVE_AUTO_MEMORY_CAP chars. The default scope_index_bytes
    budget sits above the native cap, so the budget never notices. Silent when it all loads."""
    out = []
    seen = set()
    for rep in all_scope_reports():
        if privacy_blind_scope(rep["root"]):
            continue  # its CLAUDE.md @imports are unseen, so "loaded natively" cannot be told
        for e in rep["entries"]:
            if not e.get("native"):
                continue
            path = e["path"]
            rp = os.path.realpath(path)
            if rp in seen:
                continue
            seen.add(rp)
            text = read_text_or_blind(path, rep["root"])
            if text is None:
                continue
            total, loaded, nlines, full, partial = native_split(text)
            if loaded >= total:
                continue
            cut = f" (line {full + 1} is cut part way)" if partial else ""
            out.append(f"NATIVE CUT {_display(path)}: {full} of {nlines} lines load natively{cut} "
                       f"(Claude Code stops at {NATIVE_AUTO_MEMORY_LINES} lines or {NATIVE_AUTO_MEMORY_CAP:,} chars). "
                       f"Trim it, or @import it by the native path (`@{_display(path)}`), which loads it once, in full.")
    return out


def _memory_unreached_cause(root, native):
    """(why, fix) for a scope whose store is not where native auto memory reads: the actual cause,
    most specific first. The `@import` fix is always valid and is added by the caller."""
    if _auto_memory_directory(root):
        return ("an autoMemoryDirectory setting points it there",
                "point autoMemoryDirectory at the scope's store, or remove it")
    home = _cfg()["paths"]["claude_home"]
    # Compare where the two dirs' projects/ resolve: a second login whose projects/ is a symlink to
    # the first's reads the same native path, so its dir is not the cause.
    if os.path.realpath(os.path.join(_config_dir(), "projects")) != os.path.realpath(os.path.join(_tilde(home), "projects")):
        return (f"the config dir in use, {_display(_config_dir())}, is not paths.claude_home {_display(home)}",
                "set [paths] claude_home to that config dir")
    repo = _repo_root(root)
    if repo and os.path.realpath(repo) != os.path.realpath(os.path.abspath(_tilde(root))):
        return (f"the scope root is inside the git repo {_display(repo)}",
                "make the repo root the scope root")
    return ("Claude Code names the folder differently",
            "make the scope root the folder Claude Code names")


def scope_memory_unreached_findings():
    """One finding per configured scope (auto memory on, default non-shared Claude store) whose
    store has a MEMORY.md that nothing loads: it is not in the boot set and is not the file native
    auto memory reads for the scope root (the root is a subfolder of a git repo, so Claude Code
    names the repo root's folder). Names both paths. Nothing is moved."""
    out = []
    for s in _cfg().get("scopes", []):
        if s.get("shared_store") or s.get("custom_claude_store") or not os.path.isdir(_tilde(s["root"])):
            continue
        if not is_auto_memory_enabled(s["root"]):
            continue
        mem = os.path.join(s["store"], "MEMORY.md")
        if not os.path.isfile(mem):
            continue
        if os.path.realpath(mem) in {os.path.realpath(f) for f in boot_files_for_scope(s["root"])}:
            continue
        if privacy_blind_scope(s["root"]):
            continue  # the scope's CLAUDE.md could not be read, so its @imports are unknown
        native = native_memory_path(s["root"])
        if os.path.realpath(native) == os.path.realpath(mem):
            continue
        why, fix = _memory_unreached_cause(s["root"], native)
        out.append(f"MEMORY NOT LOADED {s['name']}: {_display(mem)} is not imported, and Claude Code's auto memory "
                   f"reads {_display(native)} for sessions started in {_display(_tilde(s['root']))} ({why}). @import it "
                   f"(`@{_display(mem)}` in {_scope_claude_md(s['root'])}), or {fix}.")
    return out


def global_common_findings():
    """Findings that hold for a shared global store whichever agent runs the check: the old
    stores have not been copied, and Codex's second
    SessionStart handler is not registered (Codex would load no global memory)."""
    cfg = _cfg()
    if not notes_config.global_shared(cfg):
        return []
    out = []
    store = cfg["paths"]["global_store"]
    import shared_store
    populated = shared_store.has_content(store)
    if not populated or shared_store.global_state(cfg) == "unmigrated":
        detail = ("does not record a copy of the old stores" if populated else "is missing or empty")
        out.append(f"GLOBAL STORE: the shared global store {_display(store)} {detail} while "
                   f"[global] shared is on. Run: python3 bin/shared_store.py enable-global "
                   f"(it copies the old stores and leaves the config alone)")
    advice = _codex_hooks().global_handler_advice(cfg["agent"]["codex_home"])
    if advice:
        out.append("GLOBAL STORE: " + advice)
    return out


def global_store_findings():
    """Findings for a SHARED global store ([global] shared): Claude's boot set (the global and ~
    CLAUDE.md chain) must import the shared MEMORY.md and RESUME.md and nothing under an old
    per-agent global store, or Claude boots stale files while /reflect writes the shared one.
    [] when the global store is not shared."""
    cfg = _cfg()
    if not notes_config.global_shared(cfg):
        return []
    out = global_common_findings()
    store = cfg["paths"]["global_store"]
    boot = [os.path.realpath(f) for f in boot_files_for_scope("~")]
    claude_md = os.path.join(_config_dir(), "CLAUDE.md")
    boot_unseen = privacy_blind_scope("~") or privacy_blind_scope("global")  # macOS privacy hid an import
    for name in ("MEMORY.md", "RESUME.md"):
        f = os.path.join(store, name)
        if boot_unseen:
            break
        if os.path.isfile(f) and os.path.realpath(f) not in boot:
            out.append(f"GLOBAL STORE: Claude's boot set does not import {_display(f)}. "
                       f"Run: rules_block.py global-import --file {_display(claude_md)}")
    old_home = os.path.join(cfg["paths"]["claude_global_store"], "MEMORY.md")
    # Claude reads the home store natively only at <config dir>/projects/<slug of ~>/memory, with
    # no autoMemoryDirectory: a custom paths.global_store, or a config dir that differs from
    # paths.claude_home, makes old_home a file Claude does not read.
    native_home = os.path.join(_config_dir(cfg), "projects", scope_slug("~"), "memory", "MEMORY.md")
    if (is_auto_memory_enabled("~") and os.path.isfile(old_home)
            and os.path.realpath(old_home) == os.path.realpath(native_home)):
        got = _auto_memory_directory("~")
        if got is None or os.path.realpath(got) != os.path.realpath(store):
            out.append(f"GLOBAL STORE: auto memory is on at ~ and the old home store {_display(old_home)} still "
                       f"has a MEMORY.md, so Claude keeps reading it natively beside the shared store "
                       f"(autoMemoryDirectory is {got!r}). Run: shared_store.py settings-line --scope global")
    for old in (cfg["paths"]["claude_global_store"], cfg["paths"]["codex_global_store"]):
        for f in boot:
            if notes_config._under(f, old):
                out.append(f"GLOBAL STORE: Claude's boot set still imports {_display(f)} from the old "
                           f"global store; remove that @import line (the shared store replaces it)")
    return out


_DISABLE_ENV_TRUE = {"1", "true", "yes"}


def _read_settings(path, scope):
    """A settings file's JSON object. None when the file is absent (silent) or when it is
    present but unreadable or malformed (recorded as a blind read for `scope`)."""
    text = read_text_or_blind(path, scope)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError as exc:
        record_blind(path, exc, scope)
        return None
    if not isinstance(data, dict):
        record_blind(path, ValueError("not a JSON object"), scope)
        return None
    return data


def _settings_value(key):
    """`key` from the USER-level <config_dir>/settings.json, or None. settings.local.json in
    the config dir is not a user-level source (measured on Claude Code 2.1.322). An
    unreadable file is recorded as blind."""
    data = _read_settings(os.path.join(_config_dir(), "settings.json"), "user settings")
    return data[key] if data is not None and key in data else None


def _project_settings_value(root, key):
    """`key` from a scope root's own .claude/settings.json then settings.local.json (the local
    file wins), or None. Claude Code ranks project settings above user settings, so a
    project's autoMemoryEnabled overrides the user-level one for sessions started there."""
    value = None
    for name in ("settings.json", "settings.local.json"):
        p = os.path.join(_tilde(root), ".claude", name)
        data = _read_settings(p, root)
        if data is not None and key in data:
            value = data[key]
    return value


def is_auto_memory_enabled(root=None):
    """Native auto memory on for sessions started at `root` (or user-wide when root is None)."""
    env_val = os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY")
    if env_val is not None and env_val.strip().lower() in _DISABLE_ENV_TRUE:
        return False
    value = _settings_value("autoMemoryEnabled")
    if root is not None:
        proj = _project_settings_value(root, "autoMemoryEnabled")
        if proj is not None:
            value = proj
    return value is not False


def _auto_memory_directory(root):
    """The `autoMemoryDirectory` that applies at `root` as an absolute path, or None. Honored
    only from the project's own .claude/settings.local.json, then user-level
    <config>/settings.json (never from a shared project settings file)."""
    # Claude Code's own handling of a relative, empty or whitespace-only value was not measured;
    # this is the conservative reading: a relative value is anchored (project root for the
    # project file, home folder for the user file) and a blank project value defers to the user one.
    proj_root = os.path.abspath(_tilde(root))
    val = None
    base = HOME
    data = _read_settings(os.path.join(proj_root, ".claude", "settings.local.json"), root)
    if data is not None and isinstance(data.get("autoMemoryDirectory"), str) \
            and data["autoMemoryDirectory"].strip():
        val = data["autoMemoryDirectory"]
        base = proj_root
    else:
        val = _settings_value("autoMemoryDirectory")
    if not isinstance(val, str) or not val.strip():
        return None
    path = _tilde(val.strip())
    if not os.path.isabs(path):
        path = os.path.join(base, path)
    return os.path.normpath(path)


def budget_for(path, cfg=None):
    """Return the per-file budget for `path`, matched by realpath against budget_table()
    keys. None if unbudgeted."""
    rp = os.path.realpath(os.path.abspath(_tilde(str(path))))
    for key, val in budget_table(cfg).items():
        krp = os.path.realpath(os.path.abspath(_tilde(key)))
        if krp == rp:
            return val
    return None


def _same_string(a, b):
    """Claude Code dedups an @import against the native store by PATH STRING after `~`
    expansion, not by realpath (measured on 2.1.322)."""
    return os.path.normpath(_tilde(a)) == os.path.normpath(_tilde(b))


def scope_report(root):
    """Return a dict describing one scope's boot set: files (with chars/budget), the
    scope total (with a real double load folded in when it applies), `double_load` (files
    that load twice), and `imported_native` (files imported by the very path native auto
    memory reads: they load once, in full, as the import).

    A file doubles only when the @import spells the native store's path differently from
    native auto memory (same realpath, different string, e.g. a symlinked config dir's
    projects/). Its native copy is CAPPED (200 lines, NATIVE_AUTO_MEMORY_CAP chars), so the
    second load adds min(chars, cap), not its full size twice.
    """
    files = boot_files_for_scope(root)
    native = native_memory_path(root)
    native_rp = os.path.realpath(native) if os.path.isfile(native) else None
    auto_on = is_auto_memory_enabled(root)

    entries = []
    total = 0
    double_load = []
    imported_native = []
    for f in files:
        if not os.path.isfile(f):
            continue
        chars = char_count(f, root)
        budget = budget_for(f)
        same_file = bool(auto_on and native_rp and os.path.realpath(f) == native_rp)
        doubled = same_file and not _same_string(f, native)
        entries.append({"path": f, "chars": chars, "budget": budget, "doubled": doubled})
        total += chars
        if doubled:
            total += native_load_chars(native)
            double_load.append(f)
        elif same_file:
            imported_native.append(f)

    # A scope that lets native auto memory load its MEMORY.md instead of @importing it: count
    # that load (capped) so the boot total is true and the store reads as reached.
    if auto_on and native_rp and not any(os.path.realpath(e["path"]) == native_rp for e in entries):
        chars = native_load_chars(native)
        entries.append({"path": native, "chars": chars, "budget": budget_for(native), "doubled": False,
                        "native": True})
        total += chars

    return {
        "root": root,
        "entries": entries,
        "total": total,
        "double_load": double_load,
        "imported_native": imported_native,
        "native_memory_path": native,
        "auto_memory_enabled": auto_on,
    }


def double_load_findings():
    """One finding per scope file that may load twice (an @import spelled differently from
    the native path but the same file). Silent when clean."""
    out = []
    for rep in all_scope_reports():
        home = os.path.abspath(_tilde(rep["root"])) == os.path.abspath(HOME)
        for f in rep["double_load"]:
            if home:
                fix = (f'set "autoMemoryEnabled": false in {_display(os.path.join(HOME, ".claude", "settings.local.json"))} '
                       f"(the home index is imported, so nothing is lost)")
            else:
                fix = "drop the @import (native auto memory loads it) or spell it as the native path"
            out.append(f"DOUBLE LOAD {_display(f)}: may double-load (measured for a symlinked config dir "
                       f"on 2.1.322) in scope {_display(_tilde(rep['root']))}: imported and also read natively; {fix}")
    return out


def all_scope_reports():
    reports = []
    for root in scope_roots():
        abs_root = _tilde(root)
        if not os.path.isdir(abs_root):
            continue
        reports.append(scope_report(root))
    return reports


def discovered_claude_mds():
    """Every CLAUDE.md under discovery_roots(), at most DISCOVERY_MAX_DEPTH dirs down,
    skipping hidden and dependency dirs. Sorted absolute paths.

    Also picks up a bare <dir>/.claude/CLAUDE.md (consistent with boot_files_for_scope:
    Claude Code loads it the same as <dir>/CLAUDE.md). This is a direct, one-level-only
    peek inside ".claude": ".claude" itself is still never added to `dirs`, so os.walk
    never recurses INTO it (no sweep of .claude/worktrees, .claude/projects, etc; those
    are scratch/worktree trees, not boot files, and would flood this sweep if walked).
    """
    found = []
    for root in discovery_roots():
        base = _tilde(root)
        if not os.path.isdir(base):
            continue
        base_depth = base.rstrip(os.sep).count(os.sep)
        for cur, dirs, files in os.walk(base):
            if cur.count(os.sep) - base_depth >= DISCOVERY_MAX_DEPTH:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _DISCOVERY_SKIP]
            if "CLAUDE.md" in files:
                found.append(os.path.join(cur, "CLAUDE.md"))
            dotclaude_md = os.path.join(cur, ".claude", "CLAUDE.md")
            if os.path.isfile(dotclaude_md):
                found.append(dotclaude_md)
    return sorted(found)


def file_violations():
    """One (path, chars, budget) tuple per FILE over its own budget, deduped by
    realpath across scopes.

    A file @imported into EVERY scope's chain (the global CLAUDE.md, the global
    MEMORY.md/RESUME.md) appears once in each scope's `entries` list, so looping
    all_scope_reports() directly would flag it once per scope that reaches it (ten
    duplicate lines with ten scopes configured). check_mode() goes through this one function
    instead of re-deriving the loop, so a global violation is reported exactly once.
    Order: the first scope (in scope_roots() order) that reaches the file wins the
    position.
    """
    seen = set()
    out = []
    for rep in all_scope_reports():
        for e in rep["entries"]:
            if e["budget"] is None or e["chars"] <= e["budget"]:
                continue
            rp = os.path.realpath(e["path"])
            if rp in seen:
                continue
            seen.add(rp)
            out.append((e["path"], e["chars"], e["budget"]))
    return out


def unlisted_claude_md_findings():
    """One finding per discovered CLAUDE.md over its budget (its budget_table() entry,
    else unlisted_budget()). Files already in a scope's boot set are skipped: the scope
    checks own them. [] when clean."""
    covered = set()
    for rep in all_scope_reports():
        covered.update(os.path.realpath(e["path"]) for e in rep["entries"])
    findings = []
    for f in discovered_claude_mds():
        if os.path.realpath(f) in covered:
            continue
        budget = budget_for(f) or unlisted_budget()
        chars = char_count(f)
        if chars > budget:
            findings.append(f"FILE {_display(f)}: {chars:,} chars over budget {budget:,} (unlisted CLAUDE.md)")
    return findings


# --- check-file ------------------------------------------------------------------------
def check_file(path, as_path=None):
    """Check the CONTENT at `path` against the budget for `as_path` (default: `path`
    itself). Returns (ok, message). ok is True when under budget OR unbudgeted; message
    is None unless over."""
    budget_key_path = as_path if as_path else path
    budget = budget_for(budget_key_path)
    if budget is None:
        return True, None
    chars = char_count(path)
    if chars > budget:
        label = _display(_tilde(str(budget_key_path)))
        msg = (
            f"{label}: {chars:,} chars over budget {budget:,} -- "
            "move detail to a linked doc; keep a one-line index entry"
        )
        return False, msg
    return True, None


# --- Codex mode ----------------------------------------------------------------------
def _canary():
    """The ONE place boot_budget reaches the canary's path-level Codex readers
    (_codex_doc_settings, _codex_doc_in_dir). The TOML reader beneath them lives in
    bin/codex_config.py. When the path-level readers move to a shared module, change this import."""
    import memory_hygiene_canary
    return memory_hygiene_canary


def _codex_hook():
    """hooks/codex_session_start.py, imported by path (it lives beside bin/, not in it)."""
    hooks = os.path.join(os.path.dirname(BIN), "hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    # The hook forces SESSION_NOTES_AGENT=codex at import (it is Codex-only). Importing it must not
    # change this process's agent, so put the caller's value back.
    had = "SESSION_NOTES_AGENT" in os.environ
    saved = os.environ.get("SESSION_NOTES_AGENT")
    try:
        import codex_session_start
    finally:
        if had:
            os.environ["SESSION_NOTES_AGENT"] = saved
        else:
            os.environ.pop("SESSION_NOTES_AGENT", None)
    return codex_session_start


def _codex_hooks():
    import codex_hooks
    return codex_hooks


def _codex_global_hook():
    """hooks/codex_global_start.py (the second SessionStart handler), imported like _codex_hook."""
    _codex_hook()
    had = "SESSION_NOTES_AGENT" in os.environ
    saved = os.environ.get("SESSION_NOTES_AGENT")
    try:
        import codex_global_start
    finally:
        if had:
            os.environ["SESSION_NOTES_AGENT"] = saved
        else:
            os.environ.pop("SESSION_NOTES_AGENT", None)
    return codex_global_start


def _codex_cfg():
    """The config as Codex sees it, whatever agent this process runs as."""
    env = dict(os.environ)
    env["SESSION_NOTES_AGENT"] = "codex"
    return notes_config.load(env=env)


def codex_agents_chain(root, cfg):
    """(cap, entries, used, problem) for the AGENTS.md files Codex reads for a session at
    root. entries are (path, bytes, status, reason) in load order: the global file first (not
    counted against the cap), then the project chain from the git root down to root. Codex
    adds project files until project_doc_max_bytes: the file crossing the cap is "truncated",
    later ones "dropped". used = project bytes Codex keeps. A cap of 0 is Codex's off switch:
    no project entries."""
    cn = _canary()
    codex_home = os.path.expanduser(cfg["agent"]["codex_home"])
    cap, fallbacks, problem = cn._codex_doc_settings(codex_home)
    entries = []
    g = cn._codex_doc_in_dir(codex_home, [])
    if g:
        entries.append((g[0], g[1], "loaded", ""))
    if cap == 0:
        return cap, entries, 0, problem
    root = os.path.realpath(root)
    top = notes_config._git_root(root)
    top = os.path.realpath(top) if top else root
    if not (root == top or root.startswith(top + os.sep)):
        top = root
    dirs, cur = [root], root
    while cur != top:
        cur = os.path.dirname(cur)
        dirs.append(cur)
    used = 0
    for d in reversed(dirs):
        hit = cn._codex_doc_in_dir(d, fallbacks)
        if not hit:
            continue
        path, size = hit
        if used >= cap:
            entries.append((path, size, "dropped", "project chain already at the %d-byte cap" % cap))
        elif used + size > cap:
            entries.append((path, size, "truncated",
                            "only %d of %d bytes fit under the %d-byte cap" % (cap - used, size, cap)))
            used = cap
        else:
            entries.append((path, size, "loaded", ""))
            used += size
    return cap, entries, used, problem


def codex_boot_report(cfg=None, scopes=None):
    """Per configured scope (or the named ones), what a Codex session started at the scope
    root loads. A list of dicts: name, root, entries (every file as (file, bytes,
    "loaded"|"dropped"|"truncated", reason): the AGENTS.md chain first, then the hook's
    files in its own order), agents_cap + agents_used (bytes), boot_cap + boot_total (chars:
    the hook compares len(text)), problem (an unreadable Codex config, or None)."""
    cfg = cfg or _codex_cfg()
    hook = _codex_hook()
    out = []
    targets = list(cfg.get("scopes", []))
    if not targets:
        # No [[scopes]]: a session still loads the global store and the git-root fallback store
        # (notes_config.stores_for), so measure a session started in the current directory.
        targets = [{"name": "(cwd)", "root": os.getcwd()}]
    for s in targets:
        if scopes is not None and s["name"] not in scopes:
            continue
        if not os.path.isdir(s["root"]):
            continue
        cap, chain, used, problem = codex_agents_chain(s["root"], cfg)
        text, hook_entries = hook.plan_context(s["root"], cfg)
        # The shared global store loads through its own handler and cap (codex_global_start.py).
        gtext, global_entries = _codex_global_hook().plan_global(cfg) if notes_config.global_shared(cfg) else ("", [])
        entries = list(chain) + [(e["path"], e["bytes"], e["status"], e["reason"])
                                 for e in global_entries + hook_entries]
        out.append({"name": s["name"], "root": s["root"], "entries": entries,
                    "agents_cap": cap, "agents_used": used,
                    "boot_cap": cfg["agent"]["codex_boot_bytes"], "boot_total": len(text),
                    "global_cap": _codex_hooks().GLOBAL_BOOT_BYTES if global_entries else 0,
                    "global_total": len(gtext),
                    "boot_bytes": len(text.encode("utf-8")),
                    # the live block only uses what the files leave, by design: shown, never a finding
                    "soft": {e["path"] for e in hook_entries if e["label"] == "live"},
                    # RESUME blocks near the cliff (plan_context's own warn mark): path -> (used, room)
                    "warn": {e["path"]: (e["block_chars"], e["room"]) for e in global_entries + hook_entries
                             if e.get("warn") and e["status"] == "loaded"},
                    "problem": problem})
    return out


def codex_violations(reports):
    """One FILE line per dropped or truncated file, one SCOPE line per scope over a cap."""
    out = []
    problems = []
    for rep in reports:
        if rep["problem"] and rep["problem"] not in problems:
            problems.append(rep["problem"])
            out.append(f"FILE {rep['problem']}")
        for path, size, status, reason in rep["entries"]:
            if status != "loaded" and path not in rep["soft"]:
                out.append(f"FILE {_display(path)}: {status.upper()} for scope {rep['name']} "
                           f"({size:,} bytes): {reason}")
        if rep.get("global_total", 0) > rep.get("global_cap", 0) > 0:
            out.append(f"SCOPE {rep['name']}: global SessionStart output {rep['global_total']:,} chars "
                       f"> the global handler's {rep['global_cap']:,} (codex_hooks.GLOBAL_BOOT_BYTES)")
        if rep["boot_total"] > rep["boot_cap"]:
            out.append(f"SCOPE {rep['name']}: SessionStart output {rep['boot_total']:,} chars "
                       f"> agent.codex_boot_bytes {rep['boot_cap']:,}")
        if rep["agents_cap"] and rep["agents_used"] >= rep["agents_cap"] and any(
                st != "loaded" and r.startswith(("only ", "project chain")) for (_p, _s, st, r) in rep["entries"]):
            out.append(f"SCOPE {rep['name']}: AGENTS.md project chain over "
                       f"project_doc_max_bytes {rep['agents_cap']:,} bytes")
    return out


def codex_warnings(reports):
    """One WARN line per RESUME block that loads whole but uses >= the warn share of its room.
    Never a finding: codex_check_mode prints these without changing its exit code."""
    best = {}  # one file is one warning, however many scopes boot it: keep the tightest
    for rep in reports:
        for path, (used, room) in rep["warn"].items():
            real = os.path.realpath(path)
            tight = used / room if room > 0 else float("inf")
            if real not in best or tight > best[real][0]:
                best[real] = (tight, path, used, room, rep["name"])
    return [f"WARN {_display(path)}: {used:,} of {room:,} chars of the room the "
            f"SessionStart pack leaves it (scope {name}); older entries get cut past that"
            for _t, path, used, room, name in best.values()]


def codex_report_mode():
    reports = codex_boot_report()
    if not reports:
        print("No scope roots found on disk.")
        return 0
    for rep in reports:
        print(f"== scope: {rep['name']} ({_display(_tilde(rep['root']))}) ==")
        for path, size, status, reason in rep["entries"]:
            flag = "ok" if status == "loaded" else status.upper()
            if status == "loaded" and path in rep["warn"]:
                flag = "WARN"
                reason = "%s%d of %d chars of room" % (reason and reason + " ", *rep["warn"][path])
            print(f"  {_display(path):<70} {size:>7,} bytes  {flag}  {reason}".rstrip())
        a = "OVER" if any(st != "loaded" and r.startswith(("only ", "project chain"))
                          for (_p, _s, st, r) in rep["entries"]) else "ok"
        print(f"  AGENTS.md project chain: {rep['agents_used']:,} / project_doc_max_bytes "
              f"{rep['agents_cap']:,} bytes  {a}")
        b = "OVER" if rep["boot_total"] > rep["boot_cap"] else "ok"
        print(f"  SessionStart output: {rep['boot_total']:,} / agent.codex_boot_bytes "
              f"{rep['boot_cap']:,} chars ({rep['boot_bytes']:,} bytes; the cap compares len(text), and "
              f"Codex's own spill limit is in tokens)  {b}")
        if rep["problem"]:
            print(f"  {rep['problem']}")
        print()
    return 0


def registered_limit_findings():
    """One line when Codex's registered additionalContextLimit for the project SessionStart
    handler is below what the configured agent.codex_boot_bytes needs (an install made before the
    default rose): the hook then caps itself at the smaller limit. [] when it matches, or when
    hooks.json or our entry is not readable (nothing to compare)."""
    cfg = _cfg()
    ch = _codex_hooks()
    reg = ch.project_handler_limit(cfg["agent"]["codex_home"])
    want = ch.context_tokens(cfg["agent"]["codex_boot_bytes"])
    if reg is None or reg >= want:
        return []
    return [f"CODEX HOOKS: the SessionStart handler is registered with additionalContextLimit {reg:,} "
            f"tokens in {_display(os.path.join(cfg['agent']['codex_home'], 'hooks.json'))}, below the "
            f"{want:,} that agent.codex_boot_bytes {cfg['agent']['codex_boot_bytes']:,} needs, so the "
            f"hook loads at most {reg * ch.BYTES_PER_TOKEN:,} chars. Run `sh install.sh --codex` from "
            f"the main checkout to update it"]


def codex_check_mode():
    blind_reset()
    reports = codex_boot_report()
    violations = codex_violations(reports)
    violations.extend(unmigrated_findings())
    violations.extend(late_write_findings())
    violations.extend(old_store_path_findings(include_boot=False))
    violations.extend(old_name_claude_store_findings())  # a Claude store finding, reported from either agent
    violations.extend(global_common_findings())
    violations.extend(registered_limit_findings())
    violations.extend(blind_lines())
    warnings = codex_warnings(reports) + privacy_note_lines()
    for w in warnings:
        print(w)  # a warning or note alone never changes the exit code
    if not violations:
        return 0  # silent when clean
    for v in violations:
        print(v)
    return 1


# --- CLI modes ---------------------------------------------------------------------
def report_mode():
    reports = all_scope_reports()
    if not reports:
        print("No scope roots found on disk.")
        return 0
    for rep in reports:
        print(f"== scope: {_display(_tilde(rep['root']))} ==")
        for e in rep["entries"]:
            budget = e["budget"]
            if budget is None:
                flag = "-"
            elif e["chars"] > budget:
                flag = "OVER"
            else:
                flag = "ok"
            doubled = "  [DOUBLE-LOADS via native auto memory]" if e["doubled"] else ""
            if e.get("native"):
                doubled = "  [loaded natively, not @imported]"
            budget_s = f"{budget:,}" if budget is not None else "-"
            print(f"  {_display(e['path']):<70} {e['chars']:>7,} / {budget_s:>7}  {flag}{doubled}")
        # WARN_AT < TOTAL_LIMIT always (enforced by the selftest regression guard), so
        # total >= WARN_AT is the only over-state worth a distinct flag here.
        flag = "OVER WARN_AT" if rep["total"] >= WARN_AT else "ok"
        print(f"  TOTAL: {rep['total']:,} / limit {TOTAL_LIMIT:,} (warn at {WARN_AT:,})  {flag}")
        if rep["double_load"]:
            names = ", ".join(_display(f) for f in rep["double_load"])
            print(f"  double-load (native auto memory + @import): {names}")
        if rep["imported_native"]:
            names = ", ".join(_display(f) for f in rep["imported_native"])
            print(f"  note: imported and native: loads once on 2.1.322: {names}")
        print()
    return 0


def check_mode():
    blind_reset()
    reports = all_scope_reports()
    violations = []
    for rep in reports:
        if rep["total"] >= WARN_AT:
            violations.append(
                f"SCOPE {_display(_tilde(rep['root']))}: total {rep['total']:,} chars "
                f">= warn threshold {WARN_AT:,} (limit {TOTAL_LIMIT:,})"
            )
    for path, chars, budget in file_violations():
        violations.append(f"FILE {_display(path)}: {chars:,} chars over budget {budget:,}")
    violations.extend(double_load_findings())
    violations.extend(unlisted_claude_md_findings())
    violations.extend(unmigrated_findings())
    violations.extend(late_write_findings())
    violations.extend(old_store_path_findings())
    violations.extend(old_name_claude_store_findings())
    violations.extend(shared_store_findings())
    violations.extend(scope_resume_findings())
    violations.extend(native_cut_findings())
    violations.extend(scope_memory_unreached_findings())
    violations.extend(global_store_findings())
    violations.extend(blind_lines())
    for n in privacy_note_lines():
        print(n)  # a note alone never changes the exit code
    if not violations:
        return 0  # silent when clean
    for v in violations:
        print(v)
    return 1


def check_file_mode(path, as_path=None):
    ok, msg = check_file(path, as_path)
    if ok:
        return 0
    print(msg)
    return 1


# --- Selftest ------------------------------------------------------------------------
def _write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def selftest_codex(check):
    """Codex mode, through the real CLI in a subprocess on a throwaway config and tree."""
    import subprocess

    with tempfile.TemporaryDirectory() as d:
        d = os.path.realpath(d)
        home = os.path.join(d, "home")
        os.makedirs(home)
        codex_home = os.path.join(d, "codex")
        os.makedirs(codex_home)
        repo = os.path.join(d, "repo")
        sub = os.path.join(repo, "sub")
        os.makedirs(sub)
        subprocess.run(["git", "init", "-q", repo], check=True)
        cfgf = os.path.join(d, "c.toml")

        def write_cfg(boot_bytes=2000):
            _write(Path(cfgf), '[paths]\nclaude_home = "%s/claude"\nstate_dir = "%s/state"\n'
                   '[live]\npath = "%s/live.md"\n'
                   '[agent]\ncodex_home = "%s"\ncodex_boot_bytes = %d\n'
                   '[[scopes]]\nname = "demo"\nroot = "%s"\nlive = "none"\n'
                   % (d, d, d, codex_home, boot_bytes, sub))
        write_cfg()
        env = {k: v for k, v in os.environ.items() if not k.startswith("SESSION_NOTES_")}
        env.update(HOME=home, SESSION_NOTES_CONFIG=cfgf)

        def run(*args, agent_env=None, cwd=None):
            e = dict(env)
            if agent_env:
                e["SESSION_NOTES_AGENT"] = agent_env
            r = subprocess.run([sys.executable, os.path.join(BIN, "boot_budget.py")] + list(args),
                               capture_output=True, text=True, env=e, cwd=cwd)
            return r.returncode, r.stdout + r.stderr

        cfg = notes_config.load(cfgf, env={"SESSION_NOTES_AGENT": "codex"})
        gstore = cfg["paths"]["global_store"]
        pstore = notes_config.codex_project_store(sub, codex_home)
        _write(Path(gstore) / "MEMORY.md", "# Memory Index\n\n- [x](x.md) - x\n")
        _write(Path(pstore) / "RESUME.md", "# RESUME\n\n- shipped\n")

        rc, out = run("--agent", "codex", "check")
        check(rc == 0 and out == "", "codex: everything fits -> silent, exit 0")
        rc, out = run("--agent", "codex", "report")
        check(rc == 0 and "session-notes/global/MEMORY.md" in out and "ok" in out
              and "agent.codex_boot_bytes 2,000 chars" in out
              and "project_doc_max_bytes 32,768 bytes" in out,
              "codex report names both caps with their units (chars for the hook, bytes for AGENTS.md)")
        rc, out = run("check", agent_env="codex")
        check(rc == 0 and out == "", "codex via $SESSION_NOTES_AGENT (no flag): same mode")
        rc, out = run("check")
        check(rc == 0, "claude mode (no flag, claude config) still runs the Claude check, not Codex")

        # a session-start file over codex_boot_bytes: dropped by name, exit 1; later files still load
        _write(Path(gstore) / "RESUME.md", "z" * 3000)
        rc, out = run("--agent", "codex", "check")
        check(rc == 1 and "RESUME.md: DROPPED for scope demo" in out and "global/RESUME.md" in out
              and "project/RESUME.md" not in out and "of the 2000 cap" in out,
              "codex: oversized global RESUME.md is reported dropped by name, exit 1")
        rc, out = run("--agent", "codex", "report")
        check(rc == 0 and "DROPPED" in out and "z" * 20 not in out, "codex report flags the dropped file")
        ents = {os.path.basename(os.path.dirname(e[0])) + "/" + os.path.basename(e[0]): e[2]
                for e in codex_boot_report(cfg)[0]["entries"]}
        check(ents.get("global/RESUME.md") == "dropped" and ents.get("global/MEMORY.md") == "loaded"
              and any(k.endswith("/RESUME.md") and v == "loaded" for k, v in ents.items()
                      if not k.startswith("global/")),
              "codex_boot_report(): entries are (file, bytes, status, reason), in the hook's order")
        _write(Path(gstore) / "RESUME.md", "ok\n")
        rc, out = run("--agent", "codex", "check")
        check(rc == 0 and out == "", "codex: shrinking the file clears the finding")

        # AGENTS.md chain: root file + scope file; default cap vs a raised cap
        _write(Path(repo) / "AGENTS.md", "r" * 20000)
        _write(Path(sub) / "AGENTS.md", "s" * 20000)
        rc, out = run("--agent", "codex", "check")
        check(rc == 1 and "AGENTS.md: TRUNCATED for scope demo" in out and "sub/AGENTS.md" in out
              and "12768 of 20000" in out and "project_doc_max_bytes 32,768" in out,
              "AGENTS.md chain over the DEFAULT cap: scope file truncated, root file loaded, exit 1")
        _write(Path(codex_home) / "config.toml", "project_doc_max_bytes = 50000\n")
        rc, out = run("--agent", "codex", "check")
        check(rc == 0 and out == "", "same chain under a RAISED project_doc_max_bytes: clean, exit 0")
        _write(Path(codex_home) / "config.toml", "project_doc_max_bytes = 25000\n")
        rc, out = run("--agent", "codex", "check")
        check(rc == 1 and "5000 of 20000" in out, "lowered cap truncates at the right byte count")
        _write(Path(codex_home) / "config.toml", "project_doc_max_bytes = 100\n")
        rc, out = run("--agent", "codex", "check")
        check(rc == 1 and "AGENTS.md: DROPPED" not in out.split("sub/AGENTS.md")[0]
              and "repo/AGENTS.md: TRUNCATED" in out and "sub/AGENTS.md: DROPPED" in out,
              "cap crossed by the first file: it is truncated, the next is dropped")
        _write(Path(codex_home) / "config.toml", "project_doc_max_bytes = 0\n")
        rc, out = run("--agent", "codex", "check")
        check(rc == 0, "project_doc_max_bytes = 0 is Codex's off switch: no finding")
        _write(Path(codex_home) / "config.toml", 'project_doc_max_bytes = "lots"\n')
        rc, out = run("--agent", "codex", "check")
        check(rc == 1 and "project_doc_max_bytes" in out, "an unreadable cap is one loud finding")
        _write(Path(codex_home) / "config.toml", "")

        # B2, root-independent: a config.toml that is a directory raises IsADirectoryError for any user
        cfg_toml = Path(codex_home) / "config.toml"
        cfg_toml.unlink()
        cfg_toml.mkdir()
        rc, out = run("--agent", "codex", "check")
        cfg_toml.rmdir()
        check(rc == 1 and "BLIND" in out and "config.toml" in out and "IsADirectoryError" in out,
              "config.toml a directory: a BLIND line and exit 1 through the CLI, as root too")
        _write(cfg_toml, "")

        # B2: run as a script, an unreadable file is a BLIND finding (one module, one blind record)
        if os.geteuid() == 0:  # root reads a chmod 000 file, so the case cannot be built (CI runs as root)
            print("  [SKIP] BLIND checks need a non-root user")
        else:
            _write(Path(sub) / "AGENTS.md", "tiny\n")
            _write(Path(repo) / "AGENTS.md", "tiny\n")
            os.chmod(os.path.join(sub, "AGENTS.md"), 0)
            rc, out = run("--agent", "codex", "check")
            os.chmod(os.path.join(sub, "AGENTS.md"), 0o644)
            check(rc == 1 and "BLIND" in out and "AGENTS.md" in out,
                  "chmod 000 AGENTS.md: a BLIND line and exit 1 through the CLI")
            _write(Path(codex_home) / "config.toml", "project_doc_max_bytes = 50000\n")
            os.chmod(os.path.join(codex_home, "config.toml"), 0)
            rc, out = run("--agent", "codex", "check")
            os.chmod(os.path.join(codex_home, "config.toml"), 0o644)
            check(rc == 1 and "BLIND" in out and "config.toml" in out,
                  "unreadable config.toml: a BLIND line and exit 1 through the CLI")
            _write(Path(codex_home) / "config.toml", "")
        for f in (os.path.join(repo, "AGENTS.md"), os.path.join(sub, "AGENTS.md")):
            if os.path.exists(f):
                os.remove(f)

        # B3: building the report must not change this process's agent
        saved_agent = os.environ.pop("SESSION_NOTES_AGENT", None)
        saved_cfg = os.environ.get("SESSION_NOTES_CONFIG")
        os.environ["SESSION_NOTES_CONFIG"] = cfgf
        try:
            sys.modules.pop("codex_session_start", None)
            before = (os.environ.get("SESSION_NOTES_AGENT"), notes_config.load()["agent"]["kind"])
            codex_boot_report(cfg)
            after = (os.environ.get("SESSION_NOTES_AGENT"), notes_config.load()["agent"]["kind"])
        finally:
            if saved_agent is not None:
                os.environ["SESSION_NOTES_AGENT"] = saved_agent
            if saved_cfg is None:
                os.environ.pop("SESSION_NOTES_CONFIG", None)
            else:
                os.environ["SESSION_NOTES_CONFIG"] = saved_cfg
        check(before == after == (None, "claude"),
              "codex_boot_report leaves SESSION_NOTES_AGENT and the loaded agent kind unchanged")

        # N2: a store file the hook cannot decode is reported, not omitted
        with open(os.path.join(gstore, "RESUME.md"), "wb") as fh:
            fh.write(b"\xff\xfe bad")
        rc, out = run("--agent", "codex", "check")
        check(rc == 1 and "global/RESUME.md: DROPPED" in out and "cannot be read or decoded" in out,
              "undecodable store file: a FILE finding naming it, exit 1")
        _write(Path(gstore) / "RESUME.md", "ok\n")

        # N3: live truncation shows in report but is never a check finding
        write_cfg(boot_bytes=1500)
        _write(Path(cfgf), Path(cfgf).read_text().replace('live = "none"\n', ""))
        import live
        lcfg = notes_config.load(cfgf, env={"SESSION_NOTES_AGENT": "codex"})
        for i in range(30):
            live.add(sub, "event %d with padding text to take room" % i, lcfg)
        rc, out = run("--agent", "codex", "check")
        rc2, out2 = run("--agent", "codex", "report")
        check(rc == 0 and out == "" and "live.md" in out2 and "TRUNCATED" in out2,
              "live-context truncation: shown in report, not a check finding"
              + ("" if rc == 0 and out == "" else " [rc=%s out=%r report=%r]" % (rc, out[-300:], out2[-900:])))
        write_cfg()

        # RESUME truncation and the 90% warning (issue #124)
        assert os.path.realpath(pstore).startswith(d), "selftest path escaped the sandbox"
        write_cfg()
        os.remove(os.path.join(gstore, "MEMORY.md"))

        def lines(n):
            return "# RESUME\n\n" + "".join("- line %04d\n" % i for i in range(n))
        near = None
        for n in range(1, 200):
            _write(Path(pstore) / "RESUME.md", lines(n))
            rep = codex_boot_report(cfg)[0]
            if rep["warn"]:
                near = n
                break
            if any(st != "loaded" for _p, _s, st, _r in rep["entries"]):
                break
        check(near is not None, "a RESUME growing line by line passes through the warn band while still loaded")
        if near is not None:
            rc, out = run("--agent", "codex", "check")
            check(rc == 0 and "WARN " in out and "RESUME.md" in out and "FILE" not in out,
                  "check: a warning alone prints a WARN line and exits 0")
            rc, out = run("--agent", "codex", "report")
            check(rc == 0 and "WARN" in out and "chars of room" in out,
                  "report: the row carries a WARN marker with used/room")
        _write(Path(pstore) / "RESUME.md", lines(150))
        rc, out = run("--agent", "codex", "check")
        check(rc == 1 and "TRUNCATED" in out and "RESUME.md" in out and "older entries cut to fit" in out,
              "check: a truncated RESUME is a finding, exit 1")
        rc, out = run("--agent", "codex", "report")
        check(rc == 0 and "TRUNCATED" in out and "line 0149" in Path(pstore, "RESUME.md").read_text(),
              "report: the truncated RESUME row says TRUNCATED")
        _write(Path(pstore) / "RESUME.md", "# RESUME\n\n- shipped\n")
        _write(Path(gstore) / "MEMORY.md", "# Memory Index\n\n- [x](x.md) - x\n")
        rc, out = run("--agent", "codex", "check")
        check(rc == 0 and out == "", "small RESUME: silent again, exit 0")
        # a registered additionalContextLimit below what the configured cap needs is a finding
        ch_ = _codex_hooks()
        hjson = os.path.join(codex_home, "hooks.json")
        for lim_bytes, junk, expect in ((12000, None, True), (24000, None, False), (None, "{ nope", False)):
            write_cfg(boot_bytes=24000)
            with open(hjson, "w") as fh:
                fh.write(junk if junk is not None else
                         ch_.render({"hooks": ch_.desired("/x/session-notes", lim_bytes)}))
            rc, out = run("--agent", "codex", "check")
            if expect:
                check(rc == 1 and "CODEX HOOKS" in out and "4,000 tokens" in out and "8,000" in out
                      and "install.sh --codex" in out,
                      "check: a registered limit below the configured cap's is one finding naming the rerun")
            else:
                check(rc == 0 and "CODEX HOOKS" not in out,
                      "check: a matching registered limit, or an unreadable hooks.json, is silent")
        os.remove(hjson)
        write_cfg()
        # one shared file warned across scopes counts once
        shared = str(Path(gstore) / "RESUME.md")
        twice = codex_warnings([{"name": "a", "warn": {shared: (90, 100)}},
                                {"name": "b", "warn": {shared: (90, 100)}},
                                {"name": "c", "warn": {str(Path(pstore) / "RESUME.md"): (95, 100)}}])
        tight = codex_warnings([{"name": "a", "warn": {shared: (50, 100)}},
                                {"name": "b", "warn": {shared: (95, 100)}},
                                {"name": "c", "warn": {shared: (60, 100)}}])
        check(len(tight) == 1 and "95 of 100" in tight[0] and "scope b" in tight[0],
              "codex_warnings: the shared file's tightest scope numbers are the ones printed")
        check(len(twice) == 2 and sum("global" in w or "RESUME.md" in w for w in twice) == 2
              and sum(os.path.basename(os.path.dirname(shared)) in w for w in twice) >= 1,
              "codex_warnings: a RESUME shared by two scopes prints one WARN, a distinct one still prints")

        # N1: no [[scopes]] at all still measures the session's own cwd
        _write(Path(cfgf), '[paths]\nclaude_home = "%s/claude"\nstate_dir = "%s/state"\n'
               '[agent]\ncodex_home = "%s"\ncodex_boot_bytes = 50\n' % (d, d, codex_home))
        rc, out = run("--agent", "codex", "check", cwd=d)
        check(rc == 1 and "DROPPED" in out, "no scopes: the global store is still measured and can fail")
        rc, out = run("--agent", "codex", "report", cwd=d)
        check("(cwd)" in out, "no scopes: report names the cwd pseudo-scope")
        write_cfg()

        # claude mode: output unchanged by the flag and by the new code paths
        rc1, out1 = run("report")
        rc2, out2 = run("--agent", "claude", "report")
        check(rc1 == 0 and out1 == out2 and "== scope: ~ ==" in out1 and "TOTAL:" in out1,
              "claude report is identical with and without --agent claude")
        rc, out = run("check-file", os.path.join(d, "none.md"), agent_env="codex")
        check(rc == 0 and "skipped in codex mode" in out, "check-file is still a planned skip in codex mode")


def selftest_encoding(check):
    """Claude Code's folder-name rule (claude_project_dir) vs session-notes' own (encode_project_dir)
    for a scope whose path has a space; the old-name finding. Pure functions on a sandbox config."""
    nc = notes_config
    probes = {"My Proj": "My-Proj", "my_proj": "my-proj", "a+b@c": "a-b-c", "x~y": "x-y",
              "Caf\u00e9": "Caf-", "a.b": "a-b"}
    check(all(nc.claude_project_dir("/" + k) == "-" + v for k, v in probes.items()),
          "claude_project_dir: the measured probe table (space, _, +, @, ~, non-ASCII, '.')")
    check(nc.encode_project_dir("/My Proj/a_b.c") == "-My Proj-a_b-c",
          "encode_project_dir: session-notes' own rule is unchanged ('/' and '.' only)")
    with tempfile.TemporaryDirectory() as d:
        d = os.path.realpath(d)
        root = os.path.join(d, "My Proj")
        plain = "/plain/x"  # no character the two rules treat differently
        cfg = {"paths": {"claude_home": os.path.join(d, "c"), "shared_stores_dir": os.path.join(d, "st")},
               "agent": {"codex_home": os.path.join(d, "x")}}
        new = os.path.join(d, "c", "projects", nc.claude_project_dir(root), "memory")
        old = os.path.join(d, "c", "projects", nc.encode_project_dir(root), "memory")
        check(nc.store_for({"root": root}, "claude", cfg) == new and "My-Proj" in new,
              "store_for: the default Claude store for a root with a space uses Claude Code's name")
        check(nc.store_for({"root": root, "shared_store": True}, "claude", cfg)
              == os.path.join(d, "st", nc.encode_project_dir(root))
              and nc.store_for({"root": root}, "codex", cfg).endswith(os.path.join("projects", nc.encode_project_dir(root))),
              "store_for: shared and Codex stores keep session-notes' own (old) name")
        scopes = [{"name": "sp", "root": root, "store": new},
                  {"name": "pl", "root": plain, "store": nc.store_for({"root": plain}, "claude", cfg)}]
        cfg["scopes"] = scopes
        pdir = os.path.join(d, "c", "projects", nc.claude_project_dir(plain), "memory")
        check(nc.claude_project_dir(plain) == nc.encode_project_dir(plain), "fixture: the two names agree for the plain root")
        os.makedirs(pdir)
        with open(os.path.join(pdir, "MEMORY.md"), "w") as fh:
            fh.write("# i\n")
        check(old_name_claude_store_findings(cfg) == [],
              "old-name finding: silent when no old folder holds a MEMORY.md, and when the names agree")
        os.makedirs(old)
        with open(os.path.join(old, "MEMORY.md"), "w") as fh:
            fh.write("# i\n")
        got = old_name_claude_store_findings(cfg)
        check(len(got) == 1 and "sp" in got[0] and "My-Proj" in got[0] and "My Proj" in got[0],
              "old-name finding: fires once, naming both folders, when the old folder holds a MEMORY.md")
        check(os.path.isfile(os.path.join(old, "MEMORY.md")), "old-name finding: moves nothing")
        # F5: a RESUME.md-only old store is reported too; a shared, unmigrated scope gets the migration wording.
        os.remove(os.path.join(old, "MEMORY.md"))
        with open(os.path.join(old, "RESUME.md"), "w") as fh:
            fh.write("# r\n")
        got = old_name_claude_store_findings(cfg)
        check(len(got) == 1 and "RESUME.md" in got[0], "old-name finding: an old store holding only RESUME.md is reported")
        sh_cfg = dict(cfg, scopes=[dict(scopes[0], shared_store=True)])
        got = old_name_claude_store_findings(sh_cfg)
        check(len(got) == 1 and "will not pick those files up" in got[0] and "My-Proj" in got[0] and "My Proj" in got[0],
              "old-name finding: a shared_store scope names the old folder and says migration will not pick it up")
        # F4: the Claude default store is what counts, not the current agent's store (Codex mode).
        cx_cfg = dict(cfg, scopes=[dict(scopes[0], store=nc.store_for({"root": root}, "codex", cfg), custom_claude_store="")])
        check(len(old_name_claude_store_findings(cx_cfg)) == 1,
              "old-name finding: fires in Codex mode (the scope's store is the Codex store)")
        cu_cfg = dict(cfg, scopes=[dict(scopes[0], custom_claude_store=os.path.join(d, "mine"))])
        check(old_name_claude_store_findings(cu_cfg) == [], "old-name finding: silent for a custom Claude store")
        # Global store: a home path with '_' fires, a plain home is silent, a custom global_store is silent.
        for label, home, custom, want in (("underscore home", os.path.join(d, "h_x"), False, 1),
                                          ("plain home", "/plain/home", False, 0),
                                          ("custom global_store", os.path.join(d, "h_x"), True, 0)):
            saved = os.environ.get("HOME")
            os.environ["HOME"] = home
            try:
                gnew = os.path.join(d, "c", "projects", nc.claude_project_dir("~"), "memory")
                gold = os.path.join(d, "c", "projects", nc.encode_project_dir("~"), "memory")
                os.makedirs(gold, exist_ok=True)
                with open(os.path.join(gold, "MEMORY.md"), "w") as fh:
                    fh.write("# i\n")
                gcfg = {"paths": dict(cfg["paths"], claude_global_store=(os.path.join(d, "mine") if custom else gnew)),
                        "agent": cfg["agent"], "global": {"shared": False}, "scopes": []}
                got = old_name_claude_store_findings(gcfg)
                check(len(got) == want and (want == 0 or ("global-import" in got[0] and "OLD STORE NAME global" in got[0])),
                      f"old-name global finding: {label}: " + ("fires once" if want else "silent"))
                if label == "underscore home":
                    gcfg["global"]["shared"] = True
                    check(old_name_claude_store_findings(gcfg) == [], "old-name global finding: silent when the global store is shared")
            finally:
                if saved is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = saved


def selftest_install_checks(check):
    """The install-and-check findings (#262): an unimported RESUME.md, a cut native MEMORY.md, a
    MEMORY.md nothing loads, and the old-name finding's migrated / manifest / plural cases. Each fires,
    and each is silent in the clean case (and with auto memory off, where it is about native load)."""
    global HOME, CONFIG_DIR_OVERRIDE, SCOPES
    _w = lambda path, text: _write(Path(path), text)  # noqa: E731
    saved = (HOME, CONFIG_DIR_OVERRIDE, SCOPES, os.environ.get("SESSION_NOTES_CONFIG"),
             os.environ.pop("CLAUDE_CODE_DISABLE_AUTO_MEMORY", None), os.environ.pop("CLAUDE_CONFIG_DIR", None))
    try:
        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            home = os.path.join(d, "home")
            claude = os.path.join(home, ".claude")
            HOME, CONFIG_DIR_OVERRIDE, SCOPES = home, claude, None
            plain = os.path.join(home, "Projects", "Plain")
            repo = os.path.join(home, "Projects", "Mono")
            sub = os.path.join(repo, "svc")
            sh = os.path.join(home, "Projects", "Sh")
            cu = os.path.join(home, "Projects", "Cu")
            for r in (plain, sub, sh, cu):
                os.makedirs(r)
            os.makedirs(os.path.join(repo, ".git"))
            os.makedirs(claude)
            _w(os.path.join(claude, "settings.json"), "{}")
            cfg_file = os.path.join(d, "config.toml")
            _w(cfg_file, (
                "[paths]\n"
                f'claude_home = "{claude}"\n'
                f'shared_stores_dir = "{os.path.join(d, "shared")}"\n'
                f'global_store = "{os.path.join(claude, "projects", scope_slug("~"), "memory")}"\n'
                "[[scopes]]\nname = \"plain\"\n" + f'root = "{plain}"\n'
                "[[scopes]]\nname = \"mono\"\n" + f'root = "{sub}"\n'
                "[[scopes]]\nname = \"sh\"\nshared_store = true\n" + f'root = "{sh}"\n'
                "[[scopes]]\nname = \"cu\"\n" + f'root = "{cu}"\nstore = "{os.path.join(d, "custom")}"\n'
            ))
            os.environ["SESSION_NOTES_CONFIG"] = cfg_file
            reload_config()
            stores = {s["name"]: s["store"] for s in _cfg()["scopes"]}
            plain_resume = os.path.join(stores["plain"], "RESUME.md")
            plain_mem = os.path.join(stores["plain"], "MEMORY.md")

            # --- gap 1: RESUME.md that no CLAUDE.md imports ---
            check(scope_resume_findings() == [], "resume finding: silent with no RESUME.md")
            _w(plain_resume, "   \n")
            check(scope_resume_findings() == [], "resume finding: silent for an empty (whitespace-only) RESUME.md")
            _w(plain_resume, "# where we left off\n")
            got = scope_resume_findings()
            check(len(got) == 1 and "RESUME NOT LOADED plain" in got[0] and f"`@{_display(plain_resume)}`" in got[0]
                  and _display(os.path.join(plain, "CLAUDE.md")) in got[0],
                  "resume finding: fires for a plain scope, naming the exact @import line and the CLAUDE.md")
            _w(os.path.join(plain, "CLAUDE.md"), f"# plain\n@{plain_resume}\n")
            check(scope_resume_findings() == [], "resume finding: silent once the scope's CLAUDE.md imports it")
            os.remove(os.path.join(plain, "CLAUDE.md"))
            _w(os.path.join(stores["sh"], "RESUME.md"), "# r\n")
            check(not any("RESUME NOT LOADED sh" in g for g in scope_resume_findings()),
                  "resume finding: a shared scope is left to shared_store_findings")
            os.remove(os.path.join(stores["sh"], "RESUME.md"))
            _w(plain_resume, "# where we left off\n")

            # --- gap 2: a natively loaded MEMORY.md that the native load cuts ---
            _w(plain_mem, "".join(f"- line {i}\n" for i in range(250)))
            got = native_cut_findings()
            check(len(got) == 1 and "200 of 250 lines load natively" in got[0] and "@import it by the native path" in got[0]
                  and f"`@{_display(plain_mem)}`" in got[0],
                  "native cut finding: fires for a 250-line MEMORY.md, naming N of M lines and the native path")
            _w(plain_mem, "- short\n" * 20)
            check(native_cut_findings() == [], "native cut finding: silent when the whole file loads")
            _w(plain_mem, "x" * (NATIVE_AUTO_MEMORY_CAP + 500) + "\n")
            got = native_cut_findings()
            check(len(got) == 1 and "NATIVE CUT" in got[0], "native cut finding: fires past the character cap too")
            _w(plain_mem, "- one\r\n- two\r\n- three\r\n")
            check(native_cut_findings() == [], "native cut finding: silent for a CRLF file that loads in full")
            _w(plain_mem, "".join(f"- line {i}\r\n" for i in range(250)))
            got = native_cut_findings()
            check(len(got) == 1 and "200 of 250 lines load natively" in got[0] and "cut part way" not in got[0],
                  "native cut finding: a CRLF file past 200 lines counts the same lines as an LF one")
            _w(plain_mem, ("y" * 199 + "\n") * 126)
            got = native_cut_findings()
            check(len(got) == 1 and "124 of 126 lines load natively (line 125 is cut part way)" in got[0],
                  "native cut finding: a cut inside a line by the char cap reports the whole lines and the cut one")
            _w(plain_mem, "z" * 30_000)
            got = native_cut_findings()
            check(len(got) == 1 and "0 of 1 lines load natively (line 1 is cut part way)" in got[0],
                  "native cut finding: one line past the char cap is not reported as loaded")
            _w(plain_mem, "- a\x0b- b\x85- c\u2028- d\n")
            check(native_cut_findings() == [], "native cut finding: only a newline splits a line")
            _w(plain_mem, "".join(f"- line {i}\n" for i in range(250)))
            _w(os.path.join(claude, "settings.json"), '{"autoMemoryEnabled": false}')
            check(native_cut_findings() == [], "native cut finding: silent with auto memory off (nothing loads natively)")
            _w(os.path.join(claude, "settings.json"), "{}")
            _w(os.path.join(plain, "CLAUDE.md"), f"# plain\n@{plain_mem}\n")
            check(native_cut_findings() == [], "native cut finding: silent when the file is @imported by the native path (loads once, in full)")
            os.remove(os.path.join(plain, "CLAUDE.md"))

            # --- gap 3: a MEMORY.md that nothing loads ---
            mono_mem = os.path.join(stores["mono"], "MEMORY.md")
            _w(mono_mem, "# mono index\n")
            got = scope_memory_unreached_findings()
            native = native_memory_path(sub)
            check(len(got) == 1 and "MEMORY NOT LOADED mono" in got[0] and _display(mono_mem) in got[0]
                  and _display(native) in got[0] and native != mono_mem and "make the repo root the scope root" in got[0],
                  "unreached finding: fires for a scope root inside a git repo, naming both paths")
            check(not any("plain" in g or "MEMORY NOT LOADED sh" in g or "MEMORY NOT LOADED cu" in g for g in got),
                  "unreached finding: silent for a plain scope whose store IS the native path (and shared / custom scopes)")
            _w(os.path.join(stores["sh"], "MEMORY.md"), "# s\n")
            _w(os.path.join(stores["cu"], "MEMORY.md"), "# c\n")
            check(len(scope_memory_unreached_findings()) == 1, "unreached finding: shared and custom-store scopes stay silent")
            mono_only = lambda: [g for g in scope_memory_unreached_findings() if "MEMORY NOT LOADED mono" in g]  # noqa: E731
            got = mono_only()
            check(len(got) == 1 and "inside the git repo" in got[0] and "autoMemoryDirectory" not in got[0]
                  and "claude_home" not in got[0], "unreached cause: a git repo above the scope root is named as the cause")
            _w(os.path.join(claude, "settings.json"), json.dumps({"autoMemoryDirectory": os.path.join(d, "elsewhere")}))
            got = mono_only()
            check(len(got) == 1 and "an autoMemoryDirectory setting points it there" in got[0] and "git repo" not in got[0]
                  and f"`@{_display(mono_mem)}`" in got[0], "unreached cause: a user-level autoMemoryDirectory is named, the @import fix stays")
            _w(os.path.join(claude, "settings.json"), "{}")
            other_cfg = os.path.join(d, "other-claude")
            CONFIG_DIR_OVERRIDE = other_cfg
            got = mono_only()
            CONFIG_DIR_OVERRIDE = claude
            check(len(got) == 1 and "is not paths.claude_home" in got[0] and "set [paths] claude_home" in got[0]
                  and "git repo" not in got[0] and f"`@{_display(mono_mem)}`" in got[0],
                  "unreached cause: a config dir other than paths.claude_home is named, the @import fix stays")
            second = os.path.join(d, "second-login")
            os.makedirs(second)
            os.symlink(os.path.join(claude, "projects"), os.path.join(second, "projects"))
            CONFIG_DIR_OVERRIDE = second
            got = mono_only()
            CONFIG_DIR_OVERRIDE = claude
            check(len(got) == 1 and "inside the git repo" in got[0] and "claude_home" not in got[0],
                  "unreached cause: a second login whose projects/ is a symlink to claude_home's is not blamed, the repo is")
            _w(os.path.join(claude, "settings.json"), '{"autoMemoryEnabled": false}')
            check(scope_memory_unreached_findings() == [], "unreached finding: silent with auto memory off")
            _w(os.path.join(claude, "settings.json"), "{}")
            _w(os.path.join(sub, "CLAUDE.md"), f"# mono\n@{mono_mem}\n")
            check(scope_memory_unreached_findings() == [], "unreached finding: silent once the scope's CLAUDE.md imports it")
            os.remove(os.path.join(sub, "CLAUDE.md"))

            # --- the findings reach `check`, and write nothing ---
            os.remove(plain_mem)

            def listing():
                return {(os.path.join(r, f), os.stat(os.path.join(r, f)).st_size, os.stat(os.path.join(r, f)).st_mtime_ns)
                        for r, _, fs in os.walk(d) for f in fs}
            before = listing()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = check_mode()
            out = buf.getvalue()
            check(rc == 1 and "RESUME NOT LOADED plain" in out and "MEMORY NOT LOADED mono" in out,
                  "check: prints the new findings and exits 1")
            check(before and listing() == before,
                  "install checks: nothing is written, moved or touched by the findings (same files, sizes, mtimes)")

            # --- #264 N1-N3: old-name finding ---
            import shared_store
            odd = os.path.join(home, "Projects", "my_odd")
            os.makedirs(odd)
            nc = notes_config
            _w(cfg_file, open(cfg_file).read() + "[[scopes]]\nname = \"odd\"\n" + f'root = "{odd}"\n'
                   + "[[scopes]]\nname = \"oddsh\"\nshared_store = true\n"
                   + f'root = "{os.path.join(home, "Projects", "my_sh")}"\n')
            os.makedirs(os.path.join(home, "Projects", "my_sh"))
            reload_config()
            old_odd = os.path.join(claude, "projects", nc.encode_project_dir(odd), "memory")
            for n in ("MEMORY.md", "RESUME.md"):
                _w(os.path.join(old_odd, n), "# x\n")
            got = [g for g in old_name_claude_store_findings() if "OLD STORE NAME odd:" in g]
            check(len(got) == 1 and "MEMORY.md, RESUME.md are in" in got[0],
                  "old-name wording: several files read 'are in'")
            os.remove(os.path.join(old_odd, "RESUME.md"))
            got = [g for g in old_name_claude_store_findings() if "OLD STORE NAME odd:" in g]
            check(len(got) == 1 and "MEMORY.md is in" in got[0], "old-name wording: one file reads 'is in'")
            # the manifest the config points at is not a file to move
            man = os.path.join(old_odd, "reflect-scope.md")
            _w(man, "# m\n")
            _w(cfg_file, open(cfg_file).read().replace(f'root = "{odd}"\n', f'root = "{odd}"\nmanifest = "{man}"\n', 1))
            reload_config()
            got = [g for g in old_name_claude_store_findings() if "OLD STORE NAME odd:" in g]
            check(len(got) == 1 and "MEMORY.md is in" in got[0] and "reflect-scope.md is" not in got[0]
                  and "reflect-scope.md," not in got[0] and "Leave reflect-scope.md where it is" in got[0],
                  "old-name finding: the config's manifest file is left out of 'move the files' and named as the one to leave")
            os.remove(os.path.join(old_odd, "MEMORY.md"))
            check(not [g for g in old_name_claude_store_findings() if "OLD STORE NAME odd:" in g],
                  "old-name finding: silent when only the manifest is left in the old folder")
            # a shared scope already migrated stays silent; unmigrated still fires
            old_sh = os.path.join(claude, "projects", nc.encode_project_dir(os.path.join(home, "Projects", "my_sh")), "memory")
            _w(os.path.join(old_sh, "MEMORY.md"), "# x\n")
            check(any("OLD STORE NAME oddsh" in g for g in old_name_claude_store_findings()),
                  "old-name finding: a shared scope not yet migrated still fires")
            sh_store = [s for s in _cfg()["scopes"] if s["name"] == "oddsh"][0]["store"]
            _w(os.path.join(sh_store, shared_store.MIGRATION_MANIFEST), "migrated\n")
            check(shared_store._read_migration_manifest(sh_store) is not None
                  and not any("OLD STORE NAME oddsh" in g for g in old_name_claude_store_findings()),
                  "old-name finding: silent for a shared scope that is already migrated")
            import subprocess
            # Codex mode reports it too (the finding is about a Claude store)
            env = dict(os.environ, HOME=home, SESSION_NOTES_CONFIG=cfg_file, PATH="/usr/bin:/bin:" + os.environ.get("PATH", ""))
            env.pop("CLAUDE_CONFIG_DIR", None)
            _w(os.path.join(old_odd, "MEMORY.md"), "# x\n")
            p = subprocess.run([sys.executable, os.path.abspath(__file__), "--agent", "codex", "check"],
                               capture_output=True, text=True, env=env)
            check("OLD STORE NAME odd" in p.stdout and "Claude" in p.stdout,
                  "old-name finding: `--agent codex check` reports it, saying Claude")
    finally:
        HOME, CONFIG_DIR_OVERRIDE, SCOPES = saved[0], saved[1], saved[2]
        for k, v in (("SESSION_NOTES_CONFIG", saved[3]), ("CLAUDE_CODE_DISABLE_AUTO_MEMORY", saved[4]),
                     ("CLAUDE_CONFIG_DIR", saved[5])):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        reload_config()


def selftest():
    ok = True

    def check(cond, msg):
        nonlocal ok
        status = "PASS" if cond else "FAIL"
        if not cond:
            ok = False
        print(f"  [{status}] {msg}")

    global HOME, CONFIG_DIR_OVERRIDE, SCOPES, BUDGETS, TOTAL_LIMIT, WARN_AT
    orig_home, orig_cfg = HOME, CONFIG_DIR_OVERRIDE
    orig_scopes, orig_budgets = SCOPES, dict(BUDGETS)
    orig_total, orig_warn = TOTAL_LIMIT, WARN_AT
    orig_env_disable = os.environ.pop("CLAUDE_CODE_DISABLE_AUTO_MEMORY", None)
    orig_env_cfgdir = os.environ.pop("CLAUDE_CONFIG_DIR", None)
    orig_env_config = os.environ.get("SESSION_NOTES_CONFIG")

    try:
        with tempfile.TemporaryDirectory() as d:
            tmp_home = Path(d) / "home"
            tmp_home.mkdir()
            HOME = str(tmp_home)
            CONFIG_DIR_OVERRIDE = str(tmp_home / ".claude")

            # --- Build a small fake boot tree ---
            # Slugs are derived from the REAL scope_slug() function (not hand-rolled) so
            # the fixture stays honest about what native_memory_path() will compute.
            global_slug = scope_slug("~")
            widget_root = tmp_home / "Projects" / "Widget"
            widget_slug = scope_slug(str(widget_root))
            global_claude = tmp_home / ".claude" / "CLAUDE.md"
            global_store_dir = tmp_home / ".claude" / "projects" / global_slug / "memory"
            global_mem = global_store_dir / "MEMORY.md"
            global_resume = global_store_dir / "RESUME.md"
            scope_claude = widget_root / "CLAUDE.md"
            scope_mem = tmp_home / ".claude" / "projects" / widget_slug / "memory" / "MEMORY.md"

            _write(global_claude, f"# global\n@{global_mem}\n@{global_resume}\n")
            _write(global_mem, "x" * 50)
            _write(global_resume, "y" * 20)
            _write(scope_claude, f"# scope\n@{scope_mem}\n")
            _write(scope_mem, "z" * 30)
            _write(tmp_home / ".claude" / "settings.json", "{}")

            # Scopes and budgets come from a real (temp) config, so the
            # config-to-budget mapping is exercised end to end. The scope's store is
            # left empty so notes_config derives it, which must land on the same
            # path native auto memory reads (the double-load cases below rely on it).
            cfg_file = Path(d) / "config.toml"
            _write(cfg_file, (
                "[paths]\n"
                f'claude_home = "{tmp_home / ".claude"}"\n'
                f'global_store = "{global_store_dir}"\n'
                "[budgets]\n"
                "global_index_bytes = 100\n"
                "scope_index_bytes = 100\n"
                "resume_bytes = 100\n"
                "claude_md_bytes = 1000\n"
                "[[scopes]]\n"
                'name = "widget"\n'
                f'root = "{widget_root}"\n'
            ))
            os.environ["SESSION_NOTES_CONFIG"] = str(cfg_file)
            reload_config()
            SCOPES = None
            BUDGETS = {}
            TOTAL_LIMIT = 150_000
            WARN_AT = 145_000

            # --- config mapping ---
            check(scope_roots() == ["~", str(widget_root)],
                  "scope_roots(): '~' plus each configured scope root")
            table = budget_table()
            check(table.get(str(global_mem)) == 100, "global MEMORY.md budget comes from global_index_bytes")
            check(table.get(str(scope_mem)) == 100, "scope MEMORY.md budget comes from scope_index_bytes (derived store)")
            check(table.get(str(global_resume)) == 100, "RESUME.md budget comes from resume_bytes")
            check(table.get(str(scope_claude)) == 1000, "scope CLAUDE.md budget comes from claude_md_bytes")
            check(table.get(str(global_claude)) == 1000, "global CLAUDE.md budget comes from claude_md_bytes")
            BUDGETS[str(global_resume)] = 7
            check(budget_for(str(global_resume)) == 7, "a BUDGETS override wins over the config-derived entry")
            del BUDGETS[str(global_resume)]
            bf_file = Path(d) / "config-bf.toml"
            _write(bf_file, cfg_file.read_text() + (
                "[[budget_file]]\n"
                f'path = "{global_mem}"\n'
                "bytes = 555\n"
                "[[budget_file]]\n"
                f'path = "{Path(d) / "extra.md"}"\n'
                "bytes = 66\n"))
            os.environ["SESSION_NOTES_CONFIG"] = str(bf_file)
            reload_config()
            table = budget_table()
            check(table.get(str(global_mem)) == 555, "a [[budget_file]] entry wins over the per-kind default")
            check(table.get(str(Path(d) / "extra.md")) == 66, "a [[budget_file]] entry can budget a file no kind covers")
            check(table.get(str(scope_mem)) == 100, "files without a [[budget_file]] entry keep the per-kind default")
            BUDGETS[str(global_mem)] = 9
            check(budget_for(str(global_mem)) == 9, "a BUDGETS override still wins over [[budget_file]]")
            del BUDGETS[str(global_mem)]
            os.environ["SESSION_NOTES_CONFIG"] = str(cfg_file)
            reload_config()

            # --- resolve_imports: basic + recursive ---
            order = resolve_imports(str(global_claude))
            check(str(global_claude) in order, "resolve_imports includes the root file")
            check(str(global_mem) in order, "resolve_imports follows an @import")
            check(str(global_resume) in order, "resolve_imports follows a second @import")

            # --- resolve_imports: cycle/dedup guard ---
            a = tmp_home / "a.md"
            b = tmp_home / "b.md"
            _write(a, f"@{b}\n")
            _write(b, f"@{a}\n")  # cycle back to a
            order2 = resolve_imports(str(a))
            check(order2.count(str(a)) == 1, "cyclic imports don't infinite-loop or double-count")
            check(str(b) in order2, "cyclic imports still resolve the other side once")

            # --- resolve_imports: an @-line inside a fenced code block is NOT an import ---
            fenced = tmp_home / "fenced.md"
            real_target = tmp_home / "real_target.md"
            _write(real_target, "q" * 5)
            fenced_text = (
                "# doc\n\n"
                "Example usage:\n"
                "```bash\n"
                f"@{tmp_home / 'not_a_real_import.md'}\n"
                "```\n\n"
                f"@{real_target}\n"  # this one IS a real import, outside the fence
            )
            _write(fenced, fenced_text)
            order_fence = resolve_imports(str(fenced))
            check(
                str(tmp_home / "not_a_real_import.md") not in order_fence,
                "an @-line inside a fenced code block is skipped, not followed",
            )
            check(
                str(real_target) in order_fence,
                "an @-line outside the fence is still followed as a real import",
            )

            # --- boot_files_for_scope: global-only for '~' ---
            root_files = boot_files_for_scope("~")
            check(str(global_claude) in root_files, "~ scope includes global CLAUDE.md")
            check(str(scope_claude) not in root_files, "~ scope excludes an unrelated scope's CLAUDE.md")

            # --- boot_files_for_scope: nested scope pulls in global + its own chain ---
            widget_files = boot_files_for_scope(str(widget_root))
            check(str(global_claude) in widget_files, "nested scope still includes global CLAUDE.md")
            check(str(scope_claude) in widget_files, "nested scope includes its own CLAUDE.md")
            check(str(scope_mem) in widget_files, "nested scope resolves its own @import")

            # --- ~/CLAUDE.md is budgeted, and an inline @import is followed ---
            inline_target = tmp_home / "inline_target.md"
            _write(inline_target, "i" * 30)
            home_claude = tmp_home / "CLAUDE.md"
            # Relative on purpose: an unescaped space ends an inline import (as in Claude Code), so an
            # absolute path would break this row whenever TMPDIR contains one.
            _write(home_claude, f"# home\nSee @{inline_target.name} for details.\nmail " + "a" + "@" + "b.com\n")
            home_files = boot_files_for_scope(str(widget_root))
            check(str(home_claude) in home_files,
                  "~/CLAUDE.md is part of every scope's boot set")
            check(str(inline_target) in home_files,
                  "an inline mid-sentence @import is followed")
            check(str(tmp_home / "b.com") not in home_files, "an email address is not an import")
            home_claude.unlink()

            # --- boot_files_for_scope: HOME level's .claude/CLAUDE.md is the global file
            # already in `chain`, never appended (and counted) a second time ---
            check(
                root_files.count(str(global_claude)) == 1,
                "HOME level's .claude/CLAUDE.md is not double-counted against the global CLAUDE.md",
            )

            # --- boot_files_for_scope: a scope whose ONLY CLAUDE.md lives at
            # .claude/CLAUDE.md (a project that keeps its CLAUDE.md gitignored) is still
            # read. Without this, such a scope measures as if its store were never
            # imported at all. ---
            dotclaude_scope = tmp_home / "Projects" / "DotOnly"
            dotclaude_claude = dotclaude_scope / ".claude" / "CLAUDE.md"
            dotclaude_store = (
                tmp_home / ".claude" / "projects" / scope_slug(str(dotclaude_scope)) / "memory" / "MEMORY.md"
            )
            _write(dotclaude_claude, f"# dotclaude\n@{dotclaude_store}\n")
            _write(dotclaude_store, "d" * 40)

            dotonly_files = boot_files_for_scope(str(dotclaude_scope))
            check(
                str(dotclaude_claude) in dotonly_files,
                "boot_files_for_scope reads a scope's .claude/CLAUDE.md",
            )
            check(
                str(dotclaude_store) in dotonly_files,
                "boot_files_for_scope follows an @import reached only via a .claude/CLAUDE.md",
            )

            rep_dotonly = scope_report(str(dotclaude_scope))
            store_entries = [e for e in rep_dotonly["entries"] if e["path"] == str(dotclaude_store)]
            check(
                len(store_entries) == 1 and rep_dotonly["total"] >= char_count(dotclaude_store),
                "the .claude/CLAUDE.md's @import target is counted in the scope total",
            )

            # --- discovered_claude_mds: also sees a bare .claude/CLAUDE.md, not just
            # <dir>/CLAUDE.md (consistent with boot_files_for_scope above), but still
            # never recurses INTO .claude (a file under .claude/worktrees/... is not
            # found) ---
            unlisted_dotclaude = tmp_home / "Projects" / "UnlistedDot" / ".claude" / "CLAUDE.md"
            _write(unlisted_dotclaude, "# unlisted dotclaude\n")
            scratch_in_dotclaude = (
                tmp_home / "Projects" / "UnlistedDot" / ".claude" / "worktrees" / "wt1" / "CLAUDE.md"
            )
            _write(scratch_in_dotclaude, "# should not be swept\n")
            found_paths = discovered_claude_mds()
            check(
                str(unlisted_dotclaude) in found_paths,
                "discovered_claude_mds also finds a project's bare .claude/CLAUDE.md",
            )
            check(
                str(scratch_in_dotclaude) not in found_paths,
                "discovered_claude_mds does not recurse into .claude (worktree/scratch dirs inside it are not swept)",
            )
            check(
                str(global_claude) not in found_paths,
                "discovered_claude_mds (sweep roots under ~/Projects) never reports the global CLAUDE.md",
            )
            shutil.rmtree(tmp_home / "Projects" / "UnlistedDot")
            shutil.rmtree(dotclaude_scope)

            # --- budget_for ---
            check(budget_for(str(global_mem)) == 100, "budget_for matches an exact real path")
            check(budget_for(str(tmp_home / "nope.md")) is None, "budget_for returns None for an unbudgeted file")

            # --- Dedup: a file @imported into EVERY scope's chain (here the global
            # RESUME.md) is over budget in BOTH the "~" and the widget scope's entries
            # (positive control that the duplicate exists before any dedup), but
            # file_violations(), the one source check_mode() consumes, reports it
            # exactly once ---
            _write(global_resume, "y" * 200)  # over its 100-char resume_bytes budget
            dup_count = sum(
                1
                for rep in all_scope_reports()
                for e in rep["entries"]
                if e["path"] == str(global_resume) and e["budget"] is not None and e["chars"] > e["budget"]
            )
            check(
                dup_count >= 2,
                "positive control: an over-budget global file is counted by >=2 scopes before dedup",
            )
            # Looked up via globals() so this assertion reports FAIL (not a NameError
            # crash) if the function is ever removed.
            fv = globals().get("file_violations")
            dedup_matches = [v for v in fv() if v[0] == str(global_resume)] if fv else []
            check(
                len(dedup_matches) == 1,
                "file_violations() reports a global over-budget file exactly once",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_dedup = check_mode()
            printed = buf.getvalue().splitlines()
            check(
                rc_dedup == 1
                and sum(1 for ln in printed if _display(str(global_resume)) in ln) == 1,
                "check_mode()'s printed output names the global over-budget file exactly once",
            )
            _write(global_resume, "y" * 20)  # restore

            # --- is_auto_memory_enabled: default True, explicit False, env override ---
            check(is_auto_memory_enabled() is True, "auto memory defaults on with empty settings")
            _write(tmp_home / ".claude" / "settings.json", '{"autoMemoryEnabled": false}')
            check(is_auto_memory_enabled() is False, "autoMemoryEnabled: false is honored")
            _write(tmp_home / ".claude" / "settings.json", "{}")

            # Env var: only "1"/"true"/"yes" (case-insensitive) disable; anything else
            # (e.g. "0", "false", an unrelated truthy-looking string) does NOT.
            for v in ("1", "true", "TRUE", "yes", "Yes"):
                os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = v
                check(is_auto_memory_enabled() is False, f"env value {v!r} disables auto memory")
            for v in ("0", "false", "no", "banana"):
                os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = v
                check(is_auto_memory_enabled() is True, f"env value {v!r} does NOT disable auto memory")
            del os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"]

            # --- <config>/settings.local.json is NOT a user-level source (measured on 2.1.322) ---
            _write(tmp_home / ".claude" / "settings.json", '{"autoMemoryEnabled": true}')
            _write(tmp_home / ".claude" / "settings.local.json", '{"autoMemoryEnabled": false}')
            check(
                is_auto_memory_enabled() is True,
                "settings.local.json's autoMemoryEnabled does NOT override settings.json's (user level)",
            )
            _write(tmp_home / ".claude" / "settings.json", '{"autoMemoryEnabled": false}')
            _write(tmp_home / ".claude" / "settings.local.json", '{"autoMemoryEnabled": true}')
            check(
                is_auto_memory_enabled() is False,
                "settings.local.json can NOT override settings.json back to enabled (user level)",
            )
            os.remove(tmp_home / ".claude" / "settings.local.json")
            _write(tmp_home / ".claude" / "settings.json", "{}")

            # --- a scope's own .claude settings override the user-level autoMemoryEnabled ---
            nat_root = "~/Projects/NativeScope"
            nat_dir = tmp_home / "Projects" / "NativeScope"
            _write(nat_dir / "CLAUDE.md", "# no memory import: native auto memory loads it\n")
            nat_mem = Path(native_memory_path(nat_root))
            _write(nat_mem, "- [x](x.md) one memory\n")
            _write(tmp_home / ".claude" / "settings.json", '{"autoMemoryEnabled": false}')
            check(is_auto_memory_enabled(nat_root) is False, "no project setting: the user-level false applies")
            rep_off = scope_report(nat_root)
            check(not any(os.path.realpath(e["path"]) == os.path.realpath(nat_mem) for e in rep_off["entries"]),
                  "auto memory off: an un-imported store is not counted as loading")
            _write(nat_dir / ".claude" / "settings.json", '{"autoMemoryEnabled": true}')
            check(is_auto_memory_enabled(nat_root) is True, "a project's autoMemoryEnabled: true overrides the user's false")
            check(is_auto_memory_enabled() is False, "...for that project only: user-wide stays off")
            rep_on = scope_report(nat_root)
            native_entries = [e for e in rep_on["entries"] if e.get("native")]
            check(len(native_entries) == 1 and os.path.realpath(native_entries[0]["path"]) == os.path.realpath(nat_mem),
                  "auto memory on and not @imported: the natively loaded MEMORY.md is in the boot set")
            check(rep_on["total"] == rep_off["total"] + char_count(nat_mem), "...and counted in the scope total")
            check(not rep_on["double_load"], "...and not reported as a double load")
            _write(nat_dir / ".claude" / "settings.local.json", '{"autoMemoryEnabled": false}')
            check(is_auto_memory_enabled(nat_root) is False, "a project's settings.local.json overrides its settings.json")
            _write(tmp_home / ".claude" / "settings.json", "{}")

            # --- native load stops at 200 lines even when the file is far under the char cap ---
            long_idx = tmp_home / "long_index.md"
            _write(long_idx, "".join("- line %d\n" % i for i in range(300)))
            first200 = "".join("- line %d\n" % i for i in range(200))
            check(native_load_chars(long_idx) == len(first200), "native load counts the first 200 lines only")

            # --- double-load: native store IS the @import'd scope memory file ---
            native_widget = Path(native_memory_path(str(widget_root)))
            check(native_widget == scope_mem, "native memory path for the scope matches the @import target (positive control setup)")

            rep = scope_report(str(widget_root))
            check(str(scope_mem) not in rep["double_load"],
                  "identical path strings: the native store is NOT a double load (loads once as the import)")
            single_count_total = sum(e["chars"] for e in rep["entries"])
            check(
                rep["total"] == single_count_total and str(scope_mem) in rep["imported_native"],
                "identical path strings: the file's chars are counted once in the scope total",
            )

            # Now disable auto memory and confirm the double no longer applies.
            _write(tmp_home / ".claude" / "settings.json", '{"autoMemoryEnabled": false}')
            rep2 = scope_report(str(widget_root))
            check(not rep2["double_load"], "double-load cleared when autoMemoryEnabled is false")
            check(
                rep2["total"] == sum(e["chars"] for e in rep2["entries"]),
                "total drops to single-count when auto memory is off",
            )
            _write(tmp_home / ".claude" / "settings.json", "{}")

            # --- double-load is CAPPED at NATIVE_AUTO_MEMORY_CAP, not counted at full size ---
            orig_cap = NATIVE_AUTO_MEMORY_CAP
            globals()["NATIVE_AUTO_MEMORY_CAP"] = 40  # tiny cap for the test
            try:
                _write(scope_mem, "w" * 200)  # real size (200) is well over the 40-char cap
                rep_cap = scope_report(str(widget_root))
                check(
                    str(scope_mem) not in rep_cap["double_load"],
                    "over-cap file imported by the native path is still not a double load",
                )
                single_count_total_cap = sum(e["chars"] for e in rep_cap["entries"])
                check(
                    rep_cap["total"] == single_count_total_cap and single_count_total_cap >= 200,
                    "over-cap import loads once, full: the scope total holds the full 200 chars, not the 40-char cap",
                )
            finally:
                globals()["NATIVE_AUTO_MEMORY_CAP"] = orig_cap
                _write(scope_mem, "z" * 30)  # restore

            # --- default auto memory (measured on 2.1.322): settings sources, git root, path strings ---
            cfg_dir_path = tmp_home / ".claude"
            home_local = cfg_dir_path / "settings.local.json"
            # Fact 1: <config>/settings.local.json does not turn auto memory off in a project folder.
            _write(cfg_dir_path / "settings.json", "{}")
            _write(home_local, '{"autoMemoryEnabled": false}')
            check(is_auto_memory_enabled(str(widget_root)) is True,
                  "fact 1: <config>/settings.local.json false leaves auto memory on in a project folder")
            # Fact 2: the home folder's .claude settings are the PROJECT settings of ~ (both directions).
            check(is_auto_memory_enabled("~") is False,
                  "fact 2: user {} + home-local false => off at ~")
            _write(cfg_dir_path / "settings.json", '{"autoMemoryEnabled": false}')
            _write(home_local, '{"autoMemoryEnabled": true}')
            check(is_auto_memory_enabled("~") is True, "fact 2: user false + home-local true => on at ~")
            check(is_auto_memory_enabled(str(widget_root)) is False,
                  "fact 2: ...while a project folder still gets the user value (off)")
            home_local.unlink()
            alt_cfg = Path(d) / "altcfg"
            alt_cfg.mkdir()
            CONFIG_DIR_OVERRIDE = str(alt_cfg)
            _write(cfg_dir_path / "settings.json", "{}")
            _write(home_local, '{"autoMemoryEnabled": false}')
            check(is_auto_memory_enabled("~") is False,
                  "fact 2: with a SEPARATE config dir, <home>/.claude/settings.local.json still decides at ~")
            home_local.unlink()
            CONFIG_DIR_OVERRIDE = str(cfg_dir_path)

            # Fact 3: the store follows the git repo root; no git is spawned.
            repo = tmp_home / "Projects" / "RepoA"
            (repo / ".git").mkdir(parents=True)
            (repo / "sub" / "deep").mkdir(parents=True)
            repo_native = native_memory_path(str(repo))
            check(repo_native == os.path.join(str(cfg_dir_path), "projects", scope_slug(str(repo)), "memory", "MEMORY.md"),
                  "fact 3: a repo root reads its own slug's store")
            check(native_memory_path(str(repo / "sub" / "deep")) == repo_native,
                  "fact 3: a repo subfolder reads the repo root's store")
            wt = tmp_home / "Projects" / "RepoA-wt"
            wt.mkdir()
            gitdir = repo / ".git" / "worktrees" / "wt1"
            gitdir.mkdir(parents=True)
            _write(gitdir / "commondir", "../..\n")
            _write(wt / ".git", f"gitdir: {gitdir}\n")
            check(native_memory_path(str(wt)) == repo_native,
                  "fact 3: a worktree in a sibling folder reads the main repo's store")
            bad = tmp_home / "Projects" / "BadGit"
            _write(bad / ".git", "gitdir: /nonexistent/for/selftest\n")
            check(native_memory_path(str(bad)) == os.path.join(
                str(cfg_dir_path), "projects", scope_slug(str(bad)), "memory", "MEMORY.md"),
                "fact 3: an unreadable .git falls back to the launch folder")
            plain = tmp_home / "Projects" / "NoRepo"
            plain.mkdir()
            check(native_memory_path(str(plain)) == os.path.join(
                str(cfg_dir_path), "projects", scope_slug(str(plain)), "memory", "MEMORY.md"),
                "fact 3: outside a repo the store is the launch folder's")
            saved_path = os.environ.get("PATH")
            os.environ["PATH"] = "/usr/bin:/bin"
            try:
                check(native_memory_path(str(wt)) == repo_native, "fact 3: resolves the same under PATH=/usr/bin:/bin")
            finally:
                if saved_path is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = saved_path

            # 5a: the home index imported by the native path loads once, full, as the import.
            rep_home = scope_report("~")
            check(str(global_mem) in rep_home["imported_native"] and not rep_home["double_load"],
                  "5a: ~ imports its native index by the same path: once, no double load")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                report_mode()
            check("imported and native: loads once on 2.1.322" in buf.getvalue(),
                  "5a: report mode carries the one-line informational note")

            # 5c: a PROJECT .claude/CLAUDE.md importing its own native index (over 200 lines): once, full.
            p5c = tmp_home / "Projects" / "Proj5c"
            p5c_store = Path(native_memory_path(str(p5c)))
            _write(p5c / ".claude" / "CLAUDE.md", f"# p5c\n@{p5c_store}\n")
            long_text = "".join("- entry %d\n" % i for i in range(300))
            _write(p5c_store, long_text)
            rep5c = scope_report(str(p5c))
            check(str(p5c_store) in rep5c["imported_native"] and not rep5c["double_load"]
                  and sum(e["chars"] for e in rep5c["entries"] if e["path"] == str(p5c_store)) == len(long_text)
                  and rep5c["total"] == sum(e["chars"] for e in rep5c["entries"]),
                  "5c: a project CLAUDE.md import of its own native index loads once, full (300 lines)")

            # 5b: a separate config dir whose projects/ is a symlink: the home index loads TWICE.
            if hasattr(os, "symlink"):
                alt = Path(d) / "altcfg2"
                alt.mkdir()
                os.symlink(str(cfg_dir_path / "projects"), str(alt / "projects"))
                _write(alt / "CLAUDE.md", f"# alt global\n@{global_mem}\n")
                CONFIG_DIR_OVERRIDE = str(alt)
                orig_scopes_5b = SCOPES
                SCOPES = ["~"]
                try:
                    rep5b = scope_report("~")
                    check(len(rep5b["double_load"]) == 1,
                          "5b: symlinked projects/ with an import via the other spelling: double load detected")
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc5b = check_mode()
                    out5b = buf.getvalue()
                    check(rc5b == 1 and "may double-load (measured for a symlinked config dir on 2.1.322)" in out5b
                          and "autoMemoryEnabled" in out5b and "settings.local.json" in out5b,
                          "5b: check fails, names the file and the home-local false remedy")
                    check(rep5b["total"] == sum(e["chars"] for e in rep5b["entries"]) + char_count(global_mem),
                          "5b: both loads are counted")
                    _write(home_local, '{"autoMemoryEnabled": false}')
                    check(check_mode() == 0, "5b: clean after the home-local autoMemoryEnabled false")
                    home_local.unlink()
                    _write(alt / "CLAUDE.md", "# alt global, no import\n")
                    rep_ctl = scope_report("~")
                    check(not rep_ctl["double_load"] and len([e for e in rep_ctl["entries"] if e.get("native")]) == 1,
                          "5b control: without the import there is one native copy")
                finally:
                    SCOPES = orig_scopes_5b
                    CONFIG_DIR_OVERRIDE = str(cfg_dir_path)

            # 5d: a home autoMemoryDirectory (project local file) pointing at the folder ~/.claude/CLAUDE.md imports.
            shared_home = tmp_home / "shared-home"
            _write(shared_home / "MEMORY.md", "- shared home index\n")
            saved_global = global_claude.read_text()
            _write(global_claude, f"# global\n@{shared_home / 'MEMORY.md'}\n")
            _write(home_local, json.dumps({"autoMemoryDirectory": str(shared_home)}))
            rep5d = scope_report("~")
            check(native_memory_path("~") == str(shared_home / "MEMORY.md")
                  and str(shared_home / "MEMORY.md") in rep5d["imported_native"] and not rep5d["double_load"]
                  and all(not e["path"].startswith(str(cfg_dir_path / "projects")) for e in rep5d["entries"]),
                  "5d: home autoMemoryDirectory + import of that folder: once, old home store not loaded")
            home_local.unlink()
            _write(widget_root / ".claude" / "settings.json", json.dumps({"autoMemoryDirectory": str(shared_home)}))
            check(not native_memory_path(str(widget_root)).startswith(str(shared_home)),
                  "5d: autoMemoryDirectory in a project's SHARED settings.json is not honored")
            os.remove(widget_root / ".claude" / "settings.json")
            _write(cfg_dir_path / "settings.json", json.dumps({"autoMemoryDirectory": str(shared_home)}))
            check(native_memory_path(str(widget_root)) == str(shared_home / "MEMORY.md"),
                  "5d: a user-level <config>/settings.json autoMemoryDirectory is honored")
            _write(cfg_dir_path / "settings.json", "{}")
            _write(global_claude, saved_global)

            # Shared global store: the old per-agent home store still read natively beside the shared one.
            gs_cfg = Path(d) / "config-gshared.toml"
            _write(gs_cfg, cfg_file.read_text() + "[global]\nshared = true\n")
            os.environ["SESSION_NOTES_CONFIG"] = str(gs_cfg)
            real_proc_home = os.environ.get("HOME")
            os.environ["HOME"] = str(Path(d) / "prochome")  # the shared store path expands ~ from the process HOME
            reload_config()
            try:
                gs_store = _cfg()["paths"]["global_store"]
                gs_old = os.path.join(_cfg()["paths"]["claude_global_store"], "MEMORY.md")
                check(gs_store.startswith(d) and gs_old.startswith(d),
                      "shared global: fixture paths sit under the sandbox before anything is written")
                if not (gs_store.startswith(d) and gs_old.startswith(d)):
                    raise RuntimeError("refusing to write outside the sandbox")
                gs_old, gs_store_md = Path(gs_old), Path(gs_store) / "MEMORY.md"
                check(gs_store != os.path.dirname(str(gs_old)), "shared global: the shared store differs from the old home store")
                _write(gs_old, "- old home index\n")
                _write(gs_store_md, "- shared index\n")

                def gs_lines():
                    return [ln for ln in global_store_findings() if "auto memory is on at ~" in ln]

                fired = gs_lines()
                check(len(fired) == 1 and "settings-line --scope global" in fired[0],
                      "shared global: old home MEMORY.md + auto memory on + no autoMemoryDirectory is reported")
                _write(home_local, json.dumps({"autoMemoryDirectory": gs_store}))
                check(gs_lines() == [], "shared global: silent once the home autoMemoryDirectory points at the shared store")
                home_local.unlink()
                _write(home_local, '{"autoMemoryEnabled": false}')
                check(gs_lines() == [], "shared global: silent when auto memory is off at ~")
                home_local.unlink()

                # F1: the finding needs the old home store to be the file Claude reads natively at ~.
                saved_override = CONFIG_DIR_OVERRIDE
                try:
                    alt_gs = Path(d) / "alt-gs-config"
                    alt_native = alt_gs / "projects" / scope_slug("~") / "memory"
                    check(str(alt_gs).startswith(d), "F1: fixture config dir sits under the sandbox")
                    CONFIG_DIR_OVERRIDE = str(alt_gs)
                    check(gs_lines() == [],
                          "F1: a config dir whose native home file is absent: silent")
                    _write(alt_native / "MEMORY.md", "- some other native index\n")
                    check(gs_lines() == [],
                          "F1: a native home file that is not the old home store: silent")
                    (alt_native / "MEMORY.md").unlink()
                    alt_native.rmdir()
                    os.symlink(os.path.dirname(str(gs_old)), str(alt_native))
                    check(len(gs_lines()) == 1,
                          "F1: the old home store reached as the native home file: still fires")
                finally:
                    CONFIG_DIR_OVERRIDE = saved_override
                # A custom [paths] global_store with a MEMORY.md and nothing at the native home path.
                custom_gs = Path(d) / "custom-global"
                custom_cfg = Path(d) / "config-gcustom.toml"
                custom_text = gs_cfg.read_text().replace(f'global_store = "{global_store_dir}"',
                                                         f'global_store = "{custom_gs}"')
                check(str(custom_gs) in custom_text, "F1: the custom global_store line was substituted")
                _write(custom_cfg, custom_text)
                _write(custom_gs / "MEMORY.md", "- custom store index\n")
                native_aside = Path(str(global_mem) + ".aside")
                global_mem.rename(native_aside)  # nothing at the native home path while this runs
                try:
                    os.environ["SESSION_NOTES_CONFIG"] = str(custom_cfg)
                    reload_config()
                    check(_cfg()["paths"]["claude_global_store"] == str(custom_gs)
                          and not os.path.isfile(native_memory_path("~"))
                          and gs_lines() == [],
                          "F1: custom global_store with a MEMORY.md, nothing at the native home path: silent")
                finally:
                    native_aside.rename(global_mem)
                    os.environ["SESSION_NOTES_CONFIG"] = str(gs_cfg)
                    reload_config()

                # F2: a relative autoMemoryDirectory is anchored; a blank project value defers to the user value.
                _write(home_local, json.dumps({"autoMemoryDirectory": "rel/dir"}))
                check(_auto_memory_directory("~") == os.path.join(HOME, "rel", "dir"),
                      "F2: a relative project autoMemoryDirectory resolves against the project root")
                home_local.unlink()
                _write(Path(_config_dir()) / "settings.json", json.dumps({"autoMemoryDirectory": "rel/user"}))
                check(_auto_memory_directory("~") == os.path.join(HOME, "rel", "user"),
                      "F2: a relative user-level autoMemoryDirectory resolves against the home folder")
                check(_auto_memory_directory(str(widget_root)) == os.path.join(HOME, "rel", "user"),
                      "F2: the user-level relative value is anchored at home even for another root")
                _write(widget_root / ".claude" / "settings.local.json", json.dumps({"autoMemoryDirectory": "p/dir"}))
                check(_auto_memory_directory(str(widget_root)) == os.path.join(str(widget_root), "p", "dir"),
                      "F2: a relative project value is anchored at that project's root")
                _write(widget_root / ".claude" / "settings.local.json", json.dumps({"autoMemoryDirectory": "   "}))
                check(_auto_memory_directory(str(widget_root)) == os.path.join(HOME, "rel", "user"),
                      "F2: a whitespace-only project value falls through to the user value")
                _write(widget_root / ".claude" / "settings.local.json", json.dumps({"autoMemoryDirectory": ""}))
                check(_auto_memory_directory(str(widget_root)) == os.path.join(HOME, "rel", "user"),
                      "F2: an empty project value falls through to the user value")
                os.remove(widget_root / ".claude" / "settings.local.json")
                _write(Path(_config_dir()) / "settings.json", "{}")
            finally:
                if real_proc_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = real_proc_home
                os.environ["SESSION_NOTES_CONFIG"] = str(cfg_file)
                reload_config()
            check([ln for ln in global_store_findings() if "auto memory is on at ~" in ln] == [],
                  "shared global: silent without [global] shared")

            # --- positive control: over-budget file is flagged ---
            _write(scope_mem, "z" * 500)  # now over its 100-char budget
            rep3 = scope_report(str(widget_root))
            over_entries = [e for e in rep3["entries"] if e["path"] == str(scope_mem)]
            check(len(over_entries) == 1 and over_entries[0]["chars"] > over_entries[0]["budget"],
                  "positive control: an over-budget file is measured over its budget")
            _write(scope_mem, "z" * 30)  # restore

            # --- check_mode / report_mode: clean vs dirty (positive control) ---
            check(check_mode() == 0, "check exits 0 clean (silent) on an in-budget tree")

            _write(scope_mem, "z" * 500)  # positive control: force a violation
            rc = check_mode()
            check(rc == 1, "check exits 1 when a file is over its budget (positive control)")
            _write(scope_mem, "z" * 30)

            rc_report = report_mode()
            check(rc_report == 0, "report_mode runs cleanly (exit 0) over the fake tree")

            # --- check-file, incl. --as ---
            # (named ok1, not ok: rebinding `ok` here would reset the selftest's own
            # pass/fail flag and hide every earlier FAIL behind a final PASS)
            ok1, msg = check_file(str(global_mem))
            check(ok1 and msg is None, "check_file: in-budget file is ok, silent")

            tmp_probe = Path(d) / "probe.md"
            _write(tmp_probe, "x" * 500)  # content of an unrelated temp file
            ok2, msg2 = check_file(str(tmp_probe))
            check(ok2, "check_file: a path with no known budget is ok (no budget = pass)")

            ok3, msg3 = check_file(str(tmp_probe), as_path=str(global_mem))
            check(not ok3 and msg3 is not None,
                  "check_file --as: staged content checked against a DIFFERENT real path's budget (positive control)")

            ok4, msg4 = check_file(str(a), as_path=str(global_mem))
            check(ok4, "check_file --as: small staged content under the target's budget passes")

            check(check_file_mode(str(tmp_probe), str(global_mem)) == 1,
                  "check_file_mode --as exits 1 on an over-budget staged blob")
            check(check_file_mode(str(a), str(global_mem)) == 0,
                  "check_file_mode --as exits 0 on an in-budget staged blob")

            # --- main(): a crash in dispatch returns 2, never masquerades as exit 1 ---
            # Patch via globals() (not a fresh `import boot_budget`, which would bind a
            # SEPARATE module object when this file is run directly as __main__ and
            # never actually affect what main() calls) so the swap reaches the exact
            # name main() looks up.
            def _boom(*_a, **_kw):
                raise RuntimeError("injected selftest failure")

            orig_check_file_mode = globals()["check_file_mode"]
            globals()["check_file_mode"] = _boom
            try:
                rc_main = main(["check-file", str(global_mem)])
            finally:
                globals()["check_file_mode"] = orig_check_file_mode
            check(rc_main == 2, "main() returns 2 (not 0/1) when dispatch raises (positive control)")

            # A normal, non-crashing invocation through main() still works end to end.
            check(main(["check-file", str(global_mem)]) == 0, "main() check-file: normal path still returns 0")

            # --- Unlisted CLAUDE.md sweep (DISCOVERY_ROOTS) ---
            proj = tmp_home / "Projects"
            _write(proj / "Small" / "CLAUDE.md", "# fine\n")
            check(unlisted_claude_md_findings() == [], "unlisted sweep: clean tree yields no findings")
            # The failure this sweep exists for: str.replace("", note) puts the note
            # between every char.
            bloated = ("# Notes\n" + "- a line\n" * 20).replace("", "- a long note line " * 20 + "\n")
            _write(proj / "Bloated" / "CLAUDE.md", bloated)
            found = unlisted_claude_md_findings()
            check(len(found) == 1 and "Bloated" in found[0],
                  "unlisted sweep: an empty-string-replace blowup in an unregistered repo is flagged (positive control)")
            check(check_mode() == 1, "check_mode exits 1 on an unlisted over-budget CLAUDE.md")
            (proj / "Bloated" / "CLAUDE.md").unlink()
            _write(proj / ".hidden" / "CLAUDE.md", "x" * (unlisted_budget() + 1))
            _write(proj / "a" / "b" / "c" / "d" / "CLAUDE.md", "x" * (unlisted_budget() + 1))
            check(unlisted_claude_md_findings() == [],
                  "unlisted sweep: hidden dirs and dirs past DISCOVERY_MAX_DEPTH are not walked")
            _write(proj / "a" / "b" / "CLAUDE.md", "x" * (unlisted_budget() + 1))
            check(len(unlisted_claude_md_findings()) == 1,
                  "unlisted sweep: a dir within DISCOVERY_MAX_DEPTH is walked (positive control for the line above)")
            (proj / "a" / "b" / "CLAUDE.md").unlink()

            # --- present but unreadable is loud; absent stays silent ---
            import builtins

            @contextlib.contextmanager
            def deny_open(suffix):
                """open() raises PermissionError(1, ...) for paths ending in `suffix`, as macOS
                privacy (TCC) does under launchd for a file stat() can see."""
                real_open = builtins.open

                def fake_open(f, *a, **k):
                    if str(f).endswith(suffix):
                        raise PermissionError(1, "Operation not permitted")
                    return real_open(f, *a, **k)
                builtins.open = fake_open
                try:
                    yield
                finally:
                    builtins.open = real_open

            def run_check():
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = check_mode()
                return rc, buf.getvalue()

            blind_settings = widget_root / ".claude" / "settings.json"
            reload_config()
            rc, text = run_check()
            check("BLIND" not in text, "blind: absent project settings stay silent (no BLIND line)")
            _write(blind_settings, '{"autoMemoryEnabled": true}')
            reload_config()
            rc, text = run_check()
            check("BLIND" not in text, "blind: readable project settings stay silent")
            with deny_open("Widget/.claude/settings.json"):
                reload_config()
                rc, text = run_check()
            lines = [ln for ln in text.splitlines() if ln.startswith("BLIND ")]
            check(rc == 1 and len(lines) == 1
                  and "settings.json: cannot read (PermissionError: Operation not permitted)" in lines[0]
                  and "the check is blind for scope" in lines[0] and "Widget" in lines[0],
                  "blind: unreadable project settings -> one BLIND line naming path, error and scope; rc 1")
            reload_config()
            is_auto_memory_enabled(str(widget_root))
            check(blind_reads() == [], "blind: reload_config() clears the record")
            _write(blind_settings, "{not json")
            reload_config()
            rc, text = run_check()
            check(rc == 1 and any(ln.startswith("BLIND ") and "JSONDecodeError" in ln
                                  for ln in text.splitlines()),
                  "blind: malformed project settings JSON is BLIND, not skipped")
            blind_settings.unlink()
            with deny_open(".claude/settings.json"):
                reload_config()
                is_auto_memory_enabled(str(widget_root))
                user_blind = [b for b in blind_reads() if b[1] == "user settings"]
            check(len(user_blind) == 1, "blind: unreadable USER settings are recorded for 'user settings'")
            with deny_open("Widget/CLAUDE.md"):
                reload_config()
                boot_files_for_scope(str(widget_root))
                imp_blind = [b for b in blind_reads() if b[0].endswith("Widget/CLAUDE.md")]
            check(len(imp_blind) == 1 and imp_blind[0][1] == str(widget_root),
                  "blind: an unreadable entry point (CLAUDE.md) is recorded for its scope")
            reload_config()
            boot_files_for_scope(str(widget_root / "nope"))
            check(blind_reads() == [], "blind: an absent CLAUDE.md in the chain stays silent")

            # --- fix round 1 ---
            reload_config()
            record_blind("/stale/entry.md", PermissionError(1, "Operation not permitted"), "x")
            rc, text = run_check()
            check("/stale/entry.md" not in text, "blind: check_mode starts from a clean record")
            _write(blind_settings, '["not", "an", "object"]')
            reload_config()
            is_auto_memory_enabled(str(widget_root))
            check(len(blind_reads()) == 1 and "not a JSON object" in blind_reads()[0][2],
                  "blind: settings JSON that is not an object is BLIND")
            blind_settings.unlink()
            # an os.stat that fails for a reason other than absence is recorded (the stat branch)
            stat_target = widget_root / "stat-denied.md"
            _write(stat_target, "x\n")
            real_stat = os.stat

            def fake_stat(f, *a, **k):
                if str(f).endswith("stat-denied.md"):
                    raise PermissionError(1, "Operation not permitted")
                return real_stat(f, *a, **k)
            os.stat = fake_stat
            try:
                reload_config()
                resolve_imports(str(stat_target), scope="sc")
            finally:
                os.stat = real_stat
            check(blind_reads() == [(str(stat_target), "sc", "PermissionError: Operation not permitted")],
                  "blind: a PermissionError from os.stat in resolve_imports is recorded")
            # an over-long @token names nothing: absent, not BLIND
            reload_config()
            long_imp = widget_root / "long-import" / "CLAUDE.md"
            _write(long_imp, "@" + "a" * 300 + "\n")
            resolve_imports(str(long_imp), scope="sc")
            check(blind_reads() == [], "blind: a 300-char @token (ENAMETOOLONG) is absent, not BLIND")
            # char_count: unreadable records, absent is 0 and silent
            reload_config()
            with deny_open("Widget/CLAUDE.md"):
                n = char_count(str(widget_root / "CLAUDE.md"))
            check(n == 0 and len(blind_reads()) == 1, "blind: char_count on an unreadable file records BLIND")
            reload_config()
            check(char_count(str(widget_root / "absent.md")) == 0 and blind_reads() == [],
                  "blind: char_count on an absent file is 0 and silent")
            # scope_report: an unreadable scope CLAUDE.md is blind for THAT scope only, one line
            reload_config()
            with deny_open("Widget/CLAUDE.md"):
                scope_report(str(widget_root))
            check([sc for _, sc, _ in blind_reads()] == [str(widget_root)],
                  "blind: scope_report records an unreadable scope file once, under its own scope")
            for spelling in (str(widget_root) + "/", "~/" + os.path.relpath(str(widget_root), HOME)):
                reload_config()
                with deny_open("Widget/CLAUDE.md"):
                    scope_report(spelling)
                check([sc for _, sc, _ in blind_reads()] == [os.path.normpath(str(widget_root))],
                      "blind: scope_report spelled %r still records ONE line" % spelling[-12:])
            reload_config()
            with deny_open("/CLAUDE.md"):
                scope_report("~")
            scopes = [sc for _, sc, _ in blind_reads()]
            check(scopes and len(scopes) == len(set(blind_reads())) and "~" not in scopes
                  and len([1 for pth, _, _ in blind_reads()]) == len({pth for pth, _, _ in blind_reads()}),
                  "blind: the global scope given as ~ records each unreadable file once")

            # --- macOS privacy (TCC): EPERM under ~/Documents|Desktop|Downloads is a NOTE, not a finding ---
            global PLATFORM
            orig_platform = PLATFORM
            try:
                PLATFORM = "darwin"
                h = str(tmp_home)
                eperm, eacces = PermissionError(1, "Operation not permitted"), PermissionError(13, "Permission denied")

                @contextlib.contextmanager
                def deny_errno(err, *suffixes):
                    """open() raises PermissionError(err, ...) for paths ending in a suffix."""
                    real_open = builtins.open

                    def fake_open(f, *a, **k):
                        if str(f).endswith(suffixes):
                            raise PermissionError(err, os.strerror(err))
                        return real_open(f, *a, **k)
                    builtins.open = fake_open
                    try:
                        yield
                    finally:
                        builtins.open = real_open
                truth = [
                    ("darwin EPERM ~/Documents", "darwin", eperm, h + "/Documents/Ledger/CLAUDE.md", True),
                    ("darwin EPERM ~/Desktop", "darwin", eperm, h + "/Desktop/x/CLAUDE.md", True),
                    ("darwin EPERM ~/Downloads", "darwin", eperm, h + "/Downloads/x/CLAUDE.md", True),
                    ("tilde spelling", "darwin", eperm, "~/Documents/Ledger/CLAUDE.md", True),
                    ("EACCES under ~/Documents", "darwin", eacces, h + "/Documents/Ledger/CLAUDE.md", False),
                    ("EPERM under ~/Projects", "darwin", eperm, h + "/Projects/Widget/CLAUDE.md", False),
                    ("linux EPERM ~/Documents", "linux", eperm, h + "/Documents/Ledger/CLAUDE.md", False),
                    ("a lookalike folder ~/Documents2", "darwin", eperm, h + "/Documents2/x/CLAUDE.md", False),
                    ("a non-OSError", "darwin", ValueError("x"), h + "/Documents/x", False),
                ]
                for label, plat, exc, path, want in truth:
                    PLATFORM = plat
                    check(privacy_blocked(path, exc) is want, "privacy classifier: %s -> %s" % (label, want))
                PLATFORM = "darwin"

                fin_root = tmp_home / "Documents" / "Ledger"
                fin_store = tmp_home / ".claude" / "projects" / scope_slug(str(fin_root)) / "memory"
                _write(fin_root / "CLAUDE.md", f"# fin\n@{fin_store / 'MEMORY.md'}\n@{fin_store / 'RESUME.md'}\n")
                _write(fin_store / "MEMORY.md", "m" * 20)
                _write(fin_store / "RESUME.md", "r" * 20)
                _write(fin_root / ".claude" / "settings.local.json", "{}")
                _write(cfg_file, (
                    "[paths]\n"
                    f'claude_home = "{tmp_home / ".claude"}"\n'
                    f'global_store = "{global_store_dir}"\n'
                    "[budgets]\n"
                    "global_index_bytes = 100\nscope_index_bytes = 100\nresume_bytes = 100\nclaude_md_bytes = 1000\n"
                    "[[scopes]]\n"
                    'name = "ledger"\n'
                    f'root = "{fin_root}"\n'))
                reload_config()
                rc, text = run_check()
                check(rc == 0 and text == "", "privacy fixture: readable, imported RESUME -> silent, exit 0")
                # RESUME not imported, readable: the ordinary finding (positive control for the withholding)
                _write(fin_root / "CLAUDE.md", f"# fin\n@{fin_store / 'MEMORY.md'}\n")
                reload_config()
                rc, text = run_check()
                check(rc == 1 and "RESUME NOT LOADED ledger" in text,
                      "privacy control: a readable CLAUDE.md that omits RESUME.md -> RESUME NOT LOADED")
                # unreadable by EPERM under the fake ~/Documents: one NOTE, nothing else, exit 0
                with deny_errno(1, "Ledger/CLAUDE.md", "Ledger/.claude/settings.local.json"):
                    reload_config()
                    rc, text = run_check()
                    nlines = text.splitlines()
                check(rc == 0 and len(nlines) == 1 and nlines[0].startswith("NOTE ")
                      and "Ledger" in nlines[0] and "~/Documents" in nlines[0] and sys.executable in nlines[0]
                      and "Full Disk Access" in nlines[0] and "move the scope out of ~/Documents" in nlines[0]
                      and "(2 files)" in nlines[0] and "\u2014" not in nlines[0],
                      "privacy: EPERM under ~/Documents -> exit 0, ONE NOTE line naming scope, folder, interpreter and both fixes")
                check("BLIND" not in text and "NOT LOADED" not in text,
                      "privacy: no BLIND line and no false RESUME NOT LOADED / MEMORY NOT LOADED")
                with deny_errno(1, "Ledger/CLAUDE.md", "Ledger/.claude/settings.local.json"):
                    reload_config()
                    check_mode_buf = io.StringIO()
                    with contextlib.redirect_stdout(check_mode_buf):
                        rc_cm = check_mode()
                    check(blind_lines() == [] and len(privacy_blind_reads()) == 2 and len(blind_reads()) == 2,
                          "privacy: the reads stay recorded (the canary withholds verdicts) but blind_lines() skips them")
                # EACCES control: the same files, same folder -> ordinary BLIND findings, exit 1, no NOTE
                with deny_errno(13, "Ledger/CLAUDE.md"):
                    reload_config()
                    rc, text = run_check()
                check(rc == 1 and any(ln.startswith("BLIND ") and "Permission denied" in ln for ln in text.splitlines())
                      and "NOTE " not in text,
                      "privacy control: EACCES under ~/Documents stays a BLIND finding, exit 1")
                # NATIVE CUT must not fire from an unseen @import (a 262-line MEMORY.md is over the native cap)
                _write(cfg_file, open(cfg_file).read().replace("scope_index_bytes = 100", "scope_index_bytes = 100000"))
                _write(fin_store / "MEMORY.md", "".join("- [n%d](n.md) - x\n" % i for i in range(262)))
                _write(fin_root / "CLAUDE.md", "# fin\n")  # does NOT import MEMORY.md
                reload_config()
                rc, text = run_check()
                check(rc == 1 and "NATIVE CUT " in text,
                      "privacy control: readable CLAUDE.md without the import + 262-line MEMORY.md -> NATIVE CUT")
                _write(fin_root / "CLAUDE.md", f"# fin\n@{fin_store / 'MEMORY.md'}\n@{fin_store / 'RESUME.md'}\n")
                reload_config()
                rc, text = run_check()
                check(rc == 0 and text == "", "privacy fixture: the import makes the 262-line MEMORY.md load whole, silent")
                with deny_errno(1, "Ledger/CLAUDE.md", "Ledger/.claude/settings.local.json"):
                    reload_config()
                    rc, text = run_check()
                check(rc == 0 and [ln.split()[0] for ln in text.splitlines()] == ["NOTE"],
                      "privacy: unseen @import of a 262-line MEMORY.md -> no false NATIVE CUT; rc 0, only the NOTE")
                # the note says "move the scope" only when the scope root is under the protected folder
                blind_reset()
                record_blind(h + "/Documents/notes.md", eperm, h + "/Projects/X")
                check("move these files out of ~/Documents" in privacy_note_lines()[0],
                      "privacy: scope outside the protected folder, file inside -> 'move these files'")
                blind_reset()
                record_blind(h + "/Documents/Ledger/CLAUDE.md", eperm, h + "/Documents/Ledger")
                check("move the scope out of ~/Documents" in privacy_note_lines()[0],
                      "privacy: scope root inside the protected folder -> 'move the scope'")
                blind_reset()
                # shared global store: an import of its MEMORY.md/RESUME.md that sits in a privacy-blocked file
                # of the ~ boot chain must not read as "boot set does not import"
                saved_global_claude = global_claude.read_text()
                saved_cfg = cfg_file.read_text()
                gnotes = tmp_home / "Documents" / "gnotes.md"
                _write(cfg_file, saved_cfg + "[global]\nshared = true\n")
                _write(global_claude, f"# global\n@{gnotes}\n")
                real_proc_home2 = os.environ.get("HOME")
                os.environ["HOME"] = str(Path(d) / "prochome2")  # the shared store path expands ~ from the process HOME
                reload_config()
                gs_dir = Path(_cfg()["paths"]["global_store"])
                check(str(gs_dir).startswith(d), "shared global fixture: the shared store sits under the sandbox")
                if not str(gs_dir).startswith(d):
                    raise RuntimeError("refusing to write outside the sandbox")
                try:
                    gs_mem, gs_res = gs_dir / "MEMORY.md", gs_dir / "RESUME.md"
                    _write(gs_mem, "- shared index\n")
                    _write(gs_res, "- shared resume\n")

                    def gs_import_lines():
                        reload_config()
                        return [ln for ln in global_store_findings() if "boot set does not import" in ln]
                    _write(gnotes, f"# notes\n@{gs_mem}\n@{gs_res}\n")
                    check(gs_import_lines() == [], "shared global: imports reached through a readable chain file -> silent")
                    _write(gnotes, "# notes: no imports\n")
                    check(len(gs_import_lines()) == 2 and all(ln.startswith("GLOBAL STORE") for ln in gs_import_lines()),
                          "shared global control: readable chain file without the imports -> GLOBAL STORE does not import (x2)")
                    _write(gnotes, f"# notes\n@{gs_mem}\n@{gs_res}\n")
                    with deny_errno(1, "Documents/gnotes.md"):
                        got = gs_import_lines()
                        notes_out = privacy_note_lines()
                    check(got == [] and len(notes_out) == 1 and notes_out[0].startswith("NOTE ")
                          and "~/Documents" in notes_out[0],
                          "shared global: the import hides in a privacy-blocked file -> no 'does not import' line, a NOTE instead")
                finally:
                    if real_proc_home2 is None:
                        os.environ.pop("HOME", None)
                    else:
                        os.environ["HOME"] = real_proc_home2
                    _write(global_claude, saved_global_claude)
                    _write(cfg_file, saved_cfg)
                    reload_config()
                # every finding line the fixtures produce starts with a FINDING_PREFIXES entry
                _write(fin_root / "CLAUDE.md", "# fin\n")  # unimported again: RESUME NOT LOADED and NATIVE CUT fire
                reload_config()
                lines = []
                for fn in (scope_resume_findings, native_cut_findings, scope_memory_unreached_findings,
                           double_load_findings, shared_store_findings, unmigrated_findings, late_write_findings,
                           old_store_path_findings, old_name_claude_store_findings, global_store_findings,
                           unlisted_claude_md_findings, blind_lines):
                    lines.extend(fn())
                lines.extend(run_check()[1].splitlines())
                check(any(ln.startswith("RESUME NOT LOADED ") for ln in lines)
                      and all(ln.startswith(FINDING_PREFIXES) for ln in lines),
                      "FINDING_PREFIXES covers every finding line the fixtures produce (guard for new finding kinds)")
                check(all(not ln.startswith(FINDING_PREFIXES) for ln in ("WARN x", "NOTE x")),
                      "FINDING_PREFIXES: WARN and NOTE lines are not findings")
            finally:
                PLATFORM = orig_platform

        # --- Regression guard: WARN_AT must stay reachable below TOTAL_LIMIT ---
        check(orig_warn < orig_total, "WARN_AT stays strictly below TOTAL_LIMIT in the real config")
        check(orig_total == 150_000, "TOTAL_LIMIT matches Claude Code's documented boot-prefix limit")

    finally:
        HOME = orig_home
        CONFIG_DIR_OVERRIDE = orig_cfg
        SCOPES = orig_scopes
        BUDGETS.clear()
        BUDGETS.update(orig_budgets)
        TOTAL_LIMIT = orig_total
        WARN_AT = orig_warn
        os.environ.pop("CLAUDE_CODE_DISABLE_AUTO_MEMORY", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        if orig_env_disable is not None:
            os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = orig_env_disable
        if orig_env_cfgdir is not None:
            os.environ["CLAUDE_CONFIG_DIR"] = orig_env_cfgdir
        if orig_env_config is None:
            os.environ.pop("SESSION_NOTES_CONFIG", None)
        else:
            os.environ["SESSION_NOTES_CONFIG"] = orig_env_config
        reload_config()

    selftest_encoding(check)
    selftest_install_checks(check)
    selftest_codex(check)
    print("\nSELFTEST:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--selftest", action="store_true", help="run the built-in hermetic selftest")
    ap.add_argument("--agent", choices=("claude", "codex"), default=None,
                    help="which agent's boot load to measure (default: this process's agent, "
                         "$SESSION_NOTES_AGENT or agent.kind)")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("report", help="table per scope: file, chars, budget, flag")
    sub.add_parser("check", help="exit 1 + one line per violation; silent + exit 0 when clean")

    cf = sub.add_parser("check-file", help="check one file's content against a budget")
    cf.add_argument("path", help="the file whose CONTENT to measure")
    cf.add_argument("--as", dest="as_path", default=None,
                     help="check that content against THIS real path's budget instead of path's own")

    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.agent:
        os.environ["SESSION_NOTES_AGENT"] = args.agent
        reload_config()
    try:
        codex = _cfg()["agent"]["kind"] == "codex"
    except notes_config.ConfigError:
        codex = False  # the mode's own config load reports it
    if codex and args.cmd in ("report", "check"):
        try:
            return codex_report_mode() if args.cmd == "report" else codex_check_mode()
        except Exception as e:  # noqa: BLE001 -- same exit-2 contract as below
            print(f"boot_budget: internal error ({type(e).__name__}): {e}", file=sys.stderr)
            return 2
    if notes_config.skip_in_codex("boot_budget", "check-file measures Claude Code's boot prefix; use "
                                  "`--agent codex report|check` for the Codex boot load"):
        return 0

    # A crash here must NEVER look like exit 1 ("over budget") to a caller (e.g. a
    # pre-commit hook branching on the exit code) -- exit 2 is reserved for "this tool
    # itself broke," distinct from both 0 (ok) and 1 (a real over-budget finding).
    try:
        if args.cmd == "report":
            return report_mode()
        if args.cmd == "check":
            return check_mode()
        if args.cmd == "check-file":
            return check_file_mode(args.path, args.as_path)
    except Exception as e:  # noqa: BLE001 -- deliberately broad, see comment above
        print(f"boot_budget: internal error ({type(e).__name__}): {e}", file=sys.stderr)
        return 2

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
