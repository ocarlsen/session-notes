// tests/live/dance_stage_film.ts: the dance on a STAGE, recorded with TourKit while a person types the prompts.
//
//   node <TourKit>/run.ts tests/live/dance_stage_film.ts --check   dry run: the prompt card and every card, nothing live, free
//   node <TourKit>/run.ts tests/live/dance_stage_film.ts           the live take (spends the capped OpenAI key)
//
// The automated dance (tests/live/dance_film.ts) types its own prompts and checks every scene. This film is the other
// way round: it starts `selftest_live.py --watch --scenario dance --stage`, which builds the same sandbox, runs the
// same install on screen, launches the two agent sessions idle, runs the real bus_nudge and the screen guard, and then
// HOLDS: it types nothing and checks nothing. The person types the prompts of tests/live/dance_stage_card.txt in two
// terminal tabs of their own (`tmux -L sn-watch attach -t claude`, `... -t codex`) and moves the cards from a third
// (`tmux -L sn-watch attach`, then Enter for the next scene and q to quit). The film shows the dance's `watch` window
// through a read-only nested attach, exactly as dance_film.ts does, so those tabs are never on camera.
//
// What the film plays
// - Its own title card, then the install at speed with the install's captions (the same Scene as dance_film.ts).
// - One chapter card per kept scene, shown when the person presses Enter at that scene's title (the runner is stopped
//   while the card plays, so an early Enter waits in the runner's key FIFO). Between a scene's card and the next it is the
//   live window at 1x: no caption is matched against what is typed or answered (captions are added to this storyboard
//   after the take, against what was really said).
// - After the last scene, the dance's own uninstall at speed with its captions (the person advances past the last scene to start
//   it; nothing to type), then the isolation card and the final table, then the end card. No caption says a scene passed: a stage checks no scene.
// - The runner's own screen guard keeps scanning while the person types. A hit blanks the two agent halves and says
//   "guard hit: retake this scene" on the status line; the film keeps recording. The film runs no scan of its own here:
//   its scan (`--scan-watch`) blanks every pane, the status pane that takes the keys included.
// - The runner ends with the film: SIGTERM at the held final table is the runner's own clean quit and teardown, and a
//   Ctrl-C of the film continues the runner, asks it to quit once and waits (dance_film_flow.ts makeEnder, guardSignals).
//
// Needs the same as `make dance-watch`: Keychain keys for both CLIs, tmux, vhs, and no `sn-watch` link left behind.
// Over SSH, unlock the login keychain first (`security unlock-keychain`).

