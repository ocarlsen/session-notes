#!/bin/sh
# install.sh -- link session-notes into a Claude Code setup.
#
# What it does:
#   - symlinks every skill in skills/ (/reflect, /refresh, /rnr, /find-session, /review, /detached ...) into
#     ~/.claude/skills/<name>
#   - optionally symlinks every command (handoff_session, session_peers, bcast, wt, session_bus,
#     bus_nudge ...) into a directory on your PATH
#   - in a terminal, it asks [y/N] before each of those, and before each edit below
#   - offers, one [y/N] question each, to add its hooks (and SESSION_NOTES, which the
#     skills use to find the tools) to ~/.claude/settings.json, and the lines that tell
#     Claude the commands exist to ~/.claude/CLAUDE.md
#     (it shows what it would add and keeps a .bak-session-notes copy first);
#     not in a terminal, or with --dry-run, it prints both for you to paste
#   - the install is full by default, for either agent: every skill, every command, the optional
#     hooks (a smaller footprint is tracked in issue #163)
#   - offers ONE global memory store shared by your installed agents (opt-in;
#     bin/shared_store.py global-plan, then enable-global): one [y/N] (default no) with a preview;
#     --yes never enables it, it prints the enable command; it copies, never moves, the old stores; and, for Claude, a marked block of @import
#     lines for the global store in ~/.claude/CLAUDE.md (bin/rules_block.py global-import)
#   - offers the standing rules (rules/core.md, the opt-in workflow pack when [workflow] enabled, plus an optional private addendum): in
#     CLAUDE.md as @import lines; for Codex as a marked block in ~/.codex/AGENTS.md that
#     every install rewrites (bin/rules_block.py)
#   - with --codex, writes one small launcher (~/.local/bin/session-notes) that every Codex
#     hook runs through, so hooks.json never names a checkout
#   - every install (Claude and Codex) refuses to run from a linked git worktree, because
#     `wt merge` deletes it: install from the main checkout, or preview a branch from a copy
#     of the checkout without .git
#   - with --codex, also sets Codex's default model and reasoning effort when unset, and
#     offers build and review profiles (codex -p build, codex -p review)
#   - with --codex, asks [Y/n] (default yes; --yes sets it) to set [features] daemon_auto_start = false
#     in ~/.codex/config.toml, so Codex runs hooks inside each pane and the session bus works
#     (written directly, never by running codex; uninstall removes the marked line)
#   - ends with a "Left for you:" block listing anything left undone, each with its command
#   - offers a blank copy of the environment file (templates/environment.md) that describes your
#     setup to both agents' auto-approval reviewers; it never applies it, `bin/environment_render.py
#     apply` does, after showing a diff
#   - moves runtime state from an older layout into ~/.local/state/session-notes (bin/state_home.py:
#     it shows the plan first and asks); with --codex, keeps Codex's writable_roots to the two
#     managed entries (<home>/codex and <home>/live), never the shared dir
#   - on macOS, offers two background jobs: the nightly memory checks and the bus_nudge loop
#
# What it never does: change settings.json or a CLAUDE.md without a yes, touch
# your memory files, or overwrite anything that is not already a symlink it created.
#
#   sh install.sh --claude           install for Claude Code: ask about the links, then about the
#                                    edits (a plain `sh install.sh` means the same)
#   sh install.sh --claude --bin-dir ~/.local/bin
#   sh install.sh --all              accepted old spelling; changes nothing (the install is full)
#   sh install.sh --claude --codex   refused: one agent per run; run it once per agent, in either order
#   sh install.sh --yes              answer yes to every question except the global-store
#                                    switch: --yes never turns it on (it prints the enable command);
#                                    it only finishes a copy you already turned on
#   sh install.sh --dry-run          show what would happen
#   sh install.sh --uninstall --claude|--codex [--bin-dir DIR] [--yes] [--dry-run]
#                                    take back what an install wrote, and only that (bin/uninstall.py):
#                                    the links, this checkout's hook entries, the marked blocks and
#                                    appended lines, the launcher, the LaunchAgents; one agent per run,
#                                    as install (no agent flag means Claude), so run it
#                                    for each agent you installed (the links and jobs both share stay
#                                    until the last one goes). Anything it cannot prove is its own is
#                                    left, with a line saying how to remove it by hand. Never touches memory, state, environment.md or
#                                    session-notes' own config.toml; keeps every .bak copy.
#                                    --dry-run prints what it would remove; it asks once without --yes
#   sh install.sh --git-hooks <repo>  install the session-notes pre-commit into a git repo
#                                    (chains any hook already there; see docs/tools.md, wt)
#   sh install.sh --codex --bin-dir ~/.local/bin
#                                    set up OpenAI Codex (docs/codex.md; needs no Claude install): link the
#                                    Codex skills into ~/.codex/skills, link the commands
#                                    into --bin-dir, write the hook
#                                    launcher, refresh hooks.json and config.toml edits,
#                                    the rules block, the model defaults and profiles;
#                                    never touches ~/.claude
set -eu

REPO=$(cd "$(dirname "$0")" && pwd)
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-${CLAUDE_HOME:-$HOME/.claude}}"
SKILLS_DIR="$CLAUDE_DIR/skills"
BIN_DIR=""
DRY=0
YES=0
CODEX=0
CLAUDE=0
GITHOOKS=""
GITHOOKS_SET=0
UNINSTALL=0

