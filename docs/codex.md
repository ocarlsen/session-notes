# session-notes in Codex

The memory loop (`$refresh`, `$reflect`, `$rnr` and the boot-time load of the
index and RESUME) runs in OpenAI Codex, in both the CLI and the desktop app.
They share `~/.codex`, so one install covers both. Codex also gets the per-prompt hooks
Claude Code gets (time sense, the pane registry, bus mail, the em-dash guard); see Hooks.

## Two agents, two memories

Codex keeps its own store under `~/.codex/session-notes/`. It starts empty and
never reads or writes `~/.claude`, and Claude never touches the Codex store.
One `~/.config/session-notes/config.toml` serves both agents.
`SESSION_NOTES_AGENT=codex` (which the install sets for Codex) tells each tool
which side it is on:

| | Claude Code | Codex |
|---|---|---|
| global store | `~/.claude/projects/<home>/memory` | `~/.codex/session-notes/global` (both: ONE shared store when `[global] shared = true`, below) |
| project store | a configured scope's store | `~/.codex/session-notes/projects/<encoded root>` |
| project root | the configured scope | the configured scope, else the cwd's git root |
| reflect lock and state | `~/.local/state/session-notes/claude` (see below) | `~/.local/state/session-notes/codex` |
| session id | `CLAUDE_CODE_SESSION_ID` | `CODEX_THREAD_ID` |
| boot load | `@import` in CLAUDE.md | the SessionStart hook |
| instruction files | CLAUDE.md | AGENTS.md |

**Shared store (opt-in).** The default is two separate stores. A scope with `shared_store = true` has one project store for both
agents, at `~/.local/share/session-notes/stores/<encoded root>` (`paths.shared_stores_dir`), so a
fact either agent saves reaches the other's next session. The Codex side needs nothing else: the
SessionStart hook, `codex_save.py` and `boot_budget.py --agent codex` all read the resolved store.
`codex_save.py` accepts that root (and still refuses any other path outside the Codex home). The
Claude side needs `autoMemoryDirectory` in the scope's `.claude/settings.local.json`:
`python3 bin/shared_store.py settings-line --scope NAME` prints it, with the `@import` lines that go with it. See `docs/tools.md` (shared store).

**Shared global store (`[global] shared = true`).** The global store (index, REFERENCE.md,
RESUME.md, memory files) can be ONE store for both agents too, at
`~/.local/share/session-notes/stores/<encoded home>`, in every folder (isolated scopes included;
a `live = "none"` scope still never shares its SCOPE store). `harness:` labels stay optional. It is
opt-in: `install.sh` asks one `[y/N]` (default no) after a preview
(`shared_store.py global-plan`, then `enable-global`, which copies, verifies and leaves the old
stores untouched). Codex loads it through a SECOND SessionStart handler, `codex_global_start`,
registered with `additionalContextLimit = 30000` tokens (`codex_hooks.GLOBAL_CONTEXT_TOKENS`), so
the full MEMORY.md and the global RESUME.md load with no spill; REFERENCE.md stays the cold index.
The project handler then loads only the project store and the live block, with its caps unchanged.
Both agents take `<global store>/.reflect.lock` on every reflect, and the `codex_save.py commit`
command line is unchanged, so the one saved approval rule still covers it.

**Turning it off.** (1) Delete the marked `[global]` block from the config (if you wrote `[global] shared = true` by hand, set `shared = false` or remove the key); with `shared` off, Codex
reads its own store again with no rerun. (2) For Claude, run
`python3 bin/rules_block.py global-import --file ~/.claude/CLAUDE.md`: it rewrites the marked
`@import` block in CLAUDE.md to point at the per-agent (old) global store, or removes the block if
CLAUDE.md already imports those files itself. (3) If you set `autoMemoryDirectory` for your home folder
(`shared_store.py settings-line --scope global`), remove that line from
`<home>/.claude/settings.local.json`. (Keep that line while you use the shared store: with it, a session in your
home folder loads the shared index once; without it Claude also reads the old home store natively. Remove it only
when you turn the shared store off.) The old stores were copied, never moved, so they are still there;
anything written to the shared store since is not copied back.

In codex mode a resolved store under `paths.claude_home` is a config error, not
a warning. `python3 bin/notes_config.py --stores` prints the stores for the
current folder.

