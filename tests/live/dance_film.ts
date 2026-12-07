// tests/live/dance_film.ts: the dance (Claude Code and Codex side by side), recorded with TourKit.
//
//   node <TourKit>/run.ts tests/live/dance_film.ts --check   dry run: every card and caption, nothing live, free
//   node <TourKit>/run.ts tests/live/dance_film.ts           the live take (spends the capped OpenAI key)
//
// The film runs the dance itself (tests/live/selftest_live.py --watch --scenario dance
// --no-hold-final, the command `make dance-watch` runs) as a child process and shows its `watch`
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
//   The runner is stopped only in its title, result and done phases, where no model is working.
// - Captions come at each scene's result, pinned on text the harness or the tools put on screen
//   (the status row, the guard's refusal, the merge ask, the timeline lines), never on model
//   prose. When the preferred line is not on screen the caption falls back to the status row of
//   the scene, which is itself the harness's PASS/FAIL line. Sandbox files back the claims
//   (t.must): the install logs, the poem, the nightly check, the timeline.
// - Speed-ups: while a model is working (the CLIs' "esc to interrupt" line is on screen) the film
//   plays 4x with a badge; the install and uninstall scripts play 4x after a first look. Typed
//   lines, answers and results stay at 1x.
// - Stop: the dance is continued and, if it is still running, told to quit (SIGTERM, its own
//   teardown) and waited for. A run that aborts mid-scene tears down like any abort.
//
// Needs the same as `make dance-watch`: Keychain keys for both CLIs, tmux, vhs, and no `sn-watch`
// link left behind. Over SSH, unlock the login keychain first (`security unlock-keychain`).

