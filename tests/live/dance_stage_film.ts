// tests/live/dance_stage_film.ts: the dance on a STAGE, recorded with TourKit while a person types the prompts.
//
//   node <TourKit>/run.ts tests/live/dance_stage_film.ts --check   dry run: the prompt card and every card, nothing live, free
//   node <TourKit>/run.ts tests/live/dance_stage_film.ts           the live take (spends the capped OpenAI key)
//
// The automated dance (tests/live/dance_film.ts) types its own prompts and checks every scene. This film is the other
// way round: it starts `selftest_live.py --watch --scenario dance --stage --autotype`, which builds the same sandbox, runs the
// same install on screen in each agent's own pane, runs the real bus_nudge and the screen guard, and types the lines of
// tests/live/dance_stage_card.txt into each session itself (bcast's own sender), each when its session is ready, moving from scene
// to scene by itself. It checks no scene. (Without --autotype a person types those lines in two terminal tabs, as before.) The film shows the dance's `watch` window
// through a read-only nested attach, exactly as dance_film.ts does, so those tabs are never on camera.
//
// What the film plays
// - Its own title card, then the install at speed with the install's captions (the same Scene as dance_film.ts).
// - One chapter card per kept scene, shown when the person presses Enter at that scene's title (the runner is stopped
//   while the card plays, so an early Enter waits in the runner's key FIFO). Between a scene's card and the next it is the
//   live window at 1x: no caption is matched against what is typed or answered (captions are added to this storyboard
//   after the take, against what was really said).
// - After the last scene, the dance's own uninstall at speed with its captions (the runner starts it after the last scene), then the final table (no isolation card: the runner still checks it), then the end card. No caption says a scene passed: a stage checks no scene.
// - The runner's own screen guard keeps scanning while the cards are typed (by the runner, or by a person without --autotype). A hit blanks the two agent halves and says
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
import { esc, guardSignals, makeEnder, makeUi, playScene, playStageEnd, playStageScene, type IO, type Say, type Scene, type StageCard } from "./dance_film_flow.ts";
import { SCENES } from "./dance_film.ts";

type TermTour = any;
type TerminalStoryboard = any;

const CHECK = process.argv.includes("--check");
const REPO = process.env.SESSION_NOTES_REPO ?? join(import.meta.dirname, "..", "..");
const LEAK_TERMS = join(homedir(), ".config", "session-notes", "leak-terms.txt");
const CARD_FILE = join(REPO, "tests/live/dance_stage_card.txt");

/** In the stage each agent's install and uninstall run in its OWN pane: the claude pane's commands are Claude's, the codex pane's are
 *  Codex's. A caption on a command line sits BELOW it (the line is held on screen before it runs, and the caption must not cover it)
 *  when there is room under it: the first command of a pane is near the top of an empty pane, but every later one is at the bottom
 *  of a pane the earlier output filled, so its caption goes ABOVE (TourKit's "asked for below, went above" was this). */
function perAgent(sc: Scene): Scene {
  const onCommand = (c: { at: RegExp }) => /\\\$ /.test(c.at.source);
  const codexSide = (c: { at: RegExp }) => /--codex/.test(c.at.source);
  return { ...sc, note: undefined,
    says: sc.says?.map((c) => ({ ...c, ...(onCommand(c) ? { place: "below" as const } : {}), ...(codexSide(c) ? { side: "codex" as const } : {}) })) };
}

/** The install is the dance's own scene: its first two captions (one per install line) are the dance film's, the render line's is
 *  replaced by one per agent, each on that agent's own render line, which sits at the bottom of its pane (so its caption goes above). */
const INSTALL: Scene = (() => {
  const base = perAgent(SCENES.find((s) => s.id === "install")!);
  const [claudeInstall, codexInstall] = base.says!;
  const render = (side: "claude" | "codex", text: string): Say => ({ side, at: new RegExp(`\\$ python3 bin/environment_render\\.py apply --target ${side}`), text, place: "above" });
  return { ...base, says: [claudeInstall!, render("claude", "Lets Claude's auto mode approve bus sends on this machine."),
      codexInstall!, render("codex", "Lets Codex send on the bus without stopping for approval.")],
    files: ["install-claude.txt", "install-codex.txt", "env-apply-claude.txt", "env-apply-codex.txt"] };
})();
/** The film ends with the dance's own uninstall (the runner runs it after the last card). Its result caption is pinned on the counts
 *  row, which stays on screen, rather than on the title row (take 5: "nothing on screen matches" the title row). */