Runtime state lives in one agent-neutral home, `~/.local/state/session-notes` (a fixed path, no
`$XDG_STATE_HOME` lookup), so removing either agent cannot take shared state with it:

| directory | holds | Codex may write it |
|---|---|---|
| `shared/` | the bus mailbox, bcast's log, pane state, the pane registry, the nudge lock, `last-check.json` | no: a sandboxed Codex command must not be able to forge the bus or a pane's identity |
| `claude/`, `codex/` | each agent's reflect lock, `review/`, `time-sense/`, `errors/` | `codex/` only |
| `live/` | `live-context.md` | yes |

`install.sh` offers to move an older layout there (`python3 bin/state_home.py plan` shows the
moves, `migrate` makes them). It moves a fixed list of session-notes file names, never whole
directories, follows a link to its real target, and leaves no compatibility link behind. It
refuses, changing nothing, while the bus_nudge loop holds its lock, a reflect is in progress or a
pane is working. An explicit `paths.state_dir` in the config still wins, unchanged. It holds no memory.

## Install

```sh
sh install.sh --codex --dry-run --bin-dir ~/.local/bin   # see what it would do
sh install.sh --codex --bin-dir ~/.local/bin
```

It asks `[y/N]` before each step:

1. Link the eight Codex skills (`$reflect`, `$refresh`, `$rnr`, `$review`, `$deeper`, `$walkthrough`, `$detached`, `$nit-sweep`) into `~/.codex/skills/`.
   Then link the commands the rules and `AGENTS.md` tell Codex to run (`wt`, `handoff_session`,
   `session_peers`, `bcast`, `session_bus`, `bus_nudge`, and the memory tools) into `--bin-dir`,
   which must be on the `PATH` your Codex shell sees (the desktop app's `PATH` lacks `~/.local/bin`
   unless your shell profile adds it). Without `--bin-dir` no command is linked and the install says so.
2. Write the hook launcher, `~/.local/bin/session-notes`: a small generated script with
   this checkout's path baked in (see Hooks below). It refuses to overwrite a file at that
   path that is not a session-notes launcher.
3. Register the hooks in `~/.codex/hooks.json`. Every command goes through the launcher.
   An existing file is refreshed, not skipped: only session-notes entries are replaced
   (old-form entries from any checkout too, so they do not pile up), and every other entry
   and event is kept. The step shows a diff first and keeps a `.bak-session-notes` copy.
4. Append two tables to `~/.codex/config.toml` (keeping a `.bak-session-notes`
   copy). `shell_environment_policy.set` gives the skills `SESSION_NOTES` and
   `SESSION_NOTES_AGENT`. `sandbox_workspace_write.writable_roots` lets
   `$reflect` write its state (`~/.local/state/session-notes/codex`) and the live file
   (`.../live`) from the CLI's default sandbox, and never the shared dir. If the
   `[sandbox_workspace_write]` table already exists, only those two managed entries are
   rewritten (preview and `[y/N]` first; the old session-notes entries go, yours stay); a root
   of your own that contains `shared/` is refused and named, never edited. If
   `[shell_environment_policy]` is missing, its text is printed.
5. Write a marked block (`<!-- session-notes:begin ... -->` to
   `<!-- session-notes:end -->`) into `~/.codex/AGENTS.md`, rewritten on every
   install so an older install gets the newer sections too. It holds
   [`AGENTS.snippet.md`](../AGENTS.snippet.md) (only `$reflect` writes the store;
   without it a "remember this" turn makes Codex write memory files by hand before
   any skill loads), the standing rules `rules/core.md`
   (plus `rules/workflow.md` and `rules/review-contract.md` when `[workflow] enabled` is
   true), and an optional private addendum (config key
   `rules.local`). The same step sets a default model and effort in `config.toml`
   only where unset, and offers `build` and `review` profiles (`codex -p build`).
6. Add two lines to `~/.codex/rules/default.rules` that approve exactly one
   command, `python3 <repo>/bin/codex_save.py commit`, so the desktop app saves
   memory without asking (see Saving memory below).

### Codex only

