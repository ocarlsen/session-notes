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

## Delegation
- A build the user ordered may be delegated: the session plans and runs the checks, a builder
  sub-agent writes the bulk of the code, and a reviewer with fresh context tries to refute it
  (Review, below). By default the builder is a cheaper model and the reviewer of code a stronger
  one; `[models]` sets both.
- Brief a builder like a peer: the goal, the files, what is ruled out, and the acceptance check.
  Existing tests, fixtures, canaries and guard files are read-only for the builder: if one blocks
  it, it reports to the session instead of changing it to get green.
- Models come from config `[models]`, never from a rule or from memory. `$SESSION_NOTES` is the
  session-notes checkout. Builder: `python3 $SESSION_NOTES/bin/notes_config.py --model builder`
  prints `builder: model=<m> effort=<e> (agent=<a>)`. Reviewer:
  `python3 $SESSION_NOTES/bin/review.py prepare <PR>` prints the tier, model and effort. Check
  that `(agent=...)` names the agent you are running in (if not, set `SESSION_NOTES_AGENT`;
  `notes_config.py` also takes `--agent`), then spawn exactly what was printed,
  passing the model and effort on every sub-agent call: a Codex `spawn_agent` child runs at
  effort LOW unless its call sets one.
- Effort is what `[models]` says (medium by default). Go higher only when the user asks.
- Codex sub-agents: `spawn_agent` with the model and effort on the call, or
  `codex --no-daemon exec -m <model> -c 'model_reasoning_effort="<effort>"'` (`--no-daemon` goes
  before `exec`). `install.sh --codex` creates the profiles `codex -p build` and `codex -p review`
  from `[models]` only when they are missing and never overwrites them, so a profile can lag the
  config; the printed line wins over a profile.

## Review
The full contract (Review contract, below in this block or imported next to this file) is the
reference. In short: the reviewer gets fresh context and the
test-edit check output first, tries to REFUTE the change, quotes code for every finding, and ends
with APPROVE or CHANGES as a PR comment. At most 2 fix rounds. On APPROVE the session asks
the user `merge #N in owner/repo?` (one PR per question; the question always names the repo) and merges only after the user says yes in this session; a request to review is never an order to build or merge. Anything after the yes is an instruction to follow before merging, and a retraction cancels the merge.
