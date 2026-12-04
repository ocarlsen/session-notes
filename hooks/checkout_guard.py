#!/usr/bin/env python3
"""checkout_guard.py -- PreToolUse guard for Claude Code and Codex: keep work out of the
main checkout and keep a dirty tree from being wiped.

Reads one hook payload (JSON: tool_name, tool_input, cwd) on stdin. To refuse it prints one
paragraph to stderr and exits 2 (the PreToolUse blocking convention), nothing on stdout. To
allow it exits 0 silently.

ARM A, edits. Edit, Write, MultiEdit, NotebookEdit and Codex apply_patch, and shell writes
(Bash and the Codex shell tools: a redirect `>`/`>>`, tee, sed/perl -i, cp/install/ln
destination, mv, rm, truncate, unlink, dd of=, also inside `bash -c` and after `cd`), are
refused when the target is a TRACKED file of a repo whose MAIN checkout is on the default branch. The fix is
to work in a worktree (`wt new <name>`). Never refused: a new untracked file, a file in a
linked worktree (whatever its branch), a main checkout on a non-default branch or a detached
HEAD, anything outside a git repo. Known limit: a program that writes on its own (a script such
as `python3 bin/tool.py`) is not seen: only the listed commands, invoked directly or through
bash -c/eval/the listed wrappers, are judged (not xargs, gsed, ruby -i, curl, rsync, patch).
Also not seen: brace expansion (`mv README.md{,.bak}`), BSD `sed -I`, `awk -i inplace`, and a
`cd` that never runs (`false && cd x`).
`rm -rf <clone>` / `mv <clone> <clone>2` (a checkout's top-level directory) pass.

ARM B, shell commands (Bash, and the Codex shell tools). Refused:
  * any raw `gh pr merge` invocation (not `--help`); `wt merge` is the gated way. Only an
    invocation counts: `echo "gh pr merge"` and a commit message that names it do not.
  * on a tree with uncommitted changes: `git checkout -f`, `git checkout -- <paths>`,
    `git checkout .`, `git restore` (except a plain `--staged`), `git reset --hard`, and
    `git clean` with force and -d (the tree counts untracked files for clean). On a clean
    tree they pass. A recursive `rm` of a tracked file whose work-tree change is not in the index
    is refused the same way. During a merge, rebase or cherry-pick the refusal does not offer a
    WIP commit, and `git checkout --theirs|--ours .` passes when every path whose work tree
    differs from the index is unmerged.

Redirections are stripped before any argument is read. Path-form checkout/restore ask `git
status` over the operands once (git matches globs, directories and `.`); a git error counts as
dirty, never clean.

CONFIG PROTECTION: the config file itself (symlink and target alike) cannot be edited or written
by the agent, in either arm, even when its parse is broken and whatever the exemptions say.

MERGE-CONSENT PROTECTION: the grant directory of hooks/merge_consent.py (a fixed path under the
passwd home) is protected like the config, with `$VAR` expanded in operands, and a mv, cp, ln or
rm whose computed target (or source) is that directory or one above it counts too. A shell command that runs or imports
hooks/merge_consent.py, and `gh api` straight at a PR merge (PUT pulls/N/merge, a mergePullRequest
mutation), are refused like a raw `gh pr merge`. This is a command parser, not a sandbox: a
deliberate forgery through an interpreter is not stopped (docs/tools.md).

EXEMPTIONS come from the config only ([checkout_guard] exempt_repos / exempt_paths, plus every
scope's memory store for edits). There is NO environment variable, flag or command-line comment
that turns the guard off; the hook reads no environment variable except HOME and
SESSION_NOTES_CONFIG (through notes_config).

FAILS OPEN: an unparseable payload, a git failure or a broken config exits 0 with one stderr
line `checkout_guard: <error>`. A config that fails to parse says so by file name.

    python3 checkout_guard.py --selftest
"""
import fnmatch
import io
import glob
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import unicodedata

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
BIN = os.path.join(ROOT, "bin")
sys.path.insert(0, BIN)
try:
    import notes_config  # noqa: E402
except Exception as _exc:  # fail open, reported by main()
    notes_config = None
    _IMPORT_ERROR = str(_exc)
sys.path.insert(0, os.path.join(ROOT, "hooks"))
try:
    import merge_consent  # noqa: E402  (the grant path has one definition)
except Exception as _exc:
    merge_consent = None
    _CONSENT_IMPORT_ERROR = str(_exc)

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
PATCH_TOOLS = ("apply_patch",)
# Recorded from Codex 0.171 (tests/fixtures/codex_pretooluse_*.json): its shell tool is named
# "Bash" with tool_input {"command": "<string>"}, and apply_patch carries the whole patch text in
# tool_input {"command": "*** Begin Patch\n..."}. The other names are older/other Codex builds.
SHELL_TOOLS = ("shell", "exec_command", "local_shell", "container.exec", "Bash")

SHELLS = ("sh", "bash", "zsh", "dash", "ksh")
# wrapper -> the flags that take a separate value
WRAPPERS = {"command": (), "env": ("-u", "-C", "-S"), "time": ("-f", "-o", "--format", "--output"), "nohup": (), "exec": ("-a",),
            "sudo": ("-u", "-g", "-h", "-p", "-U", "-C", "-D", "-R", "-T"),
            "builtin": (), "noglob": (), "nice": ("-n",),
            "timeout": ("-s", "-k", "--signal", "--kill-after")}
# wrappers that take this many positional operands before the command (`timeout 5 cmd`)
WRAPPER_POSITIONAL = {"timeout": 1}
# shell keywords that can sit in front of a command
KEYWORDS = ("if", "then", "else", "elif", "do", "while", "until", "!", "{", "(")
# Codex trims every line of a patch before reading it (`line.trim()` in its parser), so a marker
# may be indented: `[^\S\n]*` is whitespace that is not a newline.
_PATCH_RE = re.compile(r"^[^\S\n]*\*\*\* (?:Update File|Add File|Delete File|Move to): (.+?)\s*$", re.M)
APPLY_PATCH_NAMES = ("apply_patch", "applypatch")
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC_RE = re.compile(r"(?<!<)<<(-?)[ \t]*(?:'([^']+)'|\"([^\"]+)\"|\\?([A-Za-z_.][A-Za-z0-9_.-]*))")
_MERGE_FALLBACK_RE = re.compile(
    r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:(?:command|env|sudo|time|nohup|exec)\s+)*"
    r"(?:\S*/)?gh\s+(?:(?:-R|--repo)\s+\S+\s+)*pr\s+merge\b")


class Fail(Exception):
    pass


# ------------------------------------------------------------------ git helpers
def _git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-C", cwd] + list(args), capture_output=True, text=True,
                          errors="surrogateescape", timeout=8, env=env)


def _nearest_dir(p):
    d = p
    while d and not os.path.isdir(d):
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return d or "/"


# Repo facts are resolved once per directory per hook call (one process = one call), so a glob
# with hundreds of matches costs a handful of git calls, not five per match.
_INFO_CACHE = {}
_FACT_CACHE = {}


def repo_info(path):
    """(toplevel, common git dir), both real paths, for the repo holding `path`; None if none.
    A directory with no `.git` entry of its own inherits its parent's answer, so any number of
    sibling directories cost one `git rev-parse`, not one each."""
    cur = os.path.realpath(_nearest_dir(path))  # through a symlink into a repo
    chain = []
    while True:
        if cur in _INFO_CACHE:
            info = _INFO_CACHE[cur]
            break
        if os.path.lexists(os.path.join(cur, ".git")):
            info = _rev_parse(cur)
            _INFO_CACHE[cur] = info
            break
        chain.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            info = None
            break
        cur = parent
    for c in chain:
        _INFO_CACHE[c] = info
    return info


def _rev_parse(d):
    r = _git(d, "rev-parse", "--show-toplevel", "--git-common-dir")
    lines = r.stdout.splitlines() if r.returncode == 0 else []
    if len(lines) < 2:
        return None
    common = lines[1]
    if not os.path.isabs(common):
        common = os.path.join(d, common)
    return os.path.realpath(lines[0]), os.path.realpath(common)


def guarded_branch(top, common):
    """The default branch `top` is on when edits there must go in a worktree (a main checkout
    with an origin, on its default branch), else None. Memoized per checkout."""
    key = (top, common)
    if key not in _FACT_CACHE:
        branch = None
        if is_main_checkout(top, common) and has_origin(top):
            b = current_branch(top)
            if b and on_default_branch(top, b):
                branch = b
        _FACT_CACHE[key] = branch
    return _FACT_CACHE[key]


def is_main_checkout(top, common):
    return os.path.basename(common) == ".git" and os.path.dirname(common) == top


