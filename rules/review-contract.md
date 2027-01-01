# Review contract (session-notes)

How a change gets reviewed before it merges. The flow is: a cheap builder writes it, the
session runs its own checks, then an expensive reviewer with fresh context tries to break it.

## Before the reviewer starts
1. The session runs the repo's checks (tests, leak scan, linters) and they pass. For a PR from a
   fork (`isCrossRepository`), neither the session nor the reviewer runs the PR's code: tests,
   `conftest.py`, make targets and scripts would all execute a stranger's code on the maintainer's
   machine. The test results come from the PR's CI, and the verdict states that the suite was not
   run because it is a fork PR.
2. The session runs the test-edit check (a scan of the diff for edits to tests, fixtures and
   guard files) on the PR diff and puts its output FIRST in the
   reviewer's prompt. A change that edits the tests, fixtures or guards that would catch it is the
   first thing the reviewer looks at.
3. The reviewer gets the diff, the spec it implements and the repo, not the session's opinion of
   the change. Fresh context means no builder transcript and no "this looks done".

## What the reviewer does
- REFUTE, do not grade. The job is to find the input, state or sequence that makes the change
  wrong, not to score it.
- Quote the code for every finding: file, line, and the lines themselves. A finding with no quote
  is not a finding.
- Each finding says what goes wrong and how to trigger it, and whether it blocks.
- End with exactly one verdict: APPROVE (nothing blocking) or CHANGES (at least one blocking
  finding).

## Recording the verdict
The verdict is a comment on the PR, so it outlives the session. Its first line is exactly one of:

    Review verdict: APPROVE <full 40-character head sha>
    Review verdict: CHANGES <full 40-character head sha>

followed by the findings. The sha is the PR head commit the reviewer read.

`wt merge` refuses unless the NEWEST verdict comment posted by the configured GitHub account is
APPROVE and its sha equals the PR's current head sha. So any push after an approval needs a fresh
review (a sha cannot be backdated the way a commit time can), and a verdict from any other account
is ignored (on a public repo anyone can comment). A verdict comment that was edited after it was
posted is refused too, and it keeps blocking the merge until it is deleted: post a new comment
instead of editing one. The marker strings are defined once, in `bin/wt.py`; this file quotes
them.

## Fix rounds
- CHANGES goes back to the builder with the quoted findings. At most 2 fix rounds.
- If a round finds defects in the previous round's fix, stop and report to the user instead of
  starting a third round: the scope is growing, not converging.
- Non-blocking nits stay in the verdict comment, under `## Non-blocking`. They get an issue or a
  follow-up PR only when the user asks. A nit sweep (`review.py nits list`, one PR titled `Nit
  sweep`, then `review.py nits mark`) fixes or drops them in a batch; see the review skill.

## The final feature PR
A feature branch `feat/<name>` collects PRs that were each reviewed and approved. The final PR
that merges it into the default branch is reviewed like any other (verdict at the head sha, CI,
the user's yes), but the reviewer's question is narrower: is the combined diff exactly the
already-approved sub-PRs plus any conflict fixes? `wt feature-pr` checks each sub-PR's verdict with
the same gate `wt merge` uses and puts the ones that pass (with their approved head shas) in the PR
body. Everything else is listed under "NOT verified": sub-PRs that fail the check (no verdict, CHANGES,
a stale sha; how the PR was merged does not matter, only the verdict at its head sha) and commits no verified sub-PR produced. The reviewer
checks the lists against the diff and reviews every NOT verified item as new code. A feature branch
that absorbed unreviewed commits is a CHANGES. The body describes the branch tip named in it; if
the branch moves, rerun `wt feature-pr` to refresh it.

## Merging
Bring the branch up to date with the default branch using `wt sync` (it merges the base and pushes
without a force-push; a rebase also works; a fork PR is updated by its contributor instead) and run the checks BEFORE asking for review, so the
approved sha is the one that merges. On that APPROVE the session ends its
reply with a question naming exactly one PR and its repo, `merge #N in owner/repo?`, and runs `wt merge` only after the user
answers yes (or types `merge #N in owner/repo`); anything after the yes is an instruction the session follows before merging, and a retraction cancels the merge. Merge only after the user says yes in this session; a request to review is never an order to
build or merge. An APPROVE alone authorizes nothing, and a session that merges without the user's yes
is outside the contract. `wt merge` does not refuse a merge with no recorded yes (audit mode): it
merges and writes a "merged without a recorded yes" line to the live log, so a misread merge shows up. A failing or pending CI check also blocks `wt merge`. If the default branch moves
and a rebase is needed after the verdict, the head sha changes and the change needs a fresh
verdict from the reviewer. The session posts only the verdict the reviewer returned, never one
of its own. Anything whose acceptance needs a live run the user types (for example a Codex
change checked in the Codex CLI) waits for that run.
