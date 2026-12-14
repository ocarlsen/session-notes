---
name: reflect
description: "End-of-session reflection for Codex: reviews the session (with the workflow pack on, it first checks for uncommitted work), and writes durable learnings to the session-notes Codex memory store (~/.codex/session-notes) and its RESUME note, never to ~/.claude. Use when the user says $reflect, 'reflect', 'save what we learned', or '$reflect consolidate' for a deep pass. Offer it once when a session is wrapping up ('thanks', 'done for now', 'that's all')."
---

# $reflect (Codex)

## First: find the checkout (do not trust the working folder)

Run this once and use the path it prints, as a literal absolute path, everywhere this skill or the
adapter says `$SESSION_NOTES`. Put `SESSION_NOTES_AGENT=codex` in front of every helper call
except `codex_save.py commit`, which must run with exactly its own text.

```bash
python3 -c "import os; p=os.path.realpath(os.path.expanduser(os.environ.get('CODEX_HOME','~/.codex')+'/skills/reflect')); print(p.rsplit('/skills/codex/',1)[0])"
```

If it fails, use `$SESSION_NOTES` when that holds a directory with `skills/codex/ADAPTER.md`.
Never fall back to a `bin/` or `skills/` in the current folder: a session-notes checkout there may
be an older version without the Codex code. If neither works, stop and say so.

1. Read `$SESSION_NOTES/skills/codex/ADAPTER.md`: the Codex substitutions.
2. Read `$SESSION_NOTES/skills/reflect/SKILL.md` in full, and follow it step by step with every
   substitution from the adapter applied. An argument of `consolidate` selects its consolidate
   mode.

Codex-specific points that matter most here:

- The current scope (`name`, `root`, `store`, `manifest`) is `python3 $SESSION_NOTES/bin/notes_config.py --scope`;
  never match the cwd against scope roots by hand.
- Stores come from `python3 $SESSION_NOTES/bin/notes_config.py --stores` (Codex mode). Create
  the store directory on its first write; an empty or missing store is the normal start.
- Steps 5 to 5b write through `codex_save.py` only (adapter, "Writing memory"): stage every
  memory file, index line and RESUME change, then run `python3 $SESSION_NOTES/bin/codex_save.py
  commit` once, as a command on its own with exactly that text. Commit takes and releases the
  reflect lock itself, so skip the skill's own acquire (Step 5) and release (Step 8).
- Steps 0, 0b and Step 8's exit-readiness line run only when `workflow.enabled` is true in the
  config JSON (`SESSION_NOTES_AGENT=codex python3 $SESSION_NOTES/bin/notes_config.py`); otherwise
  skip them, as the skill's Conventions say.
- The scope manifest and the `skills.local_dir` addendum (`reflect.md`) come from the same config
  JSON, run in Codex mode (`SESSION_NOTES_AGENT=codex python3 $SESSION_NOTES/bin/notes_config.py`):
  read them as the skill's Conventions say, and name them in the Step 6 report. A manifest whose
  own path is under `~/.claude` is skipped with a one-line note (the next point wins), and so is
  a manifest step that names such a path.
- Nothing under `~/.claude` is read or written. If a step seems to need it, skip that step and
  say so in one line.
- Step 5b's live-context line runs as `SESSION_NOTES_AGENT=codex python3 $SESSION_NOTES/bin/live.py
  note -` (text on stdin). It writes the live file under `~/.local/state/session-notes/live/`, not
  `~/.claude`, and directly, not through `codex_save.py`. In the Codex CLI the write succeeds once
  `install.sh --codex` added that directory to `writable_roots`; the desktop app ignores
  `writable_roots`, so there the write fails. Skip the line when nothing was decided. In an isolated
  scope it refuses (exit 3), which is fine. If it exits 2 (the write failed), say so in one line in
  the report with the error and move on: never retry, never ask for approval.
