---
name: nit-sweep
description: "Sweep the non-blocking review nits left in merged PRs' verdict comments: list them, walk them, fix or drop them in one 'Nit sweep' PR, then mark them swept. Use when the user says $nit-sweep, 'nit sweep', 'sweep the nits', 'fix the leftover review nits'."
---

# $nit-sweep (Codex)

## First: find the checkout (do not trust the working folder)

Run this once and use the path it prints, as a literal absolute path, everywhere this skill or the
adapter says `$SESSION_NOTES`. Put `SESSION_NOTES_AGENT=codex` in front of every helper call.

```bash
python3 -c "import os; p=os.path.realpath(os.path.expanduser(os.environ.get('CODEX_HOME','~/.codex')+'/skills/nit-sweep')); print(p.rsplit('/skills/codex/',1)[0])"
```

If it fails, use `$SESSION_NOTES` when that holds a directory with `skills/codex/ADAPTER.md`.
Never fall back to a `bin/` or `skills/` in the current folder. If neither works, stop and say so.

1. Read `$SESSION_NOTES/skills/codex/ADAPTER.md`: the Codex substitutions.
2. Read `$SESSION_NOTES/skills/codex/review/SKILL.md` and follow it for the review of the sweep PR.
3. Read `$SESSION_NOTES/skills/nit-sweep/SKILL.md` and follow it with every substitution from the
   adapter applied: its steps are the "Sweeping nits" section of `$SESSION_NOTES/skills/review/SKILL.md`,
   starting with `review.py nits list` (it calls `gh`, so run it outside the sandbox) and using
   `$walkthrough` for the walk.