A machine with Codex and no Claude Code needs nothing else: `install.sh --codex` is a complete
install, and so is `install.sh --claude` on a machine with no Codex: either goes first, or alone. It links the same commands the Claude install links (one shared step in `install.sh`),
writes nothing under `~/.claude` and never creates it (neither do the hooks, the bus or the nudge
loop at runtime: their state is in `~/.local/state/session-notes`), and offers the nightly memory checks and
the `bus_nudge` LaunchAgent on macOS. What it does not set up: the Claude-only pieces
(`~/.claude/settings.json` hooks, the `CLAUDE.md` import, the `/find-session` skill) and the
tmux itself, which the tmux commands need and you install yourself. `make selftest-watch ARGS="--codex-alone"`
runs the live suite that way: a sandbox home with no Claude install, only
`install.sh --codex`, and the Codex column only. In your own shell (outside a Codex session)
`handoff_session` launches Codex when no `claude` binary resolves; `--cli codex` says so explicitly.

Install from the main checkout, not from a linked git worktree: every `install.sh` run (Claude
and Codex alike, and `codex_hooks.py merge` and `launcher`) refuses a worktree up front, before
any step or prompt, because `wt merge` deletes it. To preview a branch, install from a copy of
the checkout without `.git`, or from the main checkout.

Then trust the new or changed hooks (next section).

## Hooks

`install.sh --codex` registers these in `~/.codex/hooks.json`. Every command has the form
`SESSION_NOTES_AGENT=codex <launcher> hook <name>`, with the launcher's absolute path (the
desktop app's PATH lacks `~/.local/bin`):

