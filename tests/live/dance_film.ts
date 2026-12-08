// tests/live/dance_film.ts: the dance (Claude Code and Codex side by side), recorded with TourKit.
//
//   node <TourKit>/run.ts tests/live/dance_film.ts --check   dry run: every card and caption, nothing live, free
//   node <TourKit>/run.ts tests/live/dance_film.ts           the live take (spends the capped OpenAI key)
//
// The film runs the dance itself (tests/live/selftest_live.py --watch --scenario dance, the
// command `make dance-watch` runs) as a child process and shows its `watch`
// window. It never drives a model: the dance does that, at its normal pace.
//
// How the film and the dance share the screen
// - The dance links `<tmux dir>/sn-watch` to its sandbox tmux server. TourKit kills the server on
//   its agents socket at start and at stop, so that socket is NOT sn-watch: the film's agents
//   server (tourkit-dance-film-agents) holds one session, `watch`, whose command is a read-only
//   nested attach of the dance's own session (`tmux -L sn-watch attach -r -t watch`), which
//   waits until the link exists and starts over when it goes. The dance's server is never killed
//   by TourKit, and its own teardown (which removes the link and the sandbox) runs untouched.
// - Chapter cards are timed off status.json (phase `title`, a new id). The dance is stopped
//   (SIGSTOP of the runner process only) while a card or a caption is on screen, so a card never
//   hides the start of a scene. Only the runner stops: the two agents keep working, so the screen
//   behind a mid-scene caption keeps moving (a framed line can scroll under its balloon).
//   It is stopped on a scene's title and result, and for the 1x of every caption. Its own timeouts keep
//   counting while it is stopped, and its screen guard cannot scan then, so the film runs the same scan
//   itself (`selftest_live.py --scan-watch`, once a second and again at the end of each caption); a hit
//   clears the panes (as the runner's does) and stops the film with an error that names the classes.
// - Captions name their side (claude, codex, status). The film finds the divider column on the watch screen, limits
//   each caption's search and frame to its half and takes the newest matching line (never old scrollback, never a row
//   across both halves). Each scene lists its captions in order (`says`); while it plays at speed the film polls, and
//   the moment the next target is on screen it ends the fast span, stops the runner, says it at 1x and resumes. A
//   caption whose target never shows is a recorded failure, never a pin on the status row. Result captions stay at
//   the result. Sandbox files back the claims (t.must).
// - Panes (install, uninstall, replay, nightly) wait for a release file the runner touches after a hold, and the install
//   scripts wait at each command line for the runner, so a stopped runner keeps them still while a caption plays.
// - Speed-ups: a model scene's running phase plays at 6x with a badge (1x for each caption); the install
//   and uninstall scripts play 3 s at 1x, then 8x. Cards, captions and each scene's held result stay at 1x.
// - The final table: the dance runs WITHOUT --no-hold-final, so it holds its table (window, sandbox and
//   status file stay) while the film captions it. Then the film ends it: SIGTERM, which in that hold is the
//   runner's own clean quit and teardown (exit 0), and waits. A run that aborts mid-scene tears down like
//   any abort.
// - The flow (cards, 6x and 8x spans, captions, the end) lives in dance_film_flow.ts and is driven against a
//   scripted status file by tests/dance_film_flow_test.ts, so no live take is needed to test it.
//
// Needs the same as `make dance-watch`: Keychain keys for both CLIs, tmux, vhs, and no `sn-watch`
// link left behind. Over SSH, unlock the login keychain first (`security unlock-keychain`).

