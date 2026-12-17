#!/usr/bin/env python3
"""notes_config.py -- the one place session-notes reads its settings from.

Every path, scope list, budget and time zone the tools need comes from a
single TOML file, so no script carries a hardcoded home directory or project
list. Lookup order:

  1. $SESSION_NOTES_CONFIG, if set
  2. ~/.config/session-notes/config.toml
  3. built-in defaults (everything below DEFAULTS), which are enough to run
     the bus, the peers tool and the self-tests with no file at all

See config.example.toml at the repo root for every key with a comment.

TWO AGENTS, TWO MEMORIES. The same tools serve Claude Code and OpenAI Codex. Which
one a call is for comes from $SESSION_NOTES_AGENT ("claude" or "codex"), else
`agent.kind` in the config, else "claude". Codex sets the variable itself: install.sh
adds it to Codex's shell_environment_policy, and the Codex hooks set it inline. In
codex mode every store and the state dir live under `agent.codex_home`
(~/.codex/session-notes/...), and a resolved path under claude_home is refused, so
one agent never reads or writes the other's memory. `paths.global_store`,
`paths.state_dir` and a scope's `store` describe the Claude side and are ignored in
codex mode; scope ROOTS are shared, since they name folders, not memory. One
exception holds no memory: `paths.shared_state_dir`, the configured state_dir NOT
moved by codex mode, keeps tmux-wide state every agent must agree on (the bus
mailbox, bcast's log, pane state, the pane registry).

Python 3.11+ ships tomllib; on older interpreters (macOS still ships 3.9) a
small parser below handles the subset the example config uses: tables (dotted headers such as
[models.claude.reviewer_large] included), arrays of tables, strings, integers, booleans and
flat arrays. A config that
uses anything fancier fails loudly instead of being half-read.

    python3 notes_config.py            # print the resolved config as JSON
    python3 notes_config.py --stores [--cwd DIR]   # this folder's stores, as JSON
    python3 notes_config.py --scope [--cwd DIR]    # the current scope: name, root, store, manifest
    python3 notes_config.py --live-path           # the live-context file's path
    python3 notes_config.py --model ROLE [--agent claude|codex]
                                                  # `ROLE: model=M effort=E (agent=A)` from [models]
    python3 notes_config.py --selftest
"""
import copy
import json
import os
import re
import sys

try:  # pragma: no cover - depends on interpreter
    import tomllib as _tomllib
except ImportError:  # Python < 3.11
    _tomllib = None


def encode_project_dir(path):
    """session-notes' OWN folder name for a project: the absolute path with every '/' and '.'
    replaced by '-'. It names only folders session-notes owns (the shared stores, the Codex
    stores, the reflect lock) and must not change, because existing stores live under it. It is
    NOT Claude Code's rule (see claude_project_dir)."""
    return re.sub(r"[/.]", "-", os.path.abspath(os.path.expanduser(path)))


def claude_project_dir(path):
    """Claude Code's on-disk name for a project folder under <config>/projects/: the absolute,
    ~-expanded path with EVERY character outside [A-Za-z0-9-] replaced by '-' (a non-ASCII
    character becomes one '-'). Measured on Claude Code 2.1.322; very long paths were not
    probed, so no shortening is modelled. Use it for every name that must match a folder Claude
    Code itself creates and reads."""
    return re.sub(r"[^A-Za-z0-9-]", "-", os.path.abspath(os.path.expanduser(path)))


AGENTS = ("claude", "codex")
EFFORTS = ("low", "medium", "high", "xhigh")   # the effort levels a [models] entry may name


# The agent-neutral runtime state home. Fixed on purpose: no $XDG_STATE_HOME or other lookup,
# so every tool, hook and installer agrees on it without reading a config.
STATE_HOME = "~/.local/state/session-notes"


def state_home():
    """The expanded state home (HOME-relative, so a sandboxed HOME gets its own)."""
    return os.path.expanduser(STATE_HOME)



DEFAULTS = {
    "agent": {
        # Which agent these tools serve: "claude" or "codex".
        # $SESSION_NOTES_AGENT overrides it per process.
        "kind": "claude",
        # Codex's own directory. In codex mode the memory stores and state
        # live under <codex_home>/session-notes/.
        "codex_home": "~/.codex",
        # Most characters the Codex SessionStart hook injects. Codex spills hook
        # output over its additionalContextLimit to a file with only a preview, so
        # the hook caps itself below that and names any file that does not fit
        # instead of letting the middle vanish. The limit install.sh registers is
        # derived from this number (codex_hooks.context_tokens), so this is its one
        # home. 24000 leaves a full 12000-char RESUME room beside the global and
        # project MEMORY files.
        "codex_boot_bytes": 24000,
    },
    "paths": {
        # Where Claude Code itself lives (transcripts under projects/).
        "claude_home": "~/.claude",
        # Where session-notes keeps its own runtime state. Empty = the agent-neutral state
        # home (~/.local/state/session-notes): shared/ for the tmux-wide state (bus mailbox,
        # bcast log, pane registry), claude/ or codex/ for the running agent's own (locks,
        # review, errors). An explicit path is used for all of it, as before. Never memory.
        "state_dir": "",
        # The global memory store. Empty means "derive it": the projects/
        # folder Claude Code uses for your home directory, plus /memory.
        "global_store": "",
        # Where the shared per-scope stores live (scopes with `shared_store = true`): one
        # folder per scope slug, outside every agent's home. Data, not state.
        "shared_stores_dir": "~/.local/share/session-notes/stores",
        # Where nightly_check records its last run (read by `nightly_check.py status`).
        # Empty = <shared_state_dir>/last-check.json, the same file for every agent.
        "last_check": "",
    },
    "time": {
        # IANA zone for the clock anchor. Empty = the system's local zone.
        "timezone": "",
        # Minutes of idle after which time_sense says "your context is stale".
        "stale_after_minutes": 120,
    },
    "bcast": {
        # Attribution marker typed in front of broadcast prose.
        "prefix": "[user via bcast]",
    },
    "bus": {
        # tmux session name suggested when the bus_nudge loop is down. Only a
        # hint in the restart line; detection is by process.
        "nudge_session": "bus-nudge",
    },
    "handoff": {
        # A sentence handoff_session adds to the AUTO-START note for a session that
        # builds something, e.g. your own review routine. Empty = no sentence.
        # `--no-build` omits it.
        "build_note": "",
    },
    "rules": {
        # A private addendum to rules/core.md. rules_block.py appends it to the Codex
        # AGENTS.md block and adds an @import for it to CLAUDE.md. A missing file is
        # normal; an unreadable one is an error. Empty = no addendum.
        "local": "~/.config/session-notes/rules.local.md",
    },
    "skills": {
        # A folder of per-skill addenda: <local_dir>/<skill>.md (reflect.md, refresh.md, walkthrough.md, ...). The
        # skill reads it after its own conventions, and it wins on conflict. A missing folder
        # is reported by nightly_check, never a crash. Empty = off.
        "local_dir": "",
    },
    "workflow": {
        # Opt-in workflow pack (rules/workflow.md + rules/review-contract.md). Off = only
        # rules/core.md loads as always-on rules.
        "enabled": False,
    },
    "budgets": {
        # Boot-prefix budgets, in bytes, checked by boot_budget.py.
        "global_index_bytes": 45000,
        "scope_index_bytes": 30000,
        "resume_bytes": 12000,
        "claude_md_bytes": 20000,
        # Ceiling for a CLAUDE.md found outside every configured scope.
        "unlisted_claude_md_bytes": 40000,
        # Folders walked (depth 3) for CLAUDE.md files outside any scope.
        "sweep_roots": ["~/Projects"],
    },
    # bin/wt.py: worktree + PR lifecycle for any git repo.
    "wt": {
        # Shell command whose stdout is the GitHub token wt exports as GH_TOKEN.
        "token_command": "gh auth token",
        # Global worktree root override; empty = the default location rule.
        "root": "",
        # Repo roots that are public: the pre-commit adds the private-term leak scan.
        "public_repos": [],
        # The pre-commit refuses a staged file above this many KB.
        "size_cap_kb": 1024,
        # Private terms file for public repos (format: tests/leak_scan.py docstring).
        "leak_terms": "~/.config/session-notes/leak-terms.txt",
        # Install the session-notes pre-commit hook when `wt new` cuts a worktree. Off by
        # default; `wt.py install-hooks` installs it explicitly either way.
        "pre_commit": False,
    },
    # bin/memory_index_lint.py: caps on a MEMORY.md index line.
    "memory": {
        # Max characters in an index line's hook (the text after the separator): for a
        # feedback_*.md entry / for every other entry.
        "index_feedback_cap": 110,
        "index_other_cap": 80,
    },
    # hooks/checkout_guard.py: refuse edits to tracked files on the default branch of a
    # main checkout, raw `gh pr merge`, and destructive git on a dirty tree.
    "checkout_guard": {
        # Repo roots where the guard does nothing (a repo with its own guards). Paths.
        "exempt_repos": [],
        # Extra glob patterns (fnmatch on the absolute real path, ~ expanded) that edits
        # may touch on the default branch. Each scope's memory store is always exempt.
        "exempt_paths": [],
    },
    # hooks/em_dash_guard.py: extra files it never flags, ADDED to its built-in lists.
    "em_dash": {
        # Exact file names (basenames), e.g. "LEDGER.md".
        "skip_basenames": [],
        # Substrings of the absolute path, e.g. "/scratch-notes/".
        "skip_path_fragments": [],
    },
    # bin/environment_render.py: one private Markdown file describing your environment,
    # rendered into both agents' auto-approval reviewer settings.
    "environment": {
        # The source file. Empty = environment.md beside the config file
        # (~/.config/session-notes/environment.md by default).
        "source": "",
    },
    # bin/live.py: one machine-wide rolling file of what just happened across scopes.
    "live": {
        # Empty = ~/.local/state/session-notes/live-context.md. The same in both agent modes and
        # outside both agent homes: both agents write it, Codex must never touch ~/.claude.
        "path": "",
        # Entries kept, newest first.
        "max_lines": 30,
        # Most characters in one entry's text.
        "max_chars": 240,
    },
    # bin/test_edit_check.py and bin/review.py.
    "review": {
        # Extra fnmatch globs for files the test-edit check treats as tests/fixtures/guards.
        "test_globs": [],
        # DEPRECATED aliases (one release): a non-empty value overrides the model of
        # models.claude.reviewer_large (`model`) / models.codex.reviewer_large (`codex_model`).
        "model": "",
        "codex_model": "",
        # A PR with this many changed lines or more (or any risky path) gets the large tier.
        "large_min_lines": 80,
        # A fix round (the newest prior own verdict is CHANGES) of a large PR drops to the small
        # tier when the fix since that head is small and touches no risky path. False turns it off.
        "rereview_downgrade": True,
    },
    # Which model and effort each role runs on, per agent (docs/tools.md, review section).
    # bin/review.py prepare picks the reviewer tier and prints the model and effort for it.
    # Effort is medium for every role and tier by default. `reviewer_large` is also set by the
    # deprecated [review] model / codex_model keys (see _resolve).
    "models": {
        "claude": {
            "session": {"model": "opus", "effort": "medium"},
            "builder": {"model": "sonnet", "effort": "medium"},
            "reviewer_docs": {"model": "sonnet", "effort": "medium"},
            "reviewer_small": {"model": "opus", "effort": "medium"},
            "reviewer_large": {"model": "fable", "effort": "medium"},
        },
        "codex": {
            "session": {"model": "gpt-6.2-astra", "effort": "medium"},
            "builder": {"model": "gpt-6.2-sol", "effort": "medium"},
            "reviewer_docs": {"model": "gpt-6.2-sol", "effort": "medium"},
            "reviewer_small": {"model": "gpt-6.2-astra", "effort": "medium"},
            "reviewer_large": {"model": "gpt-6.2-astra", "effort": "medium"},
        },
    },
    # Each scope is a project folder with its own memory store. `store` may be
    # empty, meaning ~/.claude/projects/<encoded root>/memory. `shared_store = true` opts the
    # scope into ONE store for both agents under paths.shared_stores_dir (see store_for).
    "scopes": [],
    # ONE global memory store for both agents (see global_slug / shared_global_store).
    "global": {
        # true = the global store (MEMORY.md, REFERENCE.md, RESUME.md, memory files) lives at
        # <paths.shared_stores_dir>/<slug of your home> and BOTH agents read and write it, in
        # every folder, isolated scopes included. `shared_store.py global-plan` previews the
        # switch, `shared_store.py enable-global` makes it. paths.global_store then names only
        # the OLD Claude store (the migration source); the old stores are never touched.
        "shared": False,
    },
    # Per-file boot budgets that win over the per-kind ones in [budgets]: one
    # [[budget_file]] block per file, with `path` and `bytes`.
    "budget_file": [],
}


class ConfigError(ValueError):
    pass


# ---------------------------------------------------------------- mini TOML
_KEY = r"[A-Za-z0-9_-]+"
_TABLE_RE = re.compile(r"^\[(%s(?:\.%s)*)\]$" % (_KEY, _KEY))
_ARRAY_TABLE_RE = re.compile(r"^\[\[(%s)\]\]$" % _KEY)
_PAIR_RE = re.compile(r"^(%s)\s*=\s*(.+)$" % _KEY)