while [ $# -gt 0 ]; do
  case "$1" in
    --bin-dir) BIN_DIR="$2"; shift 2 ;;
    --dry-run|-n) DRY=1; shift ;;
    --all) shift ;;  # old spelling: the install is full by default, so it changes nothing
    --claude) CLAUDE=1; shift ;;
    --yes|-y) YES=1; shift ;;
    --git-hooks) [ $# -ge 2 ] || { echo "install.sh: --git-hooks needs a repo path" >&2; exit 2; }
                 [ -n "$2" ] || { echo "install.sh: --git-hooks needs a non-empty repo path" >&2; exit 2; }
                 GITHOOKS="$2"; GITHOOKS_SET=1; shift 2 ;;
    --codex) CODEX=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) awk 'NR == 1 { next } /^#/ { print; next } { exit }' "$0"; exit 0 ;;
    *) echo "install.sh: unknown argument $1" >&2; exit 2 ;;
  esac
done

if [ "$CLAUDE" = 1 ] && [ "$CODEX" = 1 ]; then
  echo "install.sh: --claude and --codex select one agent each run; run it once per agent, in either order" >&2
  exit 2
fi

if [ "$GITHOOKS_SET" = 1 ]; then
  if [ "$DRY" = 1 ]; then exec python3 "$REPO/bin/wt.py" install-hooks --dry-run "$GITHOOKS"; fi
  exec python3 "$REPO/bin/wt.py" install-hooks "$GITHOOKS"
fi

# Uninstall: bin/uninstall.py does the work (it proves each item is ours before removing it).
# Agent selection mirrors install: --codex means Codex only, --claude (or no agent flag) means Claude.
if [ "$UNINSTALL" = 1 ]; then
  set -- --repo "$REPO" --claude-dir "$CLAUDE_DIR" --codex-dir "${CODEX_HOME:-$HOME/.codex}"
  if [ "$CODEX" = 1 ]; then set -- "$@" --codex; else set -- "$@" --claude; fi
  [ -z "$BIN_DIR" ] || set -- "$@" --bin-dir "$BIN_DIR"
  [ "$YES" = 0 ] || set -- "$@" --yes
  [ "$DRY" = 0 ] || set -- "$@" --dry-run
  exec python3 "$REPO/bin/uninstall.py" "$@"
fi

# A linked git worktree is deleted when its change merges: never install links or hooks from one
# (either agent). The check lives in codex_hooks.py (one source of truth); it prints the message
# and exits 1, before anything is written.
python3 "$REPO/bin/codex_hooks.py" check-repo --repo "$REPO" || exit 1

# A path under $HOME prints as ~/...: shorter, and the hook commands, which run in a shell,
# still resolve if the home directory's absolute path changes.
tilde() { case "$1" in "$HOME"/*) printf '~%s' "${1#"$HOME"}" ;; *) printf '%s' "$1" ;; esac; }
SHOWN=$(tilde "$REPO")

run() { if [ "$DRY" = 1 ]; then echo "would: $*"; else "$@"; fi; }

# Every dest link() skipped, one per line, for the summary printed when the install ends.
SKIPPED=""
note_skip() { SKIPPED="$SKIPPED$(tilde "$1")
"; }

# Everything else a run left undone: one "title" line, then its command indented under it.
LEFT=""
note_left() {  # note_left TITLE COMMAND
  LEFT="$LEFT- $1
    $2
"
}

# The end-of-run "Left for you:" block (from the EXIT trap): every link skipped and every offer
# declined or not applied, each with the command that finishes it. Silent when nothing is left.
print_left() {
  [ -n "$SKIPPED$LEFT" ] || return 0
  echo
  echo "Left for you:"
  if [ -n "$SKIPPED" ]; then
    echo "- Not linked (a real file or a foreign symlink is in the way); move each aside (or remove the foreign symlink) and run install.sh again:"
    printf '%s' "$SKIPPED" | sed 's/^/    /'
  fi
  printf '%s' "$LEFT"
}
trap 'rc=$?; print_left; exit $rc' EXIT

link() {  # link SRC DEST: create or refresh a symlink, never clobber a real file
  src=$1 dest=$2
  if [ -L "$dest" ]; then
    case "$(readlink "$dest")" in
      "$REPO"/*) run ln -sfn "$src" "$dest" ;;
      *) echo "skip: $dest is a symlink to somewhere else (remove it to install)" >&2; note_skip "$dest"; return 0 ;;
    esac
  elif [ -e "$dest" ]; then
    echo "skip: $dest exists and is not a symlink (move it aside to install)" >&2
    note_skip "$dest"
    return 0
  else
    run ln -s "$src" "$dest"
  fi
  [ "$DRY" = 1 ] || echo "linked $(tilde "$dest")"
}

# The default surface. The skills call every other tool by its path under
# $SESSION_NOTES/bin, so nothing they need has to be on PATH.
TOOLS="handoff_session session_peers bcast wt"
TOOLS_ALL="$TOOLS session_bus bus_nudge reflect_lock append_memory_index memory_index_lint \
         boot_budget memory_hygiene_canary nightly_check launch_agents notes_config"
# Full by default for both agents, so either can be installed first and alone: every Claude skill and
# every command. skills/codex/ holds the Codex variants (install.sh --codex), not a Claude skill.
SKILLS=$(for d in "$REPO"/skills/*/; do n=$(basename "$d"); [ "$n" = codex ] || echo "$n"; done)
TOOLS="$TOOLS_ALL"

