// tests/dance_film_flow_test.ts: drives the dance film's live logic (tests/live/dance_film_flow.ts) against a
// scripted runner: a status.json sequence title -> running -> result for each scene, a quick isolation step,
// then `done` HELD until the film ends it. Run: node tests/dance_film_flow_test.ts (no TourKit, no models).
// The runner honours SIGSTOP/SIGCONT/SIGTERM like the real one: stopped it makes no progress and ignores
// SIGTERM, and it writes `running` only some time after it wakes from its title hold.
import { endDance, FINAL_CAPTION, playFinish, playScene, REALDIRS, type IO, type Scene, type UI } from "./live/dance_film_flow.ts";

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
process.exit(bad ? 1 : 0);
