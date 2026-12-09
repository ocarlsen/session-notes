#!/usr/bin/env python3
"""A Codex session in a tmux pane uses the bus like Claude does, and the text Codex is booted
with says so: the adapter row no longer tells it to say nothing about siblings, and the
AGENTS.md snippet tells it to answer bus mail over the bus."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def check(name, ok):
    print("%s %s" % ("ok  " if ok else "FAIL", name))
    if not ok:
        FAILS.append(name)


def read(rel):
    with open(os.path.join(ROOT, rel)) as fh:
        return fh.read()


adapter = read("skills/codex/ADAPTER.md")
rows = [l for l in adapter.splitlines() if l.startswith("| `session_peers.py`")]
check("adapter has one session_peers/bus row", len(rows) == 1)
row = rows[0] if rows else ""
check("adapter row no longer says to skip the bus or say nothing about siblings",
      "Say nothing about siblings" not in adapter and not row.split("|")[2].strip().startswith("skip"))
check("adapter row tells Codex to message with session_bus.py send --to",
      "session_bus.py send --to" in row)
check("adapter row tells Codex to answer bus mail over the bus",
      "answer its sender over the bus" in row)
sm = [l for l in adapter.splitlines() if l.startswith("| ListAgents, SendMessage")]
check("ListAgents and SendMessage stay marked Claude-only", len(sm) == 1 and "skip" in sm[0]
      and "Claude Code" in sm[0])
snippet = read("AGENTS.snippet.md")
check("AGENTS snippet tells Codex to answer bus mail to its sender over the bus",
      "answer its" in snippet and "sender over the bus" in snippet)
check("AGENTS snippet tells the agent to say each bus send or answer in one plain line",
      "say so in one plain line in your reply" in snippet and "who it went to" in snippet)
check("adapter row says each bus send or answer goes in one plain line of the reply",
      "one plain line in your reply" in row)
claude_snip = read("CLAUDE.snippet.md")
check("CLAUDE snippet says the same",
      "say so in one plain line in your reply" in claude_snip and "who it went to" in claude_snip)
sys.exit(1 if FAILS else 0)
