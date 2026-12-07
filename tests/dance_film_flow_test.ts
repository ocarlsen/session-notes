// tests/dance_film_flow_test.ts: drives the dance film's live logic (tests/live/dance_film_flow.ts) against a
// scripted runner: a status.json sequence title -> running -> result for each scene, a quick isolation step,
// then `done` HELD until the film ends it. Run: node tests/dance_film_flow_test.ts (no TourKit, no models).
// The runner honours SIGSTOP/SIGCONT/SIGTERM like the real one: stopped it makes no progress and ignores
// SIGTERM, and it writes `running` only some time after it wakes from its title hold.
import { endDance, FINAL_CAPTION, guardSignals, once, playFinish, playScene, runPhase, REALDIRS, type IO, type Scene, type UI } from "./live/dance_film_flow.ts";

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
let bad = 0;
const check = (name: string, ok: unknown, detail = "") => { console.log(`${ok ? "ok   " : "FAIL "}${name}${ok ? "" : ": " + detail}`); if (!ok) bad++; };

const scenes: Scene[] = [
  { id: "a", title: "Model scene", sub: "x", speed: 4, caps: [{ text: "cap a1" }, { text: "cap a2" }] },
  { id: "b", title: "Script scene", sub: "x", script: { lead: 0.2, speed: 4 }, note: { match: /the b note/, text: "note b" }, caps: [{ text: "cap b" }], files: ["b.txt"] },
];

// ---- the scripted runner
let st: any = { step: 0, id: "setup", phase: "title" };
let frozen = false, term = false, exited = false, code: number | null = null, quit = false;
const sig: string[] = [];
const tick = async (ms: number) => { const end = Date.now() + ms; while (Date.now() < end || frozen) await sleep(5); };
async function runner() {
  for (const sc of scenes) {
    st = { id: sc.id, title: sc.title, phase: "title", fail: 0 };
    await tick(80);                       // its title hold
    await tick(60);                       // wakes up late: `running` is written some time after SIGCONT
    st = { ...st, phase: "running" };
    if (sc.note) { st = { ...st, note: "the b note" }; await tick(150); st = { ...st, note: "" }; }
    busyOn = !sc.script;
    await tick(sc.script ? 700 : 3600);   // a model working long enough to be sped up
    busyOn = false;
    st = { ...st, phase: "result", result: "PASS" };
    await tick(120);
  }
  st = { id: "realdirs", title: REALDIRS, phase: "title", fail: 0 };
  await tick(20);
  st = { ...st, phase: "result", result: "PASS" };
  await tick(20);
  st = { id: "done", title: "Finished", phase: "done", fail: 0, pass: 3 };   // no --no-hold-final: it holds the table
  while (!(term && !frozen)) await sleep(10);
  states.push("runner exits");
  st = null; exited = true; code = 0;    // the teardown: the status file goes with the sandbox
}
let busyOn = false;
const states: string[] = [];

const io: IO = {
  status: () => st,
  freeze: (on) => { sig.push(on ? "STOP" : "CONT"); if (!exited) frozen = on; if (on && st?.phase === "running" && !st.note) states.push("frozen while running without a note"); },
  sleep,
  until: async (ok, ms, every = 20) => {
    const end = Date.now() + ms;
    while (!ok()) { if (exited && !ok()) throw new Error("the dance ended early"); if (Date.now() > end) return false; await sleep(Math.min(every, 20)); }
    return true;
  },
  logFilled: (n) => n === "b.txt",
};

const events: string[] = [];
const problems: string[] = [];
let fastSpans = 0, noteWhileFrozen = false, finalSaid = false, finalWhileHeld = false;
const ui: UI = {
  real: true,
  chapter: async (t) => { events.push("card:" + t); },
  showPanes: async () => {},
  sayNote: async (text) => { events.push("note:" + text); noteWhileFrozen = frozen; },
  pin: async (text) => {
    events.push("cap:" + text);
    if (text === FINAL_CAPTION) { finalSaid = true; finalWhileHeld = !exited && st?.phase === "done"; }
  },
  fast: async (_s, fn) => { fastSpans++; return fn(); },
  busy: () => busyOn,
  must: (ok, what) => { if (!ok) problems.push(what); },
};

const p = runner();
for (const sc of scenes) await playScene(io, ui, sc);
await playFinish(io, ui);
const how = await endDance(io, { exited: () => exited, code: () => code, kill: (g) => { sig.push(g); if (g === "SIGTERM") term = true; } }, 5000);
await p;

