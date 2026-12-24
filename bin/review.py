#!/usr/bin/env python3
"""review.py -- prepare a reviewer prompt for a PR, and post the reviewer's verdict on it.

Run from inside a checkout of the PR's repo (a worktree is fine). Implements
rules/review-contract.md; the verdict marker and its parser live in bin/wt.py and are imported
here, never restated.

    review.py prepare <PR>
        Fetch the PR's head sha, title, body and diff, run the test-edit check on the diff, and
        write a reviewer prompt plus meta.json under the state dir
        (<state_dir>/review/<owner>-<repo>-<PR>/). Prints the prompt path, the head sha and the
        review round. Says so, and still exits 0, when this is the last review the contract's
        fix-round limit allows or the limit is already passed. From round 2 on it also runs the
        test-edit check on the range since the last reviewed head (the sha in the newest own
        verdict comment at another sha; no own verdict, no section) and names that comment.
        It first prints one parseable line, `reviewer: tier=<docs|small|large> model=<m>
        effort=<e> (agent=<claude|codex>)`, and a `reason:` line saying which rule picked the tier
        (see TIERS below); the review skills run the reviewer on exactly that model and effort.
        If spawning the reviewer fails because its model is unavailable (a usage cap), rerun
        `prepare <PR> --unavailable <model>` (repeatable) and spawn what it prints: the tier steps
        down large -> small -> docs (after the fix-round choice) to the first whose configured
        model is not listed, the `reason:` line says so, and meta.json records `fallback_from`
        (the models skipped, else null). With no tier left it exits 1 and writes no prompt or
        meta.json (an older meta.json is left as it was).
        When a local branch of the PR's head name exists and GitHub's head differs from its tip,
        it waits (up to ~20 s) unless the local branch is behind GitHub (push lag, including a
        force-push GitHub has not caught up with). It refuses at once, with nothing written, when
        the local branch is behind GitHub or GitHub's head commit is not fetched locally, and after
        the wait when they still differ. A head that moves while preparing is refused too.
    review.py post <PR> APPROVE|CHANGES --body-file FILE [--dry-run]
        Post the reviewer's reply as the verdict comment: first line
        `Review verdict: <V> <head sha>`, then the body. Refuses when the PR head moved since
        `prepare` (the reviewer read a different commit), when `prepare` was never run, when the
        body is empty, when its last non-empty line is not exactly `VERDICT: APPROVE` or
        `VERDICT: CHANGES`, or when that line disagrees with <V>. A CHANGES that brings the
        account's CHANGES verdicts past the fix-round limit prints a stop-and-report line.
        --dry-run prints the comment and posts nothing.
    review.py nits list [--since DATE] [--out FILE]
        The nit sweep's first step. Reads, in one comments call and one merged-PR call, the
        verdict comments by the configured account since --since (default NITS_SINCE) and writes
        a markdown file (default under the state dir; the path is printed): one section per merged
        PR whose newest own APPROVE has no own `Review nits:` marker comment after it, with the
        verdict URL, its `## Non-blocking` section verbatim (no heading: the whole APPROVE body;
        `none`: skipped and counted), a stale hint per touched file (gone on origin/main, or
        changed since the merge commit), and the unticked lines of the open `Leftover review
        nits` issue. Last line: `N unswept PRs, M nits, K tracking lines`.
    review.py nits mark <sweepPR> --dispositions FILE [--since DATE] [--dry-run]
        After the sweep PR merged (refuses otherwise): FILE has one line per nit, `<PR> N<k>
        fixed` or `<PR> N<k> dropped <reason>` (`<PR> all fixed|dropped <reason>` for a verdict
        with no numbered nits). Refuses the whole file on a malformed line, an unknown PR or
        undisposed nit; else posts one marker comment per source PR and `not carried (sweep PR)`
        on the sweep PR. An empty FILE (every nit came from the tracking issue) marks only the
        sweep PR, and is refused while any other PR is unswept. The merge gate ignores markers.
        --dry-run prints them instead.
    review.py --selftest

TIERS. The tier is computed from the PR's FILE LIST (`gh pr view --json files`), never from
diff text, and models and efforts come from config `[models]`:
    docs   every changed file is prose (PROSE_EXT) or a docs/ image, and none is risky; prose that
           agents follow (skills/, rules/, SKILL.md, CLAUDE*.md, *rules*.md, ...; see is_prose) is code
    small  code under `[review].large_min_lines` changed lines (default 80), no risky path
    large  that many lines or more, OR any RISKY path (one list, RISKY_*, below), OR anything
           unmeasurable or odd (no file list, a truncated list, a list that disagrees with the
           diff's own headers, a binary or rename-only code file): review is never skipped.
Lines count only non-prose files.

FIX ROUNDS. A `large` PR drops to `small` on a fix round, and the prompt gets a `## Findings to
check (fix round)` section holding the previous CHANGES verdict, when ALL hold: the newest own
verdict at another head is CHANGES (a push after an APPROVE stays large) and its `Reviewer:` line
says tier=large (missing or another tier keeps large); `git diff <that head>..<head>` can be
measured (both commits present, an ancestor, no binary entry, no zero-line code file, no code
renamed to a prose name, no prose renamed to a code or instruction name, a non-empty range); its
non-prose lines are under `[review].large_min_lines`; no file in it is risky; and
`[review].rereview_downgrade` (default true, the kill switch) is not false. The reason line says
why it dropped or stayed large; meta.json records `fix_round_from`. `post` adds the
`Reviewer: tier=... model=... effort=...` line from meta.json (with a ` (fallback: <m> unavailable)`
suffix after a fallback); a body that starts with a different one is refused, and so is a body with
a `Reviewer:` line when meta.json has no tier, model and effort to check it against. The next fix
round reads the tier from that line, so a stepped tier counts as the round's tier.

The comment is posted with the token from `[wt].token_command` (the account whose verdicts
`wt merge` trusts). The test-edit check's extra globs come from `[review].test_globs`.

Exit codes: 0 ok; 1 fatal, no subcommand, or a refusal (no prepare, empty body, a body that does
not end in its own VERDICT line, verdict mismatch, PR not open); 2 a usage error (argparse: bad
verdict word, unknown flag); 3 token command failed; 4 the PR head moved since prepare. A failing
--selftest exits 1.
"""
import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import notes_config  # noqa: E402
import test_edit_check  # noqa: E402
import wt  # noqa: E402

CONTRACT = os.path.join(os.path.dirname(HERE), "rules", "review-contract.md")
BINDIR = HERE                # where on_verdict_posted looks for live.py
DIFF_INLINE_CAP = 200 * 1024
LIST_CAP = 100               # gh returns at most this many files; a full list may be truncated
FIX_ROUND_LIMIT = 2          # the contract allows at most this many fix rounds
# The sentence a fork PR's verdict must carry; `post` refuses a fork verdict without it.
FORK_LINE = "Suite not run: this is a fork PR, so its code was not executed."
_BODY_VERDICT = re.compile(r"^VERDICT: (%s|%s)$" % (wt.APPROVE, wt.CHANGES))

INSTRUCTIONS = """\
You are the reviewer. You have fresh context: no builder transcript and no opinion of this
change comes with this prompt. Your job is to REFUTE the change, not to grade it: find the
input, state or sequence that makes it wrong.

- Start with the test-edit check output at the top: any edit to a test, fixture or guard that
  would have caught this change is the first thing to examine.
- Read the files at the head sha for context beyond the diff, not only the diff.
- For EVERY finding quote the file, the line number and the lines themselves. A finding with no
  quote is not a finding.
- For each finding say what breaks, how to trigger it, and whether it blocks the merge.
- Verify the change against the spec below, including what it should refuse or leave alone.
- Do not post anything and do not change any file; report to the session that spawned you.

END your reply with a final line that is exactly one of these, and nothing after it:

VERDICT: APPROVE
VERDICT: CHANGES

APPROVE means nothing blocks the merge. CHANGES means at least one blocking finding.

List every non-blocking finding under the exact heading `## Non-blocking`, numbered N1, N2, ...
(each still quotes its code like any finding). Write `none` under that heading when there are
none. On a fix round, repeat any nit from the earlier verdict that is still open, with its number.
"""


def fork_section(orp, num):
    """The prompt section for a PR from a fork (gh's isCrossRepository): read, never run."""
    return ("## Fork PR: do not run its code\n\n"
            "This PR comes from a fork (isCrossRepository is true). Its code is unreviewed and "
            "from outside the repo, and running it would execute a stranger's code on this "
            "machine. Do not execute any of it: no tests, no conftest.py or anything it imports, "
            "no make targets, scripts, builds, installs or imports. Read the PR and its diff only "
            "(`git show` at the head sha is reading). Take test results from the PR's CI checks "
            "(`gh pr checks %s -R %s`); if it has none, say there are no test results at all.\n\n"
            "Include this exact line in your reply, before the final VERDICT line, or the "
            "verdict cannot be posted:\n\n%s\n" % (num, orp, FORK_LINE))


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slug(owner, repo, pr):
    return "%s-%s-%s" % (owner, repo, pr)


def _review_dir(owner, repo, pr, cfg):
    return notes_config.state_path("review", _slug(owner, repo, pr), cfg=cfg)


def _pr_view(gh, main, pr, owner_repo=None):
    args = ["pr", "view", str(pr), "--json", "number,headRefOid,headRefName,isCrossRepository,state,url,title,body,files"]
    if owner_repo:
        args += ["-R", owner_repo]
    try:
        view = gh.json(args, main)
    except wt.GhError as exc:
        raise wt.Die(1, "gh pr view failed: %s" % exc)
    if not isinstance(view, dict) or not wt._SHA.match(view.get("headRefOid") or ""):
        raise wt.Die(1, "gh pr view returned no usable head sha for PR %s" % pr)
    return view

# GitHub's API can lag a push by seconds; prepare waits this long for it to agree with the
# local tip of the PR's branch before it refuses.
HEAD_WAIT_TOTAL = 20.0
HEAD_WAIT_STEP = 2.0
# settle_head's clock, as module names so the selftest can stub them without patching the time
# module (subprocess's own timeout polling calls time.sleep, which made a stub of it flaky).
_sleep = time.sleep
_clock = time.monotonic
_REPO_GIT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
                 "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE")


def _clean_git(repo, *args):
    """(rc, stdout) of git in `repo` with any caller repo-pointing GIT_* variables dropped."""
    env = {k: v for k, v in os.environ.items() if k not in _REPO_GIT_ENV}
    try:
        r = subprocess.run(["git", "-C", repo] + list(args), capture_output=True, timeout=60,
                           env=env)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    return r.returncode, r.stdout.decode("utf-8", errors="replace").strip()


def local_branch_tip(repo, branch):
    """Full sha of local branch `branch` in `repo`, or None when there is no such branch."""
    if not branch:
        return None
    rc, out = _clean_git(repo, "rev-parse", "--verify", "-q", "refs/heads/%s^{commit}" % branch)
    return out if rc == 0 and wt._SHA.match(out) else None


def _have_commit(repo, sha):
    """True when commit `sha` is in the local object store of `repo`."""
    return _clean_git(repo, "cat-file", "-e", "%s^{commit}" % sha)[0] == 0


def settle_head(gh, main, pr, view, owner_repo):
    """The PR view whose head agrees with the local tip of its branch.

    GitHub's API can still report the previous head right after a push. With a local copy of
    the head branch, re-query with a short backoff until they agree, unless the local branch is
    behind GitHub (ahead or diverged can be push lag, a force-push included). Behind or not
    fetched: refuse at once.
    No local copy (or a fork PR): the API view is used as is.
    """
    branch = view.get("headRefName")
    tip = None if view.get("isCrossRepository") else local_branch_tip(main, branch)
    if not tip:
        return view
    api = view["headRefOid"]
    waited = 0
    if api != tip and not _have_commit(main, api):
        why = "GitHub's head commit is not fetched locally (fetch, then retry)"
    else:
        # Wait unless the local branch is plainly BEHIND GitHub. A local tip ahead is push lag;
        # a "diverged" pair is often a force-push GitHub has not caught up with yet.
        def behind(a):
            return _clean_git(main, "merge-base", "--is-ancestor", tip, a)[0] == 0
        deadline = _clock() + HEAD_WAIT_TOTAL
        while api != tip and not behind(api) and _clock() < deadline:
            _sleep(HEAD_WAIT_STEP)
            waited += HEAD_WAIT_STEP
            view = _pr_view(gh, main, pr, owner_repo)
            api = view["headRefOid"]
        if api == tip:
            return view
        # The reason comes from the LAST head GitHub reported.
        if not _have_commit(main, api):
            why = "GitHub's head commit is not fetched locally (fetch, then retry)"
        elif behind(api):
            why = "the local branch is behind GitHub (pull it)"
        elif _clean_git(main, "merge-base", "--is-ancestor", api, tip)[0] == 0:
            why = ("the local tip is ahead: it has not reached GitHub yet (push it, or wait and "
                   "retry)")
        else:
            why = ("the local branch and GitHub have diverged (if you just force-pushed, retry "
                   "in a few seconds)")
    raise wt.Die(1, "PR #%s: GitHub's head %s does not match the local tip %s of branch %s%s; %s. "
                    "Nothing was prepared."
                 % (pr, api, tip, branch,
                    " after waiting %ds" % int(waited) if waited else "", why))


def round_notice(changes):
    """The fix-round line for an account with `changes` CHANGES verdicts, or None."""
    if changes == FIX_ROUND_LIMIT:
        return ("LAST REVIEW: %d CHANGES verdicts exist, so both fix rounds the contract allows "
                "are used. This is the last review the contract allows; if it finds defects, stop "
                "and report to the user." % changes)
    if changes > FIX_ROUND_LIMIT:
        return ("LIMIT REACHED: %d CHANGES verdicts exist, past the contract's %d fix rounds. "
                "Stop and report to the user instead of starting another round."
                % (changes, FIX_ROUND_LIMIT))
    return None


def count_rounds(comments, login):
    """(prior verdicts by `login`, how many of those are CHANGES)."""
    own = [wt.parse_verdict(c.get("body")) for c in comments
           if ((c.get("user") or {}).get("login") or "").lower() == login.lower()]
    own = [v for v in own if v]
    return len(own), sum(1 for v in own if v[0] == wt.CHANGES)


# ------------------------------------------------------------------ tiers
# THE risky-path list: a PR touching any of these is `large` whatever its size or kind (a one-line
# edit to a guard, hook or rule is the change that most needs a strong reviewer). Matched on the
# lowercased, normalized path. Add a path here and nowhere else.
RISKY_PREFIXES = (
    "hooks/", "githooks/", ".githooks/", ".github/",   # hooks and CI
    "rules/",                                           # the standing rules and review contract
    "skills/review/", "skills/codex/review/",           # the review procedure itself
)
RISKY_FILES = (
    "install.sh", "makefile",
    "bin/wt.py", "bin/review.py", "bin/test_edit_check.py",   # merge gate, review, test-edit check
    "bin/state_home.py", "bin/notes_config.py",               # state paths and config
    "bin/rules_block.py",                                     # writes the rules into both agents
    "tests/run_selftests.sh", "tests/leak_scan.py",           # the test runner and leak scan
)
# Any file whose name says it is one (the checkout guard, the merge-grant hook, tests' guards).
RISKY_NAME_WORDS = ("guard", "consent")
PROSE_EXT = (".md", ".markdown", ".txt", ".rst")
DOCS_MEDIA_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")   # only under docs/


def _norm(path):
    path = posixpath.normpath(str(path).replace("\\", "/")).lstrip("/").lower()
    return path[2:] if path.startswith("./") else path


def risky_reason(path):
    """Why `path` is risky, or None."""
    p = _norm(path)
    for pre in RISKY_PREFIXES:
        if p.startswith(pre):
            return "%s is under %s" % (path, pre)
    if p in RISKY_FILES:
        return "%s is a risky file" % path
    base = posixpath.basename(p)
    for w in RISKY_NAME_WORDS:
        if w in base:
            return "%s looks like a guard (%r in its name)" % (path, w)
    return None


# Prose that agents FOLLOW (skills/, templates/, rules/, SKILL.md, ADAPTER.md, CLAUDE*.md, AGENTS*.md,
# *rules*.md, *.snippet.md) is behaviour, not documentation: it tiers like code.
INSTRUCTION_PREFIXES = ("skills/", "templates/")
INSTRUCTION_NAMES = ("skill.md", "adapter.md", "claude.md", "agents.md")
INSTRUCTION_NAME_WORDS = ("rules",)       # a markdown file with `rules` in its name (rules.local.md)
INSTRUCTION_NAME_STARTS = ("claude.", "agents.")   # CLAUDE.local.md, AGENTS.override.md
INSTRUCTION_SUFFIXES = (".snippet.md",)   # AGENTS/CLAUDE.snippet.md are installed into agent rules


def is_prose(path):
    p = _norm(path)
    if (p.startswith(INSTRUCTION_PREFIXES + ("rules/",)) or p.endswith(INSTRUCTION_SUFFIXES)
            or posixpath.basename(p) in INSTRUCTION_NAMES
            or (p.endswith((".md", ".markdown"))
                and (any(w in posixpath.basename(p) for w in INSTRUCTION_NAME_WORDS)
                     or posixpath.basename(p).startswith(INSTRUCTION_NAME_STARTS)))):
        return False
    return p.endswith(PROSE_EXT) or (p.startswith("docs/") and p.endswith(DOCS_MEDIA_EXT))


_DIFF_HDR = re.compile(r"^diff --git a/(.+) b/(.+)$", re.M)