def _strip_comment(line):
    out, q = [], None
    for ch in line:
        if q:
            out.append(ch)
            if ch == q:
                q = None
            continue
        if ch in "\"'":
            q = ch
        elif ch == "#":
            break
        out.append(ch)
    return "".join(out).strip()


def _scalar(text, lineno):
    text = text.strip()
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        try:
            return json.loads(text)
        except ValueError:
            raise ConfigError("line %d: bad string %r" % (lineno, text)) from None
    if text.startswith("'") and text.endswith("'") and len(text) >= 2:
        return text[1:-1]
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        items, buf, q = [], "", None
        for ch in inner:
            if q:
                buf += ch
                if ch == q:
                    q = None
            elif ch in "\"'":
                q = ch
                buf += ch
            elif ch == ",":
                items.append(buf)
                buf = ""
            else:
                buf += ch
        if buf.strip():
            items.append(buf)
        return [_scalar(i, lineno) for i in items]
    raise ConfigError("line %d: unsupported TOML value %r" % (lineno, text))


def parse_toml(text):
    """Parse the TOML subset described in the module docstring."""
    if _tomllib is not None:
        # One error type on every interpreter, so callers catch ConfigError only.
        try:
            return _tomllib.loads(text)
        except _tomllib.TOMLDecodeError as exc:
            raise ConfigError(str(exc)) from None
    return _parse_mini(text)


def _parse_mini(text):
    """The subset parser (always used below Python 3.11; selftests call it directly)."""
    root, cur = {}, None
    cur = root
    defined = set()   # table headers written so far: tomllib refuses a repeat, so does this
    arrays = set()    # keys created by a [[x]] header: only those may take another [[x]]
    for n, raw in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw)
        if not line:
            continue
        m = _ARRAY_TABLE_RE.match(line)
        if m:
            name = m.group(1)
            if name in root and name not in arrays:
                raise ConfigError("line %d: [[%s]] clashes with an existing value" % (n, name))
            arrays.add(name)
            cur = {}
            root.setdefault(name, []).append(cur)
            continue
        m = _TABLE_RE.match(line)
        if m:
            if m.group(1) in defined:
                raise ConfigError("line %d: table [%s] is defined twice" % (n, m.group(1)))
            defined.add(m.group(1))
            cur = root
            for part in m.group(1).split("."):
                cur = cur.setdefault(part, {})
                if not isinstance(cur, dict):
                    raise ConfigError("line %d: table %s clashes with a value" % (n, m.group(1)))
            continue
        m = _PAIR_RE.match(line)
        if m:
            if m.group(1) in cur:
                raise ConfigError("line %d: key %r is defined twice" % (n, m.group(1)))
            cur[m.group(1)] = _scalar(m.group(2), n)
            continue
        raise ConfigError("line %d: cannot parse %r" % (n, raw))
    return root


# ---------------------------------------------------------------- loading
def config_path(env=None):
    env = os.environ if env is None else env
    p = env.get("SESSION_NOTES_CONFIG")
    if p:
        return os.path.expanduser(p)
    return os.path.expanduser("~/.config/session-notes/config.toml")


def _merge(base, over, where=""):
    for k, v in over.items():
        if k not in base:
            raise ConfigError("unknown config key %r" % (where + k))
        if isinstance(base[k], dict):
            if not isinstance(v, dict):
                raise ConfigError("%s must be a table" % (where + k))
            _merge(base[k], v, where + k + ".")
        else:
            if base[k] is not None and type(v) is not type(base[k]) and not (
                    isinstance(base[k], list) and isinstance(v, list)):
                raise ConfigError("%s: expected %s, got %r"
                                  % (where + k, type(base[k]).__name__, v))
            base[k] = v


def _abs(path, base):
    """~ expanded; a relative path is taken relative to the config file's
    directory, so a config can sit next to the store it describes."""
    path = os.path.expanduser(path)
    if base and not os.path.isabs(path):
        path = os.path.normpath(os.path.join(base, path))
    return path