| Event | Hooks |
|---|---|
| SessionStart | `codex_session_start` (boot load), `codex_global_start` (the shared global store, 30,000-token limit; silent unless `[global] shared`), `launch_warning`, `session_pane_registry` |
| UserPromptSubmit | `time_sense`, `session_bus_hook`, `merge_consent` (records the user's yes to a `merge #N?` question, read from the rollout; `wt merge` only audits it, see "What the gate does and does not protect" in docs/tools.md) |
| Stop | `session_bus_hook` |
| PreToolUse (`Bash`, `apply_patch`) | `checkout_guard`: refuses an edit of a tracked file on the default branch of a main checkout (the patch text is read for its target paths, and a shell write such as a redirect, `tee`, `sed -i`, `cp`/`mv`/`rm` is judged the same way), a raw `gh pr merge`, and destructive git on a dirty tree. A refusal blocks the tool call and the model is shown the reason |
| PostToolUse (`apply_patch`) | `em_dash_guard`, which checks only the lines a patch adds |

**The launcher.** `python3 bin/codex_hooks.py launcher --repo <checkout>` writes the script
(`--path FILE` to put it elsewhere, `--dry-run` to print it). It runs
`<checkout>/hooks/<name>.py` with stdin, environment and arguments passed through;
`session-notes repo` prints the checkout it points at. Rewriting it with the same checkout
changes nothing.

The output shape is Claude's (`hookSpecificOutput.additionalContext`), so the same scripts
serve both. The differences are small: Codex has no Notification event, so there is no
idle-prompt hook; `time_sense.py` tells Codex to run `$refresh` where it tells Claude
`/refresh`; and file edits arrive as `apply_patch` with the patch text.

**Refresh.** Rerunning the install updates the file in place through `bin/codex_hooks.py`.
It replaces only this repo's entries: a command with the `SESSION_NOTES_AGENT=codex` prefix
that runs `<launcher> hook <name>` for one of the hooks above (the launcher may be at any
path), or the older form that ran `python3 <checkout>/hooks/<script>.py` (so entries from a
moved or removed checkout are migrated, not duplicated). Everything else, including your
private hooks, is kept, and nothing is written when nothing changed, so a second run is a
no-op. A file whose `hooks` shape is unexpected is refused untouched.
`python3 bin/codex_hooks.py merge --repo <checkout> --file ~/.codex/hooks.json --dry-run`
shows the diff.

**Trust.** Codex runs a hook only after you trust it, and it trusts the exact hook
definition: a new hook, or any change to an entry (the command, the timeout, a limit),
may need trusting again, and until then the hook is silently skipped. Open `/hooks` in the
CLI, or Settings > Hooks in the desktop app, after every install that changed something.

**Moving or removing a checkout.** hooks.json does not name a checkout, so its bytes are the
same whichever checkout installs: run `install.sh --codex` from the checkout that stays and
the launcher is rewritten and hooks.json is unchanged, so no hook needs trusting again. (A
running Codex session needs no restart either: the launcher is read on each hook run.) The
other things the installer writes still point at the checkout they were installed from: the
skill links, the `SESSION_NOTES` value in config.toml and the lines in `rules/default.rules`.
A later change moves them to the launcher; until then, fix them by hand when you move a
checkout. Until you reinstall, a missing checkout is survivable: an informational hook prints
one warning line and passes, so prompts keep working. A guard hook fails closed with exit 2.
For a PreToolUse guard (`checkout_guard`) that blocks the tool call. For
`em_dash_guard`, which is PostToolUse, the edit has already happened, and the model is told
the check did not run. `codex_hooks.py merge` warns about any entry, ours or not, whose script
or launcher is missing, or whose launcher's checkout lacks the script.

**The checkout guard.** Codex 0.171 sends `checkout_guard` a PreToolUse payload with
`tool_name` `Bash` and `tool_input.command` (a string) for a shell command, and `tool_name`
`apply_patch` with the whole patch text in `tool_input.command`; both carry `cwd`. The guard
exits 2 with one paragraph on stderr, and Codex then refuses the tool call and shows the model
that text ("Command blocked by PreToolUse hook: checkout_guard: ..."). The recorded payloads
(identifiers scrubbed) are `tests/fixtures/codex_pretooluse_*.json`, and the guard's selftest
runs against them. It is a new hook, so trust it once after installing (`/hooks`). To refuse
nothing it should not, exempt repos in the config's `[checkout_guard]` section; see
`docs/tools.md`.

**Known limits of the guard under Codex** (read from the Codex 0.171 source, not observed live):
- `write_stdin` sends no PreToolUse hook: text typed into a shell that is already running was
  judged when that shell started, so a `gh pr merge` or `git reset --hard` typed into it later is
  never shown to the guard.
- Only exit code 2 with text on stderr blocks a call. Any other failure of the hook is a failed
  hook and the call proceeds. In particular a launcher file that is gone makes the shell exit 127
  (the "guard hooks fail closed" rule covers a missing script or checkout behind a working
  launcher, not a missing launcher), and the hook's 10 second timeout is longer than one 8 second
  git call inside the guard, so a very slow `git status` on a large dirty tree can end as a timed-out
  hook and let the call through.
- Shell coverage of `apply_patch` is exactly: the direct `apply_patch` tool, the `applypatch`
  alias, literal `cd <dir> &&` (or `;`) chains in front of it, and `bash -c "..."` with the body
  inline. The patch is judged from BOTH the directory the tool call started in and the directory
  the guard tracks through `cd`, and refused if either refuses (the guard cannot resolve every
  `cd`: `cd "$PWD"`, a subshell, a failed `cd`, `popd`). The cost: `cd <linked worktree> &&
  apply_patch` from a session whose directory is the main checkout is refused, as it was before
  this change. Everything else through the shell is NOT covered, and was not before: `eval`,
  variables, `$'...'`, `printf` or a redirect into `apply_patch`, `xargs`, `cd --` or `cd -P`,
  `builtin cd`, and a heredoc body inside `bash -c "...\nEOF\n"`. Other shell writes
  (`sed -i`, redirects) are not covered either, as under Claude Code.

## Sessions and the bus

With the hooks trusted and Codex started as `codex --no-daemon` (or with the shared daemon
turned off in config), bus mail arrives the way it does in Claude Code: `bus_nudge.py` types
its one fixed line into an idle pane, and the pane's UserPromptSubmit hook injects the mail,
fenced and attributed to its sender, on that prompt. Hooks run as children of the TUI only
in that mode, so they see `TMUX_PANE` and can say which pane they are in. `bus_nudge` checks
this per pane (a `--no-daemon` codex in the pane's process tree, or a pane-registry entry the
hook wrote from inside the pane). If a pane was nudged and still shows the mail unoffered on
a later tick, its hook did not run (usually an untrusted hook), and the next nudge is the
pull line below.

Without it (default daemon mode, where hooks run in the shared background process with no
`TMUX_PANE`), the fallback is the pull: `bus_nudge.py` types a different fixed line asking
the pane to run `session_bus.py inbox --nudged --as <session>:<created>`, and the mail
arrives as that command's output, again fenced and attributed. The loop reads the address
from tmux, because a Codex shell often cannot: the sandbox refuses the tmux socket, and a
resumed session (`codex resume`) runs commands in the daemon.

A staged handoff spec (`handoff_session.py` parks it with `send --staged`) is the exception:
`bus_nudge.py` types nothing into that pane until the human's own typed prompt delivers the
spec, so the pane stays idle. That delivery needs the bus hook to run in the pane: a Codex
pane started with `--no-daemon` and with its hooks trusted in `/hooks`. In the default daemon
mode, or with an untrusted hook, the typed prompt delivers nothing and the pull cannot show
the spec either, so the spec stays unoffered and the pane stays held. Other mail to that
session waits behind the spec, and everything expires after 24h; `bus_nudge` says so in its
HOLDING line. A spec parked by a plain `send` is not protected.

The desktop app has no tmux pane, so the bus does not reach it. The time-sense, pane-registry
(a no-op without tmux) and em-dash hooks do run there once trusted.

`bcast` reaches Codex panes too, but only when the input box is empty and idle (never an
approval prompt, a running turn or typed text). A bare slash command such as `/refresh`
goes to Claude panes only: Codex rejects one it does not know and leaves it typed in the box.

Sending FROM Codex works when Codex is started with `codex --no-daemon`, and each send is
approved to run outside the sandbox. `send` names the sender by asking tmux about its own
pane, so it needs both:
- **`--no-daemon`, or `daemon_auto_start = false`:** by default every Codex session runs its
  commands in one shared background process (`codex app-server`) that may have started outside
  tmux, so a command has no `TMUX_PANE` and cannot say which session is sending. With
  `--no-daemon`, commands run from the pane and keep it. The setting that makes a plain `codex`
  do the same is `daemon_auto_start = false` under `[features]` in `~/.codex/config.toml`:
  `install.sh --codex` offers it (`[y/N]` like the other edits; `--yes` sets it, and if declined the closing "Left for you" block gives the one-time command) and writes the key
  directly, never by running `codex`. `codex features disable daemon_auto_start` is the one-time
  per-machine form of the same setting, and `uninstall` removes the line when its session-notes
  marker comment is still above it. A daemon that is already running is still joined by a new
  `codex`, so stop it once (`pkill -f "codex app-server"`); the install's closing "Left for you"
  block says so when it sees one. The first nudge to a freshly launched Codex pane uses the pull
  form until the pane registry has seen its hooks run (by design); later nudges are inline.
- **Approval outside the sandbox:** the sandbox refuses the tmux socket, so the lookup fails
  inside it. Approve the send when Codex asks, or let `environment_render.py apply --target
  codex` add the allow rule for `<bin>/session_bus.py send` (see Auto-review below). That rule
  also covers `send --all --broadcast-confirm`, which reaches every session at once.

To let the read-only session tools run without an approval prompt each time, add rules
like these to `~/.codex/rules/default.rules` (replace `<bin>` with the directory holding
`session_bus.py`, as an absolute path). Nothing that types into a pane is allowed:
`send-keys` still asks, and `session_bus.py send` is allowed only by the marked rule that
`environment_render.py apply --target codex` writes.

```
prefix_rule(pattern=["tmux", ["list-sessions","list-panes","display-message"]], decision="allow")
prefix_rule(pattern=["tmux", "capture-pane", "-p"], decision="allow")
prefix_rule(pattern=["python3", "<bin>/session_bus.py", ["inbox","peers"]], decision="allow")
```

The marked block that `environment_render.py apply --target codex` writes allows exactly this:

- `python3 <bin>/session_bus.py send ...` (the send rule above).
- Only on opt-in: `python3 <repo root>/bin/make_check.py`. The rule names a fixed wrapper, not
  `make`: the wrapper refuses every argument (exit 2) and runs only `make -C <repo root> check`,
  so trailing arguments cannot pick another target. It is opt-in because it runs the checked-out
  code unsandboxed with no prompt: whatever is checked out in this repo, including a PR head you
  detached to for a review, runs its tests and leak scan with your full access. It also means
  any edit a Codex session makes in this checkout (to the `Makefile`, a test, a `bin/` script),
  which its sandbox allows, then runs unsandboxed without a prompt: opting in removes the sandbox
  for Codex sessions rooted in this checkout. The `session_bus.py send` rule has the same
  property for `bin/session_bus.py` and what it imports. Leave it off unless that trade is worth
  one fewer approval per review.
  `apply --target codex` asks a y/N question (default no) in a terminal when the block has no such
  rule; `--make-check yes` adds it and `--make-check no` removes it. Without a terminal and
  without `--yes` or a flag, an existing choice is kept and nothing is asked; with `--yes` and no
  flag, an existing choice is kept and a first apply means no. If the installed line names a
  different checkout than the one applying, `apply` says it drops that line when it writes. The
  choice lives in the installed block (no config key), so `apply`, `diff`, `check` and the
  nightly check treat the line as wanted when present and never report drift over it.

Deliberately NOT allowed: `gh`, `git`, and `review.py prepare` or `post`. A prefix rule admits
any trailing arguments, an allowed command runs outside the sandbox with no prompt, and it runs
in a working directory the caller picks. `review.py prepare` runs `git fetch` in the current
repo, and `gh` also runs git there, so that repo's own `.git/config` (for example
`remote.origin.uploadpack`) can make an allowed command run any program. `git` takes
`--upload-pack=<cmd>` itself. `review.py post` publishes a comment, so a human approval stays in
the loop.