# In a terminal (or with --yes) every step asks first; otherwise links are made as before and
# the two edits are printed for a by-hand paste.
ASK=0
if [ "$DRY" = 0 ] && { [ "$YES" = 1 ] || { [ -t 0 ] && [ -t 1 ]; }; }; then ASK=1; fi

ask() {  # ask QUESTION: 0 on a yes. --yes answers yes; no answer means no.
  if [ "$YES" = 1 ]; then echo "$1 [y/N] y"; return 0; fi
  printf '%s [y/N] ' "$1"
  read -r answer || answer=""
  case "$answer" in y|Y|yes|YES|Yes) return 0 ;; *) return 1 ;; esac
}

ask_yes() {  # ask_yes QUESTION: like ask, but the default is yes ([Y/n]; Enter = yes); no answer at all (EOF) means no.
  if [ "$YES" = 1 ]; then echo "$1 [Y/n] y"; return 0; fi
  printf '%s [Y/n] ' "$1"
  read -r answer || answer="n"
  case "$answer" in ""|y|Y|yes|YES|Yes) return 0 ;; *) return 1 ;; esac
}

count() { set -- $1; echo $#; }

# link_commands: symlink each command in $TOOLS into $BIN_DIR (one step, one question), then say
# if $BIN_DIR is not on PATH. The one place both installs (Claude and --codex) link commands.
link_commands() {
  [ -n "$BIN_DIR" ] || return 0
  if [ "$ASK" = 1 ]; then echo; echo "Commands to link into $(tilde "$BIN_DIR"): $TOOLS"; fi
  if [ "$ASK" = 0 ] || ask "Link these $(count "$TOOLS") commands?"; then
    run mkdir -p "$BIN_DIR"
    for tool in $TOOLS; do
      [ -f "$REPO/bin/$tool.py" ] && link "$REPO/bin/$tool.py" "$BIN_DIR/$tool"
    done
    case ":$PATH:" in
      *":$BIN_DIR:"*) ;;
      *) echo "Note: $(tilde "$BIN_DIR") is not on your PATH; add it (for example export PATH=\"$(tilde "$BIN_DIR"):\$PATH\" in your shell profile) so the commands resolve." ;;
    esac
  else
    echo "Skipped the commands."
  fi
}

# shq WORD: WORD quoted so it pastes back into a shell, spaces and all.
shq() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }

# offer QUESTION ARGS...: run `rules_block.py ARGS --dry-run`, show it, and (when asking)
# apply it on a yes. Not asking: print the command to run. "unchanged" needs no question.
# Warnings go to stderr and print as they come.
offer() {
  q=$1; shift
  if ! out=$(python3 "$REPO/bin/rules_block.py" "$@" --dry-run); then
    echo "$out"; echo "Skipped (see above)."; return 0
  fi
  echo "$out"
  if printf '%s\n' "$out" | grep -q '^unchanged:'; then return 0; fi
  if [ "$ASK" = 1 ]; then
    if ask "$q"; then python3 "$REPO/bin/rules_block.py" "$@" || echo "Failed (see above)."
    else echo "Skipped."; fi
  else
    cmd="python3 $(shq "$REPO/bin/rules_block.py")"
    for a in "$@"; do cmd="$cmd $(shq "$a")"; done
    echo "To apply: $cmd"
  fi
}

# --codex: run Codex hooks in each pane. Without [features] daemon_auto_start = false a plain `codex`
# runs every pane's commands in one shared background app-server, so a send from Codex has no
# TMUX_PANE and a staged handoff's in-pane prompt hook never runs. Written straight into
# config.toml (bin/rules_block.py codex-features); the codex binary is never run. Default yes.
daemon_running() {  # a managed Codex app-server is up (never runs codex itself)
  if command -v pgrep >/dev/null 2>&1; then pgrep -f "codex app-server" >/dev/null 2>&1; return $?; fi
  ps -axo command 2>/dev/null | grep '[c]odex app-server' >/dev/null 2>&1
}

DAEMON_CMD="codex features disable daemon_auto_start"
offer_daemon() {
  echo
  echo "Run Codex's hooks inside each pane ([features] daemon_auto_start = false in $(tilde "$CT")):"
  echo "  Codex then runs each pane's commands in that pane, not in one shared background app-server."
  echo "  The session bus needs that: a send from Codex needs its pane, and a staged handoff needs the prompt hook."
  echo "  Undo: \`codex features enable daemon_auto_start\`; uninstall removes the marked line."
  if ! out=$(python3 "$REPO/bin/rules_block.py" codex-features --config "$CT" --dry-run); then
    echo "$out"; echo "Skipped (see above)."
    [ "$DRY" = 1 ] || note_left "Codex still runs hooks in the shared daemon (the config could not be edited, see above); to set it by hand:" "$DAEMON_CMD"
    return 0
  fi
  echo "$out"
  if printf '%s\n' "$out" | grep -q '^unchanged:'; then :
  elif [ "$ASK" = 1 ]; then
    if ask_yes "Set it (keeping a timestamped backup)?"; then
      python3 "$REPO/bin/rules_block.py" codex-features --config "$CT" || {
        echo "Failed (see above)."; note_left "Codex still runs hooks in the shared daemon (the edit failed); to set it by hand:" "$DAEMON_CMD"; }
    else
      echo "Skipped."; note_left "Codex runs hooks in the shared daemon, so the bus cannot reach its panes; to run them in each pane:" "$DAEMON_CMD"
    fi
  else
    echo "To apply: python3 $(shq "$REPO/bin/rules_block.py") codex-features --config $(shq "$CT")"
    [ "$DRY" = 1 ] || note_left "Codex runs hooks in the shared daemon, so the bus cannot reach its panes; to run them in each pane:" "$DAEMON_CMD"
  fi
  if [ "$DRY" = 0 ] && [ "$(python3 "$REPO/bin/rules_block.py" codex-features --config "$CT" --status 2>/dev/null)" = false ] && daemon_running; then
    echo "A Codex app-server is already running; a new codex still joins it until it is stopped."
    note_left "A running Codex app-server is still joined by every new codex; stop it once:" 'pkill -f "codex app-server"'
  fi
}

