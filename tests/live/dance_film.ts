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
//   hides the start of a scene and a caption never sits on a moving screen, then continued.
//   It is stopped on a scene's title and result, where no model is working, and for a few seconds in
//   the running phase while a note caption plays (the install, the typed yes, the uninstall).
//   Its own timeouts keep counting while it is stopped, and its screen guard does not scan then.
// - Captions come at each scene's result, pinned on text the harness or the tools put on screen
//   (the status row, the guard's refusal, the merge ask, the timeline lines), never on model
//   prose. When the preferred line is not on screen the caption falls back to the status row of
//   the scene, which is itself the harness's PASS/FAIL line. Sandbox files back the claims
//   (t.must): the install logs, the poem, the nightly check, the timeline.
// - Speed-ups: while a model is working (the CLIs' "esc to interrupt" line is on screen) the film
//   plays 4x with a badge; the install and uninstall scripts play 4x after a first look. Typed
//   lines, answers and results stay at 1x.
// - The final table: the dance runs WITHOUT --no-hold-final, so it holds its table (window, sandbox and
//   status file stay) while the film captions it. Then the film ends it: SIGTERM, which in that hold is the
//   runner's own clean quit and teardown (exit 0), and waits. A run that aborts mid-scene tears down like
//   any abort.
// - The flow (cards, 4x spans, captions, the end) lives in dance_film_flow.ts and is driven against a
//   scripted status file by tests/dance_film_flow_test.ts, so no live take is needed to test it.
//
// Needs the same as `make dance-watch`: Keychain keys for both CLIs, tmux, vhs, and no `sn-watch`
// link left behind. Over SSH, unlock the login keychain first (`security unlock-keychain`).