def _under(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def global_shared(cfg):
    """True when the global store is the one shared store ([global] shared). Tolerates a
    hand-built cfg dict with no [global] table (selftests build those)."""
    return bool((cfg.get("global") or {}).get("shared"))


def global_slug():
    """The folder name of the shared global store: session-notes' own encode_project_dir of the
    home directory (the process HOME, so a sandboxed HOME gets its own). Not Claude Code's name."""
    return encode_project_dir("~")


def shared_global_store(cfg):
    """<paths.shared_stores_dir>/<global slug>: the global store both agents use when
    [global] shared is true. Computable whether or not the switch is on (migration needs it)."""
    return os.path.join(cfg["paths"]["shared_stores_dir"], global_slug())


def codex_project_store(root, codex_home):
    """The Codex store for a project folder, named by session-notes' own encode_project_dir."""
    return os.path.join(codex_home, "session-notes", "projects",
                        encode_project_dir(root))


def store_for(scope, agent, cfg):
    """THE resolver for a scope's project store, for `agent` ("claude" or "codex").

    A scope that opted in with `shared_store = true` has one store, the same for both agents:
    <paths.shared_stores_dir>/<slug>. Every other scope keeps its per-agent store: Claude's
    `store` key or ~/.claude/projects/<slug>/memory, Codex's <codex_home>/session-notes/
    projects/<slug>. `scope` is a dict with `root`, plus `shared_store` and (optionally, for a
    custom Claude store) `claude_store`; a resolved scope has no `claude_store` and so gets the
    default Claude store, which is why shared_store.py takes --claude-store. Every reader and writer of a
    project store goes through here (via the resolved scope's `store`)."""
    if agent not in AGENTS:
        raise ConfigError("store_for: agent must be one of %s, got %r" % ("/".join(AGENTS), agent))
    p = cfg["paths"]
    root = scope["root"]
    if scope.get("shared_store"):
        return os.path.join(p["shared_stores_dir"], encode_project_dir(root))
    if agent == "codex":
        return codex_project_store(root, cfg["agent"]["codex_home"])
    return scope.get("claude_store") or os.path.join(
        p["claude_home"], "projects", claude_project_dir(root), "memory")


def _resolve(cfg, base=None, env=None):
    env = os.environ if env is None else env
    a = cfg["agent"]
    kind = (env.get("SESSION_NOTES_AGENT") or a["kind"]).strip()
    if kind not in AGENTS:
        raise ConfigError("agent kind must be one of %s, got %r (from %s)" % (
            "/".join(AGENTS), kind,
            "$SESSION_NOTES_AGENT" if env.get("SESSION_NOTES_AGENT") else "agent.kind"))
    a["kind"] = kind
    a["codex_home"] = _abs(a["codex_home"], base)
    if a["codex_boot_bytes"] <= 0:
        raise ConfigError("agent.codex_boot_bytes must be positive, got %r" % a["codex_boot_bytes"])
    p = cfg["paths"]
    if not isinstance(p["state_dir"], str):
        raise ConfigError("paths.state_dir must be a path string, got %r" % (p["state_dir"],))
    explicit_state = bool(p["state_dir"].strip())
    p["claude_home"] = _abs(p["claude_home"], base)
    home = p["state_home"] = state_home()
    # Tmux-wide state that every agent on the machine must agree on (the bus mailbox,
    # bcast's log, pane state, the pane registry): <state home>/shared, or an explicit
    # state_dir, NOT moved by codex mode. It holds no memory, so the no-piggyback rule
    # below does not apply to it.
    if explicit_state:
        p["state_dir"] = _abs(p["state_dir"], base)
        p["shared_state_dir"] = p["state_dir"]
    else:
        p["state_dir"] = os.path.join(home, kind)
        p["shared_state_dir"] = os.path.join(home, "shared")
    p["last_check"] = (_abs(p["last_check"], base) if p["last_check"].strip()
                       else os.path.join(p["shared_state_dir"], "last-check.json"))
    # A derived store (not named in the config) is created on the first save, so
    # "missing" is normal for it until then; a named one that is missing is a typo.
    p["global_store_derived"] = kind == "codex" or not p["global_store"]
    if not isinstance(p["global_store"], str):
        raise ConfigError("paths.global_store must be a path string, got %r" % (p["global_store"],))
    # The two per-agent global stores, whatever the switch below does: the sources a migration
    # reads (never written by it). `claude_global_store` honors a custom paths.global_store.
    p["claude_global_store"] = _abs(p["global_store"], base) if p["global_store"].strip() else os.path.join(
        p["claude_home"], "projects", claude_project_dir("~"), "memory")
    p["codex_global_store"] = os.path.join(a["codex_home"], "session-notes", "global")
    if kind == "codex":
        notes = os.path.join(a["codex_home"], "session-notes")
        if explicit_state:  # an explicit state_dir describes the Claude side (see above)
            p["state_dir"] = os.path.join(notes, "state")
        p["global_store"] = os.path.join(notes, "global")
    elif not p["global_store"]:
        p["global_store"] = os.path.join(
            p["claude_home"], "projects", claude_project_dir("~"), "memory")
    p["global_store"] = _abs(p["global_store"], base)
    if not isinstance(p["shared_stores_dir"], str) or not p["shared_stores_dir"].strip():
        raise ConfigError("paths.shared_stores_dir must be a non-empty path string, got %r"
                          % (p["shared_stores_dir"],))
    p["shared_stores_dir"] = _abs(p["shared_stores_dir"], base)
    gshared = cfg["global"]["shared"]
    if type(gshared) is not bool:
        raise ConfigError("global.shared must be true or false, got %r" % (gshared,))
    if gshared:
        # ONE resolver for both agents, like store_for() for a scope that opted in.
        p["global_store"] = shared_global_store(cfg)
        p["global_store_derived"] = True
    # The home of the running agent: skills/ and skill-feedback/ live here.
    p["agent_home"] = a["codex_home"] if kind == "codex" else p["claude_home"]
    lv = cfg["live"]
    if not isinstance(lv["path"], str):
        raise ConfigError("live.path must be a path string, got %r" % (lv["path"],))
    if lv["path"].strip():
        lv["path"] = _abs(lv["path"], base)
    else:
        lv["path"] = os.path.join(home, "live", "live-context.md")
    for k in ("max_lines", "max_chars"):
        if type(lv[k]) is not int or lv[k] <= 0:
            raise ConfigError("live.%s must be a positive integer, got %r" % (k, lv[k]))
    scopes = []
    claude_stores = []  # each scope's custom Claude `store` (or ""), parallel to `scopes`
    for i, s in enumerate(cfg["scopes"]):
        if not isinstance(s, dict) or not s.get("name") or not s.get("root"):
            raise ConfigError("scopes[%d] needs a name and a root" % i)
        unknown = set(s) - {"name", "root", "store", "manifest", "worktree_root", "live", "live_file",
                              "shared_store", "shared_store_offer"}
        if unknown:
            raise ConfigError("scopes[%d]: unknown key(s) %s" % (i, sorted(unknown)))
        root = _abs(s["root"], base)
        shared = s.get("shared_store", False)
        if type(shared) is not bool:
            raise ConfigError("scopes[%d] (%s): shared_store must be true or false, got %r"
                              % (i, s["name"], shared))
        offer = s.get("shared_store_offer", True)
        if type(offer) is not bool:
            raise ConfigError("scopes[%d] (%s): shared_store_offer must be true or false, got %r"
                              % (i, s["name"], offer))
        if shared and s.get("store"):
            raise ConfigError("scopes[%d] (%s): shared_store = true and store = %r are exclusive:"
                              " the shared store IS the scope's store" % (i, s["name"], s["store"]))
        # The resolved scope the rest of the code sees: `store` is this agent's store, from
        # the one resolver below.
        claude_store = _abs(s["store"], base) if s.get("store") else ""
        claude_stores.append(claude_store)
        store = store_for({"root": root, "shared_store": shared, "claude_store": claude_store},
                          kind, cfg)
        manifest = s.get("manifest", "")
        if not isinstance(manifest, str):
            raise ConfigError("scopes[%d] (%s): manifest must be a path string" % (i, s["name"]))
        wtr = s.get("worktree_root", "")
        if not isinstance(wtr, str):
            raise ConfigError("scopes[%d] (%s): worktree_root must be a path string" % (i, s["name"]))
        live = s.get("live", "shared")
        if live not in ("shared", "own", "none"):
            raise ConfigError("scopes[%d] (%s): live must be \"shared\", \"own\" or \"none\", got %r"
                              % (i, s["name"], live))
        lf = s.get("live_file", "")
        if not isinstance(lf, str):
            raise ConfigError("scopes[%d] (%s): live_file must be a path string, got %r"
                              % (i, s["name"], lf))
        if live == "own" and not lf.strip():
            raise ConfigError("scopes[%d] (%s): live = \"own\" needs a non-empty live_file"
                              % (i, s["name"]))
        if live != "own" and lf.strip():
            raise ConfigError("scopes[%d] (%s): live_file = %r is only allowed with live = \"own\""
                              " (live is %r)" % (i, s["name"], lf, live))
        if shared and live == "none":
            raise ConfigError("scopes[%d] (%s): shared_store = true is refused for an isolated "
                              "scope (live = %r): a scope with live = \"none\" never shares its SCOPE "
                              "store across agents (the global store is shared in every folder, "
                              "isolated scopes included, when [global] shared = true; live = \"own\" "
                              "may share its scope store)"
                              % (i, s["name"], live))
        # A relative manifest is relative to the scope ROOT, which both agents share.
        scopes.append({"name": s["name"], "root": root, "shared_store": shared,
                       "shared_store_offer": offer,
                       "worktree_root": _abs(wtr, root) if wtr.strip() else "",
                       "store": _abs(store, base),
                       "live": live,
                       "live_file": _abs(lf, root) if lf.strip() else "",
                       "store_derived": shared or kind == "codex" or not s.get("store"),
                       "custom_claude_store": claude_store,   # the `store` key as written, in either agent's mode
                       "manifest": _abs(manifest, root) if manifest.strip() else ""})
    cfg["scopes"] = scopes
    seen = {}
    for s in scopes:
        if s["live"] != "own":
            continue
        real = os.path.realpath(s["live_file"])
        if real == os.path.realpath(lv["path"]):
            raise ConfigError("scopes (%s): live_file %s is the shared live-context file; "
                              "an own file must be a different file" % (s["name"], s["live_file"]))
        if real in seen:
            raise ConfigError("scopes (%s) and (%s) resolve live_file to the same file %s; "
                              "each own scope needs its own" % (seen[real], s["name"], real))
        seen[real] = s["name"]
    # Two owners (scopes, or a scope and the global store) must never share one store dir, for
    # ANY agent: Claude Code's folder encoding maps '/', '.' and '-' alike, so /a/b.c and /a/b-c
    # would silently share one store. Built only from the store resolvers above. Paths are
    # compared by realpath, by device+inode when both exist, and case-folded on a case-insensitive
    # filesystem (roots that differ only in case are one folder there).
    for agent in AGENTS:
        owners = []     # (path, key, label, root, shared_store, custom claude store)

        def find_owner(path):
            key = _store_key(path)
            for o in owners:
                if o[1] == key or _same_dir(o[0], path):
                    return o
            return None

        for s, cs in zip(scopes, claude_stores):
            path = os.path.realpath(store_for({"root": s["root"], "shared_store": s["shared_store"],
                                               "claude_store": cs}, agent, cfg))
            hit = find_owner(path)
            if hit:
                if agent == "claude" and cs and hit[5]:
                    why = ("the two `store` keys are equal; give one scope a distinct `store`")
                elif agent == "claude" and (cs or hit[5]):
                    cust, other = (s["name"], hit[2]) if cs else (hit[2], s["name"])
                    other_shared = hit[4] if cs else s["shared_store"]
                    why = ("scope %s's `store` points at scope %s's %s; give %s a distinct "
                           "`store`, or rename or move a root"
                           % (cust, other, "store" if other_shared else "default store", cust))
                elif agent == "claude" and (s["shared_store"] or hit[4]):
                    why = ("Claude Code's folder encoding maps '/', '.' and '-' alike; rename or move a "
                           "root (a shared_store scope cannot take a distinct `store`)")
                elif agent == "claude":
                    why = ("Claude Code's folder encoding maps '/', '.' and '-' alike; give one a "
                           "distinct `store`, or rename or move a root")
                elif s["shared_store"] or hit[4]:
                    why = "both roots map to one folder name; rename or move a root"
                else:
                    why = ("both roots map to one folder name (a Codex store takes no `store` key); set "
                           "`shared_store = true` on one scope after removing its `store`, if it has one, or rename or move a root")
                raise ConfigError(
                    "scopes (%s, root %s) and (%s, root %s) resolve to the same %s store %s: %s"
                    % (hit[2], hit[3], s["name"], s["root"], agent, path, why))
            owners.append((path, _store_key(path), s["name"], s["root"], s["shared_store"], cs))
        if gshared:
            # the migration sources stay owners too: a scope at home must not sit on them
            gpaths = [shared_global_store(cfg),
                      p["claude_global_store"] if agent == "claude" else p["codex_global_store"]]
        else:
            gpaths = [p["claude_global_store"] if agent == "claude" else p["codex_global_store"]]
        for gpath in gpaths:
            gpath = os.path.realpath(gpath)
            hit = find_owner(gpath)
            if hit:
                fix = ("give the scope a distinct `store` (not with shared_store), or rename or move its root"
                       if agent == "claude" else "rename or move its root")
                if os.path.realpath(hit[3]) == os.path.realpath(os.path.expanduser("~")):
                    raise ConfigError(
                        "scope (%s, root %s) and the global store resolve to the same %s store %s: the "
                        "scope's root is the home folder, so its store IS the global store; %s"
                        % (hit[2], hit[3], agent, gpath, fix))
                raise ConfigError(
                    "scope (%s, root %s) and the global store resolve to the same %s store %s: Claude "
                    "Code's folder encoding maps '/', '.' and '-' alike; %s"
                    % (hit[2], hit[3], agent, gpath, fix))
    w = cfg["wt"]
    if type(w["size_cap_kb"]) is not int or w["size_cap_kb"] <= 0:
        raise ConfigError("wt.size_cap_kb must be a positive integer, got %r" % (w["size_cap_kb"],))
    for k in ("index_feedback_cap", "index_other_cap"):
        v = cfg["memory"][k]
        if type(v) is not int or v <= 0:
            raise ConfigError("memory.%s must be a positive integer, got %r" % (k, v))
    if not all(isinstance(x, str) and x.strip() for x in w["public_repos"]):
        raise ConfigError("wt.public_repos must be a list of path strings")
    tg = cfg["review"]["test_globs"]
    if not isinstance(tg, list) or not all(isinstance(x, str) and x.strip() for x in tg):
        raise ConfigError("review.test_globs must be a list of glob strings, got %r" % (tg,))
    for k in ("model", "codex_model"):
        cfg["review"][k] = cfg["review"][k].strip()   # _merge already enforced the type
    lm = cfg["review"]["large_min_lines"]
    if type(lm) is not int or lm <= 0:
        raise ConfigError("review.large_min_lines must be a positive integer, got %r" % (lm,))
    rd = cfg["review"]["rereview_downgrade"]
    if type(rd) is not bool:
        raise ConfigError("review.rereview_downgrade must be true or false, got %r" % (rd,))
    # Validate every explicit [models] value FIRST: the deprecated alias below overwrites
    # reviewer_large's model, which would otherwise hide a bad explicit value.
    def _bad_chars(v):
        return any(c in '"\\' or ord(c) < 32 or ord(c) == 127 for c in v)
    for agent, table in cfg["models"].items():
        for role, mt in table.items():
            where = "models.%s.%s" % (agent, role)
            mt["model"] = mt["model"].strip()
            if not mt["model"]:
                raise ConfigError("%s.model must not be empty, got %r" % (where, mt["model"]))
            mt["effort"] = mt["effort"].strip()
            if mt["effort"] not in EFFORTS:
                raise ConfigError("%s.effort must be one of %s, got %r"
                                  % (where, "/".join(EFFORTS), mt["effort"]))
            # These values are written inside TOML double quotes (Codex config and profiles).
            for k in ("model", "effort"):
                if _bad_chars(mt[k]):
                    raise ConfigError("%s.%s must not contain a double quote, backslash or "
                                      "control character, got %r" % (where, k, mt[k]))
    # The deprecated [review] aliases: a non-empty value is the reviewer_large model.
    for agent, key in (("claude", "model"), ("codex", "codex_model")):
        if cfg["review"][key]:
            if _bad_chars(cfg["review"][key]):
                raise ConfigError("review.%s must not contain a double quote, backslash or "
                                  "control character, got %r" % (key, cfg["review"][key]))
            cfg["models"][agent]["reviewer_large"]["model"] = cfg["review"][key]
    w["root"] = _abs(w["root"], base) if w["root"].strip() else ""
    w["public_repos"] = [_abs(x, base) for x in w["public_repos"]]
    w["leak_terms"] = _abs(w["leak_terms"], base)
    g = cfg["checkout_guard"]
    for k in ("exempt_repos", "exempt_paths"):
        if not isinstance(g[k], list) or not all(isinstance(x, str) and x.strip() for x in g[k]):
            raise ConfigError("checkout_guard.%s must be a list of non-empty strings, got %r"
                              % (k, g[k]))
    g["exempt_repos"] = [_abs(x, base) for x in g["exempt_repos"]]
    g["exempt_paths"] = [os.path.expanduser(x) for x in g["exempt_paths"]]
    for k in ("skip_basenames", "skip_path_fragments"):
        v = cfg["em_dash"][k]
        if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
            raise ConfigError("em_dash.%s must be a list of non-empty strings, got %r" % (k, v))
    # A leading ~ would never match a real path fragment: expand it, like exempt_paths.
    cfg["em_dash"]["skip_path_fragments"] = [
        os.path.expanduser(x) for x in cfg["em_dash"]["skip_path_fragments"]]
    src = cfg["environment"]["source"]
    if not isinstance(src, str):
        raise ConfigError("environment.source must be a path string, got %r" % (src,))
    cfg["environment"]["source"] = (
        _abs(src, base) if src.strip()
        else os.path.join(base or os.path.dirname(config_path(env)), "environment.md"))
    # Empty means no addendum, like handoff.build_note.
    local = cfg["rules"]["local"]
    cfg["rules"]["local"] = _abs(local, base) if local.strip() else ""
    ld = cfg["skills"]["local_dir"]
    cfg["skills"]["local_dir"] = _abs(ld, base) if ld.strip() else ""
    files = []
    for i, b in enumerate(cfg["budget_file"]):
        if not isinstance(b, dict) or set(b) != {"path", "bytes"}:
            raise ConfigError("budget_file[%d] needs exactly `path` and `bytes`, got %r" % (i, b))
        if not isinstance(b["path"], str) or not b["path"].strip():
            raise ConfigError("budget_file[%d]: path must be a non-empty string" % i)
        if type(b["bytes"]) is not int or b["bytes"] <= 0:
            raise ConfigError("budget_file[%d] (%s): bytes must be a positive integer, got %r"
                              % (i, b["path"], b["bytes"]))
        bpath = _abs(b["path"], base)
        if gshared:
            # An entry written for a per-agent global store follows the file to the shared one.
            for old_store in (p["claude_global_store"], p["codex_global_store"]):
                if _under(bpath, old_store):
                    bpath = os.path.join(p["global_store"], os.path.relpath(
                        os.path.realpath(bpath), os.path.realpath(old_store)))
                    break
        files.append({"path": bpath, "bytes": b["bytes"]})
    cfg["budget_file"] = files
    if kind == "codex":
        # The no-piggyback rule as a mechanism: a codex_home inside claude_home
        # (or a symlink into it) would make "separate memories" false.
        for where in ([p["state_dir"], p["global_store"], lv["path"]]
                      + [s["store"] for s in scopes]
                      + [s["live_file"] for s in scopes if s["live_file"]]):
            if _under(where, p["claude_home"]):
                raise ConfigError("codex mode resolved %s, which is under claude_home %s;"
                                  " point agent.codex_home elsewhere" % (where, p["claude_home"]))
    if cfg["time"]["stale_after_minutes"] <= 0:
        raise ConfigError("time.stale_after_minutes must be positive, got %r"
                          % cfg["time"]["stale_after_minutes"])
    return cfg



def _same_dir(a, b):
    """True when both paths exist and are the same directory (device + inode)."""
    try:
        return os.path.exists(a) and os.path.exists(b) and os.path.samefile(a, b)
    except OSError:
        return False


def _case_insensitive_at(path):
    """True when the filesystem holding `path` (or its nearest existing ancestor) ignores case."""
    cur = os.path.realpath(path)
    while cur and not os.path.exists(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent
    base = os.path.basename(cur)
    if not base or base.swapcase() == base:
        # no letters to flip in this component: look one level up
        parent = os.path.dirname(cur)
        return _case_insensitive_at(parent) if parent != cur else False
    alt = os.path.join(os.path.dirname(cur), base.swapcase())
    return _same_dir(cur, alt)


def _store_key(path):
    """The comparison key for a store path: its realpath, case-folded on a case-insensitive volume."""
    real = os.path.realpath(path)
    return real.lower() if _case_insensitive_at(real) else real


def load(path=None, env=None, *, text=None):
    """The resolved config dict. A missing file means defaults; a malformed
    one raises ConfigError naming the problem (never a silent fallback).
    Pass text to resolve proposed contents against the same config path."""
    cfg = copy.deepcopy(DEFAULTS)
    env = os.environ if env is None else env
    if path is None and env.get("SESSION_NOTES_CONFIG"):
        path = config_path(env)
        if text is None and not os.path.exists(path):
            # Naming a config explicitly and having it ignored is the silent
            # fallback this module refuses; only the default location may be absent.
            raise ConfigError("SESSION_NOTES_CONFIG=%s: no such file" % path)
    path = path or config_path(env)
    if text is None and os.path.islink(path) and not os.path.exists(path):
        # A config kept in another repo and linked here: a dangling link means that repo
        # moved or lost the file. Running on defaults would silently move the state dir.
        raise ConfigError("%s: symlink to missing file %s" % (path, os.readlink(path)))
    if text is None and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            try:
                text = fh.read()
            except UnicodeDecodeError as exc:
                raise ConfigError("%s: %s" % (path, exc)) from None
    base = None
    if text is not None:
        base = os.path.dirname(os.path.abspath(path))
        try:
            data = parse_toml(text)
        except ConfigError as exc:
            raise ConfigError("%s: %s" % (path, exc)) from None
        _merge(cfg, data)
    return _resolve(cfg, base, env)


# Variables that point git at a repository other than the one a folder belongs to. A git hook
# exports them (GIT_CEILING_DIRECTORIES can hide the folder's own repo); every git call that asks
# about a GIVEN folder drops them (GIT_CONFIG_* and the rest still apply).
_REPO_GIT_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
                  "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES")


def git_env(base=None, **extra):
    """A copy of base (default os.environ) without the repo-pointing GIT_* variables."""
    env = {k: v for k, v in (os.environ if base is None else base).items() if k not in _REPO_GIT_VARS}
    env.update(extra)
    return env


def _git_root(cwd):
    import subprocess
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=5, env=git_env())
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def model_line(role, agent=None, cfg=None):
    """`<role>: model=<m> effort=<e> (agent=<a>)` from [models]. The agent defaults to the running
    one (cfg["agent"]["kind"]: $SESSION_NOTES_AGENT, else agent.kind), as bin/review.py picks it."""
    cfg = cfg or load()
    agent = agent or cfg["agent"]["kind"]
    if agent not in AGENTS:
        raise ConfigError("--agent must be one of %s, got %r" % ("/".join(AGENTS), agent))
    roles = cfg["models"][agent]
    if role not in roles:
        raise ConfigError("unknown role %r; roles are %s" % (role, ", ".join(sorted(roles))))
    m = roles[role]
    return "%s: model=%s effort=%s (agent=%s)" % (role, m["model"], m["effort"], agent)


