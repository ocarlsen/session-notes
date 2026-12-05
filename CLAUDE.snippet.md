## Session tools (session-notes)
- Hand a task to a new session: handoff_session --name NAME --prompt "the task".
  Never type into a session that already exists.
- Who is running, who launched whom, what a session shows: session_peers [--tree | --peek NAME | --me]
- Message another live session: python3 BIN/session_bus.py send --to NAME "text" (BIN is the bin
  directory `wt` is linked from: dirname "$(readlink -f "$(command -v wt)")"). session_peers lists NAMEs.
- bcast is the user's command, never yours: it types into other sessions as them.
