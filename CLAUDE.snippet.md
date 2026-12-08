## Session tools (session-notes)
- Hand a task to a new session: handoff_session --name NAME --prompt "the task".
  Never type into a session that already exists.
- Who is running, who launched whom, what a session shows: session_peers [--tree | --peek NAME | --me] (lists Claude Code and Codex sessions; --all adds plain panes)
- Message another live session: {SESSION_BUS} send --to NAME "text" (session_peers lists NAMEs).
- bcast is the user's command, never yours: it types into other sessions as them.
