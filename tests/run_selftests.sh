#!/bin/sh
# Run every --selftest in the repo with HOME pointed at a throwaway directory,
# so no test can read or write the real ~/.claude. CI runs exactly this.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
SANDBOX=$(mktemp -d)
CONSENT_SNAP=$(mktemp -d)   # outside the tests' HOME, so no test can read or alter its baseline
trap 'command rm -rf "$SANDBOX" "$CONSENT_SNAP"' EXIT
REAL_HOME=$HOME
MARK="$SANDBOX/.start"
# Snapshot the real consent grants and seen/ names BEFORE the start marker exists, for the
# end-of-run check below (a grants.json newer than the marker was written during this run).
CONSENT="$REAL_HOME/.local/state/session-notes-consent"
python3 "$ROOT/tests/consent_guard.py" snap "$CONSENT" "$CONSENT_SNAP"
: > "$MARK"
export HOME="$SANDBOX"
export SESSION_NOTES_CONFIG="$SANDBOX/config.toml"
: > "$SESSION_NOTES_CONFIG"   # empty config = all defaults
unset TMUX TMUX_PANE
# A git hook runs this with GIT_DIR, GIT_INDEX_FILE and friends exported for the repo being
# committed to. A self-test's `git -C <tmpdir> ...` would then act on THAT repo (GIT_DIR
# overrides -C). Self-tests must never inherit the caller's repo, so drop every GIT_ var.
for v in $(env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
# A session launched by handoff_session exports SESSION_NOTES_PARENT_*, which the pane
# registry's self-test must not see; drop those too.
for v in $(env | sed -n 's/^\(SESSION_NOTES_PARENT_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
# Same for knobs a session can inherit: a Codex shell exports SESSION_NOTES_AGENT=codex
# (install.sh --codex), and the bus reads CLAUDE_SESSION_BUS_DELIVERIES at import.
unset SESSION_NOTES_AGENT CLAUDE_SESSION_BUS_DELIVERIES CLAUDE_CONFIG_DIR
fail=0
for f in "$ROOT"/bin/*.py "$ROOT"/hooks/*.py "$ROOT"/skills/*/*.py "$ROOT"/tools/*.py "$ROOT"/tests/live/*.py "$ROOT"/tests/leak_scan.py; do
  [ -f "$f" ] || continue
  grep -q -- "--selftest" "$f" || continue
  if out=$(python3 "$f" --selftest 2>&1); then
    echo "PASS ${f#$ROOT/}"
  else
    echo "FAIL ${f#$ROOT/}"; echo "$out" | tail -20 | sed 's/^/    /'; fail=1
  fi
done
if out=$(python3 "$ROOT/tests/test_snippets.py" 2>&1); then
  echo "PASS tests/test_snippets.py"
else
  echo "FAIL tests/test_snippets.py"; echo "$out" | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_codex_bus_text.py" 2>&1); then
  echo "PASS tests/test_codex_bus_text.py"
else
  echo "FAIL tests/test_codex_bus_text.py"; echo "$out" | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_hooks.py" 2>&1); then
  echo "PASS tests/test_hooks.py"
else
  echo "FAIL tests/test_hooks.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_install_codex.py" 2>&1); then
  echo "PASS tests/test_install_codex.py"
else
  echo "FAIL tests/test_install_codex.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_install_agents.py" 2>&1); then
  echo "PASS tests/test_install_agents.py"
else
  echo "FAIL tests/test_install_agents.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_install_checks.py" 2>&1); then
  echo "PASS tests/test_install_checks.py"
else
  echo "FAIL tests/test_install_checks.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_uninstall.py" 2>&1); then
  echo "PASS tests/test_uninstall.py"
else
  echo "FAIL tests/test_uninstall.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_uninstall_created.py" 2>&1); then
  echo "PASS tests/test_uninstall_created.py"
else
  echo "FAIL tests/test_uninstall_created.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/skills/find-session/test_find_session.py" 2>&1); then
  echo "PASS skills/find-session/test_find_session.py"
else
  echo "FAIL skills/find-session/test_find_session.py"; echo "$out" | tail -20 | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_state_home.py" 2>&1); then
  echo "PASS tests/test_state_home.py"
else
  echo "FAIL tests/test_state_home.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_global_store.py" 2>&1); then
  echo "PASS tests/test_global_store.py"
else
  echo "FAIL tests/test_global_store.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_default_deny.py" 2>&1); then
  echo "PASS tests/test_default_deny.py"
else
  echo "FAIL tests/test_default_deny.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_shared_offer.py" 2>&1); then
  echo "PASS tests/test_shared_offer.py"
else
  echo "FAIL tests/test_shared_offer.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_fence_legacy.py" 2>&1); then
  echo "PASS tests/test_fence_legacy.py"
else
  echo "FAIL tests/test_fence_legacy.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_custom_store_memo.py" 2>&1); then
  echo "PASS tests/test_custom_store_memo.py"
else
  echo "FAIL tests/test_custom_store_memo.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi
if out=$(python3 "$ROOT/tests/test_codex_save_hardening.py" 2>&1); then
  echo "PASS tests/test_codex_save_hardening.py"
else
  echo "FAIL tests/test_codex_save_hardening.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi

if out=$(HOME="$SANDBOX" python3 "$ROOT/tests/test_dance_film.py" 2>&1); then
  echo "PASS tests/test_dance_film.py"
else
  echo "FAIL tests/test_dance_film.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi

if out=$(HOME="$SANDBOX" python3 "$ROOT/tests/test_dance_stage_film.py" 2>&1); then
  echo "PASS tests/test_dance_stage_film.py"
else
  echo "FAIL tests/test_dance_stage_film.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi

if out=$(python3 "$ROOT/tests/consent_guard.py" --selftest 2>&1); then
  echo "PASS tests/consent_guard.py"
else
  echo "FAIL tests/consent_guard.py"; echo "$out" | grep -v '^ok' | sed 's/^/    /'; fail=1
fi

# No test may write into the real home. session-notes' old default state lived
# under ~/.claude/session-notes and its config lives under ~/.config/session-notes,
# so anything created or changed there during this run is a leak out of the
# sandbox; the state home is checked below. (The private leak-terms file is the user's own and is excluded.)
# The consent hook in every LIVE session writes seen/<session uuid> on that
# session's first prompt, so a marker named like a real session id (and the
# seen directory's own mtime) is not a leak; any other name there still is. The same hook rewrites
# grants.json and refusals.json (and their .lock / .<pid>.tmp siblings) when the human answers a merge question, so those
# names are skipped here and grants.json is judged by content instead (tests/consent_guard.py, #166):
# only grants from a session that had already prompted at run start may be new or changed.
# Known limit: a forged grant reusing a real snapshotted session id looks like that session's own.
UUID='????????-????-????-????-????????????'
for d in "$REAL_HOME/.claude/session-notes" "$REAL_HOME/.config/session-notes" "$REAL_HOME/.local/state/session-notes-consent"; do
  [ -e "$d" ] || continue
  stray=$(find "$d" -newer "$MARK" ! -name leak-terms.txt ! -path "$d" \
            ! -path "$d/seen" ! -path "$d/seen/$UUID" 2>/dev/null)
  if [ "$d" = "$CONSENT" ] && [ -n "$stray" ]; then
    stray=$(echo "$stray" | python3 "$ROOT/tests/consent_guard.py" filter "$d")
  fi
  if [ -n "$stray" ]; then
    echo "FAIL real HOME touched by the test run:"; echo "$stray" | sed 's/^/    /'; fail=1
  fi
done
if gout=$(python3 "$ROOT/tests/consent_guard.py" check "$CONSENT" "$CONSENT_SNAP" "$MARK" 2>&1); then :; else
  echo "FAIL real HOME touched by the test run: $CONSENT/grants.json"
  echo "$gout" | sed 's/^/    /'; fail=1
fi
# The runtime state home (~/.local/state/session-notes) is where a test that writes state would
# leak now. Live hooks in the owner's own sessions write there all the time (the bus, the pane
# registry and its pane_state, time-sense stamps in both agents' dirs, review prompts, the reflect
# lock, the live-context file), so
# those are not leaks; any OTHER file newer than the start marker is. And no file anywhere in the
# home, live-hook-owned or not, may mention this run's sandbox directory: a live session never
# does, a test that wrote real state does (issue #127).
SH="$REAL_HOME/.local/state/session-notes"
if [ -d "$SH" ]; then
  stray=$(find "$SH" -newer "$MARK" -type f \
            ! -path "$SH/shared/*" ! -path "$SH/claude/time-sense/*" ! -path "$SH/codex/time-sense/*" \
            ! -path "$SH/claude/review/*" ! -path "$SH/codex/review/*" \
            ! -path "$SH/claude/reflect.lock*" ! -path "$SH/codex/reflect.lock*" ! -path "$SH/live/live-context.md*" 2>/dev/null)
  stray="$stray
$(find "$SH" -newer "$MARK" -type f -exec grep -lF "$SANDBOX" {} + 2>/dev/null)"
  stray=$(echo "$stray" | sed '/^$/d' | sort -u)
  if [ -n "$stray" ]; then
    echo "FAIL real state home touched by the test run:"; echo "$stray" | sed 's/^/    /'; fail=1
  fi
fi
[ $fail = 0 ] && echo "PASS real HOME untouched"
exit $fail