A Codex `$review` asks for approval on these, measured in a live run (Codex 0.172, 2026-12-04):

- `make_check.py`, unless you opted in. It first runs inside the sandbox and fails there,
  because a self-test opens a loopback socket the sandbox refuses; Codex then asks to rerun it
  outside.
- `review.py prepare`, which needs the network to fetch the PR (the `gh` reads run inside it,
  so they do not prompt on their own).
- `review.py post`, which publishes the verdict.

The reviewer sub-agent runs without a prompt. Answer `y` (Yes, proceed) on each, never `p`:
`p` saves a rule that allows that command prefix with any trailing arguments from then on.

## Auto-review

Codex can route approval prompts to an automatic reviewer instead of you. Its `[auto_review]
policy` value is Markdown that REPLACES the whole bundled reviewer policy ("omitted rules drop
out of the replacement"; a blank value is ignored), so it cannot hold just your environment.
`bin/environment_render.py` builds the full policy: the bundled one, byte for byte, with the
entries of your environment file added at the end of its `## Environment Profile` section.

- **Source:** one private Markdown file (`environment.source`, default `environment.md` beside
  the config; start from `templates/environment.md`). The same file becomes Claude Code's
  `autoMode.environment`. Each non-blank line outside HTML comments is one entry.
- **Pinned policy:** `templates/codex-auto-review-policy.md` is Codex's
  `codex-rs/prompts/templates/guardian/policy.md` at tag `rust-v0.171.0` (Apache-2.0, OpenAI;
  see `NOTICE`). The script holds the tag and sha256 as constants and refuses to run if the
  file's hash differs.
- **What `apply --target codex` writes:** one marked block in `<codex_home>/config.toml`,
  placed after the leading top-level keys and before the first `[table]`:
  `sandbox_mode = "workspace-write"`, `approval_policy = "on-request"`,
  `approvals_reviewer = "auto_review"` and `auto_review.policy = """..."""`. It refuses, naming
  the line, if the file already sets any of those keys (or has an `[auto_review]` table)
  outside the block; resolve that by hand. It also keeps one marked block in
  `<codex_home>/rules/default.rules` with `prefix_rule(pattern=["python3",
  "<bin>/session_bus.py", "send"], decision="allow")` for this repo's `bin` (and
  `<claude_home>/bin` when it resolves to the same file). Lines outside the blocks are never
  touched. Every write takes a `.bak-environment-<timestamp>` copy first.
