## session-notes memory

This agent's memory lives in ~/.codex/session-notes, plus the shared stores under
~/.local/share/session-notes/stores (the global store when `[global] shared = true`, and any scope
with `shared_store = true`); it is written only by $reflect (or $rnr).
When asked to "remember" something, do not write files there by hand: say it will be saved at
the next $reflect, or run $reflect if the user asks for it now.

## Session tools (session-notes)
- Hand a task to a new session: handoff_session --name NAME --prompt "the task".
  Never type into a session that already exists.
- Who is running, who launched whom, what a session shows: session_peers [--tree | --peek NAME | --me] (lists Claude Code and Codex sessions; --all adds plain panes)
- Message another live session: {SESSION_BUS} send --to NAME "text" (session_peers lists NAMEs).
  When you send or answer on the bus, say so in one plain line in your reply: who it went to, and what.
- bcast is the user's command, never yours: it types into other sessions as them.

## Codex and other sessions
- When session-bus mail reaches you (a bus-nudge line, or a message in your turn), answer its
  sender over the bus: `session_bus.py send --to SENDER "text"`, with SENDER as named in the
  message. Do not answer only in your own pane. No thanks or acks.
- Never run `tmux send-keys` (or anything else that types) into another pane. If
  `session_bus.py send` is refused, do what its message says (usually: run it again with
  the user's approval to run outside the sandbox). If it still cannot send, tell the user
  what you wanted to send instead of finding another way to reach that session.
- Codex's sandbox refuses the tmux socket, so tmux commands (session_peers included) need
  to run outside it: ask for approval, or see docs/codex.md for allow rules.