# Runtime state lives in one agent-neutral home, ~/.local/state/session-notes (bin/state_home.py).
# An install over an older layout offers to move it: the plan first, one [y/N], and the mover
# itself refuses (changing nothing) while a loop, a reflect or a working pane would be disturbed.
offer_state_home() {
  # --fix-roots (--codex only): the migration itself rewrites Codex's writable_roots first, so a
  # root that contains shared/ is never left behind; the Claude install only refuses on one.
  SH_DIR="${CODEX_DIR:-${CODEX_HOME:-$HOME/.codex}}"
  SH_FLAGS="--codex-dir $(shq "$SH_DIR")"
  [ "$CODEX" = 1 ] && SH_FLAGS="$SH_FLAGS --fix-roots"
  STATE_OK=1   # 0 = the state home was not moved: the writable_roots step below then stays out of it
  echo
  if ! PLAN=$(python3 "$REPO/bin/state_home.py" plan --codex-dir "$SH_DIR" $([ "$CODEX" = 1 ] && echo --fix-roots) 2>&1); then
    echo "State home: skipped"; echo "$PLAN"; STATE_OK=0; return 0
  fi
  echo "State home (~/.local/state/session-notes):"
  echo "$PLAN"
  if printf '%s\n' "$PLAN" | grep -q '^nothing to migrate'; then return 0; fi
  if [ "$DRY" = 1 ]; then :
  elif [ "$ASK" = 1 ]; then
    if ask "Move the runtime state into the state home?"; then
      if ! eval "python3 $(shq "$REPO/bin/state_home.py") migrate $SH_FLAGS"; then
        STATE_OK=0; echo "Not moved (see above); run it again when that is resolved."
      fi
    else STATE_OK=0; echo "Skipped; the old layout stays until you run: python3 $(shq "$REPO/bin/state_home.py") migrate $SH_FLAGS"; fi
  else
    STATE_OK=0; echo "To apply: python3 $(shq "$REPO/bin/state_home.py") migrate $SH_FLAGS"
  fi
}

# The global memory store: ONE store shared by your installed agents (bin/shared_store.py global-*), shared
# in EVERY folder, isolated scopes included. It is opt-in: a
# new install or an upgrade shows the plan and asks one [y/N] (default no); --yes never enables it (it only finishes a copy you already turned on). The old stores are copied, never moved or
# deleted. With one agent installed there is nothing to share yet.
offer_global_store() {
  echo
  if ! GSTATE=$(python3 "$REPO/bin/shared_store.py" global-state 2>&1); then
    echo "Global store: skipped"; echo "$GSTATE"; return 0
  fi
  case $GSTATE in
    shared) echo "Global store: already shared by your installed agents ([global] shared is on)."; return 0 ;;
    single-agent) echo "Global store: not shared (only one agent's home was found). Run this installer again, with or without --codex, once both are installed."; return 0 ;;
    verified-legacy)
      echo "Global store (record verification of the existing shared store):"
      if ! python3 "$REPO/bin/shared_store.py" global-plan; then
        echo "Global store: verification was not recorded (see above)."
        return 0
      fi
      if [ "$DRY" = 1 ]; then return 0
      elif [ "$ASK" = 0 ]; then
        echo "To apply: python3 $(shq "$REPO/bin/shared_store.py") enable-global --confirm-legacy"
      elif ask "Record verification of the existing shared global store?"; then
        python3 "$REPO/bin/shared_store.py" enable-global --confirm-legacy ||
          echo "Global store: verification was not recorded (see above)."
      else
        echo "Skipped recording verification of the existing shared global store."
      fi
      return 0
      ;;
    new|upgrade|unmigrated) ;;
    *) echo "Global store: skipped (unexpected state: $GSTATE)"; return 0 ;;
  esac
  echo "Global store (one store for Claude and Codex):"; echo "(opt-in: one global store shared by your installed agents)"
  if ! python3 "$REPO/bin/shared_store.py" global-plan; then echo "Global store: not switched (see above)."; return 0; fi
  go=0
  if [ "$DRY" = 1 ]; then return 0
  elif [ "$ASK" = 1 ] && { [ "$YES" = 0 ] || [ "$GSTATE" = unmigrated ]; }; then
    # --yes completes the copy only for a user who already turned the flag on (unmigrated)
    if [ "$GSTATE" = unmigrated ]; then q="Finish copying the old stores into the shared global store you turned on (they are kept untouched)?"
    else q="Use ONE global store shared by your installed agents (the old stores are kept untouched)?"; fi
    if ask "$q"; then go=1; fi
    if [ "$go" = 1 ]; then
      python3 "$REPO/bin/shared_store.py" enable-global || echo "Not switched (see above); the old stores are untouched."
    elif [ "$GSTATE" = unmigrated ]; then
      echo "Skipped. [global] shared is already on, so writes to the global store stay refused until the copy runs: python3 $(shq "$REPO/bin/shared_store.py") enable-global"
    else echo "Skipped; the global store stays per agent."; fi
  elif [ "$GSTATE" = unmigrated ]; then
    echo "The copy is still pending ([global] shared is already on). To finish it: python3 $(shq "$REPO/bin/shared_store.py") enable-global"
  else
    echo "Not enabled (the shared global store is opt-in). To turn it on: python3 $(shq "$REPO/bin/shared_store.py") enable-global"
  fi
}

