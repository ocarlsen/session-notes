---
name: detached
description: "List the tmux sessions that have no client attached, so the user can attach to them in any terminal. Use when the user says $detached, 'which sessions are not attached', 'what sessions have no tab'. Read-only."
---

# $detached (Codex)

## First: find the checkout (do not trust the working folder)

Run this once and use the path it prints, as a literal absolute path, everywhere this skill or the
adapter says `$SESSION_NOTES`. Put `SESSION_NOTES_AGENT=codex` in front of every helper call.

```bash
python3 -c "import os; p=os.path.realpath(os.path.expanduser(os.environ.get('CODEX_HOME','~/.codex')+'/skills/detached')); print(p.rsplit('/skills/codex/',1)[0])"
```

If it fails, use `$SESSION_NOTES` when that holds a directory with `skills/codex/ADAPTER.md`.
Never fall back to a `bin/` or `skills/` in the current folder. If neither works, stop and say so.

1. Read `$SESSION_NOTES/skills/codex/ADAPTER.md`: the Codex substitutions.
2. Read `$SESSION_NOTES/skills/detached/SKILL.md` in full and follow it with every substitution
   from the adapter applied. In particular, run `session_peers.py --detached` outside the sandbox
   (it refuses the tmux socket), and read the addendum `<skills.local_dir>/detached.md` from
   `SESSION_NOTES_AGENT=codex python3 $SESSION_NOTES/bin/notes_config.py`.
3. Show the list and the `tmux attach -t <name>` lines, and stop. `$detached` never writes and never
   attaches.