def pick_tier(files, diff, large_min):
    """(tier, reason) from the PR's file list. `files` is the `gh pr view --json files` list
    ([{path, additions, deletions}]) or None. `diff` is used only to ESCALATE: a path in its
    headers (a rename's old name) that is risky, or headers that disagree with the list, make
    the PR large. Anything unmeasurable or odd is large; review is never skipped."""
    if not isinstance(files, list) or not files:
        return "large", "unmeasurable: no file list for the PR"
    paths, lines, odd = [], 0, None
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("path"), str) or not f["path"]:
            return "large", "unmeasurable: malformed file list entry %r" % (f,)
        a, d = f.get("additions"), f.get("deletions")
        if type(a) is not int or type(d) is not int or a < 0 or d < 0:
            return "large", "unmeasurable: no line counts for %s" % f["path"]
        paths.append(f["path"])
        if not is_prose(f["path"]):
            lines += a + d
            if a + d == 0 and odd is None:
                odd = f["path"]
    if len(files) >= LIST_CAP:
        return "large", "unmeasurable: %d files, the list may be truncated" % len(files)
    hdr_old, hdr_new, pairs = set(), set(), []
    for m in _DIFF_HDR.finditer(diff or ""):
        hdr_old.add(m.group(1))
        hdr_new.add(m.group(2))
        pairs.append((m.group(1), m.group(2)))
    for path in paths + sorted(hdr_old):
        why = risky_reason(path)
        if why:
            return "large", "risky path: " + why
    if {_norm(x) for x in hdr_new} != {_norm(x) for x in paths}:
        return "large", "unmeasurable: the diff's files do not match the PR's file list"
    kept = {_norm(y) for y in paths}
    renamed = sorted(o for o, n in pairs
                     if not is_prose(o) and is_prose(n) and _norm(o) not in kept)
    if renamed:
        return "large", "code renamed to a prose name: %s" % renamed[0]
    unprosed = sorted(o for o, n in pairs
                      if is_prose(o) and not is_prose(n) and _norm(o) not in kept)
    if unprosed:
        return "large", "prose renamed to a code or instruction name: %s" % unprosed[0]
    if all(is_prose(x) for x in paths):
        return "docs", "all %d changed file(s) are prose or docs media" % len(paths)
    if odd:
        return "large", "unmeasurable: %s has no changed lines (binary or rename-only)" % odd
    if lines >= large_min:
        return "large", "%d changed code lines >= %d" % (lines, large_min)
    return "small", "%d changed code lines < %d, no risky path" % (lines, large_min)


TIER_ORDER = ("large", "small", "docs")   # the fallback walks down this list, never up


def reviewer_choice(cfg, files, diff, fix=None, unavailable=()):
    """(tier, reason, model, effort, agent, fix_from, fallback_from) for this PR and the agent.

    `fix` is None, or (prior, repo, num, head) for the fix-round rule (see fix_round_choice);
    `fix_from` is the previous reviewed head when the tier dropped, else None.
    `unavailable` is the set of model names the session could not use (a usage cap): after the
    fix-round choice the tier steps down large -> small -> docs to the first whose configured
    model is not in it. `fallback_from` lists the models skipped (None when nothing stepped).
    Raises wt.Die when no tier is left."""
    agent = cfg["agent"]["kind"]
    large_min = cfg["review"]["large_min_lines"]
    tier, reason = pick_tier(files, diff, large_min)
    fix_from = None
    if fix:
        prior, repo, num, head = fix
        tier, reason, fix_from = fix_round_choice(
            tier, reason, prior, repo, num, head, large_min,
            cfg["review"]["rereview_downgrade"])
    skipped, chosen, first = [], None, tier
    for t in TIER_ORDER[TIER_ORDER.index(tier):]:
        m = cfg["models"][agent]["reviewer_" + t]
        if m["model"] in unavailable:
            if m["model"] not in skipped:
                skipped.append(m["model"])
            continue
        chosen = (t, m)
        break
    if chosen is None:
        raise wt.Die(1, "no reviewer model is left for tier %s and below: unavailable: %s. "
                        "Nothing was prepared; wait for the cap to lift or ask the user"
                        % (first, ", ".join(sorted(unavailable))))
    t, m = chosen
    if skipped:
        reason += " (fallback: %s unavailable, stepped %s -> %s)" % (", ".join(skipped), first, t)
    return t, reason, m["model"], m["effort"], agent, fix_from, (skipped or None)