- **Worktrees:** `apply --target codex` refuses when this repo's `bin` is in a linked git
  worktree, because the allow rules would name a directory that is deleted when its branch
  merges; apply from the main checkout. `--allow-worktree` overrides that, for testing a branch.
  `diff` and `check` always run. Only the newest three `.bak-environment-*` copies of each file
  are kept.
- **Day to day:** `environment_render.py diff` shows what would change (silent when equal),
  `apply` asks and writes. `nightly_check.py` runs the same comparison for each installed
  target and reports drift.
- **Updating the pin:** `environment_render.py upstream` fetches the bundled policy at the
  installed Codex version's tag and reports when it differs from the vendored copy; the
  nightly check runs it too. To move to a newer policy: copy the new
  `policy.md` over `templates/codex-auto-review-policy.md`, review the diff, then set
  `POLICY_TAG` and `POLICY_SHA256` in `bin/environment_render.py` (`shasum -a 256` the file)
  and `apply` again.

## How the pieces map

- **Boot load.** AGENTS.md has no `@import`, so `hooks/codex_session_start.py`
  returns the global and project MEMORY.md and RESUME.md as
  `additionalContext` on `startup`, `resume` and `compact`. Codex spills hook
  output over the handler's `additionalContextLimit` to a file and shows only a
  preview. To keep that from happening silently, the hook caps itself at
  `agent.codex_boot_bytes` (24,000 characters by default). A MEMORY.md that does not fit is
  replaced by a line naming its path; a RESUME.md that does not fit is cut to
  fit instead, oldest entries first (headings stay, one `(N older lines not
  shown; read <path>)` marker), and files packed after it keep the room they
  would have had. Only a RESUME with nothing of its body left falls back to
  the naming line. The install registers a limit derived from that cap
  (tokens = ceil(characters / 3), so 8,000 tokens at the default); change
  `codex_boot_bytes` and re-run `install.sh --codex` to update it. The default rose
  from 12,000 to 24,000: an install made earlier still registers 4,000 tokens, so until
  you re-run `install.sh --codex` the hook caps itself at the smaller of the configured
  cap and the registered limit times 3 (read from `<codex_home>/hooks.json`; the
  configured cap when that file or our entry is unreadable), and
  `boot_budget.py --agent codex check` (and the nightly check) prints one `CODEX HOOKS`
  line saying so. After the memory files it adds the live-context block (`bin/live.py`, what
  other sessions just did) from whatever is left of that cap. With an empty store
  and no live entries the hook prints nothing. The live file sits outside both agent homes
  (`~/.local/state/session-notes/live/` by default), so Codex never reads or writes `~/.claude`.