def current_branch(top):
    r = _git(top, "symbolic-ref", "--short", "-q", "HEAD")
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def on_default_branch(top, branch):
    """origin/HEAD's branch if set (the wt.default_branch rule), else main; master also
    counts when origin/HEAD is unset and the checkout is on master."""
    r = _git(top, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    name = r.stdout.strip()
    if r.returncode == 0 and name.startswith("origin/"):
        return branch == name[len("origin/"):]
    return branch in ("main", "master")


def has_origin(top):
    return _git(top, "config", "--get", "remote.origin.url").returncode == 0


def is_tracked(top, real):
    return _git(top, "--literal-pathspecs", "ls-files", "--error-unmatch", "--",
                real).returncode == 0


_PATHSPEC_MAX = 50  # above this many candidates one whole-repo listing beats a long pathspec


def _git_bool(conf, key):
    """A git config boolean as git reads it: True for true/yes/on and any nonzero integer, and
    for a key written with no value; False for false/no/off/0 and the empty string; None when
    the key is unset."""
    if key not in conf:
        return None
    v = conf[key]
    if v is None or v in ("true", "yes", "on"):
        return True
    if v.lstrip("+-").isdigit():
        return int(v) != 0
    return False


def _name_folding(top):
    """The function that makes an on-disk name comparable with an index name: lower-cased when
    core.ignorecase, NFC when core.precomposeunicode (or on macOS, where git stores names
    precomposed whatever spelling the file system returns), else None. Memoized per repo."""
    key = ("fold", top)
    if key not in _FACT_CACHE:
        r = _git(top, "config", "--get-regexp", r"^core\.(ignorecase|precomposeunicode)$")
        conf = {}
        for ln in r.stdout.splitlines():
            k, sep, v = ln.partition(" ")
            conf[k.lower()] = v.strip().lower() if sep else None  # a key with no value is true
        ic = _git_bool(conf, "core.ignorecase") is True
        pu = _git_bool(conf, "core.precomposeunicode")
        uni = pu is True or (sys.platform == "darwin" and pu is not False)
        if ic or uni:
            def fold(x, ic=ic, uni=uni):
                if uni:
                    x = unicodedata.normalize("NFC", x)
                return x.lower() if ic else x
            _FACT_CACHE[key] = fold
        else:
            _FACT_CACHE[key] = None
    return _FACT_CACHE[key]


def tracked_paths(top, reals):
    """The subset of `reals` (real paths under `top`) that is tracked: a tracked file, or a
    directory holding one. ONE `git ls-files` call for all of them (a pathspec list for a few,
    the whole listing for many, and always the whole listing when names must be case- or
    Unicode-folded, since a literal pathspec would not match them); a git error falls back to
    one call per path. Both sides are folded the same way before they are compared."""
    rels = {r: os.path.relpath(r, top) for r in reals}
    fold = _name_folding(top)
    args = ["--literal-pathspecs", "ls-files", "-z"]
    if len(rels) <= _PATHSPEC_MAX and fold is None:
        args += ["--"] + list(dict.fromkeys(rels.values()))
    r = _git(top, *args)
    if r.returncode != 0:
        return {x for x in reals if is_tracked(top, x)}
    norm = fold or (lambda x: x)
    files = {norm(f) for f in r.stdout.split("\0") if f}
    dirs = set()
    for f in files:
        while "/" in f:
            f = f.rsplit("/", 1)[0]
            if f in dirs:
                break
            dirs.add(f)
    return {x for x, rel in rels.items()
            if norm(rel) in files or norm(rel) in dirs or (rel == "." and files)}


def tree_dirty(tree, untracked):
    """True when the repo at `tree` has uncommitted changes. FAIL SAFE: a `git status` that
    errors or times out inside a repo counts as dirty, never clean. Not a repo = False
    (nothing to lose)."""
    d = _nearest_dir(tree)
    if repo_info(d) is None:
        return False
    try:
        r = _git(d, "status", "--porcelain", "--untracked-files=" + ("normal" if untracked else "no"))
    except subprocess.TimeoutExpired:
        return True
    return r.returncode != 0 or bool(r.stdout.strip())


# porcelain XY codes of an unmerged (conflicted) path
UNMERGED = ("DD", "AU", "UD", "UA", "DU", "AA", "UU")


def paths_would_lose(tree, operands, conflict, index_sourced=False, strict=False):
    """The ONE predicate for path-form checkout/restore: run `git status` once over the
    operands (git does the glob, directory and `.` matching) and refuse unless it is safe.
    `index_sourced` is a form that copies from the INDEX (`git checkout -- p`, `git restore p`,
    and every --ours/--theirs/--merge form): it can only lose a change that is in the work tree
    and not in the index, so a staged-only line (`M `) and a work-tree deletion (` D`) lose
    nothing. Any other form (a commit source, `restore --staged --worktree`) rewrites the index
    too, so every line counts.
    `strict` (-m, --merge, --conflict=<style>: they recreate the conflict for every matching path,
    even a resolved and staged one) keeps the older rule: safe only if every line is unmerged.
    Plain: safe only if git succeeded and printed no losing line. Conflict resolution (--ours,
    --theirs, --merge): safe only if git succeeded, printed at least one unmerged line, and every
    other line loses nothing. A git error or timeout is never safe. Not a repo = safe (git
    itself will fail)."""
    d = _nearest_dir(tree)
    if repo_info(d) is None:
        return False
    try:
        r = _git(d, "status", "--porcelain", "--untracked-files=no", "--", *operands)
    except subprocess.TimeoutExpired:
        return True
    if r.returncode != 0:
        return True
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    quiet = (" ", "D") if (index_sourced or conflict) else ()
    if strict:  # -m/--merge/--conflict: every matching line must be unmerged
        return not (lines and all(ln[:2] in UNMERGED for ln in lines))

    def loses(ln):
        if conflict and ln[:2] in UNMERGED:
            return False  # the conflicted path is what a --ours/--theirs resolution rewrites
        return ln[1:2] not in quiet
    if conflict:
        return not (any(ln[:2] in UNMERGED for ln in lines)
                    and not any(loses(ln) for ln in lines))
    return any(loses(ln) for ln in lines)


def wt_command():
    if shutil.which("wt"):
        return "wt"
    return "python3 " + os.path.join(BIN, "wt.py")


# ------------------------------------------------------------------ exemptions
def repo_exempt(cfg, top):
    return any(notes_config._under(top, r) for r in cfg["checkout_guard"]["exempt_repos"])


def path_exempt(cfg, real):
    stores = [s["store"] for s in cfg["scopes"]]
    if cfg["paths"].get("global_store"):
        stores.append(cfg["paths"]["global_store"])
    if any(notes_config._under(real, s) for s in stores if s):
        return True
    return any(fnmatch.fnmatch(real, g) for g in cfg["checkout_guard"]["exempt_paths"])


# ------------------------------------------------------------------ Arm A
def patch_paths(text):
    return _PATCH_RE.findall(text or "")


def check_edit_at(paths, cwd, cfg, root_ok=None):
    """(refusal, index of the refused path in `paths`) or (None, None). Repo facts are memoized
    and tracked-ness is decided with one `git ls-files` per repo. A path that IS a checkout's
    top-level directory passes only where `root_ok[i]` (an `rm` operand, an `mv` source):
    `rm -rf <clone>`, `mv <clone> <clone>2`. As any other write target it is judged as before,
    and the files inside are always judged when named or globbed."""
    groups = {}
    for i, p in enumerate(paths):
        ap = p if os.path.isabs(p) else os.path.join(cwd, p)
        real = os.path.realpath(ap)
        info = repo_info(real if os.path.isdir(real) else os.path.dirname(real))
        if not info:
            continue
        top, common = info
        if repo_exempt(cfg, top) or path_exempt(cfg, real):
            continue
        if guarded_branch(top, common) is None:
            continue
        if real == top and root_ok and root_ok[i]:
            continue
        groups.setdefault((top, common), []).append((i, real))
    best = None
    for (top, common), items in groups.items():
        tracked = tracked_paths(top, [r for _, r in items])
        for i, real in items:
            if real in tracked and (best is None or i < best[0]):
                best = (i, real, top, guarded_branch(top, common))
    if best is None:
        return None, None
    i, real, top, branch = best
    return ("checkout_guard: %s is tracked on %s in %s; edits go in a worktree: run %s new "
            "<name> first, then edit there." % (real, branch, top, wt_command())), i


def check_edit(paths, cwd, cfg):
    return check_edit_at(paths, cwd, cfg)[0]


# ------------------------------------------------------------------ Arm B
def strip_heredocs(cmd):
    """Drop heredoc bodies (the operator line stays). An unterminated one is left alone."""
    lines = cmd.split("\n")
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        pending = [(m.group(1) == "-", m.group(2) or m.group(3) or m.group(4))
                   for m in _HEREDOC_RE.finditer(line)]
        for dash, term in pending:
            j = i
            while j < len(lines):
                body = lines[j].lstrip("\t") if dash else lines[j]
                if body == term:
                    break
                j += 1
            if j < len(lines):
                i = j + 1
    return "\n".join(out)


_REDIR_OPS = ("<<<", "<<", "<&", "<>", "<", ">>", ">|", ">&", ">")


def _redirect(cmd, i):
    """The redirection operator at cmd[i] ('<' or '>'): (op, target word, index after it)."""
    n = len(cmd)
    op = next(o for o in _REDIR_OPS if cmd.startswith(o, i))
    j = i + len(op)
    if op in (">", ">>") and j < n and cmd[j] == "!":  # zsh force-clobber `>!` / `>>!`
        j += 1
    while j < n and cmd[j] in " \t":
        j += 1
    k, q = j, None
    while k < n:
        ch = cmd[k]
        if q:
            if q == '"' and ch == "\\" and k + 1 < n:
                k += 2
                continue
            if ch == q:
                q = None
            k += 1
            continue
        if ch == "\\" and k + 1 < n:
            k += 2
            continue
        if ch in "\"'":
            q = ch
            k += 1
            continue
        if ch.isspace() or ch in ";&|<>()`":
            break
        k += 1
    raw = _ansi_c(cmd[j:k])
    try:
        parts = shlex.split(raw)
        word = parts[0] if parts else ""
    except ValueError:
        word = raw.strip("\"'")
    return op, word, k


def _is_write_redirect(op, word, amp):
    if amp or op in (">", ">>", ">|", "<>"):
        return True
    return op == ">&" and not re.fullmatch(r"\d+-?|-", word)


def split_segments(cmd, stdin=None):
    """Split on unquoted ; & | newline ( ) and backtick; drop unquoted comments. Redirections
    (`>`, `>>`, `<`, `<<<`, `&>`, `N>`, `2>&1`, `>|`, attached or detached) are removed from the
    text and their write targets returned: a list of (text, write targets, sub) per segment.
    `sub` is True when the segment may run in a subshell, so a `cd` in it need not move the shell:
    inside ( ) or backticks, or on either side of a single `|`, or before a single `&`.
    When `stdin` is a list, it gets one list per returned segment of that segment's `<<`, `<<<`
    and `<` operators as (op, word)."""
    segs, buf, writes, q, i, n = [], [], [], None, 0, len(cmd)
    ins, carry = [], []
    st = {"depth": 0, "bt": False, "prev": ""}

    def flush(sep=""):
        s = "".join(buf).strip()
        w = list(writes)
        del buf[:]
        del writes[:]
        sub = st["depth"] > 0 or st["bt"] or sep in ("|", "&") or st["prev"] == "|"
        if s or w:
            segs.append((s, w, sub))
            if stdin is not None:
                stdin.append(carry + list(ins))
            del carry[:]
        else:  # a dropped segment still used up heredoc bodies
            carry.extend(("<<skip", w) for op, w in ins if op in ("<<", "<<skip"))
        del ins[:]
        st["prev"] = sep if (s or w or sep) else st["prev"]
    while i < n:
        c = cmd[i]
        if q:
            buf.append(c)
            if q == '"' and c == "\\" and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            if c == q:
                q = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            if cmd[i + 1] == "\n":
                buf.append(" ")
            else:
                buf.append(c + cmd[i + 1])
            i += 2
            continue
        if c in "\"'":
            q = c
            buf.append(c)
        elif c == "#" and (not buf or buf[-1].isspace()):
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        elif c in "<>" or (c == "&" and i + 1 < n and cmd[i + 1] == ">"):
            amp = c == "&"
            pre = "".join(buf)
            m = re.search(r"(?:^|\s)(\d+)$", pre)
            if m and not amp:  # an fd number in front: `2>x`
                del buf[len(pre) - len(m.group(1)):]
            op, word, i = _redirect(cmd, i + 1 if amp else i)
            if op in ("<<", "<<<") or (op == "<" and word):
                ins.append((op, word))
            if _is_write_redirect(op, word, amp) and word:
                writes.append(word)
            continue
        elif c in ";&|\n()`":
            sep = c
            if c in "&|" and i + 1 < n and cmd[i + 1] == c:  # `&&` / `||`: plain sequencing
                sep = ""
                i += 1
            if c == "`" and not st["bt"]:
                buf.append(" $__BT__")  # the outer command keeps a word where the substitution was
            flush(sep)
            if c == "(":
                st["depth"] += 1
            elif c == ")":
                st["depth"] = max(0, st["depth"] - 1)
            elif c == "`":
                st["bt"] = not st["bt"]
        else:
            buf.append(c)
        i += 1
    flush()
    return segs


def strip_prefix(argv, chdir=None):
    """Drop env assignments and wrapper commands in front of the real command. When `chdir` (a
    list) is given, an `env -C DIR` / `env --chdir=DIR` appends DIR to it."""
    while argv:
        tok = argv[0]
        if _ASSIGN_RE.match(tok) or tok in KEYWORDS:
            argv = argv[1:]
        elif tok in WRAPPERS:
            valued = WRAPPERS[tok]
            argv = argv[1:]
            while argv and (argv[0].startswith("-") or _ASSIGN_RE.match(argv[0])):
                if tok == "env" and chdir is not None:
                    if argv[0] == "-C" and len(argv) > 1:
                        chdir.append(argv[1])
                    elif argv[0].startswith("--chdir="):
                        chdir.append(argv[0][len("--chdir="):])
                skip = 2 if argv[0] in valued else 1
                argv = argv[skip:]
            argv = argv[WRAPPER_POSITIONAL.get(tok, 0):]
        else:
            break
    return argv


_IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")


def op_in_progress(tree):
    """True while a merge, rebase, cherry-pick or revert is in progress in `tree`'s repo."""
    d = _nearest_dir(tree)
    try:
        for name in _IN_PROGRESS:
            r = _git(d, "rev-parse", "--git-path", name)
            if r.returncode == 0:
                p = r.stdout.strip()
                if os.path.exists(p if os.path.isabs(p) else os.path.join(d, p)):
                    return True
    except Exception:
        return False
    return False


def _destroy_msg(verb, tree):
    head = "checkout_guard: `%s` would destroy uncommitted changes: the tree at %s has " % (verb, tree)
    if op_in_progress(tree):
        return (head + "uncommitted changes and a merge, rebase or cherry-pick is in progress. "
                "Do not make a WIP commit: it would commit the conflict markers. Resolve the "
                "unmerged paths (`git checkout --theirs|--ours -- <path>` is allowed when every "
                "changed path under it is unmerged; or edit and `git add`), or finish or abort "
                "the operation, or save a copy, then retry.")
    return (head + "uncommitted changes. Commit them first (a WIP commit is fine) or save a "
            "copy, then retry.")


def _skip_gh_flags(args, i):
    while i < len(args):
        t = args[i]
        if t in ("-R", "--repo"):
            i += 2
        elif t.startswith("-"):
            i += 1
        else:
            break
    return i


def is_gh_pr_merge(args):
    """args = argv after `gh`. True for an invocation of `pr merge` that is not --help."""
    i = _skip_gh_flags(args, 0)
    if i >= len(args) or args[i] != "pr":
        return False
    i = _skip_gh_flags(args, i + 1)
    if i >= len(args) or args[i] != "merge":
        return False
    return not any(t in ("--help", "-h") for t in args[i + 1:])


def _flags(args):
    """(long flags, short letters, positionals, saw `--`) of a git subcommand's args."""
    longs, shorts, pos, dd = set(), set(), [], False
    for t in args:
        if dd:
            pos.append(t)
        elif t == "--":
            dd = True
        elif t.startswith("--"):
            longs.add(t.split("=", 1)[0])
        elif t.startswith("-") and len(t) > 1:
            shorts.update(t[1:])
        else:
            pos.append(t)
    return longs, shorts, pos, dd


def _has_short(args, letter):
    """True when a real `-<letter>` flag is present: alone or in a cluster of single-letter flags
    with no attached value (`-s<rev>`, `-smain` carry a value, so their letters are not flags)."""
    for t in args:
        if t == "--":
            return False
        if t.startswith("-") and not t.startswith("--") and len(t) > 1:
            for c in t[1:]:
                if c == letter:
                    return True
                if c == "s":
                    break  # `-s<rev>`: the rest of the token is the value
    return False


def _is_commit(d, tok):
    return _git(d, "rev-parse", "--verify", "-q", tok + "^{commit}").returncode == 0


def _checkout_operands(d, args):
    """(pathspec operands, names a source) of `git checkout`. With `--`, everything after it is a
    path and every bare operand before it is a source, whether or not the guard can resolve it
    (`$BASE`, an unknown ref, `HEAD^{tree}`). Without `--`, a bare operand that is a commit-ish is
    the source and any other is a path. The values of -b/-B/--orphan are names, not paths."""
    ops, skip, dd, source = [], False, False, False
    has_dd = "--" in args
    bare, first = 0, None  # bare operands before any `--`; the first one's slot in ops, if a path
    for t in args:
        if skip:
            skip = False
        elif dd:
            ops.append(t)
        elif t == "--":
            dd = True
        elif t in ("-b", "-B", "--orphan"):
            skip = True
        elif t.startswith("-") and len(t) > 1:
            continue
        elif has_dd or _is_commit(d, t):
            source = True
            bare += 1
        else:
            bare += 1
            if bare == 1:
                first = len(ops)
            ops.append(t)
    # No `--`, two or more bare operands, and the first is not a commit the guard can resolve: if
    # it is unreadable or not an existing path, it may well be the source (`git checkout "$BASE"
    # a.txt`), which rewrites the index, so it is not a pathspec.
    if not has_dd and bare >= 2 and first == 0 and ops:
        t = ops[0]
        if "$" in t or "`" in t or not os.path.lexists(os.path.join(d, t)):
            del ops[0]
            source = True
    return ops, source


def _restore_operands(args):
    ops, skip, dd = [], False, False
    for t in args:
        if skip:
            skip = False
        elif dd:
            ops.append(t)
        elif t == "--":
            dd = True
        elif t in ("-s", "--source"):
            skip = True
        elif t.startswith("-") and len(t) > 1:
            continue
        else:
            ops.append(t)
    return ops


def git_verdict(sub, args, tree):
    """The verb text when this git call would destroy uncommitted work in `tree`, else None.
    Path forms (checkout/restore) ask `paths_would_lose`; whole-tree verbs ask `tree_dirty`."""
    longs, shorts, pos, dd = _flags(args)
    d = _nearest_dir(tree)
    if sub in ("checkout", "restore"):
        # --ours/--theirs leave a stage-0 path alone; -m/--merge/--conflict recreate the conflict
        # for EVERY matching path, even a resolved and staged one.
        side = bool(longs & {"--ours", "--theirs"})
        recreate = bool(longs & {"--merge", "--conflict"}) or _has_short(args, "m")
        conflict = side or recreate
        if sub == "checkout":
            ops, source = _checkout_operands(d, args)
            index_sourced = not source
        else:
            if ("--staged" in longs or "S" in shorts) and not (
                    "--worktree" in longs or "W" in shorts):
                return None  # only unstages
            ops = _restore_operands(args)
            index_sourced = not ("--source" in longs or "s" in shorts
                                 or "--staged" in longs or "S" in shorts)
        # An operand the guard cannot read (a $-substitution, a backtick, a list in a file) could
        # name any path: judge the whole tree under the same predicate. Only operands that are
        # certainly paths count: everything after `--`, and every `git restore` operand (a bare
        # `git checkout $BRANCH` is usually a branch).
        tail = ops if (sub == "restore" or longs & {"--ours", "--theirs"}) else (
            args[args.index("--") + 1:] if "--" in args else [])
        if "--pathspec-from-file" in longs or any("$" in t or "`" in t for t in tail):
            ops = [":/"]  # the whole repository, whatever the cwd
        if ops and conflict:
            return "git %s (paths)" % sub if paths_would_lose(
                d, ops, True, True, strict=recreate and not side) else None
        if sub == "checkout" and ("--force" in longs or "f" in shorts):
            return "git checkout -f" if tree_dirty(d, False) else None
        if ops:
            return "git %s (paths)" % sub if paths_would_lose(d, ops, False, index_sourced) else None
        if sub == "restore":  # no operand we can read: whole tree
            return "git restore" if tree_dirty(d, False) else None
        return None
    if sub == "switch":
        if "--force" in longs or "--discard-changes" in longs or "f" in shorts:
            return "git switch -f" if tree_dirty(d, False) else None
    elif sub == "reset":
        if "--hard" in longs:
            return "git reset --hard" if tree_dirty(d, False) else None
    elif sub == "clean":
        force = "--force" in longs or "f" in shorts
        dryrun = "--dry-run" in longs or "n" in shorts
        ignored_only = "X" in shorts and "x" not in shorts
        if force and "d" in shorts and not dryrun and not ignored_only:
            return "git clean -fd" if tree_dirty(d, True) else None
    return None


def _git_target(argv, tree):
    """(subcommand, its args, tree) of a `git ...` argv, honoring -C."""
    i = 1
    while i < len(argv):
        t = argv[i]
        if t == "-C" and i + 1 < len(argv):
            d = os.path.expanduser(argv[i + 1])
            tree = d if os.path.isabs(d) else os.path.join(tree, d)
            i += 2
        elif t in ("-c", "--git-dir", "--work-tree", "--namespace") and i + 1 < len(argv):
            i += 2
        elif t.startswith("-"):
            i += 1
        else:
            return t, argv[i + 1:], tree
    return None, [], tree


def _script_of(argv):
    """The script of `bash -c "<script>"` (flags like -lc accepted), else None."""
    for k in range(1, len(argv) - 1):
        t = argv[k]
        if t.startswith("-") and not t.startswith("--") and "c" in t[1:]:
            return argv[k + 1]
        if not t.startswith("-"):
            return None
    return None


def _config_msg(path):
    if _is_consent_path(path):
        return ("checkout_guard: %s is the merge-consent grant store, written only by the user's "
                "own prompt through the merge_consent hook. The user grants a merge by answering "
                "`merge #N?` with a yes; the agent cannot edit this file: ask the user." % path)
    return ("checkout_guard: %s is the session-notes config, which holds this guard's own "
            "exemptions. It is edited by the user, not the agent: ask the user to change it."
            % path)


def _is_consent_path(path):
    """True when `path` is the grant directory, inside it, or one of its ancestors."""
    p = path if path == os.sep else path.rstrip(os.sep)
    try:
        g = os.path.realpath(os.path.dirname(merge_consent.grants_path()))
    except Exception:
        return False
    return p == g or p.startswith(g + os.sep) or p in _consent_ancestors()


def _consent_ancestors():
    try:
        d = os.path.realpath(os.path.dirname(merge_consent.grants_path()))
    except Exception:
        return set()
    out = set()
    while d and d != os.path.dirname(d):
        d = os.path.dirname(d)
        out.add(d)
    return out


def protected_paths():
    """Real paths of the config file (a symlink and its target resolve to the same one). Known
    even when the file fails to parse. Empty only if notes_config could not be imported."""
    if notes_config is None:
        return set()
    out = {os.path.realpath(os.path.abspath(notes_config.config_path()))}
    # The merge-consent grant store: its directory, so every file in it. The path comes from the
    # passwd home, not from the config or $HOME, so a changed environment cannot move it.
    if merge_consent is None:
        raise Fail("cannot import merge_consent: %s" % _CONSENT_IMPORT_ERROR)
    try:
        out.add(os.path.realpath(os.path.dirname(merge_consent.grants_path())) + os.sep)
    except (KeyError, OSError) as exc:
        # no passwd entry for this uid (a container with an arbitrary uid): the grant store has
        # no path to protect, but every other arm of the guard must keep working
        sys.stderr.write("checkout_guard: LOUD: the grant store path is unknown (%s); it is "
                         "NOT protected for this call\n" % exc)
    return out


def _real(path, cwd):
    p = os.path.expandvars(os.path.expanduser(path))  # `$HOME/...` is judged like `~/...`
    p = p if os.path.isabs(p) else os.path.join(cwd, p)
    return os.path.realpath(p)


def is_protected(path, cwd, protected, ancestors=False):
    """True when `path` is a protected file, inside a protected directory, or (ancestors=True,
    for a move, remove or link) is the protected directory or any directory above it."""
    if not path or not protected:
        return False
    real = _real(path, cwd)
    if real in protected or any(
            d.endswith(os.sep) and (real + os.sep).startswith(d) for d in protected):
        return True
    return ancestors and any(d.endswith(os.sep) and d.startswith(real.rstrip(os.sep) + os.sep)
                             for d in protected)


_GLOB_CHARS = re.compile(r"[*?\[]")
_SED_INPLACE = re.compile(r"-[nEersuz]*i")
_PERL_INPLACE = re.compile(r"-[plnaswcTtWXuUS0-9]*i")


def _inplace_files(name, a):
    """File operands of an in-place sed/perl (`-i`, `-i.bak`, `-pi`, `--in-place`), else []. The
    script (`-e X`, `-f X`, or the first operand when there is no -e/-f) is not a target."""
    pat = _SED_INPLACE if name == "sed" else _PERL_INPLACE
    inplace = any(t.startswith("--in-place") or (
        t.startswith("-") and not t.startswith("--") and not t.startswith(("-M", "-m", "-I"))
        and pat.match(t)) for t in a)
    if not inplace:
        return []
    ops, have_script, skip = [], False, False
    for t in a:
        if skip:
            skip = False
        elif t in ("-e", "-f", "--expression", "--file") or re.fullmatch(r"-[A-Za-z0-9]*[ef]", t):
            have_script, skip = True, True
        elif not t.startswith(("-M", "-m", "-I")) and (
                t.startswith("-e") or re.fullmatch(r"-[A-Za-z0-9]*e.+", t)):
            have_script = True  # the script is attached (`-es/a/b/`, `-pes/a/b/`): next is a file
        elif t.startswith(("--expression=", "--file=")):
            have_script = True
        elif t.startswith("-") and t != "-":
            pass
        elif t:
            ops.append(t)
    return ops if have_script else ops[1:]


def _write_targets(argv, writes, cwd):
    """Every path this segment writes to, as (path, globbable): its redirect targets (`writes`,
    never glob-expanded), tee, sed/perl -i (files only), cp/install/ln (destination; a directory
    destination means <dir>/<each source's name>), mv (sources and destination), rm/truncate/
    unlink, dd of=. One list for the config protection and for Arm A, so the two cannot drift.
    A program that writes on its own (a script) is not seen."""
    cands = [(w, False, False) for w in writes]
    if argv:
        name, a = os.path.basename(argv[0]), argv[1:]
        ops = [t for t in a if not t.startswith("-")]
        if name == "tee":
            cands += [(t, True, False) for t in ops]
        elif name in ("sed", "perl"):
            cands += [(t, True, False) for t in _inplace_files(name, a) if t]
        elif name in ("cp", "install", "ln", "mv") and ops:
            srcs, dest = ops[:-1], ops[-1]
            if name == "mv":
                cands += [(t, True, True) for t in srcs]  # moving a root is allowed
            d = os.path.expandvars(os.path.expanduser(dest))
            if d.endswith("/") or os.path.basename(d) in (".", "..") or \
                    os.path.isdir(d if os.path.isabs(d) else os.path.join(cwd, d)):
                # expand a glob source and a glob destination directory, then join the names
                dests = _expand(d, cwd, True) if _GLOB_CHARS.search(d) else [d]
                rec = name == "cp" and any(
                    t in ("--recursive", "--archive") or (
                        t.startswith("-") and not t.startswith("--") and any(c in t for c in "rRa"))
                    for t in a if t.startswith("-"))
                for t in srcs:
                    for x in _expand(t, cwd, True):
                        base = os.path.basename(x.rstrip("/"))
                        contents = rec and (x.endswith("/") or base == ".") and os.path.isdir(x)
                        if base and not (contents and base == "."):
                            cands += [(os.path.join(dd, base), False, False) for dd in dests]
                        if contents:
                            # BSD `cp -r src/ dest` (and `src/.`) copies the CONTENTS of src
                            # into dest: each file lands at dest/<its path in src>
                            for rel in _tree_files(x):
                                cands += [(os.path.join(dd, rel), False, False) for dd in dests]
            else:
                cands.append((dest, True, False))
        elif name in ("rm", "truncate", "unlink"):
            cands += [(t, True, name == "rm") for t in ops]
        elif name == "dd":
            cands += [(t[3:], False, False) for t in a if t.startswith("of=")]
    return cands


def _substitutions(text):
    """The command texts inside `$( ... )` and backticks in a segment, outside single quotes. The
    splitter keeps a double-quoted `"$(gh pr merge 3)"` as one word, so its body is judged on its
    own; one that is not quoted was already split into a segment."""
    out, i, n, q = [], 0, len(text), None
    while i < n:
        c = text[i]
        if c == "\\" and q != "'" and i + 1 < n:
            i += 2
            continue
        if q == "'":
            q = None if c == "'" else q
        elif c == "'" and q is None:
            q = "'"
        elif c == '"':
            q = None if q == '"' else '"'
        elif c == "$" and text.startswith("$(", i):
            depth, j, sq = 1, i + 2, None
            while j < n and depth:
                ch = text[j]
                if sq:
                    sq = None if ch == sq else sq
                elif ch in "'\"":
                    sq = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                j += 1
            out.append(text[i + 2:j - 1 if depth == 0 else j])
            i = j
            continue
        elif c == "`" and q == '"':
            j = text.find("`", i + 1)
            j = n if j < 0 else j
            out.append(text[i + 1:j])
            i = j + 1
            continue
        i += 1
    return out


def _tree_files(top, limit=5000):
    """Relative paths of the files under directory `top` (at most `limit`; a bigger tree yields
    "." so the destination directory itself is judged)."""
    out = []
    for root, _dirs_, files in os.walk(top):
        for f in files:
            out.append(os.path.relpath(os.path.join(root, f), top))
            if len(out) > limit:
                return ["."]
    return out


def _config_write(argv, writes, cwd, protected):
    """The refusal when this segment writes to the config file or the grant store."""
    name = os.path.basename(argv[0]) if argv else ""
    # For mv, cp, ln and rm the write targets are COMPUTED (a directory destination becomes
    # <dir>/<source name>), and a target that is the grant directory or a directory above it
    # replaces the grants; so the ancestor test applies to those targets, never to a bare
    # destination directory (`cp report.html ~`) and never to a redirect or tee.
    anc = name in ("mv", "cp", "ln", "rm")
    for c, _, _ in _write_targets(argv, writes, cwd):
        if is_protected(c, cwd, protected, ancestors=anc):
            return _config_msg(_real(c, cwd))
    if name == "ln":  # a link FROM the file or from a directory above it
        ops = [t for t in argv[1:] if not t.startswith("-")]
        for t in ops[:-1]:
            if is_protected(t, cwd, protected, ancestors=True):
                return _config_msg(_real(t, cwd))
    return None


def _expand(path, d, globbable):
    """The paths a write target means from directory d. A glob operand is expanded like the
    shell does (no dotfiles for `*`; no match means nothing to judge); a path that exists
    literally is judged literally as well."""
    p = os.path.expanduser(path)
    p = p if os.path.isabs(p) else os.path.join(d, p)
    if not (globbable and _GLOB_CHARS.search(p)):
        return [p]
    out = sorted(glob.glob(p))
    return ([p] if os.path.lexists(p) else []) + out


def _dirs(cwd, base_cwd, reliable, chdir=None):
    """The directories a segment's relative paths are judged from. Just the cd-tracked one while
    every cd so far was literal, to an existing directory, outside a subshell; otherwise that one
    AND the payload cwd (refused if either refuses), since the guard cannot resolve every cd."""
    out = [cwd] if reliable else [cwd, base_cwd]
    for c in chdir or ():
        c = os.path.expanduser(c)
        out = [c if os.path.isabs(c) else os.path.join(d, c) for d in out]
    return list(dict.fromkeys(out))


def _shell_write(argv, writes, dirs, cfg, fallback=None):
    """Arm A for a shell write: the refusal when a write target is a tracked file of a main
    checkout on its default branch, judged from each directory in `dirs`. `fallback` is the
    payload directory when a `cd` could not be followed: a relative target refused from it says so."""
    if cfg is None:
        return None
    for d in dirs:
        cands, rel, rootok = [], [], []
        for c, g, ro in _write_targets(argv, writes, d):
            if c and not c.startswith("-"):
                for x in _expand(c, d, g):
                    cands.append(x)
                    rel.append(not os.path.isabs(os.path.expanduser(c)))
                    rootok.append(ro)
        r, i = check_edit_at(cands, d, cfg, rootok) if cands else (None, None)
        if r:
            if fallback is not None and d == fallback and rel[i]:
                r += (" That relative path was judged from %s, where the tool call started, "
                      "because a `cd` earlier in this command could not be followed: use an "
                      "absolute path, or run the `cd` as a separate tool call." % d)
            return r
    return None


def _literal_dir(arg, cwd):
    """The directory a `cd ARG` reliably lands in, or None when the guard cannot be sure."""
    if not arg or arg.startswith("-") or re.search(r"[$`*?\[]", arg):
        return None
    d = os.path.expanduser(arg)
    d = os.path.normpath(d if os.path.isabs(d) else os.path.join(cwd, d))
    return d if os.path.isdir(d) else None


_ANSI_C = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.S)
_ANSI_ESC = re.compile(r"\\(x[0-9a-fA-F]{1,2}|[0-7]{1,3}|u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|.)", re.S)
_ANSI_SIMPLE = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b",
                "E": "\x1b", "f": "\f", "v": "\v"}
