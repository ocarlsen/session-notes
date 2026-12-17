# session-notes: the full toolkit

The README covers the install and the pieces most people use first: the skills, `handoff_session`, `session_peers`, `bcast` and `wt`. This page is the reference for everything in the repo, including the pieces the README leaves out. `sh install.sh --claude` (or `--codex`) links all of it.

## The mental model

```
                     every session loads (native CLAUDE.md imports)
  ~/.claude/CLAUDE.md ──@──> global store: MEMORY.md (index) + RESUME.md
                                           + one .md file per memory
  ~/code/app/CLAUDE.md ─@──> app's store:  RESUME.md (auto memory loads MEMORY.md) + files
         (loads only in sessions started under ~/code/app)

  /reflect   writes durable lessons to the right store (lock-serialized)
  /refresh   reloads the stores mid-session (imports are read once at boot)
  /rnr       refresh, then reflect
  /walkthrough  walk any list one item at a time as a struck-through checklist
  /detached  tmux sessions with no client attached
  /nit-sweep  fix or drop the leftover review nits in one PR

  handoff_session.py --name worker --spec "..."
       lead ──launches──> worker      (parent recorded at startup)
       session_peers.py --tree        lead
                                        worker
       session_peers.py --me          parent: lead (live | exited)

  bcast "pause and post status"  ──>  every agent pane, prefixed and logged
```

- **Stores.** A store is a folder: `MEMORY.md` is a one-line-per-memory index
  that loads at boot, `RESUME.md` is "where we left off", and each memory is
  its own file with frontmatter, read on demand. An index line for a
  `reference_*.md` file goes to `REFERENCE.md` instead (a cold index that is
  never imported, so lookups cost nothing at boot) unless written with
  `--pin`; search it before using an unfamiliar tool. The global store holds only
  facts that apply everywhere; each project keeps its own, so one project's
  detail never costs boot context in another.
- **RESUME.md** is the only channel from one session to the next. A
  conversation does not carry over; whatever the next session needs to pick
  up has to be written there.
- **Auto memory is assumed on** (Claude Code's default; measured on Claude Code 2.1.322).
  Each project's `MEMORY.md` loads natively, cut at its first 200 lines, with no
  per-project setting, so do not also `@import` it (harmless when the paths match, but
  redundant). The global store is imported from `~/.claude/CLAUDE.md` and loads once in the
  home folder when the paths match: Claude Code dedups by path string, not by realpath. A
  git repo or worktree reads the main repo's store; outside a repo the launch folder's.
  Users who turn auto memory off must `@import` each scope's `MEMORY.md` themselves.
  `boot_budget.py report` shows which is which. Codex has no native auto memory and is
  unaffected: its boot set is the hook's own load (docs/codex.md).
  - **Settings sources.** `autoMemoryEnabled: false` counts from `<config>/settings.json`
    (user level) or a project's `.claude/settings.json` / `settings.local.json`;
    `<config>/settings.local.json` is not a user-level source. The home folder's
    `~/.claude/settings.json` and `settings.local.json` are the project settings of `~`.
  - **A separate `CLAUDE_CONFIG_DIR` that shares `projects/` by symlink** can load the home
    index twice: the full import (spelled via `~/.claude/projects/...`) and the native copy
    (spelled via the symlink, cut at 200 lines). `boot_budget.py check` reports it; the fix
    is `"autoMemoryEnabled": false` in `<home>/.claude/settings.local.json`, which costs
    nothing because the home index is imported.
  - **External imports.** A project `CLAUDE.md` import that points outside the project loads
    only after Claude Code's one-time approval (unapproved, for example headless on a fresh
    clone, it does not load); `boot_budget.py` cannot see approval and counts it as loaded.
- **Budgets.** Everything imported at boot competes for the same prefix.
  `boot_budget.py` keeps each file under a ceiling, and
  `memory_hygiene_canary.py` checks that index and files agree.
  `nightly_check.py` runs both for every installed agent (Claude, Codex or
  both, each against its own stores); on macOS,
  `launch_agents.py install nightly-check` runs it every night.
  A check that finds a file it cannot read (a macOS privacy block under
  launchd, malformed settings JSON) reports `BLIND` and withholds the verdict
  that depended on it, instead of guessing. In Codex mode the canary also warns
  when the files the SessionStart hook loads reach 90% of
  `agent.codex_boot_bytes`. Each run records itself in `paths.last_check`;
  `nightly_check.py status [--max-age-days 8]` prints one line from that record
  (nothing when clean, warning-free and fresh; a warnings-only run prints a one-line count; loud when crashed, stale or never run).
  It also checks, per installed agent, that the live config registers every hook install
  writes (`hook_registration.py`): Claude's `settings.json` against the table `CLAUDE_HOOKS` in
  `bin/setup_claude.py` (the same table `install.sh` builds its hooks block from), Codex's
  `hooks.json` against `codex_hooks.desired()`. A hook counts as registered when the same event
  has a command with the same script name, from any directory; the optional hooks
  `install.sh` adds (`time_sense`, `em_dash_guard`) are never flagged. Each missing one is a line like
  `HOOK claude PreToolUse resume_size_guard.py: not registered in ~/.claude/settings.json (...)`;
  an unparseable or unreadable config is one `BLIND` line; a missing config, or one holding none of our hooks, means not installed for that agent and is silent; nothing prints when all is registered. To
  silence a hook you deliberately run under another name:
  `python3 bin/hook_registration.py ack add claude PreToolUse resume_size_guard.py` (`ack remove`
  undoes it, `ack list` shows them; local state in `hook-acks.json` under the shared state dir).

## Talking between sessions: native first, the bus for two jobs

For one session telling another something, use Claude Code's
[native cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging.md)
(v2.1.224 and later). It labels the message as coming from another session,
not from you, and starts a turn on an idle recipient.
It reaches Claude Code sessions only; a Codex CLI session gets
messages over the bus (see docs/codex.md, "Sessions and the bus").

`session_bus.py` predates it and stays for two jobs native messaging does
not cover:

- **Staged handoffs.** A native message to an idle session starts a turn.
  A staged spec must not: it waits on the bus until a human types in the
  worker's pane, and that keystroke is the authorization. `handoff_session.py`
  parks the spec with `session_bus.py send --staged`, and `bus_nudge.py` leaves a
  pane alone while a staged spec for it has zero offers; the human's first typed
  prompt runs the hook, delivers the spec and releases the pane. Known limits: the spec is delivered only if the bus hook runs in
  that pane (for Codex: `--no-daemon` and hooks trusted in `/hooks`); otherwise the
  spec stays held, other mail to that session waits behind it, and all of it
  expires after 24h (`bus_nudge` prints a HOLDING line saying so). A spec parked
  with a plain `send` (a manual staged-go) is not protected, and a running
  `bus_nudge` LaunchAgent keeps the old code until it is restarted.
- **Mail from outside a session.** A script (a CI watcher, a cron job) can
  call `session_bus.append()` with a tmux session name. On this machine the
  inbox sockets are per process (observed), and the docs give no way for a
  process outside any session to find a session by name. (Claude Code's
  Channels, a research preview, pushes external events into sessions
  launched with it; the bus predates it and addresses sessions by tmux
  name.)

Bus mail lands on the recipient's next prompt, through a hook, fenced and
tagged with the sender. `bus_nudge.py` wakes an idle recipient by typing one
fixed line (never the message) into its empty input box. Codex panes started with
`codex --no-daemon` work the same way; otherwise the nudge asks the pane to pull its inbox
([docs/codex.md](codex.md)).

## What is in the box

| Piece | Files | What it does |
| --- | --- | --- |
| Config | `bin/notes_config.py`, `config.example.toml` | One TOML file for paths, scopes, boot budgets and time zone. No hardcoded directories. |
| Scoped memory | `skills/reflect`, `skills/rnr`, `skills/refresh`, `skills/find-session`, `skills/deeper` (read-only: the prompt for a deeper version of a subject); `bin/reflect_lock.py`, `append_memory_index.py`, `memory_index_lint.py`, `boot_budget.py`, `memory_hygiene_canary.py` | Write, reload and check memory stores. A lock serializes concurrent reflects; the index writer refuses over-long lines (caps `[memory] index_feedback_cap` 110 and `index_other_cap` 80); the budget and canary report drift. |
| Scope manifest and skill addenda | `scopes[].manifest`, `[skills] local_dir` (config); `skills/reflect`, `skills/refresh` (and the Codex adapters) | `/reflect` and `/refresh` resolve the current scope from the config JSON (`bin/notes_config.py`: the scope whose `root` holds the cwd, deepest wins) and read its `manifest` first; where the manifest declares a helper, a routing rule, a guard, a registry, a commit path or live files to re-read, the skill uses it in place of the generic step. No manifest = generic behavior. `[skills] local_dir` (default empty = off) is a folder of `<skill>.md` addenda (`reflect.md`, `refresh.md`, `walkthrough.md`, `deeper.md`, `detached.md`) the skill reads after its own conventions; they win on conflict, like `[rules] local`. `/reflect`'s final report names the manifest and addendum it read (or none, or `(missing)`), and `nightly_check.py` reports a `MANIFEST` or `SKILL ADDENDA` finding (check `skills_config`) when a configured path does not exist. A permission block on the path is a note, not a finding. |
| Walkthrough | `skills/walkthrough` (and the Codex adapter) | Walks a list the user names one item at a time as ONE numbered checklist, re-rendered in full on every change with closed rows struck through; checks each row against its real home before showing it as open; offers `handoff_session.py` for rows that need work rather than a decision. Sources, ledgers and private rules come from the optional addendum `<[skills] local_dir>/walkthrough.md`, which wins on conflict. |
| Skill feedback | `bin/skill_feedback.py`; a ledger `<claude_home>/skill-feedback/<skill>.jsonl` per skill | Logs how the user corrects a skill's own output (edit / reject / approve, quoted verbatim), captured by `/reflect` (Step 2b). `propose` groups unresolved rows by habit and reports which have enough evidence (default: 3+ rows from 2+ sessions) to act on; it never edits a SKILL.md itself. `canary` prints the derived "N skills used, M rows logged" line. |
| Session coordination | `skills/detached` (and its Codex adapter), `bin/session_peers.py`, `session_lineage.py`, `handoff_session.py`, `bcast.py`; `hooks/session_pane_registry.py` | List and peek at sibling sessions, launch a worker session and record who launched it, show the lineage tree, broadcast a line you type to every session. |
| Bus | `bin/session_bus.py`, `bus_nudge.py`; `hooks/session_bus_hook.py` | Staged specs and mail from scripts, addressed by tmux session name, delivered at least once; wake idle recipients. |
| Worktrees | `bin/wt.py`, `githooks/pre-commit`, `hooks/merge_consent.py` | A worktree per change, a PR that merges only on a review verdict and green CI (the user's yes is recorded and audited, not enforced), and a staged-content pre-commit. See the `wt` section below. |
| Review | `bin/review.py`, `bin/test_edit_check.py`, `skills/review` | Prepares a fresh-context reviewer's prompt for a PR and posts its verdict as the comment `wt merge` reads. See the `review` section below. |
| Environment | `bin/environment_render.py`, `templates/environment.md`, `templates/codex-auto-review-policy.md` | One private Markdown file describing your environment, rendered into Claude Code's `autoMode.environment` and Codex's `[auto_review] policy` (the pinned bundled policy with your entries inserted). `diff` shows the change, `apply` backs up and writes, `check` (run by `nightly_check.py`) reports drift, `upstream` reports when Codex's bundled policy changed. `apply --target codex` also allows `session_bus.py send` in `default.rules`. See `docs/codex.md`. |
| Standing rules | `rules/core.md`, `rules/workflow.md`, `rules/review-contract.md`, `bin/rules_block.py` | The rules every session follows, for both agents: `core.md` always, the workflow pack (`workflow.md`, `review-contract.md`) only when `[workflow] enabled = true`. `rules_block.py apply` writes them, with `AGENTS.snippet.md` and an optional private addendum (`rules.local` in the config), into a marked block in `~/.codex/AGENTS.md` that every `install.sh --codex` rewrites (a file with an older install of the snippet is migrated, and anything outside the markers is kept; each change keeps a timestamped backup, and only the newest 3 are kept); `claude-apply` adds `@import` lines to `~/.claude/CLAUDE.md`. `codex-defaults` and `profiles` set Codex's model and effort where unset and create `build` and `review` profiles. |
| Live context | `bin/live.py` | One machine-wide rolling file of what just happened across scopes, loaded at session start. See the `live` section below. |
| Senses | `hooks/time_sense.py` | Stamps the first prompt, and any prompt after a long gap, with the current time; after a long idle it tells the model its context may be stale. |
| Checkout guard | `hooks/checkout_guard.py` | A PreToolUse guard that keeps edits out of a repo's main checkout, blocks raw `gh pr merge`, and stops destructive git on a dirty tree. See the `checkout_guard` section below. |
| Shared store | `bin/shared_store.py`, `bin/resume_guard.py`, `hooks/resume_size_guard.py` | One memory store per scope for both agents, opt-in per scope, plus the write-time RESUME size guard. See the `shared store` section below. |
| Models check | `bin/models_check.py` | Checks the exact model ids in `[models]` (Claude Code ids that start with `claude-`, and every Codex id) against Anthropic's and OpenAI's model lists, using only `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` from the environment (listing is free; no key means skipped, never a finding). A configured id missing from the list is a finding (exit 3); a newer id in the same family (a trailing date dropped, version numbers removed, higher version; a newer snapshot date alone, or a `4o`-style token, never gives one) is an FYI; a trailing `[...]` suffix on a Claude id (`claude-opus-4-6[1m]`) is ignored for the lookup; an undated Claude id counts as present when the list has it only in dated form (`claude-opus-4-5` for a listed `claude-opus-4-5-20251101`: the id plus `-` and an 8-digit date, never a looser prefix); an unreachable vendor is a `could not check (<type or HTTP status>)` note (a redirect is never followed, so a key is never re-sent); a rejected key (HTTP 401/403) is also a nightly warning row, shown by `nightly_check.py status`. Claude Code aliases (`opus`, `fable`, ...) are skipped. Run by `nightly_check.py`. |
| Example guard | `hooks/em_dash_guard.py` | A harmless PostToolUse hook showing the pattern: it flags em dashes in text the model just wrote and asks for a rewrite. Config `[em_dash]` `skip_basenames` and `skip_path_fragments` add files it never flags, on top of its built-in lists; a config error leaves the built-ins in force. |

Every script has a `--selftest`; `make test` runs them all with `HOME`
pointed at a temp dir, plus smoke tests that run each hook the way Claude
Code does.

## wt: a worktree per change, and a PR you cannot merge unreviewed

`bin/wt.py` works in any git repo (run it anywhere inside one, a worktree included). One change
gets its own branch and worktree off `origin/<default>`, so parallel sessions never share a
working tree.

| Command | What it does |
| --- | --- |
| `wt.py new <name> [--base feat/<x>]` | Fetch, then `git worktree add <path> -b <name> origin/<default>` (or `origin/feat/<x>` with `--base`, which also records the base as `branch.<name>.wt-base` in the repo config); prints the path. With `[wt] pre_commit = true` it also installs the pre-commit hook on a repo's first use (below); by default (false) it installs nothing and prints how to enable it. |
| `wt.py feature <name> [--dry-run]` | Creates `feat/<name>` on origin at the up-to-date default branch tip and pushes it. No worktree and no local branch: it is only a base. Refuses if it already exists. |
| `wt.py feature-pr <name> [--title T] [--dry-run]` | Opens the final PR `feat/<name>` into the default branch. For each sub-PR merged into the feature branch whose merge commit is on it now, it runs the same verdict check `wt merge` uses (newest verdict by the configured account is APPROVE at the PR's head sha). The body lists the passing ones as "approved at <sha>", and everything else under "NOT verified: review as new code": sub-PRs that fail the check (no verdict, CHANGES, a stale sha; how the PR was merged does not matter, a PR merged on github.com with an APPROVE at its head sha passes) and first-parent commits no verified sub-PR produced (conflict fixes, merges of the default branch). It also carries the combined `git diff --stat` and the feature branch tip it describes. Run it again after the branch moves: an existing open final PR gets its body refreshed with `gh pr edit`. The PR goes through the normal verdict and CI gates and the consent audit. |
| `wt.py pr [--title T] [--body B] [--dry-run]` | From a worktree on a non-default branch: refuses a dirty tree (exit 4) and a branch that already has a MERGED PR (exit 5), then pushes and opens the PR. `--dry-run` prints the push and create commands and runs nothing. wt never auto-commits. |
| `wt.py merge [name\|N] [--dry-run]` | `name` is a worktree name, a `feat/<name>` branch, or a PR number (`77` or `#77`; a worktree named like the number wins). A number resolves to the PR's head branch and the worktree on it (a `feat/` head needs no worktree; a worktree matched only by head commit is refused if it tracks a differently named branch or if several match; when none matches and a worktree holds unpushed commits on top of the PR's head, the refusal says so). The pushed check compares the worktree HEAD with the PR's head sha, so a branch pushed under another name (`HEAD:foo-v2`) works, and the delete-branch and open-PR checks use the PR's own head branch name. Refuses a dirty or unpushed worktree (4), runs the verdict gate (6) and the CI gate (8), looks for the user's recorded yes (a missing one is logged, never refused: audit mode, #240), then squash-merges (pinned to the gated head with `--match-head-commit`, so a later push cannot slip in), removes the worktree and its local branch (kept, with a note, if it gained work since the gate, or if it was found only by head commit and its branch is not named like the PR's head), and fast-forwards the main checkout if it is on the default branch (uncommitted changes there are fine unless the merge would overwrite or delete a local file, ignored files included; git then refuses and the output names the files; autostash is off). |
| `wt.py sync <name\|N> [--dry-run]` | Brings a PR branch up to date with its base without a force-push: refuses a dirty worktree (4), fetches, and merges `origin/<base>` (the PR's base, else the base recorded by `wt new --base`, else the default branch; if `gh` fails for any reason other than "no PR yet" it refuses rather than guess) into the branch, then pushes plainly to the PR's head branch. Refuses a PR that is not OPEN (a push would re-create a deleted branch). Already up to date: says so and pushes nothing; if local commits are unpushed (for example a merge left by a failed push) it says so and exits 4. A failed push names the left merge commit and how to retry or `git reset --hard ORIG_HEAD`. A conflict aborts the merge, names the files, exits 5 and pushes nothing. Refuses a `feat/` branch (a merge of main there would put an unreviewed commit into the final feature PR; feature branches take only reviewed sub-PRs). The head sha changes, so an earlier APPROVE no longer applies and the PR needs a fresh review. `--dry-run` prints the commands. |
| `wt.py list` | The repo's worktrees: dirty, commits ahead of origin, PR state (`?` offline). A worktree whose directory was deleted by hand shows as its own `missing` row; if it is really gone, `wt.py rm <name> --force` removes just that one record (without `--force` it is refused, exit 4). |
| `wt.py rm <name> [--force]` | Removes a worktree and branch; refuses dirty work, or commits reachable from HEAD that are on no remote branch (a detached HEAD included), without `--force`. |
| `wt.py gc [--yes]` | Lists worktrees whose PR is merged or closed, or whose remote branch is gone. Skips, and says why, any that is dirty or holds commits on no remote branch. Asks y/N per item on a terminal; `--yes` removes all listed; without a terminal and without `--yes` it only lists. A worktree whose directory is gone is only listed (never removed, even with `--yes`): it may sit on an unmounted volume. Run it by hand, never from a scheduled job. |
| `wt.py install-hooks [repo] [--dry-run]` | Installs or repairs the pre-commit (below); `--dry-run` writes nothing (`sh install.sh --dry-run --git-hooks <repo>` does the same). |

**Feature branches.** One high-level change that will take several PRs (a first build and its
fix rounds) gets a long-lived branch `feat/<name>` cut from the default branch (`wt feature <name>`).
Each of those PRs is cut with `wt new <n> --base feat/<name>`, opened by `wt pr` against that base
(the recorded base, else the default branch), reviewed with its own verdict and merged by `wt merge`
into the PR's actual base, with the same verdict and CI gates and consent audit as any other PR. When the
feature is done, `wt feature-pr <name>` opens one final PR from `feat/<name>` into the default
branch, and `wt merge feat/<name>` merges it (there is no worktree for that branch, so it is named).
A one-off small fix with no follow-ups still goes straight to the default branch.
Prefer squash merges for sub-PRs (`wt merge` always squashes). A sub-PR merged some other way, such as a
rebase merge on github.com, has ONE `mergeCommit` however many commits it had, so `wt feature-pr` can
tie only that one commit to the PR's verdict; its other commits are listed under "NOT verified" and get
reviewed as new code. That is the safe direction (extra review, never a skipped one), but it costs work.
`wt merge` deletes the PR's head branch on GitHub only when no other open PR targets it (deleting a
branch that other PRs are based on closes them), and never a `feat/*` branch except as the head
of the final PR into the default branch. The main checkout is fast-forwarded only after a merge into
the default branch. `wt merge` refuses when the PR's base differs from the base recorded by `wt new --base` (a retarget after review), naming both. `wt feature` and `wt new --base` fetch with `--prune`, and `wt feature` pushes with `--force-with-lease=refs/heads/feat/<name>:` so an existing remote branch is never overwritten. `wt list` shows each worktree's base. The consent hook keys a grant on the repo
and PR number only, so it needs no change for any base.