# One note, print only (never writes): this install used a Claude dir other than the config's
# [paths] claude_home, so the checks (which read claude_home unless CLAUDE_CONFIG_DIR is set) would
# look at another folder than the one the skills and hooks went into.
config_dir_note() {
  CH_HOME=$(python3 -c 'import os, sys
sys.path.insert(0, sys.argv[1])
import notes_config
h = notes_config.load()["paths"]["claude_home"]
a, b = os.path.realpath(h), os.path.realpath(sys.argv[2])
same = a == b or (os.path.exists(a) and os.path.exists(b) and os.path.samefile(a, b))
if not same:
    print(h)' "$REPO/bin" "$CLAUDE_DIR" 2>/dev/null) || CH_HOME=""
  [ -n "$CH_HOME" ] || return 0
  echo
  echo "Note: this install used $(tilde "$CLAUDE_DIR"), but [paths] claude_home in your config is $(tilde "$CH_HOME")."
  echo "  Set [paths] claude_home = \"$(tilde "$CLAUDE_DIR")\" so the checks read this folder. For a second login whose"
  echo "  projects/ is a symlink to the first login's, keep claude_home as it is and add the home guard line"
  echo "  (\"autoMemoryEnabled\": false) to ~/.claude/settings.local.json."
}

# Last step of the Claude install: show what `boot_budget.py check` finds (read-only). It reads the
# directory this install wrote to (CLAUDE_CONFIG_DIR, else CLAUDE_HOME, else ~/.claude), in Claude
# mode whatever the shell or config says. An unloaded RESUME.md, a cut MEMORY.md or a missing
# autoMemoryDirectory line is named with the exact fix. Never fails the install on the check's exit code.
post_install_check() {
  config_dir_note
  echo
  if [ "$DRY" = 1 ]; then
    echo "would: run python3 $SHOWN/bin/boot_budget.py --agent claude check (read-only) and print its findings"
    return 0
  fi
  echo "Auto memory and boot-set check (python3 $SHOWN/bin/boot_budget.py --agent claude check, read-only):"
  out=$(CLAUDE_CONFIG_DIR="$CLAUDE_DIR" python3 "$REPO/bin/boot_budget.py" --agent claude check 2>&1) || true
  if [ -n "$out" ]; then echo "$out"; else echo "  no findings."; fi
}

# Background jobs as macOS LaunchAgents (bin/launch_agents.py), one [y/N] each:
# the memory checks every night, and the bus_nudge loop kept running.
offer_jobs() {
  [ "$(uname -s)" = Darwin ] || return 0
  for job in nightly-check bus-nudge; do
    echo
    if [ "$DRY" = 1 ]; then
      python3 "$REPO/bin/launch_agents.py" install "$job" --dry-run | sed -n 1,2p
    elif [ "$ASK" = 1 ]; then
      case $job in
        nightly-check) q="Run the memory checks every night (every installed agent)?" ;;
        bus-nudge) q="Keep the bus_nudge loop running (starts at login, restarts if it exits)?" ;;
      esac
      if ask "$q"; then python3 "$REPO/bin/launch_agents.py" install "$job" --yes; fi
    else
      echo "Optional: python3 $SHOWN/bin/launch_agents.py install $job"
    fi
  done
}

# The private environment description that drives both agents' auto-approval reviewers
# (bin/environment_render.py). Offers the blank template; never writes settings.json or
# config.toml itself: `environment_render.py apply` does that, after showing a diff.
offer_environment() {
  ENV_SRC=$(python3 "$REPO/bin/notes_config.py" 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["environment"]["source"])' 2>/dev/null) \
    || ENV_SRC="$HOME/.config/session-notes/environment.md"
  [ -n "$ENV_SRC" ] || ENV_SRC="$HOME/.config/session-notes/environment.md"
  echo
  if [ -e "$ENV_SRC" ]; then
    echo "Environment file $(tilde "$ENV_SRC") exists. Preview what it renders to, then apply:"
  elif [ "$ASK" = 1 ]; then
    echo "Your environment (what the auto-approval reviewers should trust) is described in $(tilde "$ENV_SRC")."
    if ask "Copy the blank template there (mode 600)?"; then
      mkdir -p "$(dirname "$ENV_SRC")"
      cp "$REPO/templates/environment.md" "$ENV_SRC"; chmod 600 "$ENV_SRC"
      echo "wrote $(tilde "$ENV_SRC"). Fill it in, then:"
    else
      echo "Skipped the environment file. When you want it: cp templates/environment.md $(tilde "$ENV_SRC")"
      return 0
    fi
  else
    echo "To describe your environment: cp $SHOWN/templates/environment.md $(tilde "$ENV_SRC")"
    echo "Fill it in, then:"
  fi
  echo "  python3 $SHOWN/bin/environment_render.py diff     # what would change"
  echo "  python3 $SHOWN/bin/environment_render.py apply    # asks, backs up, then writes"
  if [ "$CODEX" = 1 ]; then
    echo "For Codex, apply --target codex writes sandbox_mode, approval_policy and approvals_reviewer"
    echo "(auto_review) plus the reviewer policy into $(tilde "$CODEX_DIR/config.toml"), and an allow rule for"
    echo "session_bus.py send into $(tilde "$CODEX_DIR/rules/default.rules") (docs/codex.md, Auto-review)."
  fi
}

