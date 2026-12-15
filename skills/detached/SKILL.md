---
name: detached
description: Show which tmux sessions have no client attached, so the user can attach to them in any terminal. Read-only. Use when the user says "/detached", "which sessions are not attached", "what sessions have no tab", "which tmux sessions am I not looking at".
---

# /detached: tmux sessions with no client attached

Attachment is per tmux session: a session is detached when no terminal shows it. This lists those
sessions so the user can attach to them. Read-only: it never attaches, types into or kills anything.

`$SESSION_NOTES` below is the session-notes checkout (set by `install.sh`). If
`skills.local_dir` (from `python3 $SESSION_NOTES/bin/notes_config.py`) is non-empty and
`<skills.local_dir>/detached.md` exists, read it first: it is the user's own addendum and wins on
conflict.

## Procedure

1. Run:

   ```bash
   python3 $SESSION_NOTES/bin/session_peers.py --detached
   ```

   Each line is: session name, the agent running in it (`claude`, `codex`, or `-`), its state
   (`working`, `idle`, `unknown`, or `-`) and its folder. Sessions with no agent are listed too,
   because attaching is about the session.
2. Show the list, then one ready line per session:

   ```
   tmux attach -t <name>
   ```

   If the output says every tmux session has a client attached, say that and stop. If it says no
   tmux server is reachable, say so.
3. Do not run the attach lines yourself.

## For scripts and wrappers

A wrapper (for example one that opens a terminal tab per session, or filters out helper sessions)
should call the tool, not tmux directly, and apply its own filters on top:

```bash
python3 $SESSION_NOTES/bin/session_peers.py --detached --names   # one name per line, nothing else
python3 $SESSION_NOTES/bin/session_peers.py --detached --json    # name, attached, agent, state, cwd
```

Both exit 0 with no output when nothing is detached or no tmux server is running, and exit non-zero
with a message on stderr when tmux itself fails. Over ssh, run the same command on the remote host.