check("no problems recorded", problems.length === 0, problems.join("; "));
check("B1: the model scene played at 4x while the model worked", fastSpans >= 2, `spans ${fastSpans}`);
check("B1: the script scene's note was captioned, with the runner stopped", events.includes("note:note b") && noteWhileFrozen);
check("B1: the runner was never stopped in a running phase except for a note", !states.includes("frozen while running without a note"), states.join());
check("scene order: card, then captions at the result", events.join("|") === [
  "card:Model scene", "cap:cap a1", "cap:cap a2", "card:Script scene", "note:note b", "cap:cap b", "card:" + REALDIRS, "cap:" + FINAL_CAPTION].join("|"), events.join("|"));
check("B2: the final table was captioned while the dance still held it", finalSaid && finalWhileHeld);
check("B2: the film ended the held dance with CONT then SIGTERM, and it quit clean", how === "clean" && sig.slice(-2).join() === "CONT,SIGTERM", `${how} ${sig.join()}`);
check("B2: a stopped runner ignores SIGTERM, so CONT had to come first", exited && states.includes("runner exits"));

// ---- N1: a signal while the runner is stopped continues it, ends it, waits for its teardown, then exits 128+n
{
  let frozen2 = true, exited2 = false, term2 = false, code2: number | null = null;
  const calls: string[] = [];
  const stoppedIo: IO = { ...io, until: async (ok, ms) => { const e = Date.now() + ms; while (!ok()) { if (Date.now() > e) return false; await sleep(10); } return true; }, status: () => ({ phase: "running" }), freeze: (on) => { calls.push(on ? "STOP" : "CONT"); frozen2 = on; } };
  const proc = { exited: () => exited2, code: () => code2, kill: (g: string) => { calls.push(g); if (g === "SIGTERM") term2 = true; } };
  (async () => { while (!(term2 && !frozen2)) await sleep(5); await sleep(40); exited2 = true; code2 = 1; calls.push("teardown done"); })();
  const handlers: Record<string, () => void> = {};
  let exitCode: number | null = null;
  let report = "";
  guardSignals({ on: (sig, fn) => { handlers[sig] = fn; } },
    async () => { report = await endDance(stoppedIo, proc, 3000); calls.push("report:" + report); }, (c) => { exitCode = c; });
  handlers["SIGINT"]!(); handlers["SIGINT"]!();  // a second signal while the film is ending the dance changes nothing
  while (exitCode === null) await sleep(10);
  check("N1: Ctrl-C on a stopped runner continues it, terminates it, and waits for its teardown", calls.join() === "CONT,SIGTERM,teardown done,report:aborted", calls.join());
  check("F1: two concurrent ends send one SIGTERM", calls.filter((c) => c === "SIGTERM").length === 1, calls.join());
  check("N1: the film exits 130 after the teardown", exitCode === 130, String(exitCode));
  check("N7: an end before the final table is labelled aborted, not failed scenes", report === "aborted");
  check("N1: all three signals are guarded", ["SIGINT", "SIGTERM", "SIGHUP"].every((g) => g in handlers));
}

// ---- F1: the film's finish() keeps its first promise, so a signal and TourKit's stop() together end the dance once
{
  let n = 0;
  const finish = once(async () => { n++; await sleep(30); });
  await Promise.all([finish(), finish(), finish()]);
  check("F1: a memoised finish() runs its body once for concurrent callers", n === 1, String(n));
}

// ---- N3 and N2: a missed note is recorded; the first look runs from the end of the note caption
{
  const sc: Scene = { id: "n", title: "T", sub: "x", script: { lead: 0.3, speed: 4 }, note: { match: /the n note/, text: "n" }, caps: [] };
  for (const withNote of [false, true]) {
    let phase = "running", note = "";
    const log: string[] = [], probs: string[] = [];
    const t0 = Date.now();
    let fastAt = 0, noteEnd = 0;
    const io2: IO = { status: () => ({ id: "n", phase, note }), freeze: () => {}, sleep, until: async (ok, ms) => { const e = Date.now() + ms; while (!ok()) { if (Date.now() > e) return false; await sleep(10); } return true; }, logFilled: () => true };
    const ui2: UI = { ...ui, sayNote: async () => { await sleep(400); noteEnd = Date.now(); }, fast: async (_s, fn) => { fastAt = Date.now(); return fn(); }, must: (ok, what) => { if (!ok) probs.push(what); } };
    setTimeout(() => { if (withNote) note = "the n note"; }, 50);
    setTimeout(() => { phase = "result"; }, 1500);
    await runPhase(io2, ui2, sc);
    if (withNote) {
      check("N2: the 4x span starts a full lead after the note caption ended", fastAt - noteEnd >= 280, `${fastAt - noteEnd} ms`);
      check("N3: a seen note records no problem", probs.length === 0, probs.join());
    } else {
      check("N3: a note that never appears is recorded", probs.some((p) => /note never appeared/.test(p)), probs.join());
    }
    void log; void t0;
  }
}
process.exit(bad ? 1 : 0);