# ------------------------------------------------------------------ prepare
def _git(repo, *args):
    """(rc, stdout) of a git command in `repo`; rc is None when git could not run."""
    try:
        r = subprocess.run(["git", "-C", repo] + list(args), capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    return r.returncode, r.stdout.decode("utf-8", errors="replace")


def last_review_point(comments, login, head):
    """(sha, verdict comment url) of the last reviewed head, or (None, None).

    Only a posted verdict says a head was reviewed: it is the newest verdict comment by `login`
    whose sha differs from `head`. No own verdict, or none at another sha, means no base.
    """
    found = (None, None)
    for c in comments:
        if ((c.get("user") or {}).get("login") or "").lower() != login.lower():
            continue
        v = wt.parse_verdict(c.get("body"))
        if v and wt._SHA.match(v[1]) and v[1] != head:
            found = (v[1], c.get("html_url"))
    return found


def since_last_review(repo, num, prev, head, url, globs):
    """Markdown sub-section: the test-edit check on `git diff prev..head`, or why it is absent.

    Never raises: any git trouble prints a warning and is said in the section itself.
    """
    title = "### Since the last reviewed head %s\n\n" % prev[:10]
    tail = ("\nThe prior verdict comment is %s . Check whether this fix introduced defects.\n"
            % url) if url else ""

    def unavailable(why):
        print("warning: no since-last-review check: %s" % why, file=sys.stderr)
        return title + ("The check on the range since that head could not be run: %s. Read the "
                        "range yourself with `git -C %s diff %s..%s`.\n%s"
                        % (why, repo, prev[:10], head[:10], tail))

    def have(sha):
        rc, _ = _git(repo, "cat-file", "-e", sha + "^{commit}")
        return rc == 0

    if not (have(prev) and have(head)):
        _git(repo, "fetch", "-q", "origin", "pull/%s/head" % num)
    if not have(prev) or not have(head):
        return unavailable("git does not have both commits locally")
    rc, _ = _git(repo, "merge-base", "--is-ancestor", prev, head)
    if rc == 1:
        return unavailable("the last reviewed head is not an ancestor of this head (history was "
                           "rewritten)")
    if rc != 0:
        return unavailable("git merge-base failed")
    rc, diff = _git(repo, "diff", "--no-ext-diff", "--no-color", "--no-textconv",
                    "%s..%s" % (prev, head))
    if rc != 0:
        return unavailable("git diff failed")
    hits, counts = test_edit_check._scan_blocks(diff, extra_globs=globs)
    out = (test_edit_check.format_output(hits, counts) if hits else
           "The test-edit check found no edited tests, fixtures or guards and no removed "
           "assertions in the changes since that head. It is a heuristic, not proof.")
    return title + out + "\n" + tail


def last_own_verdict(comments, login, head):
    """(verdict, sha, url, body, edited) of the newest verdict comment by `login` at a sha other
    than `head`, or None. `edited` is wt.comment_edited(): an edited verdict is never trusted. Same selection as last_review_point, which keeps its (sha, url) shape."""
    found = None
    for c in comments:
        if ((c.get("user") or {}).get("login") or "").lower() != login.lower():
            continue
        v = wt.parse_verdict(c.get("body"))
        if v and wt._SHA.match(v[1]) and v[1] != head:
            found = (v[0], v[1], c.get("html_url"), c.get("body"), wt.comment_edited(c))
    return found


def _range_numstat(repo, num, prev, head):
    """([(added, deleted, path, old)], None) for `git diff prev..head`, or (None, why it cannot be
    measured). `old` is the pre-rename path for a rename, else None. A binary entry is
    unmeasurable."""
    def have(sha):
        rc, _ = _git(repo, "cat-file", "-e", sha + "^{commit}")
        return rc == 0

    if not (have(prev) and have(head)):
        _git(repo, "fetch", "-q", "origin", "pull/%s/head" % num)
    if not have(prev) or not have(head):
        return None, "git does not have both commits locally"
    rc, _ = _git(repo, "merge-base", "--is-ancestor", prev, head)
    if rc == 1:
        return None, "the last reviewed head is not an ancestor of this head"
    if rc != 0:
        return None, "git merge-base failed"
    rc, out = _git(repo, "diff", "--numstat", "-M", "-z", "--no-ext-diff", "--no-color",
                   "--ignore-submodules=none", "%s..%s" % (prev, head))
    if rc != 0:
        return None, "git diff failed"
    rows = []
    recs = out.split("\0")
    i = 0
    while i < len(recs):
        rec = recs[i]
        i += 1
        if not rec:
            continue
        parts = rec.split("\t", 2)
        if len(parts) != 3:
            return None, "unparseable git numstat output"
        old_path = None
        path = parts[2]
        if path == "":   # a rename: the next two NUL fields are the old and the new path
            if i + 1 >= len(recs) or not recs[i] or not recs[i + 1]:
                return None, "unparseable git numstat output"
            old_path, path = recs[i], recs[i + 1]
            i += 2
        if not (parts[0].isdigit() and parts[1].isdigit()):
            return None, "%s is binary or has no line counts" % path
        rows.append((int(parts[0]), int(parts[1]), path, old_path))
    return rows, None


def fix_round_choice(tier, reason, prior, repo, num, head, large_min, enabled):
    """(tier, reason, fix_from) after the fix-round rule. THE one place that decides it, for both
    agents. `tier`/`reason` come from pick_tier on the whole PR; `prior` is last_own_verdict()'s
    result or None. Only a `large` tier can change: it drops to `small` (fix_from = the previous
    reviewed head) when every guard in the module docstring holds; any doubt keeps it large."""
    if tier != "large" or not prior:
        return tier, reason, None
    verdict, prev, _url, body, edited = prior

    def kept(why):
        return "large", "%s (fix round kept large: %s)" % (reason, why), None

    if edited:
        return kept("prior verdict was edited")
    if verdict != wt.CHANGES:
        return kept("the newest prior verdict is %s, not CHANGES" % verdict)
    if not enabled:
        return kept("[review].rereview_downgrade is false")
    prior_tier = prior_round_tier(body)
    if prior_tier is None:
        return kept("the prior round's tier is not recorded")
    if prior_tier != "large":
        return kept("the prior round ran at tier %s" % prior_tier)
    rows, why = _range_numstat(repo, num, prev, head)
    if rows is None:
        return kept("cannot measure the range since %s: %s" % (prev[:10], why))
    for _a, _d, path, old in rows:
        for p in (path, old):
            risky = risky_reason(p) if p else None
            if risky:
                return kept("risky path since %s: %s" % (prev[:10], risky))
    lines = sum(a + d for a, d, path, _o in rows if not is_prose(path))
    if lines >= large_min:
        return kept("%d code lines since %s >= %d" % (lines, prev[:10], large_min))
    if not rows:
        return kept("no file changes since %s" % prev[:10])
    # The same "odd is large" rules as the whole-PR tier: one copy, in pick_tier.
    files = [{"path": path, "additions": a, "deletions": d} for a, d, path, _o in rows]
    hdr = "".join("diff --git a/%s b/%s\n" % (old or path, path) for _a, _d, path, old in rows)
    t, r = pick_tier(files, hdr, large_min)
    if t == "large":
        return kept("the range since %s is not measurable as small: %s" % (prev[:10], r))
    return ("small", "fix round: %d code lines since %s < %d, no risky path (was large: %s)"
            % (lines, prev[:10], large_min, reason), prev)


_REVIEWER_LINE = re.compile(
    r"^Reviewer: tier=(\S+) model=(\S+) effort=(\S+)(?: \(fallback: .+ unavailable\))?$")


def reviewer_line(meta):
    """The `Reviewer:` line for a verdict comment, from prepare's meta.json."""
    line = "Reviewer: tier=%s model=%s effort=%s" % (meta["tier"], meta["model"], meta["effort"])
    fb = meta.get("fallback_from")
    if isinstance(fb, list) and fb and all(isinstance(x, str) and x for x in fb):
        line += " (fallback: %s unavailable)" % ", ".join(fb)
    return line


def prior_round_tier(body):
    """The tier named by the `Reviewer:` line right after a verdict comment's first line (blank
    lines may come between), or None when absent or unparseable."""
    lines = (body or "").splitlines()
    for ln in lines[1:]:
        if not ln.strip():
            continue
        m = _REVIEWER_LINE.match(ln.rstrip())
        return m.group(1) if m else None
    return None


def findings_section(prior):
    """The `## Findings to check (fix round)` prompt section for a dropped fix round."""
    _v, prev, url, body, _edited = prior
    return ("## Findings to check (fix round)\n\n"
            "This is a fix round at the small tier. The previous verdict is CHANGES, at head %s%s. "
            "Its text follows verbatim. For each finding, say whether it is fixed (quote the "
            "code), then check whether the fix broke anything. The full diff is still below, and "
            "a new blocking defect anywhere in it still means CHANGES.\n\n"
            "----- previous CHANGES verdict (verbatim) -----\n%s\n----- end of previous verdict "
            "-----\n" % (prev[:10], (" (" + url + ")") if url else "", (body or "").rstrip("\n")))


def build_prompt(check_output, contract, title, body, repo_path, sha, diff, diff_path,
                 findings=None, fork=None):
    parts = ["# Review request\n"]
    parts.append("## Edits to tests, fixtures and guards (look at these first)\n\n%s\n" % check_output)
    if fork:
        parts.append(fork)
    if findings:
        parts.append(findings)
    parts.append("## The review contract\n\n%s\n" % contract.rstrip())
    parts.append("## Your instructions\n\n%s" % INSTRUCTIONS)
    parts.append("## The spec it implements (PR title and body)\n\nTitle: %s\n\n%s\n"
                 % (title, (body or "").strip() or "(empty PR body)"))
    parts.append("## Head sha under review\n\n**%s**\n\nStart your reply with the line "
                 "`Head sha read: %s` so the session can see which commit you reviewed. If "
                 "what you read does not match this sha, say so and stop.\n" % (sha, sha))
    parts.append("## Where the code is\n\nLocal repo: %s\nHead sha: %s\n\nRead files at that sha "
                 "with `git -C %s show %s:<path>` for context beyond the diff.\n"
                 % (repo_path, sha, repo_path, sha))
    if diff_path:
        parts.append("## The diff\n\nThe diff is large, so it is in a file: %s\nRead all of it.\n"
                     % diff_path)
    else:
        parts.append("## The diff\n\n```diff\n%s\n```\n" % diff.rstrip("\n"))
    return "\n".join(parts)


def cmd_prepare(args, cfg):
    main, _ = wt.repo_main()
    gh = wt.Gh(cfg)
    view = _pr_view(gh, main, args.pr)
    if view.get("state") != "OPEN":
        raise wt.Die(1, "PR #%s is %s, not OPEN" % (view["number"], view.get("state")))
    owner, repo = wt._owner_repo(view.get("url"))
    orp = "%s/%s" % (owner, repo)
    view = settle_head(gh, main, args.pr, view, orp)
    sha = view["headRefOid"]
    num = view["number"]
    try:
        diff = gh.run(["pr", "diff", str(num), "-R", orp], main)
        login = gh.run(["api", "user", "--jq", ".login"], main).strip()
        comments = gh.json(["api", "--paginate",
                            "repos/%s/issues/%s/comments" % (orp, num)], main)
    except UnicodeDecodeError:
        raise wt.Die(1, "PR #%s: the diff is not UTF-8 (gh output could not be decoded), so "
                        "prepare cannot build a prompt from it" % num)
    except wt.GhError as exc:
        raise wt.Die(1, "gh failed: %s" % exc)
    if not login:
        raise wt.Die(1, "gh api user returned no login")
    # Checks only that the head did not move while the diff was fetched; it cannot tell whether
    # the diff endpoint itself lagged behind a head both views report.
    again = _pr_view(gh, main, args.pr, orp)["headRefOid"]
    if again != sha:
        raise wt.Die(1, "PR #%s: the head changed from %s to %s while preparing; run prepare "
                        "again. Nothing was prepared." % (num, sha, again))
    comments = comments if isinstance(comments, list) else []
    total, changes = count_rounds(comments, login)

    globs = list(cfg["review"]["test_globs"])
    hits, counts = test_edit_check._scan_blocks(diff, extra_globs=globs)
    check_output = (test_edit_check.format_output(hits, counts) if hits else
                    "The test-edit check found no edited tests, fixtures or guards and no removed "
                    "assertions in this diff. It scans removed lines in test-shaped paths and "
                    "removed asserts and check( calls, and it is a heuristic, not proof.")
    try:
        with open(CONTRACT, encoding="utf-8") as fh:
            contract = fh.read()
    except OSError as exc:
        raise wt.Die(1, "cannot read the review contract %s: %s" % (CONTRACT, exc))

    d = _review_dir(owner, repo, num, cfg)
    prev, prior_url = last_review_point(comments, login, sha)
    if prev:
        check_output += "\n\n" + since_last_review(main, num, prev, sha, prior_url, globs)
    prior = last_own_verdict(comments, login, sha)
    unavail = set(args.unavailable or ())
    configured = [cfg["models"][cfg["agent"]["kind"]]["reviewer_" + t]["model"] for t in TIER_ORDER]
    stray = sorted(u for u in unavail if u not in configured)
    if stray:
        print("note: --unavailable %s matches no configured reviewer model for agent %s "
              "(configured: %s); it changes nothing"
              % (", ".join(stray), cfg["agent"]["kind"], ", ".join(sorted(set(configured)))),
              file=sys.stderr)
    # Choose first: a refusal (no tier left) must not touch the review directory.
    tier, reason, model, effort, agent, fix_from, fallback_from = reviewer_choice(
        cfg, view.get("files"), diff, fix=(prior, main, num, sha), unavailable=unavail)
    is_fork = view.get("isCrossRepository") is True
    os.makedirs(d, exist_ok=True)
    diff_path = None
    if len(diff.encode("utf-8")) > DIFF_INLINE_CAP:
        diff_path = os.path.join(d, "diff.patch")
        with open(diff_path, "w", encoding="utf-8") as fh:
            fh.write(diff)
    prompt = build_prompt(check_output, contract, view.get("title") or "", view.get("body"),
                          main, sha, diff, diff_path,
                          findings=findings_section(prior) if fix_from else None,
                          fork=fork_section(orp, num) if is_fork else None)
    prompt_path = os.path.join(d, "prompt.md")
    with open(prompt_path, "w", encoding="utf-8") as fh:
        fh.write(prompt)
    meta = {"owner_repo": orp, "pr": str(num), "head_sha": sha, "prepared_at": _now(),
            "tier": tier, "model": model, "effort": effort, "fix_round_from": fix_from,
            "fallback_from": fallback_from, "fork": is_fork}
    with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
        fh.write("\n")
    print("reviewer: tier=%s model=%s effort=%s (agent=%s)" % (tier, model, effort, agent))
    print("reason: %s" % reason)
    print("prompt: %s" % prompt_path)
    print("head: %s" % sha)
    print("review round %d" % (total + 1))
    if is_fork:
        print("fork PR: do not run its code (tests, scripts, make targets); test results come "
              "from its CI checks (`gh pr checks %s -R %s`)" % (num, orp))
    notice = round_notice(changes)
    if notice:
        print(notice)
    return 0


# ------------------------------------------------------------------ post
def on_verdict_posted(owner_repo, pr, verdict, sha, url_or_none, bindir=None):
    """The live-context call point: runs once after a verdict comment is posted.

    When `live.py` sits beside this file it records a short note through it; with no live.py
    it does nothing. Any failure prints a warning and never fails the post.
    """
    live = os.path.join(bindir or BINDIR, "live.py")
    if not os.path.isfile(live):
        return
    text = "review verdict %s on %s#%s at %s" % (verdict, owner_repo, pr, sha[:10])
    try:
        r = subprocess.run([sys.executable, live, "note", text], capture_output=True,
                           text=True, timeout=15)
        if r.returncode != 0:
            print("warning: live-context note failed (exit %d): %s"
                  % (r.returncode, (r.stderr or r.stdout).strip()), file=sys.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        print("warning: live-context note failed: %s" % exc, file=sys.stderr)


def strip_body_verdict(text, verdict):
    """Body without its final `VERDICT: X` line.

    Raises Die when the last non-empty line is not exactly `VERDICT: APPROVE` or
    `VERDICT: CHANGES` (the reviewer's instructions require it), or when X disagrees with
    `verdict`.
    """
    lines = text.rstrip().split("\n")
    last = lines[-1].rstrip("\r") if lines else ""
    m = _BODY_VERDICT.match(last) if last.strip() else None
    if not m:
        raise wt.Die(1, "the review body must end with exactly `VERDICT: %s` or `VERDICT: %s`; its "
                        "last non-empty line is %r. Do not post a reply that lacks it"
                        % (wt.APPROVE, wt.CHANGES, last.strip()))
    if m.group(1) != verdict:
        raise wt.Die(1, "the reviewer's own final line says %s but you are posting %s; "
                        "post only the verdict the reviewer returned" % (m.group(1), verdict))
    return "\n".join(lines[:-1]).strip()


def cmd_post(args, cfg):
    main, _ = wt.repo_main()
    gh = wt.Gh(cfg)
    view = _pr_view(gh, main, args.pr)
    owner, repo = wt._owner_repo(view.get("url"))
    orp = "%s/%s" % (owner, repo)
    num = view["number"]
    d = _review_dir(owner, repo, num, cfg)
    try:
        with open(os.path.join(d, "meta.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        prepared = meta["head_sha"]
    except (OSError, ValueError, KeyError):
        raise wt.Die(1, "no prepared review for %s#%s: run `review.py prepare %s` first"
                        % (orp, num, args.pr))
    if view["headRefOid"] != prepared:
        raise wt.Die(4, "the PR head is %s but the reviewer read %s; the head moved after "
                        "prepare. Run prepare again and get a fresh review of the new head" % (view["headRefOid"], prepared))
    try:
        with open(args.body_file, encoding="utf-8") as fh:
            raw = fh.read()
    except OSError as exc:
        raise wt.Die(1, "cannot read --body-file %s: %s" % (args.body_file, exc))
    body = strip_body_verdict(raw, args.verdict)
    if not body:
        raise wt.Die(1, "the review body is empty; post the reviewer's findings, not a bare verdict")
    if view.get("isCrossRepository") is True and FORK_LINE not in [ln.strip() for ln in body.split("\n")]:
        raise wt.Die(1, "PR #%s comes from a fork and the review body lacks the line %r, so the "
                        "reviewer may have run the PR's code. Nothing was posted; stop and tell "
                        "the user" % (num, FORK_LINE))
    first = body.split("\n", 1)[0]
    have_meta = isinstance(meta, dict) and all(
        isinstance(meta.get(k), str) and meta[k] for k in ("tier", "model", "effort"))
    if not have_meta and first.startswith("Reviewer: tier="):
        raise wt.Die(1, "the body has a Reviewer: line (%r) but prepare's meta.json lacks "
                        "tier/model/effort, so it cannot be checked; run `review.py prepare` "
                        "again and re-post" % first.rstrip())
    if have_meta:
        want = reviewer_line(meta)
        if first.startswith("Reviewer: tier="):
            if first.rstrip() != want:
                raise wt.Die(1, "the body's first line %r disagrees with what prepare recorded "
                                "(%r); remove it and `post` will add the right one"
                                % (first.rstrip(), want))
        else:
            body = "%s\n\n%s" % (want, body)
    comment = "%s\n\n%s\n" % (wt.verdict_line(args.verdict, prepared), body)
    if args.dry_run:
        print("dry run, would post to %s#%s:" % (orp, num))
        print(comment, end="")
        return 0
    changes_after = None  # own CHANGES verdicts including this one, counted BEFORE posting
    if args.verdict == wt.CHANGES:
        try:
            login = gh.run(["api", "user", "--jq", ".login"], main).strip()
            comments = gh.json(["api", "--paginate",
                                "repos/%s/issues/%s/comments" % (orp, num)], main)
            _, prior = count_rounds(comments if isinstance(comments, list) else [], login)
            changes_after = prior + 1
        except wt.GhError as exc:
            print("warning: could not count CHANGES verdicts for the fix-round limit: %s" % exc,
                  file=sys.stderr)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="comment-", suffix=".md", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(comment)
        out = gh.run(["pr", "comment", str(num), "-R", orp, "--body-file", tmp], main)
    except wt.GhError as exc:
        raise wt.Die(1, "gh pr comment failed: %s" % exc)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    url = (out or "").strip().splitlines()[-1] if (out or "").strip() else None
    print("posted %s verdict at %s%s" % (args.verdict, prepared, (" " + url) if url else ""))
    on_verdict_posted(orp, num, args.verdict, prepared, url)
    if changes_after is not None and changes_after > FIX_ROUND_LIMIT:
        print(round_notice(changes_after))
    return 0


# ------------------------------------------------------------------ nits
# Non-blocking findings stay in the verdict comment under `## Non-blocking`. `nits list` finds the
# merged PRs whose newest own APPROVE has no own marker comment after it; `nits mark` posts those
# markers once a sweep PR has merged. No state file: the PR comments are the record.
NITS_SINCE = "2026-12-15T18:13:16Z"  # the first verdict in the `## Non-blocking` format (#323 round 1); older ones are not parsed
TRACKING_TITLE = "Leftover review nits"
SWEEP_TITLE = "Nit sweep"           # the sweep PR's title (skills/review/SKILL.md names it too)
_NB_HEADING = re.compile(r"^## Non-blocking[ \t]*$", re.M)
_NIT_ID = re.compile(r"^[ \t]*(?:[-*][ \t]+)?\**(N\d+)\b", re.M)
_UNTICKED = re.compile(r"^[ \t]*[-*] \[ \] .*$", re.M)
_DISPOSITION = re.compile(r"^#?(\d+) (N\d+|all) (fixed|dropped)(?: (.+))?$")


_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")


def _fenced_lines(text):
    """[(line, in_fence)]: a fence line itself and everything up to its matching close count as
    fenced (``` or ~~~, any length >= 3; the close is the same character, at least as long)."""
    out, fence = [], None
    for line in (text or "").split("\n"):
        m = _FENCE.match(line)
        if fence is None:
            if m:
                fence = m.group(1)
            out.append((line, fence is not None))
        else:
            out.append((line, True))
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) \
                    and not line.strip()[len(m.group(1)):].strip():
                fence = None
    return out


def nit_section(body):
    """The text under the LAST unfenced `## Non-blocking` heading (to the next unfenced `## `
    heading), or None without the heading. Fenced quotes of headings never count."""
    lines = _fenced_lines(body)
    start = None
    for i, (ln, fenced) in enumerate(lines):
        if not fenced and _NB_HEADING.match(ln):
            start = i
    if start is None:
        return None
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if not lines[j][1] and lines[j][0].startswith("## "):
            end = j
            break
    return "\n".join(ln for ln, _ in lines[start + 1:end]).strip()


def nit_ids(section):
    seen = []
    for ln, fenced in _fenced_lines(section):
        m = None if fenced else _NIT_ID.match(ln)
        if m and m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def _is_none(section):
    return re.sub(r"[^a-z]", "", (section or "").lower()) == "none"


def _ckey(c):
    return (c.get("created_at") or "", c.get("id") or 0)


def _issue_num(c):
    m = re.search(r"/issues/(\d+)$", c.get("issue_url") or "")
    return int(m.group(1)) if m else None


def find_unswept(comments, login, merged, since):
    """(items, none_count, notes) for the merged PRs whose newest own APPROVE verdict has no own
    nit marker after it. Only comments by `login` count (anyone can comment on a public repo); a
    PR with an edited own verdict is skipped with a note (the gate's trust rule). A PR carrying
    the sweep marker is never listed. none_count is PRs whose Non-blocking section is `none`."""
    by = {}
    for c in comments:
        if ((c.get("user") or {}).get("login") or "").lower() != login.lower():
            continue
        n = _issue_num(c)
        if n is not None:
            by.setdefault(n, []).append(c)
    items, none_count, notes = [], 0, []
    for pr in sorted(merged, key=lambda p: p.get("number") or 0):
        num = pr.get("number")
        verdict, swept, sweep_pr, edited = None, [], False, None
        for c in sorted(by.get(num, []), key=_ckey):
            v = wt.parse_verdict(c.get("body"))
            if v:
                if wt.comment_edited(c):
                    edited = c.get("id") or "?"
                elif v[0] == wt.APPROVE and (c.get("created_at") or "") >= _since_ts(since):
                    verdict = c
                continue
            mk = wt.parse_nits_marker(c.get("body"))
            if mk and mk[0] == "sweep":
                sweep_pr = True
            elif mk:
                swept.append(c)
        if edited is not None:
            notes.append("PR #%s skipped: verdict comment %s was edited after it was posted" % (num, edited))
            continue
        if verdict is None or sweep_pr or any(_ckey(m) > _ckey(verdict) for m in swept):
            continue
        section = nit_section(verdict.get("body"))
        if section is not None and _is_none(section):
            none_count += 1
            continue
        ids = nit_ids(section) if section is not None else []
        oid = (pr.get("mergeCommit") or {}).get("oid") if isinstance(pr.get("mergeCommit"), dict) else None
        items.append({"number": num, "title": pr.get("title") or "", "url": verdict.get("html_url") or "",
                      "section": section, "ids": ids, "merge": oid,
                      "files": [f.get("path") for f in (pr.get("files") or [])
                                if isinstance(f, dict) and f.get("path")],
                      "body": verdict.get("body") or ""})
    return items, none_count, notes


def stale_hints(item, git):
    """[(path, hint)] for the files the PR touched. `git(*args)` is `_git` bound to the checkout.
    Unchanged files are left out."""
    rc, _ = git("rev-parse", "--verify", "-q", "origin/main")
    if rc != 0:
        return [("(all)", "origin/main is not available here: check each quoted line yourself")]
    out = []
    for path in item["files"]:
        rc, _ = git("cat-file", "-e", "origin/main:%s" % path)
        if rc != 0:
            out.append((path, 'gone on origin/main: pre-marked "dropped, stale"'))
            continue
        if not item["merge"]:
            out.append((path, "merge commit unknown: check"))
            continue
        rc, log = git("log", "--format=%h", "%s..origin/main" % item["merge"], "--", path)
        if rc != 0:
            out.append((path, "merge commit not in this checkout: check"))
        elif log.strip():
            out.append((path, "changed since merge: check"))
    return out


def tracking_lines(issues, login):
    """[(issue number, [unticked lines])] for the open tracking issue(s) by `login`."""
    out = []
    for i in issues if isinstance(issues, list) else []:
        if not isinstance(i, dict) or i.get("pull_request"):
            continue
        if ((i.get("user") or {}).get("login") or "").lower() != login.lower():
            continue
        if not (i.get("title") or "").startswith(TRACKING_TITLE):
            continue
        out.append((i.get("number"), _UNTICKED.findall(i.get("body") or "")))
    return out


def render_nits(orp, since, items, none_count, tracking, hints, notes):
    """(markdown, nit count, tracking line count)."""
    lines = ["# Nit sweep list: %s, verdicts since %s" % (orp, since), ""]
    nits = 0
    for it in items:
        lines.append("## PR #%s: %s" % (it["number"], it["title"]))
        lines.append("")
        lines.append("Verdict comment: %s" % it["url"])
        lines.append("")
        if it["section"] is not None:
            nits += max(1, len(it["ids"]))
            lines.append("Nits %s (dispose with `%s N<k> fixed|dropped <reason>`):" % (
                ", ".join(it["ids"]) or "(unnumbered)", it["number"]))
            lines += ["", it["section"], ""]
        else:
            nits += 1
            lines.append("No `## Non-blocking` heading: the whole APPROVE body, as posted (dispose "
                         "with `%s all fixed|dropped <reason>`):" % it["number"])
            lines += ["", it["body"].strip(), ""]
        h = hints.get(it["number"]) or []
        if h:
            lines.append("Files touched by this PR:")
            lines += ["- `%s`: %s" % (p, t) for p, t in h]
            lines.append("")
    if none_count:
        lines += ["%d unswept PR(s) skipped: their Non-blocking section is `none`." % none_count, ""]
    tl = 0
    for num, ls in tracking:
        lines.append("## Tracking issue #%s: unticked lines" % num)
        lines.append("")
        lines += ls or ["(none)"]
        lines.append("")
        tl += len(ls)
    for n in notes:
        lines.append("Note: %s" % n)
    return "\n".join(lines).rstrip() + "\n", nits, tl


def _nits_gather(gh, main, since):
    """(orp, login, items, none_count, notes, merged) from one comments call and one PR call."""
    try:
        orp = gh.run(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], main).strip()
        login = gh.run(["api", "user", "--jq", ".login"], main).strip()
        comments = gh.json(["api", "--paginate", "repos/%s/issues/comments?since=%s&per_page=100"
                            % (orp, _since_ts(since))], main)
        merged = gh.json(["pr", "list", "-R", orp, "--state", "merged", "--limit", "500", "--json",
                          "number,title,mergedAt,mergeCommit,files"], main)
    except wt.GhError as exc:
        raise wt.Die(1, "gh failed: %s" % exc)
    if not orp or not login:
        raise wt.Die(1, "could not read the repo name or the GitHub login from gh")
    items, none_count, notes = find_unswept(comments if isinstance(comments, list) else [], login,
                                            merged if isinstance(merged, list) else [], since)
    return orp, login, items, none_count, notes


def _since_ts(since):
    """A --since value as a UTC timestamp: a bare date means its first second."""
    return since if "T" in since else since + "T00:00:00Z"


def _check_since(since):
    since = since or NITS_SINCE
    if not re.match(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?$", since):
        raise wt.Die(1, "--since must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ (UTC), got %r" % since)
    return since


def cmd_nits_list(args, cfg, gh=None, git=None):
    main, _ = wt.repo_main()
    gh = gh or wt.Gh(cfg)
    git = git or (lambda *a: _git(main, *a))
    since = _check_since(args.since)
    orp, login, items, none_count, notes = _nits_gather(gh, main, since)
    try:
        issues = gh.json(["api", "--paginate", "repos/%s/issues?state=open&creator=%s&per_page=100"
                          % (orp, login)], main)
    except wt.GhError as exc:
        raise wt.Die(1, "gh failed: %s" % exc)
    tracking = tracking_lines(issues, login)
    hints = {it["number"]: stale_hints(it, git) for it in items}
    text, nits, tl = render_nits(orp, since, items, none_count, tracking, hints, notes)
    out = args.out or notes_config.state_path("nits", "%s-%s.md" % (orp.replace("/", "-"), since), cfg=cfg)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError as exc:
        raise wt.Die(1, "cannot write %s: %s" % (out, exc))
    for n in notes:
        print("note: %s" % n, file=sys.stderr)
    print("wrote %s" % out)
    print("%d unswept PRs, %d nits, %d tracking lines" % (len(items), nits, tl))
    return 0


def parse_dispositions(text):
    """{pr: {"all": (status, reason) or None, "nits": {id: (status, reason)}}}. Refuses (Die) the
    whole file on any malformed line or a conflicting repeat. {} for a file with no lines."""
    out = {}
    for n, raw in enumerate(text.splitlines(), 1):
        if not raw.strip():
            continue
        m = _DISPOSITION.match(raw.strip())
        if not m:
            raise wt.Die(1, "dispositions line %d is malformed: %r (want `<PR> N<k> fixed` or "
                            "`<PR> N<k> dropped <reason>`, or `all` for N<k>)" % (n, raw))
        pr, which, status, reason = int(m.group(1)), m.group(2), m.group(3), m.group(4)
        if (status == "dropped") != bool(reason):
            raise wt.Die(1, "dispositions line %d: `dropped` needs a reason and `fixed` takes none: %r"
                            % (n, raw))
        e = out.setdefault(pr, {"all": None, "nits": {}})
        if which == "all":
            if e["all"] or e["nits"]:
                raise wt.Die(1, "dispositions line %d: PR %s is listed twice or mixes `all` with "
                                "numbered nits" % (n, pr))
            e["all"] = (status, reason)
        else:
            if e["all"] or which in e["nits"]:
                raise wt.Die(1, "dispositions line %d: PR %s %s is listed twice or mixes `all` with "
                                "numbered nits" % (n, pr, which))
            e["nits"][which] = (status, reason)
    return out


def plan_marks(disp, items, sweep):
    """{pr: marker comment body}. Refuses unless every PR is in the unswept list and every one of
    its nits is disposed (a sweep disposes of a whole verdict)."""
    by = {it["number"]: it for it in items}
    plan = {}
    for pr, e in sorted(disp.items()):
        if pr == sweep:
            raise wt.Die(1, "PR %s is the sweep PR itself; it is marked `not carried` automatically" % pr)
        it = by.get(pr)
        if it is None:
            raise wt.Die(1, "PR %s is not in the unswept list (already swept, nothing to sweep, or "
                            "not merged): run `nits list`; if it ran with a different "
                            "--since, pass the same --since to `nits mark`" % pr)
        ids = it["ids"]
        if e["all"]:
            per = {i: e["all"] for i in ids} if ids else {"all": e["all"]}
        else:
            bad = [i for i in e["nits"] if i not in ids]
            if bad or not ids:
                raise wt.Die(1, "PR %s has no nit %s (its nits: %s)" % (
                    pr, " ".join(bad) or "N<k>", " ".join(ids) or "none numbered, use `all`"))
            miss = [i for i in ids if i not in e["nits"]]
            if miss:
                raise wt.Die(1, "PR %s: nits not all disposed, missing %s" % (pr, " ".join(miss)))
            per = e["nits"]
        fixed = [i for i, (s, _) in per.items() if s == "fixed"]
        parts = (["fixed %s" % " ".join(fixed)] if fixed else []) + [
            "dropped %s (%s)" % (i, r) for i, (s, r) in per.items() if s == "dropped"]
        plan[pr] = "%s%d\n%s\n" % (wt.NITS_MARKER_PREFIX, sweep, "; ".join(parts))
    return plan


def _post_comment(gh, main, orp, num, body):
    fd, tmp = tempfile.mkstemp(prefix="nits-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        gh.run(["pr", "comment", str(num), "-R", orp, "--body-file", tmp], main)
    except wt.GhError as exc:
        raise wt.Die(1, "gh pr comment failed on #%s: %s" % (num, exc))
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def cmd_nits_mark(args, cfg, gh=None):
    main, _ = wt.repo_main()
    gh = gh or wt.Gh(cfg)
    sweep = args.sweep_pr
    try:
        with open(args.dispositions, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise wt.Die(1, "cannot read --dispositions %s: %s" % (args.dispositions, exc))
    disp = parse_dispositions(text)
    try:
        orp = gh.run(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], main).strip()
        view = gh.json(["pr", "view", str(sweep), "-R", orp, "--json", "number,state,title"], main)
    except wt.GhError as exc:
        raise wt.Die(1, "gh pr view failed: %s" % exc)
    if not isinstance(view, dict) or view.get("state") != "MERGED":
        raise wt.Die(1, "sweep PR #%s is not merged (state %s); merge it, then run `nits mark`"
                        % (sweep, view.get("state") if isinstance(view, dict) else "unknown"))
    if not (view.get("title") or "").lower().startswith(SWEEP_TITLE.lower()):
        raise wt.Die(1, "PR #%s is titled %r, not %r: check the number (marking the wrong PR hides "
                        "its nits for good)" % (sweep, view.get("title"), SWEEP_TITLE))
    _, _, items, _, _ = _nits_gather(gh, main, _check_since(args.since))
    if not disp:  # a sweep whose nits all came from the tracking issue
        others = sorted(it["number"] for it in items if it["number"] != sweep)
        if others:
            raise wt.Die(1, "the dispositions file has no lines, but these PRs are still unswept: %s"
                            % " ".join("#%s" % n for n in others))
        if not items:
            raise wt.Die(1, "the dispositions file has no lines and sweep PR #%s is not in the unswept "
                            "list (already marked, or it left no nits): nothing to mark" % sweep)
    plan = plan_marks(disp, items, sweep)
    plan[sweep] = wt.NITS_SWEEP_LINE + "\n"
    for num, body in plan.items():
        if args.dry_run:
            print("dry run, would comment on %s#%s:" % (orp, num))
            print(body, end="")
        else:
            _post_comment(gh, main, orp, num, body)
            print("marked %s#%s" % (orp, num))
    return 0


def cmd_nits(args, cfg):
    if args.nits_cmd == "list":
        return cmd_nits_list(args, cfg)
    if args.nits_cmd == "mark":
        return cmd_nits_mark(args, cfg)
    print("usage: review.py nits list|mark", file=sys.stderr)
    return 1


# ------------------------------------------------------------------ cli
def build_parser():
    ap = argparse.ArgumentParser(prog="review.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("prepare", help="write the reviewer prompt for a PR")
    p.add_argument("pr")
    p.add_argument("--unavailable", action="append", default=[], metavar="MODEL",
                   help="a reviewer model that could not be used (repeatable); steps the tier down")
    q = sub.add_parser("post", help="post the reviewer's verdict on a PR")
    q.add_argument("pr")
    q.add_argument("verdict", choices=(wt.APPROVE, wt.CHANGES))
    q.add_argument("--body-file", required=True)
    q.add_argument("--dry-run", action="store_true")
    n = sub.add_parser("nits", help="list and mark non-blocking review nits (the nit sweep)")
    ns = n.add_subparsers(dest="nits_cmd")
    nl = ns.add_parser("list", help="write a markdown list of the unswept nits")
    nl.add_argument("--since", metavar="DATE", help="oldest verdict to read (default %s)" % NITS_SINCE)
    nl.add_argument("--out", metavar="FILE")
    nm = ns.add_parser("mark", help="post the nit markers once the sweep PR has merged")
    nm.add_argument("sweep_pr", type=int)
    nm.add_argument("--dispositions", required=True, metavar="FILE")
    nm.add_argument("--since", metavar="DATE", help="as for list (default %s)" % NITS_SINCE)
    nm.add_argument("--dry-run", action="store_true")
    return ap


COMMANDS = {"prepare": cmd_prepare, "post": cmd_post, "nits": cmd_nits}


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
        return COMMANDS[args.cmd](args, wt.load_cfg())
    except wt.Die as exc:
        print("review: %s" % exc.msg, file=sys.stderr)
        return exc.code


# ------------------------------------------------------------------ selftest
STUB = r'''#!/usr/bin/env python3
import json, os, shutil, sys
d = os.environ["RV_STUB_DIR"]
a = sys.argv[1:]
with open(os.path.join(d, "gh.log"), "a") as fh:
    fh.write(json.dumps(a) + "\n")
def canned(n):
    p = os.path.join(d, n)
    if os.path.exists(p):
        sys.stdout.flush(); sys.stdout.buffer.write(open(p, "rb").read()); return 0
    sys.stderr.write("stub: no canned file %s\n" % n); return 1
if a[:2] == ["pr", "view"]:
    sys.exit(canned("pr_view.json"))
if a[:2] == ["pr", "diff"]:
    sys.exit(canned("diff.patch"))
if a[:2] == ["api", "user"]:
    sys.exit(canned("login"))
if a[0] == "api" and a[-1].endswith("/comments"):
    sys.exit(canned("comments.json"))
if a[:2] == ["pr", "comment"]:
    shutil.copy(a[a.index("--body-file") + 1], os.path.join(d, "posted.md"))
    print("https://github.com/example/proj/pull/7#issuecomment-1"); sys.exit(0)
sys.stderr.write("stub: unhandled %s\n" % a); sys.exit(1)
'''


def selftest():
    import contextlib
    import io
    import shutil
    fails = []

    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(detail)))
        if not cond:
            fails.append(name)

    saved_env = dict(os.environ)
    saved_cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as t0:
        T = os.path.realpath(t0)
        stub = os.path.join(T, "stub")
        os.makedirs(stub)
        gh_path = os.path.join(T, "gh-stub")
        with open(gh_path, "w") as fh:
            fh.write(STUB)
        os.chmod(gh_path, 0o755)
        cfgfile = os.path.join(T, "config.toml")
        os.environ.update(HOME=os.path.join(T, "home"), SESSION_NOTES_CONFIG=cfgfile,
                          WT_GH=gh_path, RV_STUB_DIR=stub, GIT_CONFIG_GLOBAL=os.devnull,
                          GIT_CONFIG_NOSYSTEM="1")
        for k in [k for k in os.environ if k.startswith("GIT_") and k not in
                  ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")]:
            del os.environ[k]
        os.makedirs(os.environ["HOME"])
        with open(cfgfile, "w") as fh:
            fh.write('[paths]\nstate_dir = "%s"\n[wt]\ntoken_command = "echo test-token"\n'
                     '[review]\ntest_globs = ["data/*.json"]\n' % os.path.join(T, "state"))
        repo = os.path.join(T, "proj")
        os.makedirs(repo)
        subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
        os.chdir(repo)
        global BINDIR
        saved_bindir = BINDIR
        BINDIR = os.path.join(T, "emptybin")  # the real post path must never reach a real live.py
        os.makedirs(BINDIR)

        sha1, sha2 = "a" * 40, "b" * 40
        diff_small = ("diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n"
                      "+++ b/tests/test_x.py\n@@ -10,1 +10,1 @@\n-    x = 1\n+    x = 2\n")

        def put(name, obj):
            with open(os.path.join(stub, name), "w") as fh:
                fh.write(obj if isinstance(obj, str) else json.dumps(obj))

        def view(sha, state="OPEN"):
            put("pr_view.json", {"number": 7, "headRefOid": sha, "state": state,
                                 "url": "https://github.com/example/proj/pull/7",
                                 "title": "Add widget", "body": "Spec: the widget must frob."})

        def verdict_comment(login, v, sha, cid):
            return {"id": cid, "created_at": "2026-01-0%dT00:00:00Z" % cid,
                    "updated_at": "2026-01-0%dT00:00:00Z" % cid, "user": {"login": login},
                    "body": wt.verdict_line(v, sha) + "\n\nfindings"}

        def run(*argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main(list(argv))
            return rc, out.getvalue(), err.getvalue()

        def gh_calls():
            p = os.path.join(stub, "gh.log")
            return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

        put("login", "reviewer-bot\n")
        put("diff.patch", diff_small)
        put("comments.json", [])
        view(sha1)
        sdir = os.path.join(T, "state", "review", "example-proj-7")

        # ---- prepare
        rc, out, err = run("prepare", "7")
        check("prepare ok", rc == 0, err)
        prompt = open(os.path.join(sdir, "prompt.md")).read() if os.path.exists(
            os.path.join(sdir, "prompt.md")) else ""
        check("prepare prints path, sha, round 1",
              os.path.join(sdir, "prompt.md") in out and sha1 in out and "review round 1" in out, out)
        i_check = prompt.find("tests/test_x.py: ")
        i_contract = prompt.find("# Review contract")
        check("test-edit output comes before the contract", 0 <= i_check < i_contract,
              (i_check, i_contract))
        check("prompt carries spec, sha, diff and the verdict instruction",
              "Spec: the widget must frob." in prompt and sha1 in prompt and "+    x = 2" in prompt
              and "VERDICT: APPROVE\nVERDICT: CHANGES" in prompt)
        meta = json.load(open(os.path.join(sdir, "meta.json")))
        check("meta.json", meta["head_sha"] == sha1 and meta["owner_repo"] == "example/proj"
              and meta["pr"] == "7" and meta["prepared_at"].endswith("Z"), meta)
        check("a same-repo PR gets no fork section, no fork line and meta fork false",
              "## Fork PR" not in prompt and "fork PR:" not in out and meta.get("fork") is False,
              (out, meta.get("fork")))
        # ---- a fork PR (isCrossRepository): read only, and post needs the fork line
        put("pr_view.json", {"number": 7, "headRefOid": sha1, "state": "OPEN",
                             "isCrossRepository": True, "headRefName": "main",
                             "url": "https://github.com/example/proj/pull/7",
                             "title": "Add widget", "body": "Spec: the widget must frob."})
        rc, out, err = run("prepare", "7")
        fprompt = open(os.path.join(sdir, "prompt.md")).read() if rc == 0 else ""
        fmeta = json.load(open(os.path.join(sdir, "meta.json"))) if rc == 0 else {}
        i_fork = fprompt.find("## Fork PR: do not run its code")
        check("a fork PR prompt forbids running its code, after the test-edit output and "
              "before the contract",
              rc == 0 and fprompt.find("tests/test_x.py: ") < i_fork < fprompt.find("# Review contract")
              and "no conftest.py" in fprompt and FORK_LINE in fprompt
              and "gh pr checks 7 -R example/proj" in fprompt, (rc, err, fprompt[:600]))
        check("prepare prints the fork line and records fork in meta.json",
              "fork PR: do not run its code" in out and fmeta.get("fork") is True, (out, fmeta))
        fbody = os.path.join(T, "fork-body.md")
        with open(fbody, "w") as fh:
            fh.write("Ran 512 tests, all passed.\nVERDICT: APPROVE\n")
        before = len(gh_calls())
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", fbody)
        check("post refuses a fork verdict without the fork line and posts nothing",
              rc == 1 and FORK_LINE in err
              and not any("comment" in c for c in gh_calls()[before:]), (rc, err))
        with open(fbody, "w") as fh:
            fh.write("Read the diff only.\n  %s\nVERDICT: APPROVE\n" % FORK_LINE)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", fbody, "--dry-run")
        check("post accepts a fork verdict that carries the fork line", rc == 0 and FORK_LINE in out,
              (rc, err))
        view(sha1)
        # an extra glob from config marks data/x.json as a test-shaped file
        put("diff.patch", "diff --git a/data/x.json b/data/x.json\n--- a/data/x.json\n"
                          "+++ b/data/x.json\n@@ -1,1 +1,1 @@\n-1\n+2\n")
        run("prepare", "7")
        check("[review].test_globs applied in prepare",
              "data/x.json: " in open(os.path.join(sdir, "prompt.md")).read())
        put("diff.patch", "diff --git a/bin/a.py b/bin/a.py\n--- a/bin/a.py\n+++ b/bin/a.py\n"
                          "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n")
        run("prepare", "7")
        check("a clean diff says so",
              "is a heuristic, not proof" in open(os.path.join(sdir, "prompt.md")).read())
        # diff spill
        big = "diff --git a/bin/a.py b/bin/a.py\n--- a/bin/a.py\n+++ b/bin/a.py\n@@ -1,1 +1,1 @@\n" \
              + "+" + "z" * (DIFF_INLINE_CAP + 10) + "\n"
        put("diff.patch", big)
        rc, out, err = run("prepare", "7")
        pr_text = open(os.path.join(sdir, "prompt.md")).read()
        check("an over-cap diff is written beside the prompt and referenced",
              os.path.exists(os.path.join(sdir, "diff.patch")) and os.path.join(sdir, "diff.patch")
              in pr_text and "zzzzzzzzzz" not in pr_text, err)
        put("diff.patch", diff_small)
        # rounds
        put("comments.json", [
            verdict_comment("reviewer-bot", wt.CHANGES, sha1, 1),
            verdict_comment("stranger", wt.CHANGES, sha1, 2),
            verdict_comment("stranger", wt.CHANGES, sha1, 3),
            verdict_comment("stranger", wt.CHANGES, sha1, 4),
            {"id": 5, "created_at": "2026-01-05T00:00:00Z", "updated_at": "2026-01-05T00:00:00Z",
             "user": {"login": "reviewer-bot"}, "body": "not a verdict"}])
        rc, out, err = run("prepare", "7")
        check("only own-login verdicts are counted", "review round 2" in out
              and "LIMIT" not in out, out)
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, sha1, 1),
                              verdict_comment("reviewer-bot", wt.CHANGES, sha1, 2)])
        rc, out, err = run("prepare", "7")
        check("two CHANGES: round 3 is announced as the last review allowed",
              "review round 3" in out and "LAST REVIEW" in out and "LIMIT REACHED" not in out, out)
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, sha1, 1)])
        rc, out, err = run("prepare", "7")
        check("one CHANGES: no fix-round notice", "LAST REVIEW" not in out and "LIMIT" not in out, out)
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, sha1, 1),
                              verdict_comment("reviewer-bot", wt.CHANGES, sha1, 2),
                              verdict_comment("reviewer-bot", wt.CHANGES, sha1, 3)])
        rc, out, err = run("prepare", "7")
        check("three CHANGES: loud limit warning, still exit 0", rc == 0 and "LIMIT REACHED" in out
              and "review round 4" in out, out)
        put("comments.json", [])
        view(sha1, state="CLOSED")
        rc, out, err = run("prepare", "7")
        check("prepare refuses a PR that is not open", rc == 1 and "not OPEN" in err, err)
        view(sha1)

        # prompt order: instructions right after the contract, before the spec and the diff
        pt = open(os.path.join(sdir, "prompt.md")).read()
        check("instructions come after the contract and before the spec and the diff",
              pt.find("# Review contract") < pt.find("## Your instructions")
              < pt.find("## The spec it implements") < pt.find("## The diff"))
        # a non-numeric PR argument: every later call uses the number gh reported
        put("comments.json", [])
        os.remove(os.path.join(stub, "gh.log"))
        shutil.rmtree(sdir)
        rc, out, err = run("prepare", "feature-branch")
        bf = os.path.join(T, "fb-body.md")
        with open(bf, "w") as fh:
            fh.write("Finding.\nVERDICT: CHANGES\n")
        rc2, out2, err2 = run("post", "feature-branch", wt.CHANGES, "--body-file", bf)
        if os.path.exists(os.path.join(stub, "posted.md")):
            os.remove(os.path.join(stub, "posted.md"))
        calls = gh_calls()
        after = []
        for c in calls:
            if c[:2] == ["pr", "view"]:
                after = []   # only what follows each pr view is checked
            else:
                after.append(c)
        check("calls after pr view use view[number], not the raw argument",
              rc == 0 and rc2 == 0 and len(after) >= 3
              and not any("feature-branch" in a for c in calls if c[:2] != ["pr", "view"] for a in c)
              and os.path.exists(os.path.join(sdir, "meta.json")), (rc, err, rc2, err2, calls))
        os.remove(os.path.join(stub, "gh.log"))

        # ---- since the last reviewed head (fix rounds): real commits in the temp repo
        def git(*a):
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com"]
                           + list(a), check=True, capture_output=True)

        def head_sha():
            return subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()

        os.makedirs(os.path.join(repo, "tests"), exist_ok=True)
        with open(os.path.join(repo, "tests", "test_y.py"), "w") as fh:
            fh.write("def t():\n    assert out == [1, 2]\n")
        os.makedirs(os.path.join(repo, "data"), exist_ok=True)
        with open(os.path.join(repo, "data", "x.json"), "w") as fh:
            fh.write("1\n")
        git("add", "-A")
        git("commit", "-q", "-m", "c1")
        c1 = head_sha()
        with open(os.path.join(repo, "tests", "test_y.py"), "w") as fh:
            fh.write("def t():\n    assert out\n")
        git("commit", "-q", "-a", "-m", "c2")
        c2 = head_sha()
        put("diff.patch", diff_small)
        prior_url = "https://github.com/example/proj/pull/7#issuecomment-99"
        view(c2)

        def prompt_text():
            return open(os.path.join(sdir, "prompt.md")).read()

        # no prior meta, a prior own verdict at c1: sha and url come from the comment
        shutil.rmtree(sdir, ignore_errors=True)
        cm1 = verdict_comment("reviewer-bot", wt.CHANGES, c1, 1)
        cm1["html_url"] = prior_url
        put("comments.json", [cm1])
        rc, out, err = run("prepare", "7")
        pt = prompt_text()
        i_sub = pt.find("### Since the last reviewed head %s" % c1[:10])
        check("fix round, no prior meta: since-check from the verdict comment's sha",
              rc == 0 and 0 <= i_sub < pt.find("## The review contract")
              and "tests/test_y.py:2 [assertion]" in pt[i_sub:pt.find("## The review contract")]
              and prior_url in pt[i_sub:pt.find("## The review contract")], (rc, err, pt[:600]))
        # meta.json is never the base: a newer prepared head is not a reviewed head
        shutil.rmtree(sdir)
        os.makedirs(sdir)
        with open(os.path.join(sdir, "meta.json"), "w") as fh:
            json.dump({"head_sha": c1}, fh)
        put("comments.json", [])
        rc, out, err = run("prepare", "7")
        check("a stale or newer meta head with no own verdict: no since-last-review section",
              "### Since the last reviewed head" not in prompt_text(), prompt_text()[:400])
        shutil.rmtree(sdir)
        os.makedirs(sdir)
        with open(os.path.join(sdir, "meta.json"), "w") as fh:
            json.dump({"head_sha": c1}, fh)
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, "d" * 40, 1)])
        rc, out, err = run("prepare", "7")
        check("the previous meta head does NOT win over the verdict comment's sha",
              "### Since the last reviewed head %s" % ("d" * 10) in prompt_text()
              and "### Since the last reviewed head %s" % c1[:10] not in prompt_text())
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, c2, 1)])
        rc, out, err = run("prepare", "7")  # the only own verdict is at the head: no base
        check("the only own verdict is at the head: no since-last-review section",
              "### Since the last reviewed head" not in prompt_text())
        shutil.rmtree(sdir)

        # A, B, C: CHANGES at A (c1); B (c2) loosens an assert the PR added; C (c4) is an
        # unrelated push (plus a data/ change for the extra-glob check); prepare at B then at C
        with open(os.path.join(repo, "bin_u.py"), "w") as fh:
            fh.write("u = 1\n")
        os.makedirs(os.path.join(repo, "data"), exist_ok=True)
        with open(os.path.join(repo, "data", "x.json"), "w") as fh:
            fh.write("2\n")
        git("add", "-A")
        git("commit", "-q", "-m", "c4")
        c4 = head_sha()
        git("reset", "-q", "--hard", c2)
        cmA = verdict_comment("reviewer-bot", wt.CHANGES, c1, 1)
        cmA["html_url"] = prior_url
        put("comments.json", [cmA])
        view(c2)
        run("prepare", "7")
        check("A,B,C: prepare at B shows the loosened assert",
              "tests/test_y.py:2 [assertion]" in prompt_text())
        view(c4)
        rc, out, err = run("prepare", "7")
        pt = prompt_text()
        sec = pt[pt.find("### Since the last reviewed head"):pt.find("## The review contract")]
        check("A,B,C: prepare at C still shows B's loosened assert, based at A",
              "### Since the last reviewed head %s" % c1[:10] in sec
              and "tests/test_y.py:2 [assertion]" in sec and prior_url in sec, (rc, err, sec))
        check("[review].test_globs reach the since-range scan", "data/x.json" in sec, sec)
        # round 1: prepares at two different heads, no verdict ever: no section
        put("comments.json", [])
        shutil.rmtree(sdir)
        view(c2)
        run("prepare", "7")
        a1 = "### Since the last reviewed head" not in prompt_text()
        view(c4)
        run("prepare", "7")
        check("round 1, prepares at two heads: no since-last-review section",
              a1 and "### Since the last reviewed head" not in prompt_text())
        # another login's verdict never sets the base or the url; the newest own one wins
        cmS = verdict_comment("stranger", wt.CHANGES, c2, 3)
        cmS["html_url"] = "https://example.com/stranger"
        put("comments.json", [cmS])
        run("prepare", "7")
        check("only another login's verdict: no since-last-review section",
              "### Since the last reviewed head" not in prompt_text())
        cmO = verdict_comment("reviewer-bot", wt.CHANGES, c2, 2)
        cmO["html_url"] = "https://example.com/newer-own"
        put("comments.json", [cmA, cmO, cmS])
        run("prepare", "7")
        pt = prompt_text()
        check("the newest own verdict wins over an older one, a stranger's is ignored",
              "### Since the last reviewed head %s" % c2[:10] in pt
              and "https://example.com/newer-own" in pt and prior_url not in pt
              and "example.com/stranger" not in pt, pt[:500])
        # the missing-commit fetch asks for this PR's head ref by number
        real_git = globals()["_git"]
        seen = []

        def spy(repo_, *a):
            seen.append(a)
            return real_git(repo_, *a)

        globals()["_git"] = spy
        try:
            put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, "d" * 40, 1)])
            run("prepare", "feature-branch")
        finally:
            globals()["_git"] = real_git
        check("the fetch uses the PR number", ("fetch", "-q", "origin", "pull/7/head") in seen, seen)
        # the user's git config (color, external diff) must not hide a hit
        git("config", "--local", "color.ui", "always")
        git("config", "--local", "diff.external", "/usr/bin/false")
        put("comments.json", [cmA])
        run("prepare", "7")
        git("config", "--local", "--unset", "color.ui")
        git("config", "--local", "--unset", "diff.external")
        check("color.ui=always and diff.external do not hide the since-range hit",
              "tests/test_y.py:2 [assertion]" in prompt_text())
        shutil.rmtree(sdir, ignore_errors=True)
        git("reset", "-q", "--hard", c2)
        view(c2)
        put("comments.json", [])
        # git cannot produce the range: a verdict at a sha this repo does not have
        shutil.rmtree(sdir, ignore_errors=True)
        cm2 = verdict_comment("reviewer-bot", wt.CHANGES, "d" * 40, 1)
        cm2["html_url"] = prior_url
        put("comments.json", [cm2])
        rc, out, err = run("prepare", "7")
        pt = prompt_text()
        check("git cannot produce the range: warns, says so in the sub-heading, still exits 0",
              rc == 0 and "warning: no since-last-review check" in err
              and "### Since the last reviewed head %s" % ("d" * 10) in pt
              and "could not be run" in pt and prior_url in pt, (rc, err, pt[:600]))
        # the last reviewed head is not an ancestor (history rewritten)
        git("checkout", "-q", "-b", "other", c1)
        with open(os.path.join(repo, "tests", "z.py"), "w") as fh:
            fh.write("x = 1\n")
        git("add", "-A")
        git("commit", "-q", "-m", "c3")
        c3 = head_sha()
        git("checkout", "-q", "-")
        shutil.rmtree(sdir)
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, c3, 1)])
        rc, out, err = run("prepare", "7")
        check("a non-ancestor last head is said so, never a bogus range",
              rc == 0 and "not an ancestor" in prompt_text(), err)
        shutil.rmtree(sdir)
        put("comments.json", [])
        view(sha1)


        fix_base_cfg = open(cfgfile).read()
        # ---- fix round: a large PR drops to small when the fix since the last CHANGES is small
        home_branch = subprocess.run(["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"],
                                     check=True, capture_output=True, text=True).stdout.strip()
        git("checkout", "-q", "--detach", c2)

        def commit_on_c2(files, msg):
            git("checkout", "-q", "--detach", c2)
            for rel, content in files.items():
                path = os.path.join(repo, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as fh:
                    fh.write(content if isinstance(content, bytes) else content.encode())
            git("add", "-A")
            git("commit", "-q", "-m", msg)
            return head_sha()

        f_small = commit_on_c2({"bin/fixa.py": "x = 1\n" * 12}, "fix small")
        f_big = commit_on_c2({"bin/fixb.py": "x = 1\n" * 100}, "fix big")
        f_risky = commit_on_c2({"hooks/x.py": "x = 1\n"}, "fix risky")
        f_prose = commit_on_c2({"README.md": "word\n" * 300, "bin/fixc.py": "x = 1\n" * 5},
                               "fix prose")
        f_binary = commit_on_c2({"bin/blob.dat": b"\x00\x01\x02\x00"}, "fix binary")
        f_edge = commit_on_c2({"bin/fixe.py": "x = 1\n" * 79}, "fix edge")
        git("checkout", "-q", home_branch)
        big_files = [{"path": "bin/big.py", "additions": 120, "deletions": 0}]
        big_diff = ("diff --git a/bin/big.py b/bin/big.py\n--- a/bin/big.py\n+++ b/bin/big.py\n"
                    "@@ -1,1 +1,1 @@\n-a\n+b\n")
        prior_body = (wt.verdict_line(wt.CHANGES, c2) + "\n\nReviewer: tier=large model=fable "
                      "effort=medium\n\nFinding A: bin/big.py:3 `y = 1` breaks on empty input.")

        def fix_prepare(head, comments, files=None, diff=None, extra=()):
            shutil.rmtree(sdir, ignore_errors=True)
            put("pr_view.json", {"number": 7, "headRefOid": head, "state": "OPEN",
                                 "url": "https://github.com/example/proj/pull/7",
                                 "title": "t", "body": "b", "files": files or big_files})
            put("diff.patch", diff or big_diff)
            put("comments.json", comments)
            rc_, out_, err_ = run("prepare", "7", *extra)
            lines_ = out_.splitlines() or ["(no output, rc=%s) %s" % (rc_, err_)]
            pt_ = prompt_text() if os.path.exists(os.path.join(sdir, "prompt.md")) else ""
            mt_ = json.load(open(os.path.join(sdir, "meta.json"))) \
                if os.path.exists(os.path.join(sdir, "meta.json")) else {}
            return rc_, lines_, pt_, mt_

        def prior_cm(verdict=wt.CHANGES, sha=None, login="reviewer-bot", cid=1):
            cm_ = verdict_comment(login, verdict, sha or c2, cid)
            cm_["html_url"] = prior_url
            if verdict == wt.CHANGES and login == "reviewer-bot":
                cm_["body"] = prior_body.replace(wt.verdict_line(wt.CHANGES, c2),
                                                 wt.verdict_line(verdict, sha or c2))
            return cm_

        rc, lines, pt, mt = fix_prepare(c4, [])
        check("fix round: first round (no own verdict) is unchanged, large, no section",
              lines[0].startswith("reviewer: tier=large ") and "fix round" not in lines[1]
              and "## Findings to check" not in pt and mt["fix_round_from"] is None, (lines, mt))
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm()])
        check("fix round: a small fix after CHANGES drops large to small",
              rc == 0 and lines[0] == "reviewer: tier=small model=opus effort=medium (agent=claude)"
              and lines[1] == ("reason: fix round: 12 code lines since %s < 80, no risky path "
                               "(was large: 120 changed code lines >= 80)" % c2[:10])
              and mt["tier"] == "small" and mt["fix_round_from"] == c2, (lines, mt))
        i_f, i_c = pt.find("## Findings to check (fix round)"), pt.find("## The review contract")
        i_t = pt.find("## Edits to tests, fixtures and guards")
        check("fix round: the Findings section follows the test-edit section and holds the prior "
              "verdict body verbatim and its url",
              0 <= i_t < i_f < i_c and prior_body in pt[i_f:i_c] and prior_url in pt[i_f:i_c]
              and "whether it is fixed" in pt[i_f:i_c] and "still means CHANGES" in pt[i_f:i_c], pt[:900])
        os.environ["SESSION_NOTES_AGENT"] = "codex"
        try:
            rc, lines, pt, mt = fix_prepare(f_small, [prior_cm()])
        finally:
            del os.environ["SESSION_NOTES_AGENT"]
        check("fix round: codex gets the same decision, only the model row differs",
              lines[0] == "reviewer: tier=small model=gpt-6.2-astra effort=medium (agent=codex)"
              and "fix round: 12 code lines" in lines[1], lines)
        rc, lines, pt, mt = fix_prepare(f_big, [prior_cm()])
        check("fix round: 100 code lines since the last head stays large, and says why",
              lines[0].startswith("reviewer: tier=large ")
              and "fix round kept large: 100 code lines since %s >= 80" % c2[:10] in lines[1]
              and "## Findings to check" not in pt and mt["fix_round_from"] is None, (lines, mt))
        rc, lines, pt, mt = fix_prepare(f_edge, [prior_cm()])
        check("fix round: 79 lines drops, so 80 is the edge", lines[0].startswith("reviewer: tier=small "),
              lines)
        rc, lines, pt, mt = fix_prepare(c3, [prior_cm()])
        check("fix round: a rewritten history (prev not an ancestor) stays large",
              lines[0].startswith("reviewer: tier=large ")
              and "fix round kept large: cannot measure" in lines[1] and "not an ancestor" in lines[1],
              lines)
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm(sha="e" * 40)])
        check("fix round: a missing prev commit stays large",
              lines[0].startswith("reviewer: tier=large ") and "does not have both commits" in lines[1]
              and "## Findings to check" not in pt, lines)
        rc, lines, pt, mt = fix_prepare(f_risky, [prior_cm()])
        check("fix round: a risky path in the fix range stays large",
              lines[0].startswith("reviewer: tier=large ") and "risky path since" in lines[1]
              and "hooks/x.py" in lines[1], lines)
        rc, lines, pt, mt = fix_prepare(f_binary, [prior_cm()])
        check("fix round: a binary entry in the range is unmeasurable, stays large",
              lines[0].startswith("reviewer: tier=large ") and "binary" in lines[1], lines)
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm(verdict=wt.APPROVE)])
        check("fix round: a push after an APPROVE stays large",
              lines[0].startswith("reviewer: tier=large ") and "is APPROVE, not CHANGES" in lines[1]
              and "## Findings to check" not in pt, lines)
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm(), prior_cm(wt.APPROVE, c1, cid=2)])
        check("fix round: the NEWEST prior own verdict decides (APPROVE after CHANGES: large)",
              lines[0].startswith("reviewer: tier=large "), lines)
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm(login="stranger")])
        check("fix round: another login's CHANGES never counts",
              lines[0].startswith("reviewer: tier=large ") and "fix round" not in lines[1], lines)
        rc, lines, pt, mt = fix_prepare(f_prose, [prior_cm()])
        check("fix round: prose lines in the fix range do not count",
              lines[0].startswith("reviewer: tier=small ") and "5 code lines since" in lines[1], lines)
        edited_cm = prior_cm()
        edited_cm["updated_at"] = "2026-03-01T00:00:00Z"
        rc, lines, pt, mt = fix_prepare(f_small, [edited_cm])
        check("fix round: an edited CHANGES verdict keeps large and says why",
              lines[0].startswith("reviewer: tier=large ")
              and "fix round kept large: prior verdict was edited" in lines[1]
              and "## Findings to check" not in pt and mt["fix_round_from"] is None, lines)
        edited_cm2 = prior_cm(wt.CHANGES, c1, cid=2)
        edited_cm2["updated_at"] = "2026-03-01T00:00:00Z"
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm(), edited_cm2])
        check("fix round: an edited newest verdict never falls back to an older unedited one",
              lines[0].startswith("reviewer: tier=large ")
              and "prior verdict was edited" in lines[1] and mt["fix_round_from"] is None, lines)
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm()])
        check("fix round: an unedited CHANGES verdict still drops (updated_at == created_at)",
              lines[0].startswith("reviewer: tier=small ") and mt["fix_round_from"] == c2, lines)
        # a gitlink change under a risky prefix must not be hidden by diff.ignoreSubmodules=all
        git("checkout", "-q", "--detach", c2)
        git("update-index", "--add", "--cacheinfo", "160000,%s,hooks/shared" % ("a" * 40))
        git("commit", "-q", "-m", "fix submodule")
        f_sub = head_sha()
        git("checkout", "-q", home_branch)
        git("config", "diff.ignoreSubmodules", "all")
        try:
            rc, lines, pt, mt = fix_prepare(f_sub, [prior_cm()])
        finally:
            git("config", "--unset", "diff.ignoreSubmodules")
        check("fix round: a gitlink change under hooks/ stays large even with "
              "diff.ignoreSubmodules=all",
              lines[0].startswith("reviewer: tier=large ") and "risky path since" in lines[1]
              and "hooks/shared" in lines[1] and mt["fix_round_from"] is None, lines)
        with open(cfgfile, "w") as fh:
            fh.write(fix_base_cfg.replace("[review]\n", "[review]\nrereview_downgrade = false\n"))
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm()])
        check("fix round: [review].rereview_downgrade = false keeps large",
              lines[0].startswith("reviewer: tier=large ") and "rereview_downgrade is false" in lines[1]
              and "## Findings to check" not in pt and mt["fix_round_from"] is None, lines)
        with open(cfgfile, "w") as fh:
            fh.write(fix_base_cfg)
        small_files = [{"path": "bin/live.py", "additions": 10, "deletions": 2}]
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm()], files=small_files,
                                         diff=big_diff.replace("bin/big.py", "bin/live.py"))
        check("fix round: a PR that is small anyway is untouched by the rule",
              lines[0].startswith("reviewer: tier=small ") and "fix round" not in lines[1]
              and "## Findings to check" not in pt and mt["fix_round_from"] is None, lines)
        # N1: the drop needs a prior round that ran at tier large
        def with_body(cm_, body_):
            cm_ = dict(cm_)
            cm_["body"] = body_
            return cm_

        vline = wt.verdict_line(wt.CHANGES, c2)
        rc, lines, pt, mt = fix_prepare(f_small, [with_body(prior_cm(), vline + "\n\nFinding A.")])
        check("fix round N1: a prior verdict with no Reviewer line keeps large, says not recorded",
              lines[0].startswith("reviewer: tier=large ")
              and "fix round kept large: the prior round's tier is not recorded" in lines[1]
              and mt["fix_round_from"] is None, lines)
        rc, lines, pt, mt = fix_prepare(f_small, [with_body(
            prior_cm(), vline + "\n\nReviewer: tier=small model=opus effort=medium\n\nFinding A.")])
        check("fix round N1: a prior round that ran at tier small keeps large",
              lines[0].startswith("reviewer: tier=large ")
              and "fix round kept large: the prior round ran at tier small" in lines[1], lines)
        rc, lines, pt, mt = fix_prepare(f_small, [with_body(
            prior_cm(), vline + "\n\nFinding A.\nReviewer: tier=large model=fable effort=medium")])
        check("fix round N1: a Reviewer line that is not right after the verdict is not read",
              lines[0].startswith("reviewer: tier=large ") and "not recorded" in lines[1], lines)
        rc, lines, pt, mt = fix_prepare(f_small, [with_body(
            prior_cm(), vline + "\n\nReviewer: tier=large model=fable\n\nFinding A.")])
        check("fix round N1: a malformed Reviewer line is not recorded, keeps large",
              lines[0].startswith("reviewer: tier=large ") and "not recorded" in lines[1], lines)

        # N2: odd range entries keep large, as pick_tier's rules do
        git("checkout", "-q", "--detach", c2)
        os.chmod(os.path.join(repo, "data", "x.json"), 0o755)
        git("commit", "-q", "-a", "-m", "mode only")
        f_mode = head_sha()
        git("checkout", "-q", "--detach", c2)
        git("mv", "data/x.json", "data/x.md")
        git("commit", "-q", "-m", "rename to prose")
        f_ren = head_sha()
        git("checkout", "-q", home_branch)
        rc, lines, pt, mt = fix_prepare(f_mode, [prior_cm()])
        check("fix round N2: a mode-only change to a code file is unmeasurable, keeps large",
              lines[0].startswith("reviewer: tier=large ") and "fix round kept large" in lines[1]
              and "no changed lines" in lines[1] and mt["fix_round_from"] is None, lines)
        rc, lines, pt, mt = fix_prepare(f_ren, [prior_cm()])
        check("fix round N2: code renamed to a prose name keeps large",
              lines[0].startswith("reviewer: tier=large ") and "fix round kept large" in lines[1]
              and "code renamed to a prose name" in lines[1] and mt["fix_round_from"] is None, lines)

        # F1: prose renamed to a code or instruction name keeps large in a fix round
        p1 = commit_on_c2({"docs/run.txt": "echo hi\n" * 300, "docs/guide.md": "word\n" * 300},
                          "prose base")
        git("checkout", "-q", "--detach", p1)
        git("mv", "docs/run.txt", "lib_run.sh")
        with open(os.path.join(repo, "lib_run.sh"), "a") as fh:
            fh.write("echo more\n")
        git("add", "-A")
        git("commit", "-q", "-m", "prose to code")
        f_p2c = head_sha()
        git("checkout", "-q", "--detach", p1)
        os.makedirs(os.path.join(repo, "skills", "foo"), exist_ok=True)
        git("mv", "docs/guide.md", "skills/foo/SKILL.md")
        with open(os.path.join(repo, "skills", "foo", "SKILL.md"), "a") as fh:
            fh.write("one more\n")
        git("add", "-A")
        git("commit", "-q", "-m", "prose to SKILL.md")
        f_p2s = head_sha()
        git("checkout", "-q", "--detach", p1)
        git("commit", "-q", "--allow-empty", "-m", "empty fix")
        f_empty = head_sha()
        git("checkout", "-q", home_branch)
        p1_cm = prior_cm(sha=p1)
        rc, lines, pt, mt = fix_prepare(f_p2c, [p1_cm])
        check("fix round F1: docs/run.txt renamed to a code file plus one line keeps large",
              lines[0].startswith("reviewer: tier=large ") and "fix round kept large" in lines[1]
              and "prose renamed to a code or instruction name" in lines[1]
              and mt["fix_round_from"] is None, lines)
        rc, lines, pt, mt = fix_prepare(f_p2s, [p1_cm])
        check("fix round F1: docs/guide.md renamed to skills/foo/SKILL.md keeps large",
              lines[0].startswith("reviewer: tier=large ") and "fix round kept large" in lines[1]
              and "prose renamed to a code or instruction name" in lines[1]
              and mt["fix_round_from"] is None, lines)
        # F3: an empty range keeps large
        rc, lines, pt, mt = fix_prepare(f_empty, [p1_cm])
        check("fix round F3: an empty range since the prior head keeps large",
              lines[0].startswith("reviewer: tier=large ")
              and "no file changes since %s" % p1[:10] in lines[1]
              and mt["fix_round_from"] is None, lines)

        # N4: the kill switch is named only when the round would otherwise be a fix round
        with open(cfgfile, "w") as fh:
            fh.write(fix_base_cfg.replace("[review]\n", "[review]\nrereview_downgrade = false\n"))
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm(verdict=wt.APPROVE)])
        check("fix round N4: switch off + prior APPROVE says APPROVE, not the switch",
              lines[0].startswith("reviewer: tier=large ") and "is APPROVE, not CHANGES" in lines[1]
              and "rereview_downgrade" not in lines[1], lines)
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm()])
        check("fix round N4: switch off + prior CHANGES still names the switch",
              "rereview_downgrade is false" in lines[1], lines)
        with open(cfgfile, "w") as fh:
            fh.write(fix_base_cfg)
        shutil.rmtree(sdir, ignore_errors=True)
        put("comments.json", [])
        view(sha1)

        # a diff that is not UTF-8 dies with a clear message, not a traceback
        with open(os.path.join(stub, "diff.patch"), "wb") as fh:
            fh.write(b"diff --git a/x b/x\n+caf\xe9\n")
        rc, out, err = run("prepare", "7")
        check("a non-UTF-8 diff: clear Die naming the PR, exit 1",
              rc == 1 and "PR #7" in err and "diff is not UTF-8" in err and "Traceback" not in err,
              (rc, err))
        put("diff.patch", diff_small)
        run("prepare", "7")

        # strip_body_verdict: the reviewer's own last line must be exact
        for bad in ("**VERDICT: CHANGES**", "`VERDICT: CHANGES`", "VERDICT: CHANGES.",
                    "Verdict: CHANGES", " VERDICT: CHANGES", "VERDICT: CHANGES and more",
                    "no verdict line at all"):
            try:
                strip_body_verdict("Finding.\n\n" + bad + "\n", wt.APPROVE)
                got = "accepted"
            except wt.Die as exc:
                got = exc.msg
            check("a final line %r is refused, naming it" % bad,
                  got != "accepted" and repr(bad.strip()) in got, got)
        check("an exact final line is stripped",
              strip_body_verdict("Finding.\n\nVERDICT: APPROVE\n\n", wt.APPROVE) == "Finding.")

        # ---- post
        put("comments.json", [])
        run("prepare", "7")  # fresh meta at sha1
        body = os.path.join(T, "body.md")

        def write_body(text):
            with open(body, "w") as fh:
                fh.write(text)

        posted = os.path.join(stub, "posted.md")
        write_body("Finding 1: bin/a.py:3 `x = 1` breaks on empty input.\n\nVERDICT: CHANGES\n")
        rc, out, err = run("post", "7", wt.CHANGES, "--body-file", body, "--dry-run")
        check("dry run prints the comment and posts nothing", rc == 0 and wt.verdict_line(
            wt.CHANGES, sha1) in out and not os.path.exists(posted)
            and not any(c[:2] == ["pr", "comment"] for c in gh_calls()), (out, err))
        rc, out, err = run("post", "7", wt.CHANGES, "--body-file", body)
        text = open(posted).read() if os.path.exists(posted) else ""
        check("post ok and the VERDICT line is stripped", rc == 0 and "VERDICT:" not in text
              and "Finding 1" in text, (rc, err, text))
        first = text.split("\n", 1)[0]
        check("first line parses back to (verdict, sha) via wt.parse_verdict",
              wt.parse_verdict(text) == (wt.CHANGES, sha1) and first == wt.verdict_line(wt.CHANGES, sha1))
        cm = {"id": 9, "created_at": "2026-02-01T00:00:00Z", "updated_at": "2026-02-01T00:00:00Z",
              "user": {"login": "reviewer-bot"}}
        approve_text = None
        write_body("All good.\nVERDICT: APPROVE")
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        approve_text = open(posted).read()
        cm["body"] = approve_text
        check("gate accepts that APPROVE at its head", wt.check_gate([cm], "reviewer-bot", sha1)[0])
        check("gate refuses it at another head", not wt.check_gate([cm], "reviewer-bot", sha2)[0])
        # refusals
        os.remove(posted)
        write_body("All good.\nVERDICT: APPROVE\n")
        rc, out, err = run("post", "7", wt.CHANGES, "--body-file", body)
        check("a body VERDICT that disagrees is refused", rc == 1 and "says APPROVE" in err
              and not os.path.exists(posted), err)
        write_body("\n\nVERDICT: APPROVE\n")
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("an empty body is refused", rc == 1 and "empty" in err and not os.path.exists(posted), err)
        write_body("   \n")
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("a whitespace-only body is refused", rc == 1 and not os.path.exists(posted), err)
        write_body("Looks fine.\nVERDICT: APPROVE\n")
        view(sha2)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("a stale head sha is refused", rc == 4 and "moved" in err and not os.path.exists(posted), err)
        view(sha1)
        shutil.rmtree(sdir)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("missing meta is refused", rc == 1 and "run `review.py prepare" in err
              and not os.path.exists(posted), err)

        # ---- on_verdict_posted, with and without live.py (a temp layout, never the real bin/)
        lay = os.path.join(T, "layout")
        os.makedirs(lay)
        on_verdict_posted("example/proj", "7", wt.APPROVE, sha1, None, bindir=lay)
        check("no live.py: does nothing", os.listdir(lay) == [])
        with open(os.path.join(lay, "live.py"), "w") as fh:
            fh.write("import sys\nopen(sys.argv[0] + '.out', 'w').write(' '.join(sys.argv[1:]))\n")
        on_verdict_posted("example/proj", "7", wt.APPROVE, sha1, None, bindir=lay)
        got = open(os.path.join(lay, "live.py.out")).read() if os.path.exists(
            os.path.join(lay, "live.py.out")) else ""
        check("live.py present: called with note + short text",
              got == "note review verdict APPROVE on example/proj#7 at %s" % sha1[:10], got)
        with open(os.path.join(lay, "live.py"), "w") as fh:
            fh.write("import sys\nsys.stderr.write('boom')\nsys.exit(3)\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            on_verdict_posted("example/proj", "7", wt.CHANGES, sha1, None, bindir=lay)
        check("a failing live.py only warns", "warning" in err.getvalue() and "boom" in err.getvalue())
        # the whole post still succeeds when on_verdict_posted's writer fails
        # a real post with a failing live.py in the directory the post path uses
        view(sha1)
        run("prepare", "7")
        BINDIR = lay
        write_body("Finding.\nVERDICT: CHANGES\n")
        put("comments.json", [])
        rc, out, err = run("post", "7", wt.CHANGES, "--body-file", body)
        check("post exits 0 and warns when live.py fails",
              rc == 0 and "warning: live-context note failed" in err and "boom" in err, (rc, err))
        check("first CHANGES: no stop line", "LIMIT" not in out and "LAST REVIEW" not in out, out)
        # the count is taken BEFORE the post (prior own CHANGES + 1) and never re-read after it
        BINDIR = os.path.join(T, "emptybin")
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, sha1, i) for i in (1, 2)])
        os.remove(os.path.join(stub, "gh.log"))
        rc, out, err = run("post", "7", wt.CHANGES, "--body-file", body)
        calls = gh_calls()
        check("post CHANGES making the third prints the stop-and-report line",
              rc == 0 and "LIMIT REACHED: 3 CHANGES" in out, out)
        check("the count is read before the post, not after it",
              [c[0] for c in calls].count("api") == 2
              and calls[-1][:2] == ["pr", "comment"], calls)
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, sha1, 1)])
        rc, out, err = run("post", "7", wt.CHANGES, "--body-file", body)
        check("post CHANGES making the second prints no stop line, and not the last-review text",
              rc == 0 and "LIMIT" not in out and "LAST REVIEW" not in out, out)
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, sha1, 1)]
            + [verdict_comment("stranger", wt.CHANGES, sha1, i) for i in (2, 3, 4)])
        rc, out, err = run("post", "7", wt.CHANGES, "--body-file", body)
        check("other logins' CHANGES verdicts are not counted by post",
              rc == 0 and "LIMIT" not in out and "LAST REVIEW" not in out, out)
        write_body("Fine.\nVERDICT: APPROVE\n")
        put("comments.json", [verdict_comment("reviewer-bot", wt.CHANGES, sha1, i) for i in (1, 2, 3)])
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("post APPROVE never prints the stop line", rc == 0 and "LIMIT" not in out, out)

        # ---- reviewer tiers: the picker on realistic file lists
        def F(path, a=5, d=0):
            return {"path": path, "additions": a, "deletions": d}

        def D(*files):
            return "".join("diff --git a/%s b/%s\n--- a/%s\n+++ b/%s\n" % ((f["path"],) * 4)
                           for f in files)

        def tier_of(*files, **kw):
            fl = list(files)
            return pick_tier(fl, kw.get("diff", D(*fl)), kw.get("min", 80))

        check("tier: all-markdown PR is docs",
              tier_of(F("README.md", 40, 3), F("docs/tools.md", 20, 5), F("docs/media/a.png", 0, 0))[0]
              == "docs")
        check("tier: a big markdown PR is still docs",
              tier_of(F("docs/tools.md", 900, 100))[0] == "docs")
        for risky in ("rules/core.md", "install.sh", "hooks/em_dash_guard.py", "bin/wt.py",
                      "bin/review.py", "bin/notes_config.py", "bin/state_home.py",
                      "tests/run_selftests.sh", "skills/review/SKILL.md", ".githooks/pre-commit",
                      "hooks/merge_consent.py", "tests/consent_guard.py", "./Hooks/x.py",
                      "bin/../rules/workflow.md"):
            check("tier: a docs-looking PR touching %s is large" % risky,
                  tier_of(F("README.md", 3, 1), F(risky, 1, 1))[0] == "large")
        check("tier: 79 changed code lines is small",
              tier_of(F("bin/live.py", 50, 29))[0] == "small")
        check("tier: 80 changed code lines is large",
              tier_of(F("bin/live.py", 50, 30))[0] == "large")
        check("tier: prose lines do not count toward the code threshold",
              tier_of(F("bin/live.py", 10, 0), F("README.md", 500, 0))[0] == "small")
        check("tier: a risky path with 3 lines is large",
              tier_of(F("hooks/session_bus_hook.py", 2, 1))[0] == "large")
        check("tier: a risky path's reason names it",
              "hooks/x.py" in tier_of(F("hooks/x.py", 1, 0))[1])
        check("tier: large_min_lines is honoured",
              tier_of(F("bin/live.py", 20, 0), min=20)[0] == "large"
              and tier_of(F("bin/live.py", 20, 0), min=21)[0] == "small")
        for name, got in (
                ("no file list", pick_tier(None, "", 80)),
                ("empty file list", pick_tier([], "", 80)),
                ("malformed entry", pick_tier(["bin/x.py"], "", 80)),
                ("missing counts", pick_tier([{"path": "bin/x.py"}], "", 80)),
                ("a binary code file", tier_of(F("bin/blob.so", 0, 0))),
                ("a rename-only code file", tier_of(F("bin/new_name.py", 0, 0))),
                ("100 files (maybe truncated)",
                 tier_of(*[F("docs/%d.md" % i, 1, 0) for i in range(100)])),
                ("a rename out of a risky path", tier_of(
                    F("bin/moved.py", 1, 1),
                    diff="diff --git a/hooks/old.py b/bin/moved.py\nsimilarity index 90%\n")),
                ("a list that disagrees with the diff", tier_of(
                    F("README.md", 1, 0), diff=D(F("README.md"), F("bin/live.py"))))):
            check("tier: unmeasurable or odd (%s) is large" % name, got[0] == "large", got)
        check("tier: partial rename of code to a prose name is large",
              tier_of(F("docs/x.md", 3, 1), diff="diff --git a/bin/live.py b/docs/x.md\n"
                      "similarity index 60%\n")[0] == "large")
        check("tier: 100% rename of code to a .md name is large",
              tier_of(F("bin/live.md", 0, 0), diff="diff --git a/bin/live.py b/bin/live.md\n"
                      "similarity index 100%\n")[0] == "large")
        check("tier: code renamed to prose inside a mixed PR is large",
              tier_of(F("docs/tool.md", 0, 0), F("bin/helper.py", 1, 0),
                      diff="diff --git a/bin/tool.py b/docs/tool.md\nsimilarity index 100%\n"
                      "diff --git a/bin/helper.py b/bin/helper.py\n")[0] == "large")
        check("tier F1: prose renamed to a code name is large",
              tier_of(F("lib/run.sh", 1, 0), diff="diff --git a/docs/run.txt b/lib/run.sh\n"
                      "similarity index 99%\n")[0] == "large")
        check("tier F1: docs/guide.md renamed to skills/foo/SKILL.md is large",
              tier_of(F("skills/foo/SKILL.md", 1, 0),
                      diff="diff --git a/docs/guide.md b/skills/foo/SKILL.md\n"
                      "similarity index 99%\n")[0] == "large")
        for snip in ("AGENTS.snippet.md", "CLAUDE.snippet.md"):
            check("tier: %s is agent instructions, small not docs" % snip,
                  tier_of(F(snip, 3, 1))[0] == "small")
            check("tier: a big %s is large" % snip, tier_of(F(snip, 70, 20))[0] == "large")
        check("tier: a code-to-code rename plus a docs edit is small, not a prose rename",
              (lambda r: r[0] == "small" and "prose name" not in r[1])(tier_of(
                  F("bin/b.py", 3, 1), F("docs/tools.md", 2, 2),
                  diff="diff --git a/bin/a.py b/bin/b.py\nsimilarity index 80%\n"
                  "diff --git a/docs/tools.md b/docs/tools.md\n")))
        check("tier: a rename between prose files is still docs",
              tier_of(F("docs/b.md", 1, 0), diff="diff --git a/docs/a.md b/docs/b.md\n")[0] == "docs")
        for instr in ("skills/reflect/SKILL.md", "skills/codex/ADAPTER.md", "templates/environment.md",
                      "docs/ADAPTER.md", "x/SKILL.md"):
            check("tier: agent-instruction prose %s is not docs" % instr,
                  tier_of(F(instr, 3, 1))[0] == "small")
        for instr in ("session-notes/rules.local.md", "rules-foo.md", "CLAUDE.md", "AGENTS.md",
                      "sub/dir/CLAUDE.md", "deep/AGENTS.md"):
            check("tier: instruction file %s is not prose" % instr, not is_prose(instr))
            check("tier: instruction file %s tiers as code (small)" % instr,
                  tier_of(F(instr, 3, 1))[0] == "small")
        for instr in ("CLAUDE.local.md", "x/AGENTS.override.md"):
            check("tier: instruction variant %s is not prose" % instr,
                  not is_prose(instr) and tier_of(F(instr, 3, 1))[0] == "small")
        check("tier: docs/claude-notes.md is still prose", is_prose("docs/claude-notes.md"))
        check("tier: docs/guide.md is still prose", is_prose("docs/guide.md")
              and tier_of(F("docs/guide.md", 3, 1))[0] == "docs")
        check("tier: README.md is still prose", is_prose("README.md")
              and tier_of(F("README.md", 3, 1))[0] == "docs")
        check("tier: a big skills/ edit is large",
              tier_of(F("skills/reflect/SKILL.md", 70, 20))[0] == "large")
        check("tier: skills/review stays risky",
              tier_of(F("skills/codex/review/SKILL.md", 1, 0))[0] == "large")
        check("tier: a docs PR's file list wins over diff text that merely mentions code",
              tier_of(F("README.md", 1, 0),
                      diff=D(F("README.md")) + "+ see hooks/x.py and install.sh\n")[0] == "docs")

        # ---- reviewer tiers: prepare prints the line, before anything else, for each agent
        def view_files(files):
            put("pr_view.json", {"number": 7, "headRefOid": sha1, "state": "OPEN",
                                 "url": "https://github.com/example/proj/pull/7",
                                 "title": "t", "body": "b", "files": files})

        def prepare_line(files, diff, env=None):
            view_files(files)
            put("diff.patch", diff)
            put("comments.json", [])
            saved = {k: os.environ.get(k) for k in (env or {})}
            os.environ.update(env or {})
            try:
                rc, out, err = run("prepare", "7")
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            return rc, (out.splitlines() or ["(no output, rc=%s) %s" % (rc, err)]), err

        md = [F("README.md", 4, 1)]
        rc, lines, err = prepare_line(md, D(*md))
        check("prepare: first line is the parseable reviewer line (claude docs)",
              rc == 0 and lines[0] == "reviewer: tier=docs model=sonnet effort=medium (agent=claude)"
              and lines[1].startswith("reason: ") and lines[2].startswith("prompt: "), (lines, err))
        code = [F("bin/live.py", 10, 2)]
        rc, lines, err = prepare_line(code, D(*code))
        check("prepare: small tier on claude",
              lines[0] == "reviewer: tier=small model=opus effort=medium (agent=claude)", lines)
        risky = [F("hooks/x.py", 1, 0)]
        rc, lines, err = prepare_line(risky, D(*risky))
        check("prepare: large tier on claude is fable at medium",
              lines[0] == "reviewer: tier=large model=fable effort=medium (agent=claude)", lines)
        rc, lines, err = prepare_line(md, D(*md), {"SESSION_NOTES_AGENT": "codex"})
        check("prepare: codex docs prints codex models",
              lines[0] == "reviewer: tier=docs model=gpt-6.2-sol effort=medium (agent=codex)", lines)
        rc, lines, err = prepare_line(code, D(*code), {"SESSION_NOTES_AGENT": "codex"})
        check("prepare: codex small prints codex models",
              lines[0] == "reviewer: tier=small model=gpt-6.2-astra effort=medium (agent=codex)", lines)
        put("pr_view.json", {"number": 7, "headRefOid": sha1, "state": "OPEN",
                             "url": "https://github.com/example/proj/pull/7",
                             "title": "t", "body": "b"})
        rc, out, err = run("prepare", "7")
        check("prepare: a view with no file list picks large and still prepares",
              rc == 0 and out.splitlines()[0].startswith("reviewer: tier=large ")
              and "unmeasurable" in out.splitlines()[1], out)
        meta = json.load(open(os.path.join(sdir, "meta.json")))
        check("prepare: meta.json records tier, model and effort",
              (meta["tier"], meta["model"], meta["effort"]) == ("large", "fable", "medium"), meta)

        # ---- post records the reviewer line from meta.json
        rc, lines, err = prepare_line(code, D(*code))
        write_body("Fine.\nVERDICT: APPROVE\n")
        os.path.exists(posted) and os.remove(posted)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        txt = open(posted).read() if os.path.exists(posted) else ""
        check("post: adds the Reviewer line from meta.json right after the verdict line",
              rc == 0 and txt.split("\n")[0] == wt.verdict_line(wt.APPROVE, sha1)
              and txt.split("\n")[2] == "Reviewer: tier=small model=opus effort=medium"
              and "Fine." in txt, (rc, err, txt))
        write_body("Reviewer: tier=small model=opus effort=medium\nFine.\nVERDICT: APPROVE\n")
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        txt = open(posted).read()
        check("post: an existing Reviewer line is kept, not duplicated",
              rc == 0 and txt.count("Reviewer: tier=") == 1 and "model=opus" in txt, txt)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body, "--dry-run")
        check("post: --dry-run shows the added line too",
              "Reviewer: tier=" in out, out)
        # N5: a hand-written Reviewer line must agree with meta.json
        write_body("Reviewer: tier=large model=hand effort=high\nFine.\nVERDICT: APPROVE\n")
        os.path.exists(posted) and os.remove(posted)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("post N5: a Reviewer line that disagrees with meta.json is refused, nothing posted",
              rc != 0 and "disagrees" in err and not os.path.exists(posted), (rc, err))
        write_body("Reviewer: tier=small model=opus effort=medium\nFine.\nVERDICT: APPROVE\n")
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        txt = open(posted).read() if os.path.exists(posted) else ""
        check("post N5: a Reviewer line that agrees is kept once, not doubled",
              rc == 0 and txt.count("Reviewer: tier=") == 1
              and "Reviewer: tier=small model=opus effort=medium" in txt, (rc, err, txt))
        # F2: no tier keys in meta.json and a hand-written Reviewer line: refused
        with open(os.path.join(sdir, "meta.json"), "w") as fh:
            json.dump({"owner_repo": "example/proj", "pr": "7", "head_sha": sha1}, fh)
        write_body("Reviewer: tier=large model=hand effort=high\nFine.\nVERDICT: APPROVE\n")
        os.path.exists(posted) and os.remove(posted)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("post F2: a Reviewer line with no tier keys in meta.json is refused, nothing posted",
              rc != 0 and "cannot be checked" in err and not os.path.exists(posted), (rc, err))
        with open(os.path.join(sdir, "meta.json"), "w") as fh:
            json.dump({"owner_repo": "example/proj", "pr": "7", "head_sha": sha1}, fh)
        write_body("Fine.\nVERDICT: APPROVE\n")
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        txt = open(posted).read()
        check("post: an old meta.json without tier keys still posts, with no Reviewer line",
              rc == 0 and "Reviewer:" not in txt and "Fine." in txt, (rc, err, txt))

        # ---- model-unavailable fallback (#147 section 1)
        def prep_un(files, diff, *extra, **kw):
            view_files(files)
            put("diff.patch", diff)
            put("comments.json", [])
            saved = {k: os.environ.get(k) for k in (kw.get("env") or {})}
            os.environ.update(kw.get("env") or {})
            try:
                rc_, out_, err_ = run("prepare", "7", *extra)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            mt_ = json.load(open(os.path.join(sdir, "meta.json"))) \
                if os.path.exists(os.path.join(sdir, "meta.json")) else {}
            return rc_, (out_.splitlines() or ["(no output, rc=%s) %s" % (rc_, err_)]), err_, mt_

        rc, lines, err, mt = prep_un(risky, D(*risky), "--unavailable", "fable")
        check("fallback: large with fable unavailable steps down to small, says why, records it",
              rc == 0 and lines[0] == "reviewer: tier=small model=opus effort=medium (agent=claude)"
              and "(fallback: fable unavailable, stepped large -> small)" in lines[1]
              and mt["tier"] == "small" and mt["model"] == "opus"
              and mt["fallback_from"] == ["fable"], (lines, mt))
        rc, lines, err, mt = prep_un(risky, D(*risky), "--unavailable", "fable",
                                     "--unavailable", "opus")
        check("fallback: two tiers (fable and opus unavailable) steps large to docs",
              rc == 0 and lines[0] == "reviewer: tier=docs model=sonnet effort=medium (agent=claude)"
              and "stepped large -> docs" in lines[1]
              and mt["fallback_from"] == ["fable", "opus"], (lines, mt))
        rc, lines, err, mt = prep_un(code, D(*code), "--unavailable", "opus")
        check("fallback: a small PR with opus unavailable steps small to docs",
              lines[0].startswith("reviewer: tier=docs model=sonnet ")
              and "stepped small -> docs" in lines[1] and mt["fallback_from"] == ["opus"], lines)
        rc, lines, err, mt = prep_un(risky, D(*risky), "--unavailable", "sonnet",
                                     "--unavailable", "no-such-model")
        check("fallback: unavailable models that are not the chosen one are a no-op",
              rc == 0 and lines[0] == "reviewer: tier=large model=fable effort=medium (agent=claude)"
              and "fallback" not in lines[1] and mt["fallback_from"] is None, (lines, mt))
        rc, lines, err, mt = prep_un(risky, D(*risky))
        check("fallback: no --unavailable leaves fallback_from null",
              rc == 0 and "fallback_from" in mt and mt["fallback_from"] is None, mt)
        old_meta = open(os.path.join(sdir, "meta.json")).read()
        old_prompt = open(os.path.join(sdir, "prompt.md")).read()
        rc, lines, err, mt = prep_un(risky, D(*risky), "--unavailable", "fable",
                                     "--unavailable", "opus", "--unavailable", "sonnet")
        check("fallback: none left refuses (exit 1, clear message, meta.json and prompt untouched)",
              rc == 1 and "no reviewer model is left" in err and "reviewer:" not in "".join(lines)
              and open(os.path.join(sdir, "meta.json")).read() == old_meta
              and open(os.path.join(sdir, "prompt.md")).read() == old_prompt, (rc, err))
        with open(os.path.join(sdir, "diff.patch"), "w") as fh:
            fh.write("OLD DIFF\n")
        bigdiff = D(*risky) + "+" + "z" * (DIFF_INLINE_CAP + 10) + "\n"
        rc, lines, err, mt = prep_un(risky, bigdiff, "--unavailable", "fable",
                                     "--unavailable", "opus", "--unavailable", "sonnet")
        check("fallback: a refusal leaves an existing diff.patch untouched (nothing written)",
              rc == 1 and open(os.path.join(sdir, "diff.patch")).read() == "OLD DIFF\n", (rc, err))
        rc, lines, err, mt = prep_un(risky, D(*risky), "--unavailable", "Fable")
        check("fallback: an --unavailable value matching no reviewer model gets a stderr note, exit 0",
              rc == 0 and "note: --unavailable Fable matches no configured reviewer model" in err
              and "fable" in err and "opus" in err and "sonnet" in err
              and lines[0].startswith("reviewer: tier=large model=fable "), (rc, err, lines))
        rc, lines, err, mt = prep_un(risky, D(*risky), "--unavailable", "fable")
        check("fallback: a matching --unavailable value prints no such note",
              rc == 0 and "matches no configured" not in err, (rc, err))
        shutil.rmtree(sdir, ignore_errors=True)
        rc, lines, err, mt = prep_un(risky, D(*risky), "--unavailable", "fable",
                                     "--unavailable", "opus", "--unavailable", "sonnet")
        check("fallback: none left on a fresh review writes no prompt and no meta.json",
              rc == 1 and not os.path.exists(os.path.join(sdir, "meta.json"))
              and not os.path.exists(os.path.join(sdir, "prompt.md")), (rc, err))
        rc, lines, err, mt = prep_un(risky, D(*risky), "--unavailable", "gpt-6.2-astra",
                                     env={"SESSION_NOTES_AGENT": "codex"})
        check("fallback: codex large and small share a model, so one cap steps over both",
              lines[0] == "reviewer: tier=docs model=gpt-6.2-sol effort=medium (agent=codex)"
              and "(fallback: gpt-6.2-astra unavailable, stepped large -> docs)" in lines[1], lines)

        # fix round + fallback: the fix-round drop first, then the step-down
        rc, lines, pt, mt = fix_prepare(f_small, [prior_cm()], extra=("--unavailable", "opus"))
        check("fallback: applied after the fix-round drop (large -> small by round, small -> docs "
              "by cap), the Findings section and fix_round_from stay",
              rc == 0 and lines[0] == "reviewer: tier=docs model=sonnet effort=medium (agent=claude)"
              and "fix round: 12 code lines" in lines[1] and "stepped small -> docs" in lines[1]
              and "## Findings to check (fix round)" in pt and mt["fix_round_from"] == c2
              and mt["fallback_from"] == ["opus"], (lines, mt))
        rc, lines, pt, mt = fix_prepare(f_big, [prior_cm()], extra=("--unavailable", "fable"))
        check("fallback: a fix round kept large still steps down when its model is unavailable",
              lines[0].startswith("reviewer: tier=small model=opus ")
              and "fix round kept large" in lines[1] and "stepped large -> small" in lines[1], lines)

        # the Reviewer line: suffix parsed by the next round, written and checked by post
        fb_line = "Reviewer: tier=small model=opus effort=medium (fallback: fable unavailable)"
        check("fallback: prior_round_tier parses a Reviewer line with the fallback suffix",
              prior_round_tier("Review verdict: CHANGES x\n\n" + fb_line + "\nF") == "small"
              and prior_round_tier("Review verdict: CHANGES x\n\nReviewer: tier=large model=a "
                                   "effort=medium (fallback: b, c unavailable)\nF") == "large"
              and prior_round_tier("Review verdict: CHANGES x\n\nReviewer: tier=large model=a "
                                   "effort=medium (fallback: b\nF") is None, "")
        prior_fb = prior_cm()
        prior_fb["body"] = (wt.verdict_line(wt.CHANGES, c2) + "\n\n" + fb_line + "\n\nFinding A.")
        rc, lines, pt, mt = fix_prepare(f_small, [prior_fb])
        check("fallback: a fix round after a stepped (small) round stays large, tier is the "
              "stepped tier",
              lines[0].startswith("reviewer: tier=large ")
              and "the prior round ran at tier small" in lines[1], lines)
        rc, lines, err, mt = prep_un(risky, D(*risky), "--unavailable", "fable")
        write_body("Fine.\nVERDICT: APPROVE\n")
        os.path.exists(posted) and os.remove(posted)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        txt = open(posted).read() if os.path.exists(posted) else ""
        check("fallback: post writes the Reviewer line with the fallback suffix",
              rc == 0 and txt.split("\n")[2] == fb_line, (rc, err, txt))
        write_body(fb_line + "\nFine.\nVERDICT: APPROVE\n")
        os.path.exists(posted) and os.remove(posted)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        txt = open(posted).read() if os.path.exists(posted) else ""
        check("fallback: post agreement check keeps a matching line with the suffix, once",
              rc == 0 and txt.count("Reviewer: tier=") == 1 and fb_line in txt, (rc, err, txt))
        write_body("Reviewer: tier=small model=opus effort=medium\nFine.\nVERDICT: APPROVE\n")
        os.path.exists(posted) and os.remove(posted)
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("fallback: post refuses a hand-written line that drops the suffix",
              rc != 0 and "disagrees" in err and not os.path.exists(posted), (rc, err))
        write_body("Reviewer: tier=small model=haiku effort=medium (fallback: fable unavailable)\n"
                   "Fine.\nVERDICT: APPROVE\n")
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("fallback: post refuses a suffixed line with the wrong model",
              rc != 0 and "disagrees" in err and not os.path.exists(posted), (rc, err))
        rc, lines, err, mt = prep_un(risky, D(*risky))
        write_body(fb_line + "\nFine.\nVERDICT: APPROVE\n")
        rc, out, err = run("post", "7", wt.APPROVE, "--body-file", body)
        check("fallback: post refuses a suffixed line when prepare recorded no fallback",
              rc != 0 and "disagrees" in err and not os.path.exists(posted), (rc, err))


        # ---- reviewer tiers: config overrides take effect
        base_cfg = open(cfgfile).read()
        with open(cfgfile, "w") as fh:
            fh.write(base_cfg.replace('[review]\n', '[review]\nlarge_min_lines = 10\n')
                     + '[models.claude.reviewer_small]\nmodel = "haiku"\neffort = "high"\n')
        rc, lines, err = prepare_line([F("bin/live.py", 9, 0)], D(F("bin/live.py")))
        check("override: [models] table and effort used",
              lines[0] == "reviewer: tier=small model=haiku effort=high (agent=claude)", (lines, err))
        rc, lines, err = prepare_line([F("bin/live.py", 10, 0)], D(F("bin/live.py")))
        check("override: [review].large_min_lines lowers the large threshold",
              lines[0].startswith("reviewer: tier=large "), lines)
        with open(cfgfile, "w") as fh:
            fh.write(base_cfg.replace('[review]\n', '[review]\nmodel = "claude-big"\n'
                                      'codex_model = "cx-big"\n'))
        rc, lines, err = prepare_line(risky, D(*risky))
        check("override: deprecated [review] model is the claude large model",
              lines[0] == "reviewer: tier=large model=claude-big effort=medium (agent=claude)", lines)
        rc, lines, err = prepare_line(risky, D(*risky), {"SESSION_NOTES_AGENT": "codex"})
        check("override: deprecated [review] codex_model is the codex large model",
              lines[0] == "reviewer: tier=large model=cx-big effort=medium (agent=codex)", lines)
        with open(cfgfile, "w") as fh:
            fh.write(base_cfg + '[models.claude.reviewer_docs]\neffort = "max"\n')
        rc, out, err = run("prepare", "7")
        check("override: a bad effort fails loudly naming the key and value",
              rc == 1 and "models.claude.reviewer_docs.effort" in err and "'max'" in err, (rc, err))
        with open(cfgfile, "w") as fh:
            fh.write(base_cfg)

        # ---- stale API head right after a push (#297); throwaway repo, stubbed GitHub
        stale = os.path.join(T, "stale")
        os.makedirs(stale)
        sg = lambda *a: subprocess.run(["git", "-C", stale] + list(a), check=True,
                                       capture_output=True, text=True).stdout.strip()
        sg("init", "-q", "-b", "feat-x")
        sg("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "one")
        old_tip = sg("rev-parse", "HEAD")
        sg("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "two")
        new_tip = sg("rev-parse", "HEAD")
        real_view, real_sleep, real_mono = _pr_view, _sleep, _clock
        real_git_env = {k: v for k, v in os.environ.items() if k.startswith("GIT_")}
        os.chdir(stale)
        try:
            sleeps = []

            def seq_view(heads, branch="feat-x"):
                seq = list(heads)

                def fake(gh_, main_, pr_, owner_repo=None):
                    h = seq.pop(0) if len(seq) > 1 else seq[0]
                    return {"number": 7, "headRefOid": h, "headRefName": branch, "state": "OPEN",
                            "isCrossRepository": False, "title": "t", "body": "b",
                            "url": "https://github.com/example/proj/pull/7", "files": []}
                return fake

            globals()["_pr_view"] = seq_view([old_tip, old_tip, new_tip])
            globals()["_sleep"] = sleeps.append
            shutil.rmtree(sdir, ignore_errors=True)
            rc, out, err = run("prepare", "7")
            meta = json.load(open(os.path.join(sdir, "meta.json"))) if rc == 0 else {}
            pr_text = open(os.path.join(sdir, "prompt.md")).read() if rc == 0 else ""
            check("stale head: API lags then catches up, prepare records the new head",
                  rc == 0 and meta.get("head_sha") == new_tip and sleeps, (rc, err, meta, sleeps))
            check("stale head: the prompt shows the sha and asks the reviewer to state it",
                  "**%s**" % new_tip in pr_text and "Head sha read: %s" % new_tip in pr_text)
            # GIT_DIR in the caller's env must not redirect the local-branch lookup
            os.environ["GIT_DIR"] = os.path.join(T, "nowhere")
            check("stale head: a caller GIT_DIR does not redirect the branch lookup",
                  local_branch_tip(stale, "feat-x") == new_tip)
            del os.environ["GIT_DIR"]

            shutil.rmtree(sdir, ignore_errors=True)
            clock = [0.0]
            globals()["_pr_view"] = seq_view([old_tip])
            globals()["_clock"] = lambda: clock[0]
            globals()["_sleep"] = lambda n: clock.__setitem__(0, clock[0] + n)
            rc, out, err = run("prepare", "7")
            check("stale head: API never catches up is refused naming both shas, nothing written",
                  rc == 1 and old_tip in err and new_tip in err and "not reached GitHub" in err
                  and not os.path.exists(sdir), (rc, err))
            globals()["_pr_view"] = seq_view([new_tip])
            sg("update-ref", "refs/heads/feat-x", old_tip)
            clock[0] = 0.0
            rc, out, err = run("prepare", "7")
            check("stale head: a local branch behind GitHub is refused as behind",
                  rc == 1 and "behind GitHub" in err and not os.path.exists(sdir), (rc, err))
            sg("update-ref", "refs/heads/feat-x", new_tip)
            # not fetched: GitHub's head is absent from the local object store
            sleeps.clear()
            clock[0] = 0.0
            # record AND advance the fake clock, so a regression that waits fails instead of hanging
            globals()["_sleep"] = lambda n: (sleeps.append(n), clock.__setitem__(0, clock[0] + n))
            globals()["_pr_view"] = seq_view(["f" * 40])
            rc, out, err = run("prepare", "7")
            check("stale head: a GitHub head not in the local store says not fetched, no sleep",
                  rc == 1 and "not fetched" in err and "diverged" not in err and not sleeps
                  and not os.path.exists(sdir), (rc, err, sleeps))
            # behind and diverged refuse at once: zero sleep calls
            sg("update-ref", "refs/heads/feat-x", old_tip)
            globals()["_pr_view"] = seq_view([new_tip])
            rc, out, err = run("prepare", "7")
            check("stale head: behind GitHub makes zero sleep calls", rc == 1 and not sleeps,
                  (rc, err, sleeps))
            sg("checkout", "-q", "-b", "side", old_tip)
            sg("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
               "-m", "side")
            side_tip = sg("rev-parse", "HEAD")
            sg("update-ref", "refs/heads/feat-x", side_tip)
            sleeps.clear()
            clock[0] = 0.0
            globals()["_sleep"] = lambda n: (sleeps.append(n), clock.__setitem__(0, clock[0] + n))
            rc, out, err = run("prepare", "7")
            check("stale head: diverged waits, then is refused with the force-push hint",
                  rc == 1 and "diverged" in err and "force-pushed" in err and sleeps
                  and not os.path.exists(sdir), (rc, err, sleeps))
            # a force-push GitHub has not caught up with: the old head, then the new local tip
            sleeps.clear()
            clock[0] = 0.0
            globals()["_pr_view"] = seq_view([new_tip, new_tip, side_tip])
            rc, out, err = run("prepare", "7")
            meta = json.load(open(os.path.join(sdir, "meta.json"))) if rc == 0 else {}
            check("stale head: force-push lag waits and records the new head",
                  rc == 0 and meta.get("head_sha") == side_tip and sleeps, (rc, err, sleeps))
            shutil.rmtree(sdir, ignore_errors=True)
            sg("checkout", "-q", "feat-x")
            sg("update-ref", "refs/heads/feat-x", new_tip)
            globals()["_sleep"] = lambda n: clock.__setitem__(0, clock[0] + n)
            # no local branch of that name: old behavior, the API head is taken as is
            globals()["_pr_view"] = seq_view([old_tip], branch="no-such-branch")
            rc, out, err = run("prepare", "7")
            meta = json.load(open(os.path.join(sdir, "meta.json"))) if rc == 0 else {}
            check("stale head: no local branch keeps today's behavior",
                  rc == 0 and meta.get("head_sha") == old_tip, (rc, err))
            # the head moving between the view and the diff is refused
            shutil.rmtree(sdir, ignore_errors=True)
            globals()["_pr_view"] = seq_view([old_tip, new_tip], branch="no-such-branch")
            rc, out, err = run("prepare", "7")
            check("stale head: a head that moves while preparing is refused, nothing written",
                  rc == 1 and "changed from" in err and not os.path.exists(sdir), (rc, err))
        finally:
            globals()["_pr_view"] = real_view
            globals()["_sleep"], globals()["_clock"] = real_sleep, real_mono
            for k in [k for k in os.environ if k.startswith("GIT_")]:
                del os.environ[k]
            os.environ.update(real_git_env)
            os.chdir(repo)

        # ---- nits (every gh and git call is faked)
        class FakeGh:
            def __init__(self, comments, merged, issues=(), sweep_state="MERGED"):
                self.comments, self.merged, self.issues = comments, merged, list(issues)
                self.sweep_state, self.posted = sweep_state, []
                self.sweep_title = "Nit sweep"

            def run(self, args, cwd):
                if args[:2] == ["repo", "view"]:
                    return "example/proj\n"
                if args[:2] == ["api", "user"]:
                    return "reviewer-bot\n"
                if args[:2] == ["pr", "comment"]:
                    self.posted.append((int(args[2]), open(args[args.index("--body-file") + 1]).read()))
                    return ""
                raise wt.GhError("fake gh: unhandled %s" % (args,))

            def json(self, args, cwd):
                if args[:2] == ["api", "--paginate"] and "/issues/comments" in args[2]:
                    return self.comments
                if args[:2] == ["api", "--paginate"] and "/issues?" in args[2]:
                    return self.issues
                if args[:2] == ["pr", "list"]:
                    return self.merged
                if args[:2] == ["pr", "view"]:
                    return {"number": int(args[2]), "state": self.sweep_state,
                        "title": self.sweep_title}
                raise wt.GhError("fake gh: unhandled %s" % (args,))

        def nc(cid, pr, login, body, day="2026-12-16"):
            ts = "%sT%02d:00:00Z" % (day, cid % 24)
            return {"id": cid, "created_at": ts, "updated_at": ts, "user": {"login": login},
                    "issue_url": "https://api.github.com/repos/example/proj/issues/%d" % pr,
                    "html_url": "https://github.com/example/proj/pull/%d#issuecomment-%d" % (pr, cid),
                    "body": body}

        def ap(cid, pr, nb, login="reviewer-bot", day="2026-12-16"):
            return nc(cid, pr, login, wt.verdict_line(wt.APPROVE, "c" * 40) + "\n\nfindings\n" + nb, day)

        def mk(cid, pr, sweep, login="reviewer-bot", day="2026-12-16"):
            return nc(cid, pr, login, "%s%d\nfixed N1\n" % (wt.NITS_MARKER_PREFIX, sweep), day)

        def mpr(n, files=("bin/a.py",)):
            return {"number": n, "title": "PR %d" % n, "mergedAt": "2026-12-16T00:00:00Z",
                    "mergeCommit": {"oid": "m%d" % n}, "files": [{"path": f} for f in files]}

        nb2 = "\n## Non-blocking\n\nN1. `x = 1` in bin/a.py is dead.\nN2. a typo.\n\n## Other\nz\n"
        cs = [ap(1, 10, nb2), ap(2, 11, nb2), mk(3, 11, 99), ap(4, 12, nb2), mk(5, 12, 99),
              ap(6, 12, nb2, day="2026-12-17"), ap(7, 13, nb2, login="someone-else"),
              mk(8, 14, 98, login="someone-else"), ap(9, 14, nb2),
              ap(10, 15, "\n## Non-blocking\n\nnone\n"), ap(11, 16, "\nplain finding\n"),
              nc(12, 17, "reviewer-bot", wt.NITS_SWEEP_LINE + "\n"), ap(13, 17, nb2),
              ap(14, 18, nb2, day="2026-12-01")]
        items, nonec, notes = find_unswept(cs, "reviewer-bot", [mpr(n) for n in range(10, 19)], NITS_SINCE)
        got = [i["number"] for i in items]
        check("nits: unmarked APPROVE listed", 10 in got, got)
        check("nits: a newer own marker unlists it", 11 not in got, got)
        check("nits: a marker OLDER than a later APPROVE lists it again", 12 in got, got)
        check("nits: another login's verdict and marker are ignored", 13 not in got and 14 in got, got)
        check("nits: `none` is skipped and counted", 15 not in got and nonec == 1, (got, nonec))
        check("nits: a missing heading falls back to the whole body",
              [i for i in items if i["number"] == 16][0]["section"] is None, items)
        check("nits: a sweep PR is never listed", 17 not in got, got)
        check("nits: a verdict older than --since is not read", 18 not in got, got)
        early, late = ap(30, 21, nb2), ap(31, 22, nb2)
        early["created_at"] = early["updated_at"] = "2026-12-15T18:00:00Z"
        late["created_at"] = late["updated_at"] = "2026-12-15T19:00:00Z"
        tgot = [i["number"] for i in find_unswept([early, late], "reviewer-bot", [mpr(21), mpr(22)],
                                                  "2026-12-15T18:42:49Z")[0]]
        check("nits: a timestamp --since cuts within the day", tgot == [22], tgot)
        dgot = [i["number"] for i in find_unswept([early, late], "reviewer-bot", [mpr(21), mpr(22)],
                                                  "2026-12-15")[0]]
        check("nits: a date --since keeps the whole day", dgot == [21, 22], dgot)
        check("nits: --since takes a date or a UTC timestamp",
              _check_since("2026-12-15") == "2026-12-15"
              and _check_since("2026-12-15T18:42:49Z") == "2026-12-15T18:42:49Z", "")
        try:
            _check_since("2026-12-15 18:42")
            bad = False
        except wt.Die:
            bad = True
        check("nits: a malformed --since is refused", bad, "")
        it10 = [i for i in items if i["number"] == 10][0]
        check("nits: the section is verbatim and numbered",
              it10["ids"] == ["N1", "N2"] and "typo" in it10["section"] and "## Other" not in it10["section"],
              it10)
        ed = ap(20, 10, nb2)
        ed["updated_at"] = "2026-12-18T00:00:00Z"
        _, _, notes = find_unswept([ed], "reviewer-bot", [mpr(10)], NITS_SINCE)
        check("nits: an edited verdict is skipped with a note", len(notes) == 1 and "edited" in notes[0], notes)
        # the gate and the round counter never see a marker
        base = [ap(1, 7, "")]
        base[0]["body"] = wt.verdict_line(wt.APPROVE, "d" * 40) + "\n\nok"
        withm = base + [mk(2, 7, 99), nc(3, 7, "reviewer-bot", wt.NITS_SWEEP_LINE + "\n")]
        check("nits: markers change neither check_gate nor count_rounds",
              wt.check_gate(base, "reviewer-bot", "d" * 40) == wt.check_gate(withm, "reviewer-bot", "d" * 40)
              and count_rounds(base, "reviewer-bot") == count_rounds(withm, "reviewer-bot")
              and wt.parse_verdict(withm[1]["body"]) is None and last_review_point(
                  withm, "reviewer-bot", "e" * 40) == last_review_point(base, "reviewer-bot", "e" * 40))
        # stale hints
        def fgit(*a):
            if a[:2] == ("rev-parse", "--verify"):
                return 0, "x\n"
            if a[0] == "cat-file":
                return (1, "") if a[2].endswith("gone.py") else (0, "")
            if a[0] == "log":
                return 0, ("abc\n" if a[-1].endswith("moved.py") else "")
            return 1, ""
        hi = {"files": ["gone.py", "moved.py", "same.py"], "merge": "m1"}
        h = dict(stale_hints(hi, fgit))
        check("nits: stale hints (gone / changed / unchanged left out)",
              "dropped, stale" in h.get("gone.py", "") and "changed since merge" in h.get("moved.py", "")
              and "same.py" not in h, h)
        check("nits: no origin/main says so", "origin/main" in stale_hints(hi, lambda *a: (1, ""))[0][1])
        tr = tracking_lines([
            {"number": 5, "title": TRACKING_TITLE + " (2)", "user": {"login": "reviewer-bot"},
             "body": "- [ ] open one\n- [x] done\n* [ ] open two\n"},
            {"number": 6, "title": TRACKING_TITLE, "user": {"login": "someone-else"}, "body": "- [ ] x"},
            {"number": 7, "title": "other", "user": {"login": "reviewer-bot"}, "body": "- [ ] x"}], "reviewer-bot")
        check("nits: tracking issue unticked lines only", len(tr) == 1 and len(tr[0][1]) == 2, tr)
        # nits list end to end
        fgh = FakeGh(cs, [mpr(n) for n in range(10, 19)], issues=[
            {"number": 5, "title": TRACKING_TITLE, "user": {"login": "reviewer-bot"}, "body": "- [ ] one\n"}])
        outf = os.path.join(T, "nits.md")
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            rc = cmd_nits_list(argparse.Namespace(since=None, out=outf), wt.load_cfg(), gh=fgh, git=fgit)
        md = open(outf).read() if os.path.exists(outf) else ""
        check("nits list: writes the file and the final count line",
              rc == 0 and "4 unswept PRs, 7 nits, 1 tracking lines" in o.getvalue() and "## PR #10: PR 10" in md
              and "No `## Non-blocking` heading" in md and "- [ ] one" in md, (rc, o.getvalue(), e.getvalue()))
        # nits mark
        def mark(lines, sweep=99, state="MERGED", dry=False, title="Nit sweep: 12/16", comments=cs,
                 prs=range(10, 19)):
            f = os.path.join(T, "disp.txt")
            with open(f, "w") as fh:
                fh.write(lines)
            g = FakeGh(comments, [mpr(n) for n in prs], sweep_state=state)
            g.sweep_title = title
            o, e = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                try:
                    rc = cmd_nits_mark(argparse.Namespace(sweep_pr=sweep, dispositions=f, since=None,
                                                          dry_run=dry), wt.load_cfg(), gh=g)
                except wt.Die as exc:
                    rc = exc.code
                    e.write(exc.msg)
            return rc, o.getvalue(), e.getvalue(), g
        rc, o, e, g = mark("10 N1 fixed\n10 N2 dropped stale: file deleted\n16 all fixed\n", state="OPEN")
        check("nits mark: refuses an unmerged sweep PR", rc == 1 and "not merged" in e and not g.posted, (rc, e))
        rc, o, e, g = mark("10 N1 fixed\n10 N2 dropped r\n", title="Fix the widget")
        check("nits mark: refuses a merged PR with another title", rc == 1 and "Nit sweep" in e
              and not g.posted, (rc, e))
        rc, o, e, g = mark("11 N1 fixed\n")
        check("nits mark: unknown-PR refusal names --since", rc == 1 and "--since" in e, (rc, e))
        fb = "\n## Non-blocking\n\nN1. quotes:\n```\n## Sweeping nits\n```\nN2. two\nN3. three\n\n## Other\nz\n"
        sec = nit_section(fb)
        check("nits: a fenced heading mid-section does not truncate",
              nit_ids(sec) == ["N1", "N2", "N3"], (sec, nit_ids(sec)))
        fb2 = "\n```\n## Non-blocking\nnone\n```\n\n## Non-blocking\n\nN1. real\n"
        check("nits: a fenced earlier heading does not win",
              nit_ids(nit_section(fb2)) == ["N1"] and not _is_none(nit_section(fb2)), nit_section(fb2))
        fb3 = "## Non-blocking\n\nN1. a\n~~~~\nN9. quoted\n~~~\nstill fenced\n~~~~\nN2. b\n"
        check("nits: a fenced N9 line is not an id", nit_ids(nit_section(fb3)) == ["N1", "N2"],
              nit_ids(nit_section(fb3)))
        rc, o, e, g = mark("10 N1 fixed\n10 N2 fixed extra\n")
        check("nits mark: refuses a malformed line, posts nothing", rc == 1 and "takes none" in e and not g.posted, (rc, e))
        rc, o, e, g = mark("10 N1 fixed\nbogus line\n")
        check("nits mark: refuses a malformed line", rc == 1 and "malformed" in e and not g.posted, (rc, e))
        rc, o, e, g = mark("10 N1 fixed\n")
        check("nits mark: refuses an undisposed nit", rc == 1 and "N2" in e and not g.posted, (rc, e))
        rc, o, e, g = mark("10 all fixed\n10 N1 fixed\n")
        check("nits mark: refuses `all` mixed with numbered lines", rc == 1 and not g.posted, (rc, e))
        rc, o, e, g = mark("11 N1 fixed\n")
        check("nits mark: refuses a PR that is not unswept", rc == 1 and "not in the unswept" in e, (rc, e))
        rc, o, e, g = mark("10 N1 fixed\n10 N2 dropped stale: file deleted\n16 all fixed\n", dry=True)
        check("nits mark: dry run prints the markers and posts nothing",
              rc == 0 and not g.posted and "Review nits: swept in #99" in o and "fixed N1; dropped N2 (stale: file deleted)" in o
              and wt.NITS_SWEEP_LINE in o and "fixed all" in o, (rc, o, e))
        rc, o, e, g = mark("10 N1 fixed\n10 N2 dropped stale: file deleted\n16 all fixed\n")
        posted = dict(g.posted)
        check("nits mark: posts one marker per source PR plus the sweep PR",
              rc == 0 and sorted(posted) == [10, 16, 99]
              and posted[10].splitlines()[0] == "Review nits: swept in #99"
              and posted[99].strip() == wt.NITS_SWEEP_LINE, (rc, g.posted, e))
        # an empty file: every nit of the sweep came from the tracking issue
        own = [ap(90, 99, nb2)]
        rc, o, e, g = mark("\n", comments=own, prs=[99])
        check("nits mark: an empty file marks only the sweep PR",
              rc == 0 and [(int(n), b.strip()) for n, b in g.posted] == [(99, wt.NITS_SWEEP_LINE)], (rc, g.posted, e))
        rc, o, e, g = mark("", comments=own, prs=[99], dry=True)
        check("nits mark: an empty file, dry run posts nothing",
              rc == 0 and not g.posted and "#99" in o and wt.NITS_SWEEP_LINE in o, (rc, o, e))
        rc, o, e, g = mark("", comments=cs + own, prs=list(range(10, 19)) + [99])
        check("nits mark: an empty file is refused while other PRs are unswept, naming them",
              rc == 1 and "still unswept" in e and "#10" in e and "#16" in e and "#99" not in e and not g.posted, (rc, e))
        marked = own + [nc(91, 99, "reviewer-bot", wt.NITS_SWEEP_LINE + "\n")]
        rc, o, e, g = mark("", comments=marked, prs=[99])
        check("nits mark: an empty file never marks the sweep PR twice",
              rc == 1 and "nothing to mark" in e and not g.posted, (rc, e))
        rc, o, e, g = mark("", comments=own, prs=[99], state="OPEN")
        check("nits mark: an empty file still needs a merged sweep PR", rc == 1 and "not merged" in e and not g.posted, (rc, e))
        rc, o, e, g = mark("", comments=own, prs=[99], title="Fix the widget")
        check("nits mark: an empty file still needs the sweep title", rc == 1 and "Nit sweep" in e and not g.posted, (rc, e))

    BINDIR = saved_bindir
    os.chdir(saved_cwd)
    os.environ.clear()
    os.environ.update(saved_env)
    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
