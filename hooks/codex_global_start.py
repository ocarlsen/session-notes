#!/usr/bin/env python3
"""codex_global_start.py -- Codex SessionStart hook, the SECOND handler: the shared global store.

When [global] shared is on, the global store (<paths.shared_stores_dir>/<slug of ~>) is ONE store
for Claude and Codex, in every folder. Claude loads its MEMORY.md and RESUME.md through CLAUDE.md
@imports; this hook does the same job for Codex, apart from codex_session_start.py (the project
handler, which then loads only the project store and the live block, its caps unchanged).

It loads, in order: <global store>/MEMORY.md (the FULL index: no hot/cold cut, no curation),
then <global store>/RESUME.md. REFERENCE.md stays the cold index: one line names it, it is
never loaded. The output is capped at codex_hooks.GLOBAL_BOOT_BYTES chars, and install
registers the handler with additionalContextLimit = codex_hooks.GLOBAL_CONTEXT_TOKENS
(30,000 tokens), so the whole index loads with no spill to a preview file. A file that still does
not fit is replaced by one line naming it (a RESUME.md is cut oldest-first instead, as in the
project handler).

Silent when [global] shared is off (the project handler then loads the Codex global store as
before) and when the store has nothing in it. Never fails the session: any error exits 0 with no
output and leaves a trace in <state_dir>/errors/codex_global_start.txt.

Install: `install.sh --codex` registers it through the launcher as
`SESSION_NOTES_AGENT=codex <launcher> hook codex_global_start` (SessionStart, matcher
startup|resume|compact).
"""
import json
import os
import sys
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))
sys.path.insert(0, os.path.join(ROOT, "hooks"))

# This hook is Codex-only, whatever the caller's environment says.
os.environ["SESSION_NOTES_AGENT"] = "codex"
import codex_hooks  # noqa: E402  (GLOBAL_BOOT_BYTES: one home for the limit)
import notes_config  # noqa: E402
import codex_session_start as css  # noqa: E402  (the one reader and RESUME cutter)

HEADER = ("session-notes GLOBAL memory for this Codex session (the one global store Claude and Codex "
          "share; loaded at session start, it does not update mid-session: run $refresh to re-read it).")


def plan_global(cfg=None):
    """(text, entries): the additionalContext and one dict per candidate file (path, label, chars,
    bytes, status "loaded"|"truncated"|"dropped", reason; a RESUME entry also block_chars, room,
    warn). ("", []) when the global store is not shared. boot_budget.py reads this."""
    cfg = cfg or notes_config.load()
    if not notes_config.global_shared(cfg):
        return "", []
    store = cfg["paths"]["global_store"]
    cap = codex_hooks.GLOBAL_BOOT_BYTES
    files = []
    for name in ("MEMORY.md", "RESUME.md"):
        path = os.path.join(store, name)
        text, problem = css._read_checked(path)
        if text or problem:
            files.append(("global", path, text, problem))
    parts, entries = [], []
    if any(f[2] for f in files):
        parts.append(HEADER)
        ref = os.path.join(store, "REFERENCE.md")
        if os.path.isfile(ref):
            parts.append("Cold index (not loaded): %s. Search it for a tool, vendor or machine before "
                         "using an unfamiliar one." % ref)
    used = sum(len(p) + 2 for p in parts)
    for label, path, text, problem in files:
        entry = {"path": path, "label": label}
        if problem:
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            entry.update(chars=0, bytes=size, status="dropped", reason=problem)
            entries.append(entry)
            continue
        block = "## %s %s (%s)\n\n%s" % (label, os.path.basename(path), path, text)
        left = cap - used
        room = left - 2
        entry.update(chars=len(text), bytes=len(text.encode("utf-8")))
        is_resume = os.path.basename(path) == "RESUME.md"
        if used + len(block) + 2 <= cap:
            parts.append(block)
            used += len(block) + 2
            entry.update(status="loaded", reason="")
            if is_resume:
                entry.update(block_chars=len(block), room=room, warn=css.resume_near_cliff(len(block), room))
        else:
            cut = css._truncate_resume(label, path, text, room) if is_resume else None
            if cut:
                tblock, ncut = cut
                parts.append(tblock)
                used += len(tblock) + 2
                entry.update(status="truncated", block_chars=len(tblock), room=room, warn=True,
                             reason="older entries cut to fit: %d lines, needs %d chars, %d left of "
                                    "the %d cap" % (ncut, len(block) + 2, max(left, 0), cap))
            else:
                line = css._pointer(label, path, text)
                if used + len(line) + 2 <= cap:  # the pointer counts toward the cap too
                    parts.append(line)
                    used += len(line) + 2
                entry.update(status="dropped", reason="needs %d chars, %d left of the %d cap"
                             % (len(block) + 2, max(left, 0), cap))
        entries.append(entry)
    return "\n\n".join(parts), entries


def build_context(cfg=None):
    cfg = cfg or notes_config.load()
    import shared_store
    text = plan_global(cfg)[0]
    line = shared_store.global_boot_line(cfg)
    # unmigrated: one line naming the migrate command, after whatever the store already holds
    return "\n\n".join(p for p in (text, line) if p)


def _trace():
    try:
        d = os.path.join(notes_config.load()["paths"]["state_dir"], "errors")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "codex_global_start.txt"), "a") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + traceback.format_exc() + "\n")
    except Exception:
        pass


def main():
    try:
        raw = sys.stdin.read()  # the folder does not matter; only the session id is read, for the heartbeat
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
        import global_heartbeat  # noqa: E402
        text = build_context()
        global_heartbeat.stamp(payload)  # the handler ran clean (an empty store is normal); a raise above leaves none
        if text:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                     "additionalContext": text}}))
    except Exception:
        _trace()
    return 0


if __name__ == "__main__":
    sys.exit(main())