def _deepest_scope(path, cfg):
    best = None
    for s in cfg["scopes"]:
        if _under(path, s["root"]) and (best is None or len(s["root"]) > len(best["root"])):
            best = s
    return best


def _links_back(common, top):
    """True when the main repo's own worktree records name `top` as a linked worktree: some
    <common>/worktrees/*/gitdir points at <top>/.git. A hand-made .git file cannot forge this."""
    want = os.path.realpath(os.path.join(top, ".git"))
    try:
        for n in os.listdir(os.path.join(common, "worktrees")):
            try:
                rec = os.path.join(common, "worktrees", n)
                with open(os.path.join(rec, "gitdir")) as fh:
                    # git >= 2.48 may write a path relative to the record's own directory
                    if os.path.realpath(os.path.join(rec, fh.read().strip())) == want:
                        return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def git_facts(cwd):
    """(main_checkout, toplevel) of the repo holding cwd; (None, None) when cwd is not in a git
    work tree; raises OSError/subprocess.SubprocessError for ANY other answer (git missing or
    hung, a bare repo, dubious ownership, output that is not two absolute paths).
    main != toplevel only for a LINKED worktree whose link is verified both ways (the
    worktree's .git names the main repo, and the main repo's worktrees/*/gitdir names it back);
    a folder whose .git FILE names a main repo that does not name it back (stale, moved or
    forged link) raises SubprocessError: the caller decides whether to fail closed."""
    import subprocess
    out = subprocess.run(["git", "-C", cwd, "rev-parse", "--path-format=absolute",
                          "--git-common-dir", "--show-toplevel"],
                         capture_output=True, text=True, timeout=5, env=git_env(LC_ALL="C"))
    lines = out.stdout.splitlines()
    if out.returncode != 0:
        if "not a git repository" in out.stderr:
            return None, None
        raise subprocess.SubprocessError("git rev-parse exited %d: %s"
                                         % (out.returncode, out.stderr.strip()[:200]))
    if len(lines) != 2 or not all(os.path.isabs(x) for x in lines):
        raise subprocess.SubprocessError("unexpected git rev-parse output: %r" % out.stdout[:200])
    common, top = os.path.realpath(lines[0]), os.path.realpath(lines[1])
    if os.path.basename(common) != ".git" or os.path.dirname(common) == top:
        return top, top
    if not _links_back(common, top):
        raise subprocess.SubprocessError("%s: .git names %s, which does not name it back"
                                         % (top, os.path.dirname(common)))
    return os.path.dirname(common), top


def scope_from_facts(cwd, facts, cfg):
    """THE scope rule. A LINKED worktree belongs to its MAIN checkout's scope (the same spot
    in the main checkout), wherever it lives, even under another scope's root; any other folder
    is matched by its own path (also when the main checkout is in no scope). Deepest root wins. facts is git_facts' (main, top), or None
    when git could not answer (plain path match)."""
    main, top = facts if facts else (None, None)
    if main and main != top:
        hit = _deepest_scope(os.path.normpath(os.path.join(main, os.path.relpath(cwd, top))), cfg)
        if hit:
            return hit
    return _deepest_scope(cwd, cfg)


def scope_for(cwd, cfg=None):
    """The configured scope dict for a working directory, or None, by the one rule in
    scope_from_facts. If git cannot answer, cwd is matched by its own path. The ONE lookup
    behind stores_for, `--scope`, live.py and the skills."""
    import subprocess
    cfg = cfg or load()
    cwd = os.path.realpath(os.path.expanduser(cwd))
    facts = None
    if cfg["scopes"] and os.path.isdir(cwd):
        try:
            facts = git_facts(cwd)
        except (OSError, subprocess.SubprocessError):
            facts = None
    return scope_from_facts(cwd, facts, cfg)


def stores_for(cwd, cfg=None):
    """{"agent", "global", "scope", "root", "project"} for a working directory.

    The configured scope for cwd wins (scope_for: deepest root, a linked worktree outside the
    root matched through its main checkout). With none, codex
    mode falls back to the git root of cwd, keyed like a scope, so every repo gets
    its own Codex store with no config. Claude mode has no fallback: Claude Code's
    own per-project folder already keys on the launch folder. `project` is None when no
    project applies (a bare folder outside any scope or repo)."""
    cfg = cfg or load()
    cwd = os.path.realpath(os.path.expanduser(cwd))
    out = {"agent": cfg["agent"]["kind"], "global": cfg["paths"]["global_store"],
           "scope": None, "root": None, "project": None}
    best = scope_for(cwd, cfg)
    if best:
        out.update(scope=best["name"], root=best["root"], project=best["store"])
    elif cfg["agent"]["kind"] == "codex":
        root = _git_root(cwd)
        if root and os.path.realpath(root) != os.path.realpath(os.path.expanduser("~")):
            out.update(root=root, project=codex_project_store(root, cfg["agent"]["codex_home"]))
    return out


def launch_warning(cwd, cfg=None):
    """The ONE line both agents' SessionStart hooks print for an unsupported launch folder, or "".

    Unsupported: cwd is under a configured scope root but not at it, and cwd's git root is a
    checkout (or worktree) nested STRICTLY inside that scope root. There Codex stops reading
    AGENTS.md at the git root and Claude's autoMemoryDirectory (scope-root settings) does not
    apply, so shared memory and scope notes may not load. Silent: at the scope root itself,
    outside every scope, with no git root, when the git root IS the scope root, and when the
    git root is above the scope root (the scope root then is not inside any checkout)."""
    cfg = cfg or load()
    cwd = os.path.realpath(os.path.expanduser(cwd))
    best = _deepest_scope(cwd, cfg)
    if best is None:
        return ""
    root = os.path.realpath(best["root"])
    if cwd == root:
        return ""
    git = _git_root(cwd)
    if not git:
        return ""
    git = os.path.realpath(git)
    if git == root or not _under(git, root):
        return ""
    return ("session-notes: shared memory and scope notes may not load here (inside a git "
            "checkout under %s). Start Claude/Codex from %s instead." % (best["root"], best["root"]))


def skip_in_codex(tool, why, cfg=None):
    """True (after one line on stdout) when this is a Claude-only check running in
    codex mode. The caller then exits 0: a planned skip, not a failure, so a model
    chaining it after a write does not read the write as failed."""
    try:
        kind = (cfg or load())["agent"]["kind"]
    except ConfigError:
        return False  # the caller's own load() reports the bad config
    if kind != "codex":
        return False
    print("%s: skipped in codex mode (%s)" % (tool, why))
    return True


def state_path(*parts, cfg=None):
    """A path under the state dir (created on demand by callers)."""
    cfg = cfg or load()
    return os.path.join(cfg["paths"]["state_dir"], *parts)


def shared_state_path(*parts, cfg=None):
    """A path under the tmux-wide state dir, the same for every agent (see
    paths.shared_state_dir): bus mailbox, bcast log, pane state, pane registry."""
    cfg = cfg or load()
    return os.path.join(cfg["paths"]["shared_state_dir"], *parts)


