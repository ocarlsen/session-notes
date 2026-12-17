#!/usr/bin/env python3
"""shared_store.py -- one memory store per scope, shared by every agent (session-notes #88).

A scope that sets `shared_store = true` in its [[scopes]] entry keeps ONE store,
<paths.shared_stores_dir>/<slug> (default ~/.local/share/session-notes/stores/<slug>), for both
Claude Code and Codex: RESUME.md, MEMORY.md and the memory files. notes_config.store_for() is the
one resolver; every reader and writer reaches it through the resolved scope's `store`. This
tool moves an existing scope into it and prints the one line Claude needs:

  shared_store.py plan --scope NAME [--label FILE=claude|codex ...] [--claude-store P] [--codex-store P]
      Dry run: what would move, and whether every original entry would land exactly once.
      Writes nothing, anywhere.
  shared_store.py migrate --scope NAME [--label ...]
      Refuses unless the scope is opted in. Merges the Claude store and the Codex store into the
      shared store, checks (re-reading the files it wrote) that every original entry landed
      exactly once, and exits 1 (RED, nothing left in place) if one did not. Writes only under
      the shared stores root; the old stores are NOT touched (deleting them is the user's call).
  shared_store.py settings-line --scope NAME
      The `autoMemoryDirectory` line to add to <scope root>/.claude/settings.local.json. Claude
      Code honors it only from there (not from the checked-in settings.json), so this tool prints
      it and never writes a settings file. It also prints the CLAUDE.md `@import` line for the
      shared RESUME.md that replaces the old one (boot_budget.py check flags a boot set that
      still reaches a file under an old store, or lacks the shared RESUME).

GLOBAL STORE (session-notes #118, global store). The same merge serves the one global store:

  shared_store.py global-state            one word: shared | verified-legacy | unmigrated | single-agent | new | upgrade
  shared_store.py global-plan [--claude-store P] [--codex-store P]
      Dry run, writes nothing: what would merge into <shared_stores_dir>/<slug of ~>, what the
      switch changes (the global store becomes shared in EVERY folder, isolated scopes too;
      a live = "none" scope never shares its SCOPE store), and which CLAUDE.md lines still point at
      the old store.
  shared_store.py enable-global [--claude-store P] [--codex-store P]
      Copies (never moves) the old global stores into the shared one, verifies every original
      entry landed exactly once, and only then adds a marked `[global] shared = true` block to
      the config (a copy of the old config is kept first). The old stores are never touched or
      deleted. A symlink or an unknown file in an old store refuses the whole switch. A missing
      old store is fine (a new install has none). Nothing is written to CLAUDE.md here:
      `rules_block.py global-import` adds the @import block there.

A source store that does not exist, or a migration of 0 files, is RED (for a scope). A scope that had a
custom `store` key must drop it to opt in; pass the old folder with --claude-store. Each source
is printed with its file count. A scope `manifest` that sits in an old store is never copied.

What "entry" means:
  * MEMORY.md, REFERENCE.md, RESUME.md, RESUME-archive.md: each non-blank line. The Claude file
    is kept verbatim; a Codex line that is not already present (counted, not just set-wise) is
    appended after it (RESUME files get a marker line first). In the RESUME files the Codex `##`
    sections are kept: a Codex heading is re-emitted before its surviving lines even when Claude
    has the same heading (so it can appear twice), and a Codex section whose lines are all
    already present is dropped with its heading. The check compares line multisets, computed
    from the two sources independently of the merge code (headings by their own rule).
  * every other top-level *.md: one memory file. Same name in both stores with identical text
    lands once. Same name with DIFFERENT text is two harness-specific versions: the Claude copy
    keeps its name with `harness: claude`, the Codex copy lands as <stem>.codex.md with
    `harness: codex`, and the index lines are rewritten to match and marked `[claude]`/`[codex]`.
    `--label FILE=claude|codex` marks a one-sided file the same way. Unlabeled = applies to all.
  * anything else (a subfolder, a non-.md file): reported as NOT MIGRATED and the run is RED.
    Dotfiles are ignored.

The harness label is `harness: claude|codex` in a memory file's frontmatter (the index line says
`[codex]` in front of its hook). Every harness reads every file; the label tells a reader to skip
what does not apply, it hides nothing (Claude's native load cannot filter).

    python3 shared_store.py --selftest
"""
import argparse
import collections
import copy
import fcntl
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager

BIN = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, BIN)
import notes_config  # noqa: E402
import reflect_lock  # noqa: E402

HARNESSES = ("claude", "codex")
LINE_FILES = ("MEMORY.md", "REFERENCE.md", "RESUME.md", "RESUME-archive.md")
MARKER = "<!-- merged from the Codex store by shared_store.py -->"
MARKED_FILES = ("RESUME.md", "RESUME-archive.md")
MIGRATION_MANIFEST = "MIGRATED-FROM.txt"
MIGRATION_HEADER = "Merged by shared_store.py migrate from:"
GLOBAL_MIGRATION_VERSION = "Global migration receipt version: 2"
GLOBAL_MIGRATION_CONFIRMATION = ".MIGRATED-FROM.v2.txt"
_LINK_RE = re.compile(r"\]\(([^)\s]+)\)")
# the same separators as memory_index_lint.INDEX_LINE_RE: a hyphen-minus or an em dash (escape)
_INDEX_RE = re.compile(r"^(- \[[^\]]*\]\([^)]*\)\s*[\u2014-]\s*)(.*)$")


class MigrationError(Exception):
    pass


# ---------------------------------------------------------------- label helpers (shared)
def with_harness(content, harness):
    """Stamp `harness: <name>` into a memory file's frontmatter (replacing a stale label).
    No harness = unchanged. The one place frontmatter labels are written."""
    if not harness:
        return content
    lines = content.split("\n")
    if lines and lines[0].strip() == "---":
        try:
            end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
        except StopIteration:
            raise ValueError("frontmatter is not closed (no second ---)") from None
        head = [ln for ln in lines[1:end] if not ln.startswith("harness:")]
        return "\n".join(["---"] + head + ["harness: %s" % harness] + lines[end:])
    return "---\nharness: %s\n---\n%s" % (harness, content)


def harness_of(content):
    """The `harness:` label in a memory file's frontmatter, or None (applies to all)."""
    lines = content.split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    for ln in lines[1:]:
        if ln.strip() == "---":
            return None
        if ln.startswith("harness:"):
            v = ln.split(":", 1)[1].strip()
            return v if v in HARNESSES else None
    return None


def label_index_line(line, harness):
    """`- [T](f.md) - hook` -> `- [T](f.md) - [codex] hook`; unchanged for no harness or when the
    line is already marked. A line not shaped like an index line is returned unchanged."""
    m = _INDEX_RE.match(line)
    if not harness or not m or m.group(2).startswith("[%s]" % harness):
        return line
    return "%s[%s] %s" % (m.group(1), harness, m.group(2))


# ---------------------------------------------------------------- scope + stores
def find_scope(cfg, name):
    if name in ("global", "(global)"):  # global mode: the one global store, as a pseudo-scope
        return global_scope(cfg)
    for s in cfg["scopes"]:
        if s["name"] == name:
            return s
    raise MigrationError("unknown scope %r (known: %s)" % (
        name, ", ".join(s["name"] for s in cfg["scopes"]) or "none configured"))


def global_scope(cfg):
    """The global store as a pseudo-scope, so the scope merge, check and migration serve it
    unchanged (global mode of find_scope). `is_global` makes legacy_stores read the per-agent
    global stores, and build() tolerate a missing one."""
    return {"name": "(global)", "root": os.path.expanduser("~"), "shared_store": True,
            "store": notes_config.shared_global_store(cfg), "manifest": "", "is_global": True}


def legacy_stores(cfg, scope, over=None):
    """{agent: the per-harness store the scope had before it opted in}, from the one resolver.
    `over` ({agent: path}) names a store the resolver cannot know (a scope that had a custom
    `store` key, which opting in forbids): it replaces that agent's derived path."""
    if scope.get("is_global"):
        out = {"claude": cfg["paths"]["claude_global_store"], "codex": cfg["paths"]["codex_global_store"]}
    else:
        plain = {"root": scope["root"], "shared_store": False}
        out = {a: notes_config.store_for(plain, a, cfg) for a in notes_config.AGENTS}
    for a, path in (over or {}).items():
        if path:
            out[a] = os.path.abspath(os.path.expanduser(path))
    return out


def _skip_names(scope, store):
    """The scope manifest's file name when it sits in `store`: structural, not a memory file."""
    m = scope.get("manifest")
    if m and os.path.realpath(os.path.dirname(m)) == os.path.realpath(store):
        return {os.path.basename(m)}
    return set()


def has_memory_files(scope, store):
    """THE definition of "this old per-agent store holds content for `scope`": at least one file
    build() would merge (the scope manifest, dot entries and writer locks are not memory).
    build(), scope_state() and record_fresh_store() count through here. A .md file that is not
    valid UTF-8 counts too (it cannot be read, so it can never be shown absent: fail closed)."""
    files, problems = _entries(store, _skip_names(scope, store))
    return bool(files) or any(NOT_UTF8 in p for p in problems)


def _is_memory_name(name, skip=()):
    """THE test for "a top-level entry of an old store that migration cares about": not a dot
    entry, not a skipped (structural) name, not a writer's `<name>.md.lock`."""
    return not (name.startswith(".") or name in skip or name.endswith(".md.lock"))


NOT_UTF8 = "not valid UTF-8"


def _entries(store, skip=(), refuse_links=False, dest=False):
    """({name: text}, [problem]) for a store's top-level files; a missing store is empty (the
    callers that need it to exist say so). A `<name>.md.lock` file is a writer's lock, never a
    memory file: skipped. With refuse_links (the global switch) a symlinked entry is a problem."""
    files, problems = {}, []
    if not os.path.isdir(store):
        return files, problems
    for name in sorted(os.listdir(store)):
        if not _is_memory_name(name, skip):
            continue
        p = os.path.join(store, name)
        if refuse_links and os.path.islink(p):
            problems.append("%s: a symlink (refused: the switch copies real files only; replace it "
                            "with the file, then retry)" % p)
            continue
        if os.path.isdir(p) or not name.endswith(".md"):
            problems.append("%s: not a top-level .md file (%s)" % (p, "not read; move it out of the shared store"
                                                                   if dest else "NOT MIGRATED; move it by hand"))
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                files[name] = fh.read()
        except UnicodeDecodeError:
            problems.append("%s: %s (%s)" % (p, NOT_UTF8, "not read; fix its encoding or move it out of the shared store"
                                             if dest else "NOT MIGRATED; fix its encoding or move it out by hand"))
    return files, problems


# ---------------------------------------------------------------- the merge
def _relabel_map(files, labels):
    """{agent: {name: (new_name, harness)}} for conflicting and explicitly labeled files."""
    c, x = files["claude"], files["codex"]
    out = {"claude": {}, "codex": {}}
    for name in sorted(set(c) & set(x)):
        if name in LINE_FILES or c[name] == x[name]:
            continue
        stem = name[:-3]
        out["claude"][name] = (name, "claude")
        out["codex"][name] = ("%s.codex.md" % stem, "codex")
    for name, h in labels.items():
        if name in LINE_FILES:
            raise MigrationError("--label %s: an index or RESUME file cannot carry a label" % name)
        if name in c and name in x:
            raise MigrationError("--label %s: the file is in both stores (labeled automatically "
                                 "when the two copies differ)" % name)
        for agent in HARNESSES:
            if name in files[agent]:
                out[agent][name] = (name, h)
    return out


def _transform_line(line, agent, relabel):
    m = _LINK_RE.search(line)
    if not m or m.group(1) not in relabel[agent]:
        return line
    new, h = relabel[agent][m.group(1)]
    line = line[:m.start(1)] + new + line[m.end(1):]
    return label_index_line(line, h)


def _nonblank(text):
    return [ln for ln in text.split("\n") if ln.strip()]


_HEADING_RE = re.compile(r"^#{2,6}\s")


def _codex_extras(c_lines, x_lines, keep_sections):
    """The Codex lines to append after the Claude text. A line already in the Claude text is
    dropped (counted, not set-wise). With keep_sections (RESUME files), a `##` heading of the
    Codex file is kept, even when Claude has the same heading, for every section that still has
    a kept line, and a blank line separates sections. One home for the merge and for verify()."""
    have = collections.Counter(ln for ln in c_lines if ln.strip())
    if not keep_sections:
        extra = []
        for ln in x_lines:
            if not ln.strip():
                continue
            if have[ln] > 0:
                have[ln] -= 1
            else:
                extra.append(ln)
        return extra
    sections, head, body = [], None, []
    for ln in x_lines:
        if _HEADING_RE.match(ln):
            sections.append((head, body))
            head, body = ln, []
        elif ln.strip():
            if have[ln] > 0:
                have[ln] -= 1
            else:
                body.append(ln)
    sections.append((head, body))
    extra = []
    for head, body in sections:
        if not body:
            continue
        if extra:
            extra.append("")
        if head:
            extra.append(head)
        extra.extend(body)
    return extra


def _merge_lines(name, c_text, x_text, relabel):
    """Merged text of a line file: the Claude text, then the Codex lines it lacks."""
    c_lines = [_transform_line(ln, "claude", relabel) for ln in (c_text or "").split("\n")] if c_text is not None else None
    x_lines = [_transform_line(ln, "codex", relabel) for ln in (x_text or "").split("\n")] if x_text is not None else None
    if c_lines is None:
        return "\n".join(x_lines)
    if x_lines is None:
        return "\n".join(c_lines)
    extra = _codex_extras(c_lines, x_lines, name in MARKED_FILES)
    out = list(c_lines)
    if extra:
        while out and not out[-1].strip():
            out.pop()
        out.append("")
        if name in MARKED_FILES:
            out.append(MARKER)
        out.extend(extra)
        out.append("")
    return "\n".join(out)


def missing_store_problem(agent, store):
    """The build() problem for an old store folder that does not exist (one place for the text, so
    the session-start offer can recognise it by value, not by wording)."""
    return ("%s store %s does not exist (point --%s-store at the real folder, or at an "
            "empty one if that agent never had a store)" % (agent, store, agent))


