---
name: nit-sweep
description: "Sweep the non-blocking review nits left in merged PRs' verdict comments: list them, walk them, fix or drop them in one 'Nit sweep' PR, then mark them swept. Use when the user says '/nit-sweep', 'nit sweep', 'sweep the nits', 'fix the leftover review nits'."
---

# /nit-sweep: fix or drop the leftover review nits in one batch

A thin entry point. The procedure lives in one place: the "Sweeping nits" section of the review
skill.

1. Find the session-notes checkout: `$SESSION_NOTES` when set, else the folder that holds `skills/`
   on this file's real path (`realpath` of this file, then up past `skills/nit-sweep/SKILL.md`). If
   neither holds `skills/review/SKILL.md`, stop and say so. Use that path, as a literal absolute
   path, wherever this skill or the review skill says `$SESSION_NOTES`.
2. Read `$SESSION_NOTES/skills/review/SKILL.md` in full: the sweep PR goes through that skill's
   normal review (Steps 1 to 6).
3. Follow its "Sweeping nits" section from step 1 (`review.py nits list`). If the list is empty
   (`0 unswept PRs, 0 nits, 0 tracking lines`), say so and stop.

The user's yes before `wt merge` is required as for any PR, and `nits mark` runs only after the
sweep PR has merged.