if [ "$CODEX" = 1 ]; then
  # Codex keeps its own memory under <codex home>/session-notes; nothing here touches ~/.claude.
  CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
  # Note which of the files below do not exist yet, so uninstall can remove one this install created
  # (bin/created_record.py). A file that is already there is never recorded.
  [ "$DRY" = 1 ] || python3 "$REPO/bin/created_record.py" mark --dir "$CODEX_DIR" \
    config.toml hooks.json AGENTS.md rules/default.rules || true
  CODEX_SKILLS="reflect refresh rnr review deeper walkthrough detached nit-sweep"
  echo "Codex skills to link into $(tilde "$CODEX_DIR/skills"): $(echo $CODEX_SKILLS | sed 's/[^ ][^ ]*/$&/g')"
  if [ "$ASK" = 0 ] || ask "Link these $(count "$CODEX_SKILLS") skills?"; then
    run mkdir -p "$CODEX_DIR/skills"
    for name in $CODEX_SKILLS; do
      link "$REPO/skills/codex/$name" "$CODEX_DIR/skills/$name"
    done
  else
    echo "Skipped the skills."
  fi

  # The commands the standing rules and AGENTS.md name (wt, handoff_session, session_peers, bcast,
  # session_bus, bus_nudge ...). Without --bin-dir nothing is linked, as on the Claude path.
  echo
  if [ -z "$BIN_DIR" ]; then
    echo "Commands not linked: pass --bin-dir DIR (a directory on your PATH, for example ~/.local/bin)"
    echo "to link $TOOLS there."
  fi
  link_commands

  offer_state_home

  # Codex may write exactly two directories under the state home: its own state (<home>/codex)
  # and the live-context file's (<home>/live). The shared dir (bus, pane registry) is NOT a
  # writable root, so a sandboxed Codex command cannot forge identity there.
  ROOTS=$(python3 "$REPO/bin/state_home.py" roots --codex-dir "$CODEX_DIR") || { ROOTS=""; echo "Using the default writable roots instead (see above)."; }
  STATE_CODEX=$(printf '%s\n' "$ROOTS" | sed -n 1p)
  LIVE_DIR=$(printf '%s\n' "$ROOTS" | sed -n 2p)
  [ -n "$STATE_CODEX" ] || STATE_CODEX="$HOME/.local/state/session-notes/codex"
  [ -n "$LIVE_DIR" ] || LIVE_DIR="$HOME/.local/state/session-notes/live"
  CODEX_TOML=$(cat <<TOML

# session-notes: the skills find the tools through these, and \$reflect may write its state.
[shell_environment_policy]
set = { SESSION_NOTES = "$REPO", SESSION_NOTES_AGENT = "codex" }

[sandbox_workspace_write]
writable_roots = ["$STATE_CODEX", "$LIVE_DIR"]
TOML
)
  HJ="$CODEX_DIR/hooks.json" CT="$CODEX_DIR/config.toml"
  echo
  CH="$REPO/bin/codex_hooks.py"
  # A refusal (corrupt or unexpected hooks.json) skips this step only; the rest still runs.
  ch() { python3 "$CH" "$@"; }
  hooks_skipped() { echo "Hooks step skipped: $(tilde "$HJ") was left untouched (see above)."; }
  # Every hook command runs through one generated launcher, so hooks.json never names a
  # checkout: reinstalling from another checkout rewrites only the launcher (no re-trust).
  LAUNCHER="$HOME/.local/bin/session-notes"
  LAUNCHER_OK=1
  echo "Launcher for the hooks, $(tilde "$LAUNCHER") (a small script that runs this checkout's hooks):"
  if [ "$DRY" = 1 ]; then
    ch launcher --repo "$REPO" --path "$LAUNCHER" --dry-run || LAUNCHER_OK=0
  elif [ "$ASK" = 1 ]; then
    if PLAN=$(ch launcher --repo "$REPO" --path "$LAUNCHER" --dry-run); then
      case $(printf '%s\n' "$PLAN" | tail -n 1) in
        *"(unchanged)") echo "The launcher is current." ;;
        *)
          printf '%s\n' "$PLAN"
          if ask "Write it?"; then
            ch launcher --repo "$REPO" --path "$LAUNCHER" || LAUNCHER_OK=0
          else
            echo "Skipped the launcher."; LAUNCHER_OK=0
          fi ;;
      esac
    else
      LAUNCHER_OK=0
    fi
  else
    echo "Write it by hand with:"
    echo "  python3 '$CH' launcher --repo '$REPO' --path '$LAUNCHER'"
  fi
  echo
  echo "Hooks for $(tilde "$HJ"): boot load, time sense, bus mail, pane registry, em-dash guard."
  echo "An existing file is refreshed: only this repo's hook entries change, yours are kept."
  if [ "$LAUNCHER_OK" = 0 ]; then
    echo "Hooks step skipped: no launcher for them to run through."
  elif [ "$DRY" = 1 ]; then
    ch merge --repo "$REPO" --file "$HJ" --launcher "$LAUNCHER" --dry-run || hooks_skipped
  elif [ "$ASK" = 1 ]; then
    if ch merge --repo "$REPO" --file "$HJ" --launcher "$LAUNCHER" --dry-run; then
      if ask "Write it (keeping a .bak-session-notes copy)?"; then
        ch merge --repo "$REPO" --file "$HJ" --launcher "$LAUNCHER" | tail -n 1
      else
        echo "Skipped hooks.json."
      fi
    else
      hooks_skipped
    fi
  else
    echo "Merge into $(tilde "$HJ") by hand, or run:"
    echo "  python3 '$CH' merge --repo '$REPO' --file '$HJ' --launcher '$LAUNCHER'"
    ch show --launcher "$LAUNCHER"
  fi
  echo
  if [ "$ASK" = 1 ] && ! grep -q -E '^\[(shell_environment_policy|sandbox_workspace_write)\]' "$CT" 2>/dev/null; then
    echo "Would append to $(tilde "$CT"):"; echo "$CODEX_TOML"
    if ask "Append it (keeping a .bak-session-notes copy)?"; then
      if [ -e "$CT" ]; then cp "$CT" "$CT.bak-session-notes"; fi
      printf '%s\n' "$CODEX_TOML" >> "$CT"; echo "appended to $(tilde "$CT")"
      # Only now: a writable root must exist before the sandbox can write under it.
      mkdir -p "$STATE_CODEX" "$LIVE_DIR"
    else
      echo "Skipped config.toml."
    fi
  elif grep -q '^\[sandbox_workspace_write\]' "$CT" 2>/dev/null && [ "$STATE_OK" = 0 ]; then
    echo "writable_roots left as they are: the state home was not moved (see above), and the roots follow it."
  elif grep -q '^\[sandbox_workspace_write\]' "$CT" 2>/dev/null; then
    # The table exists: rewrite only the managed writable_roots entries, keep yours.
    if ! RO=$(python3 "$REPO/bin/state_home.py" codex-roots --codex-dir "$CODEX_DIR" --config "$CT" 2>&1); then
      echo "$RO"; echo "Skipped writable_roots (see above)."
    else
      echo "$RO"
      case $RO in
        "unchanged"*) ;;
        *)
          if [ "$ASK" = 1 ]; then
            if ask "Update writable_roots (keeping a .bak-session-notes copy)?"; then
              if python3 "$REPO/bin/state_home.py" codex-roots --codex-dir "$CODEX_DIR" --config "$CT" --apply > "$CT.roots-out" 2>&1; then
                tail -n 1 "$CT.roots-out"
              else cat "$CT.roots-out"; echo "writable_roots NOT updated (see above)."; fi
              command rm -f "$CT.roots-out"
            else echo "Skipped writable_roots."; fi
          else
            echo "To apply: python3 $(shq "$REPO/bin/state_home.py") codex-roots --codex-dir $(shq "$CODEX_DIR") --apply"
          fi ;;
      esac
    fi
    if ! grep -q '^\[shell_environment_policy\]' "$CT" 2>/dev/null; then
      echo "Add to $(tilde "$CT") by hand:"
      printf '[shell_environment_policy]\nset = { SESSION_NOTES = "%s", SESSION_NOTES_AGENT = "codex" }\n' "$REPO"
    fi
  else
    echo "Add to $(tilde "$CT") by hand, merging into any table of the same name:"; echo "$CODEX_TOML"
    echo "Then create those directories (a writable root must exist): mkdir -p $(tilde "$STATE_CODEX") $(tilde "$LIVE_DIR")"
  fi
  # The desktop app ignores writable_roots, so each write to the store is an approval prompt.
  # Saves go through one fixed command line; this rule approves exactly that line, nothing else.
  RULES="$CODEX_DIR/rules/default.rules"
  CODEX_RULES=$(cat <<RULE
prefix_rule(pattern=["/bin/zsh", "-lc", "python3 $REPO/bin/codex_save.py commit"], decision="allow")
prefix_rule(pattern=["python3", "$REPO/bin/codex_save.py", "commit"], decision="allow")
RULE
)
  echo
  if grep -qF "$REPO/bin/codex_save.py\", \"commit\"" "$RULES" 2>/dev/null; then
    echo "$(tilde "$RULES") already approves codex_save.py commit."
  elif [ "$ASK" = 1 ]; then
    echo "Would add to $(tilde "$RULES") (approves only the exact save command, so the app stops asking):"
    echo "$CODEX_RULES"
    if ask "Add it?"; then
      run mkdir -p "$CODEX_DIR/rules"
      if [ -e "$RULES" ]; then cp "$RULES" "$RULES.bak-session-notes"; fi
      printf '%s\n' "$CODEX_RULES" >> "$RULES"; echo "added to $(tilde "$RULES")"
    else
      echo "Skipped the rule; the app will ask once per save."
    fi
  else
    echo "Add to $(tilde "$RULES") by hand:"; echo "$CODEX_RULES"
  fi
  # The standing rules and the memory lines live in one marked block, rewritten on every
  # install, so an older install gets the newer sections too. Without the memory lines, a
  # "remember X" turn makes Codex hand-write the store before any skill loads.
  AG="$CODEX_DIR/AGENTS.md"
  echo
  echo "Standing rules and session-notes lines for $(tilde "$AG") (read by Codex at every session start):"
  offer "Write the block (keeping a timestamped backup)?" apply --file "$AG"
  offer_global_store
  # Models are set once, in config [models] (bin/notes_config.py DEFAULTS), read by rules_block.py. Top-level keys go before the first [table].
  echo
  echo "Default model and effort for $(tilde "$CT"), only where unset:"
  offer "Set them (keeping a timestamped backup)?" codex-defaults --config "$CT"
  offer_daemon
  echo
  echo "Profiles for sub-agent roles in $(tilde "$CODEX_DIR") (codex -p build, codex -p review; never overwritten):"
  offer "Create the missing ones?" profiles --dir "$CODEX_DIR"
  cat <<'TXT'