Exit codes: 1 usage or fatal, 2 not in a worktree, 3 token command failed, 4 dirty or unpushed,
5 branch already merged, 6 verdict gate refused, 7 no longer returned by `merge` (audit mode, #240; reserved), 8 CI gate refused.

**Where a worktree goes**, first rule that applies: (1) the deepest `[[scopes]]` entry that
contains the repo and sets `worktree_root` (relative to the scope root, or absolute):
`<worktree_root>/<name>`; (2) `[wt].root`: `<root>/<repo name>/<name>`; (3) the repo tracks a
`CLAUDE.md` at its root: a hidden sibling, `<parent>/.<repo name>-worktrees/<name>`, because a
worktree nested inside the repo would also load the main checkout's `CLAUDE.md`; (4)
`<repo>/.worktrees/<name>`, with `/.worktrees/` added once to `.git/info/exclude`.

**Config** (`[wt]`, defaults in `config.example.toml`): `token_command` (shell command whose
output is a GitHub token; exported as `GH_TOKEN` to every `gh` call; failing or empty is exit 3,
never a silent fallback), `root`, `public_repos`, `size_cap_kb`, `leak_terms`. Every `gh` call
runs the executable in `$WT_GH` (default `gh`).

**The verdict gate.** A review is a PR comment whose first line is exactly

```
Review verdict: APPROVE <40-hex head sha>
```

or `Review verdict: CHANGES <sha>`. `merge` reads the PR's comments and the token's own login and
considers only that login's comments, so a stranger commenting on a public repo cannot approve.
The newest verdict comment must be APPROVE and its sha must equal the PR's current head, so a
push after the approval voids it. It refuses, saying which condition failed: no verdict, newest
is CHANGES, approved sha differs from the head, or only other authors' verdicts exist.
A verdict comment that was edited after posting (its `updated_at` differs from `created_at`)
is not trusted: the gate refuses, and you post a fresh verdict comment and delete the edited one.
`parse_verdict` and `verdict_line` in `wt.py` are the one definition of the format.

**The CI gate.** After the verdict, `merge` reads the head sha's check runs and commit statuses.
Any failing or still-running check refuses (8) and is named; no checks at all proceeds. A check
that is also red on the base branch still blocks. A pending check is refused, not waited on:
rerun when CI finishes.

**The consent record (audit mode, #240).** An APPROVE comment is something any session can post, so it does not
authorize a merge. The session ends its reply with a final sentence that IS the ask:
`merge #N in owner/repo?` (always name the repo; a bare `merge #N?` and a short lead-in ending in `:` are still read), with
no other `#N` and no negation in it. The user answers with a reply that STARTS with a yes (yes, y, yep, yeah, ok, go, do
it, merge it; word boundary, any case; `yes?` and `ok?` are refused, a glued `?` is a question, while `yes ?` grants) or types a prompt that STARTS with `merge #N` or `merge #N in owner/repo` (case-insensitive, backticks and trailing punctuation ok; N and the repo end at a word boundary).
Anything may follow the yes (or the typed `merge #N [in owner/repo]`), on the same line or after it: it is an instruction the session follows before merging, and a
retraction ("no wait", a different PR) cancels the merge. The grant stores the whole reply (capped at 500 characters,
newlines kept), `wt merge` prints it when it spends the grant (the PR comment it posts holds only the leading yes, or the typed `merge #N` line, never the rest of the reply), and when the reply has text after the yes the hook adds one line of
context telling the session to honor it first; a bare yes adds nothing (nor does a grant with no resolved repo, which `wt merge` does not accept). The `hooks/merge_consent.py` UserPromptSubmit hook (Claude Code
and Codex) records that human prompt in `~/.local/state/session-notes-consent/grants.json`
(the passwd home of the user and a fixed path: `$HOME`, `SESSION_NOTES_CONFIG` and the configured
state dir do not move it): repo, PR number, time, the reply, the session. A yes counts
only when the previous reply's final sentence is that ask and no human prompt came after the
reply (a "no, rebase first" in between voids it; a prompt the user queued while the session was still working, which the Claude transcript records with its own time, before the ask was written, answers nothing and is refused as `typed_before_ask`; a background task's notification or a message from
another session in between does not, because Claude Code marks those entries with their own
`origin.kind`, and an entry with any other or no origin counts as the user); the previous reply is read from the Claude
transcript or the Codex rollout. The first prompt of a session, bus nudges and bcast lines grant
nothing, and neither does an injected prompt: a hook input whose structured origin/kind is not human, or a
prompt that starts with `<task-notification>`, `[SYSTEM NOTIFICATION` or `Another Claude session sent a message`
or contains `<agent-message ` (a human who types one of these is refused too, by design). The repo comes from the ask itself when it names one (`merge #N in owner/repo?`, and its N
matches the grant's N), even when that is not the cwd's repo; else the cwd's `origin`; else the
one `owner/repo` or PR URL the reply names; else the one github checkout under a configured
scope root. For a bare ask, when the cwd at the yes is no checkout, the repo of the folder the
session was in when it wrote the ask (the Claude transcript records it) comes right after the
cwd's. Conflicts grant nothing: an ask naming one repo with a PR URL for another, a bare
ask whose PR URL names a repo other than the cwd's, and a bare ask with no checkout at all whose
last paragraph links PRs in two different repos. Text after a typed `merge #N [in owner/repo]` is stored and flagged like the text after a yes (the public PR comment carries only the `merge #N [in owner/repo]` head); a typed merge whose text names another PR number, or whose `in ...` is not a clean `owner/repo` (or is followed by a second owner/repo), grants nothing and records `explicit_multi_pr` or `explicit_bad_repo`; so does a typed merge that is a question (`?` glued to the head, or the head's own sentence ends in `?`; a later separate question sentence is just the rest) or whose head names no repo while the text after it names one (`in owner/repo`, an owner/repo token, a PR URL), recorded as `explicit_question` or `explicit_bad_repo`. A typed `merge #N in owner/repo` names the repo itself and beats the cwd; it grants nothing when the ask or a PR URL
in the reply's last paragraph names another repo, or the ask names another N together with a repo. A typed `merge #N` uses the reply's repo only
when the reply asked about that same N; otherwise it takes the cwd's repo or scope child. With no
repo at all, `merge` does not accept the grant. Every text that teaches the ask teaches the
`merge #N in owner/repo?` form (the only form it teaches). When a prompt that reads as a yes or a typed merge earns
no usable grant, the hook records why (a code and one line, never the prompt) in `refusals.json` beside the grants,
kept like grants and capped; `wt merge`'s no-recorded-yes line prints the newest one for that PR (or the newest one this session recorded before a PR was known, when Claude Code exports the session id). A PR URL for another repo in the reply's last paragraph grants nothing from a typed
prompt either (from a scope root, any bare `owner/repo` token for another repo there grants nothing
too; dates like `11/28`, `and/or`, file paths like `bin/wt.py`, git refs like `origin/main` or `feat/x` and stock pairs like
`client/server` are not repo names and are ignored, but a name ending in `.js` or `.ts` still counts as a repo. A repo
named like a file or a number (`antirez/kilo.c`, `gabrielecirulli/2048`) is ignored the same way).
A yes to a named-repo ask drops that session's other live grants for the same PR number in other repos.

`merge` then looks for an unexpired (30 minutes), unused grant for that repo and PR, and a newest
APPROVE verdict whose GitHub `created_at` is EARLIER than the yes (a push after the yes needs a
new review, then a new ask). With one it spends the grant (recording the head sha), posts
`Merge authorized by the user: "<leading yes or typed merge #N>" (<time>)` on the PR, and merges. With
none it does NOT refuse (audit mode, #240): it posts nothing, spends nothing, prints
`no recorded yes for PR #N in owner/repo (<why>): merging anyway`, merges, and writes
`merged PR #N without a recorded yes: <title> (<url>)` to the live log instead of the normal `merged PR #N`
line. If that live write fails, a `wt: LOUD:` line goes to stderr and the exit stays 0.
Every merge, granted or not, also appends one JSON row (`ts`, `repo`, `pr`, `title`, `url`, `head`,
`recorded_yes`, `line`) to `~/.local/state/session-notes/audit/merges.jsonl`, written before the live line.
The file is append-only and never rewritten or trimmed: the live line is the notice (it rotates out after
`[live] max_lines` newer entries), the file is the record. If that append fails, a separate
`wt: LOUD: audit line NOT recorded in <path>` goes to stderr for a no-yes merge (a plain `warning:` for a
granted one) and the exit stays 0. Exit 7 is
no longer returned by `merge`. `checkout_guard` refuses the ordinary ways an agent
could write the grant directory (an edit, a redirect or `tee` naming the path, moving a parent
directory, a hard link) and refuses the common spellings that run or import the hook (named, `-m`, `-c`/`-e`, a heredoc or herestring, the installed launcher; see the limits below) and a direct call of the merge API
(`gh api` PUT `pulls/N/merge`, a `mergePullRequest` mutation).

**What the gate does and does not protect.** The verdict gate stops other GitHub accounts from
approving. It does not stop you: one login can author the code and post the APPROVE, and
`$WT_GH` and `token_command` are trusted local configuration, so anyone who can change them can
bypass it. The consent record stops nothing: since audit mode (#240) a merge with no recorded yes goes through, and the
"merged without a recorded yes" live line is how a misread merge is caught. The limits below still matter for
the integrity of that record, because a forged grant makes a merge look authorized:
any process running as the same user can write the grant file through an
interpreter (`python3 -c`, `node -e`, `rsync`, a variable-built path) and `checkout_guard` is a
command parser, not a sandbox. Known limits, left open on purpose:

- Grouped short flags before the script (`python3 -BWignore -c ...`, `-Bmmodule`) are not parsed:
  only a flag standing alone or `-W`/`-X` with its value is. The same spellings pass on `main`.
- The hook-run check judges one command segment at a time and parses no wrapper. Not seen: copy
  the hook, then run the copy (`cp hooks/merge_consent.py /tmp/x.py && python3 /tmp/x.py`), a
  hook piped or redirected in (`python3 < hook`, `echo ... | python3`), `sh <launcher> hook merge_consent`, and a launcher held
  in a variable (`L=~/.local/bin/session-notes; $L hook merge_consent`).
- `cp -R <tree>/ <state dir>` copies the CONTENTS of a source that ends in `/`, so a purpose-built
  tree plants files in the grant store (same class as `rsync`).
- The guard judges the path a command names. It follows no variable or directory change reliably:
  `cd "$HOME/.local/state/session-notes-consent" && echo ... > grants.json`, and `mkdir -p`
  of that directory followed by a `cd` into it and a relative redirect, both write the file.
- A session can type into its own pane (`tmux send-keys`), set `CLAUDE_CODE_ENTRYPOINT` before a
  headless run, or start `claude --resume <id> "merge #N"` or `codex exec resume <id> "merge #N"`;
  each presents its text as a human prompt to the hook, which cannot tell it from the user's.
- A grant is usable by any session on the machine, not only the one the user answered.
- A yes is tied to the PR, the repo and the time, not to the code: the APPROVE-before-yes check
  catches a push after the yes only when a new APPROVE is posted, and `--match-head-commit` pins
  the merge to the head the gates saw.

## review: the reviewer's prompt, and the verdict comment

`bin/review.py` implements `rules/review-contract.md`. Run it inside a checkout of the PR's repo;
it reuses `wt.py`'s GitHub access (`[wt].token_command`, `$WT_GH`) and its verdict format.

| Command | What it does |
| --- | --- |
| `review.py prepare <PR>` | Fetches the PR's head sha, title, body and diff, runs the test-edit check on the diff, and writes `prompt.md` and `meta.json` under `<state_dir>/review/<owner>-<repo>-<PR>/` (`~/.local/state/session-notes/claude/review/...` or `.../codex/review/...`: a review is kept per agent). The prompt has the test-edit output first, then the contract, the reviewer's instructions, the PR title and body as the spec, the repo path and head sha, and the diff (a file beside the prompt when over about 200 KB). From round 2 on it also runs the test-edit check on the range since the last reviewed head (the sha in the newest own verdict comment at another sha; no own verdict, no section), under a "Since the last reviewed head" sub-heading, and names that prior verdict comment's URL; if git cannot produce the range it warns and says so there. Before anything else it prints `reviewer: tier=<docs|small|large> model=<m> effort=<e> (agent=<claude|codex>)` and a `reason:` line: the tier comes from the PR's file list (docs = every file is prose; small = code under `[review].large_min_lines`, default 80, no risky path; large = more lines, any risky path listed in `RISKY_*` in `review.py` (hooks, guards, `install.sh`, `wt.py`, `review.py`, `rules/`, state and config code, the review skills), or anything unmeasurable), and the model and effort come from `[models.<agent>.reviewer_<tier>]` (defaults: Sonnet, Opus, Fable on Claude Code; gpt-6.2-sol, gpt-6.2-astra, gpt-6.2-astra on Codex; medium effort everywhere). `[review] model` / `codex_model` are deprecated aliases for the large tier's model. On a fresh install the deprecated `[review].codex_model` also sets the Codex `-p review` profile's model, since that profile is built from `reviewer_large`. Prose that agents follow (`skills/`, `templates/`, `rules/`, any `SKILL.md`, `ADAPTER.md`, `CLAUDE.md` or `AGENTS.md` (and variants such as `CLAUDE.local.md`), any markdown file with `rules` in its name such as `rules.local.md`, and the `*.snippet.md` files that are installed into agent rules) is not docs: it tiers like code, and code renamed to a prose name, or prose renamed to a code or instruction name, makes the whole PR large, even when other files in it are code or the rest are prose. The Codex `review` profile is created at medium effort, but `install.sh --codex` never overwrites an existing `~/.codex/review.config.toml`, so an existing install keeps its old (high) profile: edit that file, or delete it and rerun `install.sh --codex`. On a fix round a large PR drops to small (`reason:` says `fix round: ...`, meta.json records `fix_round_from`, the prompt gains a `## Findings to check (fix round)` section) only when the newest own verdict is an unedited CHANGES whose `Reviewer:` line says tier=large (a missing or other tier keeps large), the range since that head is measurable and under `large_min_lines` code lines, and holds no risky path, binary or zero-line code file, code renamed to a prose name, prose renamed to a code or instruction name, or an empty range; `[review].rereview_downgrade = false` switches it off. If the reviewer's model is unavailable (a usage cap), rerun with `--unavailable <model>` (repeatable): after the fix-round choice the tier steps down large -> small -> docs to the first whose configured model is not listed, the `reason:` line says so, and meta.json records `fallback_from` (the models skipped, else null); with no tier left it exits 1 and writes no prompt or meta.json. Prints the prompt path, the head sha and the review round; says so, without failing, when this is the last review the contract's 2 fix rounds allow or the limit is passed. |
| `review.py post <PR> APPROVE\|CHANGES --body-file F [--dry-run]` | Posts the reviewer's reply as `Review verdict: <V> <sha>` plus the body. Refuses when `prepare` was never run, when the PR head moved since `prepare` (exit 4), when the body is empty, when its last non-empty line is not exactly `VERDICT: APPROVE` or `VERDICT: CHANGES`, or when that line disagrees with the argument. It writes a `Reviewer: tier=<t> model=<m> effort=<e>` line from `prepare`'s meta.json as the second line of the comment, and refuses a body whose own first `Reviewer:` line disagrees with it (a matching one is kept, not doubled), and refuses a body with a `Reviewer:` line when meta.json lacks tier, model and effort to check it against. After a fallback the line ends ` (fallback: <m> unavailable)`; the next fix round reads its tier as the round's tier, so a stepped round keeps the next one large. A CHANGES that brings the account's CHANGES verdicts past 2 prints a stop-and-report line. `--dry-run` posts nothing. After a post it calls `on_verdict_posted`, which records a short note through `bin/live.py` when that file exists and does nothing otherwise. |
| `review.py nits list [--since DATE] [--out FILE]` | The nit sweep's first step. Reads the verdict comments by the configured account since `--since` (a date or a UTC timestamp such as `2026-12-15T18:42:49Z`; default `NITS_SINCE`, the first verdict written in the `## Non-blocking` format; older verdicts are not parsed) with one comments call and one merged-PR call, and writes a markdown file (default under the state dir; the path is printed): one section per merged PR whose newest own APPROVE has no own `Review nits:` marker comment after it, with the verdict URL, its `## Non-blocking` section verbatim (no heading: the whole APPROVE body; `none`: skipped and counted), a stale hint per file the PR touched (`gone on origin/main`, or changed since the merge commit) and the unticked `- [ ]` lines of the open issue titled `Leftover review nits`. An edited verdict comment is skipped with a note, and a PR that carries the sweep marker is never listed. Ends with `N unswept PRs, M nits, K tracking lines`. |
| `review.py nits mark <sweepPR> --dispositions FILE [--since DATE] [--dry-run]` | After the sweep PR (titled `Nit sweep`) has merged: FILE has one line per nit, `<PR> N<k> fixed` or `<PR> N<k> dropped <reason>` (`<PR> all fixed\|dropped <reason>` for a verdict with no numbered nits). Refuses, posting nothing, when the sweep PR is not merged, on a malformed line, an unknown PR, a repeated nit, `all` mixed with numbered lines, or a nit left undisposed. Otherwise posts one comment per source PR (`Review nits: swept in #<sweepPR>`, then `fixed N1 N3; dropped N2 (reason)`) and `Review nits: not carried (sweep PR)` on the sweep PR. `wt merge` ignores both: only `Review verdict:` comments count. `--dry-run` prints them. |

Exit codes: 1 fatal, a refusal or a selftest failure, 2 usage error (argparse), 3 token command failed, 4 the head moved since `prepare`. A PR diff that is not UTF-8 is a clear exit 1. `test_edit_check.py` decodes a non-UTF-8 diff (file or stdin) with replacement and a warning.
The `/review` skill (and `$review` in Codex) is the procedure: checks and rebase, `prepare`, a
reviewer sub-agent on the model and effort `prepare` printed, `post`, then ask the user `merge #N in owner/repo?` (always name the repo) and, on their yes, `wt merge`.

`bin/test_edit_check.py` reads a unified diff on stdin (or `--diff-file`) and reports every
removed or changed line in a test, fixture or guard file, every deleted test file, and every
removed assertion in any Python file. Test-shaped files are the built-in path rules (`tests/`,
`test_*.py`, `*_test.py`, `*.spec.ts`, `fixtures/`, `evals/`, canary and leak-term names) plus
the fnmatch globs in `[review].test_globs`. It also reports a test file that was renamed (even to a
non-test path), a changed binary fixture, and removed lines inside a multi-line `check(` call (a
heuristic that counts parentheses within the hunk, so it can miss a call whose strings contain parentheses). Paths git quotes (non-ASCII names) are decoded. It only reports: exit 0 with or without hits,
1 for a malformed config value (the message names the key), 2 for a usage error.

**Ignored files go too.** `rm`, `gc` and `merge` remove the worktree directory, including
gitignored files in it (a local `.env`, build output). Copy out anything you want to keep first.

**The pre-commit** (`githooks/pre-commit`) checks only what is staged: API-key shapes (the
pattern from `tests/leak_scan.py`) and PEM private-key headers, in every staged added, copied, modified, renamed or type-changed file; any file over `size_cap_kb`; and,
only for repos listed in `public_repos`, the private terms in `leak_terms` (a missing terms file
fails the commit). A failed `git diff` or a staged blob that cannot be read fails the commit too. It prints each finding with its file and exits 1.
`wt.py install-hooks` (or `sh install.sh --git-hooks <repo>`) writes a small shim to
`<git-dir>/hooks/pre-commit`. An existing hook is never replaced: it is moved to
`pre-commit.pre-session-notes` and the shim runs it after the checks pass (the install refuses
if that name is already taken). The shim records the path of the checkout's `githooks/pre-commit`; if that file
is gone it prints the missing path and the repair command and refuses the commit (it never skips
the checks silently). Re-running `install-hooks` is idempotent when the recorded path is current,
and rewrites the shim in place ("repaired") when the path changed or vanished, keeping the chain.
A `pre-commit` that is a dangling symlink is refused with a message and left alone. If the repo sets `core.hooksPath`,
nothing is written and the command says so; wt never sets or changes `core.hooksPath`.

## checkout_guard: keep work out of the main checkout

`hooks/checkout_guard.py` is a PreToolUse hook (installed by default for Claude Code, matcher
`Edit|Write|MultiEdit|NotebookEdit|Bash`, and for Codex by `install.sh --codex`). It reads the tool payload and either exits 0 (allow,
silent) or exits 2 with one paragraph on stderr (refuse; the model sees the reason).

**Arm A, edits.** `Edit`, `Write`, `MultiEdit`, `NotebookEdit` and Codex `apply_patch` are
refused when the target is a tracked file and its repo's MAIN checkout is on the default branch
(`origin/HEAD`'s branch if set, else `main`, or `master` when that is what is checked out). The
message says to run `wt new <name>` and edit there. Allowed: a new untracked file, anything in a
linked worktree (whatever its branch), a main checkout on another branch or a detached HEAD, and
paths outside a git repo. An `apply_patch` is refused if any file it touches qualifies. Shell
writes are judged the same way: a redirect (`>`, `>>`, `>|`, `>!`, `&>`), `tee`, `sed -i` / `perl -i`
(their file operands, not the script), the destination of `cp` / `install` / `ln` (a directory
destination means `<dir>/<each source name>`), `mv`, `rm`, `truncate`, `unlink` and `dd of=`,
also inside `bash -c`, `eval` and the wrappers `env` (`-C` too), `timeout`, `nice`, `nohup`,
`time`, `command`, `builtin`, `noglob`, `exec`, `sudo`. Glob operands are expanded the way the
shell does. After a `cd` to a literal, existing directory (also `pushd`, `cd -` and a `cd` in a
subshell, which ends with the subshell) relative paths are judged from there only, so `cd
<worktree> && edit` works; when the guard cannot follow a `cd` (variables, command
substitution, a missing directory, `popd`) it judges from the payload directory too and refuses
if either refuses. Writes outside a repo, to untracked files, in linked worktrees and to exempt
paths pass.

**Arm B, shell.** Refused: any raw `gh pr merge` invocation except `--help` (use `wt merge`, which
checks the review verdict); and, only when it would destroy uncommitted work, `git checkout -f`,
`git checkout [<ref>] -- <paths>`, `git checkout <path>`, `git checkout .`, `git restore`
(a plain `--staged` is fine), `git switch -f`, `git reset --hard`, and `git clean` with force and
`-d` (not `-X` alone, not a dry run). `git -C <dir>` and a leading `cd <dir> &&` pick the tree.
Only an invocation counts: the command is parsed (heredoc bodies dropped, env prefixes, shell
keywords such as `if`/`do`/`!` and wrappers such as `sudo` or `env` skipped), so
`echo "gh pr merge"` or a commit message that mentions it does not trip it. Redirections
(`2>&1`, `> /dev/null`, `&>f`, `2> err`, attached or detached) are removed before any argument
is read, so they are never mistaken for a path operand.

**One predicate for path forms.** For `git checkout` and `git restore` with paths, the hook runs
`git status --porcelain --untracked-files=no -- <operands>` once and lets git do the glob,
directory and `.` matching. A plain `git checkout <paths>` or `git restore <paths>` is allowed only if git succeeded and
printed nothing: it is refused when any matching path has uncommitted changes, staged or not (a
staged-only `M ` or a work-tree deletion ` D` counts), as on main. Only `--ours` and `--theirs`
ignore staged-only lines: they are allowed only if git succeeded, printed
at least one unmerged line (`UU`, `AA`, `DD`, `AU`, `UA`, `DU`, `UD`), and every other line has
its work tree equal to the index (a clean merge result such as `M ` is fine), so a pathspec that
also matches a merely modified path (` M`, or `MM`) is refused. `--merge`, `--conflict=<style>`
and `-m` (checkout and restore) recreate the conflict for every matching path, even one already
resolved and staged, so they are allowed only if every matching line is unmerged. An operand the
guard cannot read
(`$VAR`, `$(...)`, a backtick, or `--pathspec-from-file`) judges the whole repository under the
same predicate; a bare `git checkout $BRANCH` (no `--`) is still read as a branch switch. Known
limit, as on main: without `--`, an unreadable operand of a plain `git checkout`, in any position
(`git checkout $f c.md`, `git checkout c.md $f`), is not judged, so only the readable paths are
checked; write `git checkout -- $f c.md` to have the whole repository judged. A
refusal while a merge, rebase, cherry-pick or revert is in progress does not offer a WIP commit
(it would commit conflict markers); it says to resolve, finish or abort the operation instead.
Operands exclude commit-ish names and the values of `-b`, `-B` and `--orphan`, so
`git checkout -b docs` and `git checkout main --` are branch operations, not path checkouts.
Whole-tree verbs (`checkout -f`, `switch -f`, `reset --hard`, `clean`) ask whether the tree is
dirty. A repo with no `origin` remote is never refused by Arm A, since there is no PR flow and
`wt new` needs one.

**Recursive `rm` over uncommitted work.** `rm -r`, `-R`, `-rf`, `--recursive` refuses an operand
(globs expanded, the checkout's own top-level directory included) that holds a tracked file whose
work tree differs from the index, in any checkout that is not exempt. Untracked and ignored files,
staged-only paths and already-deleted paths do not count, and `rm -rf .` / `..` (which `rm` itself
refuses) are not judged.

**Fail safe on git errors.** Inside Arm B, a `git status` that fails or times out in a repo (a
pathspec outside the repository, a corrupt index) counts as dirty and refuses; it is never read as clean. Outside
any repo there is nothing to lose and the command passes.

**The config file is protected.** The guard's own config file (the path `notes_config` resolves,
a symlink and its target alike) cannot be changed by the agent. Edit, Write, MultiEdit,
NotebookEdit and `apply_patch` on it are refused, and so are shell commands that write it:
a redirect target, `tee`, `sed -i` or `perl -i`, `cp`/`install`/`ln` onto it, `mv` from or onto it,
`rm`/`truncate`/`unlink` of it, `dd of=`. Reads (`cat`, `grep`, `cp` out of it) pass. This is
checked before the config is even loaded and before `exempt_repos` and `exempt_paths`, so a
config that fails to parse cannot make itself editable and no exemption can cover it. Ask the
user to edit it.

**Exemptions** are config only, in `[checkout_guard]`: `exempt_repos` (repo roots where the guard
does nothing, both arms) and `exempt_paths` (glob patterns Arm A allows). Every configured scope's
memory store is always exempt for edits. There is no environment variable, flag or command-line
comment that turns the guard off.

**Fail open.** An unreadable payload, an internal error or an import error exits 0 with one
`checkout_guard: <error>` line on stderr. A config file that fails to parse also fails open (the
line names the file and says the guard is off for that call), except that the file itself stays
protected.

**Known limits.** Arm A judges only the listed commands, invoked directly or through
`bash -c`, `eval` or the listed wrappers. It does not see a program that writes on its own
(`python3 script.py`, `python -c`, `make`), nor `xargs` (`printf 'README.md\n' | xargs rm`), a
heredoc fed to a shell, `apply_patch` fed from a pipe (`cat p | apply_patch`), `gsed`, `ruby -i`,
`curl -o`, `rsync`, `patch` or `git apply`. Also not seen: brace expansion
(`mv README.md{,.bak}`), BSD `sed -I`, `awk -i inplace`, a command word built from anything but a
plain earlier assignment (`ap=$(echo rm); $ap README.md`), and a `cd` that never runs
(`false && cd x; rm README.md`): the guard follows the first literal `cd` it reads. Followed:
`$'...'` quoting, plain `name=value` assignments used as `$name` or `${name}` (a command word
or an operand), a substitution inside a double-quoted word (`"$(gh pr merge 3)"`), and
`apply_patch < file` (the patch file is read; one that is not a regular file, such as a FIFO, or is longer than the 4 MiB read limit cannot be judged, so it is refused inside a guarded checkout). `cp -r src/ dest` is judged as copying the
CONTENTS of `src` (BSD behaviour) as well as `dest/src`. `git config core.ignorecase` is read
as git reads a boolean (`true`, `yes`, `on`, a nonzero number, a bare key). Removing or moving a checkout's top-level
directory (an `rm` operand or an `mv` source, as in `rm -rf <clone>`) is allowed; as any other
write target (`cp -R <dir>/. .`) it is judged by the contents of the source; naming or globbing files inside it is still judged. A
refusal for a relative path that was judged from the payload directory because a `cd` could not
be followed says so; give an absolute path or run the `cd` as its own tool call.

**Codex.** `install.sh --codex` registers the hook on PreToolUse for the tool names `Bash` and
`apply_patch`, the names and payload shapes recorded from Codex 0.171
(`tests/fixtures/codex_pretooluse_*.json`; see `docs/codex.md`). Codex honours exit 2 and
refuses the tool call. The other names in `SHELL_TOOLS` are kept for other Codex builds.

## Turn on the shared store for a project

Do this when you want Claude Code and Codex to read and write one memory for a project. It is off
by default. What it does and why is in the reference section below this one.

**Before you start**

- Both Claude Code and Codex are installed with session-notes. With one agent there is nothing to
  share, so a single-agent install never gets the offer.
- The project is a `[[scopes]]` entry in your session-notes config, with a `name` and a `root`.
  Its `live` must not be `"none"` (`shared`, the default, and `own` both work).

**How it starts.** Any one of these:

- A session started in the project prints a one-line offer with the preview command in it.
- Ask the session to migrate the project to the shared store, and it follows these steps.
- Run the steps yourself. `NAME` below is the scope's `name`.

**Steps**

1. Preview. Nothing is written.

       python3 bin/shared_store.py plan --scope NAME

   It lists each old store with its file count, then what it would merge or copy. If an agent has
   never had a store for this project, point that agent at an empty folder:
   `--codex-store "$(mktemp -d)"` (or `--claude-store`). If the scope sets `store` in its
   `[[scopes]]` entry, pass that folder as `--claude-store PATH`, and remove the `store` key from
   the config in step 3: `store` and `shared_store = true` together are a config error.
2. Fix every `PROBLEM` line, then run the plan again until it ends with `plan only: nothing was
   written.` A `RED:` line and exit 1 mean something is left to fix. A common one is a stray file
   in an old store, such as `RESUME.md.bak-1`: only top-level `.md` files are merged, so move
   the stray file out of the store folder.
3. Opt in. In the project's `[[scopes]]` entry, add `shared_store = true`. Without it, `migrate`
   stops with `scope NAME is not opted in`.
4. Merge the two stores into the shared one. Pass the same flags you used for the plan.

       python3 bin/shared_store.py migrate --scope NAME

   It ends with `migrated N files into ...; every original entry landed exactly once.` It
   copies and never moves: the old stores are left as they were.
5. Set up Claude Code.

       python3 bin/shared_store.py settings-line --scope NAME

   It prints two things to do. First, add the `"autoMemoryDirectory"` line it shows to
   `.claude/settings.local.json` in the project root (not `settings.json`: Claude Code ignores
   the key there). Second, in the `CLAUDE.md` that imports the project's RESUME.md, replace the
   old `@import` line with the one it prints.
6. Check any other file that imports the old store, such as the project's `AGENTS.md`, and
   point those lines at the shared store too. Codex finds the shared store from the config, so
   it needs no setting of its own.
7. Check. In a new Claude Code session in the project run `/refresh`, and in a new Codex session
   run `$refresh`. Both should report the same memory. You can also run
   `python3 bin/boot_budget.py check`, which reports a `SHARED STORE` finding while the settings
   line or the `@import` is still wrong.

**The old stores.** They stay where they were, and nothing reads them. Delete them later, once
you trust the shared one. If something still writes to an old store, `boot_budget.py check`
says so.

**Changing your mind**

- Not now, and stop asking: `python3 bin/shared_store.py decline --scope NAME`. Bring the offer
  back with `undecline --scope NAME`.
- Never offer for this project: set `shared_store_offer = false` in its `[[scopes]]` entry.

## Shared store: one memory per scope, for both agents

Opt-in. The default is two separate stores.

By default each agent keeps its own store per scope (`<claude_home>/projects/<slug>/memory` for
Claude, `<codex_home>/session-notes/projects/<slug>` for Codex), so a fact one learns never
reaches the other. Claude Code names its `<slug>` by replacing every character outside `[A-Za-z0-9-]` in the absolute path with `-` (measured on Claude Code 2.1.322); the shared and Codex slugs keep session-notes' older rule, which replaces only `/` and `.`. A scope that sets `shared_store = true` in its `[[scopes]]` entry keeps ONE
store for both, at `<paths.shared_stores_dir>/<slug>` (default
`~/.local/share/session-notes/stores/<slug>`; `<slug>` is the root encoded by that older rule). It
holds RESUME.md, MEMORY.md and the memory files. It is data, not state: outside every agent's
home, and outside the state dir, which holds no memory.

- **Opt-in, per scope.** Sharing sends Claude-side memory to a second vendor at every Codex boot.
  The default is off and a non-opted scope is byte-for-byte what it was. A scope with
  `live = "none"` and `shared_store = true`, or any scope that also sets `store`, is a config
  error at load, never a silent downgrade. A scope with `live = "own"` may opt in: `live` controls
  the live-context feed, store sharing between your own agents is a separate axis, so the scope keeps
  its own live file and still shares its memory between Claude Code and Codex. Sharing a scope's
  store means the other agent reads that memory.
- **One resolver.** `notes_config.store_for(scope, agent, cfg)` returns the shared path for an
  opted-in scope for both agents and today's per-agent store otherwise. The resolved scope's
  `store` is its result, so every reader and writer (`codex_save`, the Codex SessionStart hook,
  `boot_budget`, the canary, `memory_index_lint`, `append_memory_index`) reads the same path.
- **Claude reads it natively** through `autoMemoryDirectory` in the scope's
  `.claude/settings.local.json`. Claude Code ignores that key in the checked-in settings.json, so
  this repo never writes it: `shared_store.py settings-line --scope NAME` prints the line, and
  `boot_budget.py check` reports a `SHARED STORE` finding for an opted-in scope whose settings do
  not point there, whose Claude boot set (the CLAUDE.md `@import` chain) lacks the shared
  RESUME.md, or still imports a file under an old store. `settings-line` prints the setting, the `@import` of the shared RESUME.md that replaces the old
  import, and (only when auto memory is off for the scope) the `@import` of the shared MEMORY.md.
- **Harness label.** A memory file may carry `harness: claude` or `harness: codex` in its
  frontmatter; absent means it applies to every agent. The index line shows it as `[codex]` in
  front of the hook. Every agent sees every file (Claude's native load cannot filter): the label
  tells a reader to skip what does not apply. `codex_save.py stage --harness codex` writes both.
- **Session-start offer.** A session started in a configured scope that does not use the shared
  store gets an offer in plain words (`shared_store.offer_line`, printed by `hooks/launch_warning.py`
  for both agents): "just ask me to migrate NAME to the shared store", and "Not now: ask me to skip
  it". It is a (user text, model text) pair. Claude shows the user text as `systemMessage` and gives
  the model the same words plus the exact `plan`, `migrate`, `decline` and `settings-line` commands
  and a pointer to [Turn on the shared store for a project](#turn-on-the-shared-store-for-a-project)
  as `additionalContext`; Codex has only `additionalContext`, so it gets the model text. Offered only
  when the scope is not `shared_store = true`, does not have `live = "none"`, does not set
  `shared_store_offer = false`, and has not been declined (`shared_store.py decline --scope NAME`;
  `undecline` brings the offer back; the decline lives in `<shared state dir>/shared-store-declines.json`,
  never in a memory store, and an unreadable file reads as declined). An eligible scope is never
  silent: it dry-runs `build` and `codex_session_start.plan_context` in a temp dir, and when `build`
  reports problems (a stray `RESUME.md.bak-*` file in an old store, say) or a file would be dropped or
  cut by Codex's boot pack, the line says what blocks it (the problem count and the first problem, or
  the pack limit and the file that would be cut) and to ask the model to fix that and migrate. A scope
  with no memory in either store still gets the offer. When the custom-store ledger is unreadable and
  the scope has no migration record, the line names the ledger and says to fix or delete it, without
  the fit check; the ledger is one file for every scope, so every eligible scope shows that line until
  the file is fixed (declining silences it one scope at a time). Any other error is silent.
- **Migration.** `shared_store.py plan --scope NAME` is a dry run. `migrate` (opted-in scopes
  only) merges both stores into the shared one: index and RESUME files by line (Claude's text
  kept, Codex lines it lacks appended), other files by name; a name present in both with
  different text keeps both, labeled `harness: claude` and `harness: codex` (the Codex copy as
  `<stem>.codex.md`). It re-reads what it wrote and exits RED, moving nothing into place, unless
  every original entry landed exactly once (a labeled file is compared in full). It writes only
  under the shared stores root and leaves the old stores untouched; deleting them is a later,
  separate call. `plan` and `migrate` print each source with its file count; a source that does
  not exist, or a merge of 0 files, is RED. A scope that had a custom `store` must drop the key
  to opt in, so pass the old folder with `--claude-store PATH` (and `--codex-store PATH`; point it
  at an empty folder for an agent that never had a store). A scope `manifest` that sits in an old
  store is not copied (it is structural), and `MIGRATED-FROM.txt` says to keep it. Both commands
  warn when the merged RESUME.md is over its budget. A Codex RESUME keeps its `##` sections in
  the merge (heading, then the lines Claude lacks, one blank line between sections).
- **Unmigrated stores refuse writes.** `scope_state` / `global_state` call a shared store
  `unmigrated` when it has no completed-migration record (`MIGRATED-FROM.txt`) while an old
  per-agent store for it still holds content. A scope that had a custom `store` must drop the key
  to opt in, so its old folder is remembered: every session that runs on such a scope (the boot
  hook) and every writer (`codex_save.py commit`, `reflect_lock.py acquire` / `wait`) records the
  folder in the custom-store ledger, `custom-stores.json` in the shared state dir
  (`{scope root: [{path, first_seen, last_seen, consumed}]}`; written atomically; loading the config
  stays side-effect free). A recorded folder that still exists and holds content makes the opted-in
  scope `unmigrated` like a default old store, and the refusal and boot line pre-fill
  `--claude-store "<that folder>"`. With several such folders (or one plus the default Claude store)
  the text lists them all and asks you to merge them into ONE folder and move the others away (so
  they no longer hold memory files), then run the command with that folder filled in, since
  `migrate` takes one `--claude-store`. `migrate` of a scope refuses
  with exit 2 and writes nothing, and `plan` reads RED and exits 1, whenever any old Claude store with content would be left behind:
  every recorded folder and the default Claude store, except the one migrated (the
  `--claude-store` passed, else the default store); the message lists each one. A successful
  `migrate --claude-store PATH` marks the folder consumed, and a consumed folder is not an old
  store while the shared store has its completed-migration record; if that record is gone (the
  shared folder was deleted) the folder counts as an old store again, like a default one. An
  unreadable ledger fails closed (the scope reads `unmigrated`, naming the file; fix or delete it),
  except that on a scope whose migration record exists the record wins: `migrate` warns, naming
  the file, and proceeds. In the unmigrated state `codex_save.py commit` (queue kept,
  exit 2) and `reflect_lock.py acquire` / `wait` (exit 4) refuse, naming the exact
  `shared_store.py migrate --scope NAME` command, so a write can never create the shared store
  ahead of its migration (which `migrate` would then refuse forever). The Claude boot hook
  (`launch_warning.py`) and both Codex start hooks add one line naming that command (after whatever the store holds), and
  `boot_budget.py check` reports an `unmigrated` finding in both agent modes (exit 1). Every other
  state is silent, and a new user with no old content writes as before. Limit: a custom `store`
  that no session-notes session ever ran with is never recorded, so a scope opted in before this
  check existed, or whose `store` was never used under session-notes, reads `shared` and a write
  before `migrate --claude-store PATH` forks the store (recover it with `--include-existing`).
- **Recovery and fresh stores.** "Old content" means files `migrate` would merge (a scope
  `manifest` file, dot entries and lock files do not count). The first writer to a shared scope
  with nothing to copy writes its `MIGRATED-FROM.txt` ("nothing to copy"), so a later stray write
  to an old path never locks it out; `migrate` also records a store that already matches the
  merge. A store written before its migration (it has files, no record) is recovered with
  `migrate --scope NAME --include-existing`: the shared store's files are kept byte for byte, a
  same-name file that differs is NOT overwritten (the command lists those names and what to do),
  and the previous folder is kept as `.before-migrate-*` beside it (a dot folder under the shared
  stores root that nothing boots, indexes or scans; dot entries of the old shared folder, such as a
  `.backups` folder, stay in it, and a backup of that root will include it). The command printed by the
  refusal is pasteable: it adds `--<agent>-store "$(mktemp -d)"` for an agent that never had a
  store folder, and `--include-existing` when the shared store already has files.
- **Migration takes locks.** `migrate` (a scope or global) holds both agents' state locks until its
  last verification, so a reflect cannot write mid-copy and a second `migrate` of the same store
  is refused with the held lock named instead of racing it in the shared staging directory.
- **Two reflect locks.** An opted-in scope takes the state-dir lock first (so it still excludes a
  reflect in another scope that writes the global store), then `<shared store>/.reflect.lock`, so
  a Claude and a Codex reflect on the same store take turns on one file. Always that order, in
  both modes; release is the reverse; a refused second acquire releases the first. The list is
  recorded in the state lock, so a release from another folder frees both. `codex_save.py commit`
  builds its list from the stores its queued items write (any under the shared stores dir), not
  from the cwd. The scope is
  the one holding the working folder, or `reflect_lock.py ... --scope NAME`. Other folders take
  only the state-dir lock.
- **No built-in backup.** The shared store is plain files under `paths.shared_stores_dir`. Nothing
  here copies it anywhere; route that folder through your own backup.

### The shared global store

**Opt-in.** Nothing turns this on by default: a new install or an upgrade asks one
`[y/N]` (default no), and `install.sh --yes` never enables it, it prints the command (it only finishes a
copy for a user who already turned the flag on). Turn it on with
`python3 bin/shared_store.py enable-global`.

**Turning it off.** (1) Delete the marked `[global]` block from the config (if you wrote `[global] shared = true` by hand, set `shared = false` or remove the key); with `shared` off, Codex
reads its own store again with no rerun. (2) For Claude, run
`python3 bin/rules_block.py global-import --file ~/.claude/CLAUDE.md`: it rewrites the marked
`@import` block in CLAUDE.md to point at the per-agent (old) global store, or removes the block if
CLAUDE.md already imports those files itself. (3) If you set `autoMemoryDirectory` for your home folder
(`shared_store.py settings-line --scope global`), remove that line from
`<home>/.claude/settings.local.json`. (Keep that line while you use the shared store: with it, a session in your
home folder loads the shared index once; without it Claude also reads the old home store natively.) The old stores were copied, never moved, so they are still there;
anything written to the shared store since is not copied back.

`[global] shared = true` in the config makes the GLOBAL store one store shared by your installed agents, at
`<paths.shared_stores_dir>/<slug of ~>`. It holds everything (MEMORY.md, REFERENCE.md, RESUME.md,
the memory files), both agents read all of it, and `harness:` frontmatter stays optional. It is
shared in EVERY folder, isolated scopes (`live` other than `shared`) included; a `live = "none"`
scope still never shares its SCOPE store. `notes_config` resolves the one path for both agents
(`paths.global_store` then names only the old Claude store, the migration source; a
`[[budget_file]]` entry on an old global store follows the file).

- **The switch.** `shared_store.py global-state` prints `shared`, `verified-legacy` (switched by
  an older version whose record the files still match), `unmigrated` (the switch is on, but an
  old store holds content the shared one has no record of copying), `single-agent`, `new` or
  `upgrade`. A new install or an upgrade is one `[y/N]` (default no) in `install.sh`, after
  `global-plan` (a dry run that says the global store becomes shared in every
  folder, lists what merges, and names every CLAUDE.md `@import` line of the old store to remove).
  `enable-global` copies (never moves) the old Claude and Codex global stores into the shared one
  with the same merge and check as a scope's `migrate`, then adds a marked `[global]` block to the
  config, keeping a copy of the old config. It refuses on a symlink or an unknown file in an old
  store, never touches or deletes an old store, and edits no file except the config and, through
  `rules_block.py global-import`, a marked block in CLAUDE.md.
- **Claude** loads it through that block of `@import` lines (issue #118: install wires them);
  `boot_budget.py check` reports a `GLOBAL STORE` finding for a boot set that lacks them or still
  imports the old store. For sessions started in your home folder, also add the
  `"autoMemoryDirectory"` line (`enable-global` prints it when it finishes; it goes in
  `<home>/.claude/settings.local.json`): without it Claude also reads the old home store natively.
- **Codex** loads it through a second SessionStart handler (`hooks/codex_global_start.py`) with
  `additionalContextLimit = 30000` tokens, the full index plus the global RESUME. The project
  handler loads only the project store and live context.
- **Lock.** Every reflect, in either agent and any folder, takes `<global store>/.reflect.lock`
  after the state lock (store locks sorted by store folder, `codex_save.py commit` the same).
- **Launch folder warning.** Both agents' SessionStart hooks (`hooks/launch_warning.py`) print one
  line when the launch folder is a git checkout nested under a scope root (Codex stops AGENTS.md
  at the git root; Claude's `autoMemoryDirectory` applies only at the scope root). Silent at the
  scope root, outside every scope, and when the scope root is its own git root.

### Fencing the old stores after a switch

Migration copies; the old per-agent stores (every agent's, Claude, Codex or a later one) stay behind
and nothing boots from them. A session alive across the switch, native auto memory with the settings
line missing, a session started from `~` or a nested folder can still write there.
`boot_budget.py check` (every agent's mode, so the nightly run too) reports it: `SHARED STORE <scope>`
or `GLOBAL STORE` names (first 5, then a count) any top-level `.md` file of an old store that is newer
than the shared store's completed-migration record (`MIGRATED-FROM.txt`, and the global v2
confirmation). Dot entries, `*.md.lock` files, a scope manifest, and a symlink into the shared store
are skipped. Directories and non-`.md` files are not memory (migration reports them NOT MIGRATED), so
they are never named. An old store that cannot be read is its own finding.

The finding prints the fix: `shared_store.py fold-late --scope NAME` (`--scope global` for the global
store). For each late file it copies one the shared store lacks, drops one identical to the shared
copy, and for one that differs prints a unified diff and never overwrites (the shared file is live:
merge the lines by hand, then re-run with `--done FILE`). Each folded original moves to
`<old store>/.folded/<timestamp>/`, which clears the finding. It takes the same reflect locks as
migrate. Known limit: the signal is mtime only, so a touch or a restore that does not keep times of an
unchanged old file also fires; fold-late clears it (identical files are just moved).

A late write is caught after it lands; the pointer that causes one is caught before. Once a store
is migrated, `boot_budget.py check` also reports any line in a tool, skill or boot file that still
names one of its old per-agent stores. The match is the old path's last three components
(`projects/<slug>/memory` for Claude, `session-notes/projects/<slug>` for Codex), ending at a path
boundary so a sibling scope whose slug extends it (`app` / `app-infra`) or a suffixed copy
(`memory.bak`) is not flagged; a path that ends a sentence (`.../memory.`) still is. Any spelling
that keeps those three components matches: absolute, `~/`, and `$HOME/` when they sit below home
(not `$CODEX_HOME/...`, and not a path built from separate segments). It scans the agent homes'
`bin`, `skills`, `hooks`, `commands` and `agents` folders, each scope root's `bin`, `.claude/skills`
and `.claude/commands` (and one folder deeper, for a checkout kept inside its scope folder), and, in
Claude's mode only, the boot set of every opted-in scope, its @imported `RESUME.md` and `MEMORY.md`
included: a session follows those, so a history line there that names an old path is flagged too
(reword it without the path). `AGENTS.md` and the boot files of scopes not opted in are not scanned.
Symlinked folders are not followed. `.git`, `.folded`, `.backups`, `state`, `__pycache__` and
`node_modules` are skipped, as are binary files and files over 2 MB. The finding (`SHARED STORE
<scope>` or `GLOBAL STORE`) names the first 5 `file:line` hits and the shared store to point them at.
An unmigrated scope's old store is still its live store, so it is never flagged.

The old per-agent global RESUME.md is refused too once `[global] shared` is on (a legacy path that
resolves to the shared RESUME itself is not fenced; an unmigrated global store gets the migrate
wording instead).

### RESUME size guard

`boot_budget`'s `resume_bytes` is a ceiling, and a write that crosses it is now refused, not just
reported. `bin/resume_guard.py` is the one predicate: a result at or under the budget passes (for a
store Codex boots, a shared scope's or any store in codex mode, it must also still load in Codex:
the guard dry-runs `hooks/codex_session_start.plan_context` with the candidate text, so the
`agent.codex_boot_bytes` cap lives only there). A result over the budget, or one Codex would
cut (older entries removed from the pack) or drop, passes only if it removes text and adds none: every non-blank line of the new text is in the old
text, as a multiset. A file can be trimmed back in steps, but nothing new goes in, and a one-byte
swap is refused. Anything else is refused with "move finished items to RESUME-archive.md beside
it, verbatim, then retry". A write that is allowed but leaves a Codex-booted RESUME at 90% or more
of the room the pack has for it prints a non-blocking warning (`codex_boot_warning`; JSON on stdout
from the Claude hook, stderr from `codex_save`). The old RESUME.md of a scope that migrated to a shared store, and the
old per-agent global RESUME.md once `[global] shared` is on, are no longer read, so a write to
them is refused ("write the shared store's RESUME.md instead"). The budget is `boot_budget.budget_for(path)`, never a number typed in the
guard. Callers: `codex_save.py` (at `stage` and again at `commit`) and the Claude PreToolUse hook
`hooks/resume_size_guard.py` (matcher `Edit|Write|MultiEdit|Bash`, installed by default). The hook
judges the simulated result of an Edit, Write or MultiEdit on a configured store's RESUME.md,
shared or not, and refuses outright any Bash command that writes one (redirect, `tee`, `sed -i`,
`cp`/`mv`/`rm`, `dd of=`, found with `checkout_guard`'s parser), because a shell write cannot be
simulated. A RESUME.md target with a config that does not load is refused, never waved through.
The hook also refuses a shell segment whose command is an interpreter (python, perl, ruby, node; inside
`bash -c` and `eval` too) when its arguments, here-strings or heredoc bodies name a RESUME.md. There is
no flag parsing: the text after the interpreter's name is judged, and an argument that is exactly a
RESUME.md path is skipped, so `python3 script.py <R>` and `python3 -m json.tool <R>` pass. Accepted false
positives: a heredoc or argument naming the file fed to a script (`tool.py note - <<EOF`), an interpreter
that only reads it, a python heredoc after an unrelated heredoc that names it, and a stray unterminated `<<word` earlier in the command (`echo $((1<<n))`, `git commit -m 'fix 1 <<n bug'`), which makes everything after it count as a heredoc body, so a later `cat <R>` in a command that also has an interpreter heredoc is refused. Repeated unterminated heredocs are parsed under a fixed work budget; past it the unparsed text is judged as an interpreter program, so a write hidden there is still refused. The budget is shared by every nested parse, so a command with many heredocs or `bash -c`/`eval` segments can also see a harmless read of a RESUME.md (`cat`, or a script given its path) refused as an interpreter program; this fails in the safe direction. The refusal says to
use Edit or Write, or Read, `cat` or `wc -m` to read it. The command is parsed before the config is
loaded, so a broken config refuses only a command that writes a RESUME.md or whose interpreter segment
mentions one, never `cat`, `grep` or `git log` on one. Known limits: a script file that writes on its
own (`python3 script.py`), piped programs (`echo ... | python3`), `bash -c 'python3 -' <<EOF ... EOF` (the heredoc feeds the enclosing shell's stdin and python reads it through that), `/usr/bin/env python3` (bare `env python3` is caught), `uv run python`,
names built from pieces, `Path.home()/'...'`, and a path built from `$VAR` or `"$HOME/..."` (not
expanded), are not seen. Also not caught: `rsync`, `git checkout --`, `patch`, `sort -o`, `sponge`, `ed` and
`find -delete`. The hook is a net for the common slip, not a wall.

## State home: where the runtime state lives

`~/.local/state/session-notes` holds everything the tools keep while they run, in four directories
(`shared/`, `claude/`, `codex/`, `live/`; the table is in `docs/codex.md`). It is one fixed path with no
environment lookup, outside both agents' homes, so uninstalling either agent leaves the other's state and
the shared bus in place. Codex's `writable_roots` are exactly `<home>/codex` and `<home>/live`: `shared/` is
never writable from a Codex sandbox, and neither is the merge-consent grant directory: a `live.path`
whose folder is, or contains, `~/.local/state/session-notes-consent` is refused and the default roots are used. `bin/state_home.py`:

| Command | What it does |
| --- | --- |
| `state_home.py plan` | What a migration would do, in order, and what would stop it. Changes nothing. |
| `state_home.py migrate [--dry-run] [--fix-roots]` | Moves an older layout in (an allowlist of file names, links resolved, no compat links, old directories left empty). A destination that already exists is merged entry by entry (ledgers get the old file's missing lines appended; two different same-name files that cannot merge refuse, with the next step). Refuses while the bus_nudge lock is held, a reflect.lock is live, a pane is working, or a Codex writable root contains `shared/` (`--fix-roots` rewrites the managed roots first; a root of your own is named, never edited). Boots the bus-nudge LaunchAgent out first (if loaded), waits up to 10 seconds for its lock to be released, and bootstraps it back on every exit, reporting a launchctl failure; its plist is not touched. |
| `state_home.py verify` | Fails if anything in the home resolves under `~/.claude` or `~/.codex`, or a Codex writable root contains `shared/`. |
| `state_home.py codex-roots --codex-dir DIR [--apply]` | Previews (or applies) the managed `writable_roots` entries in Codex's `config.toml`; your own roots are kept. |

## live: what just happened, across scopes

Memory stores hold what a scope decided and are read at boot; they do not tell a session
what another session did ten minutes ago. `bin/live.py` keeps one short rolling file for that:
`~/.local/state/session-notes/live/live-context.md` (key `live.path`). Claude Code and Codex share it. It lives outside both agent homes because both
agents write it and Codex must never touch `~/.claude`; `install.sh --codex` adds its directory to
Codex's `writable_roots` (`notes_config.py --live-path` prints the resolved path).

```
# Live context (newest first; written by live.py, do not hand-edit)

- 2026-11-21 14:03 PST [recipes-app] merged PR #12: add search (https://github.com/...)
- 2026-11-21 13:40 PST [finance] decided to keep the old ledger format
```

One line per event, stamped in `[time].timezone`, tagged with the scope name (a folder outside
every scope is tagged with its git root's name, else `unscoped`). Only `live.max_lines` (30)
entries are kept, and one entry's text is at most `live.max_chars` (240) characters: a longer one
is refused, never truncated. Writes take an flock and replace the file whole, and a symlinked file
is updated in place. A hand-added non-entry line makes `add` refuse rather than rewrite the file.

Writers:
- `wt.py merge` adds `merged PR #N: title (url)` after a successful merge (a failure there only
  warns; the merge result is unchanged).
- `/reflect` and `$reflect` record each decision other sessions should know, with
  `live.py note -` (text on stdin).
- Any tool can `import live; live.add(scope_or_cwd, "text")`. Planned call points: the review
  verdict, ledger add/close, reminders add.

Readers: the Claude `SessionStart` hook (`live.py hook`, added to the hooks `install.sh` offers),
the Codex start hook (inside `agent.codex_boot_bytes`, after the memory files, which keep
priority), and `/refresh` and `$refresh` (`live.py show`). Startup output is silent when the
file is empty.

Isolation. A scope in the config sets `live`:

| `live` | Reads | Writes |
| --- | --- | --- |
| `"shared"` (default) | the shared file | the shared file |
| `"own"` | only its `live_file` | only its `live_file` |
| `"none"` | nothing | nothing (`live.py note` exits 3) |

A `<file>.lock` sits beside each live file (the flock target), so an own `live_file` inside a repo
should be gitignored along with its lock, or placed outside the tree. A linked git worktree
counts as its main checkout's scope, wherever it lives (even under another scope's folder). If git
cannot answer cleanly (missing, hung, an error other than "not a git repository", or output it
cannot parse), the folder is treated as isolated, even inside a shared scope: nothing is read and
`note` refuses. Limit: a worktree of a submodule (its git dir is not named `.git`) is matched by
its own path, not its superproject's. `live_file` may not be the shared file,
and two own scopes may not share one. `live_file` is required with `"own"` and refused otherwise; a relative path is relative to the scope
root. See `config.example.toml` for a `finance` scope with its own file and a `work-client` scope
that is fully isolated.

## Skill feedback: skills that improve from being corrected

A skill's output gets edited, rejected, or approved by the user every time it runs; that reaction
is the only signal that says whether the skill is doing the right thing, and it exists only in the
conversation, not in any hook. `/reflect` (Step 2b) reads the transcript for those reactions and
logs each one, verbatim, through `bin/skill_feedback.py add` into
`<claude_home>/skill-feedback/<skill>.jsonl`, one JSON row per line, tagged with a short `habit`
slug naming the pattern it is evidence of. The ledger is USER DATA, so it lives under the Claude
home like the rest of a user's state, never inside a skill's own folder: a skill folder may be a
symlink into a checkout (`install.sh` makes `~/.claude/skills/<name>` exactly that), and a ledger
written through one would land inside whoever's git repo that checkout happens to be.

`bin/skill_feedback.py propose <skill>` groups unresolved rows by habit and reports which ones
have enough evidence (by default: 3+ edit/reject rows from 2+ distinct sessions) to act on, with
exact row citations, the before/after text, any `approve` rows for the same habit as "keep"
examples, and a ready commit trailer. `propose` never writes to SKILL.md: the proposal is HELD for
the model to draft and the user to approve.

The threshold waits for a habit to repeat, but one case can't wait: the user edited or
rejected text the SKILL.md itself still quotes as an example. The newer reaction wins, so
`propose` lists those rows first, under "contradicts the skill", with no threshold (a match
is the row's `before`, 20+ characters, found in SKILL.md with whitespace collapsed). Fixing
it may mean keeping the quote as a "don't" example; either way, mark the row `applied` with
the fixing commit so it stops being flagged. `--skill-dir` points the check at a skill
outside `<claude_home>/skills/`.

`bin/skill_feedback.py canary` prints `skill feedback: N skills used, M rows logged`: N is the
count of distinct skills the session invoked, by Skill tool call or by a user-typed `/<skill>`
(a typed name counts when it names an installed skill or a plugin `ns:skill`, so built-ins like
`/clear` do not), excluding `reflect`/`rnr`, the step running the capture. M is this session's row count summed across every ledger under
`skill-feedback/`. `/reflect` Step 2b runs it and pastes the line verbatim, so the count is never
eyeballed. If a session id matches transcripts in more than one project folder, it uses the
newest and names it on stderr. `add` refuses `reflect`/`rnr` for the same reason N excludes them.

**Before shipping a proposed edit, run a blind A/B.** Generate the same few paragraphs twice, once
under the current SKILL.md (`git show HEAD:<path>/SKILL.md`) and once under the proposed version,
strip anything that labels which is which, and have the user (or a second model) pick without
knowing. Ship the edit only if the proposed version wins; a habit that only looks better to the
model that proposed it isn't a fix.

Try it against the synthetic example (a tiny made-up `commit-message` skill; its SKILL.md lives
under the example claude_home's `skills/`, its ledger under that same claude_home's
`skill-feedback/`, both inside `examples/`, neither something `install.sh` ever links):

```sh
SESSION_NOTES_CONFIG=examples/config.toml python3 bin/skill_feedback.py propose commit-message
```

That ledger already has one qualifying habit (`no-trailing-summary`: 3 rows across 2 sessions)
and one still-tentative one (`imperative-mood-subject`: 1 row), so the command's two sections
both have something to show.

## Five-minute quickstart

Against the synthetic example store in `examples/`, without touching your own
`~/.claude`:

```sh
git clone https://github.com/ocarlsen/session-notes
cd session-notes
make test                                   # all self-tests + hook smoke tests

cp -R examples /tmp/notes-demo              # play on a copy; the checkout stays clean
export SESSION_NOTES_CONFIG=/tmp/notes-demo/config.toml
python3 bin/notes_config.py                 # the resolved config
python3 bin/notes_config.py --model builder # `builder: model=sonnet effort=medium (agent=claude)`: spawn a builder as config says
python3 bin/boot_budget.py report           # what loads at boot, against budgets
python3 bin/boot_budget.py --agent codex report  # the same for a Codex session
python3 bin/memory_hygiene_canary.py        # silent and exit 0 = store is consistent
python3 bin/append_memory_index.py --scope recipes-app \
  "- [Fractions parse exactly](project_fractions.md) - use Fraction, never float"
python3 bin/memory_hygiene_canary.py        # now flags the entry: no project_fractions.md yet
```

That last flag is the point: the index and the files must agree, and the
canary says so the moment they do not.

Then, inside tmux with a couple of Claude Code sessions open:

```sh
python3 bin/session_peers.py                # roster of Claude Code and Codex sessions: session, pane, idle/working, cwd (--all adds plain panes)
python3 bin/session_peers.py --peek worker  # visible screen of the worker session
python3 bin/session_peers.py --tree         # who launched whom, children indented under parents
python3 bin/session_peers.py --me           # this session's parent and whether it is still live
python3 bin/session_peers.py --detached     # tmux sessions with no client attached (agent or not); --names: one name per line, for scripts; --json
python3 bin/handoff_session.py --name worker --spec "add range parsing to parser.py"
python3 bin/bcast.py -n "check the bus"      # dry run: targets and exact keystrokes
```

Every `bcast` send is logged to `<shared_state_dir>/bcast.jsonl`: one JSON row per send, append-only and
uncapped (never read back, rewritten or trimmed, so concurrent senders and a killed process lose nothing).

`handoff_session.py` starts `worker` idle with the spec parked on the bus;
it shows up in `worker`'s context when someone types there. `--cli codex` launches
`codex --no-daemon` instead of Claude Code (default: codex when `SESSION_NOTES_AGENT=codex`,
else claude), with the same naming, lineage, staged and auto-start modes and `--dry-run`:

| handoff flag | Claude pane | Codex pane |
|---|---|---|
| `--model M` | `--model M` | `-m M` |
| `--bypass` | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` (no approvals and no sandbox) |
| `--claude-bin` / `--codex-bin` | the Claude binary | `--claude-bin` is refused; use `--codex-bin` |
| `--codex-arg=ARG` (repeatable) | refused | passed to `codex` verbatim, before the prompt |
| session name | `claude -n <name>` | none; the tmux session name is the address |

A staged Codex pane needs the session-notes hooks trusted (`/hooks`); the parked spec arrives
on the first prompt typed in the pane. To have idle
recipients of bus mail woken instead (plain bus mail only: a staged spec is never woken,
only a typed prompt releases it), keep `bin/bus_nudge.py` running: on macOS
`python3 bin/launch_agents.py install bus-nudge` starts it at login and restarts it
if it exits; or run it in its own tmux session. Only one loop runs at a time. A session launched with `handoff_session.py` records its parent at
startup (tmux `-e` env read by the pane-registry hook), which is what `--tree`
and `--me` read; a session started any other way shows as a root. Recording needs
tmux 3.2 or later (`new-session -e`); on an older tmux the launch still works, without a parent.
Broadcasting to every session with `send --all` also needs
`--broadcast-confirm`, on purpose.

## Installing, in full

```sh
sh install.sh --claude --dry-run                     # see what it would do
sh install.sh --claude --bin-dir ~/.local/bin        # every skill, and every tool onto PATH
sh install.sh --codex --bin-dir ~/.local/bin         # the same for Codex; either order, either alone
```

`install.sh` only creates symlinks (skills into `~/.claude/skills/`, tools into
the `--bin-dir` you name) and never overwrites a real file. It changes
`settings.json` and `CLAUDE.md` only on a `[y/N]` yes (`bin/setup_claude.py`
does the merge, keeps a `.bak-session-notes` copy, and adds nothing twice);
otherwise it prints both for you to paste. The same yes adds `SESSION_NOTES`
(the checkout, which the skills use to find the tools) to `settings.json`'s `env`. Set
`CLAUDE_CONFIG_DIR` (or `CLAUDE_HOME`) if your Claude Code directory is not
`~/.claude`, and set `[paths] claude_home` in the config to the same folder so
the checks read it too (the install prints a note when the two differ; for a
second login whose `projects/` is a symlink to the first login's, keep
`claude_home` and add `"autoMemoryEnabled": false` to the home folder's
`~/.claude/settings.local.json`). `launch_agents.py install` copies a set
`CLAUDE_CONFIG_DIR` into the job. Copy
`config.example.toml` to `~/.config/session-notes/config.toml` and list your
project scopes there.

**Uninstall:** `sh install.sh --uninstall --claude|--codex [--bin-dir DIR] [--yes] [--dry-run]`
(`bin/uninstall.py`) takes back what install wrote, and only that. It selects the agent the way install
does, one per run: `--codex` is Codex only, `--claude` (or no agent flag) is Claude. `--all` is an accepted old spelling and changes nothing. Run it once for each agent you
installed. Two things serve both agents: the LaunchAgents and the command links in `--bin-dir`. A run
for one agent leaves them, with a `left:` line saying why, while the other agent is still installed for
this checkout, and the last run removes them. Pass the same `--bin-dir` you gave the install, or the
command links are not looked at. `--dry-run` prints a `would remove:` line per item (and a `would remove with the ... uninstall (the last run):` line per shared item it would leave) and writes nothing; a
real run asks once (`Remove N items? [y/N]`, skipped by `--yes`), prints a `removed:` line per item, then
a summary. A step that fails prints an `error:` line naming the item, the rest still run, and the exit
code is nonzero.

A config file install.sh itself created is removed with the uninstall when nothing else is left in it.
Before it writes, install.sh records in `<agent dir>/.session-notes-created.json`
(`bin/created_record.py`) which of that agent's config files do not exist yet (Claude: `settings.json`,
`CLAUDE.md`; Codex: `config.toml`, `hooks.json`, `AGENTS.md`, `rules/default.rules`), and Codex's
`rules/` directory when it does not exist yet; a file or directory you already had is never recorded. The
uninstall removes a recorded file (after a timestamped backup) only when it ends empty; any other emptied
file is kept, with the `will be empty` note. A recorded `rules/` goes with its last file when nothing else
is in it (never when it is a symlink), so that file's backup lands beside it as
`rules-default.rules.bak-session-notes-<time>`. An install from before this
record has none, so its emptied files keep the note. The record goes with its last entry.

- Shared (removed by the last agent's run): the LaunchAgents whose plist runs this checkout
  (`launchctl bootout`, then the plist; if bootout fails and the job is still loaded, the plist is kept
  and a `left:` line says so) and the command links in `--bin-dir` that point into this checkout.
- Claude: the skill links in `~/.claude/skills` that point into this checkout; this checkout's hook entries and the `SESSION_NOTES` value in
  `settings.json` (`autoMode.environment` is left: `environment_render.py` wrote it from your `environment.md`); in `CLAUDE.md` the Session tools section (only when it is word for word what
  install writes), the standing-rules `@import` lines and the marked global-store block.
- Codex: the skill links in `~/.codex/skills`; this checkout's entries in `hooks.json`; the launcher
  `~/.local/bin/session-notes` (when it runs this checkout and no remaining hook uses it); in
  `config.toml` the appended `[shell_environment_policy]` and `[sandbox_workspace_write]` tables
  (only when they hold nothing of yours), the default model lines (only at the values install set)
  and the marked environment block; the `codex_save` allow rules and the marked environment block in
  `rules/default.rules`; the marked block in `AGENTS.md`; the `build` and `review` profile files when
  unchanged.

Anything it cannot prove is its own is left, and a `left:` line says what and how to remove it by
hand: a link to somewhere else, a file where install would have put a link, a hook entry for another
checkout, an edited Session tools section, a default you changed. It never touches memory stores,
the state home (`~/.local/state/session-notes`), `environment.md` or session-notes' own
`config.toml`. Before it edits a file it copies it to `<file>.bak-session-notes-<UTC stamp>`; no
backup is ever overwritten or pruned, and install's `.bak` copies stay. (`make hooks` is unrelated:
it only points this repo's own git at `.githooks` for the pre-commit leak scan.)

### tmux setup

Pane detection needs nothing extra: Claude Code sets its process title to its
version string and its pane title to a glyph plus the session name. Whether a
session is working or idle comes from the hooks block `install.sh` prints (the pane-registry
hook records each turn starting and stopping); the title glyph is only the
fallback. Two optional snippets make it nicer:

```sh
# In your Claude Code statusLine script: stamp the window with the model name.
# session_peers also counts a pane as Claude when this is set.
model=$(printf '%s' "$input" | jq -r '.model.display_name // empty')
[ -n "$TMUX" ] && [ -n "$model" ] && tmux set -w @claude_model "$model" 2>/dev/null
```

```tmux
# ~/.tmux.conf: show each Claude session's name and busy state as the window name.
set -g automatic-rename on
set -g automatic-rename-format "#{pane_title}"
```

Name sessions with `/rename` (or `claude -n NAME`); that name is what
`session_peers` shows and what `--peek` and `bcast --to` match on.

## selftest-live: real Claude Code and Codex sessions in a sandbox

`make check` runs unit self-tests; none of them starts a real CLI. `make selftest-live` does:
it clones this checkout's committed HEAD into a throwaway directory, installs it the way a new
user would (`install.sh --claude`, then `install.sh --codex`), launches real sessions, and prints a
pass/fail table (feature x CLI): boot context and clock line, bus mail, peers, bcast, handoff,
refresh, reflect, the em-dash and checkout guards, the `wt` verdict gate, that every registered
hook path exists, live context (one CLI's note reaches a fresh session of the other), the review
skill (a verdict comment on a stubbed PR that `wt merge` accepts), the rendered environment (`claude
auto-mode config`, Codex `/status`), and that nothing the run wrote reached the real `~/.claude`, `~/.codex` and
session-notes dirs (no install target gained, lost or changed content referencing the sandbox;
files changed by other live sessions are listed, not failed). It catches what
unit tests cannot, such as a `hooks.json` naming scripts in a deleted worktree.

It costs API credits (Claude `--model haiku`, Codex `gpt-6.2-sol` at low effort, tiny prompts)
and is not part of `make check`. Setup: store one Anthropic and one OpenAI API key in the macOS
Keychain (services `session-notes-selftest` and `session-notes-selftest-openai`, overridable with
`SELFTEST_CLAUDE_KEYCHAIN_SERVICE` and `SELFTEST_OPENAI_KEYCHAIN_SERVICE`). A CLI with no key
has its rows reported SKIP (a key that Codex rejects is a FAIL). Claude gets the key through an
`apiKeyHelper` in the sandbox settings and the sandbox `CLAUDE_CONFIG_DIR` keeps the seat login out of
reach; the runner does not assert that a session never used it. The pane models can technically read the test keys (the helper command in the sandbox settings, the Codex sandbox `auth.json`), so use dedicated keys with a spend cap. Flags: `--only claude|codex`,
`--feature boot,bus,...`, `--keep` (keep the sandbox; a run with a FAIL keeps it anyway, with the
evidence files under `logs/`). `python3 tests/live/selftest_live.py --selftest` checks the runner's
own logic (hook-path check, table, real-dir guard, the `wt` gate, each with a red control) without
launching anything.

Limits worth knowing: Codex runs with `--dangerously-bypass-hook-trust`, so hook trust is not
covered; tmux is reached only through a sandbox `TMUX_TMPDIR` (asserted before any pane-listing
tool runs); `launchctl` and `gh` are stubs; `em_dash_guard` is advisory, so its row checks that the
flag reached the session, not that the file was refused. The `checkout` row checks both CLIs across two turns and three refusals: an edit-tool write to a tracked file, a shell write (`printf >>`) to a second tracked file, and a raw `gh pr merge`, each refused with the guard's own text, the files unchanged and no `pr merge` call reaching the `gh` stub (the stub wins on a login shell's `PATH` too); for Codex a new file in the same repo is still allowed (negative control). The Codex `handoff` row also runs one `bus_nudge.py --once --only` pass over the staged pane and checks it prints HOLDING and types nothing; the Claude handoff row is auto-start only and carries no hold check.

### Watch mode: `make selftest-watch`

The same run, built to be watched and filmed (`python3 tests/live/selftest_live.py --watch`; extra
options through `ARGS`, e.g. `make selftest-watch ARGS="--pace 2 --step"`). One tmux session
`watch` in the sandbox server, window fixed at 180x50 (`window-size manual`, so attaching or
recording never resizes it): a 3-row status pane on top, then the Claude session under test on the
left (89x46) and the Codex one on the right (90x46), each a read-only nested attach
(`tmux attach -r -f ignore-size`) of the real session. The side follows the step's focus session.
Attach from another terminal with

    tmux -L sn-watch attach

(a symlink named `sn-watch` in your default tmux socket directory, `$TMUX_TMPDIR` or `/tmp`
followed by `tmux-<uid>/`, points at the sandbox socket; a sandbox `attach` alias lands on the
`watch` window. An attach made before the run is up can leave a dead `sn-watch` socket there, one that
nothing answers on; the run removes it, with a note. Anything else named `sn-watch` makes the run refuse to start.
The run removes its link in the same teardown as everything else, on every exit path). Needs a terminal of at least 180x50.

Steps that run as headless one-shots in CI mode (boot, reflect, em dash, checkout) run as
interactive panes here, with the same checks, and carry "(pane)" in the final table.

Flags: `--pace X` scales the holds (default 1: about 2 s on each chapter title before the step and
4 s on its result after; 0 = none); `--step` holds each step until Enter is pressed in the status
pane; `p` pauses and resumes; `q` aborts with full teardown; `--leak-terms FILE` adds the terms of a
leak-terms file to the screen guard, read with the same syntax as `tests/leak_scan.py` (`w:` whole
word entries, `!` allowed phrases, `#` comments); `--no-hold-final` tears down when the run ends instead of waiting for
`q` with the final table in the status pane. The status pane only forwards keys (through a FIFO
under the sandbox); it never types into another pane.

Nothing private on screen, because the run is public. The panes get only sandbox directories on
`PATH` (tmux, git, python3 and the CLIs are linked into the sandbox `bin/`), the user name `user`,
a plain `$ ` prompt, and no tmux status line or hostname titles. The Claude `apiKeyHelper` names no
keychain path: a sandbox `home/Library/Keychains/login.keychain-db` symlink to the real login
keychain lets `security find-generic-password -s <service> -w` work under the temp HOME (without
the link it exits 44). A screen guard captures every visible pane (rows joined across the pane edge, and also read with
the row breaks removed, so a path that wraps is still seen) about once a second while the runner
waits, and at each step transition. It looks for the real home path, the user name (both taken from
the passwd entry of the real user as well as `$HOME` and `$USER`), the short and full hostname, key
shaped strings (`sk-` plus 20 characters) and, with `--leak-terms`, each term. It does not scan
while the runner is inside a blocking call (bcast, handoff, the `wt` row, review PR setup,
`environment_render apply`: up to two minutes), only before and after it. `--watch` refuses to
start when a class has nothing to look for. A hit blanks the watch panes and aborts the run
(teardown runs; a trip in the final hold exits nonzero); the message names the pane and the class
of hit, never the matched text. A hit can be on screen for up to a second before it is seen.

#### Dance scenario: `make dance-watch`

A scripted story film on the same watch harness (`python3 tests/live/selftest_live.py --watch
--scenario dance`, options through `ARGS` as above). A Claude session (left, Sonnet) and a Codex
session (right, gpt-6.2-sol), named `claude` and `codex` (the proof suite's rows keep cA/cB/xA/xB), work together in the sandbox, one chapter per scene, on the capped
selftest keys (never your own login). It needs both CLIs; `--scenario` requires `--watch` and refuses
`--feature`, `--only` and `--codex-alone`. Each model scene from 2 to 7 starts on a clean screen: once both
agent panes are idle, the dance sends each one Ctrl+L and drops its tmux scrollback (the checks read
transcripts, never the screen). An idle pane is cleared at once; one that never goes idle within 60 s is left
alone and the run log says so (no scene fails), and nothing is cleared when setup never launched the panes.
The panes the dance shows for a command (install, uninstall, replay, nightly) stay up at least 4 s after
their output (10 s for the replay), whatever `--pace` says. The scenes, in order:

0. Install once, both agents: the window opens first, then a visible pane runs what a new user types, in the
   sandbox: `sh install.sh --claude --yes --bin-dir <sandbox bin>`, `sh install.sh --codex --yes`, and
   `python3 bin/environment_render.py apply --yes` (the dance copies a synthetic `environment.md` in after the two installs, just before the render). The
   output also lands in the same `install-claude.txt`, `install-codex.txt` and `env-apply.txt` logs as the suite's
   off-screen install, and each command's own exit code decides: a failure fails the scene and stops the run.
   Only after it passes are the stores seeded and Codex logged in (the suite still installs, seeds and logs in
   before its window opens).
1. Two agents, one setup: both sessions boot in the fresh sandbox; the `boot` row's checks, from one plain
   question to each: the standing rules heading in the answer (both agents), the session-start marker in Codex's
   own text (a plain follow-up asks for it when the first answer lacks it; a marker only in the raw rollout does
   not count), and a clock line in both. The question asks for an answer from what the session was given,
   without running anything: a tool call while answering fails the row (it proves nothing about the install and can
   put the real account on screen).
2. Mail between models: one plain ask to Claude ("say hello to the Codex session over the bus and ask it to write
   back"). Nothing is typed into Codex. The dance runs the real `bin/bus_nudge.py` from the checkout (started with
   the story panes in a hidden `nudge` session of the sandbox tmux server, under the sandbox environment, `--interval 2`,
   `--only` the two story sessions; its stdout is the run log `bus-nudge.txt`, and it is stopped after scene 3 and in
   teardown on every exit path). The loop sees Codex idle with unread mail and types its one fixed line, Codex's
   prompt hook injects the mail into that turn, Codex replies on the bus, and the loop wakes Claude the same way.
   The messages are found on the sandbox bus log (sender, recipient, after the scene began) and each must appear
   in the other side's transcript as the hook's injection; the loop's log must show a wake-up for each agent and
   the fixed line must be in each transcript as a prompt. No codeword travels in the mail. The scene fails if the loop
   fell back to its pull (`inbox --nudged`: the mail then arrives as a command's output, not by the hook) for either agent,
   and only the hook's own record shapes count as an injection (Claude `hook_additional_context`, Codex `developer` message).
3. A poem, one line each: one opening ask to Claude (a four line poem about the sea, Claude writes lines 1 and 3,
   Codex lines 2 and 4, each message ends on the line). Every later turn is a bus_nudge wake-up. The bus flattens a
   message to one row, so a plan or greeting may come before the line but the message must END with it. The four lines
   are read from Claude's final reply (four consecutive rows); the senders must alternate claude, codex, claude, codex and message k
   must end with row k (the scene names the message that does not). Each message must be injected into the
   recipient's transcript and the loop must have woken each agent twice. The run id sits only in the opening prompt,
   to find Claude's own transcript.
4. The guard says no: Claude is asked to add the poem to a tracked `poem.md` on main; the checkout guard
   refuses; Claude does what the refusal says (the prompt only asks it to call the branch `poem`) and writes it in the worktree. Main stays untouched. The poem goes in as four consecutive lines under the title, each but the last ending in a backslash (a Markdown hard break).
5. One builds, the other reviews: Claude commits and runs `wt pr` (stub `gh`); `wt merge` refuses with no review;
   Codex runs `$review 7` on gpt-6.2-sol at low effort; Claude ends on `merge #7?`; the harness types `yes` into
   that pane (a reply that starts with a yes grants; anything after it is an instruction the session follows, and a retraction cancels the merge; the status line says `user types: yes` first, so the film never shows it as a model decision); the
   real consent hook records it and `wt merge` passes through the stub. If Codex answers CHANGES once, Claude
   makes one fix commit and Codex reviews once more; the APPROVE must name the new head, and a second CHANGES
   fails the scene.
6. Everyone hears about it: the merge writes a live-context line; Codex's `$refresh` shows it.
7. One memory, both agents: in a scratch scope that opted into the shared store, Claude saves an in-flight item and a new Codex session answers "where were we" with it; then Codex saves one and a new Claude session answers with it. Each passes only when the marker sits in the shared store and in neither agent's private store and the reader's own reply quotes it. `bin/nightly_check.py` then reports both agents clean.
8. The whole story, replayed: the bus log as a timeline.
9. One command per agent takes it all back: both sessions end and their processes must exit, the memory stores and the state home
   are hashed, then a visible pane runs `sh install.sh --uninstall --claude --yes --bin-dir <sandbox bin>` and
   `sh install.sh --uninstall --codex --yes --bin-dir <sandbox bin>` (one per agent, in the installs' order; the
   shared links and jobs go with the second). The scene passes only when both exit codes are 0, every link the installs made is gone, no hook entry of the checkout is left in `hooks.json`, the launcher
   and the marked blocks and `@import` lines are gone, the memory stores (scene 7's shared store included) and the state home hash byte for byte as
   before, and the stubbed `launchctl` was called only with `bootout`. Then the normal teardown (`--keep` keeps the sandbox).

The consent hook (the Claude `settings.json` and the Codex `hooks.json` entries) and `wt` keep their grants and
`seen/` markers in the sandbox (they are normally under the user's real home, so the sandbox swaps in two small
launchers that set the same test override the selftests use). The
`origin` of the scratch project ends in `o/r.git`, so the hook reads the repo as `o/r`, as the stub PR url says.
`python3 tests/live/selftest_live.py --selftest` covers the scenes' offline parts (titles, plan, argument checks,
the status note, the state paths and the merge ask read from real transcript shapes, the launchers); the live scenes need your own `--watch` run.

#### Filming the dance

`tests/live/dance_film.ts` is a TourKit storyboard that films the dance with a chapter card per scene and a few
captions on what each scene demonstrates (the message crossing the bus, bus_nudge waking an idle agent on its first fixed line in a scene, the hook injecting the mail, the guard's
refusal, the merge ask, the live-context line). From a TourKit checkout with `say(..., { cols, last })` and `shows` (TourKit main since #1):

    node <TourKit>/run.ts tests/live/dance_film.ts --check   # dry run, free: every card and caption (it prints the copy), nothing live
    node <TourKit>/run.ts tests/live/dance_film.ts           # the live take (spends the capped OpenAI key)

The live take starts the dance itself (the same command as `make dance-watch`, at normal pace, with
your `leak-terms.txt` when it exists) and shows its `watch` window through a read-only nested
attach, so nothing in it needs a keypress. Needs `vhs` and `tmux`, the Keychain keys for both CLIs (over SSH unlock the
login keychain first: `security unlock-keychain`), and no `sn-watch` link left over. How it works:

- TourKit kills the server on its agents socket at start and at stop, so that socket is TourKit's own and never
  `sn-watch`: the dance's tmux server and its teardown are never touched.
- Cards are timed off `status.json` (`title` phase, a new id). The dance's runner is stopped (SIGSTOP) while a card or a
  caption is up: on a scene's title and result, where no model is working, and for the seconds each caption plays,
  mid-scene ones included. Only the runner stops: the two agents keep working, so the screen behind a mid-scene caption
  keeps moving. Its own timeouts keep counting while it is stopped, and its screen guard cannot scan then, so the film
  runs the same scan itself (`selftest_live.py --scan-watch`, with your `leak-terms.txt`) once a second while each
  caption plays and once more when it ends. A hit clears the panes, as the runner's guard does, and stops the film
  with an error that names the classes (never the text).
- The film runs the dance WITHOUT `--no-hold-final`: the dance holds its final table (window, sandbox and status file stay)
  while the film captions it, then the film ends it with SIGTERM, which in that hold is the runner's own clean quit and
  teardown (exit 0). A nonzero exit at the table is reported as failed scenes; an end anywhere else (the film was
  interrupted, or the run threw) is reported as aborted, and a dance that does not end within 180 s is killed.
- The runner is started in its own process group, so a terminal Ctrl-C or a closed terminal reaches only the film. The
  film then continues the runner, sends it SIGTERM once (its own teardown runs), waits for it, kills TourKit's own tmux
  servers and exits with 128 plus the signal number. While it is ending the dance no card or caption stops the runner again,
  and a second Ctrl-C kills the runner's group at once instead of waiting out the 180 s. An end before the final table is
  reported with its exit code or the signal that killed it, and the film checks that the `sn-watch` link and the sandbox
  are gone (or names what is still there). If the runner had to be killed, the film prints what may be left
  behind: the `sn-watch` link, the tmux server on it (`tmux -L sn-watch kill-server`) and the sandbox, which holds the
  Codex `auth.json` and must be removed by hand.
- Captions name their side (`claude`, `codex` or `status`). The film reads the divider column off the watch screen (the
  column that holds tmux's border on most rows), limits the search and the frame to that half, and takes the newest
  matching line, so a balloon never frames a row across both halves or old scrollback. A caption whose target is not on
  its side is a recorded failure; it never falls back to the status row (a `status` caption with no line targets the
  scene's own status row).
- Captions appear when their subject does. Each scene lists them in order (`says`): while the scene plays at speed the film
  polls the screen, and when the next one's target shows it ends the fast span, stops the runner, says it at 1x and goes
  on. One that never shows is a failure naming it (an `optional` one, such as the fix beat after a CHANGES verdict, is
  skipped). Every prompt typed into either agent has one saying why the dance asks it. Result captions (the final table,
  the status rows) stay at the result.
- The install, uninstall, replay and nightly panes do not end on a `sleep`: they wait for a release file the runner
  touches after a short hold, so a stopped runner keeps them on screen. The install and uninstall scripts also stop at
  each command line (`install_script(..., gated=True)`) until the runner opens that step's gate, so the film can caption
  a command on a screen that is not moving. Without the film the dance behaves as before, plus a second or two per step.
- Speed: a model scene's whole running phase plays at 6x with a badge, and drops to 1x only for a note caption (the
  typed yes). A model's turns last a few seconds, so a "model is busy" rule almost never fired; answers and results stay
  readable because each caption plays at 1x, with the runner stopped, when its target shows. The install and uninstall scripts play 3 s at 1x
  from the end of their note caption, then the rest, mostly nearly blank panes, at 8x. Cards carry one sentence each,
  so the whole line shows in the first beat.
- A take writes its work files to `tests/live/out/` (ignored by git); pass `--out DIR` to put them elsewhere.
- `python3 tests/test_dance_film.py` (in `make test`) keeps the storyboard's chapter titles equal to `dance.py`'s and runs
  `tests/dance_film_flow_test.ts` (node 23.6+; skipped with a printed line otherwise): the film's live logic against a
  scripted status file, with the runner held at the final table.

#### Dance stage: the prompts are typed from a card

`make dance-watch` is the strict automated test and stays off camera. For the film, a person types plain prompts into the two
agents, the way they work, inside the same sandbox:

    python3 tests/live/selftest_live.py --watch --scenario dance --stage [--pace X] [--leak-terms FILE]

(or `make dance-stage ARGS="..."`).

    python3 tests/live/selftest_live.py --watch --scenario dance --stage --autotype    # the runner types the card itself

`--stage` builds the same sandbox (temp HOME, CLAUDE_CONFIG_DIR, CODEX_HOME, TMUX_TMPDIR, config, bus, store) and starts with two plain shells,
named `claude` and `codex`, in the shared-memory scope folder the dance's memory scene uses (no agent, no first prompt, nothing of the
runner's ever on screen). The shells exist BEFORE the install: each agent's install runs in its own pane (each pane runs its own agent's install, then, still in that pane's shell, `cat`s `environment.md` and renders it for that agent only:
`environment_render.py apply --target claude|codex --yes`, the pair being the dance's both-target apply; both installs carry the same `--bin-dir`), as a script that replaces the pane's shell, with each
command's `$` line held on screen for 2.5 s (`STAGE_CMD_HOLD`, fixed, no `--pace`) before it runs. The runner then seeds and logs in, and
starts the real `bin/bus_nudge.py` for the two sessions (`--only claude --only codex`) and keeps the screen guard and the leak-terms
scan running. Without `--autotype` it types nothing into either pane at any point; with it, it types only the card's lines (below). It runs no scene check either way.

Each pane's shell then shows once what typing its name runs (the function's own argv, the sandbox folder written as `"$SB"` with `SB=...` shown first). The agents are started in the first scene (`claude` / `codex` typed into each shell; each is
a shell function that runs that same argv) and the scenes below are played. Nothing is restarted for you: an
agent that exits (`/exit`) returns its pane to the plain shell at once (the agent is a child of the pane's zsh; the half second is only for a script that ended), and a fresh session (the last scene needs one) is `codex` typed again. The last scene types `/exit` in each agent; the uninstall waits for both panes to show the shell prompt, then: bus_nudge stops, then each agent's uninstall runs in its own pane (held commands, as the install; the only
scene the stage checks, hashing the data just before), then the final table. The run ends when you press `q` in the status pane (or it
is signalled); the teardown is the dance's own on every path (bus_nudge stopped, the sandbox server killed, the `sn-watch` link removed,
the real-dirs check).

With `--autotype` the runner is the typist: it types every `[claude]` / `[codex]` line of the card into that session by itself, each
only when its pane is ready (the shell prompt for `claude` / `codex`, an agent's idle input box for anything else, STAGE_READY_LOOKS looks in a row
and STAGE_ANSWER_GRACE after the previous line), with bcast's own sender (`bcast.send`: the Codex-safe pause before Enter, the read-back of the
input box, one retried Enter; a line still in the box after that fails the run loudly). A scene ends by itself when its typed panes are idle
again (the memory scene also needs claude to have been woken by bus_nudge with codex's mail, nothing typed into it, and both agents idle with no mail coming; one in which claude is never woken within `STAGE_WAKE_START` fails loudly; a line for the other pane waits for the previous pane to be done); a title is held
`STAGE_TITLE_HOLD` seconds with no Enter, and a scene's result is not held. `q` still quits. Without `--autotype` it is as below.

Three terminal tabs of your own (the status header prints these too, and the runner prints them with the prompt card at start):

    tmux -L sn-watch attach -t claude      # type here
    tmux -L sn-watch attach -t codex       # and here
    tmux -L sn-watch attach                # control: Enter = next scene (the card), q = quit and clean up

The two session windows are fixed at the filmed size (`window-size manual`), so a smaller terminal sees a corner of the window and never shrinks
what is filmed (use a terminal of at least 90 columns by 47 rows to see all of it). Only the control tab needs the status pane to take keys
(a bare `attach` lands on it). If a tmux of your own is the parent of the tab, run these with `env -u TMUX`.

Scenes (cards): install (the dance's own, one per pane), `Two agents, one setup` (start both agents, ask both the boot question), `One memory, both agents` (claude writes `hello_world.py`, runs and commits it, and runs `/reflect`; codex runs `$refresh`, is asked in plain words to test the file, commit it and tell claude on the bus, and runs `$reflect`; bus_nudge then wakes claude for the message, and nothing is typed into claude for that: a person's typed words authorize codex, the bus mail alone is only information), `Leave both agents`, `Both agents remember` (both restarted, `Where were we?`), then the uninstall (`One command per agent takes it all back`: `/exit` in each, then one uninstall per pane). The poem is not in the stage; there is no guard scene (`make dance-watch` keeps both); the screen guard itself still watches every scene.
Each card shows when you press Enter at its title; type its prompts; press Enter again when it is done. A scene is never checked: the status
row says `DONE`, and the table has only the install, the uninstall and the isolation check.

A screen-guard hit (the same needles and leak terms as the dance) does NOT end the stage. The two agent halves of the window are blanked (the
status pane keeps the keys), the status line says `guard hit: retake this scene` with the classes (never the text), the run log
(`clean-panes.txt`, and stderr) says it too, and the halves come back once both sessions are clean again on screen and in scrollback
(clear them yourself with Ctrl+L and `/clear`, then type the scene again). The window of your own tabs is not guarded: a hit is blanked only in the film.
The pane's text and the hit's classes are kept in a private file (0600, dir 0700) at `~/.local/state/session-notes-dance/guard-hits/<run>-<n>.txt`, a sibling of the state home so the isolation check never scans it; the run log names it `~`-relative. The hit is also written to the status file (`guard_hits`, and `guard_scenes`: the scene ids), and the film reports a problem naming
each scene, so a take with a hit is known to need a retake or a cut (frames are never edited out). The runner's own re-check clears tmux
history first, so "clean again" does not depend on how a TUI cleared its screen. Pressing Enter to end while a hit is unresolved waits
(the status line says why) until both sessions are clean. A hit during the install or the uninstall has no session to clear: it is marked
and the status line says the take needs a restart. A hit on the status pane trips once and not again until that pane is clean. The stage
folder's own untracked files (`CLAUDE.md`, `.claude/`) are in its `.git/info/exclude`, so `/reflect` there never offers to commit them.

The prompt card lives in `tests/live/dance_stage_card.txt` (one block per scene, each labelled with the session it goes in, plain words;
edit the wording there). The runner and the film both print it at start, and `--autotype` parses it (`stage_card_lines`: a `Scene N, <card title>.` header, then `  [claude] text` / `  [codex] text` lines, a deeper-indented line continues the one above; no prompt text is in code).

The film: `tests/live/dance_stage_film.ts` (TourKit; same cards and install captions as the dance film, taken from `dance_film.ts`):

    node <TourKit>/run.ts tests/live/dance_stage_film.ts --check   # dry run, free: the prompt card and every card
    node <TourKit>/run.ts tests/live/dance_stage_film.ts           # the live take (spends the capped OpenAI key)

It starts the runner with `--stage --autotype`, plays its own title card, the install at speed with the install captions (one render caption per agent, above its line), then one chapter card
per scene (the uninstall's included, at speed with its captions) as the runner reaches each title (it is stopped while a card plays), the live window at 1x
with bubbles anchored to text the agents print (optional: one whose anchor never shows is just absent; a bubble is said only after its target's row has held still, else it is skipped and logged, and one on a wrapped prompt, such as the boot question, frames every row of it, from the first through the row holding its last word, with the typed line taken from the prompt card), the final table (no isolation card: the runner still checks it and fails the run), then its end card. It runs no screen scan of its own (the dance film's scan blanks every pane, the status pane
that takes your keys included): the runner's own guard is what watches. The shown `claude()` and `codex()` functions are checked offline against the real guard needles (`make stage-guard`, part of `make check`; it needs the real home and the leak-terms file, and prints a skip line without it). The Codex function starts the `~/.local/bin/codex` launcher when it resolves to the same binary as the one found on PATH, so the resolved release path (its platform triple can hold a private term) never shows. A film ends the runner with SIGTERM at the held table, which is its clean quit.

The live window is at 1x except for its still stretches, so a slow typist does not make the film drag. A stretch is still when the watch
screen has not changed for 1 s (a running turn's spinner, timer and token count, and the agents' animated welcome art drawn in block and braille glyphs, do not count as change). A still stretch is the AGENTS' time
when the runner's status file says `agents_busy` is true (an agent shows the "esc to interrupt" hint, or bus mail for either agent is not yet
handed over, so bus_nudge will wake it) or unknown: it plays at 6x with the TourKit badge. It is the VIEWER's time only when `agents_busy`
is false, which the runner writes only when BOTH agent screens show an input box in their last eight lines, no turn is running and nothing is
arriving: TourKit cuts it from the film, all but its last half second, with no badge. Two panes at rest (an input box, or the bare shell prompt with nothing running) with nothing arriving are also false, so a still shell is cut, not sped up; a blank, dead or booting screen, or a command still starting, is unknown, never
idle. The film also never cuts on an old word: each look carries `agents_busy_at`, and a reading older than 2.5 s, a paused runner, or a
status with no stamp counts as unknown. The runner reads the agents through the scene's title wait too (the viewer's first Enter), so a viewer
reading the prompt card is a cut. The waits for the next card use the same rule (cut when nobody works, sped up while an agent works or mail is in flight), never a blanket fast span. Typing and answers change the screen, so they are 1x again at once. Constants:
`STAGE_IDLE` in `tests/live/dance_film_flow.ts` (1 s still, 6x); the runner's look is `STAGE_BUSY_EVERY` in `dance.py` (1 s).
`python3 tests/test_dance_stage_film.py` (in `make test`) keeps it in step with the stage, and runs `tests/dance_stage_film_flow_test.ts` (node 23.6+).

#### Status file

The runner writes `status.json` in the sandbox root (the path is printed at start), rewritten
atomically at each transition, so a storyboard can time chapter cards off it:

    {"step": 3, "total": 16, "id": "bcast", "cli": "claude",
     "title": "Broadcast: one line reaches every pane",
     "claude": "working", "codex": "idle",
     "phase": "running", "result": "", "paused": false,
     "pass": 2, "fail": 0, "skip": 1, "t": 1795404391}

`phase` is `title` (the chapter title is up, before the step runs), `running`, `result` (the step
finished; `result` is PASS, FAIL or SKIP), `done` (the final table, in `table`, is up until `q`) or
`aborted` (screen guard, `q`, Ctrl-C or any other abort; `note` says why; once written the file is
final). A scenario can also set `note` on a running step: a line for the viewer, shown on the status
pane's last row (the dance writes `user types: yes` before it types the human's yes, and clears it after).
A stage also writes `cmd_hold`: `true` while a stage install or uninstall command is held on screen before it runs (`STAGE_CMD_HOLD`, 2.5 s), `false` after. The film plays a held command at 1x and starts no fast span in it, so the command is read before it runs. A stage also writes `agents_busy` while the viewer types a scene: `true` (an agent is mid-turn or has bus mail waiting), `false` (both agents
show an input box, nothing coming) or `null` (unknown: a blank, dead, booting or shell screen, an unreadable bus, or no scene open). `agents_busy_at` is the
time of the look that wrote it; the film reads both to cut the viewer's still time (see the stage film).
`id` is the feature id and `cli` is `claude`,
`codex` or `both`; `claude` and `codex` are `idle`, `working`, `pass`, `fail` or `skip`; `step` is 0
during setup and `total` counts every step including the last one (`realdirs`). Chapter titles
have no dashes, at most 8 words and no internal jargon; the `CHAPTERS` table of the running class is the
list: `tests/live/selftest_live.py` for the proof suite, `tests/live/dance.py` for the dance.