const UNINSTALL: Scene = (() => {
  const u = perAgent(SCENES.find((s) => s.id === "uninstall")!);
  return { ...u, caps: u.caps.map((c) => ({ ...c, at: [/pass\s+\d+\s+fail\s+0/, ...(c.at ?? [])] })) };
})();
/** The first bus_nudge wake line in a pane gets one caption, anchored to the line itself. */
const WAKE = { at: /\[bus-nudge\] You have session-bus mail/, text: "bus_nudge, a background loop, wakes the agent when mail arrives." };
const sceneOf = (id: string) => SCENES.find((x) => x.id === id)!;
/** The lines the card has each pane type, by scene card title (dance.py stage_card_lines, same rules: a `Scene N, <title>.` header,
 *  `  [claude] text` / `  [codex] text` lines, a deeper-indented line continues the one above). The card file is the one source of
 *  every typed line: no prompt text is copied into this film. */
export function cardLines(text: string): Record<string, { pane: string; text: string }[]> {
  const out: Record<string, { pane: string; text: string }[]> = {};
  let cur: { pane: string; text: string }[] | null = null, open = false;
  for (const raw of text.split("\n")) {
    const head = /^Scene \d+, (.+?)\.(?: |$)/.exec(raw), m = /^  \[(claude|codex)\] (.*)$/.exec(raw);
    if (head) { cur = out[head[1]!] = out[head[1]!] ?? []; open = false; }
    else if (m && cur) { cur.push({ pane: m[1]!, text: m[2]!.trim() }); open = true; }
    else if (open && cur && raw.startsWith("    ") && raw.trim()) cur[cur.length - 1]!.text += " " + raw.trim();
    else open = false;
  }
  return out;
}
const CARD = cardLines(readFileSync(CARD_FILE, "utf8"));
const wordsRx = (words: string[]) => new RegExp(words.map(esc).join("\\s+"));
/** The first `n` words of a typed line, as a pattern that survives the row break of a wrapped prompt (spaces match any whitespace). */
export const headOf = (line: string, n: number) => wordsRx(line.split(/\s+/).slice(0, n));
/** The last word of a typed line, as a pattern: the final row of a wrapped prompt, wherever the TUI broke the line before it. */
export const tailOf = (line: string) => new RegExp(esc(line.split(/\s+/).pop()!.replace(/[^\w]+$/, "")));
const cardLine = (title: string, pane: string, has: RegExp) => {
  const l = (CARD[title] ?? []).find((x) => x.pane === pane && has.test(x.text));
  if (!l) throw new Error(`the card has no ${pane} line matching ${has} under "${title}"`);
  return l.text;
};
/** The setup scene's two bubbles are the dance film's own (one source): they sit on the boot question each agent was asked. The
 *  question wraps to two rows in each agent, so the frame runs from its first row (the film's `at`) through the row that holds its last
 *  word (`to`, from the card's own text), and the bubble sits below that last row. */
const BOOT_QUESTION = (pane: string) => cardLine(sceneOf("setup").title, pane, /first heading/);
const BOOT = sceneOf("setup").says!.filter((c) => /first heading/.test(c.at.source))
  .map((c) => ({ text: c.text, side: c.side, at: c.at, to: tailOf(BOOT_QUESTION(c.side)), place: "below" as const }));
/** The memory scene's first typed line, from the card (its first claude line): Claude writes the program. */
const HELLO_LINE = cardLine(sceneOf("memory").title, "claude", /^Write hello_world\.py/);
const HELLO = { side: "claude" as const, at: headOf(HELLO_LINE, 6), text: "Claude writes a hello world program." };
/** The kept scenes, in the runner's order (dance.py STAGE_KEPT). Titles are the dance film's or the runner's own
 *  (STAGE_EXTRA_CHAPTERS); the bubbles on an agent's own output are anchored to text that agent prints (optional: one whose
 *  anchor never shows says nothing). None of the words says a person typed: with --autotype nobody does. */
