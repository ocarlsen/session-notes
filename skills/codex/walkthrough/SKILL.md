---
name: walkthrough
description: "Walk the user through a list of items one by one in Codex, as a single numbered checklist re-rendered in full on every state change with ~~strikethrough~~ on closed items. Use when the user says $walkthrough <source>, 'let's go through <X> one by one', or 'walk me through the items in <X>'. Args = the source to walk (a file path, a report, a ledger, a pasted list, this PR's findings)."
---

# $walkthrough (Codex)

## First: find the checkout (do not trust the working folder)

Run this once and use the path it prints, as a literal absolute path, everywhere this skill or the
adapter says `$SESSION_NOTES`. Put `SESSION_NOTES_AGENT=codex` in front of every helper call
except `codex_save.py commit`, which must run with exactly its own text.

```bash
python3 -c "import os; p=os.path.realpath(os.path.expanduser(os.environ.get('CODEX_HOME','~/.codex')+'/skills/walkthrough')); print(p.rsplit('/skills/codex/',1)[0])"
```

If it fails, use `$SESSION_NOTES` when that holds a directory with `skills/codex/ADAPTER.md`.
Never fall back to a `bin/` or `skills/` in the current folder: a session-notes checkout there may
be an older version without the Codex code. If neither works, stop and say so.

1. Read `$SESSION_NOTES/skills/codex/ADAPTER.md`: the Codex substitutions.
2. Read `$SESSION_NOTES/skills/walkthrough/SKILL.md` in full, and follow it with every
   substitution from the adapter applied. In particular:
   - The addendum is `<skills.local_dir>/walkthrough.md` from the Codex config (`notes_config.py`
     run with `SESSION_NOTES_AGENT=codex`); read it when it exists, after the skill's conventions.
   - The adversarial second pass and the builder and reviewer layers use a native `spawn_agent`
     child with the model and reasoning effort printed by
     `SESSION_NOTES_AGENT=codex python3 <absolute checkout>/bin/notes_config.py --model <role>`
     (never a model of your own choosing; a child defaults to effort LOW, so set `reasoning_effort`
     explicitly and use `fork_turns: "none"` so it starts with fresh context).
   - A handoff runs `SESSION_NOTES_AGENT=codex python3 <absolute checkout>/bin/handoff_session.py`
     (it launches Codex panes by default in codex mode; pass `--cli claude` only if the user asks
     for a Claude session). Run it, and `session_peers.py`, outside the sandbox.
   - Wherever the skill says `/walkthrough`, say `$walkthrough`.
3. Memory is not written by this skill. If a walk leaves something worth remembering, say it will
   be saved at the next `$reflect`.