Trust new or changed hooks: /hooks in the Codex CLI, or Settings > Hooks in the desktop app.
Codex trusts the exact hook definition, so any change to an entry (even its timeout) may need
trusting again; an untrusted hook silently does not run.
Bus mail rides the next prompt when the hook runs inside the pane: `daemon_auto_start = false`
under [features] in config.toml (set above, or by `codex features disable daemon_auto_start`) or
`codex --no-daemon` for one launch; otherwise bus_nudge falls back to the pull line. A daemon
that is already running is still joined: stop it once. The first nudge to a freshly launched
Codex pane uses the pull line until its hooks have run once (by design).
Details: docs/codex.md
TXT
  offer_environment
  offer_jobs
  exit 0
fi

# As on the Codex path: record the files this install is about to create (bin/created_record.py).
[ "$DRY" = 1 ] || python3 "$REPO/bin/created_record.py" mark --dir "$CLAUDE_DIR" settings.json CLAUDE.md || true

if [ "$ASK" = 1 ]; then
  echo "Skills to link into $(tilde "$SKILLS_DIR"): $(echo $SKILLS | sed 's/[^ ][^ ]*/\/&/g')"
fi
if [ "$ASK" = 0 ] || ask "Link these $(count "$SKILLS") skills?"; then
  run mkdir -p "$SKILLS_DIR"
  for name in $SKILLS; do
    link "$REPO/skills/$name" "$SKILLS_DIR/$name"
  done
