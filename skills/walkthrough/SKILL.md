---
name: walkthrough
description: "Walk the user through a list of items one by one as a single numbered checklist, re-rendered in full on every state change with ~~strikethrough~~ on closed items. Use when the user says '/walkthrough <source>', 'let's go through <X> one by one', 'walk me through the items in <X>', or opens a working session on a report, ledger, list or file and wants to tick items off together. Args = the source to walk (a file path, a report or brief, a ledger, a reminders list, a pasted list, this PR's findings, etc.)."
---

# /walkthrough: interactive numbered checklist over any list

Turn any list of items into ONE numbered spine the user drives by number, ticking items off with
strikethrough as you go. The source can be anything that holds a list.

## Conventions

`$SESSION_NOTES` is the session-notes checkout (`install.sh` sets it in settings.json's `env`).
Helpers are `python3 $SESSION_NOTES/bin/<script>.py`. If the variable is unset, find the checkout
(the directory holding `bin/notes_config.py`) and say so once.

This skill is source-AGNOSTIC: it never hardcodes a user's sources, ledgers or scripts. If
`skills.local_dir` (from `python3 $SESSION_NOTES/bin/notes_config.py`) is non-empty and
`<skills.local_dir>/walkthrough.md` exists, read it after this file's conventions: it is the user's
own addendum (named sources, ledgers, private rules), and it wins on conflict. Never hardcode a
user's source here; a new named source goes in the addendum.

**Say what was read.** Above the first rendered checklist, one line: `addendum: <path>` (or
`addendum: none`, or `addendum: <path> (missing)` when `skills.local_dir` is set but the file is
absent), so a skipped read is never silent.

## Step 1: Resolve and load the source

The argument names WHAT to walk. Resolve it before rendering; don't walk a stale or guessed list:

- **A file** ("the items in `docs/foo.html`", a path): read it.
- **A report or brief the user names** (a generated document, an email already in context, a file
  under a reports folder): read the generated document; do NOT re-rank, the report did the
  ranking. State its age in the first render ("generated 3h ago"); it calibrates how much Step 1b
  staleness to expect.
- **Open work, "what's on my plate"**: the project's own status command or ledger, if the repo or
  the addendum names one.
- **Reminders**: the reminders file or command the project uses, if one exists.
- **A pasted list, PR findings, a review's findings, a thread**: use what is in the conversation.

If the source is ambiguous (which file? which ledger?), ask ONE clarifying question, then load. If
a named source does not exist, say so plainly and ask; never silently walk a different one.

## Step 1b: Check each row against its real home BEFORE presenting it as open

**A generated report is a frozen snapshot of the moment it ran; by the time it is walked, some rows
are already done.** This is not occasional: in practice a quarter to a half of a day-old report's
rows can already be fixed, shipped or by design. So before the first render, resolve each row's
CURRENT state from the authority that owns it, not from the report's prose:

- a ledger id (task, issue, ticket) -> its header or state (closed means done; the LAST annotation
  is the only one describing now)
- "send the draft" -> is that draft still a draft, and does the thread carry a newer outbound
  message
- "chase X if no reply" -> the live thread's last message direction
- a PR -> `gh pr view --json state`, not the report's claim
- a canary or job row -> the job's own log or state file
- a "stage / post / publish X" row -> **the platform's own record that the thing went out** (the
  published list, the send log), never the reminder line and never the artifact file's existence.
  A file existing and a reminder lacking a done mark both confirm nothing about whether it shipped.

This is cheap (one lookup per row, often batchable) and it is the difference between a walkthrough
and a re-litigation. **Mark the stale ones struck through with their real outcome in the FIRST
render** rather than asking the user about work they already did: asking them to confirm a thing
they finished is the specific failure this step exists to prevent.

Honest limit: verify rows you can resolve cheaply and locally. If a row's state needs an expensive
or interactive check, present it plainly as unverified rather than guessing. Never dress an
unchecked row as a checked one.