def build(cfg, scope, labels=None, over=None):
    """(outputs {name: text}, report lines, problems [str]). Pure: reads the two legacy stores,
    writes nothing. A source that does not exist, or a merge of zero files, is a problem."""
    labels = labels or {}
    stores = legacy_stores(cfg, scope, over)
    files, problems, head = {}, [], []
    for a in HARNESSES:
        files[a], pr = _entries(stores[a], _skip_names(scope, stores[a]), bool(scope.get("is_global")))
        problems += pr
        if os.path.islink(stores[a]) and scope.get("is_global"):
            problems.append("%s store %s is a symlink (refused; the switch copies a real folder)" % (a, stores[a]))
        if not os.path.isdir(stores[a]) and not scope.get("is_global"):
            problems.append(missing_store_problem(a, stores[a]))
        head.append("source %s: %s (%d files)" % (a, stores[a], len(files[a])))
    if not any(has_memory_files(scope, stores[a]) for a in HARNESSES) and not scope.get("is_global"):
        problems.append("both stores hold 0 files: nothing to migrate (wrong path? see --claude-store)")
    relabel = _relabel_map(files, labels)
    for name in labels:
        if not any(name in files[a] for a in HARNESSES):
            problems.append("--label %s: no such file in either store" % name)
    outputs, report = {}, list(head)
    for name in sorted(set(files["claude"]) | set(files["codex"])):
        c, x = files["claude"].get(name), files["codex"].get(name)
        if name in LINE_FILES:
            outputs[name] = _merge_lines(name, c, x, relabel)
            report.append("merge  %s (claude %s lines, codex %s lines)" % (
                name, len(_nonblank(c)) if c is not None else "-", len(_nonblank(x)) if x is not None else "-"))
            continue
        for agent, text in (("claude", c), ("codex", x)):
            if text is None:
                continue
            if agent == "codex" and c is not None and c == x:
                report.append("same   %s (identical in both stores: lands once)" % name)
                continue
            new, h = relabel[agent].get(name, (name, None))
            outputs[new] = with_harness(text, h)
            report.append("copy   %s -> %s%s (from %s)" % (name, new, " [harness: %s]" % h if h else "", agent))
    return outputs, report, problems


# ---------------------------------------------------------------- the check
def _expected_entries(name, c, x, relabel):
    """Counter of the non-blank lines a correct merge of line file `name` holds (the MARKER
    excluded). Computed from the two sources alone, NOT with _codex_extras, so a bug in the merge
    cannot make its own check pass. Non-heading lines: every Claude line, plus each Codex line
    beyond the count Claude already has. RESUME files add the heading rule: a Codex `##` heading
    appears once for each Codex section that still has a surviving line."""
    cl = [_transform_line(ln, "claude", relabel) for ln in c.split("\n") if ln.strip()] if c is not None else []
    xl = [_transform_line(ln, "codex", relabel) for ln in x.split("\n") if ln.strip()] if x is not None else []
    want = collections.Counter(cl)
    if c is None:
        return collections.Counter(xl)
    have = collections.Counter(cl)
    marked = name in MARKED_FILES
    head, head_alive = None, False
    for ln in xl:
        if marked and _HEADING_RE.match(ln):
            if head is not None and head_alive:
                want[head] += 1
            head, head_alive = ln, False
            continue
        if have[ln] > 0:
            have[ln] -= 1
        else:
            want[ln] += 1
            head_alive = True
    if marked and head is not None and head_alive:
        want[head] += 1
    return want


_WARNED = set()   # destination warnings already printed in this run (one migrate prints each once)


def _warn_dest(problems):
    for pr in problems:
        if pr not in _WARNED:
            _WARNED.add(pr)
            print("WARNING " + pr, file=sys.stderr)


def verify(cfg, scope, dest, labels=None, over=None, existing=None):
    """Re-read `dest` and the two legacy stores. Returns [finding] (empty = every original entry
    landed exactly once). Does not use build()'s output text: it checks the files on disk."""
    labels = labels or {}
    stores = legacy_stores(cfg, scope, over)
    files = {a: _entries(stores[a], _skip_names(scope, stores[a]))[0] for a in HARNESSES}
    relabel = _relabel_map(files, labels)
    got, dprob = _entries(dest, (MIGRATION_MANIFEST,), dest=True)
    _warn_dest(dprob)   # an unreadable or non-memory file in the shared store is never silently ignored
    got = {n: t for n, t in got.items()}
    bad, expected_names = [], set()
    for name in sorted(set(files["claude"]) | set(files["codex"])):
        c, x = files["claude"].get(name), files["codex"].get(name)
        if name in LINE_FILES:
            expected_names.add(name)
            want = _expected_entries(name, c, x, relabel)
            out = collections.Counter(ln for ln in _nonblank(got.get(name, "")) if ln != MARKER)
            if name not in got:
                bad.append("%s: missing from the shared store" % name)
            elif out != want:
                miss = sorted((want - out).elements())[:3]
                dup = sorted((out - want).elements())[:3]
                bad.append("%s: entries differ (dropped or duplicated): missing %r, extra %r" % (name, miss, dup))
            continue
        for agent, text in (("claude", c), ("codex", x)):
            if text is None or (agent == "codex" and c is not None and c == x):
                continue
            new, h = relabel[agent].get(name, (name, None))
            expected_names.add(new)
            if new not in got:
                bad.append("%s: missing from the shared store (expected %s)" % (name, new))
                continue
            added = len(with_harness(text, h).split("\n")) - len(text.split("\n")) if h else 0
            if len(got[new].split("\n")) != len(text.split("\n")) + added:
                bad.append("%s: line count %d != source %d (+%d label)" % (
                    new, len(got[new].split("\n")), len(text.split("\n")), added))
            elif h and harness_of(got[new]) != h:
                bad.append("%s: harness label %r missing" % (new, h))
            elif got[new] != with_harness(text, h):
                bad.append("%s: text differs from its source" % new)
    for name in sorted(set(got) - expected_names):
        if existing and name in existing:  # --include-existing: kept as it was, byte for byte
            if got[name] != existing[name]:
                bad.append("%s: the shared store's own file was changed" % name)
            continue
        bad.append("%s: in the shared store but in neither source (appears from nowhere)" % name)
    for name, text in (existing or {}).items():
        if name not in got:
            bad.append("%s: the shared store's own file went missing" % name)
    return bad


# ---------------------------------------------------------------- commands
def _scope_args(cfg_path_env=None, name=None):
    cfg = notes_config.load()
    return cfg, find_scope(cfg, name)


def _over(args):
    return {"claude": getattr(args, "claude_store", None), "codex": getattr(args, "codex_store", None)}


def _budget_warn(scope, outputs, cfg=None):
    r = outputs.get("RESUME.md")
    if r is None:
        return
    path = os.path.join(scope["store"], "RESUME.md")
    import resume_guard
    budget = None
    if cfg is not None:
        import boot_budget
        budget = boot_budget.budget_for(path, cfg=cfg)
        if len(r) <= budget:
            return
    msg = resume_guard.check_write(path, "", r, budget=budget)
    if msg:
        print("  WARN merged RESUME.md is over its budget: " + msg)


FILL_IN_FOLDER = "<the one folder you merged into>"   # template the user fills in (several old stores)


def recorded_conflict(cfg, scope, over, include_existing=False, quiet=False):
    """None, or why `migrate` must refuse: any old Claude store with content would be left behind
    (an unconsumed recorded custom folder, or the default Claude store, other than the one
    migrated: the --claude-store passed, else the default store), or the ledger cannot be read
    while the scope has no migration record (fail closed; a migration record wins over a corrupt
    ledger, with a warning on stderr unless `quiet`: the SessionStart offer passes quiet). Global: never."""
    if scope.get("is_global"):
        return None
    found = _old_store_findings(cfg, scope)
    if found["ledger_error"]:
        if _read_migration_manifest(scope["store"]) is None:
            return ("the custom-store ledger %s is unreadable (%s), so a recorded custom `store` cannot be ruled "
                    "out. Fix or delete that file, then retry." % (ledger_path(cfg), found["ledger_error"]))
        if not quiet:
            print("WARN the custom-store ledger %s is unreadable (%s); this scope is already migrated, so it is "
                  "ignored. Fix or delete that file." % (ledger_path(cfg), found["ledger_error"]), file=sys.stderr)
    passed = (over or {}).get("claude")
    passed = os.path.expanduser(passed) if passed else None
    default = legacy_stores(cfg, scope)["claude"]
    left = [p for p in found["recorded"] if not (passed and _same_path(p, passed))]
    if found["default_claude"] and passed and not _same_path(default, passed) \
            and not any(_same_path(default, q) for q in left):
        left.append(default)
    if not left:
        return None
    name = scope["name"]
    # A scope that already has a migration record (a re-run) needs --include-existing, or the
    # printed command would hit the "already has different content" refusal.
    include_existing = include_existing or _read_migration_manifest(scope["store"]) is not None
    cmd = migrate_command(name, cfg, scope, include_existing=include_existing)
    every = list(found["recorded"]) + ([default] if found["default_claude"] else [])
    if passed and not any(_same_path(passed, q) for q in every) and has_memory_files(scope, passed):
        every.append(passed)
    if len(left) == 1 and len(found["recorded"]) == 1 and len(every) == 1:
        return ("scope %s has a recorded custom Claude store with content that this migrate would leave behind: "
                "%s. Run: %s" % (name, left[0], cmd))
    if "--claude-store" not in cmd:
        cmd += ' --claude-store "%s"' % FILL_IN_FOLDER
    return ("scope %s has several old Claude stores with content: %s. This migrate would leave behind: %s. "
            "migrate takes ONE --claude-store: merge them all into one folder and move the others away (so "
            "they no longer hold memory files), then fill in that folder and run: %s"
            % (name, ", ".join('"%s"' % p for p in every), ", ".join('"%s"' % p for p in left), cmd))


def cmd_plan(args):
    cfg, scope = _scope_args(name=args.scope)
    labels = _parse_labels(args.label)
    over = _over(args)
    why = recorded_conflict(cfg, scope, over)
    if why:
        print("scope %s -> %s" % (scope["name"], scope["store"]))
        print("  PROBLEM " + why)
        print("RED: fix the PROBLEM lines first.")
        return 1
    outputs, report, problems = build(cfg, scope, labels, over)
    print("scope %s -> %s" % (scope["name"], scope["store"]))
    if not scope.get("shared_store"):
        print("NOTE: the scope is not opted in (set `shared_store = true`); migrate would refuse.")
    for ln in report:
        print("  " + ln)
    for p in problems:
        print("  PROBLEM " + p)
    _budget_warn(scope, outputs)
    print("plan only: nothing was written." if not problems else "RED: fix the PROBLEM lines first.")
    return 1 if problems else 0


def cmd_migrate(args, retry):
    cfg, scope = _scope_args(name=args.scope)
    if not scope.get("shared_store"):
        print("shared_store: scope %s is not opted in; set `shared_store = true` in its [[scopes]] "
              "entry first" % scope["name"], file=sys.stderr)
        return 2
    labels, over = _parse_labels(args.label), _over(args)
    include_existing = bool(getattr(args, "include_existing", False))
    is_global = bool(scope.get("is_global"))
    if include_existing and is_global:
        print("shared_store: --include-existing is for a scope; the global store has its own recovery "
              "(enable-global)", file=sys.stderr)
        return 2
    # Both agents' state locks, held until the last verification: a reflect cannot write the
    # old stores or the destination mid-copy, and a second migration of the same destination
    # (one shared staging directory) is refused instead of racing the first.
    with _global_reflect_locks("migration of %s" % scope["name"]) as current:
        scope = find_scope(current, args.scope)  # the config may have changed while we waited
        if not scope.get("shared_store"):
            print("shared_store: scope %s is not opted in any more; nothing migrated" % scope["name"],
                  file=sys.stderr)
            return 2
        why = recorded_conflict(current, scope, over, include_existing)
        if why:
            print("shared_store: refusing to migrate: " + why, file=sys.stderr)
            return 2
        rc = _do_migrate(current, scope, labels, over, retry=None if is_global else retry,
                         include_existing=include_existing)
        if rc == 0 and not is_global:
            mark_consumed(current, scope, over.get("claude"))
        return rc


def _existing_files(scope, dest):
    """{name: text} of the shared store's own current files (the MIGRATED-FROM.txt record and
    dot entries are not files), plus the problems reading them."""
    return _entries(dest, skip={MIGRATION_MANIFEST})