else
  echo "Skipped the skills."
fi

link_commands

# The hook table lives in bin/setup_claude.py (CLAUDE_HOOKS), the one source the nightly check reads too.
HOOKS_JSON=$(python3 "$REPO/bin/setup_claude.py" hooks-json --shown "$SHOWN" --all)

if [ "$ASK" = 1 ]; then
  set -- ; [ "$YES" = 1 ] && set -- --yes
  echo
  python3 "$REPO/bin/setup_claude.py" hooks --settings "$CLAUDE_DIR/settings.json" --json "$HOOKS_JSON" \
    --env "SESSION_NOTES=$REPO" --env "CLAUDE_CODE_SUBAGENT_EFFORT=medium" "$@"
  echo
  python3 "$REPO/bin/setup_claude.py" claude-md --file "$CLAUDE_DIR/CLAUDE.md" --snippet "$REPO/CLAUDE.snippet.md" "$@"
  echo
  echo "Standing rules for $(tilde "$CLAUDE_DIR/CLAUDE.md") (@import lines):"
  offer "Add them (keeping a timestamped backup)?" claude-apply --file "$CLAUDE_DIR/CLAUDE.md"
  offer_global_store
  echo
  echo "Global store @imports for $(tilde "$CLAUDE_DIR/CLAUDE.md") (a marked block; lines outside it are never touched):"
  offer "Add them (keeping a timestamped backup)?" global-import --file "$CLAUDE_DIR/CLAUDE.md"
  CHECK="python3 $SHOWN/bin/session_peers.py"
  [ -n "$BIN_DIR" ] && [ -L "$BIN_DIR/session_peers" ] && CHECK="session_peers"
  cat <<EOF

Check, inside tmux: $CHECK
EOF
  offer_environment
  offer_state_home
  offer_jobs
  post_install_check
  exit 0
fi

CD_SHOWN=$(tilde "$CLAUDE_DIR")
cat <<EOF

Next steps (by hand, on purpose):
1. In $CD_SHOWN/settings.json, so the skills find the tools, add to "env":  "SESSION_NOTES": "$REPO"
   and, unless it already has a value, "CLAUDE_CODE_SUBAGENT_EFFORT": "medium" (the default effort for sub-agents)

2. Merge into the "hooks" object of $CD_SHOWN/settings.json:
$HOOKS_JSON

3. Paste into a CLAUDE.md ($CD_SHOWN/CLAUDE.md, or one project's), so Claude knows the commands:
$(python3 "$REPO/bin/rules_block.py" snippet --file "$REPO/CLAUDE.snippet.md" 2>&1)

4. Add the standing rules to the same CLAUDE.md (or run: python3 $SHOWN/bin/rules_block.py claude-apply --file $CD_SHOWN/CLAUDE.md):
$(python3 "$REPO/bin/rules_block.py" claude-lines 2>&1)

5. So Claude loads the global memory store (a marked block; run after any switch to the shared store below):
   python3 $SHOWN/bin/rules_block.py global-import --file $CD_SHOWN/CLAUDE.md

Optional: config.example.toml lists project scopes. Check, inside tmux: python3 $SHOWN/bin/session_peers.py
EOF
offer_environment
offer_state_home
offer_global_store
offer_jobs
post_install_check
