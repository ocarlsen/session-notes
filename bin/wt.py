#!/usr/bin/env python3
"""wt.py -- one worktree per change, and a PR lifecycle that cannot merge unreviewed code.

Works in any git repo (run it anywhere inside one, including inside a worktree).

    wt.py new <name> [--base feat/<x>]   worktree + branch <name> off origin/<default> (or origin/feat/<x>)
    wt.py feature <name> [--dry-run]     create and push the long-lived branch feat/<name> (no worktree)
    wt.py feature-pr <name> [--title T] [--dry-run]   open the final PR feat/<name> -> default
    wt.py pr [--title T] [--body B] [--dry-run]    push this worktree's branch, open a PR
    wt.py merge [name] [--dry-run]   verdict gate, CI gate, squash-merge, remove worktree + branch; a missing
                                     recorded yes is logged, not refused (audit mode, #240)
    wt.py list                       this repo's worktrees: dirty, ahead, PR state
    wt.py rm <name> [--force]        remove a worktree and its branch
    wt.py gc [--yes]                 list (and on a yes, remove) merged/closed stragglers
    wt.py install-hooks [repo] [--dry-run]   install the session-notes pre-commit (githooks/pre-commit)
    wt.py --selftest

WHERE a worktree goes, first rule that applies:
  1. the deepest configured scope that contains the repo and sets `worktree_root`:
     <worktree_root>/<name>
  2. [wt].root: <root>/<repo basename>/<name>
  3. the repo tracks CLAUDE.md or .claude/CLAUDE.md at its root: a hidden sibling container
     <repo parent>/.<repo basename>-worktrees/<name> (a worktree nested under the repo would
     also load the main checkout's CLAUDE.md)
  4. <repo>/.worktrees/<name>, with /.worktrees/ added once to <git-dir>/info/exclude

FEATURE BRANCHES. A feature with follow-ups gets a long-lived `feat/<name>` (`wt feature`).
`wt new <n> --base feat/<name>` cuts from it and records the base in the repo config key
`branch.<n>.wt-base`; `wt pr` targets the recorded base (default branch if none) and `wt merge`
merges into the PR's actual base. Every gate is unchanged. `wt merge` never deletes a branch
that is the base of another open PR (GitHub would close those PRs), and never deletes a
`feat/*` branch except the head of the final PR into the default branch. `wt feature-pr`
opens that final PR and lists the merged sub-PRs and any commit no sub-PR covers.

FORK PRS (gh's isCrossRepository). `wt merge <N>` needs no worktree, local branch or origin ref:
the fork's owner picks the head branch name, so it never selects anything local. The head is the
PR's head sha, cross-checked with `git ls-remote origin refs/pull/<N>/head` (nothing from the fork
is fetched, checked out or run), and the same verdict, CI and consent steps apply. The fork's branch
is kept. Merge a fork PR by number, not by worktree name. `wt sync` refuses a fork PR.

THE VERDICT GATE (the safety property of `merge`). A review is a PR comment whose FIRST line
is exactly `Review verdict: APPROVE <40-hex head sha>` or `Review verdict: CHANGES <sha>`.
Only comments written by the token's own GitHub login count (a stranger commenting on a
public repo cannot approve). The newest such comment must be APPROVE and its sha must equal
the PR's current head, so any push after the approval voids it. Anything else is refused.

THE CI GATE: any failing or pending check run or commit status on the head sha refuses (exit 8),
naming the checks; no checks at all proceeds. A check that is also red on the base branch still
blocks, so the red gets fixed instead of normalized.

THE CONSENT RECORD (audit mode, #240): an APPROVE verdict is something any session can post, so the
session asks the user `merge #N in owner/repo?` and merges only after the user says yes in this
session. The UserPromptSubmit hook hooks/merge_consent.py records that human prompt as a grant.
`merge` no longer refuses without one: with an unexpired, unused grant for this PR and repo (and no
APPROVE posted at or after the yes) it spends the grant, posts the user's words on the PR and merges;
without one it posts nothing, spends nothing, prints a `no recorded yes` line, merges, and writes
`merged PR #N without a recorded yes` to the live log, so a misread merge shows up. If that live
write fails, a `wt: LOUD:` line goes to stderr and the exit stays 0. The grant file is at a fixed
path under the user's passwd home, moved by no variable and no config (see docs/tools.md).

GitHub access: every gh call goes through one function, with the token from
`[wt].token_command` exported as GH_TOKEN. The executable is $WT_GH (default `gh`).
`gc` removes worktrees, so it asks first and is meant to be run by a person, never from a
scheduled job.

Exit codes: 0 ok; 1 usage or fatal; 2 not in a worktree; 3 token command failed; 4 dirty
or unpushed; 5 the branch already has a MERGED PR; 6 verdict gate refused; 7 no longer
returned by merge (audit mode, #240; reserved); 8 CI gate refused.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import notes_config  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "hooks"))
import merge_consent  # noqa: E402  (the grant file format has one definition)

VERDICT_PREFIX = "Review verdict: "
APPROVE = "APPROVE"
CHANGES = "CHANGES"
_SHA = re.compile(r"^[0-9a-f]{40}$")
_VERDICT_RE = re.compile(r"^%s(%s|%s) ([0-9a-f]{40})$" % (
    re.escape(VERDICT_PREFIX), APPROVE, CHANGES))
# A nit-sweep marker comment (review.py nits mark). Never a verdict: the gate ignores it.
NITS_MARKER_PREFIX = "Review nits: swept in #"
NITS_SWEEP_LINE = "Review nits: not carried (sweep PR)"
HOOK_MARKER = "# session-notes pre-commit shim"
EXCLUDE_LINE = "/.worktrees/"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class Die(Exception):
    def __init__(self, code, msg):
        Exception.__init__(self, msg)
        self.code = code
        self.msg = msg


class GhError(Exception):
    pass


# ------------------------------------------------------------------ verdicts
def parse_verdict(body):
    """(verdict, sha) if the comment's FIRST line is exactly a verdict line, else None."""
    if not isinstance(body, str) or not body:
        return None
    first = body.split("\n", 1)[0].rstrip("\r")
    m = _VERDICT_RE.match(first)
    return (m.group(1), m.group(2)) if m else None


def parse_nits_marker(body):
    """("swept", sweepPR) or ("sweep", None) if the comment's FIRST line is a nit marker, else None."""
    if not isinstance(body, str) or not body:
        return None
    first = body.split("\n", 1)[0].rstrip("\r")
    if first == NITS_SWEEP_LINE:
        return "sweep", None
    m = re.match(r"^%s(\d+)$" % re.escape(NITS_MARKER_PREFIX), first)
    return ("swept", int(m.group(1))) if m else None


def verdict_line(verdict, sha):
    if verdict not in (APPROVE, CHANGES):
        raise ValueError("verdict must be %s or %s, got %r" % (APPROVE, CHANGES, verdict))
    if not isinstance(sha, str) or not _SHA.match(sha):
        raise ValueError("sha must be 40 lowercase hex characters, got %r" % (sha,))
    return "%s%s %s" % (VERDICT_PREFIX, verdict, sha)


def comment_edited(c):
    """True when a GitHub comment dict was edited after it was posted."""
    return bool(c.get("created_at") and c.get("updated_at") and c["updated_at"] != c["created_at"])


def check_gate(comments, login, head):
    """(ok, message) for the verdict gate. comments: GitHub issue-comment dicts."""
    ordered = sorted(comments, key=lambda c: (c.get("created_at") or "", c.get("id") or 0))
    own, other = [], 0
    for c in ordered:
        v = parse_verdict(c.get("body"))
        if not v:
            continue
        if ((c.get("user") or {}).get("login") or "").lower() == login.lower():
            if comment_edited(c):
                return False, ("verdict comment %s was edited after it was posted; an edited "
                               "comment is not trusted, post a fresh verdict comment (and delete "
                               "the edited one)" % (c.get("id") or "?"))
            own.append(v)
        else:
            other += 1
    if not own:
        if other:
            return False, ("only verdicts from other authors found (%d); only comments by %s count"
                           % (other, login))
        return False, "no review verdict comment on the PR"
    verdict, sha = own[-1]
    if verdict != APPROVE:
        return False, "the newest verdict is %s, not %s" % (verdict, APPROVE)
    if sha != head:
        return False, "approved sha %s but the PR head is %s" % (sha, head)
    return True, "newest verdict by %s is %s at the current head" % (login, APPROVE)


_CI_OK = {"success", "neutral", "skipped"}


def check_ci(runs, statuses):
    """(ok, message) for the CI gate. runs: check-run dicts; statuses: commit-status dicts.
    No checks at all is ok; a failing or still-running one refuses, naming it."""
    failing, pending = [], []
    for r in runs:
        name = r.get("name") or "?"
        if r.get("status") != "completed":
            pending.append(name)
        elif r.get("conclusion") in _CI_OK:
            continue
        else:
            failing.append("%s (%s)" % (name, r.get("conclusion") or "no conclusion"))
    for st in statuses:
        name = st.get("context") or "?"
        if st.get("state") == "success":
            continue
        (pending if st.get("state") == "pending" else failing).append(
            name if st.get("state") == "pending" else "%s (%s)" % (name, st.get("state")))
    if failing:
        return False, "failing checks: %s%s" % (", ".join(failing),
                                                "; still running: " + ", ".join(pending) if pending else "")
    if pending:
        return False, "checks still running: %s; rerun `wt merge` when CI finishes" % ", ".join(pending)
    return True, "%d check(s), all passing" % (len(runs) + len(statuses)) if runs or statuses else "no checks configured"


def _pages(obj, key):
    pages = obj if isinstance(obj, list) else [obj]
    out = []
    for p in pages:
        if isinstance(p, dict) and isinstance(p.get(key), list):
            out.extend(x for x in p[key] if isinstance(x, dict))
    return out


def ask_text(number, orp):
    """The one question every refusal teaches: it always names the repo."""
    return "`merge #%s in %s?`" % (number, orp)


def consent_note(grant, cfg):
    """The PR comment that records a spent grant. It is public: only the leading yes (or the typed
    `merge #N` line) goes in; the rest of the reply is printed locally and never posted."""
    said = merge_consent.public_reply(str(grant.get("prompt") or ""))
    return 'Merge authorized by the user: "%s" (%s)\n' % (
        " ".join(said.split()) or "reply not posted", merge_consent.stamp(float(grant["ts"]), cfg))


def _own_session():
    """This session's id as the consent hook records it (Claude Code exports it), sanitized the same
    way, or None when the environment does not say."""
    sid = "".join(c for c in os.environ.get("CLAUDE_CODE_SESSION_ID", "") if c.isalnum() or c in "-_")[:64]
    return sid or None


def _why_refused(number, orp=None):
    """One sentence saying why the newest yes for this PR earned no grant (the hook records it), or ''."""
    try:
        g = merge_consent.newest_grant(number)  # the yes this explanation is about, when a LIVE one was recorded
        import time as _t
        live = g if g and 0 <= _t.time() - float(g.get("ts") or 0) <= merge_consent.TTL else None
        r = merge_consent.newest_reason(number, repo=orp, session=(live or {}).get("session"),
                                         prless_session=_own_session())
    except Exception:
        return ""
    if not r:
        return ""
    return " Why the user's last yes grants nothing: %s (%s)%s." % (
        r.get("text") or r.get("code"), r.get("code"),
        "" if r.get("pr") == number else ", recorded before a PR was known")


def comment_failed_refusal(number, orp, exc):
    return ("could not post the authorization comment (%s); not merging. The user's yes is "
            "spent: ask %s again." % (exc, ask_text(number, orp)))


def merge_failed_refusal(number, orp, exc):
    return ("gh pr merge failed (the user's yes is spent; ask %s again after "
            "fixing it): %s." % (ask_text(number, orp), exc))


def no_yes_line(number, orp, why):
    """The stdout line for a merge with no recorded yes (audit mode, #240). It always names the repo."""
    return ("no recorded yes for PR #%s in %s (%s): merging anyway (audit mode, #240); the live log "
            "records it as merged without a recorded yes.%s" % (number, orp, why, _why_refused(number, orp)))


def audit_loud(text, reason):
    """The audit line could not be written: the merge happened, so say so loudly instead of failing."""
    print("wt: LOUD: audit line NOT recorded in the live log: %s (%s)" % (text, reason), file=sys.stderr)


