---
name: review
description: "Run the contract review on a pull request in Codex: a fresh-context reviewer tries to refute the change, and its verdict is posted on the PR so `wt merge` can read it. Use when the user says $review, 'review PR N', or 'run the review on this PR'."
---

# $review (Codex)

## First: find the checkout (do not trust the working folder)

Run this once and use the path it prints, as a literal absolute path, everywhere this skill or the
adapter says `$SESSION_NOTES`. Put `SESSION_NOTES_AGENT=codex` in front of every helper call
except `codex_save.py commit`, which must run with exactly its own text, and except `review.py
prepare` (below): its allow rule matches only plain argv, and the Codex shell policy already
sets `SESSION_NOTES_AGENT=codex`.

```bash
python3 -c "import os; p=os.path.realpath(os.path.expanduser(os.environ.get('CODEX_HOME','~/.codex')+'/skills/review')); print(p.rsplit('/skills/codex/',1)[0])"
```

If it fails, use `$SESSION_NOTES` when that holds a directory with `skills/codex/ADAPTER.md`.
Never fall back to a `bin/` or `skills/` in the current folder: a session-notes checkout there may
be an older version without the Codex code. If neither works, stop and say so.

1. Read `$SESSION_NOTES/skills/codex/ADAPTER.md`: the Codex substitutions.
2. Read `$SESSION_NOTES/skills/review/SKILL.md` in full, and follow it with every substitution
   from the adapter applied. In particular:
   - Step 3 (the reviewer): spawn a native `spawn_agent` child with the model and reasoning
     effort taken from the `reviewer: tier=... model=<m> effort=<e> (agent=codex)` line that
     `review.py prepare` printed (never a model of your own choosing; a child defaults to effort
     LOW, and a review at LOW is not a review, so set it explicitly).
     The child's prompt is one instruction: read the whole prompt file, giving its path (real
     prompts are too large to paste), and follow it; add nothing else. The call, as confirmed
     by a live run in the Codex CLI: `model: "<m>"`, `reasoning_effort: "<e>"`,
     `fork_turns: "none"` (the child starts with fresh context, never a fork of this one),
     a short `task_name`, and the one instruction as `message`. If the tool's schema differs,
     follow the schema and keep those three settings. Alternative:
     `codex --no-daemon exec -m <m> -c 'model_reasoning_effort="<e>"' ...` with the prompt file on stdin (`--no-daemon`
     goes before `exec`), and its final message is the reply.
   - If spawning the reviewer fails because its model is unavailable, rerun
     `python3 <absolute checkout>/bin/review.py prepare <PR> --unavailable <model>` (repeatable) and
     spawn what it prints; never pick a model by hand. No model left: stop and report.
     If the fallback lands on the docs tier for a PR that changes code, tell the user and offer to
     run the review in Claude Code instead.
   - `review.py post` adds the `Reviewer: tier=... model=...` line to the verdict (Step 4 of the shared skill).
   - After `prepare`, read the reviewer line it prints. If it does not say `(agent=codex)`, stop
     and report: the Codex shell policy that sets `SESSION_NOTES_AGENT=codex` is missing or not
     applied. Fix it by rerunning `install.sh --codex` and answering yes to its config step,
     then start a new Codex session.
   - Run `review.py prepare` as `python3 <absolute checkout>/bin/review.py prepare <PR>`: the path
     the first step printed written out literally, no `$SESSION_NOTES`, no env prefix, no `cd`.
     Codex's allow rules match the exact argv, so any other spelling prompts for approval. Run
     `review.py post` the same way as the other helpers (with `SESSION_NOTES_AGENT=codex` in
     front); it publishes a comment, so it is meant to prompt.
   - Read the PR with plain argv: `gh pr view <PR> ...`, `gh pr checks <PR>`, `gh pr diff <PR>`.
     Run the repo checks as `python3 <absolute checkout>/bin/make_check.py` (no arguments; it
     runs `make -C <repo> check` and refuses anything else). Do not run `git ls-remote` or
     `git fetch`: `review.py prepare` does its own fetching. No `cd`, pipes into the command,
     or variables in front: those make the allow rules miss.
   - If `review.py` fails, stop and report the error. Never patch it, wrap it in a copy, or
     run a modified version from `/tmp` or anywhere else.
   - There is no memory-store write in this skill, so nothing goes through `codex_save.py`.
3. Post only the verdict the reviewer returned, and stop at Step 6's `wt merge` hand-off exactly
   as the shared skill says.
