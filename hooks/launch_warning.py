#!/usr/bin/env python3
"""launch_warning.py -- SessionStart hook for BOTH agents: warn about an unsupported launch folder.

Launching inside a git checkout (or worktree) nested under a configured scope root is not
supported: Codex stops reading AGENTS.md at the git root, and Claude's autoMemoryDirectory only
applies at the scope root, so shared memory and scope notes may not load. This hook prints ONE
warning line then (notes_config.launch_warning has the rule and the text) and nothing otherwise: silent
at the scope root, outside every scope, and when the scope root is its own git root.

It also prints the shared-store offer (shared_store.offer_line, for a scope that does not use the
shared store and meets its other conditions) for both agents, after the warning. The offer is a
(user text, model text) pair: the user text is one plain-words line (what to ask the model for); the
model text adds the exact commands and the how-to pointer.

Claude gets the user text as systemMessage (shown to the user) and the model text as
additionalContext (seen by the model); Codex has only additionalContext, so it gets the model text. Never fails a session: any error exits 0 with no output.

Install: Claude `SessionStart` (matcher startup|resume) in settings.json (install.sh); Codex through
the launcher, `SESSION_NOTES_AGENT=codex <launcher> hook launch_warning` (codex_hooks.py).
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))
import notes_config  # noqa: E402


def output(line, agent, model_line=None):
    """The hook's stdout (one JSON object). `line` is the user-facing text; `model_line` (default
    `line`) is what the model gets, so it can carry commands the user never needs to read."""
    model_line = line if model_line is None else model_line
    out = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": model_line}}
    if agent != "codex":
        out["systemMessage"] = line
    return json.dumps(out)


def main():
    try:
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        cwd = payload.get("cwd") or os.getcwd()
        line = notes_config.launch_warning(cwd)
        agent = (os.environ.get("SESSION_NOTES_AGENT") or "claude").strip()
        if agent != "codex":  # Codex's own start hooks print the unmigrated lines
            try:
                import shared_store
                lines = shared_store.boot_lines(notes_config.load(), cwd)
                line = "\n".join([x for x in [line] + lines if x])
            except Exception:
                pass
        model_line = line
        try:  # the shared-store offer: both agents, silent unless the scope is eligible
            import shared_store
            offer = shared_store.offer_line(notes_config.load(), cwd)
            if offer:
                model_line = "\n".join([x for x in [line, offer[1]] if x])
                line = "\n".join([x for x in [line, offer[0]] if x])
        except Exception:
            pass
        if line:
            print(output(line, (os.environ.get("SESSION_NOTES_AGENT") or "claude").strip(), model_line))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