def selftest():
    import tempfile
    fails = []

    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(detail)))
        if not cond:
            fails.append(name)

    sample = '''
# comment
[paths]
state_dir = "/tmp/x"   # trailing comment
[time]
timezone = "Europe/Paris"
stale_after_minutes = 30
[[scopes]]
name = "alpha"
root = "/tmp/alpha"
[[scopes]]
name = 'beta'
root = "/tmp/beta"
store = "/tmp/beta-store"
'''
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "c.toml")
        with open(f, "w") as fh:
            fh.write(sample)
        cfg = load(f)
        check("table value", cfg["paths"]["state_dir"] == "/tmp/x")
        check("int value", cfg["time"]["stale_after_minutes"] == 30)
        check("two scopes", [s["name"] for s in cfg["scopes"]] == ["alpha", "beta"])
        check("derived store", cfg["scopes"][0]["store"].endswith(
            "-tmp-alpha/memory"))
        check("explicit store", cfg["scopes"][1]["store"] == "/tmp/beta-store")
        check("defaults kept", cfg["bcast"]["prefix"] == DEFAULTS["bcast"]["prefix"])
        check("last_check derives from shared_state_dir",
              cfg["paths"]["last_check"] == "/tmp/x/last-check.json")
        cx = load(f, env={"SESSION_NOTES_AGENT": "codex"})
        check("last_check stays on the shared state dir in codex mode",
              cx["paths"]["last_check"] == "/tmp/x/last-check.json")
        with open(f, "w") as fh:
            fh.write('[paths]\nlast_check = "sub/lc.json"\n')
        check("explicit last_check is resolved against the config dir",
              load(f)["paths"]["last_check"] == os.path.join(d, "sub", "lc.json"))
        with open(f, "w") as fh:
            fh.write(sample)

        with open(f, "w") as fh:
            fh.write("[paths]\nstat_dir = \"/x\"\n")
        try:
            load(f)
            check("typo key refused", False)
        except ConfigError as exc:
            check("typo key refused", "stat_dir" in str(exc))

        with open(f, "w") as fh:
            fh.write("[time]\nstale_after_minutes = \"soon\"\n")
        try:
            load(f)
            check("wrong type refused", False)
        except ConfigError:
            check("wrong type refused", True)

        with open(f, "w") as fh:
            fh.write('[paths]\nglobal_store = "store/global"\n')
        check("relative to config dir",
              load(f)["paths"]["global_store"] == os.path.join(os.path.realpath(d), "store/global")
              or load(f)["paths"]["global_store"] == os.path.join(d, "store/global"))
        try:
            load(env={"SESSION_NOTES_CONFIG": os.path.join(d, "typo.toml")})
            check("named missing config refused", False)
        except ConfigError as exc:
            check("named missing config refused", "typo.toml" in str(exc))
        with open(f, "w") as fh:
            fh.write('[[budget_file]]\npath = "~/x/CLAUDE.md"\nbytes = 8000\n'
                     '[[budget_file]]\npath = "rel/MEMORY.md"\nbytes = 58000\n')
        bf = load(f)["budget_file"]
        check("budget_file parsed", [b["bytes"] for b in bf] == [8000, 58000]
              and bf[0]["path"] == os.path.expanduser("~/x/CLAUDE.md")
              and bf[1]["path"].endswith(os.path.join("rel", "MEMORY.md")) and os.path.isabs(bf[1]["path"]))
        global _tomllib
        saved, _tomllib = _tomllib, None
        try:
            bf3 = load(f)["budget_file"]
        finally:
            _tomllib = saved
        check("budget_file parsed by the 3.9 fallback parser too", bf3 == bf)
        for bad in ('[[budget_file]]\npath = "a"\n',
                    '[[budget_file]]\npath = "a"\nbytes = 0\n',
                    '[[budget_file]]\npath = "a"\nbytes = "8000"\n',
                    '[[budget_file]]\npath = ""\nbytes = 10\n',
                    '[[budget_file]]\npath = "a"\nbytes = 10\nextra = 1\n'):
            with open(f, "w") as fh:
                fh.write(bad)
            try:
                load(f)
                check("bad budget_file %r refused" % bad, False)
            except ConfigError as exc:
                check("bad budget_file %r refused" % bad, "budget_file[0]" in str(exc))
        with open(f, "w") as fh:
            fh.write('[[scopes]]\nname = "m1"\nroot = "%s/m1"\nmanifest = "notes/scope.md"\n'
                     '[[scopes]]\nname = "m2"\nroot = "%s/m2"\nmanifest = "~/abs/scope.md"\n'
                     '[[scopes]]\nname = "m3"\nroot = "%s/m3"\n' % (d, d, d))
        ms = [s["manifest"] for s in load(f)["scopes"]]
        check("scope stores without `store` are derived",
              all(s["store_derived"] for s in load(f)["scopes"]))
        with open(f, "w") as fh:
            fh.write('[paths]\nglobal_store = "/x/g"\n[[scopes]]\nname = "n"\nroot = "/x/n"\n'
                     'store = "/x/s"\n')
        named = load(f)
        check("a named store is not derived (claude mode)",
              not named["paths"]["global_store_derived"] and not named["scopes"][0]["store_derived"])
        cx = load(f, env={"SESSION_NOTES_AGENT": "codex"})
        check("every codex store is derived", cx["paths"]["global_store_derived"]
              and cx["scopes"][0]["store_derived"])
        with open(f, "w") as fh:
            fh.write('[[scopes]]\nname = "m1"\nroot = "%s/m1"\nmanifest = "notes/scope.md"\n'
                     '[[scopes]]\nname = "m2"\nroot = "%s/m2"\nmanifest = "~/abs/scope.md"\n'
                     '[[scopes]]\nname = "m3"\nroot = "%s/m3"\n' % (d, d, d))
        check("manifest relative to the scope root, ~ expanded, absent = empty",
              ms == [os.path.join(d, "m1", "notes", "scope.md"),
                     os.path.expanduser("~/abs/scope.md"), ""])
        with open(f, "w") as fh:
            fh.write('[[scopes]]\nname = "m1"\nroot = "/x"\nmanifest = 3\n')
        try:
            load(f)
            check("non-string manifest refused", False)
        except ConfigError as exc:
            check("non-string manifest refused", "manifest" in str(exc))
        with open(f, "w") as fh:
            fh.write("")
        check("skills.local_dir defaults to empty (off)", load(f)["skills"]["local_dir"] == "")
        with open(f, "w") as fh:
            fh.write('[skills]\nlocal_dir = "~/skill-addenda"\n')
        want_ld = os.path.join(os.path.expanduser("~"), "skill-addenda")
        check("skills.local_dir: ~ expanded", load(f)["skills"]["local_dir"] == want_ld)
        saved, _tomllib = _tomllib, None
        try:
            ld3 = load(f)["skills"]["local_dir"]
        finally:
            _tomllib = saved
        check("skills.local_dir parsed by the 3.9 fallback parser too", ld3 == want_ld)
        for bad in ('[skills]\nlocal_dir = 3\n', '[skills]\nlocal_dirr = "x"\n'):
            with open(f, "w") as fh:
                fh.write(bad)
            for use_mini in (False, True):
                saved = _tomllib
                if use_mini:
                    _tomllib = None
                try:
                    load(f)
                    check("bad skills table %r refused (mini=%s)" % (bad, use_mini), False)
                except ConfigError as exc:
                    check("bad skills table %r refused (mini=%s)" % (bad, use_mini),
                          "skills" in str(exc))
                finally:
                    _tomllib = saved
        dangling = os.path.join(d, "dangling.toml")
        os.symlink(os.path.join(d, "gone.toml"), dangling)
        try:
            load(dangling)
            check("dangling config symlink refused", False)
        except ConfigError as exc:
            check("dangling config symlink refused", "gone.toml" in str(exc))
        with open(f, "w") as fh:
            fh.write("[time]\nstale_after_minutes = -5\n")
        try:
            load(f)
            check("non-positive minutes refused", False)
        except ConfigError:
            check("non-positive minutes refused", True)
        check("missing file = defaults",
              load(os.path.join(d, "nope.toml"))["scopes"] == [])
        # The state home (was: pin_state_dir pinned a Codex-only machine's state_dir; now the default
        # IS the agent-neutral state home, so nothing is pinned and loading never writes a config).
        with tempfile.TemporaryDirectory() as hd:
            saved_env = {k: os.environ.get(k) for k in ("HOME", "XDG_STATE_HOME")}
            try:
                os.environ["HOME"] = hd
                os.environ["XDG_STATE_HOME"] = os.path.join(hd, "xdg-ignored")  # no env lookup
                cp = os.path.join(hd, "cfg", "config.toml")
                penv = {"SESSION_NOTES_CONFIG": cp}
                want = os.path.join(hd, ".local", "state", "session-notes", "claude")
                check("default state_dir is <state home>/claude, with no existence check",
                      load(os.path.join(hd, "none.toml"), env={})["paths"]["state_dir"] == want)
                os.makedirs(os.path.dirname(cp))
                open(cp, "w").close()
                check("no Claude home: state_dir resolves under ~/.local/state with no config write",
                      load(cp, env=penv)["paths"]["state_dir"] == want and open(cp).read() == "")
                check("a second load changes nothing",
                      load(cp, env=penv)["paths"]["state_dir"] == want and open(cp).read() == "")
                # something creating ~/.claude/session-notes/state later does not redirect the default
                os.makedirs(os.path.join(hd, ".claude", "session-notes", "state"))
                check("the default holds even once ~/.claude/session-notes/state exists",
                      load(cp, env=penv)["paths"]["state_dir"] == want)
                with open(cp, "w") as fh:
                    fh.write("# mine\n[paths]\nclaude_home = \"%s/nochome\"\n[time]\nstale_after_minutes = 5\n" % hd)
                before = open(cp).read()
                check("an existing [paths] table without state_dir gets the default, file untouched",
                      load(cp, env=penv)["paths"]["state_dir"] == want
                      and load(cp, env=penv)["time"]["stale_after_minutes"] == 5
                      and open(cp).read() == before)
                legacy = os.path.join(hd, ".local", "state", "session-notes", "state")
                with open(cp, "w") as fh:
                    fh.write('[paths]\nstate_dir = "%s"\n' % legacy)
                lp = load(cp, env=penv)["paths"]
                check("an existing pinned .../session-notes/state value is honored as explicit",
                      lp["state_dir"] == legacy and lp["shared_state_dir"] == legacy)
                with open(cp, "w") as fh:
                    fh.write('[paths]\nclaude_home = "%s/nochome"\nstate_dir = "%s/mine"\n' % (hd, hd))
                check("an explicit state_dir is never overridden",
                      load(cp, env=penv)["paths"]["state_dir"] == os.path.join(hd, "mine"))
                with open(cp, "w") as fh:
                    fh.write("")
                check("a machine with a Claude home gets the same default, config untouched",
                      load(cp, env=penv)["paths"]["state_dir"] == want and open(cp).read() == "")
            finally:
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        # Codex mode: every path under codex_home, Claude-side overrides ignored.
        with open(f, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s/claude"\nglobal_store = "%s/claude/g"\n'
                     '[agent]\ncodex_home = "%s/codex"\n'
                     '[[scopes]]\nname = "app"\nroot = "%s/app"\nstore = "%s/claude/s"\n'
                     % ((d,) * 5))
        cc = load(f, env={})
        check("claude mode is the default", cc["agent"]["kind"] == "claude"
              and cc["paths"]["global_store"] == os.path.join(d, "claude/g"))
        cx = load(f, env={"SESSION_NOTES_AGENT": "codex"})
        sh = state_home()
        check("tmux-wide state is the same dir for both agents (a Codex pane pulls the "
              "mailbox a Claude loop writes): <state home>/shared; state_dir is <state home>/claude "
              "or /codex",
              cx["paths"]["shared_state_dir"] == cc["paths"]["shared_state_dir"]
              == os.path.join(sh, "shared")
              and cc["paths"]["state_dir"] == os.path.join(sh, "claude")
              and cx["paths"]["state_dir"] == os.path.join(sh, "codex"))
        check("shared_state_path joins under the shared dir",
              shared_state_path("session-bus", cfg=cx)
              == os.path.join(sh, "shared", "session-bus"))
        cxs = [cx["paths"]["global_store"], cx["scopes"][0]["store"]]
        check("codex mode: all stores under codex_home, state under the state home",
              all(x.startswith(os.path.join(d, "codex", "session-notes")) for x in cxs)
              and cx["paths"]["state_dir"].startswith(os.path.join(sh, "codex")))
        check("codex mode: agent_home is codex_home",
              cx["paths"]["agent_home"] == os.path.join(d, "codex"))
        os.makedirs(os.path.join(d, "app", "sub"))
        st = stores_for(os.path.join(d, "app", "sub"), cx)
        check("stores_for: configured scope wins", st["scope"] == "app"
              and st["project"] == cx["scopes"][0]["store"])
        import subprocess
        repo = os.path.join(d, "repo")
        os.makedirs(os.path.join(repo, "deep"))
        # Never let a caller's GIT_DIR / GIT_INDEX_FILE (e.g. from a hook) aim these at a real repo.
        nogit = git_env()
        subprocess.run(["git", "init", "-q", repo], check=True, env=nogit)
        st = stores_for(os.path.join(repo, "deep"), cx)
        check("stores_for: codex falls back to the git root",
              st["project"] == codex_project_store(os.path.realpath(repo), cx["agent"]["codex_home"]))
        check("stores_for: claude has no git fallback",
              stores_for(repo, cc)["project"] is None)
        # scope_for: a linked worktree OUTSIDE the scope root resolves through its main checkout.
        sw = os.path.realpath(os.path.join(d, "sw"))
        main = os.path.join(sw, "proj", "app")
        os.makedirs(main)
        gitenv = dict(nogit, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                      GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")

        def git(*a, cwd=main):
            subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", cwd] + list(a), check=True, env=gitenv,
                           capture_output=True)
        git("init", "-q")
        os.makedirs(os.path.join(main, "src", "deep"))
        open(os.path.join(main, "src", "deep", "f"), "w").close()
        git("add", "-A")
        git("commit", "-q", "-m", "x")
        outside = os.path.join(sw, "wts", "pipeline")
        inside = os.path.join(main, "worktrees", "inner")
        git("worktree", "add", "-q", "-b", "b1", outside)
        git("worktree", "add", "-q", "-b", "b2", inside)
        scfg = {"agent": {"kind": "claude"}, "paths": {"global_store": "/g"},
                "scopes": [{"name": "app", "root": main, "store": "/s", "manifest": ""}]}
        check("scope_for: main checkout unchanged", (scope_for(main, scfg) or {}).get("name") == "app")
        check("scope_for: worktree inside the root unchanged",
              (scope_for(inside, scfg) or {}).get("name") == "app")
        check("scope_for: worktree outside the root resolves",
              (scope_for(outside, scfg) or {}).get("name") == "app")
        check("scope_for: subdir of an outside worktree resolves",
              (scope_for(os.path.join(outside, "src", "deep"), scfg) or {}).get("name") == "app")
        st = stores_for(os.path.join(outside, "src"), scfg)
        check("stores_for: outside worktree gets the scope store",
              st["scope"] == "app" and st["project"] == "/s" and st["root"] == main, st)
        plain = os.path.join(sw, "plain")
        os.makedirs(plain)
        check("scope_for: plain dir outside resolves to None", scope_for(plain, scfg) is None)
        other = os.path.join(sw, "other")
        os.makedirs(other)
        git("init", "-q", cwd=other)
        check("scope_for: unrelated repo resolves to None", scope_for(other, scfg) is None)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = os.path.join(d, "no-such-bin")
        try:
            check("scope_for: git missing resolves to None (and does not raise)",
                  scope_for(outside, scfg) is None)
            check("scope_for: git missing leaves plain cwd matching alone",
                  (scope_for(main, scfg) or {}).get("name") == "app")
        finally:
            os.environ["PATH"] = old_path
        bare = os.path.join(sw, "bare.git")
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True, capture_output=True, env=nogit)
        check("scope_for: bare repo resolves to None", scope_for(bare, scfg) is None)
        # A hand-made .git file naming another repo's worktree record is not a linked worktree.
        forged = os.path.join(sw, "forged")
        os.makedirs(forged)
        admin = os.path.join(main, ".git", "worktrees", os.listdir(os.path.join(main, ".git", "worktrees"))[0])
        with open(os.path.join(forged, ".git"), "w") as fh:
            fh.write("gitdir: %s\n" % admin)
        check("scope_for: a forged .git file resolves to None", scope_for(forged, scfg) is None)
        try:
            git_facts(forged)
            got = "answered"
        except subprocess.SubprocessError:
            got = "raised"
        check("git_facts: a forged .git file raises (unverified link)", got == "raised")
        check("git_facts: a real linked worktree reports its main checkout",
              git_facts(outside) == (main, os.path.realpath(outside)))
        # A worktree of scope A's repo placed under scope B's root belongs to A (its main checkout).
        broot = os.path.join(sw, "bee")
        os.makedirs(broot)
        under_b = os.path.join(broot, "wt-of-app")
        git("worktree", "add", "-q", "-b", "b3", under_b)
        bcfg = dict(scfg, scopes=scfg["scopes"] + [{"name": "bee", "root": broot, "store": "/b",
                                                    "manifest": ""}])
        check("scope_for: a worktree of A under B's root resolves to A",
              (scope_for(under_b, bcfg) or {}).get("name") == "app")
        check("scope_for: a plain folder under B's root resolves to B",
              (scope_for(os.path.join(broot), bcfg) or {}).get("name") == "bee")
        # A worktree of an UNSCOPED repo under B's root keeps matching by its own path (B).
        cp = subprocess.run(["git", "--version"], capture_output=True, text=True, env=nogit).stdout
        un = os.path.join(sw, "unscoped-repo")
        os.makedirs(un)
        git("init", "-q", cwd=un)
        git("commit", "-q", "--allow-empty", "-m", "i", cwd=un)
        un_wt = os.path.join(broot, "wt-of-unscoped")
        git("worktree", "add", "-q", "-b", "b4", un_wt, cwd=un)
        check("scope_for: a worktree of an unscoped repo under B's root resolves to B",
              (scope_for(un_wt, bcfg) or {}).get("name") == "bee")
        # git >= 2.48: --relative-paths writes a relative gitdir record; it must still verify.
        ver = tuple(int(x) for x in re.findall(r"\d+", cp)[:2]) if re.search(r"\d", cp) else (0, 0)
        if ver >= (2, 48):
            rel = os.path.join(sw, "wts", "rel")
            git("worktree", "add", "-q", "--relative-paths", "-b", "b5", rel)
            check("scope_for: a relative-paths worktree outside the root resolves",
                  (scope_for(rel, scfg) or {}).get("name") == "app"
                  and git_facts(rel) == (main, os.path.realpath(rel)))
        else:
            print("skip scope_for: relative-paths worktree (git %s is older than 2.48)" % cp.strip())
        # An inherited repo-pointing GIT_* must not answer for the folder asked about, nor be touched.
        thr = os.path.join(sw, "throwaway")
        os.makedirs(thr)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", thr,
                        "init", "-q"], check=True, env=nogit)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", thr,
                        "commit", "-q", "--allow-empty", "-m", "i"], check=True, env=nogit)

        def thr_state():
            return [subprocess.run(["git", "-C", thr] + list(a), capture_output=True, text=True,
                                   env=nogit).stdout for a in (("rev-parse", "HEAD"), ("branch", "-a"),
                                                              ("config", "core.bare"),
                                                              ("rev-parse", "--abbrev-ref", "HEAD"))]
        before = thr_state()
        saved = {k: os.environ.get(k) for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        os.environ.update(GIT_DIR=os.path.join(thr, ".git"), GIT_WORK_TREE=thr,
                          GIT_INDEX_FILE=os.path.join(thr, ".git", "index"))
        try:
            got = ((scope_for(outside, scfg) or {}).get("name"), scope_for(plain, scfg),
                   _git_root(main), git_facts(outside), launch_warning(main, scfg))
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        check("inherited GIT_DIR: scope_for, _git_root, git_facts, launch_warning answer about the folder",
              got == ("app", None, main, (main, os.path.realpath(outside)), ""), got)
        check("inherited GIT_DIR: the throwaway repo is unchanged (HEAD, branches, core.bare)",
              thr_state() == before)
        rc = subprocess.run([sys.executable, os.path.realpath(__file__), "--scope", "--cwd", outside],
                            env=dict(os.environ, HOME=d, SESSION_NOTES_CONFIG=f),
                            capture_output=True, text=True, timeout=60)
        check("CLI --scope runs and prints the four keys",
              rc.returncode == 0 and set(json.loads(rc.stdout)) == {"name", "root", "store", "manifest"},
              (rc.returncode, rc.stdout, rc.stderr))
        try:
            load(f, env={"SESSION_NOTES_AGENT": "gpt"})
            check("bad agent refused", False)
        except ConfigError as exc:
            check("bad agent refused", "SESSION_NOTES_AGENT" in str(exc))
        with open(f, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s/claude"\n[agent]\ncodex_home = "%s/claude/cx"\n'
                     % (d, d))
        try:
            load(f, env={"SESSION_NOTES_AGENT": "codex"})
            check("codex store under claude_home refused", False)
        except ConfigError as exc:
            check("codex store under claude_home refused", "under claude_home" in str(exc))
        import contextlib
        import io
        with open(f, "w") as fh:
            fh.write("")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            os.environ["SESSION_NOTES_AGENT"] = "codex"
            try:
                skipped = skip_in_codex("t", "why", load(f))
            except ConfigError:
                skipped = None
            finally:
                os.environ.pop("SESSION_NOTES_AGENT", None)
        check("skip_in_codex in codex mode", skipped is True and "skipped in codex mode" in buf.getvalue())
        check("skip_in_codex in claude mode", skip_in_codex("t", "why", load(f, env={})) is False)
    # [wt] defaults and the scope worktree_root key.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "w.toml")
        with open(f, "w") as fh:
            fh.write('[wt]\nsize_cap_kb = 7\npublic_repos = ["~/pub", "rel"]\nroot = "wts"\n'
                     '[[scopes]]\nname = "a"\nroot = "%s/a"\nworktree_root = "wt"\n'
                     '[[scopes]]\nname = "b"\nroot = "%s/b"\nworktree_root = "/abs/wt"\n'
                     '[[scopes]]\nname = "c"\nroot = "%s/c"\n' % (d, d, d))
        c = load(f)
        check("wt keys resolve", c["wt"]["size_cap_kb"] == 7 and c["wt"]["root"] == os.path.join(d, "wts")
              and c["wt"]["public_repos"] == [os.path.expanduser("~/pub"), os.path.join(d, "rel")]
              and c["wt"]["token_command"] == "gh auth token")
        check("scope worktree_root: relative, absolute, unset",
              [s["worktree_root"] for s in c["scopes"]] == [os.path.join(d, "a", "wt"), "/abs/wt", ""])
        with open(f, "w") as fh:
            fh.write("[wt]\nsize_cap_kb = 0\n")
        try:
            load(f)
            check("wt.size_cap_kb 0 refused", False)
        except ConfigError:
            check("wt.size_cap_kb 0 refused", True)
    # [wt].pre_commit and [memory] caps: defaults, kept values, bad values named.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "m.toml")
        dflt = load(os.path.join(d, "none.toml"))
        check("wt.pre_commit defaults off", dflt["wt"]["pre_commit"] is False)
        check("memory caps default to 110 and 80",
              dflt["memory"]["index_feedback_cap"] == 110 and dflt["memory"]["index_other_cap"] == 80)
        with open(f, "w") as fh:
            fh.write("[wt]\npre_commit = true\n[memory]\nindex_feedback_cap = 5\nindex_other_cap = 6\n")
        got = load(f)
        check("wt.pre_commit and memory caps kept",
              got["wt"]["pre_commit"] is True and got["memory"]["index_feedback_cap"] == 5
              and got["memory"]["index_other_cap"] == 6)
        for body, key in (('[wt]\npre_commit = "yes"\n', "wt.pre_commit"),
                          ('[wt]\npre_commit = 1\n', "wt.pre_commit"),
                          ('[memory]\nindex_feedback_cap = 0\n', "memory.index_feedback_cap"),
                          ('[memory]\nindex_other_cap = -3\n', "memory.index_other_cap"),
                          ('[memory]\nindex_other_cap = true\n', "memory.index_other_cap"),
                          ('[memory]\nindex_feedback_cap = "9"\n', "memory.index_feedback_cap")):
            with open(f, "w") as fh:
                fh.write(body)
            try:
                load(f)
                check("%s bad value refused" % key, False)
            except ConfigError as exc:
                check("%s bad value refused: %s" % (key, body.split("\n")[1]), key in str(exc))
    # [checkout_guard] defaults and validation.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "g.toml")
        with open(f, "w") as fh:
            fh.write("")
        c = load(f)
        check("checkout_guard defaults empty", c["checkout_guard"] == {
            "exempt_repos": [], "exempt_paths": []})
        with open(f, "w") as fh:
            fh.write('[checkout_guard]\nexempt_repos = ["~/r", "rel"]\nexempt_paths = ["~/x/*.md"]\n')
        c = load(f)["checkout_guard"]
        check("checkout_guard repos resolved, paths ~ expanded",
              c["exempt_repos"] == [os.path.expanduser("~/r"), os.path.join(d, "rel")]
              and c["exempt_paths"] == [os.path.expanduser("~/x/*.md")])
        for key, bad in (("exempt_repos", '["a", ""]'), ("exempt_paths", '[1]'),
                         ("exempt_repos", '"a"')):
            with open(f, "w") as fh:
                fh.write("[checkout_guard]\n%s = %s\n" % (key, bad))
            try:
                load(f)
                check("bad checkout_guard.%s %s refused" % (key, bad), False)
            except ConfigError as exc:
                check("bad checkout_guard.%s %s refused" % (key, bad),
                      "checkout_guard." + key in str(exc))
    # [live] default path: same in both agent modes, outside claude_home.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "l.toml")
        with open(f, "w") as fh:
            fh.write("")
        home = os.path.expanduser("~")
        cc = load(f, env={})
        cx = load(f, env={"SESSION_NOTES_AGENT": "codex"})
        want = os.path.join(home, ".local", "state", "session-notes", "live", "live-context.md")
        check("live.path default, claude and codex mode identical",
              cc["live"]["path"] == cx["live"]["path"] == want)
        check("live.path default is not under claude_home",
              not _under(cc["live"]["path"], cc["paths"]["claude_home"]))
        with open(f, "w") as fh:
            fh.write('[live]\npath = "%s/mine.md"\n' % d)
        check("explicit live.path wins",
              load(f, env={})["live"]["path"] == os.path.join(d, "mine.md"))
        with open(f, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s/ch"\n[live]\npath = "%s/ch/x.md"\n' % (d, d))
        try:
            load(f, env={"SESSION_NOTES_AGENT": "codex"})
            check("codex mode refuses a live.path under claude_home", False)
        except ConfigError as exc:
            check("codex mode refuses a live.path under claude_home", "claude_home" in str(exc))
    # [em_dash] defaults and validation.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "e.toml")
        check("em_dash defaults empty", load(os.path.join(d, "none.toml"))["em_dash"]
              == {"skip_basenames": [], "skip_path_fragments": []})
        with open(f, "w") as fh:
            fh.write('[em_dash]\nskip_basenames = ["A.md"]\nskip_path_fragments = ["/x/"]\n')
        check("em_dash lists kept", load(f)["em_dash"]
              == {"skip_basenames": ["A.md"], "skip_path_fragments": ["/x/"]})
        with open(f, "w") as fh:
            fh.write('[em_dash]\nskip_path_fragments = ["~/scratch/"]\n')
        check("em_dash.skip_path_fragments: leading ~ expanded",
              load(f)["em_dash"]["skip_path_fragments"] == [os.path.expanduser("~/scratch/")])
        for key, bad in (("skip_basenames", '"A.md"'), ("skip_path_fragments", "[1]"),
                         ("skip_basenames", '[""]')):
            with open(f, "w") as fh:
                fh.write("[em_dash]\n%s = %s\n" % (key, bad))
            try:
                load(f)
                check("bad em_dash.%s %s refused" % (key, bad), False)
            except ConfigError as exc:
                check("bad em_dash.%s %s refused" % (key, bad), "em_dash." + key in str(exc))
    # [review].test_globs: default empty, a list is kept, a non-list names the key.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "r.toml")
        check("review.test_globs defaults empty",
              load(os.path.join(d, "none.toml"))["review"]["test_globs"] == [])
        with open(f, "w") as fh:
            fh.write('[review]\ntest_globs = ["data/*.json"]\n')
        check("review.test_globs kept", load(f)["review"]["test_globs"] == ["data/*.json"])
        with open(f, "w") as fh:
            fh.write('[review]\ntest_globs = "data/*.json"\n')
        try:
            load(f)
            check("review.test_globs non-list refused", False)
        except ConfigError as exc:
            check("review.test_globs non-list refused", "review.test_globs" in str(exc))
    # [workflow].enabled and [review].model / codex_model: defaults, kept values, bad types named.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "w.toml")
        dflt = load(os.path.join(d, "none.toml"))
        check("workflow.enabled defaults off", dflt["workflow"]["enabled"] is False)
        check("review.model and codex_model default empty",
              dflt["review"]["model"] == "" and dflt["review"]["codex_model"] == "")
        with open(f, "w") as fh:
            fh.write('[workflow]\nenabled = true\n[review]\nmodel = " big "\ncodex_model = "cx"\n')
        got = load(f)
        check("workflow.enabled true kept", got["workflow"]["enabled"] is True)
        check("review.model and codex_model kept (trimmed)",
              got["review"]["model"] == "big" and got["review"]["codex_model"] == "cx")
        for body, key in (('[workflow]\nenabled = "yes"\n', "workflow.enabled"),
                          ('[workflow]\nenabled = 1\n', "workflow.enabled"),
                          ('[review]\nmodel = 3\n', "review.model"),
                          ('[review]\ncodex_model = true\n', "review.codex_model")):
            with open(f, "w") as fh:
                fh.write(body)
            try:
                load(f)
                check("%s bad value refused" % key, False)
            except ConfigError as exc:
                check("%s bad value refused: %s" % (key, body.split("\n")[1]), key in str(exc))
    # [models] and [review].large_min_lines: defaults, overrides, the deprecated aliases, refusals.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "m.toml")
        dflt = load(os.path.join(d, "none.toml"))
        mc, mx = dflt["models"]["claude"], dflt["models"]["codex"]
        check("models claude defaults",
              [(r, mc[r]["model"]) for r in sorted(mc)] == [
                  ("builder", "sonnet"), ("reviewer_docs", "sonnet"), ("reviewer_large", "fable"),
                  ("reviewer_small", "opus"), ("session", "opus")])
        check("models codex defaults",
              [(r, mx[r]["model"]) for r in sorted(mx)] == [
                  ("builder", "gpt-6.2-sol"), ("reviewer_docs", "gpt-6.2-sol"),
                  ("reviewer_large", "gpt-6.2-astra"), ("reviewer_small", "gpt-6.2-astra"),
                  ("session", "gpt-6.2-astra")])
        check("models: effort is medium for every role and tier, both agents",
              all(t[r]["effort"] == "medium" for t in (mc, mx) for r in t))
        check("model_line: every role, claude then codex, matches the table",
              all(model_line(r, a, dflt) == "%s: model=%s effort=%s (agent=%s)" % (
                  r, dflt["models"][a][r]["model"], dflt["models"][a][r]["effort"], a)
                  for a in AGENTS for r in dflt["models"][a]))
        check("model_line: builder claude and codex",
              model_line("builder", "claude", dflt) == "builder: model=sonnet effort=medium (agent=claude)"
              and model_line("builder", "codex", dflt) == "builder: model=gpt-6.2-sol effort=medium (agent=codex)")
        cxcfg = copy.deepcopy(dflt)
        cxcfg["agent"]["kind"] = "codex"
        check("model_line: the agent defaults to the running one",
              model_line("session", None, cxcfg).endswith("(agent=codex)")
              and model_line("session", None, dflt).endswith("(agent=claude)"))
        for bad_role, bad_agent, want in (("nope", "claude", "unknown role"),
                                          ("builder", "gemini", "--agent")):
            try:
                model_line(bad_role, bad_agent, dflt)
                got = "no error"
            except ConfigError as exc:
                got = str(exc)
            check("model_line: %s %s refused" % (bad_role, bad_agent), want in got, got)
        import subprocess
        here = os.path.abspath(__file__)
        empty = os.path.join(d, "empty.toml")
        open(empty, "w").close()
        sb = dict(os.environ, SESSION_NOTES_CONFIG=empty, HOME=d)
        sb.pop("SESSION_NOTES_AGENT", None)
        ok = subprocess.run([sys.executable, here, "--model", "reviewer_large", "--agent", "codex"],
                            capture_output=True, text=True, env=sb)
        check("CLI --model prints the line",
              ok.returncode == 0 and ok.stdout.strip() ==
              "reviewer_large: model=gpt-6.2-astra effort=medium (agent=codex)", (ok.stdout, ok.stderr))
        bad = subprocess.run([sys.executable, here, "--model", "nope"],
                             capture_output=True, text=True, env=sb)
        check("CLI --model with an unknown role exits nonzero",
              bad.returncode != 0 and "unknown role" in bad.stderr, bad.stderr)
        check("review.large_min_lines defaults to 80", dflt["review"]["large_min_lines"] == 80)
        check("review.rereview_downgrade defaults to true",
              dflt["review"]["rereview_downgrade"] is True)
        with open(f, "w") as fh:
            fh.write('[review]\nrereview_downgrade = false\n')
        check("review.rereview_downgrade false is kept",
              load(f)["review"]["rereview_downgrade"] is False)
        with open(f, "w") as fh:
            fh.write('[models.claude.reviewer_small]\nmodel = " haiku "\neffort = "high"\n'
                     '[models.codex.session]\neffort = "xhigh"\n[review]\nlarge_min_lines = 40\n')
        got = load(f)["models"]
        check("models override: model trimmed, effort kept",
              got["claude"]["reviewer_small"] == {"model": "haiku", "effort": "high"})
        check("models override leaves siblings and the other agent alone",
              got["claude"]["reviewer_docs"]["model"] == "sonnet"
              and got["codex"]["session"] == {"model": "gpt-6.2-astra", "effort": "xhigh"})
        check("review.large_min_lines override", load(f)["review"]["large_min_lines"] == 40)
        with open(f, "w") as fh:
            fh.write('[review]\nmodel = " m1 "\ncodex_model = "c1"\n')
        got = load(f)["models"]
        check("deprecated [review] model / codex_model override reviewer_large's model",
              got["claude"]["reviewer_large"] == {"model": "m1", "effort": "medium"}
              and got["codex"]["reviewer_large"] == {"model": "c1", "effort": "medium"})
        with open(f, "w") as fh:
            fh.write('[models.claude.reviewer_large]\nmodel = "x"\neffort = "high"\n'
                     '[review]\nmodel = "m2"\n')
        got = load(f)["models"]["claude"]["reviewer_large"]
        check("the alias wins over [models] for the model only, effort kept",
              got == {"model": "m2", "effort": "high"})
        for body, key in (
                ('[models.claude.reviewer_huge]\nmodel = "x"\n', "models.claude.reviewer_huge"),
                ('[models.gemini.session]\nmodel = "x"\n', "models.gemini"),
                ('[models.claude.session]\nspeed = "x"\n', "models.claude.session.speed"),
                ('[models.claude.session]\nmodel = ""\n', "models.claude.session.model"),
                ('[models.claude.session]\nmodel = "  "\n', "models.claude.session.model"),
                ('[models.codex.builder]\nmodel = 3\n', "models.codex.builder.model"),
                ('[models.codex.builder]\neffort = "max"\n', "models.codex.builder.effort"),
                ('[models.codex.builder]\neffort = ""\n', "models.codex.builder.effort"),
                ('[models.claude]\nsession = "opus"\n', "models.claude.session"),
                ('[review]\nlarge_min_lines = 0\n', "review.large_min_lines"),
                ('[review]\nlarge_min_lines = -5\n', "review.large_min_lines"),
                ('[review]\nlarge_min_lines = "80"\n', "review.large_min_lines"),
                ('[review]\nrereview_downgrade = "no"\n', "review.rereview_downgrade"),
                ('[review]\nrereview_downgrade = 1\n', "review.rereview_downgrade"),
                ('[models.codex.builder]\nmodel = "a\\\\b"\n', "models.codex.builder.model"),
                ('[models.codex.builder]\nmodel = "a\\tb"\n', "models.codex.builder.model"),
                ('[models.codex.builder]\neffort = "a\\u0001"\n', "models.codex.builder.effort"),
                ('[review]\ncodex_model = "a\\\\b"\n', "review.codex_model")):
            with open(f, "w") as fh:
                fh.write(body)
            try:
                load(f)
                check("refused: %s" % body.replace("\n", " "), False)
            except ConfigError as exc:
                check("refused: %s" % body.replace("\n", " "), key in str(exc), str(exc))
    # G2 (#203): a bad explicit reviewer_large model is reported even when the alias is also set.
    with tempfile.TemporaryDirectory() as td2:
        f2 = os.path.join(td2, "config.toml")
        with open(f2, "w") as fh:
            fh.write('[review]\ncodex_model = "ok"\n[models.codex.reviewer_large]\nmodel = "a\\\\b"\n')
        try:
            load(f2)
            check("G2: bad explicit reviewer_large model with the alias set is refused", False)
        except ConfigError as exc:
            check("G2: bad explicit reviewer_large model with the alias set is refused",
                  "models.codex.reviewer_large.model" in str(exc), str(exc))
    # --model argument errors (the CLI, run as a subprocess in a throwaway HOME).
    import subprocess
    with tempfile.TemporaryDirectory() as hd:
        envs = dict(os.environ, HOME=hd, SESSION_NOTES_CONFIG="")
        envs.pop("SESSION_NOTES_AGENT", None)

        def cli(*args):
            r = subprocess.run([sys.executable, os.path.realpath(__file__)] + list(args),
                               env=envs, capture_output=True, text=True, timeout=60)
            return r.returncode, r.stdout + r.stderr
        rc, txt = cli("--model", "builder", "--agent")
        check("--model builder --agent (no value) fails with a clear message",
              rc != 0 and "--agent needs a value" in txt, (rc, txt))
        rc, txt = cli("--model", "--agent", "codex")
        check("--model --agent codex fails: --model needs a role",
              rc != 0 and "--model needs a role" in txt, (rc, txt))
        rc, txt = cli("--model", "builder", "--agent", "--model")
        check("--agent followed by another flag fails", rc != 0 and "--agent needs a value" in txt, (rc, txt))
        rc, txt = cli("--model", "builder", "--agent", "codex")
        check("--model builder --agent codex still works",
              rc == 0 and txt.startswith("builder: model=") and "(agent=codex)" in txt, (rc, txt))
    # The subset parser itself (the only one on Python < 3.11): dotted table headers.
    got = _parse_mini('[a.b.c]\nx = 1\n[a.b]\ny = "z"\n[a.d]\nw = true\n')
    check("mini parser: dotted table headers nest",
          got == {"a": {"b": {"c": {"x": 1}, "y": "z"}, "d": {"w": True}}}, got)
    try:
        _parse_mini('[a]\nb = 1\n[a.b]\nx = 1\n')
        check("mini parser: a dotted header over a plain value refused", False)
    except ConfigError as exc:
        check("mini parser: a dotted header over a plain value refused", "a.b" in str(exc))
    # tomllib parity: a repeated table header or key is refused; an implicit parent may be
    # written later, once.
    check("mini parser: a parent table after its child is accepted",
          _parse_mini('[a.b]\nx = 1\n[a]\ny = 2\n') == {"a": {"b": {"x": 1}, "y": 2}})
    for bad in ('[a]\nx = 1\n[a]\ny = 2\n', '[a.b]\nx = 1\n[a.b]\ny = 2\n',
                '[review]\nm = 1\n[models.c.d]\ny = 2\n[review]\nl = 3\n',
                '[a]\nx = 1\nx = 2\n', '[a.b]\nx = 1\n[a]\nb = 2\n'):
        try:
            _parse_mini(bad)
            check("mini parser: duplicate refused %r" % bad, False)
        except ConfigError as exc:
            check("mini parser: duplicate refused %r" % bad,
                  "twice" in str(exc) or "clashes" in str(exc) or "defined" in str(exc), exc)
    for bad in ('scopes = []\n[[scopes]]\nx = 1\n', '[scopes]\nx = 1\n[[scopes]]\ny = 2\n'):
        try:
            _parse_mini(bad)
            check("mini parser: [[x]] over an existing value refused %r" % bad, False)
        except ConfigError as exc:
            check("mini parser: [[x]] over an existing value refused %r" % bad,
                  "[[scopes]]" in str(exc) and "line" in str(exc), exc)
    check("mini parser: a repeated [[x]] still appends",
          _parse_mini('[[s]]\na = 1\n[[s]]\na = 2\n') == {"s": [{"a": 1}, {"a": 2}]})
    if _tomllib is not None:
        for good in ('[a.b.c]\nx = 1\n[a.b]\ny = "z"\n[a.d]\nw = true\n',
                     '[a.b]\nx = 1\n[a]\ny = 2\n'):
            check("mini parser agrees with tomllib on %r" % good,
                  _parse_mini(good) == _tomllib.loads(good))
        for bad in ('[a]\nx = 1\n[a]\ny = 2\n', '[a.b]\nx = 1\n[a.b]\ny = 2\n',
                    '[a]\nx = 1\nx = 2\n', '[a.b]\nx = 1\n[a]\nb = 2\n',
                    'scopes = []\n[[scopes]]\nx = 1\n',
                    '[scopes]\nx = 1\n[[scopes]]\ny = 2\n'):
            try:
                _tomllib.loads(bad)
                check("tomllib refuses %r (premise of the parity cases)" % bad, False)
            except _tomllib.TOMLDecodeError:
                check("tomllib refuses %r (premise of the parity cases)" % bad, True)
    for bad in ('[a..b]\n', '[.a]\n', '[a.]\n'):
        try:
            _parse_mini(bad)
            check("mini parser: malformed header refused %r" % bad, False)
        except ConfigError:
            check("mini parser: malformed header refused %r" % bad, True)
    # shared_store: default off, one resolver for both agents, refused where it would leak.
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "s.toml")
        with open(f, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s/c"\nshared_stores_dir = "%s/st"\n[agent]\ncodex_home = "%s/x"\n'
                     '[[scopes]]\nname = "p"\nroot = "/r/p"\nshared_store = true\n'
                     '[[scopes]]\nname = "q"\nroot = "/r/q"\n' % (d, d, d))
        envs = {a: {"SESSION_NOTES_AGENT": a} for a in AGENTS}
        got = {a: {s["name"]: s for s in load(f, env=envs[a])["scopes"]} for a in AGENTS}
        check("shared_store: both agents resolve the one shared path",
              got["claude"]["p"]["store"] == got["codex"]["p"]["store"] == os.path.join(d, "st", "-r-p"))
        check("shared_store: a scope that did not opt in keeps its per-agent store",
              got["claude"]["q"]["store"] == os.path.join(d, "c", "projects", "-r-q", "memory")
              and got["codex"]["q"]["store"] == os.path.join(d, "x", "session-notes", "projects", "-r-q")
              and not got["claude"]["q"]["shared_store"])
        check("shared_store: default shared_stores_dir is under ~/.local/share",
              load(os.path.join(d, "none.toml"))["paths"]["shared_stores_dir"]
              == os.path.expanduser("~/.local/share/session-notes/stores"))
    # shared_store refusals name their reason (real newlines in the fixtures), with loading controls
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "r.toml")
        head = '[paths]\nshared_stores_dir = "%s/st"\n' % d
        for tag, body, want in (
                ("live = none", 'shared_store = true\nlive = "none"\n', "isolated scope"),
                ("store set", 'shared_store = true\nstore = "%s/s"\n' % d, "exclusive"),
                ("a string", 'shared_store = "yes"\n', "must be true or false")):
            with open(f, "w") as fh:
                fh.write(head + '[[scopes]]\nname = "x"\nroot = "/r/x"\n' + body)
            try:
                load(f)
                got = "loaded"
            except ConfigError as exc:
                got = str(exc)
            check("shared_store refused with %s" % tag, want in got and "shared_store" in got
                  and "cannot parse" not in got, got)
        for tag, body in (("false + live none", 'shared_store = false\nlive = "none"\n'),
                          ("true + live own", 'shared_store = true\nlive = "own"\nlive_file = "%s/l.md"\n' % d),
                          ("false + store", 'shared_store = false\nstore = "%s/s"\n' % d)):
            with open(f, "w") as fh:
                fh.write(head + '[[scopes]]\nname = "x"\nroot = "/r/x"\n' + body)
            check("control loads: shared_store %s" % tag, bool(load(f)["scopes"]))
        # live = own + shared_store = true: accepted, shares its store, and its live feed stays its own file
        with open(f, "w") as fh:
            fh.write(head + '[[scopes]]\nname = "x"\nroot = "/r/x"\nshared_store = true\nlive = "own"\n'
                     'live_file = "%s/l.md"\n' % d)
        sx = load(f)["scopes"][0]
        check("shared_store + live = own: accepted, store shared, live_file stays its own",
              sx["shared_store"] is True and sx["live"] == "own"
              and sx["live_file"] == os.path.join(d, "l.md")
              and sx["store"] == store_for({"root": "/r/x", "shared_store": True}, "claude", load(f)))
    # Two store owners resolving to one store dir are refused at load, for EVERY agent.
    with tempfile.TemporaryDirectory() as d:
        d = os.path.realpath(d)
        saved_home = os.environ.get("HOME")
        os.environ["HOME"] = d
        try:
            f = os.path.join(d, "col.toml")
            head = ('[paths]\nclaude_home = "%s/c"\nshared_stores_dir = "%s/st"\n[agent]\ncodex_home = "%s/x"\n'
                    % (d, d, d))

            def attempt(body, glob=""):
                with open(f, "w") as fh:
                    fh.write(head + glob + body)
                try:
                    load(f)
                    return "loaded"
                except ConfigError as exc:
                    return str(exc)

            def sc(name, root, extra=""):
                return '[[scopes]]\nname = "%s"\nroot = "%s"\n%s' % (name, root, extra)

            check("collision fixtures sit under the tempdir", _under(f, d))
            got = attempt(sc("A", "/a/b.c") + sc("B", "/a/b-c"))
            check("collision: /a/b.c vs /a/b-c refused for claude, naming both owners",
                  "scopes (A, root /a/b.c) and (B, root /a/b-c) resolve to the same claude store "
                  + os.path.join(d, "c", "projects", "-a-b-c", "memory") in got, got)
            got = attempt(sc("A", "/a/b.c", "shared_store = true\n") + sc("B", "/a/b-c", "shared_store = true\n"))
            check("collision: shared_store pair refused",
                  "scopes (A, root /a/b.c) and (B, root /a/b-c) resolve to the same claude store "
                  + os.path.join(d, "st", "-a-b-c") in got, got)
            got = attempt(sc("A", "/a/b.c", 'store = "%s/own"\n' % d) + sc("B", "/a/b-c"))
            check("collision: only codex collides (custom claude store on one) -> refused as codex",
                  "resolve to the same codex store" in got and "(A, root /a/b.c)" in got, got)
            got = attempt(sc("A", "/a/b.c") + sc("A2", "/a/b.c"))
            check("collision: identical roots refused", "resolve to the same claude store" in got, got)
            got = attempt(sc("H", d))
            check("collision: scope at home vs the global store refused (claude)",
                  "scope (H, root %s) and the global store resolve to the same claude store" % d in got, got)
            check("collision text: a scope at home says its store IS the global store, not the encoding",
                  "its store IS the global store" in got and "folder encoding" not in got, got)
            got = attempt(sc("H", d, "shared_store = true\n"), glob="[global]\nshared = true\n")
            check("collision: shared scope at home vs the shared global store refused",
                  "scope (H, root %s) and the global store resolve to the same" % d in got
                  and os.path.join(d, "st", global_slug()) in got, got)
            # F2: the error text names the right cause and remedy per case
            check("collision text (codex): a per-agent codex collision points at shared_store, not a distinct store",
                  attempt(sc("A", "/a/b.c", 'store = "%s/own1"\n' % d) + sc("B", "/a/b-c", 'store = "%s/own2"\n' % d))
                  .endswith("set `shared_store = true` on one scope after removing its `store`, if it has one, or rename or move a root"))
            got2 = attempt(sc("A", "/q/1", 'store = "%s"\n' % os.path.join(d, "c", "projects", "-q-2", "memory"))
                           + sc("B", "/q/2"))
            check("collision text: a custom `store` on another scope's default store names both scopes",
                  "scope A's `store` points at scope B's default store" in got2
                  and "the two `store` keys are equal" not in got2 and "folder encoding" not in got2, got2)
            got = attempt(sc("A", "/q/1", 'store = "%s/own"\n' % d) + sc("B", "/q/2", 'store = "%s/own"\n' % d))
            check("collision text: two equal custom `store` keys are named as such, not blamed on the encoding",
                  "resolve to the same claude store" in got and "the two `store` keys are equal" in got
                  and "folder encoding" not in got, got)
            # F3: with [global] shared on, a scope at home may not sit on a per-agent (old) global store
            got = attempt(sc("H", d), glob="[global]\nshared = true\n")
            check("collision: scope at home vs the old Claude global store while [global] shared is on",
                  "scope (H, root %s) and the global store resolve to the same claude store" % d in got
                  and os.path.join(d, "c", "projects") in got, got)
            # F1: roots that differ only in case are one store on a case-insensitive volume
            if _case_insensitive_at(d):
                got = attempt(sc("A", "/a/My.App") + sc("B", "/a/my-app"))
                check("collision: roots differing only in case are refused on a case-insensitive volume",
                      "resolve to the same claude store" in got, got)
            else:
                print("skipped: the case-only collision (this volume is case-sensitive)")
            check("control loads: distinct roots", attempt(sc("A", "/a/b") + sc("B", "/a/c")) == "loaded")
            check("control loads: one shared-store scope and one per-agent scope on colliding names",
                  attempt(sc("A", "/a/b.c", "shared_store = true\n") + sc("B", "/a/b-c")) == "loaded")
            check("control loads: real-world style scopes under ~/Projects",
                  attempt("".join(sc(n, "%s/Projects/%s" % (d, n)) for n in ("Alpha", "Beta", "Gamma"))
                          + sc("Own", "%s/Documents/Fin" % d, 'live = "none"\n')) == "loaded")
        finally:
            if saved_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved_home
    # [global] shared: ONE global store for both agents; the per-agent stores stay as migration sources.
    with tempfile.TemporaryDirectory() as d:
        d = os.path.realpath(d)
        saved_home = os.environ.get("HOME")
        os.environ["HOME"] = d
        try:
            f = os.path.join(d, "g.toml")
            head = '[paths]\nclaude_home = "%s/c"\nshared_stores_dir = "%s/st"\n[agent]\ncodex_home = "%s/x"\n' % (d, d, d)
            with open(f, "w") as fh:
                fh.write(head)
            old_c, old_x = (load(f, env={"SESSION_NOTES_AGENT": k})["paths"]["global_store"] for k in AGENTS)
            check("global.shared off: per-agent global stores, as before",
                  old_c == os.path.join(d, "c", "projects", claude_project_dir("~"), "memory")
                  and old_x == os.path.join(d, "x", "session-notes", "global"))
            with open(f, "w") as fh:
                fh.write(head + '[global]\nshared = true\n[[budget_file]]\npath = "%s/RESUME.md"\nbytes = 9000\n'
                         '[[budget_file]]\npath = "%s/other.md"\nbytes = 5\n' % (old_c, d))
            cc, cx = (load(f, env={"SESSION_NOTES_AGENT": k}) for k in AGENTS)
            want = os.path.join(d, "st", global_slug())
            check("global.shared: both agents resolve the one shared global store",
                  cc["paths"]["global_store"] == cx["paths"]["global_store"] == want == shared_global_store(cc))
            check("global.shared: the shared store is derived (created on first save), under no agent home",
                  cc["paths"]["global_store_derived"] and not _under(want, cc["paths"]["claude_home"])
                  and not _under(want, cx["agent"]["codex_home"]))
            check("global.shared: the old per-agent stores stay known as migration sources",
                  cc["paths"]["claude_global_store"] == cx["paths"]["claude_global_store"] == old_c
                  and cx["paths"]["codex_global_store"] == old_x)
            check("global.shared: a [[budget_file]] on the old store follows the file; others stay",
                  [b["path"] for b in cc["budget_file"]] == [os.path.join(want, "RESUME.md"),
                                                              os.path.join(d, "other.md")])
            with open(f, "w") as fh:
                fh.write(head + '[global]\nshared = "yes"\n')
            try:
                load(f)
                check("global.shared non-bool refused", False)
            except ConfigError as exc:
                check("global.shared non-bool refused", "global.shared" in str(exc))
        finally:
            if saved_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved_home
    # launch_warning: warn only for a git checkout nested strictly under a scope root.
    with tempfile.TemporaryDirectory() as d:
        import subprocess
        d = os.path.realpath(d)
        gitc = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        scope = os.path.join(d, "scope")
        nested = os.path.join(scope, "repo")
        flat = os.path.join(d, "flat")        # a scope root that IS its own git root
        plain = os.path.join(d, "plain")      # a scope root with no git at all
        for x in (scope, nested, flat, plain, os.path.join(nested, "sub"), os.path.join(scope, "docs"),
                  os.path.join(d, "outside"), os.path.join(plain, "sub")):
            os.makedirs(x, exist_ok=True)
        for x in (nested, flat):
            subprocess.run(gitc + ["init", "-q", x], check=True, env=git_env())
        lw = os.path.join(d, "lw.toml")
        with open(lw, "w") as fh:
            fh.write('[[scopes]]\nname = "s"\nroot = "%s"\n[[scopes]]\nname = "f"\nroot = "%s"\n'
                     '[[scopes]]\nname = "p"\nroot = "%s"\n' % (scope, flat, plain))
        lcfg = load(lw)
        warned = launch_warning(os.path.join(nested, "sub"), lcfg)
        check("launch warning: a checkout nested under a scope root warns, naming the scope root",
              warned.count("\n") == 0 and scope in warned and "Start Claude/Codex from" in warned
              and launch_warning(nested, lcfg) == warned)
        check("launch warning: silent at the scope root, in a plain subfolder, outside every scope, "
              "and when the scope root is its own git root",
              launch_warning(scope, lcfg) == "" and launch_warning(os.path.join(scope, "docs"), lcfg) == ""
              and launch_warning(os.path.join(d, "outside"), lcfg) == "" and launch_warning(flat, lcfg) == ""
              and launch_warning(plain, lcfg) == "" and launch_warning(os.path.join(plain, "sub"), lcfg) == "")
    check("encode", encode_project_dir("/a/b.c") == "-a-b-c")
    check("array parse", parse_toml('x = ["a", "b,c"]\n') == {"x": ["a", "b,c"]}
          if _tomllib is None else True)
    # Malformed TOML is a ConfigError on every interpreter (tomllib or the mini parser).
    for bad in ('this is not toml\n', 'x = "a"b"\n', 'x = ["a"b", "c"]\n'):
        try:
            parse_toml(bad)
            got = "parsed"
        except ConfigError:
            got = "ConfigError"
        except Exception as exc:
            got = type(exc).__name__
        check("bad TOML %r is a ConfigError" % bad, got == "ConfigError")
    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    try:
        if "--stores" in sys.argv:
            # The stores this session reads and writes, for the cwd (or --cwd DIR).
            i = sys.argv.index("--cwd") + 1 if "--cwd" in sys.argv else 0
            print(json.dumps(stores_for(sys.argv[i] if i else os.getcwd()), indent=2))
            sys.exit(0)
        if "--scope" in sys.argv:
            # The current scope for the cwd (or --cwd DIR); all null when none applies.
            i = sys.argv.index("--cwd") + 1 if "--cwd" in sys.argv else 0
            sc = scope_for(sys.argv[i] if i else os.getcwd())
            print(json.dumps({k: (sc[k] if sc else None) for k in ("name", "root", "store", "manifest")},
                             indent=2))
            sys.exit(0)
        if "--model" in sys.argv:
            i = sys.argv.index("--model") + 1
            if i >= len(sys.argv):
                raise ConfigError("--model needs a role")
            if sys.argv[i].startswith("--"):
                raise ConfigError("--model needs a role, got %r" % sys.argv[i])
            a = None
            if "--agent" in sys.argv:
                j = sys.argv.index("--agent") + 1
                if j >= len(sys.argv) or sys.argv[j].startswith("--"):
                    raise ConfigError("--agent needs a value (%s)" % "/".join(AGENTS))
                a = sys.argv[j]
            print(model_line(sys.argv[i], a))
            sys.exit(0)
        if "--live-path" in sys.argv:
            print(load()["live"]["path"])
            sys.exit(0)
        print(json.dumps(load(), indent=2))
    except ConfigError as exc:
        sys.exit("notes_config: %s" % exc)