def newest_own_approve_time(comments, login):
    """Epoch seconds of GitHub's created_at on the newest APPROVE verdict comment by `login`
    (server time), or None."""
    import calendar
    import time
    best = None
    for c in comments:
        v = parse_verdict(c.get("body"))
        if v and v[0] == APPROVE and ((c.get("user") or {}).get("login") or "").lower() == login.lower():
            try:
                t = calendar.timegm(time.strptime(c.get("created_at") or "", "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                return float("inf")  # unreadable time: never earlier than a grant
            best = t if best is None else max(best, t)
    return best


# ------------------------------------------------------------------ git / gh
def git(cwd, *args, check=True):
    r = subprocess.run(["git", "-C", cwd] + list(args), capture_output=True, text=True)
    if check and r.returncode != 0:
        raise Die(1, "git %s failed: %s" % (" ".join(args), (r.stderr or r.stdout).strip()))
    return r


def gout(cwd, *args):
    return git(cwd, *args).stdout.strip()


class Gh:
    def __init__(self, cfg):
        self.cmd = cfg["wt"]["token_command"]
        self._token = None

    def token(self):
        if self._token is None:
            r = subprocess.run(self.cmd, shell=True, capture_output=True, text=True)
            tok = r.stdout.strip()
            if r.returncode != 0 or not tok:
                raise Die(3, "wt.token_command=%r failed (exit %d, %s); set it to a command "
                             "that prints a GitHub token" % (
                                 self.cmd, r.returncode, "empty output" if not tok else "see stderr"))
            self._token = tok
        return self._token

    def run(self, args, cwd):
        env = dict(os.environ, GH_TOKEN=self.token())
        exe = os.environ.get("WT_GH", "gh")
        try:
            r = subprocess.run([exe] + list(args), cwd=cwd, env=env, capture_output=True, text=True)
        except OSError as exc:
            raise GhError("cannot run %s: %s" % (exe, exc))
        if r.returncode != 0:
            raise GhError((r.stderr or r.stdout).strip() or "%s exited %d" % (exe, r.returncode))
        return r.stdout

    def json(self, args, cwd):
        out = self.run(args, cwd)
        dec, i, items = json.JSONDecoder(), 0, []
        while i < len(out):
            while i < len(out) and out[i].isspace():
                i += 1
            if i >= len(out):
                break
            try:
                obj, i = dec.raw_decode(out, i)
            except ValueError as exc:
                raise GhError("gh printed unreadable JSON: %s" % exc)
            items.append(obj)
        if len(items) == 1:
            return items[0]
        flat = []  # paginated arrays arrive concatenated
        for it in items:
            flat.extend(it if isinstance(it, list) else [it])
        return flat


def load_cfg():
    try:
        return notes_config.load()
    except notes_config.ConfigError as exc:
        raise Die(1, "config: %s" % exc)


# ------------------------------------------------------------------ repo + worktrees
def repo_main(cwd=None):
    cwd = cwd or os.getcwd()
    r = git(cwd, "rev-parse", "--git-common-dir", check=False)
    if r.returncode != 0:
        raise Die(1, "not inside a git repository: %s" % cwd)
    common = r.stdout.strip()
    if not os.path.isabs(common):
        common = os.path.join(cwd, common)
    common = os.path.realpath(common)
    if os.path.basename(common) != ".git":
        raise Die(1, "bare repositories are not supported (%s)" % common)
    return os.path.dirname(common), common


def default_branch(main):
    r = git(main, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    name = r.stdout.strip()
    if r.returncode == 0 and name.startswith("origin/"):
        return name[len("origin/"):]
    return "main"


def worktree_path(main, name, cfg):
    real = os.path.realpath(main)
    best = None
    for s in cfg["scopes"]:
        if s.get("worktree_root") and notes_config._under(real, s["root"]):
            if best is None or len(os.path.realpath(s["root"])) > len(os.path.realpath(best["root"])):
                best = s
    if best:
        return os.path.join(best["worktree_root"], name)
    if cfg["wt"]["root"]:
        return os.path.join(cfg["wt"]["root"], os.path.basename(real), name)
    tracked = git(main, "ls-files", "--", "CLAUDE.md", ".claude/CLAUDE.md").stdout.strip()
    if tracked:
        return os.path.join(os.path.dirname(real), ".%s-worktrees" % os.path.basename(real), name)
    return os.path.join(real, ".worktrees", name)


def ensure_exclude(common):
    path = os.path.join(common, "info", "exclude")
    text = open(path).read() if os.path.exists(path) else ""
    if EXCLUDE_LINE in [l.strip() for l in text.splitlines()]:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as fh:
        fh.write(("" if not text or text.endswith("\n") else "\n") + EXCLUDE_LINE + "\n")


def list_worktrees(main):
    out = gout(main, "worktree", "list", "--porcelain")
    blocks, cur = [], {}
    for line in out.splitlines() + [""]:
        if not line.strip():
            if cur:
                blocks.append(cur)
            cur = {}
            continue
        k, _, v = line.partition(" ")
        cur[k] = v
    res = []
    for i, b in enumerate(blocks):
        br = b.get("branch", "")
        res.append({"path": b["worktree"], "head": b.get("HEAD", ""), "main": i == 0,
                    "missing": "prunable" in b or not os.path.isdir(b["worktree"]),
                    "branch": br[len("refs/heads/"):] if br.startswith("refs/heads/") else ""})
    return res


def find_worktree(main, name):
    wts = [w for w in list_worktrees(main) if not w["main"]]
    if name is None:
        here = git(os.getcwd(), "rev-parse", "--show-toplevel", check=False).stdout.strip()
        if not here or os.path.realpath(here) == os.path.realpath(main):
            raise Die(2, "not inside a worktree; run from one or pass a name")
        for w in wts:
            if os.path.realpath(w["path"]) == os.path.realpath(here):
                return w
        raise Die(2, "not inside a worktree of this repo")
    for w in wts:
        if w["branch"] == name or os.path.basename(w["path"]) == name:
            return w
    raise Die(1, "no worktree named %r (see: wt.py list)" % name)


def is_dirty(path):
    return bool(gout(path, "status", "--porcelain"))


def has_remote_ref(main, branch):
    return git(main, "show-ref", "--verify", "--quiet", "refs/remotes/origin/" + branch,
               check=False).returncode == 0


def unpushed(main, path, branch, any_remote=False):
    """Commits in HEAD that exist on no remote (any_remote) or not on origin/<branch>."""
    if not any_remote and has_remote_ref(main, branch):
        spec = ["origin/%s..HEAD" % branch]
    else:
        spec = ["HEAD", "--not", "--remotes"]
    return int(gout(path, "rev-list", "--count", *spec) or 0)


def merged_heads(gh, main, branch):
    """headRefOid of every MERGED PR for this branch, or None if gh cannot say."""
    try:
        prs = gh.json(["pr", "list", "--head", branch, "--state", "merged",
                       "--json", "number,headRefOid", "--limit", "20"], main)
    except (GhError, Die):
        return None
    return [p.get("headRefOid") for p in prs if isinstance(p, dict)]


def remove_worktree(main, path, branch, force=False):
    git(main, "worktree", "remove", *(["--force"] if force else []), path)
    if branch:
        git(main, "branch", "-D", branch)


def ff_main(main, default):
    cur = gout(main, "branch", "--show-current")
    if cur != default:
        return "main checkout not fast-forwarded: it is on %r, not %r" % (cur, default)
    # No dirty-tree pre-check: `git merge --ff-only` itself refuses when a local change (a tracked
    # edit, or an untracked file the merge would add) would be overwritten, and names those files.
    # Two flags make that true: --no-overwrite-ignore (git's default silently replaces an ignored
    # local file at a path the merge starts tracking) and --no-autostash (merge.autoStash=true would
    # stash, fast-forward, fail to re-apply and exit 0 with conflict markers).
    # Fetch again: the merge just landed on the remote, so the origin ref fetched before it is stale.
    # The explicit refspec updates origin/<default> even when a tag shares the branch's name or
    # remote.origin.fetch does not cover the branch.
    f = git(main, "fetch", "origin", "+refs/heads/%s:refs/remotes/origin/%s" % (default, default),
            check=False)
    if f.returncode != 0:
        return "main checkout not fast-forwarded: git fetch origin %s failed: %s" % (
            default, (f.stderr or f.stdout).strip())
    before = gout(main, "rev-parse", "HEAD")
    r = git(main, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore",
            "origin/" + default, check=False)
    if r.returncode != 0:
        return "main checkout not fast-forwarded: %s" % (r.stderr or r.stdout).strip()
    after = gout(main, "rev-parse", "HEAD")
    return "main checkout fast-forwarded to origin/%s" % default if after != before \
        else "main checkout already up to date with origin/%s" % default


# ------------------------------------------------------------------ feature branches
FEATURE_PREFIX = "feat/"


def recorded_base(main, branch):
    """The base `wt new --base` recorded for a local branch, or None."""
    r = git(main, "config", "--get", "branch.%s.wt-base" % branch, check=False)
    return r.stdout.strip() or None if r.returncode == 0 else None


def open_prs_targeting(gh, main, branch):
    """Numbers of OPEN PRs whose base is `branch`; None when gh cannot say."""
    try:
        prs = gh.json(["pr", "list", "--base", branch, "--state", "open",
                       "--json", "number", "--limit", "50"], main)
    except (GhError, Die):
        return None
    if not isinstance(prs, list):
        return None  # an unexpected answer is "cannot say", never "nothing targets it"
    return [p.get("number") for p in prs if isinstance(p, dict)]


def may_delete_head(head_branch, base, default, targeting):
    """(delete, why-not). Never a branch another open PR targets (GitHub would close those PRs);
    never feat/* unless this is the final PR into the default branch."""
    if targeting is None:
        return False, "could not check whether other open PRs target %s" % head_branch
    if targeting:
        return False, "open PR(s) %s target %s" % (
            ", ".join("#%s" % n for n in targeting), head_branch)
    if head_branch.startswith(FEATURE_PREFIX) and base != default:
        return False, "%s is a feature branch and this PR does not merge it into %s" % (head_branch, default)
    return True, ""


# ------------------------------------------------------------------ hooks
def hook_script():
    return os.path.join(os.path.dirname(HERE), "githooks", "pre-commit")


def build_shim(script, repo):
    # Generated text (paths) only ever goes into single-quoted assignments; the message is
    # static text plus variable expansions, so a path is never re-evaluated by the shell.
    # repo_q holds the repo path already shell-quoted, so the printed repair line can be
    # pasted as is even when the path has spaces.
    return ("#!/bin/sh\n%s\n"
            "# script-path: %s\n"
            "script=%s\n"
            "repo_q=%s\n"
            "if [ ! -f \"$script\" ]; then\n"
            "  printf '%%s\\n' \"session-notes pre-commit: $script is missing (the session-notes "
            "checkout moved or was deleted); the commit is refused. Repair: "
            "python3 <session-notes>/bin/wt.py install-hooks $repo_q\" >&2\n"
            "  exit 1\n"
            "fi\n"
            "python3 \"$script\" \"$@\" || exit $?\n"
            "prev=\"$(dirname \"$0\")/pre-commit.pre-session-notes\"\n"
            "if [ -x \"$prev\" ]; then exec \"$prev\" \"$@\"; fi\n"
            "exit 0\n") % (HOOK_MARKER, script, shlex.quote(script), shlex.quote(shlex.quote(repo)))


def custom_hooks_path(main):
    """The repo's core.hooksPath value, or None when unset or empty."""
    r = git(main, "config", "--get", "core.hooksPath", check=False)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    return None


def own_hooks_message(main, hooks_path):
    return ("%s manages its own hooks via core.hooksPath=%s; the session-notes pre-commit was "
            "not installed" % (main, hooks_path))


def install_hooks(repo=None, out=sys.stdout, dry_run=False):
    main, common = repo_main(repo)
    say = (lambda m: print(("would: " if dry_run else "") + m, file=out))
    hp = custom_hooks_path(main)
    if hp:
        print(own_hooks_message(main, hp), file=out)
        return 0
    script = hook_script()
    if not os.path.isfile(script):
        raise Die(1, "githooks/pre-commit not found next to this checkout: %s" % script)
    hooks = os.path.join(common, "hooks")
    target = os.path.join(hooks, "pre-commit")
    prev = target + ".pre-session-notes"
    chained, repaired = False, False
    if os.path.lexists(target):
        if os.path.islink(target) and not os.path.exists(target):
            raise Die(1, "%s is a dangling symlink; remove it or point it at a real hook, then "
                         "re-run (nothing was changed)" % target)
        text = open(target, errors="replace").read()
        if HOOK_MARKER in text:
            m = re.search(r"^# script-path: (.*)$", text, re.M)
            rec = m.group(1) if m else None
            if rec == script and os.path.isfile(rec):
                print("session-notes pre-commit already installed in %s (left as is)" % hooks, file=out)
                return 0
            repaired = True
        else:
            if os.path.lexists(prev):
                raise Die(1, "%s already exists; move it aside, then re-run (the existing "
                             "pre-commit was not touched)" % prev)
            chained = True
    elif os.path.lexists(prev):
        chained = True
    if dry_run:
        say("%s the session-notes pre-commit in %s%s" % (
            "repair" if repaired else "install", hooks,
            "; move the existing hook to pre-commit.pre-session-notes and chain to it" if chained
            and os.path.lexists(target) else ""))
        return 0
    os.makedirs(hooks, exist_ok=True)
    if chained and os.path.lexists(target):
        os.rename(target, prev)
    tmp = target + ".wt-tmp"
    with open(tmp, "w") as fh:
        fh.write(build_shim(script, main))
    os.chmod(tmp, 0o755)
    os.replace(tmp, target)
    if repaired:
        print("repaired the session-notes pre-commit in %s (now runs %s)" % (hooks, script), file=out)
    else:
        print("installed the session-notes pre-commit in %s%s" % (
            hooks, "; the previous hook moved to pre-commit.pre-session-notes and still runs"
            if chained else ""), file=out)
    return 0


def hook_present(common):
    t = os.path.join(common, "hooks", "pre-commit")
    return os.path.isfile(t) and HOOK_MARKER in open(t, errors="replace").read()


# ------------------------------------------------------------------ commands
def cmd_new(args, cfg):
    name = args.name
    if not NAME_RE.match(name) or git(os.getcwd(), "check-ref-format", "--branch", name,
                                      check=False).returncode != 0:
        raise Die(1, "bad name %r: letters, digits, . _ - only, no slash, starting alphanumeric" % name)
    main, common = repo_main()
    default = default_branch(main)
    base = getattr(args, "base", None)
    if base is not None and (not base.startswith(FEATURE_PREFIX) or
                             git(main, "check-ref-format", "--branch", base, check=False).returncode != 0):
        raise Die(1, "bad --base %r: expected feat/<name> (create it with: wt.py feature <name>)" % base)
    path = worktree_path(main, name, cfg)
    if os.path.lexists(path):
        raise Die(1, "%s already exists" % path)
    if git(main, "show-ref", "--verify", "--quiet", "refs/heads/" + name, check=False).returncode == 0:
        raise Die(1, "branch %r already exists" % name)
    r = git(main, "fetch", *(["--prune"] if base is not None else []), "origin", check=False)
    if r.returncode != 0:
        raise Die(1, "git fetch origin failed: %s" % r.stderr.strip())
    if base is not None and not has_remote_ref(main, base):
        raise Die(1, "origin/%s does not exist (create it with: wt.py feature %s)" % (
            base, base[len(FEATURE_PREFIX):]))
    if cfg["wt"]["root"] == "" and path.startswith(os.path.join(os.path.realpath(main), ".worktrees") + os.sep):
        ensure_exclude(common)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    git(main, "worktree", "add", path, "-b", name, "origin/" + (base or default))
    if base is not None:
        git(main, "config", "branch.%s.wt-base" % name, base)
    if not hook_present(common):
        if cfg["wt"]["pre_commit"]:
            try:
                install_hooks(main, out=sys.stderr)
            except (Die, OSError) as exc:
                print("warning: pre-commit hook not installed: %s" % getattr(exc, "msg", exc),
                      file=sys.stderr)
        else:
            hp = custom_hooks_path(main)
            if hp:
                print(own_hooks_message(main, hp), file=sys.stderr)
            else:
                print("pre-commit hook not installed (set [wt] pre_commit = true in the config, "
                      "or run wt.py install-hooks)", file=sys.stderr)
    print("worktree %s on branch %s (from origin/%s)" % (path, name, base or default), file=sys.stderr)
    print(path)
    return 0


def _feature_name(name):
    if not NAME_RE.match(name) or name.startswith(FEATURE_PREFIX):
        raise Die(1, "bad feature name %r: letters, digits, . _ - only (the feat/ prefix is added)" % name)
    return FEATURE_PREFIX + name


def cmd_feature(args, cfg):
    branch = _feature_name(args.name)
    main, common = repo_main()
    default = default_branch(main)
    if git(main, "check-ref-format", "--branch", branch, check=False).returncode != 0:
        raise Die(1, "bad feature name %r" % args.name)
    r = git(main, "fetch", "--prune", "origin", check=False)
    if r.returncode != 0:
        raise Die(1, "git fetch origin failed: %s" % r.stderr.strip())
    if has_remote_ref(main, branch) or git(main, "show-ref", "--verify", "--quiet",
                                           "refs/heads/" + branch, check=False).returncode == 0:
        raise Die(1, "branch %s already exists" % branch)
    if not has_remote_ref(main, default):
        raise Die(1, "origin/%s not found" % default)
    push = ["git", "push", "--force-with-lease=refs/heads/%s:" % branch, "origin",
            "refs/remotes/origin/%s:refs/heads/%s" % (default, branch)]
    if args.dry_run:
        print("dry run, nothing pushed:\n  " + shlex.join(push))
        return 0
    r = subprocess.run(push, cwd=main)
    if r.returncode != 0:
        raise Die(1, "git push failed")
    git(main, "fetch", "origin", check=False)
    print("created %s from origin/%s; start work with: wt.py new <name> --base %s" % (
        branch, default, branch))
    return 0


def _repo_and_branch():
    main, common = repo_main()
    default = default_branch(main)
    top = git(os.getcwd(), "rev-parse", "--show-toplevel", check=False).stdout.strip()
    if not top or os.path.realpath(top) == os.path.realpath(main):
        raise Die(2, "not inside a worktree (this is the main checkout)")
    branch = gout(top, "branch", "--show-current")
    if not branch or branch == default:
        raise Die(2, "the worktree is not on a non-default branch (on %r, default %r)"
                  % (branch, default))
    return main, default, top, branch


def cmd_pr(args, cfg):
    main, default, top, branch = _repo_and_branch()
    if is_dirty(top):
        raise Die(4, "the worktree has uncommitted changes; commit them first (wt does not "
                     "auto-commit)")
    title = args.title or gout(top, "log", "-1", "--format=%s")
    base = recorded_base(main, branch) or default
    push = ["git", "push", "-u", "origin", branch]
    create = ["gh", "pr", "create", "--head", branch, "--base", base, "--title", title,
              "--body", args.body or ""]
    if args.dry_run:
        print("dry run, nothing pushed or created (the merged-PR check needs the network and "
              "is skipped):")
        print("  " + shlex.join(push))
        print("  " + shlex.join(create))
        return 0
    gh = Gh(cfg)
    merged = None
    try:
        merged = gh.json(["pr", "list", "--head", branch, "--state", "merged",
                          "--json", "number,url", "--limit", "5"], top)
    except GhError as exc:
        print("warning: could not check for a merged PR (%s); continuing" % exc, file=sys.stderr)
    if merged:
        raise Die(5, "branch %r already has a MERGED PR (%s); the branch name is spent, start "
                     "a new one with: wt.py new <name>" % (branch, merged[0].get("url") or merged[0].get("number")))
    r = subprocess.run(push, cwd=top)
    if r.returncode != 0:
        raise Die(1, "git push failed")
    try:
        out = gh.run(create[1:], top)
    except GhError as exc:
        raise Die(1, "gh pr create failed: %s" % exc)
    print(out.strip())
    return 0


def _owner_repo(url):
    m = re.match(r"^https?://[^/]+/([^/]+)/([^/]+)/pull/\d+", url or "")
    if not m:
        raise Die(1, "cannot read owner/repo from PR url %r" % (url,))
    return m.group(1), m.group(2)


PR_FIELDS = "number,headRefName,headRefOid,state,url,title,baseRefName,isCrossRepository"


def _pr_number(name):
    m = re.fullmatch(r"#?(\d+)", name or "")
    return int(m.group(1)) if m else None


def _on_no_remote_branch(path):
    """True when the worktree's HEAD is on no remote branch (it holds commits that are not pushed).
    A tracking branch is not enough: a worktree pushed under another name tracks only its base."""
    r = git(path, "branch", "-r", "--contains", "HEAD", check=False)
    return r.returncode != 0 or not r.stdout.strip()


def is_fork(view):
    return view.get("isCrossRepository") is True


def fork_by_name_refusal(view):
    return Die(1, "PR #%s comes from a fork, so a local worktree or branch is not its head; nothing was "
                  "merged. Merge it by number: wt merge %s" % (view.get("number"), view.get("number")))


def pull_head(main, number, oid):
    """A fork PR's head sha, accepted only when origin's refs/pull/<N>/head agrees with gh. ls-remote,
    not fetch: nothing from the fork lands in this repo."""
    if not _SHA.match(oid):
        raise Die(4, "PR #%s: gh reports no usable head sha (%r); refusing" % (number, oid))
    ref = "refs/pull/%s/head" % number
    r = git(main, "ls-remote", "origin", ref, check=False)
    if r.returncode != 0:
        raise Die(4, "PR #%s: git ls-remote origin %s failed (%s), so gh's head %s cannot be "
                     "cross-checked; refusing" % (number, ref, r.stderr.strip(), oid))
    found = "".join(l.split("\t")[0] for l in r.stdout.splitlines() if l.split("\t")[-1] == ref)
    if found != oid:
        raise Die(4, "PR #%s: origin's %s is %s but gh reports head %s; refusing (retry if the PR was "
                     "just pushed)" % (number, ref, found or "missing", oid))
    return oid


def resolve_target(gh, main, name, allow_feature=True):
    """(path, branch, view). A worktree name or branch first, then a feat/ branch (merge only), then a
    PR number (`77` or `#77`): the PR's head branch and the worktree on it (same branch name, else same
    HEAD commit). `branch` is the LOCAL branch; the PR's own head name is view['headRefName'].
    A fork PR found by number has no path, and `branch` is its head name on the fork."""
    try:
        w = find_worktree(main, name)
        return w["path"], w["branch"], None
    except Die:
        if allow_feature and (name or "").startswith(FEATURE_PREFIX):
            # The final PR's head, feat/<name>, has no worktree: it is merged by branch name.
            return None, name, None
        num = _pr_number(name)
        if num is None:
            raise
    try:
        view = gh.json(["pr", "view", str(num), "--json", PR_FIELDS], main)
    except GhError as exc:
        raise Die(1, "gh failed: %s" % exc)
    ref, oid = view.get("headRefName") or "", view.get("headRefOid") or ""
    if is_fork(view):
        # Before any match by name or commit: the fork's owner picks the head branch name.
        return None, ref, view
    wts = [w for w in list_worktrees(main) if not w["main"]]
    for w in wts:
        if ref and w["branch"] == ref:
            return w["path"], w["branch"], view
    if allow_feature and ref.startswith(FEATURE_PREFIX):
        # Before the sha match: a fresh sub-PR worktree can sit at the feature tip.
        return None, ref, view
    same = [w for w in wts if oid and git(w["path"], "rev-parse", "HEAD", check=False).stdout.strip() == oid]
    if len(same) > 1:
        raise Die(1, "PR #%s (head %s): more than one worktree is at its head commit (%s); name the "
                     "worktree instead" % (num, ref or "?", ", ".join(w["branch"] or w["path"] for w in same)))
    if same:
        w = same[0]
        up = git(main, "rev-parse", "--abbrev-ref", "--symbolic-full-name", w["branch"] + "@{upstream}",
                 check=False)
        up_name = up.stdout.strip().split("/", 1)[-1] if up.returncode == 0 and "/" in up.stdout else ""
        # `wt new` tracks the branch it was cut from (the base), which is not a different head.
        cut_from = {view.get("baseRefName"), default_branch(main), recorded_base(main, w["branch"])}
        if up_name and up_name != ref and up_name not in cut_from:
            raise Die(1, "PR #%s (head %s): the worktree at its head commit is on %s, which tracks "
                         "origin/%s, not %s; refusing to guess. Name the worktree instead."
                      % (num, ref or "?", w["branch"], up_name, ref))
        return w["path"], w["branch"], view
    ahead = [w for w in wts if oid and w.get("branch") and git(
        w["path"], "merge-base", "--is-ancestor", oid, "HEAD", check=False).returncode == 0]
    hint = ""
    unpushed = [w for w in ahead if _on_no_remote_branch(w["path"])]
    stacked = [w for w in ahead if w not in unpushed]
    if unpushed:
        hint = (" A worktree holds commits on top of the PR's head that are not pushed (%s): push them, "
                "or name the worktree instead of the PR number." % ", ".join(w["branch"] for w in unpushed))
    elif stacked:
        hint = (" A worktree is stacked on the PR's head (%s); it is not this PR's worktree."
                % ", ".join(w["branch"] for w in stacked))
    raise Die(1, "PR #%s (head %s) has no worktree here (see: wt.py list).%s" % (num, ref or "?", hint))


def cmd_merge(args, cfg):
    main, common = repo_main()
    default = default_branch(main)
    gh = Gh(cfg)
    path, branch, view = resolve_target(gh, main, args.name)
    fork = view is not None and is_fork(view)   # by number; by name it is refused below
    if not fork and (not branch or branch == default):
        raise Die(1, "%s is not on a non-default branch" % (path or branch))
    r = git(main, "fetch", "origin", check=False)
    if r.returncode != 0:
        print("warning: git fetch origin failed (%s)" % r.stderr.strip(), file=sys.stderr)
    if path and is_dirty(path):
        raise Die(4, "%s has uncommitted changes; commit and push, then retry" % path)
    if fork:
        head = remote = pull_head(main, view["number"], view.get("headRefOid") or "")
    else:
        head = gout(path, "rev-parse", "HEAD") if path else \
            git(main, "rev-parse", "--verify", "-q", "refs/remotes/origin/" + branch, check=False).stdout.strip()
        if not head:
            raise Die(4, "origin/%s not found; nothing to merge" % branch)
        remote = git(main, "rev-parse", "--verify", "-q", "refs/remotes/origin/" + branch,
                     check=False).stdout.strip()
    if remote != head:
        # The PR's head branch may have another name on GitHub; its exact sha is compared below. Here
        # only the certain case is refused without asking gh: no origin branch points at HEAD at all.
        onorigin = git(main, "for-each-ref", "--points-at", head, "--format=%(refname)",
                       "refs/remotes/origin", check=False).stdout.strip()
        if not onorigin:
            raise Die(4, "local HEAD %s is not origin/%s (%s); push first (a PR from a fork is not "
                         "pushed: merge it by number, wt merge <N>)" % (
                head[:10], branch, remote[:10] or "branch not on origin"))
    try:
        if view is None:
            view = gh.json(["pr", "view", branch, "--json", PR_FIELDS], main)
            if is_fork(view):
                raise fork_by_name_refusal(view)
        owner, repo = _owner_repo(view.get("url"))
        login = gh.run(["api", "user", "--jq", ".login"], main).strip()
        comments = gh.json(["api", "--paginate",
                            "repos/%s/%s/issues/%s/comments" % (owner, repo, view["number"])], main)
    except GhError as exc:
        raise Die(1, "gh failed: %s" % exc)
    if not login:
        raise Die(1, "gh api user returned no login")
    if view.get("state") != "OPEN":
        raise Die(1, "PR #%s is %s, not OPEN" % (view["number"], view.get("state")))
    if view.get("headRefOid") != head:
        raise Die(4, "PR head %s is not local HEAD %s; push first" % (view.get("headRefOid"), head))
    head_ref = view.get("headRefName") or branch   # the PR's head branch on GitHub, whatever the local name
    # A worktree found by head commit (its local branch has another name than the PR's head) may be a
    # hand-made branch stacked on the PR head: merge it, but never remove what wt did not resolve by name.
    by_head = bool(path and head_ref != branch)
    rec = recorded_base(main, branch) if path else None
    if rec and view.get("baseRefName") and view["baseRefName"] != rec:
        raise Die(1, "PR #%s targets %s but %s was cut from %s (recorded by wt new --base); a retarget "
                     "after review is not what was reviewed. Retarget the PR back to %s, or "
                     "re-review and clear the record with: git config --unset branch.%s.wt-base"
                  % (view["number"], view["baseRefName"], branch, rec, rec, branch))
    ok, msg = check_gate(comments if isinstance(comments, list) else [], login, head)
    if not ok:
        raise Die(6, "verdict gate refused PR #%s: %s" % (view["number"], msg))
    print("verdict gate passed: %s" % msg)
    try:
        runs = _pages(gh.json(["api", "--paginate", "repos/%s/%s/commits/%s/check-runs?per_page=100"
                               % (owner, repo, head)], main), "check_runs")
        statuses = _pages(gh.json(["api", "repos/%s/%s/commits/%s/status?per_page=100"
                                   % (owner, repo, head)], main), "statuses")
    except GhError as exc:
        raise Die(8, "CI gate: could not read the checks for %s (%s); refusing" % (head[:10], exc))
    ok, msg = check_ci(runs, statuses)
    if not ok:
        raise Die(8, "CI gate refused PR #%s: %s" % (view["number"], msg))
    print("CI gate passed: %s" % msg)
    orp = "%s/%s" % (owner, repo)
    grant = merge_consent.find_grant(orp, view["number"])
    no_yes = None   # why this merge has no recorded yes (audit mode, #240); None when it has one
    if not grant:
        no_yes = ("the grant names no repository" if merge_consent.find_null_repo_grant(view["number"])
                  else "no grant")
    else:
        approved_at = newest_own_approve_time(comments if isinstance(comments, list) else [], login)
        # (the verdict gate above guarantees an own APPROVE exists, so None only means "no time to compare")
        if approved_at is not None and approved_at >= float(grant.get("ts") or 0):
            grant = None
            no_yes = "the newest APPROVE was posted at or after the yes"
    if grant and not args.dry_run and not merge_consent.consume_grant(orp, view["number"], head):
        grant = None   # the grant could not be spent: merge as "no recorded yes", spend nothing more
        no_yes = "the grant could not be spent"
    if grant:
        print("user consent found: authorized by the user's reply: %s" % grant.get("prompt"))
        print("  (if the user's reply sets a condition, asks a question, or takes the yes back, honor it "
              "before this merge)")
    else:
        print(no_yes_line(view["number"], orp, no_yes))
    base = view.get("baseRefName") or (recorded_base(main, branch) if path else None) or default
    if fork:
        # No open-PR lookup: an origin branch of the same name is unrelated.
        delete, why = False, "it belongs to the contributor's fork"
    else:
        delete, why = may_delete_head(head_ref, base, default, open_prs_targeting(gh, main, head_ref))
    merge = ["gh", "pr", "merge", str(view["number"]), "--squash"] + (["--delete-branch"] if delete else []) + [
        "--match-head-commit", head, "-R", "%s/%s" % (owner, repo)]
    print("PR #%s merges %s into %s" % (view["number"], head_ref, base))
    if not delete:
        print("remote branch %s will be kept: %s" % (head_ref, why))
    if args.dry_run:
        print("dry run, would do (PR base %s):" % base)
        if not grant:
            print("  merge without a recorded yes (spends nothing, posts no comment) and write the live "
                  "line `merged PR #%s without a recorded yes`" % view["number"])
        print("  " + shlex.join(merge))
        if path and by_head:
            print("  (worktree %s on branch %s is kept: it was matched by head commit, not by name)"
                  % (shlex.quote(path), shlex.quote(branch)))
        elif path:
            print("  git worktree remove %s" % shlex.quote(path))
            print("  git branch -D %s" % shlex.quote(branch))
        if base == default:
            print("  fast-forward the main checkout to origin/%s if it is on %s and git allows it" % (default, default))
        return 0
    if grant:
        # The yes was spent above (a failed store write must not leave a comment and an unspent grant);
        # now say so on the PR, then merge.
        import tempfile
        # Public comment: only the leading yes (or the typed `merge #N`); the rest of the reply stays local.
        note = consent_note(grant, cfg)
        fd, tmp = tempfile.mkstemp(prefix="consent-", suffix=".md")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(note)
            gh.run(["pr", "comment", str(view["number"]), "-R", orp, "--body-file", tmp], main)
        except GhError as exc:
            raise Die(1, comment_failed_refusal(view["number"], orp, exc))
        finally:
            os.unlink(tmp)
    try:
        gh.run(merge[1:], main)
    except GhError as exc:
        raise Die(1, merge_failed_refusal(view["number"], orp, exc))
    # Written right after the merge, before any cleanup that can raise: the audit line must survive it.
    _merge_live_line(main, view, branch, cfg, grant, head)
    now = git(path, "rev-parse", "HEAD", check=False).stdout.strip() if path else head
    if not path:
        print("merged PR #%s (%s into %s)" % (view["number"], branch, base))
    elif by_head:
        print("merged PR #%s; %s and branch %s are KEPT: the worktree was found by head commit, not by "
              "name (its branch is not %s). Remove them yourself when done." % (view["number"], path, branch, head_ref))
    elif now != head or is_dirty(path):
        print("merged PR #%s, but %s was NOT removed: it has new work since the gated head "
              "(%s). Branch %s kept." % (view["number"], path,
                                         "HEAD moved" if now != head else "uncommitted changes", branch))
    else:
        remove_worktree(main, path, branch)
        print("merged PR #%s; removed %s and branch %s" % (view["number"], path, branch))
    if base == default:
        print(ff_main(main, default))
    else:
        print("main checkout left alone: the PR merged into %s, not %s" % (base, default))
    return 0


def audit_file_path():
    """The durable merge record: append-only, never rewritten or trimmed (#318)."""
    return os.path.join(notes_config.state_home(), "audit", "merges.jsonl")


def append_audit_row(row, path=None):
    """Append ONE JSON line with a single O_APPEND write: concurrent merges cannot interleave and the
    file is never read back or rewritten."""
    path = path or audit_file_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = (json.dumps(row) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _merge_live_line(main, view, branch, cfg, grant, head=None):
    """Record the merge: the audit file row (the record, #318), then the live log line (the notice, #240)."""
    num = "merged PR #%s%s" % (view["number"], "" if grant else " without a recorded yes")
    text = num
    try:
        title = " ".join(str(view.get("title") or branch).split())
        tail = " (%s)" % view.get("url")
        limit = cfg["live"]["max_chars"]
        room = limit - len(num) - len(": ") - len(tail)
        if len(title) <= room:
            text = "%s: %s%s" % (num, title, tail)
        elif room >= 4:
            text = "%s: %s...%s" % (num, title[:room - 3], tail)
        else:
            text = num + tail
            if len(text) > limit:
                text = num
    except Exception:
        pass  # the live line falls back to the bare `merged PR #N` text
    _audit_file_row(view, branch, grant, head, text)
    try:
        import live
        written = live.add(main, text, cfg)
        if written is None and not grant:
            audit_loud(text, "this scope keeps no live log")
    except Exception as exc:
        if grant:
            print("warning: live context not updated (%s)" % exc, file=sys.stderr)
        else:
            audit_loud(text, exc)


def _audit_file_row(view, branch, grant, head, text):
    """Append the merge to the audit file, independent of the live log. Failure never changes the exit code."""
    import time
    path = None
    try:
        path = audit_file_path()
        url = str(view.get("url") or "")
        m = re.match(r"https?://[^/]+/([^/]+/[^/]+)/pull/", url)
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "repo": m.group(1) if m else "",
            "pr": view.get("number"),
            "title": " ".join(str(view.get("title") or branch).split()),
            "url": url,
        }
        if head:
            row["head"] = head
        row["recorded_yes"] = bool(grant)
        row["line"] = text
        append_audit_row(row, path)
    except Exception as exc:
        if grant:
            print("warning: audit file not updated (%s)" % exc, file=sys.stderr)
        else:
            print("wt: LOUD: audit line NOT recorded in %s: %s (%s)" % (path, text, exc), file=sys.stderr)


def cmd_sync(args, cfg):
    """Bring a PR branch up to date with its base by MERGING the base in and pushing plainly:
    no rebase, no force-push (a force-push is blocked in auto mode, and a hand-chained rebase once
    pushed a half-rebased HEAD)."""
    main, common = repo_main()
    default = default_branch(main)
    gh = Gh(cfg)
    path, branch, view = resolve_target(gh, main, args.name, allow_feature=False)
    if view is None:
        try:
            view = gh.json(["pr", "view", branch, "--json", PR_FIELDS], main)
        except GhError as exc:
            if "no pull requests found" not in str(exc).lower():
                raise Die(1, "gh failed, so the PR's base is unknown; refusing to guess: %s" % exc)
            view = {}
    if not isinstance(view, dict):
        view = {}
    if is_fork(view):
        raise Die(1, "PR #%s comes from a fork; not syncing. Its branch lives on the contributor's fork, "
                     "so a push to origin would create or move a branch in this repo. The contributor "
                     "updates it (or uses GitHub's \"Update branch\" button), and the new head needs a "
                     "fresh review." % view.get("number"))
    if view and view.get("state") not in (None, "OPEN"):
        raise Die(1, "PR #%s is %s, not OPEN; not syncing (a push would re-create a deleted branch)"
                  % (view.get("number"), view.get("state")))
    head_ref = view.get("headRefName") or branch
    if not branch or branch == default:
        raise Die(1, "%s is not on a non-default branch" % (path or branch))
    if branch.startswith(FEATURE_PREFIX) or head_ref.startswith(FEATURE_PREFIX):
        raise Die(1, "%s is a feature branch: syncing it with %s would put an unreviewed merge commit "
                     "into the final feature PR. A feature branch is updated only by merging reviewed "
                     "sub-PRs; resolve conflicts on a sub-PR branch (wt sync <sub-PR>) instead."
                  % (head_ref, default))
    if is_dirty(path):
        raise Die(4, "%s has uncommitted changes; commit them, then retry" % path)
    base = view.get("baseRefName") or recorded_base(main, branch) or default
    cmds = [["git", "fetch", "origin"], ["git", "merge", "--no-edit", "origin/" + base],
            ["git", "push", "origin", "HEAD:" + head_ref]]
    if args.dry_run:
        print("dry run, would do in %s:" % path)
        for c in cmds:
            print("  " + shlex.join(c))
        return 0
    r = git(path, "fetch", "origin", check=False)
    if r.returncode != 0:
        raise Die(1, "git fetch origin failed: %s" % r.stderr.strip())
    if git(path, "rev-parse", "--verify", "-q", "refs/remotes/origin/" + base, check=False).returncode != 0:
        raise Die(1, "origin/%s not found" % base)
    if git(path, "merge-base", "--is-ancestor", "origin/" + base, "HEAD", check=False).returncode == 0:
        here = gout(path, "rev-parse", "HEAD")
        there = git(path, "rev-parse", "--verify", "-q", "refs/remotes/origin/" + head_ref,
                    check=False).stdout.strip()
        if here != there:
            behind = bool(there) and git(path, "merge-base", "--is-ancestor", here, there,
                                         check=False).returncode == 0
            if behind:
                raise Die(4, "%s already contains origin/%s, but local HEAD %s is BEHIND origin/%s (%s): there "
                             "is nothing to push. Nothing was pushed. Update the worktree first: git -C %s "
                             "merge --ff-only origin/%s"
                          % (head_ref, base, here[:10], head_ref, there[:10], shlex.quote(path), head_ref))
            raise Die(4, "%s already contains origin/%s, but local HEAD %s is not origin/%s (%s): there are "
                         "unpushed commits (for example a merge left by a failed push). Nothing was pushed. "
                         "Push them with: git -C %s push origin HEAD:%s"
                      % (head_ref, base, here[:10], head_ref, there[:10] or "branch not on origin",
                         shlex.quote(path), head_ref))
        print("%s already contains origin/%s; nothing to sync, nothing pushed" % (head_ref, base))
        return 0
    r = git(path, "merge", "--no-edit", "origin/" + base, check=False)
    if r.returncode != 0:
        files = gout(path, "diff", "--name-only", "--diff-filter=U").splitlines()
        git(path, "merge", "--abort", check=False)
        print("merge of origin/%s conflicts in:" % base, file=sys.stderr)
        for f in files or ["(unknown; see: git merge origin/%s)" % base]:
            print("  " + f, file=sys.stderr)
        raise Die(5, "merge aborted, worktree left as it was, nothing pushed. Resolve the conflicts "
                     "by hand in %s (git merge origin/%s), commit, then push." % (path, base))
    r = git(path, "push", "origin", "HEAD:" + head_ref, check=False)
    if r.returncode != 0:
        raise Die(1, "push of %s failed (not forced): %s\nA local merge commit %s was LEFT in %s. "
                     "Retry the push with: git -C %s push origin HEAD:%s   or undo the merge with: "
                     "git -C %s reset --hard ORIG_HEAD"
                  % (head_ref, r.stderr.strip(), gout(path, "rev-parse", "HEAD")[:10], path,
                     shlex.quote(path), head_ref, shlex.quote(path)))
    print("merged origin/%s into %s and pushed it (no force)" % (base, head_ref))
    print("NOTE: the head sha changed, so any earlier APPROVE verdict no longer applies. "
          "A fresh review of the new head is needed before merging.")
    return 0


def _pr_state(gh, main, branch):
    try:
        prs = gh.json(["pr", "list", "--head", branch, "--state", "all",
                       "--json", "number,state,headRefOid", "--limit", "20"], main)
    except (GhError, Die):
        return None
    return prs if isinstance(prs, list) else []


def _summary(prs):
    if prs is None:
        return "?"
    if not prs:
        return "none"
    return "/".join(sorted({p.get("state", "?").lower() for p in prs}))


def cmd_list(args, cfg):
    main, common = repo_main()
    gh, note = Gh(cfg), None
    rows = 0
    for w in list_worktrees(main):
        if w["main"]:
            continue
        b = w["branch"]
        if w["missing"]:
            print("%-20s %-20s %s  missing; if it is really gone, run wt rm %s --force" % (
                os.path.basename(w["path"]), b or "(detached)", w["path"],
                os.path.basename(w["path"])))
            rows += 1
            continue
        prs = _pr_state(gh, main, b) if note is None and b else None
        if prs is None and b and note is None:
            note = "PR state unavailable (gh or token command failed)"
        ahead = unpushed(main, w["path"], b) if b else 0
        base = (recorded_base(main, b) if b else None) or default_branch(main)
        print("%-20s %-20s %s  %s  ahead=%d  pr=%s  base=%s" % (
            os.path.basename(w["path"]), b or "(detached)", w["path"],
            "dirty" if is_dirty(w["path"]) else "clean", ahead, _summary(prs), base))
        rows += 1
    if not rows:
        print("no worktrees besides the main checkout")
    if note:
        print("note: " + note, file=sys.stderr)
    return 0


def cmd_rm(args, cfg):
    main, common = repo_main()
    w = find_worktree(main, args.name)
    branch, path = w["branch"], w["path"]
    if not args.force and not w["missing"]:
        if is_dirty(path):
            raise Die(4, "%s has uncommitted changes (--force to discard them)" % path)
        if unpushed(main, path, branch):
            heads = (merged_heads(Gh(cfg), main, branch) or []) if branch else []
            if gout(path, "rev-parse", "HEAD") not in heads:
                raise Die(4, "%s has commits on no remote branch (%s) and no merged PR "
                             "covers them (--force to discard)" % (
                                 path, "detached HEAD" if not branch else "branch %r" % branch))
    if w["missing"]:
        if not args.force:
            raise Die(4, "the directory of worktree %s is missing or no longer a worktree (an "
                         "unmounted volume?); its "
                         "record may hold a staged index. If it is really gone, re-run with "
                         "--force to remove just this record" % path)
        r = git(main, "worktree", "remove", "--force", path, check=False)
        if r.returncode != 0:
            raise Die(1, "git worktree remove --force %s failed: %s. If something else now sits at "
                         "that path, the record is stale: check it, then run git worktree prune "
                         "(which removes EVERY stale record)" % (path, (r.stderr or r.stdout).strip()))
        print("removed the record of missing worktree %s (branch %s kept)" % (path, branch or "-"))
        return 0
    remove_worktree(main, path, branch, force=args.force)
    print("removed %s and branch %s" % (path, branch or "(detached)"))
    return 0


def cmd_gc(args, cfg):
    main, common = repo_main()
    gh = Gh(cfg)
    git(main, "fetch", "--prune", "origin", check=False)
    remove, skipped = [], []
    for w in list_worktrees(main):
        if w["main"]:
            continue
        if w["missing"]:
            print("missing: %s; if it is really gone, run wt rm %s --force" % (
                w["path"], os.path.basename(w["path"])))
            continue
        if not w["branch"]:
            continue  # detached: no PR or remote signal says it is finished
        b, path = w["branch"], w["path"]
        prs = _pr_state(gh, main, b) or []
        states = {p.get("state") for p in prs}
        reason = None
        if "OPEN" not in states and states & {"MERGED", "CLOSED"}:
            reason = "PR %s" % "/".join(sorted(s.lower() for s in states if s in ("MERGED", "CLOSED")))
        elif (git(main, "config", "--get", "branch.%s.remote" % b, check=False).returncode == 0
              and not has_remote_ref(main, b)):
            reason = "remote branch is gone"
        if not reason:
            continue
        if is_dirty(path):
            skipped.append((path, b, "uncommitted changes"))
            continue
        covered = gout(path, "rev-parse", "HEAD") in [p.get("headRefOid") for p in prs
                                                        if p.get("state") == "MERGED"]
        if not covered and unpushed(main, path, b, any_remote=True):
            skipped.append((path, b, "commits not on any remote branch"))
            continue
        remove.append((path, b, reason))
    for path, b, why in skipped:
        print("skipped  %s (%s): %s" % (path, b, why))
    if not remove:
        print("nothing to remove")
        return 0
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    for path, b, why in remove:
        print("straggler %s (%s): %s" % (path, b, why))
        if args.yes:
            go = True
        elif tty:
            go = input("remove %s? [y/N] " % path).strip().lower() in ("y", "yes")
        else:
            go = False
        if go:
            remove_worktree(main, path, b)
            print("removed  %s" % path)
    if not args.yes and not tty:
        print("not a terminal and no --yes: listed only, nothing removed")
    return 0


def cmd_feature_pr(args, cfg):
    branch = _feature_name(args.name)
    main, common = repo_main()
    default = default_branch(main)
    r = git(main, "fetch", "--prune", "origin", check=False)
    if r.returncode != 0:
        raise Die(1, "git fetch origin failed: %s" % r.stderr.strip())
    if not has_remote_ref(main, branch):
        raise Die(1, "origin/%s does not exist (create it with: wt.py feature %s)" % (branch, args.name))
    gh = Gh(cfg)
    tip = gout(main, "rev-parse", "origin/" + branch)
    rng = "origin/%s..origin/%s" % (default, branch)
    on_branch = set(gout(main, "rev-list", rng).split())
    try:
        found = gh.json(["pr", "list", "--base", branch, "--state", "merged",
                         "--json", "number,title,headRefOid,mergeCommit,url", "--limit", "100"], main)
        login = gh.run(["api", "user", "--jq", ".login"], main).strip()
    except GhError as exc:
        raise Die(1, "gh failed: %s" % exc)
    if not login:
        raise Die(1, "gh api user returned no login")
    found = [p for p in found if isinstance(p, dict)] if isinstance(found, list) else []
    # Only PRs whose merge commit is on the branch now: an older feat/<name> of the same name,
    # or a force-pushed one, does not count.
    subs = sorted((p for p in found if (p.get("mergeCommit") or {}).get("oid") in on_branch),
                  key=lambda p: p.get("number") or 0)
    verified, unverified = [], []
    for p in subs:
        try:
            owner, repo = _owner_repo(p.get("url"))
            comments = gh.json(["api", "--paginate", "repos/%s/%s/issues/%s/comments"
                                % (owner, repo, p["number"])], main)
            ok, msg = check_gate(comments if isinstance(comments, list) else [], login,
                                 p.get("headRefOid") or "")
        except (GhError, Die, KeyError) as exc:
            ok, msg = False, "could not read the PR's comments (%s)" % getattr(exc, "msg", exc)
        (verified if ok else unverified).append((p, msg))
    covered = {(p.get("mergeCommit") or {}).get("oid") for p, _ in verified}
    commits = gout(main, "log", "--first-parent", "--format=%H %s", rng).splitlines()
    uncovered = [c for c in commits if c.split(" ", 1)[0] not in covered]
    stat = gout(main, "diff", "--stat", "origin/%s...origin/%s" % (default, branch))
    one = lambda t: " ".join(str(t).split())
    lines = ["Final PR for feature `%s`: merges %s into %s." % (args.name, branch, default),
             "This body describes %s at %s; if the branch moves, run `wt feature-pr %s` again to refresh it."
             % (branch, tip, args.name), "",
             "Sub-PRs merged into %s whose review verdict was checked (newest APPROVE by the configured "
             "account at the PR's head sha):" % branch, ""]
    lines += ["- #%s %s (approved at %s)" % (p.get("number"), one(p.get("title")), p.get("headRefOid"))
              for p, _ in verified] or ["- none"]
    unv_oids = {(p.get("mergeCommit") or {}).get("oid") for p, _ in unverified}
    rows = ["#%s %s (%s)" % (p.get("number"), one(p.get("title")), why) for p, why in unverified]
    rows += ["%s (no merged sub-PR produced it)" % c for c in uncovered if c.split(" ", 1)[0] not in unv_oids]
    lines += ["", "NOT verified: review as new code (%d)" % len(rows), ""]
    lines += ["- " + r for r in rows] or ["- none"]
    lines += ["", "Combined diff against %s:" % default, "", "```", stat or "(empty)", "```"]
    body = "\n".join(lines) + "\n"
    title = args.title or "Feature: %s" % args.name
    print(body)
    try:
        existing = gh.json(["pr", "list", "--head", branch, "--state", "open",
                            "--json", "number,baseRefName,isCrossRepository", "--limit", "20"], main)
    except GhError as exc:
        raise Die(1, "gh failed: %s" % exc)
    existing = [p for p in (existing if isinstance(existing, list) else [])
                if isinstance(p, dict) and p.get("baseRefName") == default
                and not p.get("isCrossRepository")]
    if existing:
        cmd = ["pr", "edit", str(existing[0]["number"]), "--body", body]
        what = "refresh the body of PR #%s" % existing[0]["number"]
    else:
        cmd = ["pr", "create", "--head", branch, "--base", default, "--title", title, "--body", body]
        what = "open the PR"
    if args.dry_run:
        print("dry run, would %s: gh %s" % (what, shlex.join(cmd)))
        return 0
    try:
        out = gh.run(cmd, main)
    except GhError as exc:
        raise Die(1, "gh %s failed: %s" % (cmd[1], exc))
    print(out.strip())
    return 0


def cmd_install_hooks(args, cfg):
    return install_hooks(args.repo, dry_run=args.dry_run)


# ------------------------------------------------------------------ cli
def build_parser():
    ap = argparse.ArgumentParser(prog="wt.py", description="worktree + PR lifecycle")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("new")
    p.add_argument("name")
    p.add_argument("--base")
    p = sub.add_parser("feature")
    p.add_argument("name")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("feature-pr")
    p.add_argument("name")
    p.add_argument("--title")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("pr")
    p.add_argument("--title")
    p.add_argument("--body")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("merge")
    p.add_argument("name", nargs="?")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("sync")
    p.add_argument("name")
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("list")
    p = sub.add_parser("rm")
    p.add_argument("name")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("gc")
    p.add_argument("--yes", action="store_true")
    p = sub.add_parser("install-hooks")
    p.add_argument("repo", nargs="?")
    p.add_argument("--dry-run", action="store_true")
    return ap


COMMANDS = {"feature": cmd_feature, "feature-pr": cmd_feature_pr, "new": cmd_new, "pr": cmd_pr, "merge": cmd_merge, "sync": cmd_sync, "list": cmd_list, "rm": cmd_rm,
            "gc": cmd_gc, "install-hooks": cmd_install_hooks}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--selftest" in argv:
        return selftest()
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_usage(sys.stderr)
        return 1
    try:
        return COMMANDS[args.cmd](args, load_cfg())
    except Die as exc:
        print("wt: %s" % exc.msg, file=sys.stderr)
        return exc.code


# ------------------------------------------------------------------ selftest
STUB = r'''#!/usr/bin/env python3
import json, os, sys
d = os.environ["WT_STUB_DIR"]
a = sys.argv[1:]
with open(os.path.join(d, "gh.log"), "a") as fh:
    fh.write(json.dumps({"argv": a, "token": os.environ.get("GH_TOKEN")}) + "\n")
def canned(*names):
    for n in names:
        p = os.path.join(d, n)
        if os.path.exists(p):
            sys.stdout.write(open(p).read())
            return 0
    sys.stderr.write("stub: no canned file for %s\n" % (names,))
    return 1
if a[:2] == ["pr", "list"]:
    st = a[a.index("--state") + 1]
    if os.path.exists(os.path.join(d, "fail_list")):
        sys.stderr.write("stub: gh pr list failed\n"); sys.exit(1)
    if "--base" in a:
        n = "pr_list_base_%s_%s.json" % (st, a[a.index("--base") + 1].replace("/", "_"))
        if os.path.exists(os.path.join(d, n)):
            sys.exit(canned(n))
        print("[]"); sys.exit(0)
    head = a[a.index("--head") + 1]
    for n in ("pr_list_%s_%s.json" % (st, head), "pr_list_%s.json" % st):
        if os.path.exists(os.path.join(d, n)):
            sys.exit(canned(n))
    print("[]"); sys.exit(0)
if a[:2] == ["pr", "view"]:
    if os.path.exists(os.path.join(d, "fail_view")):
        sys.stderr.write("HTTP 502: bad gateway\n"); sys.exit(1)
    if os.path.exists(os.path.join(d, "no_pr")):
        sys.stderr.write('no pull requests found for branch "%s"\n' % a[2]); sys.exit(1)
    if a[2].isdigit() and os.path.exists(os.path.join(d, "pr_view.json")) \
            and json.load(open(os.path.join(d, "pr_view.json"))).get("number") != int(a[2]):
        sys.stderr.write("Could not resolve to a PullRequest with the number of %s\n" % a[2]); sys.exit(1)
    sys.exit(canned("pr_view.json"))
if a[:2] == ["api", "user"]:
    sys.exit(canned("login"))
if a[0] == "api" and a[-1].endswith("/comments"):
    sys.exit(canned("comments_%s.json" % a[-1].split("/")[-2], "comments.json"))
if a[0] == "api" and any("/check-runs" in x for x in a):
    sys.exit(canned("check_runs.json")) if os.path.exists(os.path.join(d, "check_runs.json")) else sys.exit(print('{"total_count": 0, "check_runs": []}') or 0)
if a[0] == "api" and any("/status" in x for x in a):
    sys.exit(canned("status.json")) if os.path.exists(os.path.join(d, "status.json")) else sys.exit(print('{"state": "pending", "statuses": []}') or 0)
if a[:2] == ["pr", "comment"]:
    if os.path.exists(os.path.join(d, "fail_comment")):
        sys.stderr.write("stub: comment failed\n"); sys.exit(1)
    print("https://github.com/example/proj/pull/7#issuecomment-9"); sys.exit(0)
if a[:2] == ["pr", "edit"]:
    print("https://github.com/example/proj/pull/%s" % a[2]); sys.exit(0)
if a[:2] == ["pr", "create"]:
    print("https://github.com/example/proj/pull/7"); sys.exit(0)
if a[:2] == ["pr", "merge"]:
    h = os.path.join(d, "merge_hook")
    if os.path.exists(h):
        os.system(open(h).read())
    sys.exit(0)
sys.stderr.write("stub: unhandled %s\n" % a); sys.exit(1)
'''


# Test-only launcher: runs a wt.py under test with the grant file pointed at a temp path by
# patching the module constant in-process. No environment variable can do this.
TEST_LAUNCH = (
    "import importlib.util, sys\n"
    "p, g = sys.argv[1], sys.argv[2]\n"
    "spec = importlib.util.spec_from_file_location('wt_under_test', p)\n"
    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
    "m.merge_consent.GRANTS_PATH_OVERRIDE = g\n"
    "sys.exit(m.main(sys.argv[3:]))\n")

# Test-only launcher like TEST_LAUNCH, plus a snippet (argv[3]) run on the loaded module before main:
# it stands in for a race or an isolated scope that a plain child cannot reproduce.
TEST_LAUNCH_PATCHED = (
    "import importlib.util, sys\n"
    "p, g, patch = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "spec = importlib.util.spec_from_file_location('wt_under_test', p)\n"
    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
    "m.merge_consent.GRANTS_PATH_OVERRIDE = g\n"
    "exec(patch)\n"
    "sys.exit(m.main(sys.argv[4:]))\n")


def selftest():
    import tempfile
    import time
    fails = []

    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(detail)))
        if not cond:
            fails.append(name)

    here = os.path.realpath(__file__)
    with tempfile.TemporaryDirectory() as t0:
        T = os.path.realpath(t0)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        stubdir = os.path.join(T, "stub")
        os.makedirs(stubdir)
        gh_path = os.path.join(T, "gh-stub")
        with open(gh_path, "w") as fh:
            fh.write(STUB)
        os.chmod(gh_path, 0o755)
        cfgfile = os.path.join(T, "config.toml")
        env.update(HOME=os.path.join(T, "home"), SESSION_NOTES_CONFIG=cfgfile, WT_GH=gh_path,
                   WT_STUB_DIR=stubdir, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        os.makedirs(env["HOME"])
        os.environ.update({k: env[k] for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")})

        def write_cfg(extra="", cap=1024, public=(), terms=None, pre_commit=True):
            with open(cfgfile, "w") as fh:
                fh.write('[wt]\ntoken_command = "echo test-token"\nsize_cap_kb = %d\n' % cap)
                fh.write("pre_commit = %s\n" % ("true" if pre_commit else "false"))
                fh.write("public_repos = [%s]\n" % ", ".join('"%s"' % p for p in public))
                if terms:
                    fh.write('leak_terms = "%s"\n' % terms)
                fh.write(extra)

        def sh(args, cwd, stdin=None):
            r = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)
            return r.returncode, r.stdout, r.stderr

        def g(cwd, *a):
            rc, out, err = sh(["git"] + list(a), cwd)
            if rc != 0:
                raise RuntimeError("git %s: %s" % (a, err))
            return out.strip()

        grants_file = os.path.join(T, "grants", "grants.json")
        merge_consent.GRANTS_PATH_OVERRIDE = grants_file   # in-process reads; the children get it via TEST_LAUNCH

        def wt(cwd, *a):
            return sh([sys.executable, "-c", TEST_LAUNCH, here, grants_file] + list(a), cwd)

        def log():
            p = os.path.join(stubdir, "gh.log")
            return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

        def reset_stub():
            for f in os.listdir(stubdir):
                os.remove(os.path.join(stubdir, f))

        def canned(name, obj):
            with open(os.path.join(stubdir, name), "w") as fh:
                fh.write(obj if isinstance(obj, str) else json.dumps(obj))

        def mkrepo(name, tracked_claude=False, with_origin=True):
            r = os.path.join(T, name)
            os.makedirs(r)
            g(r, "init", "-q")
            g(r, "symbolic-ref", "HEAD", "refs/heads/main")
            open(os.path.join(r, "README"), "w").write("hi\n")
            if tracked_claude:
                open(os.path.join(r, "CLAUDE.md"), "w").write("x\n")
            g(r, "add", "-A")
            g(r, "commit", "-q", "-m", "init", "--no-verify")
            if with_origin:
                o = os.path.join(T, name + ".git")
                g(T, "init", "-q", "--bare", o)
                g(r, "remote", "add", "origin", o)
                g(r, "push", "-q", "-u", "origin", "main")
                g(r, "remote", "set-head", "origin", "main")
            return r

        def commit(wtp, fname, text="x\n", msg="c"):
            open(os.path.join(wtp, fname), "w").write(text)
            g(wtp, "add", fname)
            return sh(["git", "commit", "-q", "-m", msg], wtp)

        write_cfg()
        R = mkrepo("proj")

        # parse_verdict / verdict_line
        sha = "a" * 40
        check("parse: approve", parse_verdict("Review verdict: APPROVE " + sha + "\nbody") == (APPROVE, sha))
        check("parse: changes, CRLF", parse_verdict("Review verdict: CHANGES %s\r\nx" % sha) == (CHANGES, sha))
        check("parse: not first line", parse_verdict("hello\nReview verdict: APPROVE " + sha) is None)
        check("parse: leading space/quote", parse_verdict(" Review verdict: APPROVE " + sha) is None
              and parse_verdict("> Review verdict: APPROVE " + sha) is None)
        check("parse: short or upper sha", parse_verdict("Review verdict: APPROVE abc123") is None
              and parse_verdict("Review verdict: APPROVE " + "A" * 40) is None)
        check("parse: trailing junk", parse_verdict("Review verdict: APPROVE %s extra" % sha) is None)
        check("parse: lowercase verdict", parse_verdict("Review verdict: approve " + sha) is None)
        check("parse: empty/None", parse_verdict("") is None and parse_verdict(None) is None)
        check("verdict_line round trip", parse_verdict(verdict_line(APPROVE, sha)) == (APPROVE, sha))
        try:
            verdict_line("MAYBE", sha)
            check("verdict_line rejects bad verdict", False)
        except ValueError:
            check("verdict_line rejects bad verdict", True)

        # location rule (pure)
        cfg0 = notes_config.load(cfgfile)
        check("location: default nested", worktree_path(R, "x", cfg0) == os.path.join(R, ".worktrees", "x"))
        R2 = mkrepo("tracked", tracked_claude=True, with_origin=False)
        check("location: tracked CLAUDE.md -> hidden sibling",
              worktree_path(R2, "x", cfg0) == os.path.join(T, ".tracked-worktrees", "x"))
        cfg1 = dict(cfg0, wt=dict(cfg0["wt"], root=os.path.join(T, "wts")))
        check("location: [wt].root", worktree_path(R, "x", cfg1) == os.path.join(T, "wts", "proj", "x"))
        cfg2 = dict(cfg1, scopes=[{"name": "a", "root": T, "worktree_root": os.path.join(T, "sw-outer")},
                                  {"name": "b", "root": R, "worktree_root": os.path.join(T, "sw-inner")},
                                  {"name": "c", "root": R, "worktree_root": ""}])
        check("location: deepest scope with worktree_root wins over [wt].root",
              worktree_path(R, "x", cfg2) == os.path.join(T, "sw-inner", "x"))

        # new
        rc, out, err = wt(R, "new", "feat1")
        P1 = os.path.join(R, ".worktrees", "feat1")
        check("new: creates the worktree and prints its path", rc == 0 and out.strip() == P1
              and os.path.isdir(P1), (rc, out, err))
        check("new: branch from origin/main", g(P1, "branch", "--show-current") == "feat1")
        ex = open(os.path.join(R, ".git", "info", "exclude")).read().splitlines()
        check("new: exclude line added once", ex.count(EXCLUDE_LINE) == 1)
        check("new: hook installed on first sight",
              hook_present(os.path.join(R, ".git")), err)
        rc, out, err = wt(R, "new", "feat1")
        check("new: refuses an existing path/branch", rc == 1, (rc, err))
        rc, out, err = wt(R, "new", "bad/name")
        check("new: refuses a slash", rc == 1)
        wt(R, "new", "feat2")
        ex = open(os.path.join(R, ".git", "info", "exclude")).read().splitlines()
        check("new: exclude idempotent", ex.count(EXCLUDE_LINE) == 1)
        check("new: main checkout stays clean (worktrees excluded)", gout(R, "status", "--porcelain") == "")
        rc, out, err = wt(P1, "new", "fromwt")
        check("new: works from inside a worktree",
              rc == 0 and out.strip() == os.path.join(R, ".worktrees", "fromwt"), (rc, out, err))
        rc, out, err = wt(R, "rm", "fromwt")
        check("rm: fresh clean worktree removes", rc == 0 and not os.path.exists(os.path.join(R, ".worktrees", "fromwt")), err)

        # pr
        r = commit(P1, "a.txt", "a\n", "add a")
        check("hook lets a clean commit through", r[0] == 0, r)
        reset_stub()
        rc, out, err = wt(P1, "pr", "--dry-run", "--title", "My change")
        check("pr --dry-run prints push + create, runs nothing remote",
              rc == 0 and "git push -u origin feat1" in out and "gh pr create" in out
              and "'My change'" in out and not log()
              and g(R, "ls-remote", "--heads", "origin", "feat1") == "", (rc, out, err))
        open(os.path.join(P1, "dirty.txt"), "w").write("d\n")
        rc, out, err = wt(P1, "pr", "--title", "t")
        check("pr refuses a dirty tree (4)", rc == 4 and not log(), (rc, err))
        os.remove(os.path.join(P1, "dirty.txt"))
        rc, out, err = wt(R, "pr")
        check("pr refuses outside a worktree (2)", rc == 2, (rc, err))
        canned("pr_list_merged.json", [{"number": 3, "url": "https://github.com/example/proj/pull/3"}])
        rc, out, err = wt(P1, "pr", "--title", "t")
        check("pr refuses a branch with a MERGED PR (5)", rc == 5 and "--state" in log()[0]["argv"]
              and "merged" in log()[0]["argv"] and g(R, "ls-remote", "--heads", "origin", "feat1") == "",
              (rc, err, log()))
        reset_stub()
        open(os.path.join(stubdir, "fail_list"), "w").write("1")
        rc, out, err = wt(P1, "pr", "--title", "Real title")
        check("pr: gh lookup failure warns and proceeds", rc == 0 and "warning" in err
              and "pull/7" in out and g(R, "ls-remote", "--heads", "origin", "feat1") != "", (rc, out, err))
        check("pr: token exported to gh", all(e["token"] == "test-token" for e in log()))
        check("pr: create carries the title",
              any(e["argv"][:2] == ["pr", "create"] and "Real title" in e["argv"] for e in log()))

        # merge gate
        head = g(P1, "rev-parse", "HEAD")
        view = {"number": 7, "headRefOid": head, "state": "OPEN",
                "url": "https://github.com/example/proj/pull/7"}

        def grant(pr, repo="example/proj", age=0, prompt="yes", used=False):
            """Seed the user's yes in the grant file, as the merge_consent hook records it."""
            os.makedirs(os.path.dirname(grants_file), exist_ok=True)
            cur = merge_consent._read(grants_file)
            cur.append({"repo": repo, "pr": pr, "ts": time.time() - age, "prompt": prompt,
                        "session": "s", "used": used})
            merge_consent._write(grants_file, cur)

        def setup_gate(comments, login="me", v=view, consent=True):
            reset_stub()
            canned("pr_view.json", v)
            canned("login", login + "\n")
            canned("comments.json", comments)
            if os.path.exists(grants_file):
                os.remove(grants_file)
            if consent:
                grant(v["number"])

        def cm(login, body, ts, i):
            return {"id": i, "created_at": ts, "user": {"login": login}, "body": body}

        setup_gate([])
        rc, out, err = wt(P1, "merge")
        check("merge refuses with no verdict (6)", rc == 6 and "no review verdict" in err, (rc, err))
        setup_gate([cm("me", verdict_line(APPROVE, head), "2026-01-01T00:00:00Z", 1),
                    cm("me", verdict_line(CHANGES, head), "2026-01-02T00:00:00Z", 2)])
        rc, out, err = wt(P1, "merge")
        check("merge refuses when the newest is CHANGES (6)", rc == 6 and "newest verdict is CHANGES" in err, (rc, err))
        setup_gate([cm("me", verdict_line(APPROVE, "b" * 40), "2026-01-01T00:00:00Z", 1)])
        rc, out, err = wt(P1, "merge")
        check("merge refuses an APPROVE on a stale sha (6)", rc == 6 and "approved sha" in err, (rc, err))
        setup_gate([cm("stranger", verdict_line(APPROVE, head), "2026-01-01T00:00:00Z", 1)])
        rc, out, err = wt(P1, "merge")
        check("merge refuses an APPROVE from another author (6)", rc == 6 and "other authors" in err, (rc, err))
        setup_gate([cm("me", verdict_line(CHANGES, head), "2026-01-01T00:00:00Z", 1),
                    cm("stranger", verdict_line(APPROVE, head), "2026-01-02T00:00:00Z", 2)])
        rc, out, err = wt(P1, "merge")
        check("a stranger's newer APPROVE does not override my CHANGES (6)", rc == 6, (rc, err))
        check("refusals never reached gh pr merge", not any(e["argv"][:2] == ["pr", "merge"] for e in log()))

        ok_comments = [cm("me", "looks fine\n", "2026-01-01T00:00:00Z", 1),
                       cm("me", verdict_line(APPROVE, head) + "\nnotes", "2026-01-02T00:00:00Z", 2)]
        setup_gate(ok_comments)
        rc, out, err = wt(P1, "merge", "--dry-run")
        check("merge --dry-run checks the gate and changes nothing",
              rc == 0 and "gh pr merge 7 --squash --delete-branch --match-head-commit %s -R example/proj" % head in out
              and os.path.isdir(P1) and not any(e["argv"][:2] == ["pr", "merge"] for e in log()), (rc, out, err))
        rc, out, err = wt(R, "merge", "feat1")
        merge_calls = [e["argv"] for e in log() if e["argv"][:2] == ["pr", "merge"]]
        check("merge passes with a correct APPROVE, by name from the main checkout",
              rc == 0 and merge_calls == [["pr", "merge", "7", "--squash", "--delete-branch",
                                           "--match-head-commit", head, "-R", "example/proj"]], (rc, out, err, merge_calls))
        check("merge removed the worktree and the local branch",
              not os.path.exists(P1) and g(R, "branch", "--list", "feat1") == "")
        lv = os.path.join(env["HOME"], ".local", "state", "session-notes", "live", "live-context.md")
        check("merge wrote a live-context line",
              os.path.exists(lv) and "merged PR #7: feat1 (https://github.com/example/proj/pull/7)" in open(lv).read(),
              open(lv).read() if os.path.exists(lv) else "no file")
        check("merge reports the main checkout fast-forward state",
              "main checkout" in out and ("fast-forwarded" in out or "up to date" in out), out)

        # merge: dirty / unpushed
        P2 = os.path.join(R, ".worktrees", "feat2")
        commit(P2, "b.txt")
        reset_stub()
        rc, out, err = wt(P2, "merge")
        check("merge refuses unpushed commits (4)", rc == 4 and "not origin/feat2" in err and not log(), (rc, err))
        g(P2, "push", "-q", "-u", "origin", "feat2")
        open(os.path.join(P2, "d.txt"), "w").write("d\n")
        rc, out, err = wt(P2, "merge")
        check("merge refuses a dirty tree (4)", rc == 4 and "uncommitted" in err, (rc, err))
        os.remove(os.path.join(P2, "d.txt"))

        # merge: an unrelated untracked file in the main checkout does not block the fast-forward (#141)
        head2 = g(P2, "rev-parse", "HEAD")
        setup_gate([cm("me", verdict_line(APPROVE, head2), "2026-01-02T00:00:00Z", 2)], v=dict(view, headRefOid=head2))
        open(os.path.join(R, "stray.txt"), "w").write("s\n")
        os.remove(lv)
        os.mkdir(lv)  # the live file path is now a directory: live.add must fail
        sclone = os.path.join(T, "stray-clone")
        canned("merge_hook", "git clone -q -b main %s %s && git -C %s "
                             "commit -q --no-verify --allow-empty -m sq && git -C %s push -q origin HEAD:main"
               % tuple(shlex.quote(x) for x in (os.path.join(T, "proj.git"), sclone, sclone, sclone)))
        rc, out, err = wt(P2, "merge")
        os.remove(os.path.join(stubdir, "merge_hook"))
        check("merge fast-forwards (HEAD really moves) despite an unrelated untracked file (#141)",
              rc == 0 and "fast-forwarded to origin/main" in out and "not fast-forwarded" not in out
              and os.path.exists(os.path.join(R, "stray.txt")), (rc, out, err))
        check("a failing live-context write only warns: rc 0, merge output intact",
              "warning: live context not updated" in err and "merged PR #7" in out, (rc, out, err))
        os.rmdir(lv)
        os.remove(os.path.join(R, "stray.txt"))

        # list / gc / rm
        def pushed_wt(name, files=True):
            wt(R, "new", name)
            p = os.path.join(R, ".worktrees", name)
            if files:
                commit(p, name + ".txt", name + "\n")
                g(p, "push", "-q", "-u", "origin", name)
            return p, g(p, "rev-parse", "HEAD")

        gm, gm_sha = pushed_wt("gcmerged")
        gd, gd_sha = pushed_wt("gcdirty")
        gu, gu_sha = pushed_wt("gcunpushed")
        go_, go_sha = pushed_wt("gcopen")
        open(os.path.join(gd, "wip.txt"), "w").write("w\n")
        commit(gu, "more.txt", "m\n", "local only")
        reset_stub()
        mrg = lambda sha_: [{"number": 9, "state": "MERGED", "headRefOid": sha_}]
        canned("pr_list_all_gcmerged.json", mrg(gm_sha))
        canned("pr_list_all_gcdirty.json", mrg(gd_sha))
        canned("pr_list_all_gcunpushed.json", mrg("c" * 40))
        canned("pr_list_all_gcopen.json", [{"number": 10, "state": "OPEN", "headRefOid": go_sha}])
        rc, out, err = wt(R, "list")
        check("list shows worktrees with dirty and PR state",
              rc == 0 and "gcdirty" in out and "dirty" in out and "pr=merged" in out and "pr=open" in out, out)
        rc, out, err = wt(R, "gc")
        check("gc without a TTY and without --yes only lists",
              rc == 0 and "gcmerged" in out and os.path.isdir(gm) and "listed only" in out, (rc, out, err))
        check("gc skips a dirty and an unpushed straggler, says why",
              "skipped" in out and "uncommitted changes" in out and "commits not on any remote branch" in out, out)
        check("gc never lists an OPEN PR's worktree", "straggler %s" % go_ not in out, out)
        rc, out, err = wt(R, "gc", "--yes")
        check("gc --yes removes only the clean merged one",
              rc == 0 and not os.path.exists(gm) and os.path.isdir(gd) and os.path.isdir(gu)
              and os.path.isdir(go_) and g(R, "branch", "--list", "gcmerged") == "", (rc, out, err))
        rc, out, err = wt(R, "rm", "gcdirty")
        check("rm refuses a dirty worktree (4)", rc == 4, (rc, err))
        rc, out, err = wt(R, "rm", "gcunpushed")
        check("rm refuses unpushed commits (4)", rc == 4, (rc, err))
        rc, out, err = wt(R, "rm", "gcunpushed", "--force")
        check("rm --force removes it", rc == 0 and not os.path.exists(gu), (rc, err))
        rc, out, err = wt(R, "rm", "nope")
        check("rm unknown name fails (1)", rc == 1)

        # B1: a push (new work) landing around the merge keeps the worktree
        rw, rw_sha = pushed_wt("racewt")
        setup_gate([cm("me", verdict_line(APPROVE, rw_sha), "2026-01-02T00:00:00Z", 2)],
                   v=dict(view, headRefOid=rw_sha))
        canned("merge_hook", "echo late > %s" % shlex.quote(os.path.join(rw, "late.txt")))
        rc, out, err = wt(rw, "merge")
        check("merge keeps a worktree that gained work during the merge, and says so",
              rc == 0 and os.path.isdir(rw) and "NOT removed" in out
              and g(R, "branch", "--list", "racewt") != "", (rc, out, err))
        check("merge pins the gated head with --match-head-commit",
              any(e["argv"][:2] == ["pr", "merge"] and e["argv"][e["argv"].index("--match-head-commit") + 1] == rw_sha
                  for e in log()))
        os.remove(os.path.join(stubdir, "merge_hook"))

        # #135: the merge lands on the remote's default branch; the main checkout must end at it
        fw, fw_sha = pushed_wt("ffwt")
        setup_gate([cm("me", verdict_line(APPROVE, fw_sha), "2026-01-02T00:00:00Z", 2)],
                   v=dict(view, headRefOid=fw_sha))
        clone = os.path.join(T, "squash-clone")
        canned("merge_hook", "git clone -q -b main %s %s && git -C %s "
                             "commit -q --no-verify --allow-empty -m squash && git -C %s push -q origin HEAD:main"
               % tuple(shlex.quote(x) for x in (os.path.join(T, "proj.git"), clone, clone, clone)))
        rc, out, err = wt(fw, "merge")
        tip = g(os.path.join(T, "proj.git"), "rev-parse", "main")
        check("#135: merge fetches after the merge and fast-forwards the main checkout to the new tip",
              rc == 0 and g(R, "rev-parse", "HEAD") == tip and "fast-forwarded to origin/main" in out
              and "already up to date" not in out, (rc, out, err, tip, g(R, "rev-parse", "HEAD")))
        os.remove(os.path.join(stubdir, "merge_hook"))

        # #136 review: a remote tag named like the default branch must not defeat the fetch
        g(clone, "tag", "main", "HEAD~1")
        g(clone, "push", "-q", "origin", "refs/tags/main")
        g(clone, "commit", "-q", "--no-verify", "--allow-empty", "-m", "squash2")
        g(clone, "push", "-q", "origin", "HEAD:refs/heads/main")
        tip2 = g(os.path.join(T, "proj.git"), "rev-parse", "refs/heads/main")
        msg = ff_main(R, "main")
        check("#136: a remote tag named `main` does not stop the fast-forward to the branch tip",
              g(R, "rev-parse", "HEAD") == tip2 and "fast-forwarded to origin/main" in msg, (msg, tip2))
        g(clone, "push", "-q", "origin", ":refs/tags/main")
        sh(["git", "tag", "-d", "main"], R)
        # #136 review: a failed fetch says so and leaves the checkout where it was
        good_url = g(R, "remote", "get-url", "origin")
        g(R, "remote", "set-url", "origin", os.path.join(T, "no-such-remote.git"))
        before_fail = g(R, "rev-parse", "HEAD")
        msg = ff_main(R, "main")
        g(R, "remote", "set-url", "origin", good_url)
        check("#136: a failed post-merge fetch is reported and moves nothing",
              "git fetch origin main failed" in msg and g(R, "rev-parse", "HEAD") == before_fail, msg)

        # #141: a dirty main checkout is fast-forwarded unless the merge would overwrite the change
        g(clone, "pull", "-q", "origin", "main")
        # (a) dirty tracked file the merge does not touch
        open(os.path.join(R, "mine.txt"), "w").write("m\n")
        g(R, "add", "mine.txt")
        g(R, "commit", "-q", "--no-verify", "-m", "mine")
        g(R, "push", "-q", "origin", "main")
        g(clone, "pull", "-q", "origin", "main")
        open(os.path.join(clone, "new_a.txt"), "w").write("a\n")
        g(clone, "add", "new_a.txt")
        g(clone, "commit", "-q", "--no-verify", "-m", "adds a")
        g(clone, "push", "-q", "origin", "HEAD:main")
        tip_a = g(clone, "rev-parse", "HEAD")
        open(os.path.join(R, "mine.txt"), "w").write("dirty edit\n")
        msg = ff_main(R, "main")
        check("#141 (a): a dirty tracked file the merge does not touch is fast-forwarded, edit intact",
              g(R, "rev-parse", "HEAD") == tip_a and "fast-forwarded to origin/main" in msg
              and open(os.path.join(R, "mine.txt")).read() == "dirty edit\n", (msg, tip_a))
        g(R, "checkout", "-q", "--", "mine.txt")
        # (b) dirty tracked file the merge changes
        open(os.path.join(clone, "mine.txt"), "w").write("upstream change\n")
        g(clone, "commit", "-q", "--no-verify", "-am", "changes mine")
        g(clone, "push", "-q", "origin", "HEAD:main")
        tip_b = g(clone, "rev-parse", "HEAD")
        open(os.path.join(R, "mine.txt"), "w").write("local edit\n")
        before_b = g(R, "rev-parse", "HEAD")
        msg = ff_main(R, "main")
        check("#141 (b): a dirty tracked file the merge changes is not fast-forwarded, named, edit intact",
              msg.startswith("main checkout not fast-forwarded:") and "mine.txt" in msg
              and g(R, "rev-parse", "HEAD") == before_b != tip_b
              and open(os.path.join(R, "mine.txt")).read() == "local edit\n", (msg, before_b, tip_b))
        g(R, "checkout", "-q", "--", "mine.txt")
        g(R, "merge", "-q", "--ff-only", "origin/main")
        # (c) untracked file at a path the merge adds
        open(os.path.join(clone, "added_c.txt"), "w").write("upstream\n")
        g(clone, "add", "added_c.txt")
        g(clone, "commit", "-q", "--no-verify", "-m", "adds c")
        g(clone, "push", "-q", "origin", "HEAD:main")
        open(os.path.join(R, "added_c.txt"), "w").write("local untracked\n")
        before_c = g(R, "rev-parse", "HEAD")
        msg = ff_main(R, "main")
        check("#141 (c): an untracked file where the merge adds one is not fast-forwarded, intact",
              msg.startswith("main checkout not fast-forwarded:") and "added_c.txt" in msg
              and g(R, "rev-parse", "HEAD") == before_c
              and open(os.path.join(R, "added_c.txt")).read() == "local untracked\n", (msg,))
        os.remove(os.path.join(R, "added_c.txt"))
        g(R, "merge", "-q", "--ff-only", "origin/main")
        # (d) on another branch: unchanged
        g(R, "checkout", "-q", "-b", "elsewhere")
        msg = ff_main(R, "main")
        g(R, "checkout", "-q", "main")
        g(R, "branch", "-q", "-D", "elsewhere")
        check("#141 (d): a main checkout on another branch is left alone, as before",
              "not fast-forwarded: it is on 'elsewhere', not 'main'" in msg, msg)

        # (e) B1: an ignored local file at a path the merge starts tracking is never overwritten
        ign = os.path.join(R, ".git", "info", "exclude")
        open(ign, "a").write("local.env\nnotes\n")
        open(os.path.join(R, "local.env"), "w").write("MY ONLY COPY\n")
        os.makedirs(os.path.join(R, "notes"))
        open(os.path.join(R, "notes", "n.txt"), "w").write("my notes\n")
        open(os.path.join(R, "mine.txt"), "w").write("unrelated dirty\n")
        open(os.path.join(clone, "local.env"), "w").write("UPSTREAM\n")
        g(clone, "add", "local.env")
        g(clone, "commit", "-q", "--no-verify", "-m", "tracks local.env")
        g(clone, "push", "-q", "origin", "HEAD:main")
        before_e = g(R, "rev-parse", "HEAD")
        msg = ff_main(R, "main")
        check("#141 (e): an ignored local file where the merge adds one is refused, named, intact",
              msg.startswith("main checkout not fast-forwarded:") and "local.env" in msg
              and g(R, "rev-parse", "HEAD") == before_e
              and open(os.path.join(R, "local.env")).read() == "MY ONLY COPY\n", (msg,))
        os.remove(os.path.join(R, "local.env"))
        g(R, "merge", "-q", "--ff-only", "origin/main")
        # (e2) the ignored-directory form: the merge adds a file named like the ignored dir
        g(R, "rm", "-q", "-f", "--cached", "local.env")
        g(R, "checkout", "-q", "--", "mine.txt")
        open(os.path.join(R, "mine.txt"), "w").write("unrelated dirty\n")
        open(os.path.join(clone, "notes"), "w").write("a file\n")
        g(clone, "add", "notes")
        g(clone, "commit", "-q", "--no-verify", "-m", "tracks a file named notes")
        g(clone, "push", "-q", "origin", "HEAD:main")
        before_e2 = g(R, "rev-parse", "HEAD")
        msg = ff_main(R, "main")
        check("#141 (e2): an ignored local directory where the merge adds a file is refused, named, intact",
              msg.startswith("main checkout not fast-forwarded:") and "notes" in msg
              and g(R, "rev-parse", "HEAD") == before_e2
              and open(os.path.join(R, "notes", "n.txt")).read() == "my notes\n", (msg,))
        sh(["rm", "-rf", os.path.join(R, "notes")], R)
        g(R, "checkout", "-q", "--", "mine.txt")
        g(R, "reset", "-q", "--hard", "HEAD")
        g(R, "merge", "-q", "--ff-only", "origin/main")
        # N1: merge.autoStash=true must not turn a refused case (b) into conflict markers
        g(R, "config", "merge.autoStash", "true")
        open(os.path.join(clone, "mine.txt"), "w").write("upstream again\n")
        g(clone, "commit", "-q", "--no-verify", "-am", "changes mine again")
        g(clone, "push", "-q", "origin", "HEAD:main")
        open(os.path.join(R, "mine.txt"), "w").write("local edit 2\n")
        before_n1 = g(R, "rev-parse", "HEAD")
        stashes_before = g(R, "stash", "list")
        msg = ff_main(R, "main")
        check("#141 (N1): with merge.autoStash=true a changed dirty file is still refused, named, intact, no stash",
              msg.startswith("main checkout not fast-forwarded:") and "mine.txt" in msg
              and g(R, "rev-parse", "HEAD") == before_n1
              and open(os.path.join(R, "mine.txt")).read() == "local edit 2\n"
              and g(R, "stash", "list") == stashes_before, (msg,))
        g(R, "config", "--unset", "merge.autoStash")
        g(R, "checkout", "-q", "--", "mine.txt")
        g(R, "merge", "-q", "--ff-only", "origin/main")

        # B2: detached HEAD with unpushed commits
        dw, _ = pushed_wt("detwt")
        commit(dw, "lost.txt", "l\n", "unpushed on a detached head")
        g(dw, "checkout", "-q", "--detach")
        rc, out, err = wt(R, "rm", "detwt")
        check("rm refuses a detached worktree holding unpushed commits (4)",
              rc == 4 and "detached" in err and os.path.isdir(dw), (rc, out, err))
        rc, out, err = wt(R, "rm", "detwt", "--force")
        check("rm --force removes the detached worktree", rc == 0 and not os.path.exists(dw), (rc, err))


        # the CI gate (#79) and the consent record (#98, audit mode #240)
        check("check_ci: no checks proceeds", check_ci([], [])[0])
        check("check_ci: green proceeds", check_ci(
            [{"name": "a", "status": "completed", "conclusion": "success"},
             {"name": "b", "status": "completed", "conclusion": "skipped"}],
            [{"context": "s", "state": "success"}])[0])
        okc, msgc = check_ci([{"name": "lint", "status": "completed", "conclusion": "failure"}], [])
        check("check_ci: a failing run refuses, named", not okc and "lint (failure)" in msgc, msgc)
        okc, msgc = check_ci([{"name": "tests", "status": "in_progress"}], [])
        check("check_ci: a pending run refuses, named", not okc and "tests" in msgc and "still running" in msgc, msgc)
        okc, msgc = check_ci([], [{"context": "ci/x", "state": "error"}])
        check("check_ci: a failing commit status refuses, named", not okc and "ci/x" in msgc, msgc)
        check("check_ci: an unknown conclusion refuses", not check_ci(
            [{"name": "a", "status": "completed", "conclusion": "weird"}], [])[0])

        cw, cw_sha = pushed_wt("consentwt")
        cview = dict(view, number=12, headRefOid=cw_sha, url="https://github.com/example/proj/pull/12")
        capprove = [cm("me", verdict_line(APPROVE, cw_sha), "2026-01-02T00:00:00Z", 2)]

        def merges():
            return [e["argv"] for e in log() if e["argv"][:2] == ["pr", "merge"]]

        import re as _re
        import time as _t

        def lv_text():
            return open(lv).read() if os.path.exists(lv) else ""

        def pr_comments():
            return [e["argv"] for e in log() if e["argv"][:2] == ["pr", "comment"]]

        def audit_merge(name, seed=None, ts="2026-01-02T00:00:00Z", args=()):
            """Merge PR #12 from its own fresh worktree (a merge removes it) with the stub gate green and NO
            recorded yes unless `seed` plants a grant. Returns rc, out, err and the grant file before/after."""
            p_, sha_ = pushed_wt(name)
            setup_gate([cm("me", verdict_line(APPROVE, sha_), ts, 2)], v=dict(cview, headRefOid=sha_),
                       consent=False)
            canned("check_runs.json", {"total_count": 0, "check_runs": []})
            if seed:
                seed()
            before_ = merge_consent._read(grants_file)
            rc_, out_, err_ = wt(p_, "merge", *args)
            return rc_, out_, err_, before_, merge_consent._read(grants_file)

        def live_line(name, n=12):
            return "merged PR #%s without a recorded yes: %s (https://github.com/example/proj/pull/%s)" % (n, name, n)

        check("consent (audit #240): the live log lives under the sandbox HOME", lv.startswith(env["HOME"] + os.sep), lv)
        # --dry-run with no grant: says what it would do, spends and writes nothing
        setup_gate(capprove, v=cview, consent=False)
        lv_before = lv_text()
        rc, out, err = wt(cw, "merge", "--dry-run")
        check("consent (audit #240): --dry-run without a grant says it would merge without a recorded yes and write "
              "that live line, and spends nothing",
              rc == 0 and "no recorded yes for PR #12 in example/proj (no grant)" in out
              and "merge without a recorded yes" in out and "merged PR #12 without a recorded yes" in out
              and os.path.isdir(cw) and not merges() and not pr_comments() and lv_text() == lv_before, (rc, out, err))

        rc, out, err, before, after = audit_merge("auditnone")
        check("consent (audit #240): APPROVE but no grant merges (0), prints the no-recorded-yes line naming "
              "example/proj, posts no comment, and the live line says `merged PR #12 without a recorded yes`",
              rc == 0 and len(merges()) == 1
              and "no recorded yes for PR #12 in example/proj (no grant): merging anyway (audit mode, #240)" in out
              and not pr_comments() and live_line("auditnone") in lv_text() and "warning" not in err, (rc, out, err))
        check("consent (audit #240): the no-yes line replaces the normal live line",
              "merged PR #12: auditnone" not in lv_text())
        asks = []
        for txt in (comment_failed_refusal(12, "Example/Proj", "boom"), merge_failed_refusal(12, "Example/Proj", "boom")):
            found = _re.findall(r"`(merge #[^`]*\?)`", txt)
            check("consent (#120): failure text %r teaches the in-repo form" % txt[:30],
                  any(" in Example/Proj?" in a for a in found), found)
            asks += found
        parsed = [merge_consent.parse_ask(a) for a in asks]
        check("consent (#120): every ask the two remaining failure texts print parses back to its PR and repo",
              len(asks) == 2 and all(p_ and p_[0] == 12 for p_ in parsed)
              and sorted(str(p_[1]).lower() for p_ in parsed) == ["example/proj"] * 2, (asks, parsed))
        check("consent (reasons): the reason file sits beside the grants, inside the sandbox",
              merge_consent.reasons_path().startswith(os.path.dirname(grants_file) + os.sep), merge_consent.reasons_path())
        merge_consent.add_reason(12, "human_between", _t.time(), "sess-r")
        rc, out, err, before, after = audit_merge("auditreason")
        check("consent (reasons): the audit line prints the newest recorded reason for the PR and names the repo",
              rc == 0 and "no recorded yes for PR #12 in example/proj" in out and "(human_between)" in out
              and "a human prompt came between the ask and the yes" in out and len(merges()) == 1, (rc, out, err))
        merge_consent._write(merge_consent.reasons_path(), [], "reasons")
        check("consent (reasons): no recorded reason, no reason sentence",
              "Why the user's last yes" not in no_yes_line(12, "Example/Proj", "no grant"))
        # N5 (#183 round 3): another session's PR-less reason never explains this PR's audit line
        saved_sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
        try:
            os.environ["CLAUDE_CODE_SESSION_ID"] = "my-sess"
            merge_consent.add_reason(None, "ask_not_single", _t.time(), "other-sess")
            check("consent (N5): another session's PR-less reason is not printed",
                  "Why the user's last yes" not in no_yes_line(12, "Example/Proj", "no grant"),
                  no_yes_line(12, "Example/Proj", "no grant"))
            merge_consent.add_reason(None, "ask_not_single", _t.time(), "my-sess")
            check("consent (N5): this session's own PR-less reason is printed",
                  "(ask_not_single)" in no_yes_line(12, "Example/Proj", "no grant")
                  and "recorded before a PR was known" in no_yes_line(12, "Example/Proj", "no grant"))
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            check("consent (N5): no session in the environment keeps the older behavior (newest PR-less reason)",
                  "(ask_not_single)" in no_yes_line(12, "Example/Proj", "no grant"))
        finally:
            if saved_sid is None:
                os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            else:
                os.environ["CLAUDE_CODE_SESSION_ID"] = saved_sid
            merge_consent._write(merge_consent.reasons_path(), [], "reasons")
        # N3: the public authorization comment carries only the leading yes
        long_reply = "yes, and ask Dana @someone about #86\nprivate detail " * 3
        note_ = consent_note({"prompt": long_reply, "ts": 1000.0}, {})
        check("consent (N3): the PR comment holds the leading yes only, not what followed it",
              note_.startswith('Merge authorized by the user: "yes" (') and "Dana" not in note_
              and "@someone" not in note_ and "#86" not in note_ and "private" not in note_, note_)
        check("consent (N3): a typed `merge #12` is posted as typed",
              consent_note({"prompt": "merge #12", "ts": 1000.0}, {}).startswith(
                  'Merge authorized by the user: "merge #12" ('))
        check("consent (N3): a reply that is neither is not posted, never the raw text",
              consent_note({"prompt": "something odd", "ts": 1000.0}, {}).startswith(
                  'Merge authorized by the user: "reply not posted" ('))
        def unspent(before, after):
            """The grant file is byte-for-byte what the merge found: nothing consumed, nothing added."""
            return before == after

        rc, out, err, before, after = audit_merge("auditg13", seed=lambda: grant(13))
        check("consent (audit #240): a grant for #13 does not authorize #12: merges as no recorded yes, "
              "#13's grant left unspent",
              rc == 0 and len(merges()) == 1 and "(no grant)" in out and live_line("auditg13") in lv_text()
              and unspent(before, after) and merge_consent.find_grant("example/proj", 13) is not None
              and not pr_comments(), (rc, out, err))
        rc, out, err, before, after = audit_merge("auditold", seed=lambda: grant(12, age=31 * 60))
        check("consent (audit #240): a grant 31 minutes old merges as no recorded yes, grant left as it was",
              rc == 0 and len(merges()) == 1 and "(no grant)" in out and live_line("auditold") in lv_text()
              and unspent(before, after) and not pr_comments(), (rc, out, err))
        rc, out, err, before, after = audit_merge("auditother", seed=lambda: grant(12, repo="other/repo"))
        check("consent (audit #240): a grant for another repo merges as no recorded yes, grant left as it was",
              rc == 0 and len(merges()) == 1 and "(no grant)" in out and live_line("auditother") in lv_text()
              and unspent(before, after) and not pr_comments(), (rc, out, err))
        rc, out, err, before, after = audit_merge("auditnull", seed=lambda: grant(12, repo=None))
        check("consent (audit #240): a null-repo grant merges as no recorded yes; the line says the grant names "
              "no repository",
              rc == 0 and len(merges()) == 1 and "the grant names no repository" in out
              and "in example/proj" in out and live_line("auditnull") in lv_text()
              and unspent(before, after) and not pr_comments(), (rc, out, err))
        rc, out, err, before, after = audit_merge("auditrepob", seed=lambda: grant(12, repo="example/other"))
        check("consent (audit #240): repo A #12 does not authorize repo B #12: merges as no recorded yes",
              rc == 0 and len(merges()) == 1 and "(no grant)" in out and live_line("auditrepob") in lv_text()
              and unspent(before, after) and not pr_comments(), (rc, out, err))
        rc, out, err, before, after = audit_merge("auditused", seed=lambda: grant(12, used=True))
        check("consent (audit #240): a used grant merges as no recorded yes, grant left as it was",
              rc == 0 and len(merges()) == 1 and "(no grant)" in out and live_line("auditused") in lv_text()
              and unspent(before, after) and not pr_comments(), (rc, out, err))
        check("consent (audit #240): none of those merges posted a comment",
              not any(e["argv"][:2] == ["pr", "comment"] for e in log()))
        # a failing audit live write is LOUD but never fails the merge that already happened
        if os.path.exists(lv):
            os.rename(lv, lv + ".keep")
        os.mkdir(lv)  # the live file path is now a directory: live.add must fail
        rc, out, err, before, after = audit_merge("auditloud")
        os.rmdir(lv)
        if os.path.exists(lv + ".keep"):
            os.rename(lv + ".keep", lv)
        check("consent (audit #240): a failing audit live write gives the LOUD stderr line and rc 0",
              rc == 0 and len(merges()) == 1
              and "wt: LOUD: audit line NOT recorded in the live log: merged PR #12 without a recorded yes" in err
              and "warning: live context not updated" not in err, (rc, out, err))

        def audit_merge_patched(name, patch, seed=None, lock=False):
            """Like audit_merge, but the child runs `patch` on the wt module first; `lock` locks the
            worktree so the cleanup after the merge fails."""
            p_, sha_ = pushed_wt(name)
            setup_gate([cm("me", verdict_line(APPROVE, sha_), "2026-01-02T00:00:00Z", 2)],
                       v=dict(cview, headRefOid=sha_), consent=False)
            canned("check_runs.json", {"total_count": 0, "check_runs": []})
            if seed:
                seed()
            if lock:
                g(p_, "worktree", "lock", p_)
            before_ = merge_consent._read(grants_file)
            rc_, out_, err_ = sh([sys.executable, "-c", TEST_LAUNCH_PATCHED, here, grants_file, patch, "merge"], p_)
            return rc_, out_, err_, before_, merge_consent._read(grants_file)

        # F1 (#277 review): the audit line is written right after the merge, before any cleanup that can fail
        rc, out, err, before, after = audit_merge_patched("auditlocked", "pass", lock=True)
        check("consent (audit #240): a no-yes merge whose worktree cleanup fails still writes the audit line "
              "and exits nonzero from the cleanup",
              rc != 0 and len(merges()) == 1 and live_line("auditlocked") in lv_text()
              and not pr_comments(), (rc, out, err))
        # the consume-failure branch: a found grant that cannot be spent merges as no recorded yes
        rc, out, err, before, after = audit_merge_patched(
            "auditspend", "m.merge_consent.consume_grant = lambda *a, **k: None", seed=lambda: grant(12))
        check("consent (audit #240): a found grant that cannot be spent merges, says so, never claims consent "
              "was found, posts no comment and writes the audit line",
              rc == 0 and len(merges()) == 1 and "the grant could not be spent" in out
              and "user consent found" not in out and not pr_comments()
              and live_line("auditspend") in lv_text(), (rc, out, err))
        # an isolated scope keeps no live log: the no-yes merge is LOUD on stderr and still rc 0
        rc, out, err, before, after = audit_merge_patched("auditnolog", "import live; live.add = lambda *a, **k: None")
        check("consent (audit #240): no live log in this scope gives the LOUD stderr line and rc 0",
              rc == 0 and len(merges()) == 1
              and "wt: LOUD: audit line NOT recorded in the live log: merged PR #12 without a recorded yes" in err
              and "this scope keeps no live log" in err, (rc, out, err))

        # #318: every merge appends a row to the append-only audit file, independent of the live log
        af = os.path.join(env["HOME"], ".local", "state", "session-notes", "audit", "merges.jsonl")
        check("audit file (#318): the audit file lives under the sandbox HOME", af.startswith(env["HOME"] + os.sep), af)

        def audit_rows(title):
            if not os.path.exists(af):
                return []
            return [r for r in (json.loads(l) for l in open(af).read().splitlines()) if r["title"] == title]

        rc, out, err, before, after = audit_merge("auditfile")
        rows = audit_rows("auditfile")
        check("audit file (#318): a no-grant merge appends a row with recorded_yes false, the repo, pr, url, head "
              "and the exact live line",
              rc == 0 and len(rows) == 1 and rows[0]["recorded_yes"] is False and rows[0]["repo"] == "example/proj"
              and rows[0]["pr"] == 12 and rows[0]["url"].endswith("/pull/12") and len(rows[0].get("head", "")) == 40
              and rows[0]["line"] == live_line("auditfile") and rows[0]["ts"], (rc, out, err, rows))
        # 35 more live entries rotate the live line out (max_lines 30); the file row stays
        rc_f, out_f, err_f = sh([sys.executable, "-c",
                                 "import os, sys; sys.path.insert(0, %r); import live, notes_config; "
                                 "cfg = notes_config.load(); "
                                 "[live.add(os.getcwd(), 'filler %%d' %% i, cfg) for i in range(35)]" % os.path.dirname(here)], cw)
        check("audit file (#318): 35 later live entries rotate the live line out; the audit row is still there",
              rc_f == 0 and live_line("auditfile") not in lv_text() and len(audit_rows("auditfile")) == 1,
              (rc_f, err_f))
        rc, out, err, before, after = audit_merge("auditfilegrant", seed=lambda: grant(12))
        rows = audit_rows("auditfilegrant")
        check("audit file (#318): a granted merge writes recorded_yes true",
              rc == 0 and len(rows) == 1 and rows[0]["recorded_yes"] is True
              and rows[0]["line"].startswith("merged PR #12: auditfilegrant"), (rc, out, err, rows))
        rc, out, err, before, after = audit_merge_patched("auditfilenolive", "import live; live.add = lambda *a, **k: None")
        check("audit file (#318): a live-log failure still leaves the audit row",
              rc == 0 and len(audit_rows("auditfilenolive")) == 1, (rc, out, err))
        saved = open(af).read()
        os.remove(af)
        os.mkdir(af)  # the audit file path is now a directory: the append must fail
        rc, out, err, before, after = audit_merge("auditfilebad")
        os.rmdir(af)
        with open(af, "w") as fh:
            fh.write(saved)
        check("audit file (#318): an unwritable audit file prints the separate LOUD line naming the path, exit 0",
              rc == 0 and len(merges()) == 1
              and "wt: LOUD: audit line NOT recorded in %s: merged PR #12 without a recorded yes" % af in err
              and live_line("auditfilebad") in lv_text(), (rc, out, err))
        os.remove(af)
        os.mkdir(af)
        rc, out, err, before, after = audit_merge("auditfilebadgrant", seed=lambda: grant(12))
        os.rmdir(af)
        check("audit file (#318): an unwritable audit file on a granted merge is a plain warning",
              rc == 0 and "warning: audit file not updated" in err and "LOUD" not in err, (rc, out, err))
        with open(af, "w") as fh:
            fh.write(saved)

        # back to PR #12's own worktree for the CI and grant checks below
        setup_gate(capprove, v=cview, consent=False)
        grant(12, age=29 * 60, prompt="yes please\nmerge it")
        canned("check_runs.json", {"total_count": 1, "check_runs": [
            {"name": "tests", "status": "completed", "conclusion": "failure"}]})
        rc, out, err = wt(cw, "merge")
        check("CI: a failing check refuses (8), names it, spends no grant",
              rc == 8 and "tests (failure)" in err and not merges()
              and merge_consent.find_grant("example/proj", 12) is not None, (rc, err))
        canned("check_runs.json", {"total_count": 1, "check_runs": [{"name": "tests", "status": "queued"}]})
        rc, out, err = wt(cw, "merge")
        check("CI: a pending check refuses (8)", rc == 8 and "tests" in err and not merges(), (rc, err))
        canned("check_runs.json", {"total_count": 0, "check_runs": []})
        canned("status.json", {"state": "failure", "statuses": [{"context": "ci/legacy", "state": "failure"}]})
        rc, out, err = wt(cw, "merge")
        check("CI: a failing legacy commit status refuses (8)", rc == 8 and "ci/legacy" in err, (rc, err))
        os.remove(os.path.join(stubdir, "status.json"))
        canned("check_runs.json", {"total_count": 1, "check_runs": [
            {"name": "tests", "status": "completed", "conclusion": "success"}]})
        rc, out, err = wt(cw, "merge", "--dry-run")
        check("consent: --dry-run says the grant is found and spends nothing",
              rc == 0 and "user consent found" in out and not merges()
              and merge_consent.find_grant("example/proj", 12) is not None, (rc, out, err))
        rc, out, err = wt(cw, "merge")
        comments_posted = [e["argv"] for e in log() if e["argv"][:2] == ["pr", "comment"]]
        check("CI green + a fresh grant: merges, pinned to the head",
              rc == 0 and len(merges()) == 1 and cw_sha in merges()[0], (rc, out, err))
        check("consent (audit #240): a granted merge writes the normal live line, not the no-recorded-yes one",
              "merged PR #12: consentwt (https://github.com/example/proj/pull/12)" in lv_text()
              and "user consent found" in out and "no recorded yes" not in out, (out, lv_text()))
        check("consent: the authorization comment was posted for PR 12 first",
              len(comments_posted) == 1 and comments_posted[0][2] == "12", comments_posted)
        used = [g_ for g_ in merge_consent._read(grants_file) if g_.get("used") and g_.get("head") == cw_sha]
        check("consent: the grant is marked used and bound to the head sha", len(used) == 1, used)
        check("consent: comment order: authorization before merge",
              [e["argv"][:2] for e in log() if e["argv"][:2] in (["pr", "comment"], ["pr", "merge"])]
              == [["pr", "comment"], ["pr", "merge"]])

        cw2, cw2_sha = pushed_wt("consentwt2")
        c2view = dict(cview, headRefOid=cw2_sha)
        setup_gate([cm("me", verdict_line(APPROVE, cw2_sha), "2026-01-02T00:00:00Z", 2)], v=c2view,
                   consent=False)
        rc, out, err, before, after = audit_merge("auditsingle", seed=lambda: grant(12, used=True))
        check("consent (audit #240): single use, the same yes cannot authorize a second merge: it merges as no "
              "recorded yes and the spent grant stays as it was",
              rc == 0 and len(merges()) == 1 and "(no grant)" in out and live_line("auditsingle") in lv_text()
              and unspent(before, after) and not pr_comments(), (rc, out, err))
        setup_gate([cm("me", verdict_line(APPROVE, cw2_sha), "2026-01-02T00:00:00Z", 2)], v=c2view,
                   consent=False)
        canned("check_runs.json", {"total_count": 0, "check_runs": []})
        grant(12)
        rc, out, err = wt(cw2, "merge")
        check("CI: no checks configured proceeds", rc == 0 and len(merges()) == 1, (rc, out, err))

        # #120: a yes recorded from a session whose folder is ANOTHER repo is accepted for the named repo
        cw4, cw4_sha = pushed_wt("consentwt4")
        c4view = dict(cview, headRefOid=cw4_sha)
        setup_gate([cm("me", verdict_line(APPROVE, cw4_sha), "2026-01-02T00:00:00Z", 2)], v=c4view, consent=False)
        canned("check_runs.json", {"total_count": 0, "check_runs": []})
        other_cwd = os.path.join(T, "other-checkout")
        os.makedirs(other_cwd)
        g(other_cwd, "init", "-q")
        g(other_cwd, "remote", "add", "origin", "ssh://host.invalid/other-owner/other-repo.git")
        ctp = os.path.join(T, "consent-transcript.jsonl")
        with open(ctp, "w") as fh:
            fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Approved. merge #12 in Example/Proj?"}]}}) + "\n")
        now_c = time.time()
        for prompt_c in ("hello", "yes"):
            hooked = merge_consent.decide({"prompt": prompt_c, "session_id": "other-sess", "cwd": other_cwd,
                                           "transcript_path": ctp}, now_c, {}, {})
        check("consent (#120): the hook records (example/proj, 12) from another repo's folder",
              hooked and hooked["repo"] == "example/proj" and hooked["pr"] == 12, hooked)
        merge_consent.add_grant(hooked, now_c)
        rc, out, err = wt(cw4, "merge")
        check("consent (#120): wt merge accepts that cross-repo yes",
              rc == 0 and len(merges()) == 1 and cw4_sha in merges()[0], (rc, out, err))

        # N1: an APPROVE posted at or after the yes needs a new yes
        cw3, cw3_sha = pushed_wt("consentwt3")
        c3view = dict(cview, headRefOid=cw3_sha)
        rc, out, err, before, after = audit_merge("auditn1", seed=lambda: grant(12), ts="2999-01-01T00:00:00Z")
        check("N1 (audit #240): an APPROVE newer than the yes merges as no recorded yes, grant left unspent, "
              "no comment",
              rc == 0 and len(merges()) == 1 and "the newest APPROVE was posted at or after the yes" in out
              and live_line("auditn1") in lv_text() and unspent(before, after)
              and merge_consent.find_grant("example/proj", 12) is not None and not pr_comments(), (rc, out, err))
        setup_gate([cm("me", verdict_line(APPROVE, cw3_sha), "2026-01-01T00:00:00Z", 2)], v=c3view)
        canned("check_runs.json", {"total_count": 0, "check_runs": []})
        canned("fail_comment", "1")
        rc, out, err = wt(cw3, "merge")
        check("N5: the yes is spent BEFORE the comment; a failed comment merges nothing and leaves no live grant",
              rc == 1 and "authorization comment" in err and not merges()
              and merge_consent.find_grant("example/proj", 12) is None, (rc, err))

        # N2: a hand-deleted worktree directory
        import shutil
        gw, _ = pushed_wt("ghostwt")
        gx, _ = pushed_wt("ghostx")
        shutil.rmtree(gw)
        shutil.rmtree(gx)
        rc, out, err = wt(R, "list")
        check("list shows missing worktrees as their own rows and does not crash",
              rc == 0 and "ghostwt" in out and "wt rm ghostwt --force" in out, (rc, out, err))
        rc, out, err = wt(R, "gc", "--yes")
        wl = g(R, "worktree", "list")
        check("gc --yes only lists missing worktrees, never removes them",
              rc == 0 and "missing: " in out and "wt rm ghostwt --force" in out
              and "ghostwt" in wl and "ghostx" in wl, (rc, out, err))
        rc, out, err = wt(R, "rm", "ghostwt")
        check("rm of a missing worktree without --force is refused (4)", rc == 4 and "--force" in err, (rc, err))
        rc, out, err = wt(R, "rm", "ghostwt", "--force")
        wl = g(R, "worktree", "list")
        check("rm --force removes only that one record, the sibling stays",
              rc == 0 and "ghostwt" not in wl and "ghostx" in wl, (rc, err, wl))
        wt(R, "rm", "ghostx", "--force")

        # N3: hook install failing inside `new` is a warning, the path still prints
        R13 = mkrepo("newwarn")
        h13 = os.path.join(R13, ".git", "hooks", "pre-commit")
        os.makedirs(os.path.dirname(h13), exist_ok=True)
        os.symlink(os.path.join(T, "nowhere"), h13)
        rc, out, err = wt(R13, "new", "w3")
        check("new: a hook-install failure warns, still prints the path, exit 0",
              rc == 0 and out.strip() == os.path.join(R13, ".worktrees", "w3") and "warning" in err, (rc, out, err))

        # pre_commit = false (the default): `wt new` installs nothing and says how to enable it
        write_cfg(pre_commit=False)
        R14 = mkrepo("newnohook")
        rc, out, err = wt(R14, "new", "w4")
        check("new: pre_commit false installs no hook, prints one enabling line, still prints the path",
              rc == 0 and out.strip() == os.path.join(R14, ".worktrees", "w4")
              and not hook_present(os.path.join(R14, ".git"))
              and err.count("[wt] pre_commit = true") == 1 and "install-hooks" in err, (rc, out, err))
        rc, out, err = wt(T, "install-hooks", R14)
        check("new: install-hooks still installs the hook explicitly when pre_commit is false",
              rc == 0 and hook_present(os.path.join(R14, ".git")), (rc, out, err))
        R16 = mkrepo("newhookspath")
        g(R16, "config", "core.hooksPath", "myhooks")
        rc, out, err = wt(R16, "new", "w7")
        check("new: a core.hooksPath repo gets the accurate hooksPath line, not the enable hint",
              rc == 0 and "core.hooksPath=myhooks" in err and "pre_commit = true" not in err
              and not hook_present(os.path.join(R16, ".git")), (rc, out, err))
        rc, out, err = wt(R14, "new", "w5")
        check("new: nothing printed about the hook once it is present",
              rc == 0 and "pre_commit" not in err, (rc, out, err))
        write_cfg()
        with open(cfgfile, "w") as fh:
            fh.write('[wt]\ntoken_command = "echo test-token"\n')
        R15 = mkrepo("newdefault")
        rc, out, err = wt(R15, "new", "w6")
        check("new: the default config (no pre_commit key) installs no hook",
              rc == 0 and not hook_present(os.path.join(R15, ".git")), (rc, out, err))
        write_cfg()

        # N4: an edited verdict comment is refused
        edited = dict(cm("me", verdict_line(APPROVE, sha), "2026-01-01T00:00:00Z", 5),
                      updated_at="2026-01-03T00:00:00Z")
        ok_, msg_ = check_gate([edited], "me", sha)
        check("gate refuses an edited verdict comment", not ok_ and "edited" in msg_, msg_)
        ok_, msg_ = check_gate([dict(edited, updated_at=edited["created_at"])], "me", sha)
        check("gate accepts an unedited one (updated_at == created_at)", ok_, msg_)

        # token command failure
        write_cfg()
        with open(cfgfile, "w") as fh:
            fh.write('[wt]\ntoken_command = "exit 1"\n')
        rc, out, err = wt(P2 if os.path.isdir(P2) else go_, "merge")
        check("failing token_command is a loud exit 3 naming the knob",
              rc == 3 and "wt.token_command" in err, (rc, err))
        with open(cfgfile, "w") as fh:
            fh.write('[wt]\ntoken_command = "true"\n')
        rc, out, err = wt(go_, "merge")
        check("empty token output is exit 3", rc == 3, (rc, err))
        write_cfg()

        # install-hooks
        R3 = mkrepo("fresh", with_origin=False)
        rc, out, err = wt(T, "install-hooks", R3)
        hp = os.path.join(R3, ".git", "hooks", "pre-commit")
        check("install-hooks: fresh install writes an executable shim",
              rc == 0 and os.path.isfile(hp) and os.access(hp, os.X_OK) and HOOK_MARKER in open(hp).read(), (rc, out, err))
        before = open(hp).read()
        rc, out, err = wt(T, "install-hooks", R3)
        check("install-hooks: idempotent", rc == 0 and "already installed" in out and open(hp).read() == before)
        check("install-hooks: no .pre-session-notes created on re-run", not os.path.exists(hp + ".pre-session-notes"))

        R4 = mkrepo("chain", with_origin=False)
        h4 = os.path.join(R4, ".git", "hooks", "pre-commit")
        os.makedirs(os.path.dirname(h4), exist_ok=True)
        flag = os.path.join(T, "old-hook-ran")
        with open(h4, "w") as fh:
            fh.write("#!/bin/sh\necho ran >> %s\nexit 0\n" % shlex.quote(flag))
        os.chmod(h4, 0o755)
        rc, out, err = wt(T, "install-hooks", R4)
        check("install-hooks: existing hook moved aside and chained",
              rc == 0 and os.path.exists(h4 + ".pre-session-notes") and "still runs" in out, (rc, out, err))
        r = commit(R4, "x.txt")
        check("chained: the old hook still runs on commit", r[0] == 0 and os.path.exists(flag), r)
        with open(h4 + ".pre-session-notes", "w") as fh:
            fh.write("#!/bin/sh\necho old-hook-says-no\nexit 1\n")
        r = commit(R4, "y.txt")
        check("chained: the old hook's failure fails the commit",
              r[0] != 0 and "old-hook-says-no" in (r[1] + r[2]), r)
        R5 = mkrepo("taken", with_origin=False)
        h5 = os.path.join(R5, ".git", "hooks", "pre-commit")
        os.makedirs(os.path.dirname(h5), exist_ok=True)
        open(h5, "w").write("#!/bin/sh\nexit 0\n")
        open(h5 + ".pre-session-notes", "w").write("#!/bin/sh\n# other\n")
        rc, out, err = wt(T, "install-hooks", R5)
        check("install-hooks: refuses when the chained name is taken, leaves the hook",
              rc == 1 and open(h5).read() == "#!/bin/sh\nexit 0\n", (rc, err))
        R6 = mkrepo("managed", with_origin=False)
        g(R6, "config", "core.hooksPath", "myhooks")
        rc, out, err = wt(T, "install-hooks", R6)
        check("install-hooks: core.hooksPath repo is skipped, nothing written",
              rc == 0 and "core.hooksPath=myhooks" in out and not os.path.exists(os.path.join(R6, ".git", "hooks", "pre-commit"))
              and g(R6, "config", "core.hooksPath") == "myhooks", (rc, out, err))

        # pre-commit checks
        R7 = mkrepo("guarded", with_origin=False)
        wt(T, "install-hooks", R7)
        fake_key = "sk-ant-" + "a1b2c3d4" * 3
        r = commit(R7, "k.txt", "key = %s\n" % fake_key)
        check("pre-commit catches an API key", r[0] != 0 and "k.txt:1" in r[1] + r[2] and "secret" in r[1] + r[2], r)
        g(R7, "reset", "-q")
        r = commit(R7, "p.txt", "-----BEGIN RSA PRIVATE" + " KEY-----\nabc\n")
        check("pre-commit catches a PEM header", r[0] != 0 and "PEM" in r[1] + r[2], r)
        g(R7, "reset", "-q")
        write_cfg(cap=1)
        r = commit(R7, "big.bin", "z" * 3000)
        check("pre-commit catches an oversize file", r[0] != 0 and "size_cap_kb" in r[1] + r[2], r)
        g(R7, "reset", "-q")
        write_cfg()
        terms = os.path.join(T, "terms.txt")
        open(terms, "w").write("# private\nzebracorp\n")
        write_cfg(terms=terms)
        r = commit(R7, "t.txt", "ZebraCorp ships %s\n" % chr(0x2014))
        check("leak term ignored when the repo is not marked public (and no em-dash rule)", r[0] == 0, r)
        r = commit(R7, "t2.txt", "zebracorp again\n")
        g(R7, "reset", "-q", "--hard", "HEAD~1")
        write_cfg(public=[R7], terms=terms)
        r = commit(R7, "t3.txt", "about zebracorp\n")
        check("leak term caught when the repo is public", r[0] != 0 and "t3.txt:1" in r[1] + r[2]
              and "private term" in r[1] + r[2], r)
        g(R7, "reset", "-q")
        r = commit(R7, "t4.txt", "fine %s text\n" % chr(0x2014))
        check("public repo: em dash and clean text pass (house style is not generic)", r[0] == 0, r)
        write_cfg(public=[R7], terms=os.path.join(T, "missing-terms.txt"))
        r = commit(R7, "t5.txt", "ok\n")
        check("public repo with a missing terms file fails loudly",
              r[0] != 0 and "does not exist" in r[1] + r[2], r)

        # B3: the shim fails closed when its script is gone, and install repairs it
        write_cfg()
        R9 = mkrepo("moved", with_origin=False)
        wt(T, "install-hooks", R9)
        h9 = os.path.join(R9, ".git", "hooks", "pre-commit")
        with open(h9, "w") as fh:
            fh.write(build_shim("/nonexistent/session-notes/githooks/pre-commit", R9))
        os.chmod(h9, 0o755)
        r = commit(R9, "m.txt")
        check("shim with a missing script refuses the commit, naming the path and the repair",
              r[0] != 0 and "/nonexistent/session-notes/githooks/pre-commit is missing" in r[1] + r[2]
              and "install-hooks" in r[1] + r[2], r)
        Rsp = mkrepo("with space", with_origin=False)
        wt(T, "install-hooks", Rsp)
        hsp = os.path.join(Rsp, ".git", "hooks", "pre-commit")
        with open(hsp, "w") as fh:
            fh.write(build_shim("/nonexistent/session-notes/githooks/pre-commit", Rsp))
        os.chmod(hsp, 0o755)
        r = commit(Rsp, "s.txt")
        check("repair line quotes a repo path with a space",
              r[0] != 0 and ("install-hooks " + shlex.quote(Rsp)) in r[1] + r[2], r)
        rc, out, err = wt(T, "install-hooks", R9)
        check("install-hooks repairs a shim whose recorded path is gone", rc == 0 and "repaired" in out, (rc, out, err))
        r = commit(R9, "m.txt")
        check("commit works again after the repair", r[0] == 0, r)
        rc, out, err = wt(T, "install-hooks", R9)
        check("repair is idempotent when the path matches", rc == 0 and "already installed" in out, (rc, out))
        with open(h4, "w") as fh:
            fh.write(build_shim("/nonexistent/x/pre-commit", R4))
        rc, out, err = wt(T, "install-hooks", R4)
        check("repair keeps the chain to pre-commit.pre-session-notes",
              rc == 0 and "repaired" in out and os.path.exists(h4 + ".pre-session-notes")
              and "pre-commit.pre-session-notes" in open(h4).read(), (rc, out, err))
        R10 = mkrepo("dangling", with_origin=False)
        h10 = os.path.join(R10, ".git", "hooks", "pre-commit")
        os.makedirs(os.path.dirname(h10), exist_ok=True)
        os.symlink(os.path.join(T, "nowhere"), h10)
        rc, out, err = wt(T, "install-hooks", R10)
        check("a dangling-symlink pre-commit is refused cleanly (no traceback), untouched",
              rc == 1 and "dangling symlink" in err and "Traceback" not in err and os.path.islink(h10), (rc, err))

        # shim: a hostile repo path is never evaluated by the shell
        evil = os.path.join(T, "d$(touch PWNED)")
        os.makedirs(evil)
        R14 = mkrepo("x", with_origin=False)
        evil_repo = os.path.join(evil, "r")
        shutil_ = __import__("shutil")
        shutil_.copytree(R14, evil_repo, symlinks=True)
        h14 = os.path.join(evil_repo, ".git", "hooks", "pre-commit")
        os.makedirs(os.path.dirname(h14), exist_ok=True)
        with open(h14, "w") as fh:
            fh.write(build_shim("/nonexistent/session-notes/githooks/pre-commit", evil_repo))
        os.chmod(h14, 0o755)
        r = commit(evil_repo, "e.txt")
        check("shim: a repo path with $(...) is printed literally, never executed",
              r[0] != 0 and "d$(touch PWNED)" in r[1] + r[2] and "install-hooks" in r[1] + r[2]
              and not os.path.exists(os.path.join(evil_repo, "PWNED")) and not os.path.exists(os.path.join(T, "PWNED"))
              and not any("PWNED" in f and not f.startswith("d$") for f in os.listdir(evil)), r)

        # B4: --dry-run writes nothing, through wt.py and through install.sh in either arg order
        R11 = mkrepo("dry", with_origin=False)
        h11 = os.path.join(R11, ".git", "hooks", "pre-commit")
        rc, out, err = wt(T, "install-hooks", "--dry-run", R11)
        check("install-hooks --dry-run writes nothing", rc == 0 and "would:" in out and not os.path.exists(h11), (rc, out, err))
        inst = os.path.join(os.path.dirname(HERE), "install.sh")
        for order in (["--dry-run", "--git-hooks", R11], ["--git-hooks", R11, "--dry-run"]):
            rc, out, err = sh(["sh", inst] + order, T)[0:3]
            check("install.sh %s writes nothing" % " ".join(order[:1] + order[2:]),
                  rc == 0 and "would:" in out and not os.path.exists(h11), (rc, out, err))
        rc, out, err = sh(["sh", inst, "--git-hooks", ""], T)
        check("install.sh --git-hooks with an empty repo is a usage error (2)", rc == 2 and "non-empty" in err, (rc, err))
        rc, out, err = sh(["sh", inst, "--git-hooks", R11], T)
        check("install.sh --git-hooks installs", rc == 0 and os.path.isfile(h11), (rc, out, err))

        # B5: type change, failed diff, unreadable blob
        R8 = mkrepo("typechg", with_origin=False)
        wt(T, "install-hooks", R8)
        os.symlink("README", os.path.join(R8, "lnk"))
        g(R8, "add", "lnk")
        r = sh(["git", "commit", "-q", "-m", "link"], R8)
        os.remove(os.path.join(R8, "lnk"))
        r = commit(R8, "lnk", "key = %s\n" % fake_key)
        check("pre-commit catches a key in a symlink replaced by a file (type change)",
              r[0] != 0 and "lnk:1" in r[1] + r[2], r)
        nongit = os.path.join(T, "nongit")
        os.makedirs(nongit)
        rc, out, err = sh([sys.executable, hook_script()], nongit)
        check("hook fails loudly when git diff fails", rc == 1 and "git diff --cached failed" in out, (rc, out, err))
        R15 = mkrepo("gitlink", with_origin=False)
        wt(T, "install-hooks", R15)
        g(R15, "update-index", "--add", "--cacheinfo", "160000,%s,vendor/lib" % ("1" * 40))
        r = sh(["git", "commit", "-q", "-m", "add submodule pointer"], R15)
        check("a staged gitlink (submodule) passes the hook", r[0] == 0, r)
        R12 = mkrepo("blobless", with_origin=False)
        wt(T, "install-hooks", R12)
        open(os.path.join(R12, "f.txt"), "w").write("content to lose\n")
        g(R12, "add", "f.txt")
        oid = g(R12, "rev-parse", ":f.txt")
        objp = os.path.join(R12, ".git", "objects", oid[:2], oid[2:])
        os.chmod(objp, 0o644)
        os.remove(objp)
        r = sh(["git", "commit", "-q", "-m", "x"], R12)
        check("an unreadable staged blob is a finding, not a skip",
              r[0] != 0 and "could not be read" in r[1] + r[2], r)

        # feature branches
        RF = mkrepo("featrepo")
        check("may_delete_head: plain head deletes", may_delete_head("sub", "main", "main", []) == (True, ""))
        check("may_delete_head: another open PR targets it -> keep",
              may_delete_head("sub", "main", "main", [4])[0] is False)
        check("may_delete_head: unknown (gh failed) -> keep", may_delete_head("sub", "main", "main", None)[0] is False)
        check("may_delete_head: feat/* into a feature base -> keep",
              may_delete_head("feat/x", "feat/y", "main", [])[0] is False)
        check("may_delete_head: final PR feat/* into default -> delete",
              may_delete_head("feat/x", "main", "main", []) == (True, ""))
        check("may_delete_head: final PR with an open PR targeting it -> keep",
              may_delete_head("feat/x", "main", "main", [9])[0] is False)
        rc, out, err = wt(RF, "feature", "bad/name")
        check("feature: refuses a slash", rc == 1, (rc, err))
        rc, out, err = wt(RF, "feature", "x", "--dry-run")
        check("feature --dry-run pushes nothing",
              rc == 0 and g(RF, "ls-remote", "--heads", "origin", "feat/x") == "", (rc, out, err))
        rc, out, err = wt(RF, "feature", "x")
        check("feature: creates feat/x on origin at the default tip, no worktree, no local branch",
              rc == 0 and g(RF, "ls-remote", "--heads", "origin", "feat/x").split()[0] == g(RF, "rev-parse", "origin/main")
              and g(RF, "branch", "--list", "feat/x") == "" and not os.path.exists(os.path.join(RF, ".worktrees")), (rc, out, err))
        rc, out, err = wt(RF, "feature", "x")
        check("feature: refuses when it already exists", rc == 1 and "already exists" in err, (rc, err))
        rc, out, err = wt(RF, "new", "sub", "--base", "feat/nope")
        check("new --base: refuses a base missing on origin", rc == 1 and "does not exist" in err, (rc, err))
        rc, out, err = wt(RF, "new", "sub", "--base", "main")
        check("new --base: refuses a non-feature base", rc == 1 and "bad --base" in err, (rc, err))
        # advance main so a plain `new` and a `--base` one start from different commits
        commit(RF, "later.txt", "l\n", "main moves on")
        g(RF, "push", "-q", "origin", "main")
        rc, out, err = wt(RF, "new", "sub", "--base", "feat/x")
        PS = os.path.join(RF, ".worktrees", "sub")
        check("new --base: cuts from origin/feat/x and records the base",
              rc == 0 and g(PS, "rev-parse", "HEAD") == g(RF, "rev-parse", "origin/feat/x")
              and g(PS, "rev-parse", "HEAD") != g(RF, "rev-parse", "origin/main")
              and g(RF, "config", "--get", "branch.sub.wt-base") == "feat/x", (rc, out, err))
        wt(RF, "new", "plain")
        PP = os.path.join(RF, ".worktrees", "plain")
        check("new without --base records nothing and cuts from the default",
              sh(["git", "config", "--get", "branch.plain.wt-base"], RF)[0] == 1
              and g(PP, "rev-parse", "HEAD") == g(RF, "rev-parse", "origin/main"))
        commit(PS, "s.txt", "s\n", "sub work")
        rc, out, err = wt(PS, "pr", "--dry-run", "--title", "T")
        check("pr --dry-run targets the recorded base", rc == 0 and "--base feat/x" in out, (rc, out, err))
        commit(PP, "p.txt", "p\n", "plain work")
        rc, out, err = wt(PP, "pr", "--dry-run", "--title", "T")
        check("pr --dry-run falls back to the default branch", rc == 0 and "--base main" in out, (rc, out, err))
        reset_stub()
        rc, out, err = wt(PS, "pr", "--title", "Sub")
        check("pr opens against the recorded base", rc == 0 and any(
            e["argv"][:2] == ["pr", "create"] and e["argv"][e["argv"].index("--base") + 1] == "feat/x"
            for e in log()), (rc, out, err, log()))
        rc, out, err = wt(RF, "list")
        check("list shows each worktree's base",
              rc == 0 and "base=feat/x" in out and "base=main" in out, out)

        sub_head = g(PS, "rev-parse", "HEAD")
        sub_view = {"number": 7, "headRefOid": sub_head, "state": "OPEN", "baseRefName": "feat/x",
                    "title": "Sub", "url": "https://github.com/example/proj/pull/7"}
        sub_ok = [cm("me", verdict_line(APPROVE, sub_head), "2026-01-02T00:00:00Z", 2)]
        wt(RF, "new", "subaudit", "--base", "feat/x")
        PA = os.path.join(RF, ".worktrees", "subaudit")
        commit(PA, "sa.txt", "sa\n", "audit work")
        g(PA, "push", "-q", "-u", "origin", "subaudit")
        pa_head = g(PA, "rev-parse", "HEAD")
        setup_gate([cm("me", verdict_line(APPROVE, pa_head), "2026-01-02T00:00:00Z", 2)], v=dict(sub_view, headRefOid=pa_head),
                   consent=False)
        rc, out, err = wt(PA, "merge")
        check("feature merge (audit #240): no recorded yes merges (0) with the audit line, into feat/x, "
              "and the live line says so",
              rc == 0 and "no recorded yes for PR #7 in example/proj" in out and "merges subaudit into feat/x" in out
              and len([e for e in log() if e["argv"][:2] == ["pr", "merge"]]) == 1
              and "merged PR #7 without a recorded yes: Sub (" in lv_text() and not os.path.exists(PA), (rc, out, err))
        setup_gate([cm("me", verdict_line(CHANGES, sub_head), "2026-01-02T00:00:00Z", 2)], v=sub_view)
        rc, out, err = wt(PS, "merge")
        check("feature merge: the verdict gate still applies (6)", rc == 6, (rc, err))
        setup_gate(sub_ok, v=sub_view)
        rc, out, err = wt(PS, "merge", "--dry-run")
        check("feature merge --dry-run: names the base, deletes the sub branch, no main ff",
              rc == 0 and "PR base feat/x" in out and "--delete-branch" in out and "fast-forward" not in out, (rc, out, err))
        setup_gate(sub_ok, v=sub_view)
        canned("pr_list_base_open_sub.json", [{"number": 8}])
        rc, out, err = wt(PS, "merge", "--dry-run")
        check("merge keeps a head branch that another open PR targets (any merge)",
              rc == 0 and "--delete-branch" not in out and "#8 target sub" in out, (rc, out, err))
        setup_gate(sub_ok, v=sub_view)
        rc, out, err = wt(PS, "merge")
        mc = [e["argv"] for e in log() if e["argv"][:2] == ["pr", "merge"]]
        check("feature merge: merges, removes worktree and local branch, leaves main alone",
              rc == 0 and len(mc) == 1 and "--delete-branch" in mc[0] and not os.path.exists(PS)
              and g(RF, "branch", "--list", "sub") == "" and "left alone" in out, (rc, out, err, mc))
        setup_gate([cm("me", verdict_line(APPROVE, g(PP, "rev-parse", "HEAD")), "2026-01-02T00:00:00Z", 2)],
                   v=dict(sub_view, headRefOid=g(PP, "rev-parse", "HEAD"), baseRefName="main"))
        g(PP, "push", "-q", "-u", "origin", "plain")
        rc, out, err = wt(PP, "merge", "--dry-run")
        check("a plain merge into the default branch is unchanged (ff, delete)",
              rc == 0 and "--delete-branch" in out and "fast-forward" in out, (rc, out, err))

        # feature-pr: sub-PR 7's squash commit is on feat/x; one extra commit is not
        g(RF, "fetch", "-q", "origin")
        g(RF, "push", "-q", "origin", sub_head + ":refs/heads/feat/x")
        g(RF, "checkout", "-q", "--detach", sub_head)
        commit(RF, "extra.txt", "e\n", "unreviewed conflict fix")
        xs = g(RF, "rev-parse", "HEAD")
        g(RF, "checkout", "-q", "main")
        g(RF, "push", "-q", "origin", xs + ":refs/heads/feat/x")
        reset_stub()
        subs_json = [{"number": 7, "title": "Sub", "headRefOid": sub_head, "mergeCommit": {"oid": sub_head},
                      "url": "https://github.com/example/proj/pull/7"}]
        canned("pr_list_base_merged_feat_x.json", subs_json)
        canned("login", "me\n")
        canned("comments_7.json", sub_ok)
        rc, out, err = wt(RF, "feature-pr", "x", "--dry-run")
        check("feature-pr --dry-run lists the verified sub-PR with its approved head and flags the uncovered commit",
              rc == 0 and "#7 Sub (approved at %s)" % sub_head in out
              and "unreviewed conflict fix" in out and "NOT verified: review as new code (1)" in out
              and "--base main" in out and ("feat/x at %s" % xs) in out
              and "--head feat/x" in out and "s.txt" in out
              and not any(e["argv"][:2] == ["pr", "create"] for e in log()), (rc, out, err))
        rc, out, err = wt(RF, "feature-pr", "x")
        pc = [e["argv"] for e in log() if e["argv"][:2] == ["pr", "create"]]
        check("feature-pr opens feat/x into the default branch", rc == 0 and len(pc) == 1
              and pc[0][pc[0].index("--base") + 1] == "main" and pc[0][pc[0].index("--head") + 1] == "feat/x", (rc, err, pc))
        rc, out, err = wt(RF, "feature-pr", "nope")
        check("feature-pr refuses a feature that is not on origin", rc == 1 and "does not exist" in err, (rc, err))
        final_view = {"number": 9, "headRefOid": xs, "state": "OPEN", "baseRefName": "main", "title": "Feature: x",
                      "url": "https://github.com/example/proj/pull/9"}
        final_ok = [cm("me", verdict_line(APPROVE, xs), "2026-01-02T00:00:00Z", 2)]
        setup_gate(final_ok, v=final_view)
        rc, out, err = wt(RF, "merge", "feat/x", "--dry-run")
        check("final PR: merge by branch name, no worktree, deletes feat/x when nothing targets it",
              rc == 0 and "--delete-branch" in out and "worktree remove" not in out, (rc, out, err))
        setup_gate(final_ok, v=final_view)
        canned("pr_list_base_open_feat_x.json", [{"number": 11}])
        rc, out, err = wt(RF, "merge", "feat/x", "--dry-run")
        check("final PR keeps feat/x while an open PR targets it", rc == 0 and "--delete-branch" not in out, (rc, out, err))
        setup_gate([], v=final_view, consent=False)
        rc, out, err = wt(RF, "merge", "feat/x")
        check("final PR: the verdict gate still applies (6)", rc == 6, (rc, err))
        setup_gate(final_ok, v=final_view, consent=False)
        rc, out, err = wt(RF, "merge", "feat/x")
        check("final PR (audit #240): no recorded yes merges (0) with the audit line",
              rc == 0 and "no recorded yes for PR #9 in example/proj" in out
              and len([e for e in log() if e["argv"][:2] == ["pr", "merge"]]) == 1
              and "merged PR #9 without a recorded yes: Feature: x (" in lv_text(), (rc, out, err))
        setup_gate(final_ok, v=final_view)
        rc, out, err = wt(RF, "merge", "feat/x")
        mc = [e["argv"] for e in log() if e["argv"][:2] == ["pr", "merge"]]
        check("final PR: merges and ff's the main checkout", rc == 0 and len(mc) == 1 and "--delete-branch" in mc[0], (rc, out, err, mc))
        setup_gate(final_ok, v=dict(final_view, baseRefName="feat/y"))
        rc, out, err = wt(RF, "merge", "feat/x", "--dry-run")
        check("a feat/* head merged into another feature branch is never deleted",
              rc == 0 and "--delete-branch" not in out, (rc, out, err))

        # fix round 1: verified approvals, lookups that fail closed, base mismatch, prune + lease
        reset_stub()
        canned("pr_list_base_merged_feat_x.json", subs_json + [
            {"number": 5, "title": "Old", "headRefOid": "d" * 40, "mergeCommit": {"oid": "f" * 40},
             "url": "https://github.com/example/proj/pull/5"}])
        canned("login", "me\n")
        canned("comments_7.json", [cm("me", verdict_line(CHANGES, sub_head), "2026-01-02T00:00:00Z", 2)])
        rc, out, err = wt(RF, "feature-pr", "x", "--dry-run")
        check("feature-pr: a sub-PR without an APPROVE is NOT verified, never 'approved', and its commit is not covered",
              rc == 0 and "(approved at %s)" % sub_head not in out and "- #7 Sub (the newest verdict is CHANGES" in out
              and "NOT verified: review as new code (2)" in out, (rc, out, err))
        check("feature-pr: a PR whose merge commit is not on the branch is not listed", "#5 " not in out, out)
        canned("comments_7.json", sub_ok)
        canned("pr_list_open.json", [{"number": 9, "baseRefName": "main"}])
        rc, out, err = wt(RF, "feature-pr", "x")
        calls = [e["argv"] for e in log()]
        check("feature-pr is re-runnable: an existing final PR gets its body refreshed, not a failing create",
              rc == 0 and any(c[:3] == ["pr", "edit", "9"] and "--body" in c for c in calls)
              and not any(c[:2] == ["pr", "create"] for c in calls), (rc, out, err, calls))
        canned("pr_list_open.json", [{"number": 12, "baseRefName": "main", "isCrossRepository": True},
                                     {"number": 9, "baseRefName": "main", "isCrossRepository": False}])
        n0 = len(log())
        rc, out, err = wt(RF, "feature-pr", "x")
        calls = [e["argv"] for e in log()][n0:]
        check("feature-pr: an open PR from a fork with the same branch name is skipped, never edited",
              rc == 0 and any(c[:3] == ["pr", "edit", "9"] for c in calls)
              and not any(c[:3] == ["pr", "edit", "12"] for c in calls), (rc, out, err, calls))
        lists = [c for c in calls if c[:3] == ["pr", "list", "--head"] and c[3:4] == ["feat/x"]]
        check("feature-pr: the open-PR lookup asks gh for isCrossRepository (the stub serves canned JSON whatever --json says)",
              len(lists) == 1 and "--json" in lists[0]
              and "isCrossRepository" in lists[0][lists[0].index("--json") + 1].split(","), lists)
        canned("pr_list_open.json", [{"number": 12, "baseRefName": "main", "isCrossRepository": True}])
        n0 = len(log())
        rc, out, err = wt(RF, "feature-pr", "x")
        calls = [e["argv"] for e in log()][n0:]
        check("feature-pr: only a fork PR open means a new PR is created, the fork's is untouched",
              rc == 0 and any(c[:2] == ["pr", "create"] for c in calls)
              and not any(c[:2] == ["pr", "edit"] for c in calls), (rc, out, err, calls))
        setup_gate(final_ok, v=final_view)
        canned("pr_list_base_open_feat_x.json", '{"unexpected": true}')
        rc, out, err = wt(RF, "merge", "feat/x", "--dry-run")
        check("open-PR lookup: a non-list answer keeps the branch",
              rc == 0 and "--delete-branch" not in out and "could not check" in out, (rc, out, err))
        setup_gate(final_ok, v=final_view)
        open(os.path.join(stubdir, "fail_list"), "w").write("1")
        rc, out, err = wt(RF, "merge", "feat/x")
        mc = [e["argv"] for e in log() if e["argv"][:2] == ["pr", "merge"]]
        check("open-PR lookup: a failed lookup keeps the branch end to end (real merge, no --delete-branch)",
              rc == 0 and len(mc) == 1 and "--delete-branch" not in mc[0] and "could not check" in out, (rc, out, err, mc))
        rc, out, err = wt(RF, "merge", "feat/nope")
        check("merge of a feat branch missing on origin is refused up front (4)", rc == 4 and "not found" in err, (rc, err))
        # base mismatch
        rc, out, err = wt(RF, "new", "sub2", "--base", "feat/x")
        PS2 = os.path.join(RF, ".worktrees", "sub2")
        commit(PS2, "s2.txt", "s2\n", "sub2 work")
        g(PS2, "push", "-q", "-u", "origin", "sub2")
        h2 = g(PS2, "rev-parse", "HEAD")
        setup_gate([cm("me", verdict_line(APPROVE, h2), "2026-01-02T00:00:00Z", 2)],
                   v=dict(sub_view, headRefOid=h2, baseRefName="main"))
        rc, out, err = wt(PS2, "merge")
        check("merge refuses when the PR was retargeted away from the recorded base, naming both",
              rc == 1 and "feat/x" in err and "main" in err and "retarget" in err
              and not any(e["argv"][:2] == ["pr", "merge"] for e in log()), (rc, out, err))
        setup_gate([cm("me", verdict_line(APPROVE, h2), "2026-01-02T00:00:00Z", 2)],
                   v=dict(sub_view, headRefOid=h2, baseRefName="feat/x"))
        rc, out, err = wt(PS2, "merge", "--dry-run")
        check("merge with a matching base proceeds and prints the base", rc == 0 and "merges sub2 into feat/x" in out, (rc, out, err))
        # prune + lease
        rc, out, err = wt(RF, "feature", "y", "--dry-run")
        check("feature pushes with a lease that expects the branch absent",
              rc == 0 and "--force-with-lease=refs/heads/feat/y:" in out, (rc, out, err))
        rc, out, err = wt(RF, "feature", "y")
        check("feature y created", rc == 0 and g(RF, "ls-remote", "--heads", "origin", "feat/y") != "", (rc, err))
        sh(["git", "--git-dir", os.path.join(T, "featrepo.git"), "update-ref", "-d", "refs/heads/feat/y"], T)
        rc, out, err = wt(RF, "new", "sub3", "--base", "feat/y")
        check("new --base prunes: a feature branch deleted on origin is not a base (stale tracking ref)",
              rc == 1 and "does not exist" in err, (rc, err))
        rc, out, err = wt(RF, "feature", "y")
        check("feature prunes: a branch deleted on origin can be created again", rc == 0, (rc, err))

        # merge by PR number, a mismatched head branch name, and `wt sync`
        def pushed_as(name, remote_name):
            wt(R, "new", name)
            pp = os.path.join(R, ".worktrees", name)
            commit(pp, name + ".txt", name + "\n")
            g(pp, "push", "-q", "origin", "HEAD:" + remote_name)
            return pp, g(pp, "rev-parse", "HEAD")

        def merge_ready(v, pr_head):
            setup_gate([cm("me", verdict_line(APPROVE, pr_head), "2026-01-02T00:00:00Z", 2)], v=v)
            canned("check_runs.json", {"total_count": 0, "check_runs": []})

        bn, bn_sha = pushed_wt("bynum")
        bview = dict(view, number=31, headRefOid=bn_sha, headRefName="bynum", baseRefName="main",
                     url="https://github.com/example/proj/pull/31")
        merge_ready(bview, bn_sha)
        rc, out, err = wt(R, "merge", "31", "--dry-run")
        check("merge by PR number: finds the worktree on the PR's head branch",
              rc == 0 and "merges bynum into main" in out and "user consent found" in out, (rc, out, err))
        rc, out, err = wt(R, "merge", "#31", "--dry-run")
        check("merge by #PR number works too", rc == 0 and "merges bynum into main" in out, (rc, out, err))
        rc, out, err = wt(R, "merge", "31")
        mc = [e["argv"] for e in log() if e["argv"][:2] == ["pr", "merge"]]
        check("merge by PR number merges that PR, pinned to the head, consent keyed on (repo, number)",
              rc == 0 and len(mc) == 1 and mc[0][2] == "31" and bn_sha in mc[0] and not os.path.isdir(bn),
              (rc, out, err, mc))
        rc, out, err = wt(R, "merge", "9999")
        check("merge of a number that is neither a worktree nor a PR here is refused",
              rc == 1 and "gh failed" in err and "9999" in err
              and "PullRequest" in err, (rc, err))

        wn, wn_sha = pushed_wt("77")
        na, na_sha = pushed_wt("numa")
        nview = dict(view, number=77, headRefOid=na_sha, headRefName="numa", baseRefName="main",
                     url="https://github.com/example/proj/pull/77")
        merge_ready(nview, na_sha)
        rc, out, err = wt(R, "merge", "77", "--dry-run")
        check("merge: a worktree named like a number wins over the PR number",
              rc == 4 and "PR head" in err and "merges" not in out, (rc, out, err))

        mm, mm_sha = pushed_as("mmlocal", "mmremote")
        mview = dict(view, number=33, headRefOid=mm_sha, headRefName="mmremote", baseRefName="main",
                     url="https://github.com/example/proj/pull/33")
        merge_ready(mview, mm_sha)
        rc, out, err = wt(R, "merge", "33", "--dry-run")
        check("merge: local branch name differs from the PR head name; pushed check uses the PR head sha",
              rc == 0 and "merges mmremote into main" in out and "--delete-branch" in out, (rc, out, err))
        canned("pr_list_base_open_mmremote.json", [{"number": 99}])
        rc, out, err = wt(R, "merge", "33", "--dry-run")
        check("merge: the #178 check asks about headRefName, so a PR targeting mmremote keeps the branch",
              rc == 0 and "--delete-branch" not in out and "#99 target mmremote" in out, (rc, out, err))
        check("merge: open-PR lookup used the head name, never the local name",
              any(e["argv"][:2] == ["pr", "list"] and "mmremote" in e["argv"] for e in log())
              and not any(e["argv"][:2] == ["pr", "list"] and "mmlocal" in e["argv"] for e in log()))
        commit(mm, "mm2.txt", "more\n")
        rc, out, err = wt(R, "merge", "mmlocal", "--dry-run")
        check("merge: an unpushed commit on a mismatched branch is still refused (4)",
              rc == 4 and "push first" in err, (rc, err))

        SR = mkrepo("syncrepo")

        def sync_wt(name, remote_name=None, fname=None, text="x\n"):
            wt(SR, "new", name)
            pp = os.path.join(SR, ".worktrees", name)
            commit(pp, fname or name + ".txt", text)
            g(pp, "push", "-q", "origin", "HEAD:" + (remote_name or name))
            g(pp, "fetch", "-q", "origin")
            return pp

        def advance_main(fname, text):
            commit(SR, fname, text, "main moves")
            g(SR, "push", "-q", "origin", "main")

        sa = sync_wt("synca")
        advance_main("m1.txt", "m1\n")
        reset_stub()
        canned("no_pr", "1")   # the stub's `pr view` answers "no pull requests found for branch"
        rc, out, err = wt(SR, "sync", "synca")
        g(sa, "fetch", "-q", "origin")
        check("sync clean: merges the base, pushes plainly, reminds that the head sha changed",
              rc == 0 and "no force" in out and "fresh review" in out
              and g(sa, "rev-parse", "HEAD") == g(sa, "rev-parse", "origin/synca")
              and len(g(sa, "rev-list", "--parents", "-n1", "HEAD").split()) == 3
              and os.path.exists(os.path.join(sa, "m1.txt")), (rc, out, err))
        before = g(sa, "rev-parse", "origin/synca")
        rc, out, err = wt(SR, "sync", "synca")
        check("sync up to date: says so and pushes nothing",
              rc == 0 and "nothing pushed" in out and g(sa, "rev-parse", "origin/synca") == before, (rc, out, err))

        sb = sync_wt("syncb", fname="README", text="branch side\n")
        advance_main("README", "main side\n")
        sb_head = g(sb, "rev-parse", "HEAD")
        rc, out, err = wt(SR, "sync", "syncb")
        g(sb, "fetch", "-q", "origin")
        check("sync conflict: aborts, names the files, exits 5, pushes nothing",
              rc == 5 and "README" in err and g(sb, "rev-parse", "HEAD") == sb_head
              and g(sb, "rev-parse", "origin/syncb") == sb_head and not is_dirty(sb)
              and sh(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], sb)[0] != 0, (rc, out, err))

        sf = sync_wt("featwt")
        g(sf, "branch", "-m", "feat/featwt")
        sf_head = g(sf, "rev-parse", "HEAD")
        rc, out, err = wt(SR, "sync", "featwt")
        check("sync refuses a feat/ branch and says why",
              rc == 1 and "feature branch" in err and "unreviewed merge" in err
              and g(sf, "rev-parse", "HEAD") == sf_head, (rc, out, err))

        sc = sync_wt("syncc")
        advance_main("m3.txt", "m3\n")
        sc_head = g(sc, "rev-parse", "HEAD")
        rc, out, err = wt(SR, "sync", "syncc", "--dry-run")
        check("sync --dry-run prints the commands and changes nothing",
              rc == 0 and "git merge --no-edit origin/main" in out and "HEAD:syncc" in out
              and "--force" not in out and g(sc, "rev-parse", "HEAD") == sc_head, (rc, out, err))
        open(os.path.join(sc, "wip.txt"), "w").write("w\n")
        rc, out, err = wt(SR, "sync", "syncc")
        check("sync refuses a dirty worktree (4)", rc == 4 and "uncommitted" in err, (rc, err))
        os.remove(os.path.join(sc, "wip.txt"))

        sd = sync_wt("syncd", remote_name="syncd-remote")
        advance_main("m4.txt", "m4\n")
        sd_head = g(sd, "rev-parse", "HEAD")
        reset_stub()
        canned("pr_view.json", {"number": 61, "headRefName": "syncd-remote", "headRefOid": sd_head,
                                "baseRefName": "main", "state": "OPEN",
                                "url": "https://github.com/example/proj/pull/61"})
        rc, out, err = wt(SR, "sync", "61")
        g(sd, "fetch", "-q", "origin")
        check("sync by PR number: merges the PR's base and pushes to the PR's head branch name",
              rc == 0 and g(sd, "rev-parse", "HEAD") == g(sd, "rev-parse", "origin/syncd-remote")
              and g(sd, "rev-parse", "HEAD") != sd_head and os.path.exists(os.path.join(sd, "m4.txt")),
              (rc, out, err))

        # fix round 1 (#180): base, state, push failure, PR-number resolution
        TCL = os.path.join(T, "syncclone")
        g(T, "clone", "-q", os.path.join(T, "syncrepo.git"), TCL)
        wt(SR, "feature", "bx")
        sx = sync_wt("subx")           # placeholder; recut below with --base
        g(SR, "worktree", "remove", "--force", sx)
        g(SR, "branch", "-D", "subx")
        g(SR, "push", "-q", "origin", "--delete", "subx")
        wt(SR, "new", "subx", "--base", "feat/bx")
        sx = os.path.join(SR, ".worktrees", "subx")
        commit(sx, "subx.txt", "s\n")
        g(sx, "push", "-q", "origin", "HEAD:subx")
        g(TCL, "fetch", "-q", "origin")
        g(TCL, "checkout", "-q", "-B", "feat/bx", "origin/feat/bx")
        commit(TCL, "fbx.txt", "fbx\n", "feature moves")
        g(TCL, "push", "-q", "origin", "feat/bx")
        advance_main("m5.txt", "m5\n")
        reset_stub()
        canned("fail_view", "1")
        sx_head = g(sx, "rev-parse", "HEAD")
        rc, out, err = wt(SR, "sync", "subx")
        g(sx, "fetch", "-q", "origin")
        check("sync: a gh failure (not 'no PR') refuses, pushes nothing",
              rc == 1 and "refusing to guess" in err and g(sx, "rev-parse", "origin/subx") == sx_head
              and g(sx, "rev-parse", "HEAD") == sx_head, (rc, out, err))
        reset_stub()
        canned("no_pr", "1")
        rc, out, err = wt(SR, "sync", "subx")
        check("sync with no PR yet uses the base recorded by `wt new --base`, not main",
              rc == 0 and os.path.exists(os.path.join(sx, "fbx.txt"))
              and not os.path.exists(os.path.join(sx, "m5.txt")), (rc, out, err))

        for st in ("MERGED", "CLOSED"):
            se = sync_wt("sync" + st.lower())
            advance_main("m6%s.txt" % st, "m6\n")
            reset_stub()
            canned("pr_view.json", {"number": 70, "headRefName": "sync" + st.lower(), "state": st,
                                    "headRefOid": g(se, "rev-parse", "HEAD"), "baseRefName": "main",
                                    "url": "https://github.com/example/proj/pull/70"})
            se_head = g(se, "rev-parse", "HEAD")
            rc, out, err = wt(SR, "sync", "sync" + st.lower())
            check("sync refuses a %s PR (exit 1, names the state) and leaves the worktree HEAD alone" % st,
                  rc == 1 and st in err and g(se, "rev-parse", "HEAD") == se_head, (rc, out, err))

        sfl = sync_wt("syncfail")
        advance_main("m7.txt", "m7\n")
        reset_stub()
        canned("no_pr", "1")
        sfl_head = g(sfl, "rev-parse", "HEAD")
        hook = os.path.join(T, "syncrepo.git", "hooks", "pre-receive")
        open(hook, "w").write("#!/bin/sh\nexit 1\n")
        os.chmod(hook, 0o755)
        rc, out, err = wt(SR, "sync", "syncfail")
        merged_sha = g(sfl, "rev-parse", "HEAD")
        check("sync: a failed push says a local merge was left, names the sha and both ways out",
              rc == 1 and "LEFT" in err and merged_sha[:10] in err and "reset --hard ORIG_HEAD" in err
              and "push origin HEAD:syncfail" in err and merged_sha != sfl_head, (rc, out, err))
        rc, out, err = wt(SR, "sync", "syncfail")
        check("sync retry after a failed push does not say 'nothing to sync': it names the unpushed commits (4)",
              rc == 4 and "unpushed" in err and "nothing to sync" not in out, (rc, out, err))
        os.remove(hook)
        g(sfl, "push", "-q", "origin", "HEAD:syncfail")
        rc, out, err = wt(SR, "sync", "syncfail")
        check("sync after the retry push: now truly up to date", rc == 0 and "nothing pushed" in out, (rc, out, err))

        sbh = sync_wt("syncbehind")
        reset_stub()
        canned("no_pr", "1")
        g(TCL, "fetch", "-q", "origin")
        g(TCL, "checkout", "-q", "-B", "syncbehind", "origin/syncbehind")
        commit(TCL, "elsewhere.txt", "e\n", "pushed from another clone")
        g(TCL, "push", "-q", "origin", "syncbehind")
        sbh_head = g(sbh, "rev-parse", "HEAD")
        rc, out, err = wt(SR, "sync", "syncbehind")
        check("sync (#180 N3): a HEAD BEHIND origin/<head> says behind and nothing to push, not 'unpushed commits'",
              rc == 4 and "BEHIND" in err and "unpushed" not in err and "ff-only" in err
              and g(sbh, "rev-parse", "HEAD") == sbh_head, (rc, out, err))

        sg = sync_wt("syncreset")
        advance_main("m8.txt", "m8\n")
        sg_head = g(sg, "rev-parse", "HEAD")
        open(hook, "w").write("#!/bin/sh\nexit 1\n")
        os.chmod(hook, 0o755)
        rc, out, err = wt(SR, "sync", "syncreset")
        os.remove(hook)
        g(sg, "reset", "-q", "--hard", "ORIG_HEAD")
        check("sync: the printed `reset --hard ORIG_HEAD` undoes the left merge",
              rc == 1 and g(sg, "rev-parse", "HEAD") == sg_head, (rc, err))

        # PR-number resolution
        wt(R, "new", "fzbase")  # unused branch name guard: keep R's own worktrees distinct
        g(R, "worktree", "remove", "--force", os.path.join(R, ".worktrees", "fzbase"))
        g(R, "branch", "-D", "fzbase")
        wt(R, "feature", "fz")
        wt(R, "new", "fzsub", "--base", "feat/fz")
        g(R, "fetch", "-q", "origin")
        fz_tip = g(R, "rev-parse", "origin/feat/fz")
        fview = dict(view, number=80, headRefName="feat/fz", headRefOid=fz_tip, baseRefName="main",
                     url="https://github.com/example/proj/pull/80")
        merge_ready(fview, fz_tip)
        rc, out, err = wt(R, "merge", "80", "--dry-run")
        check("merge by the final feature PR's number: the feat/ branch wins over a fresh sub worktree at its tip",
              rc == 0 and "merges feat/fz into main" in out
              and os.path.isdir(os.path.join(R, ".worktrees", "fzsub")), (rc, out, err))

        up = os.path.join(R, ".worktrees", "upm")
        wt(R, "new", "upm")
        commit(up, "upm.txt", "u\n")
        g(up, "push", "-q", "-u", "origin", "HEAD:upm-other")
        up_sha = g(up, "rev-parse", "HEAD")
        uview = dict(view, number=81, headRefName="different", headRefOid=up_sha, baseRefName="main",
                     url="https://github.com/example/proj/pull/81")
        merge_ready(uview, up_sha)
        rc, out, err = wt(R, "merge", "81", "--dry-run")
        check("merge by number: a sha-matched worktree tracking a differently named upstream is refused",
              rc == 1 and "tracks origin/upm-other" in err and os.path.isdir(up), (rc, out, err))

        wt(R, "new", "twa")
        wt(R, "new", "twb")
        tsha = g(os.path.join(R, ".worktrees", "twa"), "rev-parse", "HEAD")
        tview = dict(view, number=82, headRefName="nomatch", headRefOid=tsha, baseRefName="main",
                     url="https://github.com/example/proj/pull/82")
        merge_ready(tview, tsha)
        rc, out, err = wt(R, "merge", "82", "--dry-run")
        check("merge by number: two worktrees at the PR's head commit are refused",
              rc == 1 and "more than one worktree" in err, (rc, out, err))

        so, so_sha = pushed_as("shaonly", "shaonly-remote")
        sview = dict(view, number=83, headRefName="shaonly-remote", headRefOid=so_sha, baseRefName="main",
                     url="https://github.com/example/proj/pull/83")
        merge_ready(sview, so_sha)
        rc, out, err = wt(R, "merge", "83", "--dry-run")
        check("merge by number: a lone sha-matched worktree that tracks only its base (the cut-from allowance) is accepted",
              rc == 0 and "merges shaonly-remote into main" in out, (rc, out, err))
        check("merge by number (#180 N1): a worktree found only by head commit is not slated for removal",
              "git worktree remove" not in out and "kept: it was matched by head commit" in out, out)
        rc, out, err = wt(R, "merge", "83")
        check("merge by number (#180 N1): the merge goes through but the sha-matched worktree and branch are KEPT",
              rc == 0 and "KEPT" in out and os.path.isdir(so)
              and g(R, "rev-parse", "--verify", "-q", "refs/heads/shaonly") != "", (rc, out, err))

        ah, ah_sha = pushed_as("aheadn", "aheadn-remote")
        commit(ah, "aheadn2.txt", "local only\n")
        aview = dict(view, number=84, headRefName="aheadn-remote", headRefOid=ah_sha, baseRefName="main",
                     url="https://github.com/example/proj/pull/84")
        merge_ready(aview, ah_sha)
        rc, out, err = wt(R, "merge", "84", "--dry-run")
        check("merge by number (#180 N2): a renamed-push worktree with unpushed commits says so, not just 'no worktree'",
              rc == 1 and "has no worktree here" in err and "not pushed" in err and "aheadn" in err
              and "name the worktree" in err, (rc, out, err))

        # F2 (#192 review): a pushed worktree stacked on the PR head is not "unpushed"
        sk = os.path.join(R, ".worktrees", "stackedn")
        wt(R, "new", "stackedn")
        commit(sk, "stackedn0.txt", "pr head\n")
        sk_head = g(sk, "rev-parse", "HEAD")
        commit(sk, "stackedn.txt", "stacked\n")
        g(sk, "push", "-q", "origin", "HEAD:stackedn-remote")
        sview2 = dict(view, number=85, headRefName="stackedn-base", headRefOid=sk_head,
                      baseRefName="main", url="https://github.com/example/proj/pull/85")
        merge_ready(sview2, sview2["headRefOid"])
        rc, out, err = wt(R, "merge", "85", "--dry-run")
        check("merge by number (#192 F2): a pushed worktree stacked on the PR head is not called unpushed",
              rc == 1 and "has no worktree here" in err and "not pushed" not in err and "push them" not in err
              and "stacked on the PR's head" in err and "stackedn" in err, (rc, out, err))

        # fork PRs (#339): the head is on no origin branch, only on refs/pull/<N>/head
        FK = mkrepo("forkrepo")
        FKO = os.path.join(T, "forkrepo.git")
        FKC = os.path.join(T, "forkclone")   # stands in for the contributor
        g(T, "clone", "-q", FKO, FKC)
        commit(FKC, "fork.txt", "fork\n", "from a fork")
        fk_sha = g(FKC, "rev-parse", "HEAD")
        g(FKC, "push", "-q", "origin", "HEAD:refs/pull/90/head")

        def fork_view(name="fix/judge", oid=fk_sha, number=90, state="OPEN"):
            return dict(view, number=number, headRefName=name, headRefOid=oid, baseRefName="main",
                        state=state, isCrossRepository=True,
                        url="https://github.com/example/proj/pull/%d" % number)

        def merges():
            return [e["argv"] for e in log() if e["argv"][:2] == ["pr", "merge"]]

        def local_state():
            return (g(FK, "for-each-ref"), g(FK, "worktree", "list", "--porcelain"))

        def origin_refs():
            return g(T, "--git-dir", FKO, "for-each-ref")

        merge_ready(fork_view(), fk_sha)
        before = local_state()
        rc, out, err = wt(FK, "merge", "90", "--dry-run")
        check("fork merge --dry-run: gates pass, no --delete-branch, nothing merged",
              rc == 0 and "verdict gate passed" in out and "CI gate passed" in out
              and "contributor's fork" in out and "--delete-branch" not in out and not merges(), (rc, out, err))
        rc, out, err = wt(FK, "merge", "90")
        mc = merges()
        check("fork merge by number: no worktree and no origin ref needed, pinned to the head",
              rc == 0 and len(mc) == 1 and mc[0][2] == "90" and "--delete-branch" not in mc[0]
              and mc[0][mc[0].index("--match-head-commit") + 1] == fk_sha, (rc, out, err, mc))
        check("fork merge: no local branch, worktree or remote ref appears, and the fork commit is not fetched",
              local_state() == before and sh(["git", "cat-file", "-e", fk_sha], FK)[0] != 0,
              (before, local_state()))
        check("fork merge: gh pr view asks for isCrossRepository, and no open-PR lookup for the fork's name",
              any(e["argv"][:2] == ["pr", "view"]
                  and "isCrossRepository" in e["argv"][e["argv"].index("--json") + 1].split(",") for e in log())
              and not any(e["argv"][:2] == ["pr", "list"] for e in log()), log())

        for name in ("feat/suite-timeout", "main"):
            merge_ready(fork_view(name), fk_sha)
            rc, out, err = wt(FK, "merge", "90")
            check("fork merge: a head branch named %s on the fork merges" % name,
                  rc == 0 and len(merges()) == 1 and "--delete-branch" not in merges()[0]
                  and local_state() == before, (rc, out, err))

        wt(FK, "new", "samename")
        SN = os.path.join(FK, ".worktrees", "samename")
        for label, sn_sha in (("another commit", fk_sha), ("the same commit", None)):
            if sn_sha is None:
                commit(SN, "sn.txt", "sn\n")
                sn_sha = g(SN, "rev-parse", "HEAD")
                g(SN, "push", "-q", "origin", "HEAD:refs/pull/91/head")
                number = 91
            else:
                number = 90
            merge_ready(fork_view("samename", sn_sha, number), sn_sha)
            had = local_state()
            rc, out, err = wt(FK, "merge", str(number))
            check("fork merge: a local worktree of the same name at %s survives untouched" % label,
                  rc == 0 and len(merges()) == 1 and "--delete-branch" not in merges()[0]
                  and os.path.isdir(SN) and local_state() == had, (rc, out, err))

        other = "d" * 40
        good = [cm("me", verdict_line(APPROVE, fk_sha), "2026-01-02T00:00:00Z", 2)]
        bad_ci = {"total_count": 1, "check_runs": [{"name": "t", "status": "completed", "conclusion": "failure"}]}
        wait_ci = {"total_count": 1, "check_runs": [{"name": "t", "status": "in_progress", "conclusion": None}]}
        for label, code, word, v, comments, runs in (
                ("no verdict", 6, "no review verdict", fork_view(), [], None),
                ("CHANGES", 6, "CHANGES", fork_view(),
                 [cm("me", verdict_line(CHANGES, fk_sha), "2026-01-02T00:00:00Z", 2)], None),
                ("APPROVE at a stale sha", 6, "approved sha", fork_view(),
                 [cm("me", verdict_line(APPROVE, other), "2026-01-02T00:00:00Z", 2)], None),
                ("APPROVE by another login", 6, "other authors", fork_view(),
                 [cm("stranger", verdict_line(APPROVE, fk_sha), "2026-01-02T00:00:00Z", 2)], None),
                ("failing CI", 8, "CI gate refused", fork_view(), good, bad_ci),
                ("pending CI", 8, "CI gate refused", fork_view(), good, wait_ci),
                ("state not OPEN", 1, "not OPEN", fork_view(state="CLOSED"), good, None),
                ("ls-remote sha mismatch", 4, fk_sha, fork_view(oid=other),
                 [cm("me", verdict_line(APPROVE, other), "2026-01-02T00:00:00Z", 2)], None),
                ("missing pull ref", 4, "missing", fork_view(number=92), good, None),
                ("unusable head sha", 4, "no usable head sha", fork_view(oid="abc"), good, None)):
            setup_gate(comments, v=v)
            if runs:
                canned("check_runs.json", runs)
            rc, out, err = wt(FK, "merge", str(v["number"]))
            check("fork merge refuses: %s (%d), no pr merge" % (label, code),
                  rc == code and word in err and not merges(), (rc, out, err))

        # by worktree name: refused whether or not the local HEAD is on origin
        wt(FK, "new", "byname")
        merge_ready(fork_view(), fk_sha)
        rc, out, err = wt(FK, "merge", "byname")
        check("fork merge by worktree name (HEAD on origin) refuses and names the number",
              rc == 1 and "wt merge 90" in err and "verdict gate" not in out + err and not merges()
              and not any(e["argv"][0] == "api" and e["argv"][-1].endswith("/comments") for e in log()),
              (rc, out, err))
        BN = os.path.join(FK, ".worktrees", "byname")
        commit(BN, "byname.txt", "b\n")
        merge_ready(fork_view(), fk_sha)
        reset_stub()
        rc, out, err = wt(FK, "merge", "byname")
        check("fork merge by worktree name (HEAD not on origin) points at merge by number, without asking gh",
              rc == 4 and "merge it by number" in err and not log(), (rc, out, err))

        # sync refuses a fork PR; main has moved, so a sync that ran would merge and push
        commit(FK, "moved.txt", "m\n", "main moves")
        g(FK, "push", "-q", "origin", "main")
        bn_head = g(BN, "rev-parse", "HEAD")
        for label, cwd_args in (("by number", ("90",)), ("by number --dry-run", ("90", "--dry-run")),
                                ("by worktree name", ("byname",)),
                                ("by worktree name --dry-run", ("byname", "--dry-run"))):
            merge_ready(fork_view("byname"), fk_sha)
            refs, had = origin_refs(), local_state()
            rc, out, err = wt(FK, "sync", *cwd_args)
            check("sync %s refuses a fork PR and touches no ref" % label,
                  rc == 1 and "comes from a fork; not syncing" in err and "dry run" not in out and origin_refs() == refs
                  and local_state() == had and g(BN, "rev-parse", "HEAD") == bn_head, (rc, out, err))

    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
