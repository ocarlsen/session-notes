# Workflow pack (session-notes)

This pack loads only when the config sets `[workflow] enabled = true`.

## Check the premise before building
- Before implementation-scale work, verify the request's claims against the code: does the bug,
  file, flag or behavior it describes actually exist as described?
- If the premise looks wrong or the spec is ambiguous, stop and ask the user. Do not build around
  a guess.

## Every change goes through a worktree and a PR
- Never edit tracked files on a repo's default branch. Start with `wt new <name>`: it cuts a
  branch and a worktree off the up-to-date default branch.
- A change that will take several PRs (a build, fix rounds, nit follow-ups) gets a long-lived
  feature branch: `wt feature <name>` creates `feat/<name>` off the default branch, and every PR
  for it is cut with `wt new <n> --base feat/<name>` and merges into that branch, each with its own
  review verdict and the user's yes. When the feature is done, `wt feature-pr <name>` opens one
  final PR into the default branch. A one-off small fix with no follow-ups goes straight to the
  default branch.
- `wt pr` opens the pull request. `wt merge` merges it, then removes its worktree and local
  branch in the same step; it refuses without a recorded APPROVE verdict on the PR.
- Leave stragglers to `wt gc`, which the user runs when offered. It is never a scheduled job.
- Commit and push only when asked, or when a build the user ordered calls for it.

## Review
The full contract (Review contract, below in this block or imported next to this file) is the
reference. In short: the reviewer gets fresh context and the
test-edit check output first, tries to REFUTE the change, quotes code for every finding, and ends
with APPROVE or CHANGES as a PR comment. At most 2 fix rounds. On APPROVE the session asks
the user `merge #N in owner/repo?` (one PR per question; the question always names the repo) and merges only on their yes: `wt merge` refuses without it. Anything after the yes is an instruction to follow before merging, and a retraction cancels the merge.
