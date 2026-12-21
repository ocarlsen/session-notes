---
name: review
description: "Run the contract review on a pull request in Codex: a fresh-context reviewer tries to refute the change, and its verdict is posted on the PR so `wt merge` can read it. Use when the user says $review, 'review PR N', or 'run the review on this PR'. Also covers the nit sweep (the review skill's 'Sweeping nits' section): 'nit sweep', 'sweep the nits'."
---

# $review (Codex)

## First: find the checkout (do not trust the working folder)

Run this once and use the path it prints, as a literal absolute path, everywhere this skill or the
adapter says `$SESSION_NOTES`. Put `SESSION_NOTES_AGENT=codex` in front of every helper call
except `codex_save.py commit`, which must run with exactly its own text, and `make_check.py`,
whose allow rule an env prefix would stop matching.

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
     `SESSION_NOTES_AGENT=codex python3 <absolute checkout>/bin/review.py prepare <PR> --unavailable <model>` (repeatable) and
     spawn what it prints; never pick a model by hand. No model left: stop and report.
     If the fallback lands on the docs tier for a PR that changes code, tell the user and offer to
     run the review in Claude Code instead.
   - `review.py post` adds the `Reviewer: tier=... model=...` line to the verdict (Step 4 of the shared skill).
   - After `prepare`, read the reviewer line it prints. If it does not say `(agent=codex)`, stop
     and report: the Codex shell policy that sets `SESSION_NOTES_AGENT=codex` is missing or not
     applied. Fix it by rerunning `install.sh --codex` and answering yes to its config step,
     then start a new Codex session.
   - Write every `review.py` call with the absolute checkout path the first step printed, never
     `$SESSION_NOTES` or `cd`, and keep `SESSION_NOTES_AGENT=codex` in front. Codex asks for
     approval on `review.py prepare` and `review.py post`; answer `y` (Yes, proceed), never `p`.
   - For a fork PR (Step 1's `isCrossRepository` check prints `true`), run no checks at all.
     Otherwise run the repo checks as `python3 <absolute checkout>/bin/make_check.py` (no prefix, no arguments; it
     runs `make -C <repo> check` and refuses anything else). Unless the user opted in to the
     `make_check.py` rule, its first run fails inside the sandbox (a self-test opens a loopback
     socket) and Codex asks to rerun it outside: that first failure is not a check failure. Do not run `git ls-remote` or
     `git fetch` as a review step: `review.py prepare` fetches itself.
   - If `review.py` fails, stop and report the error. Never patch it, wrap it in a copy, or
     run a modified version from `/tmp` or anywhere else.
   - There is no memory-store write in this skill, so nothing goes through `codex_save.py`.
3. Post only the verdict the reviewer returned, and stop at Step 6's `wt merge` hand-off exactly
   as the shared skill says.
