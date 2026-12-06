#!/usr/bin/env python3
"""launch_warning.py -- SessionStart hook for BOTH agents: warn about an unsupported launch folder.

Launching inside a git checkout (or worktree) nested under a configured scope root is not
supported: Codex stops reading AGENTS.md at the git root, and Claude's autoMemoryDirectory only
applies at the scope root, so shared memory and scope notes may not load. This hook prints ONE
warning line then (notes_config.launch_warning has the rule and the text) and nothing otherwise: silent
at the scope root, outside every scope, and when the scope root is its own git root.

It also prints the shared-store offer (shared_store.offer_line: one line, for a scope that does
not use the shared store and meets its other conditions) for both agents, after the warning (so a nested checkout under an eligible scope prints two lines).

Claude gets it as systemMessage (shown to the user) plus additionalContext (seen by the model);
Codex as additionalContext. Never fails a session: any error exits 0 with no output.

Install: Claude `SessionStart` (matcher startup|resume) in settings.json (install.sh); Codex through
the launcher, `SESSION_NOTES_AGENT=codex <launcher> hook launch_warning` (codex_hooks.py).
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))
import notes_config  # noqa: E402


def output(line, agent):
    """The hook's stdout for a warning line (one JSON object)."""
    out = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": line}}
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
        try:  # the shared-store offer: both agents, one line, silent unless eligible
            import shared_store
            offer = shared_store.offer_line(notes_config.load(), cwd)
            line = "\n".join([x for x in [line, offer] if x])
        except Exception:
            pass
        if line:
            print(output(line, (os.environ.get("SESSION_NOTES_AGENT") or "claude").strip()))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
