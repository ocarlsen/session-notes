#!/bin/sh
# Run every --selftest in the repo with HOME pointed at a throwaway directory,
# so no test can read or write the real ~/.claude. `make test` (and so CI) runs it through
# tests/test_git_env.py, with GIT_DIR set the way a git hook sets it.
# The jobs are independent, so they run concurrently (SELFTEST_JOBS=N, default the CPU
# count, 1 = serial), each in its own sandbox HOME. Results print in the fixed job order.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)

if [ "${1:-}" = "--job" ]; then
  # Worker: run job number $2 from $JOBFILE inside its own sandbox HOME, and write its
  # PASS/FAIL block to $RESDIR/$2.txt (the parent prints the blocks in job order).
  i=$2
  IFS='|' read -r filter rel args serial <<JOBLINE
$(sed -n "${i}p" "$JOBFILE")
JOBLINE
  jhome="$SANDBOX/jobs/$i"
  mkdir -p "$jhome"
  export HOME="$jhome"
  export SESSION_NOTES_CONFIG="$jhome/config.toml"
  : > "$SESSION_NOTES_CONFIG"   # empty config = all defaults
  res="$RESDIR/$i.txt"
  # shellcheck disable=SC2086
  if out=$(python3 "$ROOT/$rel" $args 2>&1); then
    echo "PASS $rel" > "$res"
  else
    echo "FAIL $rel" > "$res"
    case "$filter" in
      tail) echo "$out" | tail -20 | sed 's/^/    /' >> "$res" ;;
      full) echo "$out" | sed 's/^/    /' >> "$res" ;;
      *)    echo "$out" | grep -v '^ok' | sed 's/^/    /' >> "$res" ;;
    esac
    : > "$RESDIR/$i.fail"
  fi
  exit 0
fi

SANDBOX=$(mktemp -d)        # parent of every per-job HOME ($SANDBOX/jobs/N); the state-home grep below covers all of them
CONSENT_SNAP=$(mktemp -d)   # outside the tests' HOME, so no test can read or alter its baseline
trap 'command rm -rf "$SANDBOX" "$CONSENT_SNAP"' EXIT
REAL_HOME=$HOME
MARK="$SANDBOX/.start"
# Snapshot the real consent grants and seen/ names BEFORE the start marker exists, for the
# end-of-run check below (a grants.json newer than the marker was written during this run).
CONSENT="$REAL_HOME/.local/state/session-notes-consent"
python3 "$ROOT/tests/consent_guard.py" snap "$CONSENT" "$CONSENT_SNAP"
: > "$MARK"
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

# The job list, one per line: filter|path|args|serial. The filter picks the failure detail
# (tail = last 20 lines, full = everything, nook = everything but the "ok" lines). A job
# marked serial runs after the concurrent ones, alone.
JOBFILE="$SANDBOX/jobs.txt"
RESDIR="$SANDBOX/results"
mkdir -p "$RESDIR"
: > "$JOBFILE"
for f in "$ROOT"/bin/*.py "$ROOT"/hooks/*.py "$ROOT"/skills/*/*.py "$ROOT"/tools/*.py "$ROOT"/tests/live/*.py "$ROOT"/tests/leak_scan.py; do
  [ -f "$f" ] || continue
  grep -q -- "--selftest" "$f" || continue
  echo "tail|${f#$ROOT/}|--selftest|" >> "$JOBFILE"
done
cat >> "$JOBFILE" <<'JOBS'
full|tests/test_snippets.py||
full|tests/test_codex_bus_text.py||
nook|tests/test_hooks.py||
nook|tests/test_install_codex.py||
nook|tests/test_codex_features.py||
nook|tests/test_install_agents.py||
nook|tests/test_install_checks.py||
nook|tests/test_uninstall.py||
nook|tests/test_uninstall_created.py||
tail|skills/find-session/test_find_session.py||
nook|tests/test_state_home.py||
nook|tests/test_global_store.py||
nook|tests/test_default_deny.py||
nook|tests/test_shared_offer.py||
nook|tests/test_fence_legacy.py||
nook|tests/test_custom_store_memo.py||
nook|tests/test_codex_save_hardening.py||
nook|tests/test_dance_film.py||
nook|tests/test_dance_stage_film.py||
nook|tests/consent_guard.py|--selftest|
JOBS
NJOBS=$(wc -l < "$JOBFILE" | tr -d ' ')

JOBS_N=${SELFTEST_JOBS:-$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)}
case "$JOBS_N" in ''|*[!0-9]*|0) echo "SELFTEST_JOBS must be a positive integer, got '$JOBS_N'" >&2; exit 2 ;; esac

export ROOT SANDBOX JOBFILE RESDIR
# Env scrubs above are inherited by every worker; each worker sets its own HOME and
# SESSION_NOTES_CONFIG. Real HOME is only touched by the checks below.
conc=$(awk -F'|' '$4 == "" { print NR }' "$JOBFILE")
ser=$(awk -F'|' '$4 != "" { print NR }' "$JOBFILE")
# GNU xargs runs its command once on empty input, so an empty phase is skipped, not piped.
if [ -n "$conc" ]; then
  echo "$conc" | xargs -P "$JOBS_N" -n 1 sh "$ROOT/tests/run_selftests.sh" --job
fi
if [ -n "$ser" ]; then
  echo "$ser" | xargs -P 1 -n 1 sh "$ROOT/tests/run_selftests.sh" --job
fi

fail=0
i=1
while [ "$i" -le "$NJOBS" ]; do
  if [ -f "$RESDIR/$i.txt" ]; then
    cat "$RESDIR/$i.txt"
  else
    echo "FAIL job $i produced no result"; fail=1
  fi
  [ -f "$RESDIR/$i.fail" ] && fail=1
  i=$((i + 1))
done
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