import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import { closeSync, existsSync, lstatSync, mkdtempSync, openSync, readFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { guardSignals, makeEnder, makeUi, playScene, playStageEnd, playStageScene, REALDIRS, REALDIRS_SUB, type IO, type Scene, type StageCard } from "./dance_film_flow.ts";
import { SCENES } from "./dance_film.ts";

type TermTour = any;
type TerminalStoryboard = any;

const CHECK = process.argv.includes("--check");
const REPO = process.env.SESSION_NOTES_REPO ?? join(import.meta.dirname, "..", "..");
const LEAK_TERMS = join(homedir(), ".config", "session-notes", "leak-terms.txt");
const CARD_FILE = join(REPO, "tests/live/dance_stage_card.txt");

/** In the stage each agent's install and uninstall run in its OWN pane: the claude pane's commands are Claude's, the codex pane's are
 *  Codex's (the install of Codex and the environment render, the uninstall of Codex). A caption on a command line sits BELOW it (the
 *  line is held on screen before it runs, and the caption must not cover it). The status row note is not captioned here: the
 *  commands themselves are what is on screen, and every caption is anchored to one of them. */
function perAgent(sc: Scene): Scene {
  const onCommand = (c: { at: RegExp }) => /\\\$ /.test(c.at.source);
  const codexSide = (c: { at: RegExp }) => /--codex|environment_render/.test(c.at.source);
  // The environment render is the last command and its line sits at the bottom of the Codex pane (the install output above
  // it fills the screen), so there is no room under it: its caption goes ABOVE the line.
  const atBottom = (c: { at: RegExp }) => /environment_render/.test(c.at.source);
  return { ...sc, note: undefined,
    says: sc.says?.map((c) => ({ ...c, ...(onCommand(c) ? { place: (atBottom(c) ? "above" : "below") as "above" | "below" } : {}), ...(codexSide(c) ? { side: "codex" as const } : {}) })) };
}

/** The install is the dance's own scene (its captions are on its command lines, which the runner gates the same way). */
const INSTALL = perAgent(SCENES.find((s) => s.id === "install")!);
/** The film ends with the dance's own uninstall (the runner runs it when the person advances past the last scene). */
const UNINSTALL = perAgent(SCENES.find((s) => s.id === "uninstall")!);
/** The two steps the person types in: after the install and before the uninstall. Their titles are the runner's (dance.py STAGE_EXTRA_CHAPTERS). */
const START_LINE = "Type claude in the claude tab and codex in the codex tab.";
const EXIT_LINE = "Type /exit in each agent. Then each pane takes its own setup back out.";
const START: StageCard = { id: "start", title: "Start both agents", sub: START_LINE };
const EXIT: StageCard = { id: "exit", title: "Leave both agents", sub: EXIT_LINE };
/** The first bus_nudge wake line in a pane gets one caption, anchored to the line itself. */
const WAKE = { at: /\[bus-nudge\] You have session-bus mail/, text: "bus_nudge, a background loop, wakes the agent when mail arrives." };
/** The kept scenes, with the dance film's own titles and card lines (one source for the words). */
const CARDS: StageCard[] = ["setup", "poem", "memory"].map((id) => {
  const s = SCENES.find((x) => x.id === id)!;
  return { id: s.id, title: s.title, sub: s.sub, ...(id === "poem" ? { wake: WAKE } : {}) };
});

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

let dance: ChildProcess | null = null;
let exited = false, exitCode: number | null = null, exitSignal: string | null = null;
let ender: ReturnType<typeof makeEnder> | null = null;
let statusPath = "", logPath = "";
const status = (): any => { try { return JSON.parse(readFileSync(statusPath, "utf8")); } catch { return null; } };
const logs = () => join(dirname(statusPath), "logs");
const rawFreeze = (on: boolean) => { if (dance && !exited) try { dance.kill(on ? "SIGSTOP" : "SIGCONT"); } catch { /* gone */ } };
/** Once the runner is being ended, nothing may stop it again (its teardown must not be delayed by a card). */
const freeze = (on: boolean) => (ender ? ender.freeze(on) : rawFreeze(on));
const logTail = () => { try { return readFileSync(logPath, "utf8").trim().split("\n").slice(-12).join("\n"); } catch { return ""; } };

/** Polls until ok(); false on timeout. Throws if the runner ended and nothing more can change. */
async function until(ok: () => boolean, ms: number, every = 150) {
  const end = Date.now() + ms;
  while (!ok()) {
    if (exited && !ok()) throw new Error(`the stage ended early:\n${logTail()}`);
    if (Date.now() > end) return false;
    await sleep(every);
  }
  return true;
}
const logFilled = (name: string) => { const f = join(logs(), name); return existsSync(f) && readFileSync(f, "utf8").trim() !== ""; };
const rawIo: IO = { status, freeze: rawFreeze, sleep, until, logFilled };
// No `scan`: the film's own scan blanks every pane, the status pane (which takes Enter and q) included. The runner's own
// guard is what watches while the person types.
const io: IO = { status, freeze, sleep, until, logFilled };

const sn = () => join(process.env.TMUX_TMPDIR || "/tmp", `tmux-${process.getuid?.() ?? 0}`, "sn-watch");
const exists = (f: string) => { try { lstatSync(f); return true; } catch { return false; } };
const sandbox = () => (statusPath ? dirname(statusPath) : "");
const leftovers = () => [exists(sn()) ? `the sn-watch link (${sn()}; and the tmux server on it: tmux -L sn-watch kill-server)` : "",
  sandbox() && exists(sandbox()) ? `the sandbox ${sandbox()} (holds the Codex auth.json: remove it)` : ""].filter(Boolean);

function report(endedAs: string) {
  const how = ender?.wasHurried() ? "killed" : endedAs;
  const sig = exitSignal ? `signal ${exitSignal}` : `exit code ${exitCode}`;
  const left = leftovers();
  const label = how === "failed scenes" ? `ended at its table with ${sig} (a failed row, see its log)`
    : how === "aborted" ? `ended before its final table with ${sig}`
    : how;
  console.log(`stage: ${label}; log ${logPath}`);
  if (how === "killed" || ender?.wasHurried()) {
    console.log(`stage: it was killed, so its teardown did not run. May be left behind: the sn-watch link (${sn()}), the tmux server ` +
      `on it (tmux -L sn-watch kill-server), and the sandbox ${sandbox() || "(unknown)"} (holds the Codex auth.json: remove it).`);
  } else if (how === "aborted" || how === "failed scenes") {
    console.log(left.length ? `stage: still there after it ended: ${left.join("; ")}` : "stage: its sn-watch link and sandbox are gone");
  }
}

function finish(): Promise<unknown> {
  return ender ? ender.end() : Promise.resolve();
}

/** The card the person types from, and the three lines that attach to the stage. */
function printCard() {
  console.log("stage: type in two terminal tabs of your own, and move the cards from a third:");
  console.log("stage:   tmux -L sn-watch attach -t claude");
  console.log("stage:   tmux -L sn-watch attach -t codex");
  console.log("stage:   tmux -L sn-watch attach        (control: Enter = next scene, q = quit and clean up)");
  console.log(`stage: the prompts (${CARD_FILE}):`);
  try { console.log(readFileSync(CARD_FILE, "utf8").trimEnd()); } catch (e) { console.log(`stage: the card could not be read: ${e}`); }
}

const sb: TerminalStoryboard = {
  kind: "terminal",
  name: "dance-stage-film",
  theme: { text: "#eef2f7", onText: "#11151c", accent: "#6cb6ff", bg: "#11151c", muted: "#8b949e", line: "#2d333b", card: "#1c222b", captionPx: 21, captionWidth: 470, cardSubPx: 38 },
  // The window is fixed at 180x50 cells, as in dance_film.ts.
  width: 1866, height: 990, fontSize: 15, sound: false, pad: 24, band: 150,
  panes: { stack: ["watch"] },
  posterAt: 1,

  async start() {
    const home = mkdtempSync(join(tmpdir(), "dance-stage-film-"));
    const env: Record<string, string> = { PATH: "/usr/bin:/bin:/opt/homebrew/bin", HOME: home, TERM: "xterm-256color", LANG: "en_US.UTF-8", PS1: "$ " };
    if (process.env.TMUX_TMPDIR) env.TMUX_TMPDIR = process.env.TMUX_TMPDIR;  // the nested attach must find sn-watch where the stage links it
    const tm = "env -u TMUX tmux -L sn-watch";
    const attach = `while :; do until ${tm} has-session -t watch 2>/dev/null; do sleep 0.3; done; ` +
      `${tm} attach -r -t watch; clear; sleep 0.5; done`;
    let watchCmd = `/bin/sh -c '${attach.replace(/'/g, `'"'"'`)}'`;
    printCard();
    if (CHECK) {
      console.log("check: cards only, nothing live");
      const body = 'L="check: nothing live"; i=0; while [ $i -lt 46 ]; do ' +
        'if [ $i = 10 ] || [ $i = 30 ]; then printf "%-89s\\342\\224\\202%s\\n" "$L" "$L"; else printf "%-89s\\342\\224\\202\\n" ""; fi; i=$((i+1)); done';
      watchCmd = `/bin/sh -c '` + 'echo "0/0 - check: nothing live in this pane"; echo "pass 0   fail 0   skip 0"; echo ""; ' + body + `; exec sleep 86400'`;
    } else {
      logPath = join(home, "stage.log");
      const fd = openSync(logPath, "a");
      const args = [join(REPO, "tests/live/selftest_live.py"), "--watch", "--scenario", "dance", "--stage"];
      if (existsSync(LEAK_TERMS)) args.push("--leak-terms", LEAK_TERMS);
      dance = spawn("python3", args, { cwd: REPO, stdio: ["ignore", fd, fd], detached: true });
      closeSync(fd);
      dance.on("exit", (code, signal) => { exited = true; exitCode = code; exitSignal = signal; });
      const d = dance;
      ender = makeEnder(rawIo, { exited: () => exited, code: () => exitCode, kill: (g) => { try { if (g === "SIGKILL" && d.pid) process.kill(-d.pid, "SIGKILL"); else d.kill(g as NodeJS.Signals); } catch { /* gone */ } } },
        { report });
      console.log(`stage: started (pid ${dance.pid}), log ${logPath}`);
      guardSignals(process, async () => {
        await finish();
        for (const sock of ["tourkit-dance-stage-film", "tourkit-dance-stage-film-agents"]) spawnSync("tmux", ["-L", sock, "kill-server"]);
      }, (code) => process.exit(code), { again: () => { ender?.hurry(); } });
      const found = await until(() => { const m = /watch: status file (\S+)/.exec(readFileSync(logPath, "utf8")); if (m) statusPath = m[1]!; return !!statusPath; }, 120000, 300);
      if (!found) { await finish(); throw new Error(`the stage never printed its status file:\n${logTail()}`); }
      const first = await until(() => { const s = status(); return !!s && s.id === "install" && s.phase === "title"; }, 120000, 50);
      if (!first) { await finish(); throw new Error(`the stage never reached its first title:\n${logTail()}`); }
      freeze(true);
      console.log(`stage: held at the install title; status ${statusPath}`);
    }
    return {
      env, cwd: REPO, stage: "main",
      agents: [{ name: "watch", title: "", cmd: watchCmd }],
      async stop() { await finish(); },
    };
  },

  async run(t: TermTour) {
    const real = !CHECK;
    const ui = makeUi(t, real);

    if (CHECK) {  // the whole copy, for review
      console.log("cards (title | line under it):");
      console.log(`  ${INSTALL.id}\n    ${INSTALL.title} | ${INSTALL.sub}`);
      if (INSTALL.note) console.log(`    status | status line ${INSTALL.note.match} | ${INSTALL.note.text}`);
      for (const c of INSTALL.says ?? []) console.log(`    ${c.side} | ${c.at} | ${c.text}`);
      console.log(`  ${START.id}\n    ${START.title} | ${START.sub}`);
      for (const c of CARDS) console.log(`  ${c.id}\n    ${c.title} | ${c.sub}`);
      console.log(`  ${EXIT.id}\n    ${EXIT.title} | ${EXIT.sub}`);
      console.log(`  ${UNINSTALL.id}\n    ${UNINSTALL.title} | ${UNINSTALL.sub}`);
      if (UNINSTALL.note) console.log(`    status | status line ${UNINSTALL.note.match} | ${UNINSTALL.note.text}`);
      for (const c of UNINSTALL.says ?? []) console.log(`    ${c.side} | ${c.at} | ${c.text}`);
      console.log(`  realdirs\n    ${REALDIRS} | ${REALDIRS_SUB}`);
    }

    await t.intro("Two agents.\nOne memory.", "Claude Code and Codex work side by side. Everything runs in a throwaway sandbox.", 3400);

    if (real) {
      await playScene(io, ui, INSTALL);
      // The sessions boot (and the person attaches) before the first card: that wait plays at speed.
      await playStageScene(io, ui, START, (fn) => ui.fast(6, fn));
      for (const c of CARDS) await playStageScene(io, ui, c);
      await playStageScene(io, ui, EXIT);
      await playScene(io, ui, UNINSTALL);
      await playStageEnd(io, ui);
    } else {
      await t.chapter(INSTALL.title, INSTALL.sub);
      await t.showPanes();
      if (INSTALL.note) await ui.sayNote(INSTALL.note.text, INSTALL.note.match);
      for (const c of INSTALL.says ?? []) await ui.sayAt!(c, INSTALL);
      await t.chapter(START.title, START.sub);
      await t.showPanes();
      for (const c of CARDS) {
        await t.chapter(c.title, c.sub);
        await t.showPanes();
        if (c.wake) await ui.sayAt!({ side: "codex", at: c.wake.at, text: c.wake.text, place: "below" }, INSTALL);
      }
      await t.chapter(EXIT.title, EXIT.sub);
      await t.showPanes();
      await t.chapter(UNINSTALL.title, UNINSTALL.sub);
      await t.showPanes();
      if (UNINSTALL.note) await ui.sayNote(UNINSTALL.note.text, UNINSTALL.note.match);
      for (const c of UNINSTALL.says ?? []) await ui.sayAt!(c, UNINSTALL);
      await t.chapter(REALDIRS, REALDIRS_SUB);
      await t.showPanes();
    }
    await t.outro("Install once.\nBoth agents remember.", "One setup, one memory, two agents.", 3500);
  },
};

export default sb;