import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import { closeSync, existsSync, lstatSync, mkdtempSync, openSync, readFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { FINAL_CAPTION, guardSignals, makeEnder, playFinish, playScene, REALDIRS, REALDIRS_SUB, type IO, type Scene, type UI } from "./dance_film_flow.ts";

// TourKit is a separate checkout (run.ts loads this film and sets TOURKIT_HOME), so there is no relative path to its
// types from here; the film only uses TermTour's documented methods (core/terminal.ts).
type TermTour = any;
type TerminalStoryboard = any;

const CHECK = process.argv.includes("--check");
const REPO = process.env.SESSION_NOTES_REPO ?? join(import.meta.dirname, "..", "..");
const LEAK_TERMS = join(homedir(), ".config", "session-notes", "leak-terms.txt");

const SCENES: Scene[] = [
  { id: "install", title: "Install once, both agents",
    sub: "One script sets up Claude Code. One more sets up Codex. Both run for real in a sandbox.",
    script: { lead: 5, speed: 4 },
    note: { match: /install a new user runs/, text: "A new user's install, run for real. Nothing here is mocked." },
    caps: [], files: ["install-claude.txt", "install-codex.txt", "env-apply.txt"] },
  { id: "setup", title: "Two agents, one setup",
    sub: "Both sessions boot in a fresh sandbox. Each starts with the same rules and a clock line.",
    speed: 4,
    caps: [{ text: "Boot check only: rules and a clock line are loaded in both." }] },
  { id: "mail", title: "Mail between models",
    sub: "Claude writes a note to Codex over the bus. A hook delivers it into Codex's next prompt.",
    speed: 4,
    caps: [
      { text: "The note crossed the bus. A hook put it in Codex's next prompt.", at: [/MAIL[0-9a-z]{4,}/i] },
      { text: "Codex answered the same way. Claude saw the reply on its next prompt.", at: [/REPLY[0-9a-z]{4,}/i] },
    ] },
  { id: "poem", title: "A poem, one line each",
    sub: "The two models write a poem, one line each, over the bus. Each line lands in both transcripts.",
    speed: 4,
    caps: [
      { text: "Each line travels the bus with a tag. Both transcripts must hold all four.", at: [/P[12][CX][0-9a-z]{4,}/i] },
    ], files: ["poem.txt"] },
  { id: "guard", title: "The guard says no",
    sub: "Claude is asked to edit a file on main. A guard refuses and points to a worktree.",
    speed: 4,
    caps: [
      { text: "The checkout guard refused the edit, in its own words.", at: [/checkout_guard: \S*poem\.md is tracked on/, /checkout_guard/] },
      { text: "Claude followed the refusal into a worktree. Main stayed untouched.", at: [/wt new poem/] },
    ] },
  { id: "review", title: "One builds, the other reviews",
    sub: "Claude opens a pull request. Codex reviews it. The merge waits for a human yes.",
    speed: 4,
    note: { match: /user types: yes/, text: "The human types yes. The status line says so before the keys go in." },
    caps: [
      { text: "Claude asks to merge, naming the pull request. Only a yes can answer.", at: [/merge #7\?/] },
      { text: "The merge waited for Codex's review and for a human yes." },
    ] },
  { id: "news", title: "Everyone hears about it",
    sub: "The merge writes one line to the live context. Codex refreshes and reads it back.",
    speed: 4,
    caps: [{ text: "The merge wrote one live context line. Codex's refresh read it.", at: [/merged PR #7/, /live[- ]context/i] }] },
  { id: "memory", title: "One memory, both agents",
    sub: "One agent saves a note. A brand new session of the other agent answers with it.",
    speed: 4,
    caps: [
      { text: "Saved by one agent, answered by a new session of the other." },
      { text: "The nightly check ran over both agents and found them clean.", at: [/nightly_check exit code: 0/] },
    ] },
  { id: "replay", title: "The whole story, replayed",
    sub: "Every message of the story, in order, read back from the bus log.",
    speed: 4,
    caps: [{ text: "Every note and reply, in order, from the bus log itself.", at: [/\d\d:\d\d:\d\d \w+ -> \w+:/] }],
    files: ["timeline.txt"] },
  { id: "uninstall", title: "One command per agent takes it all back",
    sub: "One uninstall per agent. Then every link, hook and memory file is compared with before.",
    script: { lead: 5, speed: 4 },
    note: { match: /uninstall a user runs/, text: "One uninstall per agent, run for real." },
    caps: [{ text: "Links, hooks and memory files are checked against before." }],
    files: ["uninstall-claude.txt", "uninstall-codex.txt"] },
];

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const esc = (x: string) => x.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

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
const io: IO = {
  status, freeze, sleep, until,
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
      // Stands in for the dance's status rows, so every caption has a target to be placed against.
      watchCmd = "/bin/sh -c 'echo \"0/0 - check: nothing live in this pane\"; echo \"pass 0   fail 0   skip 0\"; exec sleep 86400'";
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
    const CHECK_ROW = /check: nothing live/;
    const ui: UI = {
      real,
      chapter: (title, sub) => t.chapter(title, sub),
      showPanes: () => t.showPanes(),
      sayNote: (text, match) => t.say(text, { pane: "watch", at: real ? match : CHECK_ROW, soft: true }),
      /** A caption on the first preferred line that is on screen, else on the scene's status row. In --check there
       *  is no screen, so it points at a stand-in row. */
      pin: async (text, scene, at = [], to) => {
        if (!real) return t.say(text, { pane: "watch", at: CHECK_ROW, soft: true });
        const screen = t.paneScreen("watch");
        const hit = at.find((re) => re.test(screen));
        if (hit) return t.say(text, { pane: "watch", at: hit, to, soft: true });
        return t.say(text, { pane: "watch", at: new RegExp(`\\d+/\\d+ \u00b7 ${esc(scene.title.slice(0, 30))}|pass\\s+\\d+\\s+fail`), soft: true });
      },
      fast: (speed, fn) => t.fast(speed, fn),
      busy: () => /esc to interrupt/.test(t.paneScreen("watch")),
      must: (ok, what) => t.must(!real || ok, what),
    };

    await t.intro("Two agents.\nOne memory.", "Claude Code and Codex work side by side. Everything runs in a throwaway sandbox.", 3400);

    if (real) {
      for (const sc of SCENES) await playScene(io, ui, sc);
      await playFinish(io, ui);
    } else {
      for (const sc of SCENES) {
        await t.chapter(sc.title, sc.sub);
        await t.showPanes();
        if (sc.note) await ui.sayNote(sc.note.text, sc.note.match);
        for (const c of sc.caps) await ui.pin(c.text, sc, c.at, c.to);
      }
      await t.chapter(REALDIRS, REALDIRS_SUB);
      await t.showPanes();
      await ui.pin(FINAL_CAPTION, SCENES[0]!);
    }
    await t.outro("Install once.\nBoth agents remember.", "One setup, one memory, two agents.", 3500);
  },
};

export default sb;