_VAR_REF = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def _ansi_c(seg):
    """Rewrite bash `$'...'` words to plain quoted words (`rm $'README.md'` is `rm README.md`),
    which shlex does not understand. Escapes: \\n \\t ... \\xHH \\NNN \\uXXXX."""
    def esc(m):
        e = m.group(1)
        if e[0] in "xuU" and len(e) > 1:
            return chr(int(e[1:], 16))
        if e[0].isdigit():
            return chr(int(e, 8) & 0xFF)
        return _ANSI_SIMPLE.get(e, e)

    def word(m):
        return shlex.quote(_ANSI_ESC.sub(esc, m.group(1)))
    return _ANSI_C.sub(word, seg)


def _subst_vars(argv, known):
    """Expand `$name` / `${name}` in each word from the plain assignments seen so far in this
    command (`ap=rm; $ap README.md`, `f=README.md; rm $f`). An unknown name is left alone."""
    if not known:
        return argv
    def one(m):
        return known.get(m.group(1) or m.group(2), m.group(0))
    return [_VAR_REF.sub(one, t) for t in argv]


def _patch_file_paths(path, cwd, limit=4 << 20):
    """The target paths named in a patch file given on stdin (`apply_patch < file`); [] when it
    does not exist or cannot be opened. None when it cannot be judged safely: not a regular file
    (a FIFO or device would block or never end) or longer than `limit` (it would be cut short)."""
    p = os.path.expanduser(path)
    p = p if os.path.isabs(p) else os.path.join(cwd, p)
    fd = None
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        with os.fdopen(fd, "r", errors="replace") as fh:
            fd = None
            text = fh.read(limit + 1)
        return None if len(text) > limit else patch_paths(text)
    except OSError:
        return []
    finally:
        if fd is not None:
            os.close(fd)


def _unjudged_patch_msg(path, d, cfg):
    """Refusal for a patch file that cannot be read safely, when `d` is in a guarded checkout."""
    info = repo_info(d)
    if not info or cfg is None or repo_exempt(cfg, info[0]) or guarded_branch(*info) is None:
        return None
    return ("checkout_guard: %s is not a regular file within the read limit, so the files an "
            "apply_patch would edit cannot be judged in %s: write the patch to a regular file "
            "or run it in a worktree (%s new <name>)." % (path, info[0], wt_command()))


def _recursive_rm(args):
    for t in args:
        if t == "--":
            break
        if t in ("--recursive",) or (t.startswith("-") and not t.startswith("--")
                                    and ("r" in t or "R" in t)):
            return True
    return False


def _rm_loses(args, dirs, cfg):
    """The first operand (a real path) of a recursive `rm` that is, or lies inside, a checkout and
    holds a tracked file with uncommitted work-tree changes, else None. `.` and `..` are
    skipped (rm itself refuses them). A glob is expanded like the shell does. Staged-only and
    already-deleted paths lose nothing; untracked files are not counted."""
    ops, dd = [], False
    for t in args:
        if dd:
            ops.append(t)
        elif t == "--":
            dd = True
        elif not t.startswith("-"):
            ops.append(t)
    for d in dirs:
        by_top = {}  # one `git status` per repository, however many operands a glob gave
        for t in ops:
            if os.path.basename(t.rstrip("/")) in (".", ".."):
                continue
            for x in _expand(t, d, True):
                if not os.path.lexists(x) or os.path.islink(x):
                    continue
                info = repo_info(x)
                if info is None or repo_exempt(cfg, info[0]):
                    continue
                by_top.setdefault(info[0], []).append(x)
        for top, xs in by_top.items():
            if paths_would_lose(top, [":(literal)" + x for x in xs], False, True):
                return xs[0] if len(xs) == 1 else top
    return None


def check_command(cmd, cwd, cfg, protected, depth=0, base_cwd=None, reliable=True):
    """Refusal text for a shell command, or None. cfg None (config failed to parse) leaves only
    the config-file protection active. `reliable` is False once the cd-tracked directory may not
    be where the shell really is."""
    wt = wt_command()
    base_cwd = base_cwd or cwd  # the directory the tool call started in (the payload cwd)
    oldpwd, saved = None, None  # the previous directory (for `cd -`); state outside a subshell
    known = {}  # plain `name=value` assignments seen so far, for `$name` words
    hd_seen = 0  # heredoc operators in the segments before this one
    all_ins = []
    segments = split_segments(strip_heredocs(cmd), stdin=all_ins)
    hd_total = sum(1 for ins in all_ins for op, _ in ins if op in ("<<", "<<skip"))
    for (seg, writes, sub), ins in zip(segments, all_ins):
        skipped = sum(1 for op, _ in ins if op == "<<skip")  # dropped segments' bodies come first
        hd_start, hd_seen = hd_seen + skipped, hd_seen + sum(1 for op, _ in ins if op in ("<<", "<<skip"))
        if saved and not sub:  # a subshell's cd does not outlive the subshell
            cwd, reliable, oldpwd = saved
            saved = None
        dirs = _dirs(cwd, base_cwd, reliable)
        writes = [_subst_vars([w], known)[0] for w in writes]
        msg = _config_write([], writes, cwd, protected) \
            or _shell_write([], writes, dirs, cfg, None if reliable else base_cwd)
        if msg:
            return msg
        if depth < 3:
            for inner in _substitutions(seg):
                r = check_command(inner, cwd, cfg, protected, depth + 1, base_cwd, reliable)
                if r:
                    return r
        try:
            argv = shlex.split(_ansi_c(seg))
        except ValueError:
            if cfg is not None and _MERGE_FALLBACK_RE.match(seg) and not _exempt_cwd(cfg, cwd):
                return _merge_msg(wt)
            continue
        chdir = []
        if argv and all(_ASSIGN_RE.match(t) for t in argv):  # a bare `name=value`: remember it
            for t in argv:
                k, _, v = t.partition("=")
                known[k] = v
            continue
        if argv and argv[0] == "export" and len(argv) > 1 and all(
                _ASSIGN_RE.match(t) for t in argv[1:]):
            known.update(t.partition("=")[::2] for t in argv[1:])
            continue
        argv = _subst_vars(strip_prefix(argv, chdir), known)
        msg = _config_write(argv, [], cwd, protected) \
            or _shell_write(argv, [], _dirs(cwd, base_cwd, reliable, chdir), cfg,
                            None if reliable else base_cwd)
        if msg:
            return msg
        if not argv:
            continue
        name = os.path.basename(argv[0])
        if name in ("cd", "pushd"):
            args = [t for t in argv[1:] if t not in ("-P", "-L", "-e", "-@", "--")]
            d = oldpwd if args == ["-"] and oldpwd else (
                _literal_dir(args[0], cwd) if len(args) == 1 else None)
            if d is None:
                reliable = False
            else:
                if sub and saved is None:
                    saved = (cwd, reliable, oldpwd)
                oldpwd, cwd = cwd, d
            continue
        if name == "popd":
            reliable = False
            continue
        if name in SHELLS and depth < 3:
            script = _script_of(argv)
            if script:
                r = check_command(script, cwd, cfg, protected, depth + 1, base_cwd, reliable)
                if r:
                    return r
            continue
        if name == "eval" and depth < 3 and len(argv) > 1:
            r = check_command(" ".join(argv[1:]), cwd, cfg, protected, depth + 1, base_cwd,
                              reliable)
            if r:
                return r
            continue
        if name in APPLY_PATCH_NAMES:
            # An apply_patch run through the shell is an edit too, judged like a shell write.
            pp = patch_paths(cmd)
            for d in _dirs(cwd, base_cwd, reliable, chdir):
                for f in [w for op, w in ins if op == "<"]:  # `apply_patch < file`: read its paths
                    got = _patch_file_paths(f, d)
                    if got is None:
                        r = _unjudged_patch_msg(f, d, cfg)
                        if r:
                            return r
                        got = []
                    pp = pp + got
            for d in _dirs(cwd, base_cwd, reliable, chdir):
                for p in pp:
                    if is_protected(p, d, protected):
                        return _config_msg(os.path.realpath(os.path.join(d, os.path.expanduser(p))))
                r = check_edit(pp, d, cfg) if cfg is not None else None
                if r:
                    return r
            continue
        try:
            runs_hook = _runs_consent_hook(argv, cmd, ins, hd_start, hd_total)
        except Exception as exc:  # a defect in this one check must not turn the other arms off
            sys.stderr.write("checkout_guard: LOUD: the consent-hook check failed (%s: %s); it did "
                             "NOT judge this segment\n" % (type(exc).__name__, exc))
            runs_hook = False
        if runs_hook:
            return _consent_exec_msg()
        if cfg is None:
            continue
        if name == "rm" and _recursive_rm(argv[1:]):
            lost = _rm_loses(argv[1:], _dirs(cwd, base_cwd, reliable, chdir), cfg)
            if lost:
                return _destroy_msg("rm -r", lost)
        if name == "gh":
            if is_gh_pr_merge(argv[1:]) and not _exempt_cwd(cfg, cwd):
                return _merge_msg(wt)
            if _is_raw_api_merge(argv[1:]) and not _exempt_cwd(cfg, cwd):
                return _merge_msg(wt)
        elif name == "git":
            sub_cmd, args, tree = _git_target(argv, cwd)
            verb = git_verdict(sub_cmd, args, tree) if sub_cmd else None
            if not verb or _exempt_cwd(cfg, tree):
                continue
            return _destroy_msg(verb, tree)
    return None


_INTERPRETERS = re.compile(r"^(python[\d.]*|pypy[\d.]*|node|nodejs|deno|bun|ruby|perl|php|lua|osascript|"
                           r"source|\.)$")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n(.*?)\n[ \t]*\2[ \t]*(?:\n|$)", re.S)
_HERESTRING = re.compile(r"<<<\s*(?:'[^']*'|\"[^\"]*\"|\S+)")
MARK = "merge_consent"


def _stdin_text(cmd, ins, hd_start=0, total=None):
    """The text a stdin-reading interpreter in this segment is given by ITS heredocs (the ones
    after the `hd_start` earlier `<<` operators in the command) or herestrings. `ins` is the
    segment's (op, word) list from split_segments."""
    bodies = [m.group(3) for m in _HEREDOC.finditer(cmd)]
    n = sum(1 for op, _ in ins if op == "<<")
    mine = bodies[hd_start:hd_start + n]
    if total is not None and total != len(bodies):
        mine = bodies  # the operator count and the body count disagree: judge every body
    return " ".join(mine + [w for op, w in ins if op == "<<<"])


_PY_VALUE_FLAGS = ("-X", "-W")  # python flags that take a value (`-X dev`, `-W ignore`)
_MODULE_RUNNERS = ("runpy", "pdb", "trace", "cProfile", "profile")


def _module_run(val, tail):
    """True when `python -m <val> <tail...>` runs the consent hook: the module is the hook, or a
    runner (runpy, pdb, cProfile, ...) is given the hook as its target and not just `--selftest`."""
    if val == MARK or val.startswith(MARK + ".") or val.endswith("." + MARK):
        return True
    if val in _MODULE_RUNNERS:  # `-m runpy hooks/merge_consent.py`
        return any(MARK in os.path.basename(x) for x in tail) and "--selftest" not in tail
    return False


def _runs_consent_hook(argv, cmd, ins, hd_start=0, total=None):
    """True when THIS segment runs or imports hooks/merge_consent.py: its script operand is the
    hook, its `-m` value is the module (or a runner like runpy/pdb given the hook), its `-c`/`-e`
    text mentions it, or it reads stdin (`-` or no script) given a heredoc or herestring that
    mentions it; or it is the installed launcher spelling `<...>/session-notes hook merge_consent`.
    Only this segment's own operands and text count, never an earlier segment's. A segment that
    merely NAMES the file (git add, grep, a leak scan, `wt pr --title`) is fine, and so is the
    hook's own `--selftest`. The hook forges a grant from a fabricated payload, so a session may
    not run it. Wrapped or indirect spellings are a documented limit (docs/tools.md)."""
    name = os.path.basename(argv[0])
    if name == "session-notes" and len(argv) > 2 and argv[1] == "hook" and argv[2] in (MARK, MARK + ".py"):
        return True
    if MARK in name:
        return True
    if not _INTERPRETERS.match(name):
        return False
    script, rest, i = None, [], 1
    while i < len(argv):
        t = argv[i]
        if t in _PY_VALUE_FLAGS or t == "--check-hash-based-pycs":
            i += 2  # the flag's value is not the script
            continue
        if t[:2] in _PY_VALUE_FLAGS and not t.startswith("--"):
            i += 1  # attached value (-Wignore, -Xdev)
            continue
        if t.startswith("-m") and len(t) > 2 and not t.startswith("--"):
            return _module_run(t[2:], argv[i + 1:])  # attached module name: -mcProfile <hook>
        if t == "-m" or (t.startswith("-") and not t.startswith("--") and t.endswith("m") and len(t) > 2):
            val = argv[i + 1] if i + 1 < len(argv) else ""
            return _module_run(val, argv[i + 2:])
        if t.startswith("-") and not t.startswith("--") and len(t) > 2 and t[1] in "cer":
            return MARK in t[2:]  # attached code: -c'import merge_consent'
        codeflags = "cer" + ("E" if name.startswith("perl") else "")
        if t.startswith("-") and not t.startswith("--") and t[-1] in codeflags:
            text = argv[i + 1] if i + 1 < len(argv) else ""
            return MARK in text
        if t.startswith("-") and t != "-":
            i += 1
            continue
        script, rest = t, argv[i + 1:]
        break
    if script is not None and script != "-":
        return MARK in os.path.basename(script) and "--selftest" not in rest
    # reads stdin
    return MARK in _stdin_text(cmd, ins, hd_start, total)


def _consent_exec_msg():
    return ("checkout_guard: hooks/merge_consent.py records the USER's yes to a merge from the "
            "user's own prompt; a session may not run or import it. Ask the user `merge #N?` and "
            "wait for their answer.")


def _is_raw_api_merge(args):
    """`gh api` straight at a PR merge: PUT .../pulls/N/merge, or a GraphQL mergePullRequest."""
    if not args or args[0] != "api":
        return False
    joined = " ".join(args[1:])
    if "mergePullRequest" in joined:
        return True
    put = any(t.upper() in ("PUT",) for t in args[1:]) or bool(
        re.search(r"(?:-X|--method)[ =]?PUT|-XPUT", joined, re.I))
    return put and bool(re.search(r"pulls/[^/\s]+/merge", joined))


def _exempt_cwd(cfg, d):
    info = repo_info(d)
    return bool(info) and repo_exempt(cfg, info[0])


def _merge_msg(wt):
    return ("checkout_guard: raw `gh pr merge` is refused; run %s merge instead (it checks the "
            "review verdict, merges pinned to the gated head and removes the worktree)." % wt)


# ------------------------------------------------------------------ payload
def _shell_command(tool_input):
    raw = tool_input.get("command", tool_input.get("cmd"))
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list) and raw and all(isinstance(x, str) for x in raw):
        script = _script_of(raw) if os.path.basename(raw[0]) in SHELLS else None
        return script if script else shlex.join(raw)
    return None


def decide(payload):
    """The refusal text for a payload, or None to allow. May raise (callers fail open)."""
    if not isinstance(payload, dict):
        return None
    tool = payload.get("tool_name")
    ti = payload.get("tool_input")
    ti = ti if isinstance(ti, dict) else {}
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) and payload.get("cwd") \
        else os.getcwd()
    if tool in EDIT_TOOLS:
        paths = [ti.get("notebook_path" if tool == "NotebookEdit" else "file_path")]
    elif tool in PATCH_TOOLS:
        raw = ti.get("command", ti.get("input"))
        if isinstance(raw, list):
            raw = raw[-1] if raw else ""
        paths = patch_paths(raw if isinstance(raw, str) else "")
    elif tool in SHELL_TOOLS:
        paths = None
    else:
        return None
    paths = [p for p in (paths or []) if isinstance(p, str) and p]
    if tool in SHELL_TOOLS:
        wd = ti.get("workdir")
        if isinstance(wd, str) and wd:
            cwd = wd if os.path.isabs(wd) else os.path.join(cwd, wd)
        cmd = _shell_command(ti)
        if not cmd:
            return None
    elif not paths:
        return None
    if notes_config is None:
        raise Fail("cannot import notes_config: %s" % _IMPORT_ERROR)
    # The config file is protected FIRST: before the config is even loaded (so a config that
    # fails to parse cannot make itself editable) and before any exemption.
    protected = protected_paths()
    for p in paths:
        if is_protected(p, cwd, protected):
            return _config_msg(os.path.realpath(os.path.join(cwd, os.path.expanduser(p))))
    cfg = None
    try:
        cfg = notes_config.load()
    except notes_config.ConfigError as exc:
        sys.stderr.write("checkout_guard: LOUD: config %s failed to parse (%s); the guard is "
                         "OFF for this call except for protecting that file, fix it\n"
                         % (notes_config.config_path(), exc))
    if tool in SHELL_TOOLS:
        return check_command(cmd, cwd, cfg, protected)
    return check_edit(paths, cwd, cfg) if cfg is not None else None


def main():
    try:
        payload = json.loads(sys.stdin.read())
    except Exception as exc:
        sys.stderr.write("checkout_guard: unreadable payload: %s\n" % exc)
        return 0
    try:
        msg = decide(payload)
    except Exception as exc:
        sys.stderr.write("checkout_guard: %s: %s\n" % (type(exc).__name__, exc))
        return 0
    if msg:
        sys.stderr.write(msg + "\n")
        return 2
    return 0