**A generated report's ANALYSIS prose is a row too, and it can be wrong at GENERATION time, not
just stale.** The checks above ask "has this been done since the report ran"; they do not ask "was
this true when it ran". A report whose recommendations are model-composed states its
*characterization* of the data with the same confidence as the data, and that characterization has
no authority behind it. When a recommendation explains a number ("expected ramp", "benign
direction"), spot-check the explanation against the underlying source, not just the number it
quotes. A report's numbers can all be right and its reading of one of them wrong; that reading is
sometimes the walkthrough's whole yield.

**This applies to evidence pulled in MID-walk too, not just the source's own rows.** The check is
easy to read as a one-time pre-render pass, and that reading is how it fails. **Anything you cite
as the reason to close a row is itself a row** and gets the same lookup. Reminder lines are the
sharpest case: a reminder is a POINTER and no doing-path rewrites its prose, so any state it
restates is stale by construction. Resolve the id it points at, never the sentence around it.
Finding a stale one is not a detour: correcting it is usually the walkthrough's real yield.

## Step 2: Render the checklist

**One list, numbered continuously (1..N)**, grouped under the source's own section headers. Numbers
do NOT restart per group; they are how the user addresses items ("do #4", "skip 6 and 7").

- **One line per item, pointer-dense**: the identifier (ticket, PR, filename) plus a half-line of
  why it matters. **Never restate the full body**; it already lives in the source.
- **Mark blocked items** with what they are blocked ON (`⏳ waiting on the vendor's reply`) so the
  list doubles as the ask.
- **Preserve the source's order**: stay isomorphic to it; don't re-sort.
- **A source with its OWN numbering or sections keeps its numbers**: mirror the document's section
  numbers (its §1..§7, its S1/G1 labels) instead of inventing a regrouped 1..N, so user and list
  stay in sync with the artifact both are reading. Continuous 1..N is for UNNUMBERED sources.
- **A nested source walks nested.** When the source has sections that each hold items, the outer
  list is the sections; entering a section walks ITS items as an inner list (`3.1, 3.2 ...`), then
  strike the section through on the outer list and move on. A one-line section closes in one step.
- No preamble above the list: the list IS the answer (except the `addendum:` line from Conventions).
- **A row whose action is MANUAL and in-app renders its links inline; never offer to produce
  them.** Follow-backs, likes or replies on a social site, an external form: build the URLs from
  the handles and hand them over in the same message the row comes up, each with a half-line on who
  they are and anything that makes one a dead end. No menu, no "want me to?". Do NOT fetch a page
  to "verify" a constructed link when the site returns 200 for every handle (the check is zero
  evidence); say the links are constructed, not confirmed.
- **Walking a MAILBOX: every email row carries an archive offer when it closes.** Tag the closed
  row `⏳ archive the email?` and batch the offers into the closing question; never archive unasked.
  A starred email is not a reason to skip the offer, and do not guess why it is starred. Verify
  each archive by re-reading the thread's labels (the inbox label gone), and say "kept" for a row
  the user declines. **A row handed to a child session (⏭️) is closed too, so it still gets the
  offer**: ask in the same message as the handoff, or tell the child to make the offer. A thread
  the user re-marks unread later is their deliberate re-surface: never undo it. (Marking read what
  the walk read aloud is a user choice: put it in the addendum if you want it.)
- **A READ that the walker can do is the walker's job, never a question to the user.** Never write
  a line that assigns the user a check the walk can do ("check for responses", "remember to
  look"); say the walk does it. When the lookup needs a browser, a profile or a long read, hand it
  to a child session (or fork) in the same message the row comes up, and ask the user only for what
  the tool cannot show.

## Step 3: Drive it, re-rendering in full on every change

**Start with #1 immediately**: after rendering the list, begin working item #1 in the same
message. Never ask "where do you want to start?" or offer a choice of entry points. Proceed
#1, #2, ... in order by default; the user redirects by number ("do #4", "skip 6") whenever they
want a different order. Honor an explicit pin at #1 if the user gives one.

Work the items in that order unless redirected. **On ANY state change** (an item closed, a new item
spawned, a decision taken) **re-render the WHOLE list**. Do not print a delta or say "same as
above."

- **Exception: a long run of the SAME yes/no decision** (say dozens of follow-backs): render once, then
  one bare line per row ending "Yes or no?", full re-render only at the end.
- **Closed items stay in the list, struck through** with a short outcome tag:
  `~~4. Item~~ ✅ closed: <one-clause why>`. Never delete a finished row; the strikethrough IS the
  progress bar.
- **ONE ITEM PER LINE, ALWAYS, closed items included.** Never collapse several closed items onto
  one line (`~~3~~ ✅ ~~4~~ ✅ ~~5~~ ✅ ...`) to save space; every item keeps its own full line with
  its own number, title and outcome tag on every re-render, no matter how many are done.
  Compressing the done rows breaks the progress-bar read and the by-number addressing.
- Use `~~...~~` for done or dropped (tag which: ✅ closed / ⏭️ skipped / ❌ dropped), leave open
  rows plain.
- **An item surfaced MID-walk gets its OWN numbered row, never a rider on an existing row.**
  Folding a new actionable item into another row's line ("plus: <new thing>") hides it from
  by-number addressing and from the progress-bar read. Put it under "Spawned this session" (or the
  section it belongs to), numbered, with its source noted if it came from a sibling session or a
  log rather than the walked source.
- **Add a "Spawned this session" group** for work the walkthrough itself created (a filed ticket,
  an opened PR awaiting review, a new task) with a ⏳ status: the walkthrough is the session's whole
  surface, not just the source's contents.
- **An INCIDENTAL finding is filed silently and named ONCE in the closing render, never announced
  mid-walk.** The bullets above govern items that are IN SCOPE of the walk. This one governs an
  anomaly that turned up in tool output (a status command, a grep, a report body, a PR list each
  return a whole population, not the one row you asked about), that no row asked about, and whose
  resolution would not change any row's answer. File it when you see it in the ledger the repo or
  the addendum names (never skip the filing to stay quiet; with no named ledger, create none and
  never open an issue unasked: only name it in the closing line), then say nothing until the final all-strikethrough render, and close with one line
  naming what was filed, by id, stated plainly as YOUR findings rather than the user's requests.
  Keep them OUT of the numbered rows and out of "Spawned this session": a numbered row is
  addressable by number, which is exactly how a list of your findings becomes the user's to-do
  list. **Two carve-outs stay inline:** a finding that INVALIDATES the row being walked (that row's
  answer is wrong until it is resolved, so it was never incidental), and anything time-critical (a
  live break, money moving, a compliance clock).
- **Before a contestable recommendation reaches the user, get an adversarial second pass.** What
  triggers it is the OUTPUT, not the row's category: you are about to recommend something the user
  could contest that has a write-side effect (file, close, revert, build, deploy, send). Confirming
  a state and correcting a stale row against its ledger never trigger it. A second-model pass
  front-loads the argument you would otherwise have over several turns, so the user sees a
  reconciled position rather than an opening bid.
  - **Transport:** spawn a sub-agent with the reviewer model from `[models]` (print it with
    `python3 $SESSION_NOTES/bin/notes_config.py --model reviewer_large`, or the line the repo's
    review tooling prints; never a model of your own choosing). If it is unavailable or the plan's usage is used up,
    use whatever fallback the addendum names; if none is reachable, do NOT stall: present the
    recommendation marked **unreviewed**, and say so in that row.
  - **Ask it to REFUTE the position, not to grade it.** One pass per position; a second only on
    genuinely new evidence, never to re-litigate a verdict you dislike. Batch adjacent rows that
    share evidence into one pass.
  - **You choose the bundle for a blind reviewer whose job is judging you.** That is the structural
    weakness of the whole mechanism and nothing but discipline guards it: include the primary
    material, especially the part that cuts against your position, and stamp the bundle's context
    tier (FULL / TRIMMED) so its verdict is never read as resting on more evidence than it had.
  - **What comes back is not a verdict to relay.** Grep-verify every finding it quotes, and before
    accepting a causal claim from either side, reproduce or MEASURE the mechanism. Then render
    three things: what the reviewer moved, what you refuted and the check that refuted it, and the
    question only the user can answer, if there is one.
- **Never close a row as "info only" (or "no action", "FYI") on your own judgment.** Present the
  row with what it says and your recommendation, then ASK; it closes on the user's word. If they
  want to revisit it later, it becomes a reminder or a ticket before the row closes. Carve-out: a
  row Step 1b VERIFIED done against its own authority (a merged PR, a sent draft) is struck in the
  first render with that outcome; that is a checked state, not an info-only judgment.
- **Close each message with the single open question** if one is pending, not a menu.

### Handing a row off to its OWN worker session

When a row is really "this wants its own fresh session" (a build, generation or exploration the
user will drive in a separate pane, not something you finish inline), OFFER the handoff rather than
hand-running the plumbing. The user's short "yes / go / spawn it" is the tap; you then compose the
handoff and run `python3 $SESSION_NOTES/bin/handoff_session.py` (read its `--help`). Mark the row
`⏭️ handed to <name> session`. The same helper works outside a walkthrough on the same
conversational trigger ("spin up a session for X"). Do NOT pass `--bypass` unless the user asks.

**Stacked child PRs** (a fix plus its review-nit follow-up) do NOT retarget by themselves when the
base PR merges, because merging may keep the base branch: check the follow-up's base, retarget it
with `gh pr edit <N> --base <default branch>` if needed, and confirm the diff is only its own
lines before merging. A SQUASH merge of the base leaves the follow-up CONFLICTING, since its branch
still carries the base's original commits: rebase it onto the default branch so only its own commit
remains, push with lease, then merge. Then update any live checkout the code actually runs from, or
the merge ships nothing.

**A child that opened a PR is "done" only when that PR has MERGED**, not when it is "open with
auto-merge". Before closing a child session, check its PR state with `gh pr view`; never kill a
session whose PR is open or whose branch is dirty or unpushed. A merge conflict or red check on an
unmerged PR is invisible once its owner is gone. On a refusal, report it to the user; closing over
an open PR needs the user's explicit say-so.

**Before offering a handoff for a ledger row, check for a live session already holding it**:
`python3 $SESSION_NOTES/bin/session_peers.py`, then peek a likely match
(`session_peers.py --peek <name>`). A ledger lags a live builder: its decisions land in the ledger
body only when it ships a piece, so a duplicate spawn may reuse the builder's worktree name or redo
its work. A live session holding the row means the row is in flight: report it, don't spawn.

**Once a row is handed off, its stage is whatever the child's pane says NOW, never what you last
knew.** The user drives the child directly, so it moves without you. Before ANY sentence naming a
handed-off row's state ("waiting on your answer", "next is X"), peek the child and read its
live record.

**OFFER IT BY DEFAULT: THE TEST IS DECISION vs WORK, AND YOU ARE BIASED THE WRONG WAY.** The
under-offer is the default failure, not the over-offer. Ask one question of every row before you
start working it: **can this CLOSE in this pane, or does it need WORK?**

- **A DECISION closes here.** The user picks (a)/(b)/(c), confirms a fact, rules on a shape, says
  send/hold/strip. Answer it, record it, strike the row. Do NOT offer a session for these; a
  handoff for a one-word ruling is its own kind of noise.
- **A ruling closes only the decision half of a row.** If the row's needs also name a reply owed to
  a counterparty ("your ruling, then a reply to the vendor"), the ruling alone does NOT strike it.
  Draft the reply in the same pane, or keep the row open with the reply as its remaining need.
- **A decision that needs a SURFACE to decide on is WORK, not a one-word ruling.** If the user has
  to open an artifact, page through a document, or weigh several calls against a plan before they
  can answer, offer the session in the same message. Only a decision answerable from the row
  itself, in one word, stays in this pane.
- **WORK gets the offer, in the same message the row comes up**: a build, a sweep across files, a
  copy draft to workshop, an option set to assemble, research, anything with a PR at the end or
  more than a couple of turns. Say what the session would own and offer it in one line. Do not
  silently start doing it inline and do not wait to be asked.
- **A row can be BOTH, and the decision comes first.** Get the ruling in this pane, then offer a
  session to execute it.

Two things that are NOT reasons to keep work in this pane: that you already have the context (a
spec carries it, and the walk's job is to keep moving), and that it looks small (a "small" code
change still wants a worktree, a review and a PR).

**THE SPAWNED SESSION IS AN ORCHESTRATOR, NOT A BUILDER.** Three layers; collapsing them is the
failure this rule exists to prevent (a prompt that says only "cut a worktree, work there, open a
PR" gets a big model writing code by hand):

1. **The session** reads the spec, checks the premise against source, cuts the worktree, decides
   the shape and judges what comes back. It inherits the interactive default; `handoff_session.py`
   passes no `--model` unless you give one.
2. **The BUILD is delegated to a cheaper sub-agent** by that session, with the builder model from
   `python3 $SESSION_NOTES/bin/notes_config.py --model builder`.
3. **The REVIEW goes to a fresh-context reviewer** per the repo's review contract (see the review
   skill and `rules/review-contract.md`).

So the handoff PROMPT must say so, and let the session use its judgment on genuinely small edits
rather than delegating a one-liner. It must also carry:

- the fix-your-own-nits sentence: small non-blocking review findings on the child's own change get
  a follow-up PR in that session, not a ledger annotation, and a round that finds defects in the
  previous round's fix stops there;
- the tests-are-read-only sentence, which the session passes on verbatim in its builder
  sub-agent's prompt: "Existing tests, fixtures, canaries and guard files (e.g. leak-term lists)
  are read-only for the builder. If one blocks you, report it to the orchestrator; never change it
  to get green." The orchestrator, not the builder, decides whether a test or fixture change is
  legitimate (a deliberate format change, a verified fix that invalidates a recorded answer) and,
  if so, hands it back as an explicit instruction that the review sees.

**Pick the mode by who asked.** The user's "yes / go / spawn it" IS the authorization, so a handoff
the user asked for should arrive READY TO WORK, not idle:

- **AUTO-START (default when the user asked for the handoff)**:
  `--name test-guard --display "<ticket>: <short title>" --prompt "<initial prompt>"` (or
  `--prompt-file`). The name says what the session does, never a ticket or date code; the ticket id
  goes in `--display`. The prompt rides the spawned process's argv, so the session starts
  immediately. `--display` is a display-only label; messaging addresses the session by `--name`,
  so keep `--name` short and meaningful. Keep `--cwd` at the project root and put "cut a worktree"
  IN the prompt. End the prompt on an IMPERATIVE, and include: *if the spec is ambiguous or its
  premise looks wrong, stop and ask.* For a long spec, write it to a file and have the prompt say to
  read that file.
- **STAGED (`--spec` / `--spec-file`)**: for a handoff you are PROPOSING that the user has not
  asked for. Parks the spec on the bus and stops; the pane sits idle until its recipient types
  something, and that typed prompt is the authorization (see `handoff_session.py --help`).

The two modes are mutually exclusive (passing both is refused). **Neither mode ever types into a
pane**: no `send-keys`, ever. The invariant is attribution: never inject text indistinguishable
from the user typing. Supplying the initial argv to a session this command just created does not
touch that; typing into a PRE-EXISTING session remains forbidden.

## Notes

- This governs the INTERACTIVE terminal walkthrough, not any generated HTML or email.
- Keep going until every row is struck through (or the user stops); the final render is an
  all-strikethrough list = done.
- If the source was a generated report and the addendum names a "walked" stamp, apply it on the
  final all-strikethrough render.