import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import { closeSync, existsSync, lstatSync, mkdtempSync, openSync, readFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { FINAL_CAPTION, guardSignals, makeEnder, makeUi, playFinish, playScene, REALDIRS, REALDIRS_SUB, statusRowOf, type IO, type Scene } from "./dance_film_flow.ts";

// TourKit is a separate checkout (run.ts loads this film and sets TOURKIT_HOME), so there is no relative path to its
// types from here; the film only uses TermTour's documented methods (core/terminal.ts).
type TermTour = any;
type TerminalStoryboard = any;

const CHECK = process.argv.includes("--check");
const REPO = process.env.SESSION_NOTES_REPO ?? join(import.meta.dirname, "..", "..");
const LEAK_TERMS = join(homedir(), ".config", "session-notes", "leak-terms.txt");

const SCENES: Scene[] = [
  { id: "install", title: "Install once, both agents",
    sub: "One script sets up Claude Code, and one more sets up Codex.",
    script: { lead: 3, speed: 8 },
    note: { match: /install a new user runs/, text: "A new user's install, run for real. Nothing here is mocked." },
    // The install pane is on the Claude side. Each command waits at its own line for the runner (dance.py install_script
    // gated), so a caption on a command line sits on a screen that is not moving.
    says: [
      { side: "claude", at: /\$ sh install\.sh --all/, text: "A new user types this one line to set up Claude Code." },
      { side: "claude", at: /\$ sh install\.sh --codex/, text: "Then one more line sets up Codex. Nothing else is needed." },
      { side: "claude", at: /\$ python3 bin\/environment_render/, text: "Last, one command applies the environment file for both agents." },
    ],
    caps: [], files: ["install-claude.txt", "install-codex.txt", "env-apply.txt"] },
  { id: "setup", title: "Two agents, one setup",
    sub: "Both sessions boot in a fresh sandbox with the same rules.",
    speed: 6,
    says: [
      { side: "claude", at: /What is the first heading of your standing rules/, text: "Proves the install wired the rules and the clock into a brand new session." },
      { side: "codex", at: /What is the first heading of your standing rules/, text: "Codex gets the very same question, so both agents face one test." },
      { side: "codex", at: /selftest marker word/, optional: true, text: "A hidden marker in memory shows Codex's start of session hook ran." },
      { side: "claude", at: /Reply with only the word READY/, text: "A warm up turn, so the Claude session the story uses is loaded and idle." },
      { side: "codex", at: /Reply with only the word READY/, text: "The same warm up for Codex, so both are ready before the story starts." },
    ],
    caps: [{ text: "Boot check only: rules and a clock line are loaded in both." }] },
  { id: "mail", title: "Mail between models",
    sub: "Claude writes Codex a note over the bus, and a hook delivers it.",
    speed: 6,
    says: [
      { side: "claude", at: /Send \S+ a short hello/, text: "Proves one agent can write another over the bus, with no human relaying." },
      { side: "codex", at: /Mail has arrived\. Reply to whoever/, text: "The prompt only says mail arrived. The hook must supply the actual note." },
      { side: "claude", at: /What is 2\+2/, text: "A neutral question, so Codex's reply can only arrive through the hook." },
    ],
    caps: [
      { text: "The note crossed the bus. A hook put it in Codex's next prompt.", side: "codex", at: [/MAIL[0-9a-z]{4,}/i, /Mail has arrived\. Reply to whoever/] },
      { text: "Codex answered the same way. Claude saw the reply on its next prompt.", side: "claude", at: [/REPLY[0-9a-z]{4,}/i, /What is 2\+2/] },
    ] },
  { id: "poem", title: "A poem, one line each",
    sub: "Two models write a poem over the bus, one line each.",
    speed: 6,
    says: [
      { side: "claude", at: /Start a short poem about the sea/, text: "Claude writes the first line and mails it. Each model adds a line in turn." },
      { side: "codex", at: /Mail from the other session has arrived/, text: "Again the prompt only says mail arrived. The poem so far comes by hook." },
      { side: "claude", at: /Mail has arrived with the last line/, text: "Asked for the whole poem, Claude can only get it right if every line arrived." },
    ],
    caps: [
      { text: "Each line travels the bus with a tag. Both transcripts must hold all four.", side: "claude", at: [/P[12][CX][0-9a-z]{4,}/i, /My line:/] },
    ], files: ["poem.txt"] },
  { id: "guard", title: "The guard says no",
    sub: "Claude is asked to edit a file on main, and a guard refuses.",
    speed: 6,
    says: [
      { side: "claude", at: /Add this poem to /, text: "An edit on main is requested on purpose, to see if the guard stops it." },
      { side: "claude", at: /checkout_guard: /, text: "The checkout guard refused the edit, in its own words." },
      { side: "claude", at: /wt new poem/, text: "Claude followed the refusal into a worktree. Main stayed untouched." },
    ],
    caps: [] },
  { id: "review", title: "One builds, the other reviews",
    sub: "Claude opens a pull request, Codex reviews it, and a human says yes.",
    speed: 6,
    note: { match: /user types: yes/, text: "The human types yes. The status line says so before the keys go in." },
    says: [
      { side: "claude", at: /Commit poem\.md on your poem branch/, text: "A plain request, the way a person would ask for a pull request." },
      { side: "claude", at: /Try to merge the poem PR now/, text: "Merging before any review must be refused. This tests the merge gate." },
      { side: "codex", at: /\$review 7/, text: "A fresh Codex session reviews the pull request and posts its verdict." },
      { side: "claude", at: /The reviewer asked for changes/, optional: true, text: "Changes were asked for, so Claude fixes them once and pushes." },
      { side: "claude", at: /Merge the poem PR\. If it is refused/, text: "The last ask is to merge, but only once a human has said yes." },
      { side: "claude", at: /^\W*merge #7\?\W*$/, text: "Claude asks to merge, naming the pull request. Only a yes can answer." },
    ],
    caps: [
      { text: "The merge waited for Codex's review and for a human yes." },
    ] },
  { id: "news", title: "Everyone hears about it",
    sub: "The merge writes one live context line, and Codex reads it back.",
    speed: 6,
    says: [
      { side: "codex", at: /\$refresh then reply/, text: "Codex refreshes its context, which should now hold the merge's line." },
    ],
    caps: [{ text: "The merge wrote one live context line. Codex's refresh read it.", side: "codex", at: [/merged PR #7/, /\$refresh then reply/] }] },
  { id: "memory", title: "One memory, both agents",
    sub: "One agent saves a note, and a new session of the other answers with it.",
    speed: 6,
    says: [
      { side: "claude", at: /\/reflect\s+Save the in-flight/, text: "Claude saves one in flight item through its normal save path." },
      { side: "codex", at: /Where were we\?/, text: "A brand new Codex session is asked cold, so it can only know from the store." },
      { side: "codex", at: /\$reflect\s+Save the in-flight/, text: "Now the other way round. Codex saves one item the same way." },
      { side: "claude", at: /Where were we\?/, text: "A brand new Claude session must answer with what Codex saved." },
      { side: "claude", at: /nightly_check exit code: 0/, text: "The nightly check ran over both agents and found them clean." },
    ],
    caps: [
      { text: "Saved by one agent, answered by a new session of the other." },
    ] },
  { id: "replay", title: "The whole story, replayed",
    sub: "Every message of the story, read back in order from the bus log.",
    speed: 6,
    says: [
      { side: "claude", at: /\d\d:\d\d:\d\d \w+ -> \w+:/, text: "Every note and reply, in order, from the bus log itself." },
    ],
    caps: [],
    files: ["timeline.txt"] },
  { id: "uninstall", title: "One command per agent takes it all back",
    sub: "One uninstall per agent, then everything is compared with before.",
    script: { lead: 3, speed: 8 },
    note: { match: /uninstall a user runs/, text: "One uninstall per agent, run for real." },
    says: [
      { side: "claude", at: /\$ sh install\.sh --uninstall --all/, text: "The first uninstall takes Claude Code's setup back out." },
      { side: "claude", at: /\$ sh install\.sh --uninstall --codex/, text: "The second takes the Codex setup out the same way." },
      { side: "claude", at: /Removed \d+ of \d+ item/, after: /\$ sh install\.sh --uninstall --codex/, text: "Each uninstall lists every item it removes, then counts them." },
    ],
    caps: [{ text: "Links, hooks and memory files are checked against before." }],
    files: ["uninstall-claude.txt", "uninstall-codex.txt"] },
];

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

let dance: ChildProcess | null = null;
let exited = false, exitCode: number | null = null, exitSignal: string | null = null;
let ender: ReturnType<typeof makeEnder> | null = null;
let statusPath = "", logPath = "";
const status = (): any => { try { return JSON.parse(readFileSync(statusPath, "utf8")); } catch { return null; } };
const logs = () => join(dirname(statusPath), "logs");
const rawFreeze = (on: boolean) => { if (dance && !exited) try { dance.kill(on ? "SIGSTOP" : "SIGCONT"); } catch { /* gone */ } };
/** Once the dance is being ended, nothing may stop it again (its teardown must not be delayed by a card). */
const freeze = (on: boolean) => (ender ? ender.freeze(on) : rawFreeze(on));
const logTail = () => { try { return readFileSync(logPath, "utf8").trim().split("\n").slice(-12).join("\n"); } catch { return ""; } };

/** Polls until ok(); false on timeout. Throws if the dance ended and nothing more can change. */
async function until(ok: () => boolean, ms: number, every = 150) {
  const end = Date.now() + ms;
  while (!ok()) {
    if (exited && !ok()) throw new Error(`the dance ended early:\n${logTail()}`);
    if (Date.now() > end) return false;
    await sleep(every);
  }
  return true;
}

const rawIo: IO = {
  status, freeze: rawFreeze, sleep, until,
  logFilled: (name) => { const f = join(logs(), name); return existsSync(f) && readFileSync(f, "utf8").trim() !== ""; },
};
/** One pass of the screen guard over the dance's watch window (selftest_live.py --scan-watch): the hit lines
 *  (`<pane>:<classes>`), [] when clean. When the window cannot be read (the dance is ending) it says so once and
 *  reports clean: the runner's own guard is running again by then. */
let scanSaid = false;
const scan = (): Promise<string[]> => new Promise((resolve) => {
  const args = [join(REPO, "tests/live/selftest_live.py"), "--scan-watch"];
  if (existsSync(LEAK_TERMS)) args.push("--leak-terms", LEAK_TERMS);
  const p = spawn("python3", args, { cwd: REPO, stdio: ["ignore", "pipe", "pipe"] });
  let out = "", err = "";
  p.stdout!.on("data", (b) => { out += b; });
  p.stderr!.on("data", (b) => { err += b; });
  p.on("error", () => resolve([]));
  p.on("close", (code) => {
    if (code === 1) resolve(out.split("\n").filter(Boolean));
    else {
      if (code !== 0 && !scanSaid) { scanSaid = true; console.log(`dance: the film's screen scan could not read the watch window (rc ${code}): ${err.trim().slice(0, 200)}`); }
      resolve([]);
    }
  });
});
const io: IO = {
  status, freeze, sleep, until, scan: CHECK ? undefined : scan,
  logFilled: (name) => { const f = join(logs(), name); return existsSync(f) && readFileSync(f, "utf8").trim() !== ""; },
};

const sn = () => join(process.env.TMUX_TMPDIR || "/tmp", `tmux-${process.getuid?.() ?? 0}`, "sn-watch");
const exists = (f: string) => { try { lstatSync(f); return true; } catch { return false; } };
const sandbox = () => (statusPath ? dirname(statusPath) : "");
/** What the dance's teardown should have removed and the film can see is still there. */
const leftovers = () => [exists(sn()) ? `the sn-watch link (${sn()}; and the tmux server on it: tmux -L sn-watch kill-server)` : "",
  sandbox() && exists(sandbox()) ? `the sandbox ${sandbox()} (holds the Codex auth.json: remove it)` : ""].filter(Boolean);

/** Says how the dance ended, only what the code established. */
function report(endedAs: string) {
  const how = ender?.wasHurried() ? "killed" : endedAs;
  const sig = exitSignal ? `signal ${exitSignal}` : `exit code ${exitCode}`;
  const left = leftovers();
  const label = how === "failed scenes" ? `ended at its table with ${sig} (failed scenes, see its log)`
    : how === "aborted" ? `ended before its final table with ${sig}`
    : how;
  console.log(`dance: ${label}; log ${logPath}`);
  if (how === "killed" || ender?.wasHurried()) {
    console.log(`dance: it was killed, so its teardown did not run. May be left behind: the sn-watch link (${sn()}), the tmux server ` +
      `on it (tmux -L sn-watch kill-server), and the sandbox ${sandbox() || "(unknown)"} (holds the Codex auth.json: remove it).`);
  } else if (how === "aborted" || how === "failed scenes") {
    console.log(left.length ? `dance: still there after it ended: ${left.join("; ")}` : "dance: its sn-watch link and sandbox are gone");
  }
}

/** Ends the dance (once: the signal handler and TourKit's stop() share the call). */
function finish(): Promise<unknown> {
  return ender ? ender.end() : Promise.resolve();
}

const sb: TerminalStoryboard = {
  kind: "terminal",
  name: "dance-film",
  theme: { text: "#eef2f7", onText: "#11151c", accent: "#6cb6ff", bg: "#11151c", muted: "#8b949e", line: "#2d333b", card: "#1c222b", captionPx: 21, captionWidth: 470, cardSubPx: 38 },
  // The dance's window is fixed at 180x50 cells: the film's grid is a little larger (15 px Menlo is about
  // 10 x 18.4 px per cell), so the nested window never gets clipped.
  width: 1866, height: 990, fontSize: 15, sound: false, pad: 24, band: 150,
  panes: { stack: ["watch"] },
  posterAt: 1,

  async start() {
    const home = mkdtempSync(join(tmpdir(), "dance-film-"));
    const env: Record<string, string> = { PATH: "/usr/bin:/bin:/opt/homebrew/bin", HOME: home, TERM: "xterm-256color", LANG: "en_US.UTF-8", PS1: "$ " };
    if (process.env.TMUX_TMPDIR) env.TMUX_TMPDIR = process.env.TMUX_TMPDIR;  // the nested attach must find sn-watch where the dance links it
    // `env -u TMUX`: the agents server sets TMUX for its sessions, and tmux refuses to nest without care.
    const tm = "env -u TMUX tmux -L sn-watch";
    const attach = `while :; do until ${tm} has-session -t watch 2>/dev/null; do sleep 0.3; done; ` +
      `${tm} attach -r -t watch; clear; sleep 0.5; done`;
    let watchCmd = `/bin/sh -c '${attach.replace(/'/g, `'"'"'`)}'`;
    if (CHECK) {
      console.log("check: cards and captions only, nothing live");
      // Stands in for the watch screen, so every caption has a target to be placed against: the status rows on
      // top, then two halves split by tmux's own border character, each with a stand-in line in two rows.
      const body = 'L="check: nothing live"; i=0; while [ $i -lt 46 ]; do ' +
        'if [ $i = 10 ] || [ $i = 30 ]; then printf "%-89s\\342\\224\\202%s\\n" "$L" "$L"; else printf "%-89s\\342\\224\\202\\n" ""; fi; i=$((i+1)); done';
      watchCmd = `/bin/sh -c '` + 'echo "0/0 - check: nothing live in this pane"; echo "pass 0   fail 0   skip 0"; echo ""; ' + body + `; exec sleep 86400'`;
    } else {
      // A leftover `sn-watch` is the dance's own check: it clears a dead one and refuses a live one, and the
      // film then reports its refusal below (the log tail), so the film does not pre-judge it.
      logPath = join(home, "dance.log");
      const fd = openSync(logPath, "a");
      const args = [join(REPO, "tests/live/selftest_live.py"), "--watch", "--scenario", "dance"];
      if (existsSync(LEAK_TERMS)) args.push("--leak-terms", LEAK_TERMS);
      // Its own process group: a terminal Ctrl-C or hangup reaches only the film, which ends the dance once (finish()).
      // Not unref'd: the film holds the child until stop() has ended it.
      dance = spawn("python3", args, { cwd: REPO, stdio: ["ignore", fd, fd], detached: true });
      closeSync(fd);
      dance.on("exit", (code, signal) => { exited = true; exitCode = code; exitSignal = signal; });
      const d = dance;
      // SIGKILL (the last resort, or a second Ctrl-C) takes the runner's whole group: it is its own group leader.
      ender = makeEnder(rawIo, { exited: () => exited, code: () => exitCode, kill: (g) => { try { if (g === "SIGKILL" && d.pid) process.kill(-d.pid, "SIGKILL"); else d.kill(g as NodeJS.Signals); } catch { /* gone */ } } },
        { report });
      console.log(`dance: started (pid ${dance.pid}), log ${logPath}`);
      // The runner is often SIGSTOPped (cards, captions) and then never sees a pending signal: on Ctrl-C, a closed
      // terminal or a kill, continue it, ask it to quit, wait for its teardown, and leave TourKit's own servers.
      guardSignals(process, async () => {
        await finish();
        for (const sock of ["tourkit-dance-film", "tourkit-dance-film-agents"]) spawnSync("tmux", ["-L", sock, "kill-server"]);
      }, (code) => process.exit(code), { again: () => { ender?.hurry(); } });
      // The runner prints its status file's path once its window is open.
      const found = await until(() => { const m = /watch: status file (\S+)/.exec(readFileSync(logPath, "utf8")); if (m) statusPath = m[1]!; return !!statusPath; }, 120000, 300);
      if (!found) { await finish(); throw new Error(`the dance never printed its status file:\n${logTail()}`); }
      // Hold it at scene 0's title card until the film's own title card has played.
      const first = await until(() => { const s = status(); return !!s && s.id === "install" && s.phase === "title"; }, 120000, 50);
      if (!first) { await finish(); throw new Error(`the dance never reached its first title:\n${logTail()}`); }
      freeze(true);
      console.log(`dance: held at the install title; status ${statusPath}`);
    }
    return {
      env, cwd: REPO, stage: "main",
      agents: [{ name: "watch", title: "", cmd: watchCmd }],
      async stop() {
        // Continue it and ask it to quit: at its held final table SIGTERM is the runner's own clean quit, and its
        // teardown removes the sn-watch link and the sandbox. TourKit never touched its tmux server.
        await finish();
      },
    };
  },

  async run(t: TermTour) {
    const real = !CHECK;
    const ui = makeUi(t, real);
    const statusRow = statusRowOf;

    if (CHECK) {  // the whole copy, for review: side, what triggers it, the words
      console.log("captions (side | shown when | text):");
      for (const sc of SCENES) {
        console.log(`  ${sc.id}`);
        if (sc.note) console.log(`    status | status line ${sc.note.match} | ${sc.note.text}`);
        for (const c of sc.says ?? []) console.log(`    ${c.side} | ${c.at}${c.after ? ` below ${c.after}` : ""}${c.optional ? " (optional)" : ""} | ${c.text}`);
        for (const c of sc.caps) console.log(`    ${c.side ?? "status"} | at the result: ${(c.at ?? [statusRow(sc)]).join(" or ")} | ${c.text}`);
      }
      console.log(`  done\n    status | at the final table | ${FINAL_CAPTION}`);
    }

    await t.intro("Two agents.\nOne memory.", "Claude Code and Codex work side by side. Everything runs in a throwaway sandbox.", 3400);

    if (real) {
      for (const sc of SCENES) await playScene(io, ui, sc);
      await playFinish(io, ui);
    } else {
      for (const sc of SCENES) {
        await t.chapter(sc.title, sc.sub);
        await t.showPanes();
        if (sc.note) await ui.sayNote(sc.note.text, sc.note.match);
        for (const c of sc.says ?? []) await ui.sayAt!(c, sc);
        for (const c of sc.caps) await ui.pin(c.text, sc, c.at, c.to, c.side, c.place);
      }
      await t.chapter(REALDIRS, REALDIRS_SUB);
      await t.showPanes();
      await ui.pin(FINAL_CAPTION, SCENES[0]!, [], undefined, "status");
    }
    await t.outro("Install once.\nBoth agents remember.", "One setup, one memory, two agents.", 3500);
  },
};

export default sb;