- **Skills.** `skills/codex/<name>/SKILL.md` reads the shared Claude Code skill
  and applies the substitutions in `skills/codex/ADAPTER.md`, so a fix to
  `/reflect` reaches both agents. Codex skills do not call each other, so
  `$rnr` runs the refresh and reflect procedures inline.
- **Reflect lock.** The same lock, keyed on `CODEX_THREAD_ID`. A Codex launched
  from a Claude pane inherits `CLAUDE_CODE_SESSION_ID` and `CLAUDE_PID`, and
  codex mode ignores both. `codex_save.py commit` takes it, waits up to 15
  minutes for another holder, and releases it.

## Saving memory

The desktop app gives each chat its own sandbox: writable in the project
folder, a scratch folder and `/tmp`, and nothing else. It ignores
`writable_roots` in `config.toml`, so any write to `~/.codex/session-notes` is
an approval prompt. A saved approval rule matches only an exact command line,
because the app runs every command as `/bin/zsh -lc "<command>"`.

So the skills save in two steps with `bin/codex_save.py`:

1. `stage` queues each change (a memory file, an index line, or a new
   RESUME.md) in `/tmp/session-notes-<uid>/<thread>/`. It writes only `/tmp`,
   so it runs in the sandbox without asking. (Under a HOME other than the account's own, such as a
   test's temp HOME, the folder is `/tmp/session-notes-<uid>/home-<hash>/<thread>/`, so a test never
   shares a queue with live threads.)
2. `commit` is always the same text, so the rule from step 6 of the install
   approves it. It takes the lock, applies the queue through the same helpers
   as before (`append_memory_index.py` for index lines), and releases the lock.

A RESUME change carries the hash of the file the model read
(`codex_save.py hash`), and a memory file change carries the hash of that file
(`codex_save.py hash --file NAME.md`, or `absent` for a new file) as `--base`; `stage --file`
without `--base` is refused. If another session wrote the file in between (Claude and Codex share
a store when a scope opts in), commit does not apply that change, instead of overwriting.
Commit stops at the first change it cannot apply, whatever the reason (a stale base, an error): that
change and every one staged after it are moved, not deleted, into a `held-*` folder inside the
thread's queue folder, their paths are printed, and commit exits nonzero. Nothing after the
failure is applied, so an index line never lands without its note. To recover, re-read the file,
merge the held content (the `content` field of the kept JSON), re-hash, stage again with the new
`--base`, and commit. A later commit never applies held changes by itself.
A command with anything in front of `commit` (a `cd`, an env prefix) does not
match the rule and falls back to an approval prompt.