import { spawn, type ChildProcess } from "node:child_process";
import { closeSync, existsSync, mkdtempSync, openSync, readFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";
import type { TermTour, TerminalStoryboard } from "../../../TourKit/core/terminal.ts";

const CHECK = process.argv.includes("--check");
const REPO = process.env.SESSION_NOTES_REPO ?? join(import.meta.dirname, "..", "..");
const LEAK_TERMS = join(homedir(), ".config", "session-notes", "leak-terms.txt");
const SOCKET_LINK = join(process.env.TMUX_TMPDIR || "/tmp", `tmux-${process.getuid?.() ?? 0}`, "sn-watch");

type Scene = {
  id: string;
  /** The dance's chapter title (tests/live/dance.py CHAPTERS; tests/test_dance_film.py compares them). */
  title: string;
  /** The card's line under the title: what the scene demonstrates. At most 22 words. */
  sub: string;
  /** A script scene (install, uninstall): after `lead` seconds at 1x the rest plays at `speed`. */
  script?: { lead: number; speed: number };
  /** Model scenes: speed while a model is working. */
  speed?: number;
  /** A line the status note shows mid-scene, captioned when it appears. */
  note?: { match: RegExp; text: string };
  /** Captions at the scene's result: preferred lines (first one on screen wins), the text. */
  caps: { text: string; at?: RegExp[]; to?: RegExp }[];
  /** Sandbox files (under logs/) that must exist and be non-empty when the scene ends. */
  files?: string[];
};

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
      { text: "The merge gate refuses until a review is on record.", at: [/no review|verdict|APPROVE/i] },
      { text: "Claude asks to merge, naming the pull request. Only a yes can answer.", at: [/merge #7\?/] },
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
const REALDIRS = "Isolation: the real home stays untouched";

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const esc = (x: string) => x.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

let dance: ChildProcess | null = null;
let exited = false;
let statusPath = "", logPath = "";
const status = (): any => { try { return JSON.parse(readFileSync(statusPath, "utf8")); } catch { return null; } };
const logs = () => join(dirname(statusPath), "logs");
const freeze = (on: boolean) => { if (dance && !exited) try { dance.kill(on ? "SIGSTOP" : "SIGCONT"); } catch { /* gone */ } };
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
      if (existsSync(SOCKET_LINK)) throw new Error(`${SOCKET_LINK} exists: another dance or a killed run left it (run \`tmux -L sn-watch kill-server\`, or remove the link if nothing answers)`);
      logPath = join(home, "dance.log");
      const fd = openSync(logPath, "a");
      const args = [join(REPO, "tests/live/selftest_live.py"), "--watch", "--scenario", "dance", "--no-hold-final"];
      if (existsSync(LEAK_TERMS)) args.push("--leak-terms", LEAK_TERMS);
      dance = spawn("python3", args, { cwd: REPO, stdio: ["ignore", fd, fd] });
      closeSync(fd);
      dance.on("exit", () => { exited = true; });
      console.log(`dance: started (pid ${dance.pid}), log ${logPath}`);
      // The runner prints its status file's path once its window is open.
      const found = await until(() => { const m = /watch: status file (\S+)/.exec(readFileSync(logPath, "utf8")); if (m) statusPath = m[1]!; return !!statusPath; }, 120000, 300);
      if (!found) { dance.kill("SIGTERM"); throw new Error(`the dance never printed its status file:\n${logTail()}`); }
      // Hold it at scene 0's title card until the film's own title card has played.
      const first = await until(() => { const s = status(); return !!s && s.id === "install" && s.phase === "title"; }, 120000, 50);
      if (!first) { dance.kill("SIGTERM"); throw new Error(`the dance never reached its first title:\n${logTail()}`); }
      freeze(true);
      console.log(`dance: held at the install title; status ${statusPath}`);
    }
    return {
      env, cwd: REPO, stage: "main",
      agents: [{ name: "watch", title: "", cmd: watchCmd }],
      async stop() {
        // Continue it and, unless it finished by itself, ask it to quit: its own teardown removes the sn-watch
        // link and the sandbox. TourKit never touched its tmux server.
        if (dance && !exited) {
          freeze(false);
          const s = status();
          if (!s || s.phase !== "done") dance.kill("SIGTERM");
          if (!(await until(() => exited, 180000, 500).catch(() => exited))) { dance.kill("SIGKILL"); console.log("dance: did not end in 180 s, killed"); }
        }
        if (dance) console.log(`dance: ended, log ${logPath}`);
      },
    };
  },

  async run(t: TermTour) {
    const real = !CHECK;
    const CHECK_ROW = /check: nothing live/;
    const must = (ok: unknown, what: string) => t.must(!real || ok, what);

    /** A caption on the first preferred line that is on screen, else on the scene's status row. In --check there
     *  is no screen, so it points at the pane. */
    const pin = async (text: string, scene: Scene, at: RegExp[] = [], to?: RegExp) => {
      if (!real) return t.say(text, { pane: "watch", at: CHECK_ROW, soft: true });
      const screen = t.paneScreen("watch");
      const hit = at.find((re) => re.test(screen));
      if (hit) return t.say(text, { pane: "watch", at: hit, to, soft: true });
      return t.say(text, { pane: "watch", at: new RegExp(`\\d+/\\d+ \u00b7 ${esc(scene.title.slice(0, 30))}`), soft: true });
    };

    const running = (id: string) => { const s = status(); return !!s && s.id === id && s.phase === "running"; };
    const busy = () => /esc to interrupt/.test(t.paneScreen("watch"));

    await t.intro("Two agents.\nOne memory.", "Claude Code and Codex work side by side. Everything runs in a throwaway sandbox.", 3400);

    for (const sc of SCENES) {
      if (real) {
        must(await until(() => { const s = status(); return !!s && s.id === sc.id; }, 1200000), `${sc.id}: the dance never reached it`);
        freeze(true);  // on its title: nothing is working yet
        must(status()?.title === sc.title, `${sc.id}: the dance's chapter title is "${status()?.title}", not "${sc.title}"`);
      }
      await t.chapter(sc.title, sc.sub);
      await t.showPanes();
      if (real) {
        freeze(false);
        await runPhase(sc);
      } else {
        if (sc.note) await t.say(sc.note.text, { pane: "watch", at: CHECK_ROW, soft: true });
      }
      // The result: the dance holds its result for a few seconds; hold it longer while the captions play.
      if (real) {
        must(await until(() => { const s = status(); return !!s && s.id === sc.id && s.phase === "result"; }, 120000), `${sc.id}: no result phase`);
        freeze(true);
        must(status()?.result === "PASS", `${sc.id}: the scene did not PASS (${status()?.result})`);
        for (const f of sc.files ?? []) { const p = join(logs(), f); must(existsSync(p) && readFileSync(p, "utf8").trim() !== "", `${sc.id}: ${f} is missing or empty`); }
      }
      for (const c of sc.caps) await pin(c.text, sc, c.at, c.to);
      if (real) freeze(false);
    }

    // The quick isolation step has no title hold: card it when seen, then wait for the final table.
    if (real) {
      await until(() => { const s = status(); return !!s && (s.id === "realdirs" || s.phase === "done"); }, 300000);
      freeze(true);
      if (status()?.id === "realdirs") {
        await t.chapter(REALDIRS, "Last, the real home folders are compared with before the run. Nothing changed.");
        await t.showPanes();
      }
      freeze(false);
      must(await until(() => status()?.phase === "done", 300000), "the dance never reached its final table");
      await sleep(600);  // the table is zoomed just after the status is written
      freeze(true);
      const s = status();
      must(s && s.fail === 0, `the run finished with ${s?.fail} failed scenes`);
      await t.showPanes();
      await t.say("Every scene passed on both agents. This is the harness's own table.", { pane: "watch", at: /pass\s+\d+\s+fail\s+0/, soft: true });
    } else {
      await t.chapter(REALDIRS, "Last, the real home folders are compared with before the run. Nothing changed.");
      await t.showPanes();
      await t.say("Every scene passed on both agents. This is the harness's own table.", { pane: "watch", at: CHECK_ROW, soft: true });
    }
    await t.outro("Install once.\nBoth agents remember.", "One setup, one memory, two agents.", 3500);

    /** The running phase of a model or script scene: 1x to read, 4x while it works, a caption on its note. */
    async function runPhase(sc: Scene) {
      const began = Date.now();
      let noted = !sc.note, busySince = 0;
      const fresh = () => !noted && sc.note!.match.test(status()?.note ?? "");
      while (running(sc.id)) {
        if (fresh()) {  // the dance holds its note a couple of seconds before it acts: stop it while the caption plays
          freeze(true);
          await t.say(sc.note!.text, { pane: "watch", at: sc.note!.match, soft: true });
          noted = true;
          freeze(false);
          continue;
        }
        if (sc.script) {
          if (Date.now() - began >= sc.script.lead * 1000 && noted) {
            await t.fast(sc.script.speed, () => until(() => !running(sc.id), 900000, 400));
          } else await sleep(250);
          continue;
        }
        if (busy()) busySince ||= Date.now(); else busySince = 0;
        if (busySince && Date.now() - busySince > 2500) {
          await t.fast(sc.speed ?? 4, () => until(() => !running(sc.id) || !busy() || fresh(), 900000, 400));
          busySince = 0;
        } else await sleep(300);
      }
    }
  },
};

export default sb;
