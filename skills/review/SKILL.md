---
name: review
description: "Run the contract review on a pull request: a fresh-context reviewer tries to refute the change, and its verdict is posted on the PR so `wt merge` can read it. Use when the user says 'review PR N', '/review <PR>', or 'run the review on this PR'. Also covers the nit sweep (its 'Sweeping nits' section): 'nit sweep', 'sweep the nits', 'fix the leftover review nits'."
---

# /review: refute a PR, record the verdict

Implements `rules/review-contract.md`. The reviewer is a fresh sub-agent that gets the diff, the spec
and the repo, never your opinion of the change. The verdict is a PR comment, so it outlives this
session and `wt merge` can check it.

`$SESSION_NOTES` below is the session-notes checkout (set by `install.sh`). Run every command from
inside a checkout of the PR's repo.

If `review.py` (or a helper it imports) fails, stop and report the command and its error to the
user. Never patch it, wrap it or work around it to get past the failure: a review that ran
through modified tooling is not the contract review.

## Step 1: checks pass, and the branch is rebased

First run `gh pr view <PR> --json isCrossRepository -q .isCrossRepository`. If it prints `true`,
the PR comes from a fork: do not run its code. That means no tests, no `conftest.py` or anything it
imports, no make targets, scripts, builds or installs, because each one executes a stranger's
unreviewed code on this machine. Read the PR and its diff only, take the test results from its CI
(`gh pr checks <PR>`), and if it has no CI, tell the user there are no test results at all. Skip the
rest of this step and go to Step 2: `prepare` tells the reviewer the same, and `post` refuses a fork
verdict that does not say the suite was not run.

Otherwise, run the repo's checks (`make check`, or the repo's equivalent) and get them green. Rebase the
branch onto the default branch first and push, so the sha that gets approved is the sha that
merges. Do not start a review with failing checks.

## Step 2: prepare

```bash
python3 $SESSION_NOTES/bin/review.py prepare <PR>
```

Its first output line is `reviewer: tier=<docs|small|large> model=<m> effort=<e> (agent=<a>)`,
followed by `reason: ...`: `prepare` picked the reviewer tier from the PR's file list and the
`[models]` config. Use exactly that model and effort in Step 3; do not choose a reviewer yourself.
It then prints the prompt path, the head sha and the review round. The prompt has the test-edit check
output first, then the contract, the reviewer's instructions, the PR title and body as the spec,
the repo path and sha, and the diff.

From round 2 on, `prepare` also runs the test-edit check on the range since the last reviewed
head (the sha in the newest of your own verdict comments at another sha; no own verdict means
no section),
under the sub-heading "Since the last reviewed head <sha>" in the first section, and names that
prior verdict comment's URL so the reviewer can check whether the fix introduced defects. If git
cannot produce that range, it warns and says so in that sub-heading; it never fails.

If it prints `LAST REVIEW`, both fix rounds are used and this is the last review the contract
allows. If it prints `LIMIT REACHED`, stop and report to the user instead of starting another
round. `post CHANGES` prints the same stop line when it brings the CHANGES count past the limit.

## Step 3: spawn the reviewer

Use the Agent tool with `model` and `effort` set explicitly to the `model=` and `effort=` values
of the `reviewer:` line `prepare` printed (never a model of your own choosing, never the default
effort). The prompt is one instruction: read the whole
prompt file, giving its path (real prompts are too large to paste), and follow it. Add nothing
else: no summary of the change, no "this looks done", no builder transcript.

If spawning the reviewer fails because its model is unavailable (a usage cap), rerun
`review.py prepare <PR> --unavailable <model>` (repeat the flag for each unavailable model) and
spawn what it prints now: it steps the tier down large -> small -> docs to the first model not
listed and says so on the `reason:` line. Never pick a model by hand. If it refuses because no
model is left, stop and report that to the user.

## Step 4: post exactly what the reviewer returned

Write the reviewer's reply, verbatim, to a file. Its last line is `VERDICT: APPROVE` or
`VERDICT: CHANGES`. Then:

```bash
python3 $SESSION_NOTES/bin/review.py post <PR> <APPROVE|CHANGES> --body-file <file>
```

`post` adds the first findings line `Reviewer: tier=<t> model=<m> effort=<e>` (plus
` (fallback: <m> unavailable)` after a fallback) from the prepare step's meta.json (leave the reviewer's own text and its final `VERDICT:` line untouched). The
comment's first line, `Review verdict: ...`, is written by `post` and never changes.
Post only the verdict the reviewer returned, never one of your own. `post` refuses when the PR head
moved since `prepare` (run `prepare` again and review the new head), when `prepare` was never run,
when the body is empty, or when the body's final line disagrees with the verdict. Add `--dry-run`
to see the comment without posting.

## Step 5: CHANGES

Hand the quoted findings to the builder. At most 2 fix rounds. If a round finds defects in the
previous round's fix, stop and report to the user: the scope is growing, not converging. After a
fix: checks, rebase, push, then back to Step 2 (the new head needs a fresh verdict).

## Step 6: APPROVE

`wt merge` reads the verdict: it merges only when the newest verdict by the configured account is
APPROVE at the PR's current head sha and no CI check is failing or pending. It does not refuse a
merge for a missing yes (audit mode): it merges and logs `merged without a recorded yes`, so the
yes is on you. End your reply with a final sentence that is the ask, naming exactly one PR and its repo,
`merge #N in owner/repo?` (always name the repo), then wait: the user
answers yes (or types `merge #N in owner/repo`) and only then do you run `wt merge`. Never run it on the
strength of the APPROVE alone, and never post or edit the grant yourself (the file is protected).

## Sweeping nits

Non-blocking findings stay in the verdict comment under `## Non-blocking` (numbered N1, N2, ...). A
nit sweep fixes or drops them in one batch, when the user asks for one:

1. `python3 $SESSION_NOTES/bin/review.py nits list` writes a markdown file (it prints the path and a
   count line): one section per merged PR whose newest own APPROVE has no nit marker after it, the
   nits verbatim, a stale hint per touched file, and the unticked lines of the open `Leftover review
   nits` issue. `--since DATE` (a date or a UTC timestamp) reads older verdicts (default: the first
   verdict written in this format).
2. `/walkthrough <file>`. Its Step 1b checks that each quoted line still exists; a nit whose code is
   gone is dropped with the reason.
3. One worktree and one PR titled `Nit sweep`. Its body lists every nit verbatim with its
   disposition (`fixed` or `dropped <reason>`): the body is the reviewer's spec.
   When the sweep is large, split the fixes across parallel builders by file, no file going to two
   builders. It is still one worktree and one PR.
4. The normal review (Steps 1 to 6). Blocking findings on the sweep PR get the usual 2 fix rounds.
5. After the user's yes and `wt merge`, write the dispositions file (one line per nit: `<PR> N<k>
   fixed` or `<PR> N<k> dropped <reason>`; `<PR> all fixed|dropped <reason>` for a verdict with no
   numbered nits) and run `review.py nits mark <sweepPR> --dispositions FILE` (`--dry-run` first
   shows the comments). It refuses unless the sweep PR is merged and every nit of every listed PR
   is disposed, then posts one marker comment per source PR and one on the sweep PR. When every nit
   came from the tracking issue, pass an empty file: it marks only the sweep PR. The merge gate
   ignores these comments.