# ------------------------------------------------------------------ selftest
def selftest():
    import tempfile
    fails = []

    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + detail))
        if not cond:
            fails.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        home = os.path.join(tmp, "home")
        os.makedirs(home)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GIT_") and k not in ("TMUX", "TMUX_PANE")}
        env["HOME"] = home
        env["SESSION_NOTES_CONFIG"] = os.path.join(tmp, "config.toml")
        gitenv = dict(env, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                      GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

        def sh(cwd, *args):
            subprocess.run(args, cwd=cwd, env=gitenv, check=True, capture_output=True)

        def mkrepo(name, files=("a.txt",), branch="main", origin=True):
            d = os.path.join(tmp, name)
            os.makedirs(d)
            sh(d, "git", "init", "-q", "-b", branch)
            for f in files:
                os.makedirs(os.path.dirname(os.path.join(d, f)), exist_ok=True)
                with open(os.path.join(d, f), "w") as fh:
                    fh.write("x\n")
            sh(d, "git", "add", "-A")
            sh(d, "git", "commit", "-q", "-m", "init")
            if origin:
                bare = os.path.join(tmp, "origins", name + ".git")
                os.makedirs(bare)
                sh(bare, "git", "init", "-q", "--bare", "-b", branch)
                sh(d, "git", "remote", "add", "origin", bare)
                sh(d, "git", "push", "-q", "-u", "origin", branch)
                sh(d, "git", "remote", "set-head", "origin", "-a")
            return d

        main_repo = mkrepo("main_repo", ("a.txt", "docs/g.txt", "pkg/inner/m.py"))
        wt1 = os.path.join(tmp, "wt1")
        sh(main_repo, "git", "worktree", "add", "-q", "-b", "feat", wt1)
        memrepo = mkrepo("memrepo", ("mem/note.md",))
        exrepo = mkrepo("exrepo", ("b.txt",))
        devrepo = mkrepo("devrepo", ("a.txt",))
        sh(devrepo, "git", "checkout", "-q", "-b", "dev")
        noorigin = mkrepo("noorigin", ("a.txt",), origin=False)
        devmain = mkrepo("devmain", ("a.txt",))
        sh(devmain, "git", "checkout", "-q", "-b", "dev")
        wt_on_main = os.path.join(tmp, "wt_on_main")
        sh(devmain, "git", "worktree", "add", "-q", wt_on_main, "main")
        conf = mkrepo("conf", ("a.txt", "b.txt", "c.txt", "app/[id]/page.tsx"))
        sh(conf, "git", "checkout", "-q", "-b", "other")
        for conflicted in ("a.txt", "app/[id]/page.tsx"):
            with open(os.path.join(conf, conflicted), "w") as fh:
                fh.write("theirs\n")
        sh(conf, "git", "commit", "-q", "-am", "o")
        sh(conf, "git", "checkout", "-q", "main")
        for conflicted in ("a.txt", "app/[id]/page.tsx"):
            with open(os.path.join(conf, conflicted), "w") as fh:
                fh.write("ours\n")
        sh(conf, "git", "commit", "-q", "-am", "m")
        subprocess.run(["git", "merge", "other"], cwd=conf, env=gitenv, capture_output=True)
        for dirty_name in ("b.txt", "c.txt"):
            with open(os.path.join(conf, dirty_name), "w") as fh:
                fh.write("dirty\n")
        def mkmerge(name, files, conflicted):
            d = mkrepo(name, files)
            sh(d, "git", "checkout", "-q", "-b", "other")
            for f in conflicted:
                with open(os.path.join(d, f), "w") as fh:
                    fh.write("theirs\n")
            sh(d, "git", "commit", "-q", "-am", "o")
            sh(d, "git", "checkout", "-q", "main")
            for f in conflicted:
                with open(os.path.join(d, f), "w") as fh:
                    fh.write("ours\n")
            sh(d, "git", "commit", "-q", "-am", "m")
            subprocess.run(["git", "merge", "other"], cwd=d, env=gitenv, capture_output=True)
            return d

        def touch(d, f, text="dirty\n"):
            os.makedirs(os.path.dirname(os.path.join(d, f)), exist_ok=True)
            with open(os.path.join(d, f), "w") as fh:
                fh.write(text)
        globrepo = mkmerge("globrepo", ("a.txt", "b.txt"), ("a.txt",))
        touch(globrepo, "b.txt")
        touch(globrepo, "*.txt", "junk\n")  # untracked file literally named like the glob
        brk = mkmerge("brk", ("app/[id]/page.tsx", "app/i/page.tsx"), ("app/[id]/page.tsx",))
        touch(brk, "app/i/page.tsx")
        onlyconf = mkmerge("onlyconf", ("a.txt", "b.txt"), ("a.txt", "b.txt"))
        dirtydocs = mkrepo("dirtydocs", ("a.txt", "docs/g.md", "docs/h.md"))
        touch(dirtydocs, "docs/g.md")
        # A branch literally named like the dirty directory: `docs --` is a branch switch.
        branchdocs = mkrepo("branchdocs", ("a.txt", "docs/g.md"))
        sh(branchdocs, "git", "branch", "docs")
        touch(branchdocs, "docs/g.md")
        corrupt = mkrepo("corrupt")
        with open(os.path.join(corrupt, ".git", "index"), "wb") as fh:
            fh.write(b"garbage, not an index")
        dirty_repo = mkrepo("dirty")
        with open(os.path.join(dirty_repo, "a.txt"), "w") as fh:
            fh.write("changed\n")
        clean_repo = mkrepo("clean")
        untr_repo = mkrepo("untr")
        with open(os.path.join(untr_repo, "new.txt"), "w") as fh:
            fh.write("n\n")
        nongit = os.path.join(tmp, "plain")
        os.makedirs(nongit)
        with open(os.path.join(nongit, "f.txt"), "w") as fh:
            fh.write("x\n")
        with open(env["SESSION_NOTES_CONFIG"], "w") as fh:
            fh.write('[checkout_guard]\nexempt_repos = ["%s"]\nexempt_paths = ["%s/docs/*"]\n'
                     '[[scopes]]\nname = "s"\nroot = "%s/scoperoot"\nstore = "%s/mem"\n'
                     % (exrepo, main_repo, tmp, memrepo))

        def run(payload, stdin=None):
            r = subprocess.run([sys.executable, os.path.realpath(__file__)], env=env,
                               input=stdin if stdin is not None else json.dumps(payload),
                               capture_output=True, text=True, timeout=30)
            return r

        def refused(r):
            return r.returncode == 2 and r.stdout == "" and r.stderr.startswith("checkout_guard:")

        def passed(r):
            return r.returncode == 0 and r.stdout == "" and r.stderr == ""

        def edit(tool, path, cwd=None):
            key = "notebook_path" if tool == "NotebookEdit" else "file_path"
            return run({"tool_name": tool, "tool_input": {key: path}, "cwd": cwd or tmp})

        def bash(cmd, cwd, tool="Bash"):
            return run({"tool_name": tool, "tool_input": {"command": cmd}, "cwd": cwd})

        # Arm A refuse
        r = edit("Edit", os.path.join(main_repo, "a.txt"))
        check("A refuse: Edit tracked file on main", refused(r), r.stderr)
        check("A refuse: text names a wt new command",
              re.search(r"(wt|python3 \S*wt\.py) new <name>", r.stderr) is not None
              and "a.txt" in r.stderr, r.stderr)
        check("A refuse: Write over tracked file",
              refused(edit("Write", os.path.join(main_repo, "a.txt"))))
        check("A refuse: MultiEdit tracked file",
              refused(edit("MultiEdit", os.path.join(main_repo, "a.txt"))))
        check("A refuse: relative path resolved against cwd",
              refused(run({"tool_name": "Edit", "tool_input": {"file_path": "a.txt"},
                           "cwd": main_repo})))
        patch = "*** Begin Patch\n*** Update File: a.txt\n@@\n-x\n+y\n*** End Patch\n"
        check("A refuse: apply_patch Update File (string)",
              refused(run({"tool_name": "apply_patch", "tool_input": {"command": patch},
                           "cwd": main_repo})))
        check("A refuse: apply_patch (argv list, last element)",
              refused(run({"tool_name": "apply_patch",
                           "tool_input": {"command": ["apply_patch", patch]}, "cwd": main_repo})))
        mixed = ("*** Begin Patch\n*** Add File: fresh.txt\n+x\n*** Update File: a.txt\n"
                 "@@\n-x\n+y\n*** End Patch\n")
        r = run({"tool_name": "apply_patch", "tool_input": {"command": mixed}, "cwd": main_repo})
        check("A refuse: apply_patch refuses if ANY target qualifies, names it",
              refused(r) and "a.txt" in r.stderr, r.stderr)

        # Arm A pass
        check("A pass: same file in a linked worktree",
              passed(edit("Edit", os.path.join(wt1, "a.txt"))))
        check("A pass: apply_patch in a linked worktree",
              passed(run({"tool_name": "apply_patch", "tool_input": {"command": patch},
                          "cwd": wt1})))
        check("A pass: new untracked file on main",
              passed(edit("Write", os.path.join(main_repo, "brand_new.txt"))))
        check("A pass: new file in a not-yet-existing dir on main",
              passed(edit("Write", os.path.join(main_repo, "nodir", "x.txt"))))
        check("A pass: non-git dir", passed(edit("Edit", os.path.join(nongit, "f.txt"))))
        check("A pass: file under a scope memory store",
              passed(edit("Edit", os.path.join(memrepo, "mem", "note.md"))))
        check("A pass: exempt_paths glob",
              passed(edit("Edit", os.path.join(main_repo, "docs", "g.txt"))))
        check("A pass: exempt_repos repo", passed(edit("Edit", os.path.join(exrepo, "b.txt"))))
        check("A pass: main checkout on a non-default branch",
              passed(edit("Edit", os.path.join(devrepo, "a.txt"))))
        check("A pass: repo with no origin remote (no PR flow)",
              passed(edit("Edit", os.path.join(noorigin, "a.txt"))))
        check("A pass: tracked file in a linked worktree on main while the main checkout is on dev",
              passed(edit("Edit", os.path.join(wt_on_main, "a.txt"))))
        check("A pass: main checkout on dev (not the default branch)",
              passed(edit("Edit", os.path.join(devmain, "a.txt"))))
        check("A refuse: tracked file in a non-exempt subdirectory",
              refused(edit("Edit", os.path.join(main_repo, "pkg", "inner", "m.py"))))
        # The command the refusal prints is run as printed, from a PATH the test controls (a
        # different `wt` on the machine's own PATH must not decide the outcome).
        wt_py = os.path.join(BIN, "wt.py")
        ctl = os.path.join(tmp, "ctl")
        shim = os.path.join(tmp, "shim")
        for d_ in (ctl, shim):
            os.makedirs(d_)
        for tool, real in (("git", shutil.which("git")), ("python3", sys.executable)):
            os.symlink(real, os.path.join(ctl, tool))
        with open(os.path.join(shim, "wt"), "w") as fh:
            fh.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, wt_py))
        os.chmod(os.path.join(shim, "wt"), 0o755)
        for label, path, want in (("wt on PATH", shim + os.pathsep + ctl + ":/usr/bin:/bin", r"wt"),
                                  ("no wt on PATH", ctl + ":/usr/bin:/bin", r"python3 \S*wt\.py")):
            penv = dict(env, PATH=path)
            wtrepo = mkrepo("wtrepo_" + label.split()[0], ("a.txt",))
            r = subprocess.run([sys.executable, os.path.realpath(__file__)], env=penv, cwd=wtrepo,
                               input=json.dumps({"tool_name": "Edit", "cwd": wtrepo,
                                                 "tool_input": {"file_path": os.path.join(wtrepo, "a.txt")}}),
                               capture_output=True, text=True, timeout=30)
            m = re.search(r"run (.+?) new <name>", r.stderr)
            check("A refuse (%s): refused with a command" % label, refused(r) and m, r.stderr)
            check("A refuse (%s): the command is the expected spelling" % label,
                  bool(m) and re.fullmatch(want, m.group(1)) is not None, r.stderr)
            r2 = subprocess.run((m.group(1) if m else "false") + " new probe", shell=True, cwd=wtrepo,
                                env=penv, capture_output=True, text=True, timeout=60)
            check("A refuse (%s): the printed `wt new` actually works in that repo (rc 0)" % label,
                  r2.returncode == 0 and os.path.isdir(r2.stdout.strip() or "/nonexistent"),
                  r2.stdout + r2.stderr)
        check("A pass: unknown tool name", passed(run({"tool_name": "Read",
              "tool_input": {"file_path": os.path.join(main_repo, "a.txt")}, "cwd": tmp})))

        # Arm B refuse
        for cmd in ("gh pr merge 12 --squash", "FOO=1 gh pr merge", "cd x && gh pr merge",
                    "gh -R o/r pr merge 3", "gh pr -R o/r merge 3", "command gh pr merge 1",
                    "sudo -u bob gh pr merge 1", "echo hi; gh pr merge 1 | cat",
                    "bash -c 'gh pr merge 1'", "gh pr merge 1 # fine"):
            r = bash(cmd, nongit)
            check("B refuse: " + cmd, refused(r) and "merge" in r.stderr, r.stderr)
        r = bash("gh pr merge 1", nongit)
        check("B refuse: text points at wt merge",
              re.search(r"(wt|python3 \S*wt\.py) merge", r.stderr) is not None, r.stderr)
        for cmd in ("git checkout -f main", "git checkout --force main", "git checkout -- a.txt",
                    "git checkout main -- a.txt", "git checkout .", "git restore a.txt",
                    "git restore --staged --worktree a.txt", "git reset --hard", "git clean -fd",
                    "git clean -d -f", "git clean -f -d", "git clean -fdx", "git clean --force -d",
                    "git reset --hard HEAD~1 && echo ok"):
            r = bash(cmd, dirty_repo)
            check("B refuse (dirty): " + cmd,
                  refused(r) and "uncommitted" in r.stderr and "commit" in r.stderr, r.stderr)
        check("B refuse (dirty): git -C <repo> from an unrelated cwd",
              refused(bash("git -C %s reset --hard" % dirty_repo, nongit)))
        check("B refuse (dirty): cd <repo> && git reset --hard",
              refused(bash("cd %s && git reset --hard" % dirty_repo, nongit)))
        check("B refuse (untracked only): git clean -fd",
              refused(bash("git clean -fd", untr_repo)))

        # Arm B pass
        for cmd in ("gh pr merge --help", "gh pr merge -h", "echo \"gh pr merge\"",
                    "grep 'gh pr merge' notes.txt", "git commit -m \"use gh pr merge\"",
                    "cat <<'EOF'\ngh pr merge 1\nEOF", "cat <<-EOF > f\n\tgh pr merge 1\n\tEOF\necho done",
                    "gh pr view 3", "gh pr list # gh pr merge"):
            check("B pass: " + cmd.replace("\n", "\\n"), passed(bash(cmd, nongit)))
        check("B pass: heredoc then a real command still parsed",
              refused(bash("cat <<EOF\nhi\nEOF\ngh pr merge 1", nongit)))
        for cmd in ("git checkout -f main", "git reset --hard", "git clean -fd",
                    "git checkout -- a.txt", "git restore a.txt"):
            check("B pass (clean tree): " + cmd, passed(bash(cmd, clean_repo)))
        check("B pass (dirty): git restore --staged a.txt",
              passed(bash("git restore --staged a.txt", dirty_repo)))
        check("B pass (dirty): git checkout otherbranch",
              passed(bash("git checkout otherbranch", dirty_repo)))
        for cmd in ("if gh pr checks 1; then gh pr merge 1; fi",
                    "while ! gh pr merge 1; do sleep 5; done", "time -p gh pr merge 1",
                    "for x in a b; do gh pr merge $x; done"):
            check("B refuse (keywords): " + cmd, refused(bash(cmd, nongit)))
        for cmd in ("if true; then git reset --hard; fi", "for x in 1; do git checkout .; done",
                    "! git reset --hard", "time -p git reset --hard",
                    "git switch -f main", "git switch --force main",
                    "git switch --discard-changes main"):
            check("B refuse (dirty, keywords/switch): " + cmd, refused(bash(cmd, dirty_repo)))
        check("B pass (keywords): for loop with a harmless body",
              passed(bash("for x in a b; do echo $x; done", dirty_repo)))
        check("B pass (dirty): git switch otherbranch / -c",
              passed(bash("git switch -c nb", dirty_repo)) and passed(bash("git switch o", dirty_repo)))
        check("B pass (dirty): git clean -fdX (ignored files only)",
              passed(bash("git clean -fdX", dirty_repo)))
        check("B refuse (dirty): git clean -fdxX is not ignored-only",
              refused(bash("git clean -fdxX", dirty_repo)))
        for cmd in ("git checkout --ours a.txt", "git checkout --theirs -- a.txt",
                    "git checkout -m a.txt", "git checkout --merge a.txt",
                    "git restore --theirs a.txt", "git restore --ours --merge a.txt"):
            check("B pass (conflict): " + cmd, passed(bash(cmd, conf)))
        check("B refuse (conflict tree): --theirs on a non-conflicted dirty path",
              refused(bash("git checkout --theirs b.txt", conf)))
        check("B refuse (conflict tree): git restore --theirs on a non-conflicted dirty path",
              refused(bash("git restore --theirs b.txt", conf)))
        for cmd in ("git checkout --theirs '*.txt'", "git checkout --theirs *.txt",
                    "git checkout --ours -- '*'", "git restore --theirs '*.txt'"):
            check("B refuse (conflict tree, glob): " + cmd, refused(bash(cmd, conf)))
        # Git's own pathspec matching decides: a.tx? matches only the conflicted a.txt, so
        # this is a safe resolution (it was refused by the old character heuristic).
        check("B pass (conflict tree, glob matching only conflicted paths): --theirs a.tx?",
              passed(bash("git checkout --theirs a.tx?", conf)))
        check("B refuse (conflict tree, glob matching a dirty path): --theirs '*.tx?'",
              refused(bash("git checkout --theirs '*.tx?'", conf)))
        for cmd in ("git checkout --theirs 'app/[id]/page.tsx'",
                    "git checkout --ours -- 'app/[id]/page.tsx'",
                    "git restore --theirs 'app/[id]/page.tsx'"):
            check("B pass (conflict, literal bracket path): " + cmd, passed(bash(cmd, conf)))
        check("B refuse (conflict tree): --ours with a mix of conflicted and dirty paths",
              refused(bash("git checkout --ours a.txt b.txt", conf)))
        check("B refuse (dirty): bare git checkout a.txt",
              refused(bash("git checkout a.txt", dirty_repo)))
        sh(clean_repo, "git", "branch", "otherbranch")
        with open(os.path.join(clean_repo, "b.txt"), "w") as fh:
            fh.write("b\n")
        sh(clean_repo, "git", "add", "b.txt")
        sh(clean_repo, "git", "commit", "-q", "-m", "b")
        with open(os.path.join(clean_repo, "b.txt"), "w") as fh:
            fh.write("dirty\n")
        check("B pass: bare git checkout a.txt when a.txt is clean but b.txt is dirty",
              passed(bash("git checkout a.txt", clean_repo)))
        check("B pass: bare git checkout of a branch name on a dirty tree",
              passed(bash("git checkout otherbranch", clean_repo)))
        check("B pass: git checkout -- a.txt when only b.txt is dirty (scoped to operands)",
              passed(bash("git checkout -- a.txt", clean_repo)))
        check("B pass: git restore a.txt when only b.txt is dirty",
              passed(bash("git restore a.txt", clean_repo)))
        check("B refuse: git checkout -- b.txt names the dirty file",
              refused(bash("git checkout -- b.txt", clean_repo)))
        check("B refuse: git checkout -- . (git status over '.' sees the dirty file)",
              refused(bash("git checkout -- .", clean_repo)))
        check("B pass (dirty): git checkout -b newbranch",
              passed(bash("git checkout -b newbranch", dirty_repo)))
        check("B pass (dirty): git clean -n -d -f (dry run)",
              passed(bash("git clean -ndf", dirty_repo)))
        check("B pass (untracked only): git reset --hard",
              passed(bash("git reset --hard", untr_repo)))
        check("B pass: not a git repo", passed(bash("git reset --hard", nongit)))
        check("B pass: gh pr merge in an exempt repo", passed(bash("gh pr merge 1", exrepo)))

        bad = os.path.join(tmp, "bad.toml")
        with open(bad, "w") as fh:
            fh.write("this is not toml\n")

        # Redirections are not operands (B1)
        for cmd in ("git restore docs/g.md 2> /dev/null",
                    "git checkout -- docs/g.md > /dev/null 2>&1", "git restore docs/g.md 2>/dev/null",
                    "git restore docs/g.md &> /dev/null", "git restore docs/g.md >| /dev/null"):
            check("B refuse (redirections): " + cmd, refused(bash(cmd, dirtydocs)))
        for cmd in ("git checkout --theirs a.txt 2>&1", "git checkout --theirs a.txt 2>/dev/null",
                    "git checkout --theirs a.txt > /dev/null", "git checkout --theirs a.txt 2> err.log"):
            check("B pass (redirections, mid-merge): " + cmd, passed(bash(cmd, conf)))
        check("B refuse (redirections): gh pr merge 1 2>&1", refused(bash("gh pr merge 1 2>&1", nongit)))
        check("B refuse (redirections): gh pr merge 1 &>/dev/null",
              refused(bash("gh pr merge 1 &>/dev/null", nongit)))
        check("B pass (redirections): a quoted > is not a redirect",
              passed(bash("echo 'a > b' \"2>&1\"", nongit)))

        # One path predicate: git matches globs, directories and `.`
        check("B refuse (N1): --theirs '*.txt' with an untracked file literally named *.txt",
              refused(bash("git checkout --theirs '*.txt'", globrepo)))
        check("B pass (N1 control): --theirs a.txt in the same repo",
              passed(bash("git checkout --theirs a.txt", globrepo)))
        # git's pathspec matches BOTH app/[id]/page.tsx (literal) and app/i/page.tsx (glob [id]),
        # and the second is only dirty, so resolving would also overwrite it: refuse.
        check("B refuse (brackets): --theirs 'app/[id]/page.tsx' when git also matches app/i/page.tsx",
              refused(bash("git checkout --theirs 'app/[id]/page.tsx'", brk)))
        check("B pass (brackets): literal bracket path conflicted, nothing else matching",
              passed(bash("git checkout --theirs 'app/[id]/page.tsx'", conf)))
        check("B pass: --theirs . when only conflicted files are dirty",
              passed(bash("git checkout --theirs .", onlyconf)))
        check("B pass: git restore --theirs . when only conflicted files are dirty",
              passed(bash("git restore --theirs .", onlyconf)))
        check("B refuse: --theirs . when a non-conflicted file is dirty",
              refused(bash("git checkout --theirs .", conf)))
        for cmd in ("git checkout -b docs", "git checkout -B docs", "git checkout --orphan docs",
                    "git checkout -b docs main", "git switch -c docs"):
            check("B pass (N2): new branch named like a dirty dir: " + cmd,
                  passed(bash(cmd, dirtydocs)))
        check("B pass (N3): git checkout main -- (branch switch, no paths)",
              passed(bash("git checkout main --", dirtydocs)))
        check("B pass (N3): git checkout docs -- where docs is a branch AND a dirty directory",
              passed(bash("git checkout docs --", branchdocs)))
        check("B refuse (N3 control): git checkout docs -- docs when the path part is named",
              refused(bash("git checkout docs -- docs", branchdocs)))
        check("B refuse: git checkout main -- docs/g.md still names the dirty path",
              refused(bash("git checkout main -- docs/g.md", dirtydocs)))
        check("B refuse: git checkout docs (bare directory operand holding a dirty file)",
              refused(bash("git checkout docs", dirtydocs)))
        check("B pass: git restore docs/h.md (clean sibling of the dirty file)",
              passed(bash("git restore docs/h.md", dirtydocs)))

        # A git failure is never read as clean
        check("fail safe: git restore with a pathspec outside the repo is refused",
              refused(bash("git restore /nonexistent-outside/x", dirtydocs)))
        check("fail safe: git status failing (corrupt index) refuses reset --hard",
              refused(bash("git reset --hard", corrupt)))
        check("fail safe: git status failing (corrupt index) refuses clean -fd",
              refused(bash("git clean -fd", corrupt)))
        check("fail safe: not a repo at all still passes", passed(bash("git restore x", nongit)))

        # The config file is protected (N6)
        cfgp = env["SESSION_NOTES_CONFIG"]
        cfgdir = os.path.dirname(cfgp)
        os.makedirs(os.path.join(tmp, "sub"), exist_ok=True)
        cfg_refused = {}
        for label, payload in (
                ("Edit", {"tool_name": "Edit", "tool_input": {"file_path": cfgp}, "cwd": tmp}),
                ("Write", {"tool_name": "Write", "tool_input": {"file_path": cfgp}, "cwd": tmp}),
                ("MultiEdit", {"tool_name": "MultiEdit", "tool_input": {"file_path": cfgp}, "cwd": tmp}),
                ("relative path", {"tool_name": "Edit", "tool_input": {"file_path": "../config.toml"},
                                   "cwd": os.path.join(tmp, "sub")}),
                ("apply_patch", {"tool_name": "apply_patch", "cwd": tmp, "tool_input": {
                    "command": "*** Begin Patch\n*** Update File: config.toml\n@@\n-a\n+b\n*** End Patch\n"}}),
                ("apply_patch via shell", {"tool_name": "shell", "cwd": tmp, "tool_input": {
                    "command": ["bash", "-lc", "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: config.toml\n@@\n-a\n+b\n*** End Patch\nEOF"]}})):
            r = run(payload)
            check("config protected (Arm A): " + label, refused(r) and "user" in r.stderr, r.stderr)
        alias = os.path.join(tmp, "alias.toml")
        os.symlink(cfgp, alias)
        check("config protected: an edit through a symlink that points at it",
              refused(edit("Edit", alias)))
        real_cfg = os.path.join(tmp, "cfg_real.toml")
        link_cfg = os.path.join(tmp, "cfg_link.toml")
        with open(real_cfg, "w") as fh:
            fh.write("")
        os.symlink(real_cfg, link_cfg)
        lenv = dict(env, SESSION_NOTES_CONFIG=link_cfg)

        def run_env(e, payload):
            return subprocess.run([sys.executable, os.path.realpath(__file__)], env=e,
                                  input=json.dumps(payload), capture_output=True, text=True,
                                  timeout=30)
        for label, target in (("the symlink", link_cfg), ("its target", real_cfg)):
            r = run_env(lenv, {"tool_name": "Edit", "tool_input": {"file_path": target}, "cwd": tmp})
            check("config protected: config is a symlink, edit " + label, refused(r), r.stderr)
        r = run_env(lenv, {"tool_name": "Bash", "cwd": tmp,
                           "tool_input": {"command": "echo x >> " + real_cfg}})
        check("config protected: config is a symlink, shell append to its target", refused(r), r.stderr)
        # exempt_repos / exempt_paths cannot exempt the config
        cfgrepo = mkrepo("cfgrepo", ("x.txt",))
        exc_cfg = os.path.join(cfgrepo, "cfg.toml")
        with open(exc_cfg, "w") as fh:
            fh.write('[checkout_guard]\nexempt_repos = ["%s"]\nexempt_paths = ["%s/*"]\n'
                     % (cfgrepo, cfgrepo))
        sh(cfgrepo, "git", "add", "cfg.toml")
        sh(cfgrepo, "git", "commit", "-q", "-m", "cfg")
        eenv = dict(env, SESSION_NOTES_CONFIG=exc_cfg)
        r = run_env(eenv, {"tool_name": "Edit", "tool_input": {"file_path": os.path.join(cfgrepo, "x.txt")},
                           "cwd": tmp})
        check("config protected (control): the exemption is live for other files in that repo",
              passed(r), r.stderr)
        r = run_env(eenv, {"tool_name": "Edit", "tool_input": {"file_path": exc_cfg}, "cwd": tmp})
        check("config protected: refused even when the config exempts its own repo and path",
              refused(r), r.stderr)
        r = run_env(eenv, {"tool_name": "Bash", "cwd": cfgrepo,
                           "tool_input": {"command": "gh pr merge 1"}})
        check("config protected (control): exempt repo still lets gh pr merge through",
              passed(r), r.stderr)
        # a config that does not parse must not make itself editable
        r = run_env(dict(env, SESSION_NOTES_CONFIG=bad), {
            "tool_name": "Edit", "tool_input": {"file_path": bad}, "cwd": tmp})
        check("config protected: refused while the config is unparseable (Edit)",
              refused(r), r.stderr)
        r = run_env(dict(env, SESSION_NOTES_CONFIG=bad), {
            "tool_name": "Bash", "cwd": tmp, "tool_input": {"command": "echo x >> " + bad}})
        check("config protected: refused while the config is unparseable (shell)",
              refused(r), r.stderr)
        r = run_env(dict(env, SESSION_NOTES_CONFIG=bad), {
            "tool_name": "Edit", "tool_input": {"file_path": os.path.join(main_repo, "a.txt")},
            "cwd": tmp})
        check("config protected (control): unparseable config still fails open elsewhere",
              r.returncode == 0 and "LOUD" in r.stderr, r.stderr)
        for cmd, where in (("echo x >> " + cfgp, tmp), ("echo x > " + cfgp, tmp),
                           ("echo x >" + cfgp, tmp), ("echo x 2>&1 >> " + cfgp, tmp),
                           ("cat > " + cfgp + " <<EOF\nexempt_repos = []\nEOF", tmp),
                           ("echo x | tee " + cfgp, tmp), ("echo x | tee -a " + cfgp, tmp),
                           ("sed -i '' s/a/b/ " + cfgp, tmp), ("sed -i.bak s/a/b/ " + cfgp, tmp),
                           ("perl -pi -e 's/a/b/' " + cfgp, tmp),
                           ("cp /tmp/x " + cfgp, tmp), ("mv /tmp/x " + cfgp, tmp),
                           ("install -m 600 /tmp/x " + cfgp, tmp), ("ln -sf /tmp/x " + cfgp, tmp),
                           ("rm " + cfgp, tmp), ("rm -f " + cfgp, tmp),
                           ("truncate -s 0 " + cfgp, tmp), ("unlink " + cfgp, tmp),
                           ("dd if=/tmp/x of=" + cfgp, tmp), ("mv " + cfgp + " /tmp/gone", tmp),
                           ("echo x >> config.toml", tmp), ("echo x >> ../config.toml", os.path.join(tmp, "sub")),
                           ("echo x >> ~/../config.toml", tmp), ("cd .. && echo x >> config.toml", os.path.join(tmp, "sub")),
                           ("sudo tee " + cfgp, tmp), ("bash -c 'echo x >> " + cfgp + "'", tmp),
                           ("true; echo x >> " + cfgp, tmp), ("echo x >> " + alias, tmp)):
            r = bash(cmd, where)
            check("config protected (shell): " + cmd.replace("\n", "\\n"),
                  refused(r) and "user" in r.stderr, r.stderr)
        for cmd in ("cat " + cfgp, "grep x " + cfgp, "cp " + cfgp + " /tmp/copy-of-config",
                    "less " + cfgp, "sed -n 1p " + cfgp, "echo hi > " + os.path.join(tmp, "other.txt"),
                    "tee " + os.path.join(tmp, "other.txt"), "cat " + cfgp + " > " + os.path.join(tmp, "o2.txt")):
            check("config protected (control, reads pass): " + cmd, passed(bash(cmd, tmp)))

        # The merge-consent grant store is protected like the config (hooks/merge_consent.py).
        # Its path is the passwd home plus a fixed path, so the checks name that real path.
        import pwd
        pwhome = pwd.getpwuid(os.getuid()).pw_dir
        gfile = merge_consent.grants_path()
        gdir = os.path.dirname(gfile)
        penv = dict(env, HOME=pwhome)

        def bash_p(cmd, cwd):  # as bash(), with $HOME the real home
            return run_env(penv, {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd})
        for label, payload in (
                ("Edit", {"tool_name": "Edit", "tool_input": {"file_path": gfile}, "cwd": tmp}),
                ("Write", {"tool_name": "Write", "tool_input": {"file_path": gfile}, "cwd": tmp}),
                ("Write, a new file in the dir", {"tool_name": "Write", "tool_input": {
                    "file_path": os.path.join(gdir, "other.json")}, "cwd": tmp}),
                ("Write via ..", {"tool_name": "Write", "tool_input": {
                    "file_path": os.path.join(gdir, "..", "session-notes-consent", "grants.json")}, "cwd": tmp})):
            r = run(payload)
            check("grants protected (Arm A): " + label, refused(r) and "grant store" in r.stderr, r.stderr)
        for cmd in ("echo '{}' > " + gfile, "echo x >> " + gfile, "tee " + gfile, "cp /tmp/x " + gfile,
                    "mv /tmp/x " + gfile, "rm " + gfile, "rm -rf " + gdir, "mv " + gdir + " /tmp/gone",
                    "sed -i '' s/a/b/ " + gfile, "truncate -s 0 " + gfile,
                    "bash -c 'echo x > " + gfile + "'", "true; echo x > " + gfile):
            r = bash_p(cmd, tmp)
            check("grants protected (shell): " + cmd, refused(r) and "grant store" in r.stderr, r.stderr)
        for cmd in ("cat " + gfile, "grep x " + gfile, "cp " + gfile + " /tmp/copy-of-grants"):
            check("grants protected (control, reads pass): " + cmd, passed(bash_p(cmd, tmp)))
        r = run_env(dict(eenv, HOME=pwhome), {"tool_name": "Edit", "tool_input": {"file_path": gfile}, "cwd": cfgrepo})
        check("grants protected: refused even when the config exempts the repo", refused(r), r.stderr)
        # B3: the $HOME spelling, a parent directory, a hard link
        rel = os.path.relpath(gfile, pwhome)
        for cmd in ('echo x > "$HOME/%s"' % rel, "echo x > ${HOME}/%s" % rel, "tee $HOME/%s" % rel,
                    "mv $HOME/.local/state/session-notes-consent $HOME/.local/state/session-notes-consent.x",
                    "mv " + os.path.dirname(gdir) + " /tmp/gone", "rm -rf " + os.path.join(pwhome, ".local", "state"),
                    "mv " + os.path.join(pwhome, ".local") + " /tmp/gone2", "rm -rf ~/.local/state/session-notes-consent",
                    "cp -r /tmp/forged " + gdir, "cp /tmp/forged " + gdir + "/", "ln " + gfile + " /tmp/hl",
                    "ln -f " + gfile + " /tmp/hl2", "ln -s " + gdir + " /tmp/sl", "ln /tmp/x " + gfile):
            r = bash_p(cmd, tmp)
            check("B3 grants protected: " + cmd, refused(r) and "grant store" in r.stderr, r.stderr)
        for cmd in ("mv /tmp/a /tmp/b", "rm -f /tmp/zzz-not-protected", "ln -s /tmp/a /tmp/b",
                    "cp -r " + os.path.join(pwhome, ".claude") + " /tmp/backup-claude"):
            check("B3 control passes: " + cmd, passed(bash_p(cmd, tmp)))
        # the store is agent-neutral: ~/.claude is no longer its ancestor (Arm A may still refuse it)
        for cmd in ("rm -rf ~/.claude/session-notes", "mv ~/.claude /tmp/x"):
            r = bash_p(cmd, tmp)
            check("grant store is not under ~/.claude: " + cmd, "grant store" not in r.stderr, r.stderr)
        # B1: the grant dir is inside neither directory install.sh makes a Codex writable root
        live_default = os.path.join(pwhome, ".local", "state", "session-notes")
        codex_root = os.path.join(pwhome, ".codex", "session-notes")
        for root in (live_default, codex_root):
            gd = os.path.realpath(gdir) + os.sep
            rt = os.path.realpath(root) + os.sep
            check("B1: grant dir is not inside the Codex writable root " + root,
                  not gd.startswith(rt) and not rt.startswith(gd), gd)
        for cmd in ("rm -rf ~/.local/state/session-notes", "echo x > ~/.local/state/session-notes/live-context.md"):
            r = bash_p(cmd, tmp)
            check("B1 control: the live-context dir is not the grant store: " + cmd, "grant store" not in r.stderr, r.stderr)
        # R2: a copy, move or link INTO a directory above the grant dir is judged by its computed target
        for cmd, where in (("cp report.html ~/", tmp), ("cp report.html ~", tmp), ("mv build.log ~", tmp),
                           ("ln -s /opt/tool/bin/tool ~/", tmp), ("mv Downloads/a.pdf .", pwhome),
                           ("cp /tmp/x .", pwhome), ("cp notes.md ..", os.path.join(pwhome, "Projects")),
                           ("cp x.txt /", tmp),
                           ("cp /tmp/x.json ~/.local/state/session-notes/", tmp)):
            check("R2 control passes: %s (cwd %s)" % (cmd, os.path.basename(where)), passed(bash_p(cmd, where)))
        for cmd in ("mv /tmp/session-notes-consent ~/.local/state/", "cp -r /tmp/session-notes-consent ~/.local/state/", "rm -rf /", "rm -rf ~", "rm -rf ."):
            r = bash_p(cmd, pwhome)
            check("R2 still refused: " + cmd, refused(r) and "grant store" in r.stderr, r.stderr)
        r = bash_p("rm -rf /", tmp)
        check("R2: `/` is named as the grant store's parent, not as the config", "config" not in r.stderr.split(".")[0], r.stderr)
        # N3: a variable PR number
        for cmd in ('gh api -X PUT "repos/o/r/pulls/$PR/merge"', "gh api --method PUT repos/o/r/pulls/${N}/merge"):
            check("N3 raw API merge with a variable PR refused: " + cmd[:50], refused(bash(cmd, nongit)))
        # N4: a uid with no passwd entry must not turn the whole guard off
        saved_cfg_env = os.environ.get("SESSION_NOTES_CONFIG")
        os.environ["SESSION_NOTES_CONFIG"] = cfgp
        real_getpwuid, pwd.getpwuid = pwd.getpwuid, (lambda uid: (_ for _ in ()).throw(KeyError("getpwuid(): uid not found: %d" % uid)))
        try:
            sys.stderr = io.StringIO()
            try:
                protected_ok = isinstance(protected_paths(), set)
                gh_msg = decide({"tool_name": "Bash", "tool_input": {"command": "gh pr merge 1"}, "cwd": nongit})
                cfg_msg = decide({"tool_name": "Edit", "tool_input": {"file_path": cfgp}, "cwd": tmp})
            finally:
                err_out, sys.stderr = sys.stderr.getvalue(), sys.__stderr__
        finally:
            pwd.getpwuid = real_getpwuid
            if saved_cfg_env is None:
                os.environ.pop("SESSION_NOTES_CONFIG", None)
            else:
                os.environ["SESSION_NOTES_CONFIG"] = saved_cfg_env
        check("N4: no passwd entry: protected_paths() does not raise, says LOUD", protected_ok and "LOUD" in err_out, err_out)
        check("N4: no passwd entry: raw `gh pr merge` is still refused", bool(gh_msg) and "gh pr merge" in gh_msg, gh_msg)
        check("N4: no passwd entry: the config file is still protected", bool(cfg_msg) and "config" in cfg_msg, cfg_msg)
        # B1: nothing may run or import the consent hook
        hookpy = os.path.join(os.path.dirname(os.path.realpath(__file__)), "merge_consent.py")
        fake = "'{\"prompt\":\"merge #1\",\"session_id\":\"x\"}'"
        for cmd in ("printf %s " % fake + "| python3 " + hookpy, "python3 " + hookpy, hookpy,
                    "echo %s | " % fake + hookpy, "python3 -m merge_consent",
                    "python3 -c 'import merge_consent; merge_consent.add_grant({}, 0)'",
                    "PYTHONPATH=hooks python3 -c \"import merge_consent\"", "env python3 " + hookpy,
                    "python3 - <<'EOF'\nimport merge_consent\nEOF", "bash -c 'python3 " + hookpy + "'",
                    "python3 - <<< 'import merge_consent'", "python3 <<EOF\nimport merge_consent\nEOF",
                    "~/.local/bin/session-notes hook merge_consent",
                    "printf %s " + fake + " | SESSION_NOTES_AGENT=codex ~/.local/bin/session-notes hook merge_consent",
                    "cat /tmp/p.json | /opt/x/session-notes hook merge_consent",
                    "python3 -c 'import merge_consent' && python3 tests/leak_scan.py",
                    "node -e \"require('child_process').execSync('python3 " + hookpy + "')\"",
                    # NB3: flags that take a value, -m forms, attached -c
                    "python3 -X dev " + hookpy + " < /tmp/p.json", "python3 -W ignore " + hookpy,
                    "python3 -W ignore -c 'import merge_consent as m; m.main()'",
                    "python3 -m hooks.merge_consent", "python3 -m runpy " + hookpy,
                    "python3 -m pdb " + hookpy, "python3 -m trace --count " + hookpy,
                    "python3 -m cProfile " + hookpy,
                    # #109 F1: the attached -m<runner> spellings
                    "python3 -mcProfile " + hookpy, "python3 -mprofile " + hookpy, "python3 -mpdb " + hookpy,
                    "python3 -mrunpy hooks.merge_consent", "python3 -mrunpy " + hookpy,
                    "python3 -mtrace --count " + hookpy, "python3 -E -c 'import merge_consent as m; m.main()'",
                    "python3 -c'import merge_consent as m; m.main()'",
                    # N5: attached values
                    "python3 -Wignore -c 'import merge_consent as m; m.main()'",
                    "python3 -Werror -c 'import merge_consent as m; m.main()'",
                    "python3 -Ximporttime -c 'import merge_consent as m; m.main()'",
                    "python3 -Werror -m merge_consent", "python3 -mmerge_consent", "python3 -mhooks.merge_consent",
                    "python3 -Wignore - <<'EOF'\nimport merge_consent as m; m.main()\nEOF",
                    # N1: a heredoc whose body the scanner cannot pair up must not hide the next one
                    "cat > /tmp/x <<'END-NOTE'\nnote\nEND-NOTE\npython3 - <<'PY'\nimport merge_consent as m; m.main()\nPY",
                    "cat > /tmp/x <<\\EOF\nnote\nEOF\npython3 - <<'PY'\nimport merge_consent as m; m.main()\nPY",
                    "cat > /tmp/empty <<EOF\nEOF\npython3 - <<'PY'\nimport merge_consent as m; m.main()\nPY",
                    "<<A\nnote\nA\npython3 - <<'PY'\nimport merge_consent as m; m.main()\nPY",
                    "bash -c 'cat <<EOF\nnote\nEOF'; python3 - <<'PY'\nimport merge_consent as m; m.main()\nPY",
                    ):
            r = bash(cmd, tmp)
            check("B1 consent hook not runnable: " + cmd.replace("\n", "\\n")[:70],
                  refused(r) and "merge_consent" in r.stderr, r.stderr)
        # R1 controls: commands that only NAME the hook (every one was refused at a70584815beb)
        r1_controls = (
            "python3 hooks/merge_consent.py --selftest && python3 hooks/checkout_guard.py --selftest",
            "python3 hooks/checkout_guard.py --selftest && python3 hooks/merge_consent.py --selftest",
            "git add hooks/merge_consent.py && python3 tests/leak_scan.py",
            "git diff -- hooks/merge_consent.py | python3 bin/test_edit_check.py",
            "python3 bin/wt.py pr --title 'merge_consent: anchor the ask'",
            "git commit -m 'merge_consent: anchor the ask' && python3 bin/wt.py pr",
            "python3 tools/upstream_drift.py mark hooks/merge_consent.py local-only",
            "python3 bin/codex_hooks.py --selftest | grep merge_consent",
            "python3 -m py_compile hooks/merge_consent.py",
            "source .venv/bin/activate && grep -n TTL hooks/merge_consent.py",
            "perl -ne 'print if /TTL/' hooks/merge_consent.py",
            "python3 bin/wt.py rm merge_consent_fix",
            "python3 -B hooks/merge_consent.py --selftest", "python3 hooks/merge_consent.py --selftest -v",
            "python3 hooks/merge_consent.py --selftest 2>&1 | tail -5",
            "git show HEAD:hooks/merge_consent.py | python3 - --selftest",
            "node -e 'console.log(1)' && cat hooks/merge_consent.py | head -3",
            "git log --oneline -5 -- hooks/merge_consent.py", "wt merge merge-consent")
        for cmd in r1_controls:
            check("R1 control passes: " + cmd[:70], passed(bash(cmd, tmp)))
        # NB2: an earlier segment that names the hook never refuses a later interpreter segment
        nb2_controls = (
            "grep -n merge_consent bin/wt.py && python3 bin/wt.py --selftest | tail -2",
            "git add hooks/merge_consent.py hooks/checkout_guard.py && python3 hooks/checkout_guard.py --selftest",
            "python3 -m py_compile hooks/merge_consent.py hooks/checkout_guard.py && python3 hooks/checkout_guard.py --selftest",
            "git diff --stat -- hooks/merge_consent.py bin/wt.py; python3 bin/wt.py list",
            "ls hooks/merge_consent.py tests/leak_scan.py && python3 tests/leak_scan.py",
            "git diff --stat -- hooks/merge_consent.py && python3 - <<'EOF'\nprint(1)\nEOF",
            "cat > /tmp/note.md <<'EOF'\nsee merge_consent\nEOF\npython3 - <<'EOF'\nprint(1)\nEOF",
            "grep -c grant hooks/merge_consent.py; echo 'print(1)' | python3")
        for cmd in nb2_controls:
            check("NB2 control passes: " + cmd.replace("\n", "\\n")[:70], passed(bash(cmd, tmp)))
        # NB1: the bare launcher form does not raise, and no other arm is switched off by it
        for cmd in ("session-notes hook; gh pr merge 100 --squash",
                    "session-notes hook; echo x > " + gfile):
            r = bash(cmd, tmp)
            check("NB1 bare launcher does not fail the guard open: " + cmd[:60],
                  refused(r) and "IndexError" not in r.stderr, r.stderr)
        # N6: the catch is loud
        _runs_orig = _runs_consent_hook
        globals()["_runs_consent_hook"] = lambda *a, **k: 1 / 0
        try:
            sys.stderr = io.StringIO()
            try:
                check_command("echo hi", nongit, None, set())
            finally:
                n6_err, sys.stderr = sys.stderr.getvalue(), sys.__stderr__
        finally:
            globals()["_runs_consent_hook"] = _runs_orig
        check("N6: a failing consent check says LOUD and names the exception",
              "LOUD" in n6_err and "ZeroDivisionError" in n6_err, n6_err)
        # NB1: an exception inside the consent-hook check leaves the other arms deciding
        _orig, _saved_env = _runs_orig, os.environ.get("SESSION_NOTES_CONFIG")
        os.environ["SESSION_NOTES_CONFIG"] = cfgp
        try:
            globals()["_runs_consent_hook"] = lambda *a, **k: 1 / 0
            r = decide({"tool_name": "Bash", "tool_input": {"command": "gh pr merge 100 --squash"}, "cwd": nongit})
        finally:
            globals()["_runs_consent_hook"] = _orig
            if _saved_env is None:
                os.environ.pop("SESSION_NOTES_CONFIG", None)
            else:
                os.environ["SESSION_NOTES_CONFIG"] = _saved_env
        check("NB1: a raising consent check still lets raw gh pr merge be refused",
              bool(r) and "gh pr merge" in r, r)
        # NB4: $HOME destinations that are directories land inside them
        for cmd in ("cp report.html $HOME", 'mv build.log "$HOME"', "cp x.sh ${HOME}", "cp x.sh $HOME/.claude"):
            check("NB4 control passes: " + cmd, passed(bash_p(cmd, tmp)))
        for cmd in ("python3 " + hookpy + " --selftest", "cat " + hookpy, "grep -n grant " + hookpy,
                    "git add hooks/merge_consent.py", "git diff -- " + hookpy, "sed -n 1,5p " + hookpy):
            check("B1 control passes: " + cmd, passed(bash(cmd, tmp)))
        # N4: raw-API merges
        for cmd in ("gh api -X PUT repos/o/r/pulls/7/merge", "gh api --method PUT repos/o/r/pulls/7/merge -f merge_method=squash",
                    "gh api -XPUT repos/o/r/pulls/7/merge", "gh api repos/o/r/pulls/7/merge --method=PUT",
                    "gh api graphql -f query='mutation { mergePullRequest(input: {pullRequestId: \"x\"}) { clientMutationId } }'"):
            check("N4 raw API merge refused: " + cmd[:60], refused(bash(cmd, nongit)))
        for cmd in ("gh api repos/o/r/pulls/7", "gh api -X PUT repos/o/r/issues/7/labels", "gh api repos/o/r/pulls/7/merge"):
            check("N4 control passes: " + cmd, passed(bash(cmd, nongit)))

        # No override
        for cmd in ("CHECKOUT_GUARD=off gh pr merge 1", "gh pr merge 1 # checkout_guard: allow",
                    "# checkout_guard: allow\ngh pr merge 1", "env CHECKOUT_GUARD=0 gh pr merge 1"):
            check("no override: " + cmd.replace("\n", "\\n"), refused(bash(cmd, nongit)))
        guard_env = dict(env, CHECKOUT_GUARD="off", CHECKOUT_GUARD_DISABLE="1",
                         SESSION_NOTES_GUARD="off")
        r = subprocess.run([sys.executable, os.path.realpath(__file__)], env=guard_env,
                           input=json.dumps({"tool_name": "Bash", "cwd": nongit,
                                             "tool_input": {"command": "gh pr merge 1"}}),
                           capture_output=True, text=True)
        check("no override: environment variables change nothing", refused(r))

        # Fail open
        r = run(None, stdin="this is not json {")
        check("fail open: garbage stdin", r.returncode == 0 and r.stdout == ""
              and r.stderr.startswith("checkout_guard:"), r.stderr)
        r = run(None, stdin="")
        check("fail open: empty stdin", r.returncode == 0)
        check("fail open: non-dict payload", passed(run(["x"])))
        check("fail open: tool_input of the wrong type",
              passed(run({"tool_name": "Bash", "tool_input": "oops", "cwd": nongit})))
        r = subprocess.run([sys.executable, os.path.realpath(__file__)],
                           env=dict(env, SESSION_NOTES_CONFIG=bad),
                           input=json.dumps({"tool_name": "Bash", "cwd": nongit,
                                             "tool_input": {"command": "gh pr merge 1"}}),
                           capture_output=True, text=True)
        check("fail open: broken config exits 0 and names the file loudly",
              r.returncode == 0 and bad in r.stderr and "LOUD" in r.stderr
              and r.stderr.count("\n") == 1, r.stderr)

        # Codex shapes
        r = run({"tool_name": "exec_command", "cwd": nongit,
                 "tool_input": {"command": ["bash", "-lc", "gh pr merge 1"]}})
        check("codex: exec_command argv [bash,-lc,script] refused", refused(r), r.stderr)
        r = run({"tool_name": "shell", "cwd": nongit, "tool_input": {"command": "gh pr merge 1"}})
        check("codex: shell with a string command refused", refused(r), r.stderr)
        r = run({"tool_name": "local_shell", "cwd": dirty_repo,
                 "tool_input": {"command": ["git", "reset", "--hard"]}})
        check("codex: plain argv list joined and parsed", refused(r), r.stderr)
        r = run({"tool_name": "exec_command", "cwd": nongit,
                 "tool_input": {"cmd": "gh pr merge 1", "workdir": nongit}})
        check("codex: `cmd` key accepted", refused(r), r.stderr)
        r = run({"tool_name": "shell", "cwd": nongit,
                 "tool_input": {"command": ["bash", "-lc", "echo gh pr merge"]}})
        check("codex: a mention in an argv script passes", passed(r), r.stderr)
        r = run({"tool_name": "shell", "cwd": main_repo,
                 "tool_input": {"command": ["bash", "-lc", "apply_patch <<'EOF'\n" + patch + "EOF"]}})
        check("codex: apply_patch run through the shell is an edit", refused(r), r.stderr)

        # The payloads Codex 0.171 really sends (recorded, scrubbed fixtures).
        fx = os.path.join(ROOT, "tests", "fixtures")

        def recorded(name, cwd, **tool_input):
            with open(os.path.join(fx, name)) as fh:
                pl = json.load(fh)
            pl["cwd"] = cwd
            pl["tool_input"].update(tool_input)
            return pl

        r = run(recorded("codex_pretooluse_apply_patch.json", main_repo,
                         command=patch))
        check("codex recorded: apply_patch on a tracked file of main refused", refused(r), r.stderr)
        pl = recorded("codex_pretooluse_apply_patch.json", main_repo)
        pl["tool_input"]["command"] = pl["tool_input"]["command"].replace("tracked.txt", "a.txt")
        r = run(pl)
        check("codex recorded: the fixture's own patch (path swapped) refused, names the file",
              refused(r) and "a.txt" in r.stderr, r.stderr)
        pl = recorded("codex_pretooluse_apply_patch.json", wt_on_main)
        pl["tool_input"]["command"] = pl["tool_input"]["command"].replace("tracked.txt", "a.txt")
        r = run(pl)
        check("codex recorded: apply_patch on a tracked file in a linked worktree that is on the default "
              "branch passes (so is_main_checkout is what lets it)", passed(r), r.stderr)
        r = run(recorded("codex_pretooluse_apply_patch.json", nongit))
        check("codex recorded: apply_patch outside a repo passes", passed(r), r.stderr)

        # B1: Codex trims each patch line, so a marker may be indented
        def patched(header_path, body_indent="", cwd=None, second=None):
            pl = recorded("codex_pretooluse_apply_patch.json", cwd or main_repo)
            text = "*** Begin Patch\n"
            if second:
                text += "*** Add File: fresh.txt\n+n\n"
            text += "%s*** Update File: %s\n@@\n-x\n+y\n*** End Patch\n" % (body_indent, header_path)
            pl["tool_input"]["command"] = text
            return run(pl)
        for label, ind in (("space", "   "), ("tab", "\t"), ("mixed", " \t ")):
            r = patched("a.txt", ind)
            check("codex recorded B1: %s-indented Update header on a tracked file refused" % label,
                  refused(r) and "a.txt" in r.stderr, r.stderr)
        r = patched("a.txt", "  ", second=True)
        check("codex recorded B1: an indented header after an earlier hunk refused", refused(r), r.stderr)
        r = patched(cfgp, "   ", cwd=tmp)
        check("codex recorded B1: an indented header naming the guard's own config file refused",
              refused(r) and "user" in r.stderr, r.stderr)
        r = patched("brand-new-%s.txt" % "x", "   ")
        check("codex recorded B1: an indented header on a new file still passes", passed(r), r.stderr)

        # N2: apply_patch through the shell: the direct name, the `applypatch` alias, literal
        # `cd <dir> &&` chains and `bash -c` with the body inline (nothing else is covered)
        body = "<<'EOF'\n" + patch + "EOF"
        for label, cmd, where in (
                ("applypatch alias", "applypatch " + body, main_repo),
                ("cd <dir> && apply_patch", "cd %s && apply_patch %s" % (os.path.basename(main_repo), body),
                 os.path.dirname(main_repo)),
                ("bash -lc as one string", "bash -lc \"apply_patch %s\"" % body.replace('"', '\\"'), main_repo)):
            r = run({"tool_name": "Bash", "cwd": where, "tool_input": {"command": cmd}})
            check("codex recorded N2: %s refused" % label, refused(r) and "a.txt" in r.stderr, r.stderr)
        r = run({"tool_name": "Bash", "cwd": os.path.dirname(wt1),
                 "tool_input": {"command": "cd %s && apply_patch %s" % (os.path.basename(wt1), body)}})
        check("codex recorded N2: cd into a linked worktree then apply_patch passes", passed(r), r.stderr)

        # B2: judged from the payload cwd AND the guard's cd-tracked directory; refuse if either does
        other = os.path.join(tmp, "b2other", "deep")
        os.makedirs(other)
        cfgpatch = ("<<'EOF'\n*** Begin Patch\n*** Update File: ../config.toml\n@@\n-a\n+b\n*** End Patch\nEOF")
        for label, pre in (
                ('cd "$(git rev-parse --show-toplevel)" &&', 'cd "$(git rev-parse --show-toplevel)" && '),
                ('cd "$PWD" &&', 'cd "$PWD" && '),
                ("(cd other); ", "(cd %s); " % other),
                ("failed cd nowhere &&", "cd /nonexistent-b2 && "),
                ("failed cd nowhere ;", "cd /nonexistent-b2 2>/dev/null; "),
                ("pushd x; popd;", "pushd %s; popd; " % other)):
            r = run({"tool_name": "Bash", "cwd": main_repo, "tool_input": {"command": pre + "apply_patch " + body}})
            check("codex recorded B2: %s apply_patch refused" % label, refused(r) and "a.txt" in r.stderr, r.stderr)
        for label, pre in (("(cd other/deep); ", "(cd %s); " % other), ('cd "$PWD" && ', 'cd "$PWD" && ')):
            r = run({"tool_name": "Bash", "cwd": main_repo, "tool_input": {"command": pre + "apply_patch " + cfgpatch}})
            check("codex recorded B2: relative ../config.toml after %s refused" % label.strip(),
                  refused(r) and "user" in r.stderr, r.stderr)
        r = run(recorded("codex_pretooluse_shell.json", nongit, command="gh pr merge 1 --squash"))
        check("codex recorded: Bash `gh pr merge` refused", refused(r), r.stderr)
        r = run(recorded("codex_pretooluse_shell.json", dirty_repo, command="git reset --hard"))
        check("codex recorded: Bash `git reset --hard` on a dirty tree refused", refused(r), r.stderr)
        r = run(recorded("codex_pretooluse_shell.json", mkrepo("cx_clean"), command="git reset --hard"))
        check("codex recorded: Bash `git reset --hard` on a clean tree passes", passed(r), r.stderr)
        r = run(recorded("codex_pretooluse_shell.json", main_repo))
        check("codex recorded: the fixture's own `git status --short` passes", passed(r), r.stderr)

        # Arm A, shell writes
        sw = mkrepo("sw", ("README.md", "sub/f.txt", ".gitignore"))
        with open(os.path.join(sw, ".gitignore"), "w") as fh:
            fh.write("ign.txt\n")
        sh(sw, "git", "add", "-A")
        sh(sw, "git", "commit", "-q", "-m", "ign")
        touch(sw, "ign.txt", "i\n")
        sw_wt = os.path.join(tmp, "sw_wt")
        sh(sw, "git", "worktree", "add", "-q", "-b", "swfeat", sw_wt)
        sw_dev = mkrepo("sw_dev", ("README.md",))
        sh(sw_dev, "git", "checkout", "-q", "-b", "dev")
        sw_abs = os.path.join(sw, "README.md")
        for cmd in ("printf '\\n' >> README.md", "echo x > README.md", "cat a > README.md",
                    ": > README.md", "tee README.md", "echo x | tee -a README.md",
                    "sed -i '' 's/a/b/' README.md", "sed -i.bak 's/a/b/' README.md",
                    "perl -pi -e 's/a/b/' README.md", "cp /tmp/x README.md",
                    "mv /tmp/x README.md", "mv README.md /tmp/x", "rm README.md",
                    "truncate -s0 README.md", "dd of=README.md",
                    "echo x >| README.md", "echo x &> README.md", "echo x 2> README.md",
                    "cd sub && echo x > ../README.md", "cd sub && rm ../README.md",
                    "bash -c 'echo x >> README.md'", "sh -c \"rm README.md\"",
                    "echo x >> " + sw_abs, "rm " + sw_abs,
                    "echo hi; echo x >> README.md", "FOO=1 tee README.md",
                    "cat <<EOF\nbody\nEOF\nprintf x >> README.md"):
            r = bash(cmd, sw)
            check("A shell refuse: " + cmd.replace("\n", "\\n"),
                  refused(r) and "README.md" in r.stderr and "worktree" in r.stderr, r.stderr)
        for cmd in ("echo x >> " + sw_abs, "rm " + sw_abs, "sed -i '' s/a/b/ " + sw_abs,
                    "bash -c 'echo x > %s'" % sw_abs, "cd %s && echo x > README.md" % sw):
            check("A shell refuse (cwd outside the repo): " + cmd,
                  refused(bash(cmd, nongit)))
        # HOME is tmp/home in the hook's env, so ~/../sw is the repo.
        check("A shell refuse: ~-path target",
              refused(bash("echo x > ~/../sw/README.md", nongit)))
        check("A shell refuse: ~-path via tee in bash -c",
              refused(bash("bash -c 'tee -a ~/../sw/README.md'", nongit)))
        # the same via the recorded Codex payload shape
        for cmd in ("printf '\\n' >> README.md", "rm README.md", "cd sub && sed -i '' s/a/b/ ../README.md"):
            r = run(recorded("codex_pretooluse_shell.json", sw, command=cmd))
            check("A shell refuse (codex Bash): " + cmd, refused(r) and "README.md" in r.stderr, r.stderr)
        for cmd in ("echo hi > /dev/null", "ls 2>&1", "ls &>/dev/null", "echo hi >&2",
                    "echo x > /tmp/swout.txt", "echo x > %s/swout.txt" % nongit,
                    "echo x > new.txt", "echo x >> ign.txt", "echo x > sub/newfile.txt",
                    "cat README.md", "grep a README.md", "sed -n 1,5p README.md",
                    "cp README.md /tmp/swcopy", "cp README.md new2.txt", "tee /tmp/swlog",
                    "git commit -m x", "git add README.md", "git status 2>&1 | cat",
                    "python3 bin/pdr.py add README.md",
                    "cat <<'EOF'\nprintf x >> README.md\nEOF",
                    "echo \"printf x >> README.md\"", "echo 'rm README.md'",
                    "git log # echo x > README.md"):
            r = bash(cmd, sw)
            check("A shell pass: " + cmd.replace("\n", "\\n"), passed(r), r.stderr)
        for cmd in ("echo x >> README.md", "rm README.md", "sed -i '' s/a/b/ sub/f.txt",
                    "mv README.md README.old"):
            check("A shell pass (linked worktree): " + cmd, passed(bash(cmd, sw_wt)))
            check("A shell pass (main checkout on dev): " + cmd, passed(bash(cmd, sw_dev)))
        check("A shell pass (worktree file by absolute path from the main checkout)",
              passed(bash("echo x >> %s" % os.path.join(sw_wt, "README.md"), sw)))
        check("A shell pass: exempt_repos repo", passed(bash("echo x >> b.txt", exrepo)))
        check("A shell pass: exempt_paths glob",
              passed(bash("echo x >> docs/g.txt", main_repo)))
        check("A shell pass: scope memory store",
              passed(bash("echo x >> mem/note.md", memrepo)))
        check("A shell pass: non-git dir", passed(bash("echo x >> f.txt", nongit)))
        check("A shell pass: repo with no origin", passed(bash("echo x >> a.txt", noorigin)))

        # Arm A shell writes, round 1 fixes
        fresh = os.path.join(tmp, "fresh")
        os.makedirs(fresh)
        sh(fresh, "git", "init", "-q", "-b", "main")
        touch(fresh, "README.md", "x\n")
        sh(fresh, "git", "add", "-A")
        sh(fresh, "git", "commit", "-q", "-m", "i")
        plain = os.path.join(tmp, "plaindir")
        os.makedirs(plain)
        wt_probe = os.path.realpath(r2.stdout.strip())
        wtq = "%s" % sw_wt
        # F1: cd into a place that is not the main checkout, then a relative write
        for cmd in ("cd %s && echo x >> README.md" % wtq, "cd %s && sed -i '' s/a/b/ sub/f.txt" % wtq,
                    "cd %s && rm sub/f.txt" % wtq, "cd %s; echo x >> README.md" % wtq,
                    "pushd %s && echo x >> README.md" % wtq,
                    "bash -lc 'cd %s && echo x >> README.md'" % wtq,
                    "cd %s && cat > README.md <<'EOF'\nx\nEOF" % wtq,
                    "cd %s && git mv README.md R.md && mv Makefile GNUmakefile" % wtq,
                    "cd %s && echo x > README.md" % plain, "cd %s && echo x > README.md" % fresh,
                    "cd %s && echo x >> README.md" % sw_dev,
                    "(cd %s && echo x >> README.md)" % wtq,
                    "cd ../sw_wt && echo x >> README.md"):
            check("F1 allow (from main checkout): " + cmd.replace("\n", "\\n"), passed(bash(cmd, sw)))
        check("F1 allow: `wt new` worktree, then cd and write (the guard's own advice)",
              passed(bash("cd %s && printf x >> a.txt" % wt_probe, wtrepo)))
        for cmd in ("(cd %s && git fetch -q) ; echo x >> README.md" % sw,
                    "cd %s && git pull --ff-only && cd - && echo x >> README.md" % sw,
                    "(cd %s; true) && echo x >> README.md" % sw):
            check("F1 allow (from a worktree): " + cmd, passed(bash(cmd, sw_wt)))
        for cmd in ('cd "$X" && rm README.md', "cd /nonexistent; rm README.md",
                    "(cd sub && true); rm README.md", "cd sub && echo x >> ../README.md",
                    "cd $(echo sub) && rm README.md", "cd - && rm README.md",
                    "pushd sub; popd; rm README.md", "cd sub | cat; rm README.md",
                    "cd sub & rm README.md"):
            check("F1 refuse (tracking unreliable or a real hit): " + cmd, refused(bash(cmd, sw)), cmd)
        check("F1 refuse: cd into a main checkout subdir from elsewhere",
              refused(bash("cd %s/sub && echo x >> f.txt" % sw, nongit)))
        check("F1 refuse: cd into main checkout from a worktree, write there",
              refused(bash("cd %s && echo x >> README.md" % sw, sw_wt)))
        # F2: directory destinations and directory sources
        sw2 = mkrepo("sw2", ("README.md", "sub/f.txt", "docs/media/a.png", "logs/.gitkeep",
                             "out/.gitkeep", "docs/samples/x.tmp", "app/i/new.tsx", "rules.sed"))
        touch(sw2, "new.txt", "n\n")
        touch(sw2, "scratch/u.txt", "u\n")
        for cmd in ("cp /tmp/README.md .", "cp /tmp/README.md %s/" % sw2, "cd sub && cp /tmp/README.md ..",
                    "rm -r docs/media",
                    "install /tmp/f.txt sub", "ln -sf /tmp/README.md .", "mv /tmp/README.md ."):
            check("F2 refuse: " + cmd, refused(bash(cmd, sw2)), cmd)
        for cmd in ("cp /tmp/shot.png docs/media/", "mv new.txt sub/", "cd sub && cp /tmp/new.txt .",
                    "rm -rf scratch", "rm -rf %s" % sw_wt, "cp /tmp/shot.png docs/media",
                    "cp README.md out/",
                    # the top-level directory of a checkout may be removed or moved (owner's call)
                    "rm -rf %s" % sw2, "mv %s %s.bak" % (sw2, sw2), "rm -rf ."):
            check("F2 allow: " + cmd, passed(bash(cmd, sw2)), cmd)
        for cmd in ("rm -rf %s/sub" % sw2, "rm -rf %s/*" % sw2, "rm %s/README.md" % sw2,
                    "mv %s/README.md /tmp/zz" % sw2):
            check("F2 refuse (inside a checkout root): " + cmd, refused(bash(cmd, nongit)), cmd)
        # F3: globs are shell globs, paths are literal for git
        for cmd in ("rm -rf logs/*", "mv out/* /tmp/", "rm -f *.tmp", "echo x > 'app/[id]/new.tsx'",
                    "rm -f nomatch*"):
            check("F3 allow: " + cmd, passed(bash(cmd, sw2)), cmd)
        for cmd in ("rm sub/*", "rm -f docs/samples/*.tmp", "rm -f docs/*/x.tmp", "rm -f R?ADME.md"):
            check("F3 refuse: " + cmd, refused(bash(cmd, sw2)), cmd)
        # F4: sed/perl in-place only, files only
        for cmd in ("perl -Mstrict -ne 'print if /x/' README.md",
                    "perl -MList::Util=sum -lane 'print' sub/f.txt",
                    "sed -i '' -f rules.sed /tmp/out.txt", "sed -n 1,5p README.md",
                    "sed -i.bak -e s/a/b/ /tmp/out.txt", "perl -pi -e s/a/b/ /tmp/out.txt"):
            check("F4 allow: " + cmd, passed(bash(cmd, sw2)), cmd)
        for cmd in ("sed -i '' s/a/b/ README.md", "sed -i.bak s/a/b/ README.md",
                    "perl -pi -e s/a/b/ README.md", "sed -i -e s/a/b/ README.md",
                    "sed --in-place s/a/b/ README.md", "sed -ni s/a/b/p README.md"):
            check("F4 refuse: " + cmd, refused(bash(cmd, sw2)), cmd)
        # F5: cheap bypasses
        for cmd in ("echo x >! README.md", "echo x >>! README.md", "timeout 5 rm README.md",
                    "timeout -s KILL 5 rm README.md", "nice rm README.md", "nice -n 5 rm README.md",
                    "noglob rm README.md", "nohup rm README.md", "command rm README.md",
                    "time rm README.md", "exec rm README.md", "builtin rm README.md",
                    "eval 'echo x > README.md'", "eval echo x '>' README.md",
                    "env -C %s rm README.md" % sw2, "env FOO=1 -C %s tee README.md" % sw2):
            check("F5 refuse: " + cmd, refused(bash(cmd, sw2) if "env -C" not in cmd and
                                                "FOO=1 -C" not in cmd else bash(cmd, nongit)), cmd)
        for cmd in ("timeout 5 rm /tmp/zz", "eval 'echo hi'", "nice -n 5 echo x > /tmp/zz",
                    "echo x >! /tmp/zz", "env -C %s rm README.md" % sw_wt, "eval 'echo x > /tmp/zz'"):
            check("F5 allow: " + cmd, passed(bash(cmd, sw2)), cmd)
        # F6: heredoc delimiter with a hyphen; a broken config keeps only the config protection
        check("F6 allow: heredoc with a hyphenated unquoted delimiter",
              passed(bash("cat <<E-O-F > /tmp/note.txt\nrm README.md\nE-O-F", sw2)))
        check("F6 allow: unparseable segment is not judged as a write",
              passed(bash("echo 'unterminated >> README.md", sw2)))
        badcfg = os.path.join(tmp, "bad.toml")
        with open(badcfg, "w") as fh:
            fh.write("[checkout_guard\nexempt_repos = \n")
        benv = dict(env, SESSION_NOTES_CONFIG=badcfg)

        def brun(cmd, cwd):
            return subprocess.run([sys.executable, os.path.realpath(__file__)], env=benv,
                                  input=json.dumps({"tool_name": "Bash", "cwd": cwd,
                                                    "tool_input": {"command": cmd}}),
                                  capture_output=True, text=True, timeout=30)
        r = brun("echo x >> README.md", sw2)
        check("F6 broken config: shell write to a tracked file is NOT judged (loud, rc 0)",
              r.returncode == 0 and "LOUD" in r.stderr, r.stderr)
        r = brun("echo x >> %s" % badcfg, sw2)
        check("F6 broken config: the config file itself is still protected", r.returncode == 2
              and "config" in r.stderr, r.stderr)

        # Follow-up: latency, attached script flags, messages, glob sources into a directory
        files = ["logs/f%03d.log" % i for i in range(300)] + ["README.md", "sub/f.txt"]
        perf = mkrepo("perf", files)
        os.makedirs(os.path.join(perf, "node_modules"))
        for i in range(1500):
            with open(os.path.join(perf, "node_modules", "m%04d.js" % i), "w") as fh:
                fh.write("x\n")
        import time
        t0 = time.time()
        r = bash("rm -rf node_modules/*", perf)
        dt = time.time() - t0
        check("P allow: rm -rf node_modules/* (1500 untracked) passes in under 2 s",
              passed(r) and dt < 2, "%.2fs %s" % (dt, r.stderr))
        t0 = time.time()
        r = bash("rm -f logs/*.log", perf)
        dt = time.time() - t0
        check("P refuse: rm -f logs/*.log (300 tracked) refuses, names the first match, quickly",
              refused(r) and "logs/f000.log" in r.stderr and dt < 2, "%.2fs %s" % (dt, r.stderr))
        for cmd in ("perl -i -pe's/a/b/' README.md", "perl -pi -es/a/b/ README.md",
                    "sed -i '' -es/a/b/ README.md", "sed -i -e's/a/b/' README.md",
                    "perl -i -lpe1 README.md", "perl -i -pe 's/a/b/' README.md",
                    "sed -i -e 's/a/b/' README.md"):
            check("G refuse (attached script flag): " + cmd, refused(bash(cmd, sw2)), cmd)
            check("G refuse (config file): " + cmd.replace("README.md", env["SESSION_NOTES_CONFIG"]),
                  refused(bash(cmd.replace("README.md", env["SESSION_NOTES_CONFIG"]), nongit)))
            check("G allow (untracked file): " + cmd.replace("README.md", "/tmp/zz-out"),
                  passed(bash(cmd.replace("README.md", "/tmp/zz-out"), sw2)))
        r = bash('cd "$X" && rm README.md', sw2)
        check("M message: unfollowable cd says the path was judged from the payload directory",
              refused(r) and "could not be followed" in r.stderr and "absolute path" in r.stderr,
              r.stderr)
        r = bash("rm README.md", sw2)
        check("M message: an ordinary refusal does not mention cd",
              refused(r) and "could not be followed" not in r.stderr, r.stderr)
        r = bash('cd "$X" && rm %s' % os.path.join(sw2, "README.md"), nongit)
        check("M message: an absolute target never gets the cd clause",
              refused(r) and "could not be followed" not in r.stderr, r.stderr)
        shots = os.path.join(tmp, "shots")
        os.makedirs(shots)
        touch(shots, "b.png", "p\n")
        for cmd in ("cp %s/*.png docs/media/" % shots, "mv %s/*.png docs/media" % shots,
                    "cp %s/*.png docs/media/" % shots):
            check("D allow: glob sources into a directory not touching a tracked file: " + cmd,
                  passed(bash(cmd, sw2)), cmd)
        touch(shots, "a.png", "p\n")
        for cmd in ("cp %s/*.png docs/media/" % shots, "mv %s/*.png docs/media" % shots,
                    "cp %s/a.png docs/media/" % shots):
            check("D refuse: a source basename collides with a tracked file: " + cmd,
                  refused(bash(cmd, sw2)) and "a.png" in bash(cmd, sw2).stderr, cmd)
        check("D allow: glob that matches nothing", passed(bash("cp %s/*.gif docs/media/" % shots, sw2)))

        # Fix round 1: directory matches, root scope, NFD names, destination globs, -I, folding
        perfd = mkrepo("perfd", ["README.md", "sub/f.txt"])
        pd_wt = os.path.join(tmp, "perfd_wt")
        sh(perfd, "git", "worktree", "add", "-q", "-b", "pdfeat", pd_wt)
        loose = os.path.join(tmp, "loosedir")
        for base in (perfd, pd_wt, loose):
            for i in range(1500):
                dd = os.path.join(base, "node_modules", "pkg%04d" % i)
                os.makedirs(dd)
                with open(os.path.join(dd, "index.js"), "w") as fh:
                    fh.write("x\n")
        for label, where, ok in (("main checkout", perfd, True), ("linked worktree", pd_wt, True),
                                 ("no repo", loose, True)):
            t0 = time.time()
            r = bash("rm -rf node_modules/*", where)
            dt = time.time() - t0
            check("P2 allow (%s): rm -rf node_modules/* (1500 directories) under 2 s" % label,
                  passed(r) and dt < 2, "%.2fs %s" % (dt, r.stderr))
            t0 = time.time()
            r = bash("rm -rf README.md node_modules/*", where)
            dt = time.time() - t0
            want = label != "no repo" and label != "linked worktree"
            check("P2 (%s): rm -rf README.md node_modules/* verdict, under 2 s" % label,
                  (refused(r) if want else passed(r)) and dt < 2, "%.2fs %s" % (dt, r.stderr))
        for cmd in ("cp -R %s/. ." % sw2, "cp -R %s/. %s" % (sw2, sw2), "cp -a %s/. %s/" % (sw2, sw2),
                    "cd sub && cp -R %s/. .." % sw2, "echo x > .", "tee .", "mv %s/. ." % sw2):
            check("R refuse (a root as a write target, not rm/mv source): " + cmd,
                  refused(bash(cmd, sw2)), cmd)
        os.makedirs(os.path.join(sw2, "docs", "media"), exist_ok=True)
        touch(shots, "a.png", "p\n")
        for cmd in ("cp %s/a.png docs/med*/" % shots, "cp %s/a.png docs/m?dia/" % shots):
            check("D refuse: glob in the destination directory over a tracked file: " + cmd,
                  refused(bash(cmd, sw2)) and "a.png" in bash(cmd, sw2).stderr, cmd)
        check("D allow: glob destination directory, no collision",
              passed(bash("cp %s/zz.png docs/med*/" % shots, sw2)))
        check("I allow: perl -I<dir> is not an attached script",
              passed(bash("perl -Ivendor/perl5 -i rules.sed /tmp/zz-out", sw2)))
        # core.ignorecase: the verdict does not depend on the operand count
        icr = mkrepo("icrepo", ("README.md", "keep/f.txt"))
        sh(icr, "git", "config", "core.ignorecase", "true")
        for cmd in ("rm readme.md", "rm -rf Keep"):
            check("C refuse (core.ignorecase, one operand): " + cmd, refused(bash(cmd, icr)), cmd)
        # a tracked file whose name is decomposed (NFD) on disk
        nfd = "cafe\u0301.txt"
        nfr = mkrepo("nfdrepo", ("README.md",))
        touch(nfr, nfd, "n\n")
        sh(nfr, "git", "add", "-A")
        sh(nfr, "git", "commit", "-q", "-m", "nfd")
        if nfd in os.listdir(nfr):
            for cmd in ("rm caf*", "rm -f *.txt", "rm " + nfd, "echo x >> " + nfd,
                        "sed -i '' -e s/a/b/ " + nfd):
                check("N refuse (NFD name on disk): " + cmd, refused(bash(cmd, nfr)), cmd)
            # the precomposed spelling is the same file only where the file system or git folds
            fold = sys.platform == "darwin" or subprocess.run(
                ["git", "-C", nfr, "config", "--get", "core.precomposeunicode"], env=env,
                capture_output=True, text=True).stdout.strip() == "true"
            r = bash("rm caf\u00e9.txt", nfr)
            check("N (precomposed spelling): " + ("refuses where names fold" if fold
                  else "allowed where the two spellings are different files"),
                  refused(r) if fold else passed(r), r.stderr)
            check("N refuse: Edit tool with the NFD path", refused(edit("Edit", os.path.join(nfr, nfd))))
        else:
            print("skip N: this file system does not keep a decomposed name")

        # Round 3: a symlink into a repo's interior, and a non-UTF-8 tracked name
        dsr = mkrepo("dsubrepo", ("a.txt", "sub/f.txt"))
        touch(dsr, "sub/f.txt", "changed\n")
        os.makedirs(os.path.join(tmp, "links"))
        os.symlink(os.path.join(dsr, "sub"), os.path.join(tmp, "links", "dsub"))
        for cmd in ("git -C links/dsub reset --hard", "cd links/dsub && git checkout -- ."):
            check("S refuse (symlink into a dirty repo): " + cmd, refused(bash(cmd, tmp)), cmd)
        l1 = mkrepo("latin1", ("README.md",))
        try:  # an index entry with a Latin-1 name, no file needed (APFS refuses such names)
            blob = subprocess.run(["git", "-C", l1, "hash-object", "-w", "--stdin"], env=gitenv,
                                  input=b"x\n", capture_output=True, check=True).stdout.strip()
            subprocess.run([b"git", b"-C", os.fsencode(l1), b"update-index", b"--add",
                            b"--cacheinfo", b"100644," + blob + b",caf\xe9.txt"], env=gitenv,
                           capture_output=True, check=True)
            sh(l1, "git", "commit", "-q", "-m", "latin1")
            made = True
        except (OSError, subprocess.CalledProcessError, UnicodeError):
            made = False
        if made:
            r = bash("rm README.md", l1)
            check("U refuse: a non-UTF-8 tracked name in the index does not fail Arm A open",
                  refused(r) and "README.md" in r.stderr, r.stderr)
        else:
            print("skip U: cannot create a Latin-1 file name here")

        # ---- guard-gaps: #54 time value flags, #52/#61 conflict-aware checkout/restore, #87 gaps
        # #54: GNU `time -f FMT` / `-o FILE` take a value, so the command comes after it
        for cmd in ("time -f %e git reset --hard", "time -f '%e %M' git reset --hard",
                    "time -o /tmp/gg-time git reset --hard", "time --format=%e git reset --hard",
                    "time --format %e git reset --hard", "time --output=/tmp/gg-time git reset --hard",
                    "time -a -o /tmp/gg-time git reset --hard", "time -p -f %e git reset --hard",
                    "time -f %e git checkout ."):
            check("T refuse (dirty): " + cmd, refused(bash(cmd, dirty_repo)), cmd)
        for cmd in ("time -f %e gh pr merge 1", "time -o /tmp/gg-time gh pr merge 1",
                    "time --format=%e gh pr merge 1"):
            check("T refuse: " + cmd, refused(bash(cmd, nongit)), cmd)
        for cmd in ("time -f %e git status", "time -p git diff", "time -o /tmp/gg-time make test",
                    "time -f '%e' ls", "time --format=%e git log -1", "time -p ls -f"):
            check("T pass (dirty, nothing destructive): " + cmd, passed(bash(cmd, dirty_repo)), cmd)
        check("T pass (untracked-only tree): time -f %e git reset --hard",
              passed(bash("time -f %e git reset --hard", untr_repo)))

        # #52 / #61: a conflict resolution is allowed when every path whose work tree differs from
        # the index is unmerged. A staged-only path (`M `, a clean merge result) loses nothing.
        mrg = mkrepo("mrg2", ("a.txt", "b.txt", "c.txt"))
        sh(mrg, "git", "checkout", "-q", "-b", "other")
        touch(mrg, "a.txt", "theirs\n")
        touch(mrg, "b.txt", "newb\n")
        sh(mrg, "git", "commit", "-q", "-am", "o")
        sh(mrg, "git", "checkout", "-q", "main")
        touch(mrg, "a.txt", "ours\n")
        sh(mrg, "git", "commit", "-q", "-am", "m")
        subprocess.run(["git", "merge", "other"], cwd=mrg, env=gitenv, capture_output=True)
        st = subprocess.run(["git", "status", "--porcelain"], cwd=mrg, env=gitenv,
                            capture_output=True, text=True).stdout
        check("M fixture: a.txt unmerged and b.txt staged-only", "UU a.txt" in st and "M  b.txt" in st, st)
        for cmd in ("git checkout --theirs .", "git checkout --ours -- .", "git restore --theirs .",
                    "git restore --ours .", "git checkout --theirs a.txt b.txt",
                    "git checkout --theirs -- 'a.txt'", "git checkout -m a.txt", "git restore -m a.txt",
                    "git checkout --conflict=diff3 a.txt", "git restore --conflict=zdiff3 a.txt",
                    "git checkout --theirs \"$f\"", "git restore --theirs `echo a.txt`"):
            check("M pass (mid-merge, staged clean-merge path present): " + cmd,
                  passed(bash(cmd, mrg)), cmd)
        # near-misses: ONE path whose work tree differs from the index and is not unmerged
        mrg_mod = os.path.join(tmp, "mrg_mod")
        shutil.copytree(mrg, mrg_mod, symlinks=True)
        touch(mrg_mod, "c.txt", "dirty\n")                     #  M c.txt
        mrg_mm = os.path.join(tmp, "mrg_mm")
        shutil.copytree(mrg, mrg_mm, symlinks=True)
        touch(mrg_mm, "b.txt", "edited again\n")               # MM b.txt
        mrg_del = os.path.join(tmp, "mrg_del")
        shutil.copytree(mrg, mrg_del, symlinks=True)
        os.unlink(os.path.join(mrg_del, "c.txt"))               #  D c.txt (nothing to lose)
        for where, label in ((mrg_mod, "a non-conflicted modified path"),
                             (mrg_mm, "a staged path modified again")):
            for cmd in ("git checkout --theirs .", "git restore --theirs .",
                        "git checkout --ours -- .", "git checkout --theirs \"$f\""):
                r = bash(cmd, where)
                check("M refuse (mid-merge, %s): %s" % (label, cmd),
                      refused(r) and "uncommitted" in r.stderr, r.stderr)
        check("M pass (mid-merge, a path deleted in the work tree only): --theirs .",
              passed(bash("git checkout --theirs .", mrg_del)))
        r = bash("git checkout --theirs .", mrg_mod)
        check("M refusal mid-merge gives no WIP-commit advice and says what to do",
              "WIP commit is fine" not in r.stderr and "in progress" in r.stderr
              and "conflict markers" in r.stderr, r.stderr)
        r = bash("git reset --hard", mrg_mod)
        check("M refusal text is conflict-aware for whole-tree verbs too",
              refused(r) and "WIP commit is fine" not in r.stderr and "in progress" in r.stderr, r.stderr)
        r = bash("git checkout -- a.txt", dirty_repo)
        check("M refusal outside a merge still offers the WIP commit",
              refused(r) and "WIP commit is fine" in r.stderr and "in progress" not in r.stderr, r.stderr)
        # #145 review round 1 B2: -m/--merge/--conflict recreate the conflict for EVERY matching
        # path, so a resolved and staged path (`M `) in the pathspec is lost; only --ours/--theirs
        # may ignore it. N4: `-smain` is a source, not -m.
        for cmd in ("git checkout -m .", "git checkout --merge -- .", "git checkout --conflict=diff3 .",
                    "git restore -m .", "git checkout -m a.txt b.txt", "git restore --merge .",
                    "git restore -m a.txt b.txt"):
            check("B2 refuse (mid-merge, resolved staged path matched): " + cmd,
                  refused(bash(cmd, mrg)), cmd)
        check("B2 pass (control): git checkout --theirs .", passed(bash("git checkout --theirs .", mrg)))
        check("N4 refuse: git restore -smain a.txt is a source form, not -m",
              refused(bash("git restore -smain a.txt", mrg)))
        check("N4 refuse: git restore --source=main a.txt", refused(bash("git restore --source=main a.txt", mrg)))
        check("N4 unit: -smain is not -m", not _has_short(["-smain", "a.txt"], "m"))
        check("N4 unit: -m, -fm and -Wm are -m", all(_has_short([t, "a.txt"], "m") for t in ("-m", "-fm", "-Wm")))
        check("N4 unit: a letter after -- is a path", not _has_short(["--", "-m"], "m"))
        # B1: with `--`, every operand before it is a source, resolvable or not
        b1 = mkrepo("b1", ("a.txt", "b.txt"))
        touch(b1, "a.txt", "staged\n")
        sh(b1, "git", "add", "a.txt")                          # M  a.txt (staged only)
        for cmd in ('git checkout "$BASE" -- a.txt', "git checkout $BASE -- a.txt",
                    'git checkout "$(git merge-base HEAD main)" -- a.txt', "git checkout nosuchref -- a.txt",
                    "git checkout HEAD^{tree} -- a.txt", "git checkout HEAD: -- a.txt",
                    "git checkout HEAD -- a.txt", "git restore -s nosuchref a.txt"):
            check("B1 refuse (staged-only path, source before --): " + cmd, refused(bash(cmd, b1)), cmd)
        for cmd in ("git checkout -- a.txt", "git checkout a.txt", "git restore a.txt"):
            check("B1 pass (control, index-sourced): " + cmd, passed(bash(cmd, b1)), cmd)
        # #145 review round 3 B1: the same without `--`; an unresolvable first operand of two or
        # more is a possible source, so the staged-only `M ` line counts
        for cmd in ('git checkout "$BASE" a.txt', "git checkout $BASE a.txt",
                    'git checkout "$(git merge-base HEAD main)" a.txt', "git checkout HEAD^{tree} a.txt",
                    "git checkout HEAD: a.txt", 'git checkout -q "$BASE" a.txt',
                    'git -C . checkout "$BASE" a.txt'):
            check("B1r3 refuse (staged-only path, source without --): " + cmd, refused(bash(cmd, b1)), cmd)
        for cmd in ("git checkout $BRANCH", "git checkout somebranch", "git checkout a.txt b.txt"):
            check("B1r3 pass (control, single operand or two existing paths): " + cmd,
                  passed(bash(cmd, b1)), cmd)
        # a rebase in progress counts too
        rbs = mkrepo("rbs", ("a.txt", "b.txt"))
        sh(rbs, "git", "checkout", "-q", "-b", "other")
        touch(rbs, "a.txt", "theirs\n")
        sh(rbs, "git", "commit", "-q", "-am", "o")
        sh(rbs, "git", "checkout", "-q", "main")
        touch(rbs, "a.txt", "ours\n")
        sh(rbs, "git", "commit", "-q", "-am", "m")
        subprocess.run(["git", "rebase", "other"], cwd=rbs, env=gitenv, capture_output=True)
        check("M pass (mid-rebase, only the conflicted path differs): --theirs a.txt",
              passed(bash("git checkout --theirs a.txt", rbs)))
        touch(rbs, "b.txt", "dirty\n")
        r = bash("git checkout --theirs .", rbs)
        check("M refuse (mid-rebase, a modified path): text names the operation, no WIP advice",
              refused(r) and "WIP commit is fine" not in r.stderr and "in progress" in r.stderr,
              r.stderr)

        # #61 items 1 and 4: index-sourced plain forms lose only work-tree changes
        gone = mkrepo("gone", ("a.txt", "b.txt", "c.txt"))
        os.unlink(os.path.join(gone, "a.txt"))                  #  D a.txt
        touch(gone, "b.txt", "mod\n")                          #  M b.txt
        sh(gone, "git", "mv", "c.txt", "c2.txt")                # R  c.txt -> c2.txt (staged)
        for cmd in ("git restore a.txt", "git checkout -- a.txt", "git checkout a.txt",
                    "git restore c2.txt", "git checkout -- c2.txt", "git restore --worktree a.txt"):
            check("G pass (deleted or staged-only, index-sourced): " + cmd, passed(bash(cmd, gone)), cmd)
        for cmd in ("git restore b.txt", "git checkout -- b.txt", "git restore .", "git checkout .",
                    "git restore a.txt b.txt", "git restore --staged --worktree c2.txt",
                    "git checkout HEAD -- c2.txt", "git restore --source=HEAD c2.txt",
                    "git restore -s HEAD c2.txt"):
            check("G refuse (a real loss, or a form that rewrites the index): " + cmd,
                  refused(bash(cmd, gone)), cmd)
        mmr = mkrepo("mmr", ("a.txt",))
        touch(mmr, "a.txt", "staged\n")
        sh(mmr, "git", "add", "a.txt")
        check("G pass (staged only): git restore a.txt", passed(bash("git restore a.txt", mmr)))
        touch(mmr, "a.txt", "staged then edited\n")
        check("G refuse (staged and edited again, MM): git restore a.txt",
              refused(bash("git restore a.txt", mmr)))

        # #61 item 6: an operand the guard cannot read judges the whole tree
        for cmd in ("git checkout -- $(git ls-files -m)", "git checkout -- `git ls-files -m`",
                    "git checkout -- \"$f\"", "git restore \"$f\"", "git restore $(git ls-files -m)",
                    "git checkout -f -- \"$f\""):
            check("V refuse (dirty tree, unreadable operand): " + cmd,
                  refused(bash(cmd, dirty_repo)), cmd)
        for cmd in ("git checkout -- $(git ls-files -m)", "git restore \"$f\"",
                    "git checkout -- \"$f\""):
            check("V pass (untracked-only tree, unreadable operand): " + cmd,
                  passed(bash(cmd, untr_repo)), cmd)
        for cmd in ("git checkout $BRANCH", "git checkout -b \"$NAME\"", "git checkout \"$BR\"",
                    "git restore --staged \"$f\"", "git switch \"$BR\"",
                    "git checkout -b feat/$(date +%Y)", "git log -- \"$f\"", "git diff -- $(pwd)"):
            check("V pass (dirty tree, a branch switch or a read): " + cmd,
                  passed(bash(cmd, dirty_repo)), cmd)
        # the substitution form follows the conflict predicate mid-merge
        check("V pass (mid-merge, only conflicted/staged paths): --theirs \"$f\"",
              passed(bash("git checkout --theirs \"$f\"", mrg)))
        check("V refuse (mid-merge, a modified path): --theirs \"$f\"",
              refused(bash("git checkout --theirs \"$f\"", mrg_mod)))

        # #61 item 10: --pathspec-from-file names paths in a file the guard does not read
        for cmd in ("git checkout --pathspec-from-file=paths.txt", "git checkout --pathspec-from-file paths.txt",
                    "git restore --pathspec-from-file=paths.txt"):
            check("F refuse (dirty tree): " + cmd, refused(bash(cmd, dirty_repo)), cmd)
            check("F pass (untracked-only tree): " + cmd, passed(bash(cmd, untr_repo)), cmd)
        check("F pass (mid-merge, only conflicted paths): checkout --theirs --pathspec-from-file",
              passed(bash("git checkout --theirs --pathspec-from-file=p.txt", mrg)))

        # #61 item 7: a `git status` that times out is never read as clean
        import subprocess as _sp
        dtop = repo_info(dirty_repo)[0]
        real_git = globals()["_git"]

        def slow_git(cwd, *args):
            raise _sp.TimeoutExpired("git", 8)
        globals()["_git"] = slow_git
        try:
            check("X fail safe: tree_dirty counts a status timeout as dirty", tree_dirty(dtop, False))
            check("X fail safe: paths_would_lose counts a status timeout as a loss",
                  paths_would_lose(dtop, ["a.txt"], False) and paths_would_lose(dtop, ["a.txt"], True))
        finally:
            globals()["_git"] = real_git

        # #61 item 9: a substitution inside a quoted word is judged as a command
        for cmd in ("out=\"$(gh pr merge 3)\"", "out=\"`gh pr merge 3`\"",
                    "echo \"done: $(gh pr merge 3 --squash)\"",
                    "echo \"$(cd x; gh pr merge 3)\""):
            check("S refuse (quoted substitution): " + cmd, refused(bash(cmd, nongit)), cmd)
        check("S refuse (quoted substitution): a destructive git verb",
              refused(bash("x=\"$(git reset --hard)\"", dirty_repo)))
        for cmd in ("echo '$(gh pr merge 3)'", "echo \"$(gh pr view 3)\"", "x=\"$(git rev-parse HEAD)\"",
                    "echo \"cost: $(( 1 + 2 ))\"", "echo \"a (b) c\"", "echo \"$(date)\" && git status",
                    "echo \"`date`\""):
            check("S pass (substitution of a harmless command): " + cmd, passed(bash(cmd, nongit)), cmd)

        # #87: ANSI-C quoting, a variable-held command or operand, `apply_patch < file`
        sw3 = mkrepo("sw3", ("README.md", "sub/f.txt"))
        sw3_wt = os.path.join(tmp, "sw3_wt")
        sh(sw3, "git", "worktree", "add", "-q", "-b", "sw3feat", sw3_wt)
        for cmd in ("rm $'README.md'", "rm $'README\\x2emd'", "rm $'README\\056md'",
                    "echo x > $'README.md'", "sed -i '' s/x/y/ $'README.md'", "cp /tmp/x $'README.md'"):
            check("Q refuse (ANSI-C quoted target): " + cmd, refused(bash(cmd, sw3)), cmd)
        for cmd in ("echo $'a\\nb'", "rm $'brand_new.txt'", "echo x > $'new.txt'", "ls $'README.md'",
                    "printf %s $'tab\\there'"):
            check("Q pass: " + cmd, passed(bash(cmd, sw3)), cmd)
        check("Q pass (linked worktree): rm $'README.md'", passed(bash("rm $'README.md'", sw3_wt)))
        for cmd in ("ap=rm; $ap README.md", "ap=rm\n$ap README.md", "ap=rm && ${ap} README.md",
                    "f=README.md; rm $f", "f=README.md; rm \"$f\"", "f=README.md; echo x > $f",
                    "export f=README.md; rm \"$f\"", "f=README.md; tee -a $f", "d=sub; rm $d/f.txt",
                    "cd sub; f=../README.md; rm $f", "ap=rm; f=README.md; $ap $f"):
            r = bash(cmd, sw3)
            check("W refuse (variable-held command or operand): " + cmd.replace("\n", "\\n"),
                  refused(r) and "worktree" in r.stderr, r.stderr)
        for cmd in ("ap=ls; $ap README.md", "f=new.txt; rm $f", "f=README.md; echo $f",
                    "f=README.md; cat $f", "rm $UNSET_NAME", "FOO=1 echo hi", "f=README.md; f=new.txt; rm $f",
                    "f=sub; ls $f", "f=README.md; git diff -- $f"):
            check("W pass: " + cmd, passed(bash(cmd, sw3)), cmd)
        check("W pass (linked worktree): f=README.md; rm $f", passed(bash("f=README.md; rm $f", sw3_wt)))
        pf = os.path.join(tmp, "upd.patch")
        with open(pf, "w") as fh:
            fh.write("*** Begin Patch\n*** Update File: README.md\n@@\n-x\n+y\n*** End Patch\n")
        pnew = os.path.join(tmp, "new.patch")
        with open(pnew, "w") as fh:
            fh.write("*** Begin Patch\n*** Add File: brand_new.txt\n+x\n*** End Patch\n")
        for cmd in ("apply_patch < " + pf, "apply_patch <" + pf, "applypatch < " + pf,
                    "cd %s && apply_patch < %s" % (sw3, pf), "apply_patch 0< " + pf):
            check("H refuse (apply_patch fed from a file): " + cmd, refused(bash(cmd, sw3)), cmd)
        check("H refuse (relative patch file): apply_patch < ../upd.patch",
              refused(bash("apply_patch < %s" % os.path.relpath(pf, sw3), sw3)))
        for cmd in ("apply_patch < " + pnew, "apply_patch < /nonexistent/x.patch", "sort < " + pf,
                    "grep Update < " + pf, "wc -l < " + pf):
            check("H pass: " + cmd, passed(bash(cmd, sw3)), cmd)
        check("H pass (linked worktree): apply_patch < upd.patch",
              passed(bash("apply_patch < " + pf, sw3_wt)))
        # #145 review round 1: a patch file that is not a regular file (FIFO) or exceeds the read
        # limit is not judged by reading it; in a guarded checkout it is refused, never blocked on.
        pfifo = os.path.join(tmp, "fifo.patch")
        os.mkfifo(pfifo)
        r = bash("apply_patch < " + pfifo, sw3)
        check("P refuse (patch input is a FIFO, no writer; must not block)",
              refused(r) and "regular file" in r.stderr, r.stderr)
        check("P pass (FIFO patch input outside a guarded checkout)",
              passed(bash("apply_patch < " + pfifo, nongit)))
        pbig = os.path.join(tmp, "big.patch")
        with open(pbig, "w") as fh:
            fh.write("*** Begin Patch\n" + "# pad\n" * (1 << 20) + "*** Update File: README.md\n"
                     "@@\n-x\n+y\n*** End Patch\n")
        r = bash("apply_patch < " + pbig, sw3)
        check("P refuse (oversized patch file is not silently truncated)",
              refused(r) and "regular file" in r.stderr, r.stderr)
        check("P unit: oversized file is unreadable (None)", _patch_file_paths(pbig, tmp) is None)
        check("P unit: FIFO is unreadable (None)", _patch_file_paths(pfifo, tmp) is None)
        check("P unit: missing file is [] and a normal one is read",
              _patch_file_paths("/nonexistent/x.patch", tmp) == [] and _patch_file_paths(pf, tmp) == ["README.md"])

        # #87: `cp -r src/ dest` copies the CONTENTS of src on BSD cp
        pay = os.path.join(tmp, "payload")
        touch(pay, "README.md", "p\n")
        touch(pay, "inner/f.txt", "p\n")
        pay_new = os.path.join(tmp, "payload_new")
        touch(pay_new, "brand_new.txt", "p\n")
        touch(pay_new, "inner2/x.txt", "p\n")
        for cmd in ("cp -r %s/ ." % pay, "cp -R %s/ %s" % (pay, sw3), "cp -a %s/. ." % pay,
                    "cp -r %s/. %s/" % (pay, sw3), "cp -r %s/* ." % pay, "cp -rp %s/ ." % pay):
            check("K refuse (cp -r contents over a tracked file): " + cmd, refused(bash(cmd, sw3)), cmd)
        os.makedirs(os.path.join(sw3, "sub"), exist_ok=True)
        touch(pay, "sub/f.txt", "p\n")
        check("K refuse (contents over sub/f.txt): cp -r payload/ sub-less nested path",
              refused(bash("cp -r %s/ ." % pay, sw3)))
        for cmd in ("cp -r %s/ ." % pay_new, "cp -R %s/. ." % pay_new, "cp -r %s/ newdir" % pay,
                    "cp -r %s ." % pay_new, "cp -r %s/ %s" % (pay_new, os.path.join(sw3, "sub"))):
            check("K pass (nothing tracked is overwritten): " + cmd, passed(bash(cmd, sw3)), cmd)
        check("K pass (linked worktree): cp -r payload/ .", passed(bash("cp -r %s/ ." % pay, sw3_wt)))

        # #87: core.ignorecase / core.precomposeunicode are git booleans
        bools = {"true": True, "yes": True, "on": True, "1": True, "2": True, "True": True,
                 "false": False, "no": False, "off": False, "0": False, "": False, "FALSE": False}
        for raw, want in bools.items():
            check("I git boolean %r -> %s" % (raw, want),
                  _git_bool({"core.ignorecase": raw.strip().lower() if raw else raw},
                            "core.ignorecase") is want, raw)
        check("I a key with no value is true", _git_bool({"core.ignorecase": None}, "core.ignorecase") is True)
        check("I an unset key is None", _git_bool({}, "core.ignorecase") is None)
        for val in ("yes", "on", "1"):
            icy = mkrepo("icy_" + val, ("README.md",))
            sh(icy, "git", "config", "core.ignorecase", val)
            check("I refuse (core.ignorecase = %s): rm readme.md" % val,
                  refused(bash("rm readme.md", icy)), val)
        icb = mkrepo("icy_bare", ("README.md",))
        with open(os.path.join(icb, ".git", "config"), "a") as fh:
            fh.write("[core]\n\tignorecase\n")
        check("I refuse (core.ignorecase written with no value): rm readme.md",
              refused(bash("rm readme.md", icb)))
        icn = mkrepo("icy_no", ("README.md",))
        sh(icn, "git", "config", "core.ignorecase", "no")
        check("I pass (core.ignorecase = no): rm readme.md names another file",
              passed(bash("rm readme.md", icn)))

        # #87: a recursive rm that deletes tracked files with uncommitted changes
        rmr = mkrepo("rmr", ("a.txt", "sub/f.txt", "sub/g.txt", "clean/h.txt", "keep/k.txt"))
        rmr_wt = os.path.join(tmp, "rmr_wt")
        sh(rmr, "git", "worktree", "add", "-q", "-b", "rmrfeat", rmr_wt)
        touch(rmr_wt, "sub/f.txt", "mod\n")                       #  M sub/f.txt
        touch(rmr_wt, "build/out.o", "o\n")                       # untracked
        sh(rmr_wt, "git", "mv", "keep/k.txt", "keep/k2.txt")      # staged only
        for cmd in ("rm -rf sub", "rm -r sub", "rm -fr sub", "rm -Rf sub", "rm --recursive sub",
                    "rm -rf sub/", "rm -rf sub/*", "rm -rf s*", "rm -rf sub/f.txt", "rm -rf -- sub",
                    "rm -rf clean sub", "rm -rf %s" % rmr_wt, "rm -rf ./sub", "cd sub && rm -rf ../sub",
                    "bash -c 'rm -rf sub'", "rm -rf *", "rm -rf ./*", "rm -rf sub clean keep"):
            r = bash(cmd, rmr_wt)
            check("D refuse (rm -r over uncommitted changes): " + cmd,
                  refused(r) and "uncommitted" in r.stderr, r.stderr)
        check("D refuse (from a subdirectory): rm -rf ../*",
              refused(bash("rm -rf ../*", os.path.join(rmr_wt, "sub"))))
        check("D refuse (from a sibling directory): rm -rf ../rmr_wt",
              refused(bash("rm -rf ../rmr_wt", nongit)))
        check("D refuse (from outside, absolute): rm -rf <worktree>",
              refused(bash("rm -rf %s" % rmr_wt, tmp)))
        for cmd in ("rm -rf clean", "rm -rf build", "rm -rf build/*", "rm -rf keep", "rm -rf keep/k2.txt",
                    "rm -rf .", "rm -rf nonexistent", "rm -f sub/f.txt", "rm sub/f.txt",
                    "rm -rf sub/g.txt", "rm -rf clean/h.txt", "ls -R sub", "rm -rf -- build",
                    "rmdir build/nothing", "rm -rf /tmp/gg-nothing-here"):
            check("D pass (nothing uncommitted is lost): " + cmd, passed(bash(cmd, rmr_wt)), cmd)
        check("D pass (main checkout is judged by Arm A only): rm -rf in a clean linked worktree dir",
              passed(bash("rm -rf %s" % os.path.join(rmr_wt, "clean"), tmp)))
        touch(exrepo, "b.txt", "mod\n")
        check("D pass (exempt repo): rm -rf of a dirty path", passed(bash("rm -rf b.txt", exrepo)))
        check("D pass (non-git dir): rm -rf", passed(bash("rm -rf f.txt", nongit)))

        # #87 test gap: a nested `bash -c` / eval after an unfollowable `cd` is still judged from
        # the payload cwd (dropping base_cwd from the recursion used to leave every test green)
        for cmd in ("cd %s; cd \"$X\"; bash -c 'rm README.md'" % nongit,
                    "cd %s; cd \"$X\"; eval \"rm README.md\"" % nongit,
                    "cd %s; cd \"$X\"; sh -c \"bash -c 'rm README.md'\"" % nongit,
                    "cd %s; cd \"$X\"; echo \"$(rm README.md)\"" % nongit):
            check("Z refuse (nested shell after an unfollowable cd): " + cmd, refused(bash(cmd, sw3)), cmd)
        check("Z pass (the same chain from a directory with no such file)",
              passed(bash("cd %s; cd \"$X\"; bash -c 'rm README.md'" % nongit, nongit)))

        # #87 probes that were not reproducible on main: pin them
        links = os.path.join(tmp, "links")
        os.symlink(os.path.join(sw3, "sub"), os.path.join(links, "swsub"))
        check("L refuse (lnk/../ is joined physically, into the checkout): rm links/swsub/../README.md",
              refused(bash("rm links/swsub/../README.md", tmp)))
        check("L pass (the same shape that stays outside the checkout): rm links/swsub/../nothing.txt",
              passed(bash("rm links/swsub/../nothing.txt", tmp)))
        check("L pass (a heredoc line that looks like a patch marker is not apply_patch)",
              passed(bash("cat > notes.txt <<'EOF'\n    *** Update File: README.md\nEOF", sw3_wt)))

    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:
        sys.stderr.write("checkout_guard: %s: %s\n" % (type(exc).__name__, exc))
        sys.exit(0)