A new RESUME.md that would leave the file over its budget (`boot_budget`'s `resume_bytes`) is
refused by `resume_guard`, at `stage` and again at `commit`: move finished items to
`RESUME-archive.md` first. `stage --harness claude|codex` on a `--file` adds `harness:` to its
frontmatter, and on an `--index-line` marks the hook `[harness]`.

## Limits

- The commands (`handoff_session`, `session_peers`, `bcast`) are Claude Code's; Codex can
  run them from its shell with approval (see above), but `$refresh` does not peek at
  sibling sessions. `handoff_session.py --cli codex` (the default when `SESSION_NOTES_AGENT=codex`)
  starts the new pane as `codex --no-daemon`; `--bypass` becomes
  `--dangerously-bypass-approvals-and-sandbox`, `--model` becomes `-m`, and `--codex-arg=ARG`
  passes any other Codex flag. A staged handoff (`--spec`) parks the spec on the bus and the
  pane stays idle; the UserPromptSubmit hook delivers it on the first prompt typed there, so
  the hooks must be trusted. There is no `$handoff` skill: Claude Code has none either, the
  command is the interface.
- Bus mail rides the prompt hook only when the hook runs inside the pane (`codex --no-daemon`,
  or `daemon_auto_start = false` under `[features]` in `config.toml`, which `install.sh --codex`
  offers and `codex features disable daemon_auto_start` also sets); otherwise it is pulled.
  The desktop app has no pane, so it receives no bus mail.
- An untrusted hook does not run and says nothing. If time stamps or bus mail never appear,
  check `/hooks` first.
- `memory_hygiene_canary.py` checks Codex's own stores in codex mode (index and
  files agree, frontmatter, index size). Its `@import` checks are Claude Code
  only and are skipped. A store Codex has not saved to yet is not reported.
- `skill_feedback.py canary` is Claude Code only and prints a one-line skip in codex
  mode (Codex documents its transcript format as unstable).
- `boot_budget.py --agent codex report` (or `check`, or plain `report` with
  `SESSION_NOTES_AGENT=codex`) measures what a Codex session loads at start, per
  configured scope: the AGENTS.md chain (global file, then the project files from the git
  root down to the scope root) against `project_doc_max_bytes` from `config.toml` (32,768
  bytes by default; that cap counts bytes), and what the SessionStart hook prints against
  `agent.codex_boot_bytes` (that cap is compared with the text's length in characters).
  Every file is listed as loaded, truncated or dropped, with the reason. `check` is silent
  when everything fits and exits 1 with one `FILE` or `SCOPE` line per dropped or truncated
  file otherwise. A RESUME that loads whole but uses 90% or more of the room the pack leaves
  it prints a `WARN` line (and a `WARN` row in `report`) without changing the exit code. `check-file` stays Claude only. Live-context truncation is shown in
  `report` but is never a `check` finding (the live block only uses what the files leave). That includes a truncated RESUME: it keeps the room it fills, so the live block can be dropped where a dropped RESUME would have left room for it.
  Not modelled: Codex loads no project docs for an untrusted project, and the chain
  follows git for the project root, not `project_root_markers`.
  The SessionStart figure is characters (bytes are printed beside it); Codex's own spill
  limit for hook output is in tokens, so a `codex_boot_bytes` raised after the last
  `install.sh --codex` can pass here and still spill until the install is re-run.
- `nightly_check.py` runs the canary and `boot_budget.py check` once per installed agent,
  each against its own stores. On macOS,
  `launch_agents.py install nightly-check` runs it every night.
- Without the rule from install step 6, the desktop app asks once per save,
  for `codex_save.py commit`. "Allow similar commands" on that prompt saves
  the same rule.
- The boot load happens once per session, the same as on the Claude side. A
  session that is already open picks up another session's writes with
  `$refresh`.