def _do_migrate(cfg, scope, labels, over, budget_cfg=None, retry=None, include_existing=False):
    """Merge the old stores into scope["store"] (staged, verified, then renamed into place).
    0 = migrated or already identical; 1 = RED (nothing in place); 2 = refused."""
    _WARNED.clear()
    outputs, report, problems = build(cfg, scope, labels, over)
    if problems:
        for ln in report[:2]:
            print(ln, file=sys.stderr)
        for p in problems:
            print("PROBLEM " + p, file=sys.stderr)
        print("RED: nothing written.", file=sys.stderr)
        return 1
    dest = scope["store"]
    root = cfg["paths"]["shared_stores_dir"]
    if not notes_config._under(dest, root):
        raise MigrationError("destination %s is outside the shared stores root %s" % (dest, root))
    names = os.listdir(dest) if os.path.isdir(dest) else []
    manifest_text = _migration_manifest(cfg, scope, over)
    if scope.get("is_global"):
        problem = _global_destination_problem(scope, outputs, manifest_text)
        if problem:
            print("shared_store: " + problem, file=sys.stderr)
            return 2
    if ".reflect.lock" in names and not [n for n in names if not n.startswith(".")]:
        print("shared_store: %s holds a reflect lock (.reflect.lock): a reflect is running on, or crashed "
              "in, this store; wait for it or run reflect_lock.py status, then retry" % dest, file=sys.stderr)
        return 2
    existing = {}
    if include_existing and has_content(dest):
        existing, eprob = _existing_files(scope, dest)
        clash = sorted(n for n, t in existing.items() if n in outputs and outputs[n] != t)
        if eprob or clash:
            for pr in eprob:
                print("PROBLEM " + pr, file=sys.stderr)
            if clash:
                print("shared_store: --include-existing will not overwrite: %s differ between the shared "
                      "store (%s) and the merge of the old stores. Resolve each: copy the lines you want to "
                      "keep into the old store's file of that name (or keep only one version), move the "
                      "shared store's copy out of %s, then run the same command again."
                      % (", ".join(clash), dest, dest), file=sys.stderr)
            return 2
    elif has_content(dest):
        dgot, dprob = _entries(dest, (MIGRATION_MANIFEST,), dest=True)
        _warn_dest(dprob)
        if not scope.get("is_global") and dgot != outputs:
            print("shared_store: %s already has different content; refusing to overwrite it. If it was "
                  "written before the migration, fold it in with: %s (it never overwrites a file that "
                  "differs; it lists those)"
                  % (dest, migrate_command(scope["name"], cfg, scope, include_existing=True)), file=sys.stderr)
            return 2
        if scope.get("is_global"):
            bad = verify(cfg, scope, dest, labels, over)
            if bad:
                for b in bad:
                    print("RED " + b, file=sys.stderr)
                return 1
            manifest = _global_receipt_target(dest)
            if not os.path.lexists(manifest):
                _publish_global_receipt(manifest, manifest_text)
            _budget_warn(scope, outputs, budget_cfg)
        elif _read_migration_manifest(dest) is None:
            # identical to the merge but never recorded: record it, or the writers stay refused
            _write_record_once(dest, manifest_text)
            print("recorded the migration of %s (its files already matched the merge)." % dest)
        print("already migrated: %s matches the merge of the old stores." % dest)
        return 0
    tmp = os.path.join(root, ".migrating-%s" % os.path.basename(dest))
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    try:
        for name, text in {**existing, **outputs}.items():
            with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                fh.write(text)
        with open(os.path.join(tmp, MIGRATION_MANIFEST), "w", encoding="utf-8") as fh:
            fh.write(manifest_text)
        bad = verify_dir(cfg, scope, tmp, labels, over, existing)
        if bad:
            for b in bad:
                print("RED " + b, file=sys.stderr)
            print("RED: an original entry did not land exactly once; nothing was moved into place.", file=sys.stderr)
            return 1
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if include_existing and has_content(dest):
            # the shared store's files (or only its record) are in the staged copy: keep the old
            # folder, never delete it; a second recovery in the same second gets its own suffix
            aside = os.path.join(root, ".before-migrate-%s-%d" % (os.path.basename(dest), int(time.time())))
            n = 1
            while os.path.lexists(aside + ("" if n == 1 else "-%d" % n)):
                n += 1
            aside += "" if n == 1 else "-%d" % n
            os.rename(dest, aside)
            print("kept the shared store's previous folder as %s (nothing deleted)" % aside)
        if os.path.isdir(dest):
            # no entries (checked above); a leftover mutex file of a broken stale lock is not content
            try:
                os.unlink(os.path.join(dest, ".reflect.lock.breaking"))
            except FileNotFoundError:
                pass
            try:
                os.rmdir(dest)
            except OSError:
                entries = ", ".join(sorted(os.listdir(dest)))
                if retry:
                    print("shared_store: %s is not empty (%s); refusing to move into place. Move those "
                          "entries out or move the directory to a backup location.\nRetry with:\n  %s"
                          % (dest, entries, retry), file=sys.stderr)
                else:
                    print("shared_store: %s is not empty (%s); refusing to move into place. By hand: move those "
                          "entries out (for example `mv %s/.backups ~/shared-store-aside`) or remove the empty "
                          "folder, then run enable-global again" % (dest, entries, dest), file=sys.stderr)
                return 2
        os.rename(tmp, dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    bad = verify(cfg, scope, dest, labels, over, existing)
    for ln in report:
        print("  " + ln)
    _budget_warn(scope, outputs, budget_cfg)
    if bad:
        for b in bad:
            print("RED " + b, file=sys.stderr)
        return 1
    print("migrated %d files into %s; every original entry landed exactly once." % (len(outputs), dest))
    print("The old stores were not touched.")
    if not scope.get("is_global"):
        print("Next: shared_store.py settings-line --scope %s (it prints the %s)"
              % (scope["name"], _settings_lines_phrase(scope)))
    return 0


def _migration_manifest(cfg, scope, over):
    stores = legacy_stores(cfg, scope, over)
    if scope.get("is_global"):
        sources = [
            ("%s%s: %s" % (agent, "" if _legacy_has_content(store) else " (no files copied)",
                            os.path.realpath(store)))
            for agent, store in stores.items()
        ]
    else:
        sources = []
        for agent in HARNESSES:
            # an empty stand-in folder (`--<agent>-store "$(mktemp -d)"`) is not a store: do not
            # record a temp path the OS will purge as if it were an old store
            standin = bool((over or {}).get(agent)) and not has_memory_files(scope, stores[agent])
            sources.append("%s:%s%s" % (agent, " " * (7 - len(agent)), "(none: an empty stand-in was used)" if standin
                                        else stores[agent]))
    version = GLOBAL_MIGRATION_VERSION + "\n" if scope.get("is_global") else ""
    return ("%s\n  %s\n  %s\n%s"
            "Those stores were left untouched; delete them when you are satisfied.\n"
            "A scope manifest (the `manifest` key) was NOT copied: it stays where the config "
            "points, so do not delete it with the old store.\n" % (MIGRATION_HEADER, *sources, version))


def verify_dir(cfg, scope, directory, labels, over=None, existing=None):
    """verify() against a staging directory (the MIGRATED-FROM.txt file is not an entry)."""
    return [b for b in verify(cfg, scope, directory, labels, over, existing)]


def _tilde_shown(store):
    home = os.path.expanduser("~")
    return "~" + store[len(home):] if store.startswith(home.rstrip("/") + "/") else store


def _global_home_sentence(scope):
    """THE sentence about the home folder's autoMemoryDirectory line: the plan preview and the
    end of enable-global both print it."""
    return ("sessions started in your home folder: also set autoMemoryDirectory to the shared store in "
            "%s (shared_store.py settings-line --scope global); otherwise Claude also reads the old home store natively."
            % os.path.join(scope["root"], ".claude", "settings.local.json"))


def _memory_json_line(store):
    """THE autoMemoryDirectory JSON line for settings.local.json, with the store spelled with ~."""
    return '  "autoMemoryDirectory": "%s"' % _tilde_shown(store)


def _auto_memory_off(scope):
    """True when native auto memory is off for sessions started at the scope root, so nothing
    loads the shared MEMORY.md unless a CLAUDE.md imports it."""
    import boot_budget
    return not boot_budget.is_auto_memory_enabled(scope["root"])


def _settings_lines_phrase(scope):
    return "3 lines Claude needs" if _auto_memory_off(scope) else "2 lines Claude needs"


def cmd_settings_line(args):
    cfg, scope = _scope_args(name=args.scope)
    if scope.get("is_global") and not notes_config.global_shared(cfg):
        print("shared_store: the global store is not shared ([global] shared is off); "
              "run enable-global first, then settings-line --scope global", file=sys.stderr)
        return 2
    if not scope.get("shared_store"):
        print("shared_store: scope %s is not opted in; nothing to point Claude at" % scope["name"], file=sys.stderr)
        return 2
    store = scope["store"]
    shown = _tilde_shown(store)
    old = legacy_stores(cfg, scope)["claude"]
    off = _auto_memory_off(scope)
    print("1. Add to %s (this file only: Claude Code ignores the key in the checked-in settings.json):"
          % os.path.join(scope["root"], ".claude", "settings.local.json"))
    print(_memory_json_line(store))
    print("2. In the CLAUDE.md that imports this scope's RESUME, REPLACE the old import line "
          "(`@%s/RESUME.md`, or its ~ form) with:" % old)
    print("  @%s/RESUME.md" % shown)
    if off:
        print("3. Auto memory is off for this scope, so Claude Code does not load its MEMORY.md natively. "
              "In the same CLAUDE.md, also add:")
        print("  @%s/MEMORY.md" % shown)
    print("Until %s are done Claude boots the old store; `boot_budget.py check` reports it."
          % ("all 3" if off else "both"))
    return 0


# ---------------------------------------------------------------- the global switch
CONFIG_BEGIN = "# session-notes:global-store begin (shared_store.py enable-global wrote this block)"
CONFIG_END = "# session-notes:global-store end"
_GLOBAL_TABLE_RE = re.compile(r"^\s*\[global\]\s*(#.*)?$", re.M)


def has_content(store):
    """A store folder with at least one non-dot entry."""
    return os.path.isdir(store) and any(not n.startswith(".") for n in os.listdir(store))


def _legacy_has_content(store):
    """An old store with a non-dot, non-lock entry. One that cannot be listed counts as having
    content (it cannot be shown empty), so a check reports it instead of crashing."""
    if not os.path.isdir(store):
        return False
    try:
        return any(not n.startswith(".") and not n.endswith(".md.lock") for n in os.listdir(store))
    except OSError:
        return True


def _read_migration_manifest(store, name=MIGRATION_MANIFEST):
    path = os.path.join(store, name)
    if not os.path.islink(path) and os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read()
        except (OSError, UnicodeDecodeError):
            pass
    return None


def _is_global_receipt_v2(text):
    lines = (text or "").splitlines()
    return len(lines) >= 4 and lines[0] == MIGRATION_HEADER and lines[3] == GLOBAL_MIGRATION_VERSION


def _global_receipt_target(dest):
    """Confirm an older receipt in a separate file, preserving the original."""
    previous = _read_migration_manifest(dest)
    name = MIGRATION_MANIFEST
    if previous and not _is_global_receipt_v2(previous):
        name = GLOBAL_MIGRATION_CONFIRMATION
    return os.path.join(dest, name)


def _publish_global_receipt(path, text):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".migration-receipt-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise MigrationError("%s appeared during verification; retry the global migration" % path) from None
    finally:
        os.unlink(tmp)


def _copied_global_sources(text):
    """Read source paths from versioned and older migration records."""
    lines = (text or "").splitlines()
    if len(lines) < 3 or lines[0] != MIGRATION_HEADER:
        return {}
    sources = {}
    for agent, line in zip(HARNESSES, lines[1:3]):
        prefix = "  %s: " % agent
        if line.startswith(prefix):
            path = line[len(prefix):].lstrip(" ")
            if os.path.isabs(path):
                sources[agent] = os.path.realpath(path)
    return sources


def _matching_global_markdown(dest, outputs):
    if os.path.islink(dest):
        return False
    try:
        have, problems = _entries(dest, skip={MIGRATION_MANIFEST}, refuse_links=True)
    except (OSError, UnicodeDecodeError):
        return False
    return have == outputs and not problems


def _global_copy_state(cfg, scope, over):
    dest = scope["store"]
    sources = {a: os.path.realpath(s) for a, s in legacy_stores(cfg, scope, over).items() if _legacy_has_content(s)}
    if not sources:
        return "shared"
    primary = _read_migration_manifest(dest)
    receipt = primary if _is_global_receipt_v2(primary) else _read_migration_manifest(dest, GLOBAL_MIGRATION_CONFIRMATION)
    if _is_global_receipt_v2(receipt):
        copied = _copied_global_sources(receipt)
        return "shared" if all(copied.get(a) == p for a, p in sources.items()) else "unmigrated"
    old_paths = _copied_global_sources(primary)
    if all(old_paths.get(a) == p for a, p in sources.items()):
        # Old receipts listed absent sources as well. Verify the files before
        # accepting the old record so a restored store cannot be missed.
        try:
            outputs, _, problems = build(cfg, scope, {}, over)
            if not problems and _matching_global_markdown(dest, outputs) and not verify(cfg, scope, dest, {}, over):
                return "verified-legacy"
        except (MigrationError, OSError, ValueError):
            pass
    return "unmigrated"


def single_agent(cfg):
    """True when only one agent's home exists: there is nothing to share between agents yet."""
    return not (os.path.isdir(cfg["paths"]["claude_home"]) and os.path.isdir(cfg["agent"]["codex_home"]))


def global_state(cfg, over=None):
    """shared | verified-legacy | unmigrated | single-agent | new | upgrade.
    shared = [global] shared is on and the old stores were copied or have nothing to copy.
    verified-legacy = the copied files verify but still need a versioned receipt.
    unmigrated = the flag is on, but a nonempty old store has no record of a completed copy.
    enable-global copies and the config stays. single-agent = only one agent's home exists (nothing
    to share yet). new = both exist and neither has a global store with content (still opt-in:
    install.sh asks one [y/N], default no). upgrade = both exist and some old global store has content (a preview and
    one [y/N] first)."""
    p = cfg["paths"]
    if cfg["global"]["shared"]:
        return _global_copy_state(cfg, global_scope(cfg), over)
    if single_agent(cfg):
        return "single-agent"
    for store in (p["claude_global_store"], p["codex_global_store"]):
        if os.path.isdir(store) and any(not n.startswith(".") for n in os.listdir(store)):
            return "upgrade"
    return "new"


def _is_late_candidate(name, skip=()):
    """A top-level entry of an old store that can be a LATE memory write: a memory name
    (_is_memory_name) that is a markdown file. A directory or other file type is not memory (build()
    reports it NOT MIGRATED and fold-late cannot place it), so it is never a late write."""
    return _is_memory_name(name, skip) and name.endswith(".md")


def _is_or_under_by_identity(path, root):
    """True when `path`, or any ancestor of its realpath, is the SAME directory as `root` by device +
    inode (os.path.samefile). Path strings can differ for one folder (case on a case-insensitive
    volume, firmlinks), so identity is the test. An unstattable path is not proven identical."""
    cur = os.path.realpath(path)
    while True:
        try:
            if os.path.samefile(cur, root):
                return True
        except OSError:
            pass
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def late_writes(cfg, scope, over=None):
    """(record_mtime, [paths], [errors]) for a shared store whose migration is RECORDED: the
    top-level .md files of its old per-agent stores (every agent in legacy_stores) that are newer
    than the completed-migration record (MIGRATED-FROM.txt, and the global v2 confirmation). They
    were written after the switch, where no agent boots from, and migration never saw them. A
    symlink into the shared store is not a write. An old store that cannot be read is an error
    string, not an exception. (None, [], []) when there is no record."""
    times = []
    for name in (MIGRATION_MANIFEST, GLOBAL_MIGRATION_CONFIRMATION):
        try:
            if _read_migration_manifest(scope["store"], name) is not None:
                times.append(os.stat(os.path.join(scope["store"], name)).st_mtime)
        except OSError:
            pass
    if not times:
        return None, [], []
    record, out, errors = max(times), [], []
    shared = os.path.realpath(scope["store"])
    for store in legacy_stores(cfg, scope, over).values():
        if not os.path.isdir(store):
            continue
        if notes_config._under(store, shared) or _is_or_under_by_identity(store, scope["store"]):
            continue    # the old folder is, or sits under, the shared store: it is the live store, not an old one
        skip = _skip_names(scope, store)
        try:
            names = sorted(os.listdir(store))
        except OSError as exc:
            errors.append("%s: %s" % (store, exc.strerror or exc))
            continue
        for name in names:
            if not _is_late_candidate(name, skip):
                continue
            p = os.path.join(store, name)
            try:
                if os.path.islink(p) and notes_config._under(os.path.realpath(p), shared):
                    continue
                if _same_existing_file(p, os.path.join(scope["store"], name)):
                    continue    # a hard link or case-variant link of the shared file: not a write
                if os.lstat(p).st_mtime > record:
                    out.append(p)
            except OSError:
                pass
    return record, out, errors


def _same_existing_file(a, b):
    """True when both exist and are the same file on disk (device + inode)."""
    try:
        return os.path.lexists(b) and os.path.samefile(a, b)
    except OSError:
        return False


def fold_late_command(name):
    """The exact pasteable fold-late command for scope `name` ("global" for the global store)."""
    return "python3 %s fold-late --scope %s" % (shlex.quote(os.path.realpath(__file__)), shlex.quote(name))


def cmd_fold_late(args):
    """Fold the late writes of old per-agent stores into the shared store, never over a file:
    a name absent from the shared store is copied; an identical one is just folded; a differing one
    prints a unified diff and waits (merge by hand into the shared file, then pass `--done FILE`).
    A folded original moves into <old store>/.folded/<timestamp>/, which clears the finding.
    The shared store's existing files are never written."""
    import difflib
    cfg, scope = _scope_args(name=args.scope)
    if not scope.get("shared_store"):
        print("shared_store: scope %s is not opted in" % scope["name"], file=sys.stderr)
        return 2
    done = {os.path.basename(d) for d in (args.done or [])}
    with _global_reflect_locks("fold-late of %s" % scope["name"]) as current:
        scope = find_scope(current, args.scope)
        dest = scope["store"]
        record, late, errors = late_writes(current, scope)
        for e in errors:
            print("PROBLEM cannot read old store %s" % e, file=sys.stderr)
        if record is None:
            print("shared_store: %s has no completed-migration record; run migrate first" % dest, file=sys.stderr)
            return 2
        inside = [o for o in late if notes_config._under(os.path.dirname(o), dest)
                  or _is_or_under_by_identity(os.path.dirname(o), dest)
                  or _same_existing_file(o, os.path.join(dest, os.path.basename(o)))]
        if inside:
            print("shared_store: refusing to fold: %s resolves inside the shared store %s; nothing was moved"
                  % (inside[0], dest), file=sys.stderr)
            return 2
        stamp = time.strftime("%Y%m%d-%H%M%S")
        pending = 0
        copied = []
        for unused in sorted(done - {os.path.basename(o) for o in late}):
            print("NOTE --done %s matches no late file; ignored" % unused)
        for old in late:
            name = os.path.basename(old)
            target = os.path.join(dest, name)
            if os.path.isdir(old):
                print("PENDING %s: a folder named like a memory file; move it out of the old store by hand" % old)
                pending += 1
                continue
            try:
                with open(old, encoding="utf-8") as fh:
                    text = fh.read()
            except (OSError, UnicodeDecodeError) as exc:
                print("PENDING %s: cannot read it (%s); copy it by hand" % (old, exc))
                pending += 1
                continue
            action = None
            if not os.path.lexists(target):
                try:
                    with open(target, "x", encoding="utf-8") as fh:
                        fh.write(text)
                except OSError as exc:
                    print("PENDING %s: cannot copy it into %s (%s); copy it by hand" % (old, target, exc))
                    pending += 1
                    continue
                action = "copied into %s" % target
                copied.append(name)
            else:
                try:
                    with open(target, encoding="utf-8") as fh:
                        have = fh.read()
                except (OSError, UnicodeDecodeError):
                    have = None
                if have == text:
                    action = "identical to %s" % target
                elif name in done:
                    action = "merged by hand into %s (--done)" % target
                else:
                    pending += 1
                    print("PENDING %s differs from the shared copy %s. Merge the lines you want into the shared "
                          "file by hand (the shared file is live: do not move it), then re-run with --done %s. "
                          "Diff (shared -> old):" % (old, target, name))
                    diff = difflib.unified_diff((have or "").splitlines(True), text.splitlines(True),
                                                fromfile=target, tofile=old)
                    sys.stdout.write("".join(diff))
                    continue
            keep = os.path.join(os.path.dirname(old), ".folded", stamp)
            try:
                os.makedirs(keep, exist_ok=True)
                moved = os.path.join(keep, name)
                n = 1
                while os.path.lexists(moved):   # a same-second rerun never replaces an earlier folded copy
                    n += 1
                    moved = os.path.join(keep, "%s.%d" % (name, n))
                os.rename(old, moved)
            except OSError as exc:
                print("PENDING %s: %s, but the old copy could not be moved (%s); move it out by hand"
                      % (old, action, exc))
                pending += 1
                continue
            print("folded %s: %s; the old copy moved to %s" % (name, action, moved))
        if copied:
            print("NOTE %s copied in without an index line: add a line for %s to the shared MEMORY.md."
                  % (", ".join(copied), "it" if len(copied) == 1 else "each"))
        if not late:
            print("nothing to fold: no old-store file is newer than the migration record.")
        return 1 if pending or errors else 0


def migrate_command(name, cfg=None, scope=None, include_existing=False, over=None):
    """The exact command that migrates scope `name` ("global" for the global store), pasteable as
    printed: an agent that never had a store folder gets `--<agent>-store "$(mktemp -d)"` (migrate
    wants an empty folder named for it), and a shared store that already has files gets
    `--include-existing`. `over` ({agent: folder}) names an old store the config still points at (a scope
    that has not yet dropped its custom `store` key): it is pre-filled as `--<agent>-store "<folder>"`
    only when that folder exists; a missing one gets "$(mktemp -d)" like an agent with no store."""
    cmd = "python3 %s migrate --scope %s" % (shlex.quote(os.path.realpath(__file__)), shlex.quote(name))
    if cfg is not None and scope is not None and not scope.get("is_global"):
        found = _old_store_findings(cfg, scope)
        one = found["recorded"][0] if len(found["recorded"]) == 1 and not found["default_claude"] else None
        for a, st in legacy_stores(cfg, scope, over).items():
            if over and over.get(a) and os.path.isdir(over[a]):
                cmd += ' --%s-store "%s"' % (a, _dq(over[a]))
            elif a == "claude" and found["recorded"]:   # several: a template the user fills in
                cmd += ' --claude-store "%s"' % (_dq(one) if one else FILL_IN_FOLDER)
            elif not os.path.isdir(st):
                cmd += ' --%s-store "$(mktemp -d)"' % a
    if include_existing:
        cmd += " --include-existing"
    return cmd


LEDGER_NAME = "custom-stores.json"


def _dq(path):
    """`path` safe inside double quotes in a shell command."""
    return re.sub(r'([\\"$`])', r"\\\1", path)


def ledger_path(cfg):
    return notes_config.shared_state_path(LEDGER_NAME, cfg=cfg)


def _read_ledger(cfg):
    """(ledger, error): {root realpath: [entry]}. A missing file is ({}, None). A file that cannot be
    read, parsed or has the wrong shape is ({}, reason): never silently empty (scope_state fails closed)."""
    path = ledger_path(cfg)
    if not os.path.lexists(path):
        return {}, None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        ok = isinstance(data, dict) and all(
            isinstance(v, list) and all(isinstance(e, dict) and isinstance(e.get("path"), str) and e["path"]
                                        for e in v) for v in data.values())
        if not ok:
            return {}, "not a {root: [entry, ...]} object"
        return data, None
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return {}, str(exc) or exc.__class__.__name__


def _write_ledger(cfg, data):
    path = ledger_path(cfg)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".custom-stores-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


@contextmanager
def _ledger_lock(cfg):
    lock = ledger_path(cfg) + ".lock"
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with open(lock, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _same_path(a, b):
    return os.path.realpath(a) == os.path.realpath(b)


def _update_ledger(cfg, change):
    """Read-modify-write the ledger under its lock; `change(data)` returns True when it edited.
    A corrupt ledger is left in place (the evidence) and warned about on stderr."""
    with _ledger_lock(cfg):
        data, err = _read_ledger(cfg)
        if err:
            print("session-notes: the custom-store ledger %s is unreadable (%s); not updating it"
                  % (ledger_path(cfg), err), file=sys.stderr)
            return
        if change(data):
            _write_ledger(cfg, data)


def record_custom_stores(cfg, cwd=None):
    """Remember each custom Claude `store` a (not yet shared) scope runs with, keyed by the scope's
    root: `scope_state` needs it after the scope drops the key to opt in. With `cwd`, only the scope
    holding it. Never raises: a read-only state dir must not break a boot or a write."""
    try:
        scopes = [s for s in cfg["scopes"] if not s.get("shared_store") and s.get("custom_claude_store")]
        if cwd is not None:
            name = notes_config.stores_for(cwd, cfg).get("scope")
            scopes = [s for s in scopes if s["name"] == name]
        if not scopes:
            return

        def change(data):
            edited = False
            now = _now()
            for s in scopes:
                entries = data.setdefault(os.path.realpath(s["root"]), [])
                hit = next((e for e in entries if _same_path(e["path"], s["custom_claude_store"])), None)
                if hit is None:
                    entries.append({"path": s["custom_claude_store"], "first_seen": now, "last_seen": now,
                                    "consumed": False})
                    edited = True
                elif hit.get("last_seen", "")[:10] != now[:10]:
                    hit["last_seen"] = now   # at most one rewrite a day
                    edited = True
            return edited
        _update_ledger(cfg, change)
    except Exception as exc:
        print("session-notes: could not record the custom store (%s)" % exc, file=sys.stderr)


def mark_consumed(cfg, scope, path):
    """A successful `migrate --claude-store PATH` consumed that recorded path: it stops being an old
    store while the shared store has a migration record (without one it counts again)."""
    if not path or scope.get("is_global"):
        return
    path = os.path.expanduser(path)

    def change(data):
        edited = False
        for e in data.get(os.path.realpath(scope["root"]), []):
            if _same_path(e["path"], path) and not e.get("consumed"):
                e["consumed"] = True
                e["consumed_at"] = _now()
                edited = True
        return edited
    _update_ledger(cfg, change)


def _old_store_findings(cfg, scope, over=None):
    """What makes an opted-in scope's old stores count: `default` (a default per-agent store holds
    content), `default_claude` (the default CLAUDE one does), `recorded` (recorded custom Claude
    stores that exist and hold content, unconsumed or with no migration record in the shared store), `ledger_error` (the ledger is unreadable)."""
    found = {"default": False, "default_claude": False, "recorded": [], "ledger_error": None}
    for a, st in legacy_stores(cfg, scope, over).items():
        if has_memory_files(scope, st):
            found["default"] = True
            found["default_claude"] = found["default_claude"] or a == "claude"
    if scope.get("is_global"):
        return found
    data, err = _read_ledger(cfg)
    found["ledger_error"] = err
    here = [legacy_stores(cfg, scope, over)[a] for a in notes_config.AGENTS] + [scope["store"]]
    # a consumed folder is an old store again while the shared store has no completed-migration record
    migrated = _read_migration_manifest(scope["store"]) is not None
    for e in data.get(os.path.realpath(scope["root"]), []):
        p = e["path"]
        if ((not e.get("consumed") or not migrated) and not any(_same_path(p, h) for h in here)
                and not any(_same_path(p, q) for q in found["recorded"]) and has_memory_files(scope, p)):
            found["recorded"].append(p)
    return found


def scope_state(cfg, scope, over=None):
    """"shared" | "unmigrated" for a scope that opted in. unmigrated = the shared store has no
    completed-migration record (MIGRATED-FROM.txt) while an old store for the scope still holds
    content: a default per-agent store, or a custom Claude `store` a session once ran with
    (recorded in the custom-store ledger; the scope had to drop the key to opt in). A write then
    would fork the store (migrate refuses a destination whose content differs). An unreadable
    ledger also reads unmigrated (fail closed). A scope with no old content (a new user) is shared."""
    if _read_migration_manifest(scope["store"]) is not None:
        return "shared"
    f = _old_store_findings(cfg, scope, over)
    return "unmigrated" if f["default"] or f["recorded"] or f["ledger_error"] else "shared"


def remedy_text(name, cfg=None, scope=None, include_existing=False):
    """The one place that says what to do about an unmigrated scope: the pasteable migrate command
    (with `--claude-store "<recorded path>"` when a recorded custom store is the reason), or why
    there is no single command (several custom stores; an unreadable ledger)."""
    found = _old_store_findings(cfg, scope) if cfg is not None and scope and not scope.get("is_global") else None
    if found and found["ledger_error"] and not (found["default"] or found["recorded"]):
        return ("Cannot check for a custom store: the ledger %s is unreadable (%s). Fix or delete that file "
                "(it only remembers which custom `store` paths this scope used), then retry."
                % (ledger_path(cfg), found["ledger_error"]))
    if found and (len(found["recorded"]) > 1 or (found["recorded"] and found["default_claude"])):
        paths = list(found["recorded"]) + ([legacy_stores(cfg, scope)["claude"]] if found["default_claude"] else [])
        return ("Several old Claude stores hold content: %s. migrate takes ONE --claude-store: merge them "
                "into one folder and move the others away (so they no longer hold memory files), then fill in "
                "that folder and run: %s"
                % (", ".join('"%s"' % p for p in paths),
                   migrate_command(name, cfg, scope, include_existing=include_existing)))
    return "Run: " + migrate_command(name, cfg, scope, include_existing=include_existing)


def unmigrated_line(name, cfg=None, scope=None):
    forked = bool(scope) and has_content(scope["store"])
    extra = (" The shared store already holds files; this command keeps them (it refuses, naming "
             "them, if any differs from an old store's copy).") if forked else ""
    return ("session-notes: shared memory for %s is not migrated yet (the old per-agent stores still hold "
            "content), so writes to it are refused. %s%s"
            % ("the global store" if name == "global" else "scope " + name,
               remedy_text(name, cfg, scope, include_existing=forked), extra))


def scope_boot_line(cfg, scope):
    """The one boot line for an unmigrated shared scope, else None."""
    if scope and scope.get("shared_store") and scope_state(cfg, scope) == "unmigrated":
        return unmigrated_line(scope["name"], cfg, scope)
    return None


def global_boot_line(cfg):
    """The one boot line for an unmigrated shared global store, else None."""
    if notes_config.global_shared(cfg) and global_state(cfg) == "unmigrated":
        return unmigrated_line("global")
    return None


def boot_lines(cfg, cwd, which=("scope", "global")):
    """The unmigrated boot lines for a session started in `cwd`: the scope holding cwd (if it
    opted in and is unmigrated) and/or the global store. [] in every other state."""
    out = []
    record_custom_stores(cfg, cwd)
    if "scope" in which:
        name = notes_config.stores_for(cwd, cfg).get("scope")
        scope = next((s for s in cfg["scopes"] if s["name"] == name), None) if name else None
        line = scope_boot_line(cfg, scope)
        if line:
            out.append(line)
    if "global" in which:
        line = global_boot_line(cfg)
        if line:
            out.append(line)
    return out


# ---------------------------------------------------------------- the session-start offer
DECLINE_NAME = "shared-store-declines.json"


def declines_path(cfg):
    return notes_config.shared_state_path(DECLINE_NAME, cfg=cfg)


def _read_declines(cfg):
    """{scope root realpath: {"declined_at": stamp}}. A missing file is {}. Raises on anything
    unreadable or of the wrong shape: the caller treats that as declined (never a crash)."""
    path = declines_path(cfg)
    if not os.path.lexists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError("not a {root: {...}} object")
    return data


def is_declined(cfg, scope):
    """True when the user declined the offer for this scope. Unreadable file: declined."""
    try:
        return os.path.realpath(scope["root"]) in _read_declines(cfg)
    except Exception:
        return True


def _write_declines(cfg, data):
    path = declines_path(cfg)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".declines-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _decline_scope(cfg, name):
    scope = find_scope(cfg, name)
    if scope.get("is_global"):
        raise MigrationError("decline applies to a configured scope, not the global store")
    return scope


def cmd_decline(args, undo):
    cfg = notes_config.load()
    scope = _decline_scope(cfg, args.scope)
    key = os.path.realpath(scope["root"])
    lock = declines_path(cfg) + ".lock"
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with open(lock, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            try:
                data = _read_declines(cfg)
            except Exception as exc:
                raise MigrationError("the decline file %s is unreadable (%s); fix or delete it"
                                     % (declines_path(cfg), exc))
            if undo:
                had = data.pop(key, None) is not None
                if had:
                    _write_declines(cfg, data)
                print("scope %s: %s" % (scope["name"], "offer restored (decline removed)" if had
                                        else "was not declined; nothing changed"))
            else:
                data[key] = {"declined_at": _now()}
                _write_declines(cfg, data)
                print("scope %s: offer declined (undo: python3 %s undecline --scope %s)"
                      % (scope["name"], shlex.quote(os.path.realpath(__file__)), shlex.quote(scope["name"])))
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return 0


def _pack_status(cfg, scope, over=None):
    """How the scope's merged store, as it would be after `migrate`, fares: ("ok", None) when it loads
    into Codex's boot pack without a dropped or truncated file, ("problems", [str]) when `build`
    reports problems (a stray non-.md file in an old store, say), ("too_big", (cap, [file names])) when
    the pack would drop or cut those files, or ("unknown", None) when the trial could not be set up.
    Writes only a temp dir (removed here)."""
    stores = legacy_stores(cfg, scope, over)
    if not any(has_memory_files(scope, stores[a]) for a in HARNESSES):
        return "ok", None     # nothing to merge: the pack only gains an empty store
    outputs, _report, problems = build(cfg, scope, over=over)
    # an agent that never ran here has no store folder: that is an empty side, not a refusal
    gone = [missing_store_problem(a, stores[a]) for a in HARNESSES if not os.path.isdir(stores[a])]
    problems = [p for p in problems if p not in gone]
    if problems:
        return "problems", problems
    here = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    saved = os.environ.get("SESSION_NOTES_AGENT")
    sys.path.insert(0, os.path.join(here, "hooks"))
    try:
        import codex_session_start as css  # forces codex mode in os.environ at first import
    finally:
        sys.path.pop(0)
        if saved is None:
            os.environ.pop("SESSION_NOTES_AGENT", None)
        else:
            os.environ["SESSION_NOTES_AGENT"] = saved
    ccfg = notes_config.load(env=dict(os.environ, SESSION_NOTES_AGENT="codex"))
    tmp = tempfile.mkdtemp(prefix="session-notes-offer-")
    try:
        for name, text in outputs.items():
            with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                fh.write(text)
        trial = copy.deepcopy(ccfg)
        mine = next((s for s in trial["scopes"] if s["name"] == scope["name"]), None)
        if mine is None:
            return "unknown", None
        # NOTE: the real shared store path differs from this temp path in length, and plan_context
        # prints the store path into its headers, so a store within a few dozen characters of the cap
        # can be judged either way
        mine["shared_store"], mine["store"] = True, tmp
        _text, entries = css.plan_context(scope["root"], trial)
        real = os.path.realpath(tmp)
        cut = [os.path.basename(e["path"]) for e in entries
               if e["status"] in ("dropped", "truncated") and os.path.realpath(e["path"]).startswith(real + os.sep)]
        return ("too_big", (trial["agent"]["codex_boot_bytes"], cut)) if cut else ("ok", None)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


HOWTO = "docs/tools.md#turn-on-the-shared-store-for-a-project"


def _offer_pair(user, me, n, cmds):
    """(user text, model text) for the offer. The user text is plain words and goes to the user. The
    model text is the same text plus the exact commands and the how-to pointer, because only the model
    runs them (and only when the user asks)."""
    model = (user + "\nFor the model, not the user: run nothing until the user asks. " + "".join(c + " " for c in cmds)
             + "Not now: python3 %s decline --scope %s (undo: undecline). How-to: %s in the session-notes repo."
             % (me, n, HOWTO))
    return user, model


def offer_line(cfg, cwd):
    """The shared-store offer for a session started in `cwd`, as a (user text, model text) pair, else
    None. The user text is plain words (what to ask the model for); the model text adds the exact
    commands and the how-to pointer. THE eligibility rule: both agents are installed (not
    single_agent), cwd is in a configured scope that does not use the shared store, does not have
    live = "none", has not set shared_store_offer = false, and was not declined. An eligible scope is NEVER silent:
    when `build` reports problems, or the merged store would not load whole into Codex's boot pack, the
    line says what blocks it and to ask the model to fix that and migrate. A scope with a custom
    Claude `store` is judged on that store, and the plan command pre-fills it. An unreadable
    custom-store ledger (and no migration record) gets a line naming the ledger instead.
    Never raises: any error means no offer."""
    try:
        if single_agent(cfg):
            return None
        name = notes_config.stores_for(cwd, cfg).get("scope")
        scope = next((s for s in cfg["scopes"] if s["name"] == name), None) if name else None
        if not scope or scope.get("shared_store") or scope.get("live") == "none":
            return None
        if scope.get("shared_store_offer") is False or is_declined(cfg, scope):
            return None
        me = shlex.quote(os.path.realpath(__file__))
        n = shlex.quote(scope["name"])
        skip = "Not now: ask me to skip it."
        found = _old_store_findings(cfg, scope)
        if found["ledger_error"] and _read_migration_manifest(scope["store"]) is None:
            # the plan would refuse on the ledger, so say so here rather than go silent
            return _offer_pair(
                "This project (%s) does not use the shared store, and the custom-store ledger %s is "
                "unreadable (%s), so an old custom `store` cannot be ruled out. Fix or delete that file (it "
                "only remembers which custom `store` paths a scope used): ask me to do it, then ask me to "
                "migrate %s. %s" % (scope["name"], ledger_path(cfg), found["ledger_error"], scope["name"], skip),
                me, n, [])
        custom = scope.get("custom_claude_store") or ""
        over = {"claude": custom} if custom else None
        if not custom:
            # `store` was dropped: exactly one recorded custom store and no default Claude content is
            # still ONE old store, and the plan command pre-fills it
            if len(found["recorded"]) == 1 and not found["default_claude"]:
                over = {"claude": found["recorded"][0]}
        if recorded_conflict(cfg, scope, over, quiet=True):
            return None     # another old Claude store has content: the plan would refuse, and "empty" would be false
        status, detail = _pack_status(cfg, scope, over)
        if status == "unknown":
            return None
        # the same pasteable builder the unmigrated refusal uses (it adds --<agent>-store "$(mktemp -d)"
        # for an agent that never had a store folder, and --claude-store "<custom>" for a custom store);
        # plan takes those flags too
        migrate = migrate_command(scope["name"], cfg, scope, over=over)
        plan = migrate.replace(" migrate --scope ", " plan --scope ", 1)
        stores = legacy_stores(cfg, scope, over)
        empty = status == "ok" and not any(has_memory_files(scope, stores[a]) for a in HARNESSES)
        drop = " (Opting in means dropping its custom `store` key; the plan command already names the old store.)" if custom else ""
        optin = ("Migrating needs `shared_store = true` in the scope's [[scopes]] entry first (the user edits "
                 "the config; `settings-line` prints the Claude settings after).")
        if status == "problems":
            first = detail[0]
            return _offer_pair(
                "This project (%s) keeps separate Claude and Codex memory, but sharing is blocked: %d problem%s "
                "in the old stores, the first is: %s. Ask me to fix that and migrate %s. %s"
                % (scope["name"], len(detail), "" if len(detail) == 1 else "s", first, scope["name"], skip),
                me, n, ["Check with: %s. Fix every problem it lists, then migrate: %s." % (plan, migrate), optin + drop])
        if status == "too_big":
            cap, cut = detail
            return _offer_pair(
                "This project (%s) keeps separate Claude and Codex memory, but sharing is blocked: the merged "
                "memory is too big for Codex's boot pack (limit %d bytes; %s would be cut). Ask me to trim that "
                "and migrate %s. %s" % (scope["name"], cap, ", ".join(sorted(set(cut))), scope["name"], skip),
                me, n, ["Check with: %s (a dry run). Trim the named file(s), then migrate: %s." % (plan, migrate),
                        optin + drop])
        if empty:
            return _offer_pair(
                "This project (%s) keeps separate Claude and Codex memory; both are empty, so there is nothing "
                "to copy. To share one memory from the start, just ask me to turn on the shared store for %s. %s"
                % (scope["name"], scope["name"], skip),
                me, n, ["Nothing to copy, so there is no preview or migration step: set `shared_store = true` in the scope's "
                        "[[scopes]] entry%s, then run: python3 %s settings-line --scope %s."
                        % (" and drop its `store` key" if custom else "", me, n)])
        return _offer_pair(
            "This project (%s) keeps separate Claude and Codex memory. To share one memory between them, just "
            "ask me to migrate %s to the shared store.%s %s"
            % (scope["name"], scope["name"],
               " (Its custom `store` setting would be dropped.)" if custom else "", skip),
            me, n, ["Preview: %s." % plan, "Migrate after the user's yes: %s." % migrate, optin + drop])
    except Exception:
        return None


def _write_record_once(dest, text):
    """Write dest/MIGRATED-FROM.txt unless one is there (atomic, exclusive: two writers racing
    to record the same fresh store both leave one intact file)."""
    os.makedirs(dest, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest, prefix=".migration-record-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.link(tmp, os.path.join(dest, MIGRATION_MANIFEST))
        except FileExistsError:
            pass
    finally:
        os.unlink(tmp)


def record_fresh_store(cfg, scope):
    """A shared scope with nothing to copy gets its completed-migration record when a writer first
    touches it, so "shared" is recorded, not inferred from absence: a later stray write to an old
    per-agent path can never turn a working store into a refused one."""
    if _read_migration_manifest(scope["store"]) is not None:
        return
    f = _old_store_findings(cfg, scope)
    if f["default"] or f["recorded"] or f["ledger_error"]:
        return
    _write_record_once(scope["store"],
                       "%s\n  (nothing to copy: the shared store was created with no old per-agent content)\n"
                       "Created by %s; the old stores were not touched.\n" % (MIGRATION_HEADER, "a first write"))


def check_or_record(cfg, store):
    """For the writers (codex_save commit, reflect_lock acquire): the refusal text, or None after
    recording a fresh shared scope store. Default-deny: refuse only while an old store has content."""
    record_custom_stores(cfg)
    text = store_refusal(cfg, store)
    if text:
        return text
    real = os.path.realpath(store)
    for s in cfg["scopes"]:
        if s.get("shared_store") and os.path.realpath(s["store"]) == real:
            record_fresh_store(cfg, s)
    return None


def store_refusal(cfg, store):
    """None, or the refusal text, when `store` is a shared store (a shared_store scope's, or the
    shared global store) that is unmigrated. The writers (codex_save commit, reflect_lock acquire)
    call this: default-deny, so a write can never create a shared store ahead of its migration."""
    real = os.path.realpath(store)
    if notes_config.global_shared(cfg) and real == os.path.realpath(cfg["paths"]["global_store"]):
        return unmigrated_line("global") if global_state(cfg) == "unmigrated" else None
    for s in cfg["scopes"]:
        if s.get("shared_store") and os.path.realpath(s["store"]) == real:
            return scope_boot_line(cfg, s)
    return None


def _global_cfg(agent="claude", text=None):
    """Resolve the config for an explicit agent, independent of the command's caller."""
    return notes_config.load(env=dict(os.environ, SESSION_NOTES_AGENT=agent), text=text)


def _global_reflect_paths(cfg):
    codex = _global_cfg(agent="codex")
    return list(dict.fromkeys(os.path.realpath(notes_config.state_path("reflect.lock", cfg=c))
                              for c in (cfg, codex)))


@contextmanager
def _global_reflect_locks(what="global migration"):
    """Hold both agents' state locks (the global switch and a project migration both use it).
    Every cooperating writer takes its state lock before its store locks, so the destination
    can be installed by directory rename."""
    cfg = _global_cfg()
    paths = _global_reflect_paths(cfg)
    # A migration must conflict even with a reflect in the same session.
    label = "%s (pid %d)" % (what, os.getpid())
    with ExitStack() as held:
        for path in paths:
            result = reflect_lock.acquire_all(label, label, os.getpid(), "shell", paths=[path])
            if result != "acquired":
                raise MigrationError("reflect lock held by %s; wait for it to finish, then retry" % result)
            held.callback(reflect_lock.release_all, label, label, paths=[path])
        cfg = _global_cfg()
        if _global_reflect_paths(cfg) != paths:
            raise MigrationError("the reflect lock locations changed; retry the migration")
        yield cfg


def _global_destination_problem(scope, outputs, manifest_text):
    dest = scope["store"]
    if os.path.islink(dest) or (os.path.lexists(dest) and not os.path.isdir(dest)):
        return "%s is not a real directory; move it aside, then run enable-global again" % dest
    if not os.path.isdir(dest):
        return None
    names = set(os.listdir(dest))
    if ".reflect.lock" in names:
        return ("%s holds a reflect lock (.reflect.lock); wait for it or run reflect_lock.py "
                "status, then retry" % dest)
    if has_content(dest):
        manifest = os.path.join(dest, MIGRATION_MANIFEST)
        previous = _read_migration_manifest(dest)
        expected = _copied_global_sources(manifest_text)
        recorded = _copied_global_sources(previous)
        # A compatible legacy record can have a different path spelling or layout.
        # Leave existing provenance and recovery notes byte-for-byte intact.
        same_sources = expected and all(recorded.get(agent) == store for agent, store in expected.items())
        valid_manifest = not os.path.lexists(manifest) or previous == manifest_text or same_sources
        target = _global_receipt_target(dest)
        if target != manifest and os.path.lexists(target):
            confirmation = _read_migration_manifest(dest, GLOBAL_MIGRATION_CONFIRMATION)
            valid_manifest = valid_manifest and confirmation == manifest_text
        if valid_manifest and _matching_global_markdown(dest, outputs):
            return None
        return ("%s already has different content; refusing to overwrite it. With reflects stopped, move the "
                "shared directory to a backup location, run enable-global again, then reconcile the backed-up "
                "files with the migrated store." % dest)
    extra = names - {".reflect.lock.breaking"}
    if extra:
        return ("%s is not empty (%s); refusing to move into place. By hand: move those entries out "
                "(for example `mv %s/.backups ~/shared-store-aside`) or remove the empty folder, then run "
                "enable-global again" % (dest, ", ".join(sorted(extra)), dest))
    return None


def old_global_imports(cfg):
    """[(line, path)] of CLAUDE.md lines @importing a file under an OLD per-agent global store.
    They stay (this tool edits only its own marked blocks) and would load the old copy beside
    the shared one, so the plan names each one for the user to remove."""
    cdir = os.environ.get("CLAUDE_CONFIG_DIR") or cfg["paths"]["claude_home"]
    path = os.path.join(cdir, "CLAUDE.md")
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return out
    for ln in lines:
        b = ln.strip()
        if b.startswith("@") and len(b) > 1:
            target = os.path.expanduser(b[1:])
            if not os.path.isabs(target):
                target = os.path.join(os.path.dirname(path), target)
            if any(notes_config._under(target, old) for old in
                   (cfg["paths"]["claude_global_store"], cfg["paths"]["codex_global_store"])):
                out.append((b, target))
    return out


def config_block():
    return "%s\n[global]\nshared = true\n%s\n" % (CONFIG_BEGIN, CONFIG_END)


def new_config_text(old):
    """The config text with the marked [global] block added; ValueError when it cannot be added
    safely (an existing [global] table is the user's own: set shared = true there by hand)."""
    old = old or ""
    if CONFIG_BEGIN in old:
        return old
    if _GLOBAL_TABLE_RE.search(old):
        raise ValueError("the config already has a [global] table. Set `shared = true` in it by hand, then run "
                         "`python3 bin/shared_store.py enable-global` again: it then copies the old stores "
                         "and leaves the config alone")
    new = (old if not old or old.endswith("\n") else old + "\n")
    new = new + ("\n" if new.strip() else "") + config_block()
    got = notes_config.parse_toml(new)
    if got.get("global") != {"shared": True}:
        raise ValueError("the config would not parse as intended with the block added")
    return new


def cmd_global_state(args):
    print(global_state(_global_cfg()))
    return 0


def _symlink_note(path):
    return ("%s is a symlink to %s: the block is written to THAT file (it may be tracked in another repo, "
            "and a second machine that pulls it gets shared = true without the store; run enable-global "
            "there too)." % (path, os.path.realpath(path)))


def _print_codex_advice(cfg, prefix=""):
    """What Codex needs once the global store is shared: the second handler registered AND trusted."""
    import codex_hooks
    chome = cfg["agent"]["codex_home"]
    reg = codex_hooks.global_handler_registered(chome)
    if reg:
        print(prefix + "Codex: the second SessionStart handler is registered; trust it once in /hooks "
              "if you have not (an untrusted hook silently does not run).")
    else:
        print(prefix + "Codex: run `sh install.sh --codex` from the main checkout, then trust the new hook "
              "(codex_global_start) in /hooks, or Codex loads NO global memory.")


def cmd_global_plan(args):
    cfg = _global_cfg()
    scope = global_scope(cfg)
    over = _over(args)
    st = global_state(cfg, over)
    print("global store: %s" % scope["store"])
    print("state: %s" % st)
    if st == "shared":
        print("already shared: [global] shared is on; nothing to do.")
        _print_codex_advice(cfg)
        return 0
    if st == "verified-legacy":
        print("The old migration receipt matches the copied files. Run enable-global --confirm-legacy to record "
              "that verification before editing the shared files.")
        _print_codex_advice(cfg)
        return 0
    outputs, report, problems = build(cfg, scope, {}, over)
    for ln in report:
        print("  " + ln)
    if not problems:
        problem = _global_destination_problem(scope, outputs, _migration_manifest(cfg, scope, over))
        if problem:
            problems.append(problem)
    budget_cfg = cfg
    path = notes_config.config_path()
    if st == "unmigrated":
        print("The flag [global] shared is already on but the old stores have not been copied into %s. "
              "Run enable-global to copy them and leave the config alone." % scope["store"])
    else:
        try:
            new = new_config_text(_config_text(path))
            budget_cfg = _global_cfg(text=new)
            _global_cfg(agent="codex", text=new)
        except (ValueError, OSError, UnicodeDecodeError, notes_config.ConfigError) as exc:
            problems.append("%s: %s" % (path, exc))
        if os.path.islink(path):
            print("  NOTE " + _symlink_note(path))
    for pr in problems:
        print("  PROBLEM " + pr)
    if not problems:
        _budget_warn(scope, outputs, budget_cfg if notes_config.global_shared(budget_cfg) else None)
    print("What the switch does:")
    print("  - the global store becomes SHARED IN EVERY FOLDER, isolated scopes included: Claude and "
          "Codex both read and write %s." % scope["store"])
    print("  - a scope with live = \"none\" still never shares its SCOPE store across agents.")
    print("  - the old global stores are copied, never moved, changed or deleted; they stay as a fallback.")
    if st != "unmigrated":
        print("  - adds a marked [global] shared = true block to %s (a backup copy is kept)." % path)
    _print_codex_advice(cfg, prefix="  - ")
    for line, _t in old_global_imports(cfg):
        print("  - REMOVE `%s` from your CLAUDE.md by hand: it loads the OLD store beside the shared one "
              "(rules_block.py global-import adds the shared lines in a marked block)." % line)
    print("  - " + _global_home_sentence(scope))
    print("plan only: nothing was written." if not problems else "RED: fix the PROBLEM lines first.")
    return 1 if problems else 0


def _config_text(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8", newline="") as fh:
            return fh.read()
    return None


def cmd_enable_global(args):
    with _global_reflect_locks() as cfg:
        return _enable_global(cfg, _over(args), args.confirm_legacy)


def _enable_global(cfg, over, confirm_legacy):
    scope = global_scope(cfg)
    shared = notes_config.global_shared(cfg)
    state = _global_copy_state(cfg, scope, over) if shared else None
    if confirm_legacy and state != "verified-legacy":
        raise MigrationError("the legacy receipt is no longer awaiting confirmation; run global-plan again")
    if shared:
        if state in ("unmigrated", "verified-legacy"):
            rc = _do_migrate(cfg, scope, {}, over, budget_cfg=cfg)
            if rc:
                return rc
            if state == "verified-legacy":
                print("Recorded a verified migration in %s." % scope["store"])
            else:
                print("[global] shared was already on; the old stores are now copied into %s." % scope["store"])
        elif has_content(scope["store"]):
            print("already shared: [global] shared is on.")
        else:
            rc = _do_migrate(cfg, scope, {}, over, budget_cfg=cfg)
            if rc:
                return rc
            print("[global] shared was already on and there are no old stores to copy; nothing was copied.")
        _print_codex_advice(cfg)
        return 0
    path = notes_config.config_path()
    if os.path.islink(path):
        print("shared_store: note: " + _symlink_note(path))
    try:
        old = _config_text(path)
        new = new_config_text(old)
        next_cfg = _global_cfg(text=new)
        _global_cfg(agent="codex", text=new)
    except (ValueError, OSError, UnicodeDecodeError, notes_config.ConfigError) as exc:
        # checked BEFORE any copy, so a refusal leaves nothing half done
        print("shared_store: %s: %s" % (path, exc), file=sys.stderr)
        return 2
    budget_cfg = next_cfg if notes_config.global_shared(next_cfg) else None
    rc = _do_migrate(cfg, scope, {}, over, budget_cfg=budget_cfg)
    if rc != 0:
        print("shared_store: the global switch stopped before the config was touched.", file=sys.stderr)
        return rc
    import rules_block
    if _config_text(path) != old:
        raise MigrationError("the config changed during the copy; it was left alone, rerun enable-global")
    bak = rules_block.write_with_backup(path, new, old) if new != old else None
    cfg = _global_cfg()  # what the config says now, not what this command meant to write
    if new != old:
        print("added the [global] shared = true block to %s%s" % (path, " (copy kept as %s)" % bak if bak else ""))
    else:
        print("the config at %s already holds the marked [global] block; it was not changed" % path)
    if cfg["global"]["shared"]:
        print("Global store is now shared: %s" % scope["store"])
        print(_global_home_sentence(scope))
        print(_memory_json_line(scope["store"]))
    else:
        print("Global store is NOT shared: the config has [global] shared = false (the marked block was edited). "
              "The old stores were copied into %s. Set `shared = true` in %s to switch." % (scope["store"], path))
    for line, _t in old_global_imports(cfg):
        print("REMOVE `%s` from your CLAUDE.md by hand (the old store loads beside the shared one)." % line)
    _print_codex_advice(cfg)
    return 0


def _parse_labels(items):
    out = {}
    for it in items or []:
        name, _, h = it.partition("=")
        if h not in HARNESSES or not name.endswith(".md") or "/" in name:
            raise MigrationError("--label wants FILE.md=claude|codex, got %r" % it)
        out[name] = h
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("global-state")
    for n in ("global-plan", "enable-global"):
        p = sub.add_parser(n)
        p.add_argument("--claude-store", metavar="PATH", help="the old Claude global store (default: from the config)")
        p.add_argument("--codex-store", metavar="PATH", help="the old Codex global store (default: from the config)")
        if n == "enable-global":
            p.add_argument("--confirm-legacy", action="store_true",
                           help="only record a verified older migration")
    for n in ("decline", "undecline"):
        p = sub.add_parser(n)
        p.add_argument("--scope", required=True)
    p = sub.add_parser("fold-late")
    p.add_argument("--scope", required=True)
    p.add_argument("--done", action="append", metavar="FILE",
                   help="a late file whose differing lines you merged into the shared copy by hand")
    for n in ("plan", "migrate", "settings-line"):
        p = sub.add_parser(n)
        p.add_argument("--scope", required=True)
        if n != "settings-line":
            p.add_argument("--label", action="append", metavar="FILE=claude|codex")
            p.add_argument("--claude-store", metavar="PATH", help="the Claude store to read (default: derived from the root)")
            p.add_argument("--codex-store", metavar="PATH", help="the Codex store to read (default: derived from the root)")
        if n == "migrate":
            p.add_argument("--include-existing", action="store_true",
                           help="also keep the files the shared store already holds (recovery for a store "
                                "written before its migration); never overwrites a file that differs")
    argv = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "plan":
            return cmd_plan(args)
        if args.cmd == "migrate":
            retry = shlex.join(["python3", os.path.realpath(__file__), *argv])
            return cmd_migrate(args, retry)
        if args.cmd == "settings-line":
            return cmd_settings_line(args)
        if args.cmd in ("decline", "undecline"):
            return cmd_decline(args, args.cmd == "undecline")
        if args.cmd == "fold-late":
            return cmd_fold_late(args)
        if args.cmd == "global-state":
            return cmd_global_state(args)
        if args.cmd == "global-plan":
            return cmd_global_plan(args)
        if args.cmd == "enable-global":
            return cmd_enable_global(args)
    except (MigrationError, notes_config.ConfigError) as exc:
        print("shared_store: %s" % exc, file=sys.stderr)
        return 2
    ap.print_help()
    return 2


def selftest():
    import json
    global build
    import hashlib
    import json
    import subprocess
    import tempfile
    fails = []

    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(detail)))
        if not cond:
            fails.append(name)

    def snap(*dirs):
        """{relative path: sha} of every file under the dirs (missing dir = empty)."""
        out = {}
        for top in dirs:
            for cur, _d, fs in os.walk(top):
                for f in fs:
                    p = os.path.join(cur, f)
                    with open(p, "rb") as fh:
                        out[p] = hashlib.sha256(fh.read()).hexdigest()
        return out

    def w(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def r(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def command_rm(path):
        os.unlink(path)

    saved = {k: os.environ.get(k) for k in ("SESSION_NOTES_CONFIG", "SESSION_NOTES_AGENT", "HOME")}
    with tempfile.TemporaryDirectory() as d:
        d = os.path.realpath(d)
        home = os.path.join(d, "home")
        os.makedirs(home)
        pilot, plain, iso = (os.path.join(d, n) for n in ("pilot", "plain", "iso"))
        for x in (pilot, plain, iso):
            os.makedirs(os.path.join(x, ".claude"))
        shared_root = os.path.join(d, "stores")
        cfgf = os.path.join(d, "c.toml")
        base_cfg = ('[paths]\nclaude_home = "%s/claude"\nstate_dir = "%s/state"\nglobal_store = "%s/gstore"\n'
                    'shared_stores_dir = "%s"\n[live]\npath = "%s/live.md"\n'
                    '[agent]\ncodex_home = "%s/codex"\n[budgets]\nresume_bytes = 300\n'
                    % (d, d, d, shared_root, d, d))
        manifest = os.path.join(d, "claude", "projects", notes_config.claude_project_dir(pilot), "memory", "reflect-scope.md")
        scopes = ('[[scopes]]\nname = "pilot"\nroot = "%s"\nshared_store = true\nmanifest = "%s"\n'
                  '[[scopes]]\nname = "plain"\nroot = "%s"\n' % (pilot, manifest, plain))
        w(cfgf, base_cfg + scopes)
        env = {k: v for k, v in os.environ.items() if not k.startswith("SESSION_NOTES_")}
        env.update(HOME=home, SESSION_NOTES_CONFIG=cfgf)
        os.environ["HOME"] = home
        os.environ["SESSION_NOTES_CONFIG"] = cfgf
        os.environ.pop("SESSION_NOTES_AGENT", None)

        def load(kind, path=cfgf):
            return notes_config.load(path, env={"SESSION_NOTES_AGENT": kind})

        def sub(args, stdin="", e=None, cwd=None):
            p = subprocess.run(args, input=stdin, capture_output=True, text=True, env=e or env, cwd=cwd or d)
            return p.returncode, p.stdout, p.stderr

        slug = notes_config.encode_project_dir(pilot)
        shared = os.path.join(shared_root, slug)

        # --- the resolver: one path for both agents; non-opted scopes keep today's stores
        cc, cx = load("claude"), load("codex")
        sc = {k: {s["name"]: s for s in c["scopes"]} for k, c in (("claude", cc), ("codex", cx))}
        check("opted-in scope: ONE store for both agents, under the shared root",
              sc["claude"]["pilot"]["store"] == sc["codex"]["pilot"]["store"] == shared)
        plain_slug = notes_config.encode_project_dir(plain)
        check("non-opted scope: today's per-harness stores, byte for byte the old formula",
              sc["claude"]["plain"]["store"] == os.path.join(d, "claude", "projects", notes_config.claude_project_dir(plain), "memory")
              and sc["codex"]["plain"]["store"] == os.path.join(d, "codex", "session-notes", "projects", plain_slug))
        check("store_for(shared, either agent) agrees with the resolved scope",
              notes_config.store_for(sc["claude"]["pilot"], "codex", cc) == shared
              and notes_config.store_for({"root": plain, "shared_store": False}, "claude", cc)
              == sc["claude"]["plain"]["store"])
        def scope_toml(extra_lines):
            return base_cfg + '[[scopes]]\nname = "x"\nroot = "%s"\n%s' % (iso, "".join(l + "\n" for l in extra_lines))
        own = 'live_file = "%s/x-live.md"' % d
        refusals = (
            ("live = none", ['shared_store = true', 'live = "none"'], "isolated scope"),
            ("store set", ['shared_store = true', 'store = "%s/s"' % d], "exclusive"),
            ("a string", ['shared_store = "yes"'], "must be true or false"),
            ("an int", ['shared_store = 1'], "must be true or false"))
        controls = (
            ("false with live = none", ['shared_store = false', 'live = "none"']),
            ("false with a store", ['shared_store = false', 'store = "%s/s"' % d]),
            ("true on a shared scope", ['shared_store = true']),
            ("true with live = own", ['shared_store = true', 'live = "own"', own]),
            ("false", ['shared_store = false']))
        for tag, lines, want in refusals:
            bad = os.path.join(d, "bad.toml")
            w(bad, scope_toml(lines))
            try:
                load("claude", bad)
                got = "loaded"
            except notes_config.ConfigError as exc:
                got = str(exc)
            check("config load refuses shared_store with %s (message: %s)" % (tag, want),
                  got != "loaded" and "shared_store" in got and want in got and "cannot parse" not in got, got)
        for tag, lines in controls:
            ok = os.path.join(d, "ok.toml")
            w(ok, scope_toml(lines))
            try:
                for kind in ("claude", "codex"):
                    load(kind, ok)
                got = "loaded"
            except notes_config.ConfigError as exc:
                got = str(exc)
            check("control loads in both modes: shared_store %s" % tag, got == "loaded", got)

        # --- writers and readers, both directions, through the real tools
        queue = os.path.join(d, "queue")
        penv = dict(env, CODEX_THREAD_ID="thr-1")
        codex_save_py = """import sys
sys.path.insert(0, %r)
import codex_save as c
c.queue_root = lambda: %r
sys.exit(c.main(sys.argv[1:]))""" % (BIN, queue)

        def cs(args, stdin=""):
            return sub([sys.executable, "-c", codex_save_py] + args, stdin, penv, cwd=pilot)

        plain_before = snap(os.path.join(d, "claude", "projects", notes_config.claude_project_dir(plain)), os.path.join(d, "codex", "session-notes", "projects", plain_slug))
        # Codex writes a fact; Claude's side (claude-mode store) reads it from the same files
        rc, out, err = cs(["stage", "--store", "project", "--file", "project_from_codex.md", "--base", "absent"],
                          "---\nname: from codex\ndescription: d\nmetadata:\n  type: project\n---\ncodex fact\n")
        check("codex_save stages into the shared store", rc == 0 and shared in out, (rc, out, err))
        cs(["stage", "--store", "project", "--index-line", "- [From Codex](project_from_codex.md) - learned in Codex"])
        rc, out, err = cs(["commit"])
        check("codex_save commit writes the shared store", rc == 0 and os.path.isfile(os.path.join(shared, "project_from_codex.md")), (rc, out, err))

        # commit locks the stores its ITEMS write, not the cwd: a held store lock stops a shared-store
        # commit run from a folder outside the scope (red if commit used try_acquire on the state lock alone)
        commit_py = codex_save_py.replace("sys.exit(c.main(sys.argv[1:]))", "sys.exit(c.commit(timeout=1))")
        rc, out, err = cs(["stage", "--store", "project", "--file", "project_locked.md", "--base", "absent"],
                          "---\nname: locked\ndescription: d\nmetadata:\n  type: project\n---\nlocked fact\n")
        cs(["stage", "--store", "project", "--index-line", "- [Locked](project_locked.md) - written under a lock"])
        store_lock = os.path.join(shared, ".reflect.lock")
        with open(store_lock, "w") as fh:
            json.dump({"id": "sid-other", "session": "other", "pid": os.getpid(), "pid_source": "claude"}, fh)
        rc, out, err = sub([sys.executable, "-c", commit_py], "", penv, cwd=d)
        check("a held store lock makes a shared-store commit refuse, even from a cwd outside the scope",
              rc == 2 and "still held" in err and not os.path.exists(os.path.join(shared, "project_locked.md")), (rc, out, err))
        check("the refused commit left no lock of its own behind",
              not [r_ for r_, _, fs in os.walk(d) for f_ in fs if f_ == "reflect.lock"]
              and json.load(open(store_lock))["id"] == "sid-other")
        os.unlink(store_lock)
        rc, out, err = sub([sys.executable, "-c", commit_py], "", penv, cwd=d)
        check("with the store lock free the same commit writes, and releases both locks",
              rc == 0 and os.path.isfile(os.path.join(shared, "project_locked.md")) and not os.path.exists(store_lock), (rc, out, err))
        # clean up so the later fixture counts see the store as before this test
        os.unlink(os.path.join(shared, "project_locked.md"))
        idx = os.path.join(shared, "MEMORY.md")
        w(idx, "".join(ln for ln in r(idx).splitlines(True) if "project_locked.md" not in ln))
        claude_store = sc["claude"]["pilot"]["store"]
        check("Claude's resolved store sees the Codex-written fact and index line",
              "codex fact" in r(os.path.join(claude_store, "project_from_codex.md"))
              and "learned in Codex" in r(os.path.join(claude_store, "MEMORY.md")))
        # Claude writes a fact (its writers: the Write tool and append_memory_index); Codex boot reads it
        import append_memory_index
        w(os.path.join(claude_store, "feedback_from_claude.md"), "---\nname: fc\ndescription: d\nmetadata:\n  type: feedback\n---\nclaude fact\n")
        append_memory_index.append_line(os.path.join(claude_store, "MEMORY.md"), "- [From Claude](feedback_from_claude.md) - learned in Claude")
        w(os.path.join(claude_store, "RESUME.md"), "# RESUME\n\n- claude was here\n")
        start = ("import sys\nsys.path.insert(0, %r)\nsys.path.insert(0, %r)\nimport codex_session_start as c\n"
                 "print(c.plan_context(sys.argv[1])[0])" % (os.path.join(os.path.dirname(BIN), "hooks"), BIN))
        rc, out, err = sub([sys.executable, "-c", start, pilot])
        check("Codex session start loads the Claude-written index line and RESUME",
              rc == 0 and "learned in Claude" in out and "claude was here" in out and "learned in Codex" in out, (rc, out[-300:], err))
        check("no per-harness store was created for the opted-in scope",
              not os.path.exists(os.path.join(d, "claude", "projects", notes_config.claude_project_dir(pilot)))
              and not os.path.exists(os.path.join(d, "codex", "session-notes", "projects", slug)))
        check("non-opted scope's stores are byte-identical after both writers ran",
              plain_before == snap(os.path.join(d, "claude", "projects", notes_config.claude_project_dir(plain)), os.path.join(d, "codex", "session-notes", "projects", plain_slug)))

        # --- harness label: present for both, marked in the index
        rc, _, err = cs(["stage", "--store", "project", "--file", "feedback_codex_quirk.md", "--base", "absent", "--harness", "codex"],
                        "---\nname: q\ndescription: d\nmetadata:\n  type: feedback\n---\ncodex-only quirk\n")
        cs(["stage", "--store", "project", "--index-line", "- [Quirk](feedback_codex_quirk.md) - a Codex tool gotcha", "--harness", "codex"])
        rc2, out2, _ = cs(["commit"])
        labeled = r(os.path.join(shared, "feedback_codex_quirk.md"))
        check("labeled file carries `harness: codex` in its frontmatter",
              rc == 0 and rc2 == 0 and harness_of(labeled) == "codex" and labeled.startswith("---\nname: q"), (rc, err, labeled))
        idx = r(os.path.join(shared, "MEMORY.md"))
        check("the index marks the harness-specific line", "- [Quirk](feedback_codex_quirk.md) - [codex] a Codex tool gotcha" in idx, idx)
        rc, out, err = sub([sys.executable, "-c", start, pilot])
        check("Codex boot shows the labeled line; Claude's resolved store has the same file",
              "[codex] a Codex tool gotcha" in out and os.path.isfile(os.path.join(claude_store, "feedback_codex_quirk.md")))
        check("--harness without a file/index line is refused",
              cs(["stage", "--store", "project", "--resume", "--harness", "codex"], "x")[0] == 2)

        # --- size guard: both writers, on the shared RESUME
        rc, base, _ = cs(["hash", "--store", "project"])
        rc, out, err = cs(["stage", "--store", "project", "--resume", "--base", base.strip()], "r" * 400)
        check("codex_save refuses an over-budget RESUME at stage time (300 budget)",
              rc == 2 and "RESUME-archive.md" in err, (rc, err))
        rc, out, err = cs(["stage", "--store", "project", "--resume", "--base", base.strip()], "# RESUME\n\n- short\n")
        rc2, out2, err2 = cs(["commit"])
        check("a write under budget passes and replaces RESUME", rc == 0 and rc2 == 0 and "- short" in r(os.path.join(shared, "RESUME.md")), (rc, err, rc2, out2))
        hook = [sys.executable, os.path.join(os.path.dirname(BIN), "hooks", "resume_size_guard.py")]
        rc, out, err = sub(hook, json.dumps({"tool_name": "Write", "tool_input": {
            "file_path": os.path.join(shared, "RESUME.md"), "content": "r" * 400}}))
        check("the Claude hook refuses the same write on the shared RESUME", rc == 2 and "RESUME-archive.md" in err, (rc, err))
        # a staged item that went stale between stage and commit is judged again at commit
        w(os.path.join(queue, "thr-1", "000-over.json"), json.dumps(
            {"store": shared, "kind": "resume", "base": hashlib.sha256(open(os.path.join(shared, "RESUME.md"), "rb").read()).hexdigest(),
             "content": "r" * 400, "ts": 0}))
        rc, out, err = cs(["commit"])
        check("commit judges the budget again (FAILED, file unchanged)", rc == 1 and "FAILED resume" in out and "- short" in r(os.path.join(shared, "RESUME.md")), (rc, out))
        w(os.path.join(queue, "thr-1", "000-bad.json"), json.dumps({"store": os.path.join(d, "elsewhere"), "kind": "file", "name": "a.md", "content": "x", "ts": 0}))
        rc, out, err = cs(["commit"])
        check("a staged store outside both roots is still refused", rc == 1 and "outside" in out and not os.path.exists(os.path.join(d, "elsewhere")), (rc, out))

        # --- boot totals include the shared files (Claude boot_budget + Codex boot report)
        w(os.path.join(pilot, "CLAUDE.md"), "# pilot\n@%s\n" % os.path.join(shared, "RESUME.md"))
        w(os.path.join(home, ".claude", "settings.json"), "{}")
        bb = [sys.executable, os.path.join(BIN, "boot_budget.py")]
        benv = dict(env, CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
        w(os.path.join(d, "claude", "settings.json"), "{}")
        rc, out, err = sub(bb + ["check"], e=benv)
        check("claude check: a shared scope without autoMemoryDirectory is a loud finding",
              rc == 1 and "SHARED STORE pilot" in out and "autoMemoryDirectory" in out and "settings-line --scope pilot" in out, (rc, out))
        rc, line, err = sub([sys.executable, os.path.join(BIN, "shared_store.py"), "settings-line", "--scope", "pilot"])
        check("settings-line prints the autoMemoryDirectory line for settings.local.json",
              rc == 0 and '"autoMemoryDirectory": "%s"' % shared in line and "settings.local.json" in line, (rc, line, err))
        rc, out, err = sub([sys.executable, os.path.join(BIN, "shared_store.py"), "settings-line", "--scope", "plain"])
        check("settings-line refuses a scope that is not opted in", rc == 2, (rc, out, err))
        w(os.path.join(pilot, ".claude", "settings.local.json"), json.dumps({"autoMemoryDirectory": shared}))
        rc, out, err = sub(bb + ["check"], e=benv)
        check("claude check is silent once the setting points at the shared store", rc == 0 and out == "", (rc, out))
        # B2: the CLAUDE.md import still pointing at the old store, or at no RESUME at all
        old_resume = os.path.join(d, "claude", "projects", notes_config.claude_project_dir(pilot), "memory", "RESUME.md")
        w(old_resume, "# RESUME\n\n- stale\n")
        w(os.path.join(pilot, "CLAUDE.md"), "# pilot\n@%s\n" % old_resume)
        rc, out, err = sub(bb + ["check"], e=benv)
        check("claude check flags a boot set that imports the OLD RESUME and lacks the shared one",
              rc == 1 and "still imports" in out and old_resume in out and "does not import" in out
              and os.path.join(shared, "RESUME.md") in out, (rc, out))
        w(os.path.join(pilot, "CLAUDE.md"), "# pilot\n")
        rc, out, err = sub(bb + ["check"], e=benv)
        check("claude check flags a boot set with no RESUME import at all", rc == 1 and "does not import" in out, (rc, out))
        w(os.path.join(pilot, "CLAUDE.md"), "# pilot\n@%s\n" % os.path.join(shared, "RESUME.md"))
        command_rm(old_resume)
        rc, out, err = sub(bb + ["check"], e=benv)
        check("claude check is silent again with the shared import", rc == 0 and out == "", (rc, out))
        rc, line, err = sub([sys.executable, os.path.join(BIN, "shared_store.py"), "settings-line", "--scope", "pilot"])
        check("settings-line also prints the CLAUDE.md import and says to replace the old one",
              "REPLACE the old import" in line and "@%s/RESUME.md" % shared in line and old_resume in line, line)
        rc, out, err = sub(bb + ["report"], e=benv)
        mem_chars = len(r(os.path.join(shared, "MEMORY.md")))
        check("claude report counts the shared MEMORY.md (native) and RESUME.md (import) in the scope total",
              rc == 0 and os.path.join(shared, "RESUME.md") in out.replace("~", home) + out and "loaded natively" in out
              and os.path.join(shared, "MEMORY.md") in out and ("%s" % format(mem_chars, ",")) in out, (rc, out))
        rc, out, err = sub(bb + ["--agent", "codex", "report"], e=benv)
        check("codex report lists the shared RESUME.md and MEMORY.md in its boot set",
              rc == 0 and shared in out.replace("~", home) and "MEMORY.md" in out and "RESUME.md" in out, (rc, out))

        canary = [sys.executable, os.path.join(BIN, "memory_hygiene_canary.py"), "--report"]
        rc, out, err = sub(canary, e=benv)
        check("the memory canary reads the shared store and does not flag the harness label",
              "3 memory files on disk, 3 distinct index entries" in out and "No findings for this s" in out
              and "feedback_codex_quirk.md" not in out and "harness" not in out, (rc, out))

        # --- migration
        old_c = sc["claude"]["pilot"]
        legacy = legacy_stores(cc, old_c)
        check("legacy stores come from the same resolver as the plain scope's",
              legacy["claude"] == os.path.join(d, "claude", "projects", notes_config.claude_project_dir(pilot), "memory")
              and legacy["codex"] == os.path.join(d, "codex", "session-notes", "projects", slug))
        shutil.rmtree(shared)
        cdir, xdir = legacy["claude"], legacy["codex"]
        w(os.path.join(cdir, "MEMORY.md"), "# Memory Index\n\n- [A](a.md) - claude a\n- [Both](both.md) - same\n- [Dup](dup.md) - d\n- [Dup](dup.md) - d\n")
        w(os.path.join(xdir, "MEMORY.md"), "# Memory Index\n\n- [X](x.md) - codex x\n- [Both](both.md) - same\n- [Dup](dup.md) - d\n")
        w(os.path.join(cdir, "RESUME.md"), "# RESUME\n\n- c1\n- c2 " + "p" * 350 + "\n")
        w(manifest, "# scope manifest\nroutes things\n")
        w(os.path.join(xdir, "RESUME.md"), "# RESUME\n\n- c1\n- x1\n")
        for n, t in (("a.md", "---\nname: a\ndescription: d\n---\nA\n"), ("both.md", "---\nname: b\ndescription: d\n---\nsame\n"),
                     ("dup.md", "claude dup\n")):
            w(os.path.join(cdir, n), t)
        w(os.path.join(xdir, "both.md"), "---\nname: b\ndescription: d\n---\nsame\n")
        w(os.path.join(xdir, "x.md"), "---\nname: x\ndescription: d\n---\nX\n")
        w(os.path.join(xdir, "dup.md"), "codex dup\n")
        w(os.path.join(cdir, "idx_em.md"), "---\nname: em\ndescription: d\n---\nem\n")
        w(os.path.join(xdir, "idx_em.md"), "---\nname: em\ndescription: d\n---\nCODEX em\n")
        em = chr(0x2014)
        with open(os.path.join(cdir, "MEMORY.md"), "a") as fh:
            fh.write("- [Em](idx_em.md) %s e\n" % em)
        before_old = snap(cdir, xdir)
        before_all = snap(d)
        sstore = [sys.executable, os.path.join(BIN, "shared_store.py")]
        rc, out, err = sub(sstore + ["plan", "--scope", "pilot"])
        check("plan prints each source with its file count, warns on an over-budget merged RESUME, writes nothing",
              rc == 0 and "source claude: %s (" % cdir in out and "source codex: %s (" % xdir in out
              and "WARN merged RESUME.md is over its budget" in out and "reflect-scope.md" not in out and "merge  MEMORY.md" in out and "dup.codex.md" in out and "same   both.md" in out
              and "plan only" in out and snap(d) == before_all and not os.path.exists(shared), (rc, out, err))
        rc, out, err = sub(sstore + ["migrate", "--scope", "plain"])
        check("migrate refuses a scope that is not opted in", rc == 2 and "not opted in" in err and snap(d) == before_all, (rc, err))
        real_build = build
        # B3: a labeled (conflict) file's CONTENT is compared, not just its line count and label
        def swap_labeled(cfg, scope, labels=None, over=None):
            outs, rep, pr = real_build(cfg, scope, labels, over)
            outs["dup.codex.md"] = with_harness(r(os.path.join(cdir, "dup.md")), "codex")  # claude text, codex label
            return outs, rep, pr
        build = swap_labeled
        try:
            rc = main(["migrate", "--scope", "pilot"])
        finally:
            build = real_build
        check("migrate fails RED when a labeled file's text was replaced by another source's (same label)",
              rc == 1 and not os.path.exists(shared))

        def same_lines(cfg, scope, labels=None, over=None):
            outs, rep, pr = real_build(cfg, scope, labels, over)
            outs["dup.codex.md"] = outs["dup.codex.md"].replace("codex dup", "codex DUP")
            return outs, rep, pr
        build = same_lines
        try:
            rc = main(["migrate", "--scope", "pilot"])
        finally:
            build = real_build
        check("migrate fails RED when a labeled body is altered at the same line count", rc == 1 and not os.path.exists(shared))
        # RED: an entry is dropped between the merge and the write

        def dropping(cfg, scope, labels=None, over=None):
            outs, rep, pr = real_build(cfg, scope, labels, over)
            outs["MEMORY.md"] = outs["MEMORY.md"].replace("- [A](a.md) - claude a\n", "")
            return outs, rep, pr
        build = dropping
        try:
            os.environ["SESSION_NOTES_CONFIG"] = cfgf
            rc = main(["migrate", "--scope", "pilot"])
        finally:
            build = real_build
        check("migrate fails RED when an index entry is dropped, and moves nothing into place",
              rc == 1 and not os.path.exists(shared) and snap(cdir, xdir) == before_old)

        def dropping_file(cfg, scope, labels=None, over=None):
            outs, rep, pr = real_build(cfg, scope, labels, over)
            outs.pop("x.md")
            return outs, rep, pr
        build = dropping_file
        try:
            rc = main(["migrate", "--scope", "pilot"])
        finally:
            build = real_build
        check("migrate fails RED when a memory file is dropped", rc == 1 and not os.path.exists(shared))

        # verify() must not trust the merge's own selection: break _codex_extras so it drops the
        # Codex-only lines of RESUME.md and MEMORY.md (the merge writes without them) and the
        # independent expectation must still catch it.
        global _codex_extras
        real_extras = _codex_extras

        def lossy_extras(c_lines, x_lines, keep_sections):
            return [ln for ln in real_extras(c_lines, x_lines, keep_sections) if "x1" not in ln and "[X]" not in ln]
        _codex_extras = lossy_extras
        try:
            rc = main(["migrate", "--scope", "pilot"])
        finally:
            _codex_extras = real_extras
        check("migrate fails RED when the merge drops a Codex-only line (verify is independent of _codex_extras)",
              rc == 1 and not os.path.exists(shared))

        # a lock file in a not-yet-migrated store: a held lock is named as the reason; the
        # permanent .breaking mutex is not content and does not block the migration
        os.makedirs(shared)
        w(os.path.join(shared, ".reflect.lock"), "{}")
        rc, out, err = sub(sstore + ["migrate", "--scope", "pilot"])
        check("migrate refuses with the lock as the reason, not 'different content'",
              rc == 2 and "reflect lock" in err and "different content" not in err, (rc, err))
        os.unlink(os.path.join(shared, ".reflect.lock"))
        w(os.path.join(shared, ".reflect.lock.breaking"), "")
        rc, out, err = sub(sstore + ["migrate", "--scope", "pilot"])
        check("migrate succeeds on the real merge and says every entry landed once",
              rc == 0 and "landed exactly once" in out, (rc, out, err))
        check("old stores untouched (byte-identical)", snap(cdir, xdir) == before_old)
        mem = r(os.path.join(shared, "MEMORY.md"))
        check("MEMORY merged: claude's duplicate lines kept (counted, not collapsed), codex-only line appended",
              mem.count("- [Dup](dup.md) - [claude] d") == 2 and mem.count("- [Dup](dup.codex.md)") == 1
              and mem.index("claude a") < mem.index("- [X](x.md) - codex x"), mem)
        check("both-store identical file lands once, codex-only file lands",
              r(os.path.join(shared, "both.md")).count("same") == 1 and os.path.isfile(os.path.join(shared, "x.md")))
        check("conflicting file: both versions kept, each labeled for its harness",
              harness_of(r(os.path.join(shared, "dup.md"))) == "claude" and harness_of(r(os.path.join(shared, "dup.codex.md"))) == "codex"
              and "claude dup" in r(os.path.join(shared, "dup.md")) and "codex dup" in r(os.path.join(shared, "dup.codex.md")))
        check("the conflicting codex index line points at the renamed file and is marked",
              "- [Dup](dup.codex.md) - [codex] d" in mem and "- [Dup](dup.md) - [claude] d" in mem, mem)
        check("the scope manifest is not copied as a memory file; the pointer file says it stays",
              not os.path.exists(os.path.join(shared, "reflect-scope.md")) and os.path.isfile(manifest)
              and "manifest" in r(os.path.join(shared, "MIGRATED-FROM.txt"))
              and "do not delete it" in r(os.path.join(shared, "MIGRATED-FROM.txt")))
        check("an index line with an em-dash separator is labeled too (same separators as memory_index_lint)",
              "- [Em](idx_em.md) %s [claude] e" % em in mem and os.path.isfile(os.path.join(shared, "idx_em.codex.md"))
              and label_index_line("- [T](f.md) %s hook" % em, "codex") == "- [T](f.md) %s [codex] hook" % em, mem)
        check("migrate printed the same over-budget WARN plan does and the per-source counts",
              "WARN merged RESUME.md is over its budget" in out and "source claude:" in out, out)
        res = r(os.path.join(shared, "RESUME.md"))
        check("RESUME merged by entry: c1 once, c2 kept, x1 appended after the marker",
              res.count("- c1") == 1 and "- c2" in res and res.index(MARKER) < res.index("- x1"), res)
        check("verify() is green on the migrated store and the pointer file names the old stores",
              verify(cc, old_c, shared) == [] and "claude:" in r(os.path.join(shared, "MIGRATED-FROM.txt")))
        os.unlink(os.path.join(shared, "a.md"))
        check("verify() goes red when a file is later missing", any("a.md" in b for b in verify(cc, old_c, shared)))
        rc, out, err = sub(sstore + ["migrate", "--scope", "pilot"])
        check("migrate over a store that now differs refuses to overwrite", rc == 2 and "different content" in err, (rc, err))
        w(os.path.join(xdir, "sub", "n.md"), "x")
        rc, out, err = sub(sstore + ["plan", "--scope", "pilot"])
        check("a subfolder in an old store is a PROBLEM (RED), never silently skipped", rc == 1 and "NOT MIGRATED" in out, (rc, out))

        # --- B4: a scope that had a custom `store` (opting in forbids the key), and bad sources
        cust, custore, empty = (os.path.join(d, n) for n in ("cust", "customstore", "emptyx"))
        os.makedirs(cust)
        os.makedirs(empty)
        w(os.path.join(custore, "MEMORY.md"), "# Memory Index\n\n- [C](c.md) - custom\n")
        w(os.path.join(custore, "c.md"), "---\nname: c\ndescription: d\n---\nC\n")
        cfg2 = os.path.join(d, "c2.toml")
        w(cfg2, base_cfg + '[[scopes]]\nname = "cust"\nroot = "%s"\nshared_store = true\n' % cust)
        env2 = dict(env, SESSION_NOTES_CONFIG=cfg2)
        rc, out, err = sub(sstore + ["plan", "--scope", "cust"], e=env2)
        check("without the override the derived (empty) stores are RED, naming the missing source",
              rc == 1 and "does not exist" in out and "--claude-store" in out and "0 files" in out, (rc, out))
        rc, out, err = sub(sstore + ["plan", "--scope", "cust", "--claude-store", custore], e=env2)
        check("a missing Codex store is RED even when Claude's is found",
              rc == 1 and "source claude: %s (2 files)" % custore in out and "codex store" in out and "does not exist" in out, (rc, out))
        rc, out, err = sub(sstore + ["plan", "--scope", "cust", "--claude-store", custore, "--codex-store", empty], e=env2)
        check("with both sources named, plan is green and prints each store with its file count",
              rc == 0 and "source claude: %s (2 files)" % custore in out and "source codex: %s (0 files)" % empty in out, (rc, out))
        rc, out, err = sub(sstore + ["migrate", "--scope", "cust", "--claude-store", empty, "--codex-store", empty], e=env2)
        check("a migration of 0 files is RED and writes nothing",
              rc == 1 and "0 files" in err and not os.path.exists(os.path.join(shared_root, notes_config.encode_project_dir(cust))), (rc, err))
        rc, out, err = sub(sstore + ["migrate", "--scope", "cust", "--claude-store", custore, "--codex-store", empty], e=env2)
        check("migrate from the custom store lands its files",
              rc == 0 and os.path.isfile(os.path.join(shared_root, notes_config.encode_project_dir(cust), "c.md")), (rc, out, err))

    # RESUME merge keeps the Codex `##` sections (headings and blank-line separation), also
    # when Claude has the same heading; the plain line files stay flat.
    rel = {"claude": {}, "codex": {}}
    c_res = "# RESUME\n\n## Open\n\n- c1\n\n## Done\n\n- c2\n"
    x_res = "# RESUME\n\n## Open\n\n- x1\n- c1\n\n## Notes\n\n- x2\n\n## Same\n\n- c2\n"
    tail = _merge_lines("RESUME.md", c_res, x_res, rel).split(MARKER, 1)[1]
    check("RESUME merge keeps the Codex section headings, in order, with blank separators",
          "\n## Open\n- x1\n\n## Notes\n- x2\n" in tail
          and tail.index("## Open") < tail.index("- x1") < tail.index("## Notes") < tail.index("- x2"), tail)
    check("RESUME merge drops a Codex section whose lines are all already in Claude's text",
          "## Same" not in tail and "- c1" not in tail and "- c2" not in tail, tail)
    check("a plain line file (MEMORY.md) is still merged flat",
          _merge_lines("MEMORY.md", "- a\n", "## h\n- b\n", rel).split("\n")[-3:] == ["## h", "- b", ""],
          _merge_lines("MEMORY.md", "- a\n", "## h\n- b\n", rel))
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    sys.exit(main())
