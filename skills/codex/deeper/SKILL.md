---
name: deeper
description: "Ask for a deeper version of a project, repo, folder or system, not a bigger one: read its own docs, confirm its job with the user, answer four questions (what a top professional would do that the user is not asking for, the rawest material, the methods and tools, what outside evidence would show it is right) and rewrite it into the prompt a session should get. Use when the user says $deeper, 'go deeper on X', or 'a deeper version of X'. Read-only."
---

# $deeper (Codex)

## First: find the checkout (do not trust the working folder)

Run this once and use the path it prints, as a literal absolute path, everywhere this skill or the
adapter says `$SESSION_NOTES`. Put `SESSION_NOTES_AGENT=codex` in front of every helper call.

```bash
python3 -c "import os; p=os.path.realpath(os.path.expanduser(os.environ.get('CODEX_HOME','~/.codex')+'/skills/deeper')); print(p.rsplit('/skills/codex/',1)[0])"
```

If it fails, use `$SESSION_NOTES` when that holds a directory with `skills/codex/ADAPTER.md`.
Never fall back to a `bin/` or `skills/` in the current folder: a session-notes checkout there may
be an older version without the Codex code. If neither works, stop and say so.

1. Read `$SESSION_NOTES/skills/codex/ADAPTER.md`: the Codex substitutions.
2. Read `$SESSION_NOTES/skills/deeper/SKILL.md` in full, and follow it with every substitution
   from the adapter applied. In particular:
   - The addendum is `<skills.local_dir>/deeper.md`, from
     `SESSION_NOTES_AGENT=codex python3 $SESSION_NOTES/bin/notes_config.py`.
   - Step 1 reads the subject's own files only; never read anything under `~/.claude`.
   - Step 4: use a Codex sub-agent (`spawn_agent`) only on the user's yes, with the model and
     effort printed by `SESSION_NOTES_AGENT=codex python3 $SESSION_NOTES/bin/notes_config.py --model
     reviewer_large` set on the call.
3. Stay read-only, exactly as the skill says. A `$deeper` never writes.