export const CARDS: StageCard[] = [
  { id: "setup", title: sceneOf("setup").title, sub: sceneOf("setup").sub, bubbles: BOOT },
  { id: "memory", title: sceneOf("memory").title, sub: "Claude writes a small program and saves it. Codex loads that memory, tests the program and saves too.",
    wake: WAKE,
    bubbles: [HELLO, { side: "claude", at: /Skill\((?:\w+:)?reflect\)/, text: "Claude saves what it did and what comes next." },
      { side: "codex", at: /\/refresh|\$refresh|skills\/refresh/, text: "Codex loads what Claude just saved, without a restart.", place: "above" },
      { side: "codex", at: /Write a test for the hello_world/, text: "A person's typed words are the go-ahead; bus mail alone is only information." },
      { side: "codex", at: /\/reflect|\$reflect|skills\/reflect/, after: /Write a test for the hello_world/, text: "Now Codex saves its part." }] },
  { id: "exit", title: "Leave both agents", sub: "Both sessions close, and each pane is its plain shell again." },
  { id: "remember", title: "Both agents remember", sub: "Two brand new sessions are asked where things were left, and answer from the shared memory.",
    bubbles: [{ side: "claude", at: /Where were we\?/, text: "A brand new Claude session, nothing carried over but the memory." },
      { side: "codex", at: /Where were we\?/, text: "Codex, also new, gives the same answer from the same memory.", place: "above" }] },
];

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
  console.log("stage: the runner types the card's lines itself (--autotype); nothing to type. To look in: tmux -L sn-watch attach -r -t claude");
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
      const args = [join(REPO, "tests/live/selftest_live.py"), "--watch", "--scenario", "dance", "--stage", "--autotype"];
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
      for (const c of INSTALL.says ?? []) console.log(`    ${c.side} | ${c.place ?? "default"} | ${c.at} | ${c.text}`);
      for (const c of CARDS) {
        console.log(`  ${c.id}\n    ${c.title} | ${c.sub}`);
        if (c.wake) console.log(`    wake | ${c.wake.at} | ${c.wake.text}`);
        for (const b of c.bubbles ?? []) console.log(`    ${b.side} | ${b.at}${b.to ? ` through ${b.to}` : ""} | ${b.text}`);
      }
      console.log(`  ${UNINSTALL.id}\n    ${UNINSTALL.title} | ${UNINSTALL.sub}`);
      for (const c of UNINSTALL.says ?? []) console.log(`    ${c.side} | ${c.at} | ${c.text}`);
      for (const c of UNINSTALL.caps) console.log(`    status | ${(c.at ?? []).join(" or ")} | ${c.text}`);
    }

    await t.intro("Two agents.\nOne memory.", "Claude Code and Codex work side by side, share one memory and talk over one bus.", 3400);

    if (real) {
      await playScene(io, ui, INSTALL);
      // The wait for each card goes through the same cut and fast spans as a live window (playStageScene): nobody's time is cut,
      // an agent's own time and mail in flight are sped up. No isolation card: the runner still checks it and fails the run on it.
      for (const c of CARDS) await playStageScene(io, ui, c);
      await playScene(io, ui, UNINSTALL);
      await playStageEnd(io, ui, { isolation: false });
    } else {
      await t.chapter(INSTALL.title, INSTALL.sub);
      await t.showPanes();
      for (const c of INSTALL.says ?? []) await ui.sayAt!(c, INSTALL);
      for (const c of CARDS) {
        await t.chapter(c.title, c.sub);
        await t.showPanes();
        if (c.wake) await ui.sayAt!({ side: c.id === "memory" ? "claude" : "codex", at: c.wake.at, text: c.wake.text, place: "below" }, INSTALL);
        for (const b of c.bubbles ?? []) await ui.sayAt!({ place: "below", ...b }, INSTALL);
      }
      await t.chapter(UNINSTALL.title, UNINSTALL.sub);
      await t.showPanes();
      for (const c of UNINSTALL.says ?? []) await ui.sayAt!(c, UNINSTALL);
    }
    await t.outro("Install once.\nBoth agents remember.", "One setup, one memory, two agents.", 3500);
  },
};

export default sb;
