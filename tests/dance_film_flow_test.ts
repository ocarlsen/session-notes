// tests/dance_film_flow_test.ts: drives the dance film's live logic (tests/live/dance_film_flow.ts) against a
// scripted runner: a status.json sequence title -> running -> result for each scene, a quick isolation step,
// then `done` HELD until the film ends it. Run: node tests/dance_film_flow_test.ts (no TourKit, no models).
// The runner honours SIGSTOP/SIGCONT/SIGTERM like the real one: stopped it makes no progress and ignores
// SIGTERM, and it writes `running` only some time after it wakes from its title hold.
import { endDance, FINAL_CAPTION, guardSignals, makeEnder, once, playFinish, playScene, runPhase, REALDIRS, type IO, type Scene, type UI } from "./live/dance_film_flow.ts";

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
let bad = 0;
const check = (name: string, ok: unknown, detail = "") => { console.log(`${ok ? "ok   " : "FAIL "}${name}${ok ? "" : ": " + detail}`); if (!ok) bad++; };

const scenes: Scene[] = [
  { id: "a", title: "Model scene", sub: "x", speed: 6, caps: [{ text: "cap a1" }, { text: "cap a2" }] },
  { id: "b", title: "Script scene", sub: "x", script: { lead: 0.2, speed: 8 }, note: { match: /the b note/, text: "note b" }, caps: [{ text: "cap b" }], files: ["b.txt"] },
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
    await tick(sc.script ? 700 : 3600);   // a model working long enough to be sped up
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
const speeds: number[] = [];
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
  fast: async (sp, fn) => { fastSpans++; speeds.push(sp); return fn(); },
  must: (ok, what) => { if (!ok) problems.push(what); },
};

const p = runner();
for (const sc of scenes) await playScene(io, ui, sc);
await playFinish(io, ui);
const how = await endDance(io, { exited: () => exited, code: () => code, kill: (g) => { sig.push(g); if (g === "SIGTERM") term = true; } }, 5000);
await p;

check("no problems recorded", problems.length === 0, problems.join("; "));
check("the model scene plays at 6x from the start, with no first look and no busy test", speeds[0] === 6, speeds.join());
check("the script scene plays its dead stretch at 8x after the note caption", speeds.includes(8), speeds.join());
check("the model scene is one span (a model scene with no note is never split)", speeds.filter((x) => x === 6).length === 1, speeds.join());
check("B1: the script scene's note was captioned, with the runner stopped", events.includes("note:note b") && noteWhileFrozen);
check("B1: the runner was never stopped in a running phase except for a note", !states.includes("frozen while running without a note"), states.join());
check("scene order: card, then captions at the result", events.join("|") === [
  "card:Model scene", "cap:cap a1", "cap:cap a2", "card:Script scene", "note:note b", "cap:cap b", "card:" + REALDIRS, "cap:" + FINAL_CAPTION].join("|"), events.join("|"));
check("B2: the final table was captioned while the dance still held it", finalSaid && finalWhileHeld);
check("B2: the film ended the held dance with CONT then SIGTERM, and it quit clean", how === "clean" && sig.slice(-2).join() === "CONT,SIGTERM", `${how} ${sig.join()}`);
check("B2: a stopped runner ignores SIGTERM, so CONT had to come first", exited && states.includes("runner exits"));

// ---- N1, F1, G1, G3, F3: the film's whole ending, composed: signal handler + stop() + a second Ctrl-C + cards
function fakeRunner(o: { exitsOnTerm: boolean }) {
  const r = { stopped: true, exited: false, code: null as number | null, calls: [] as string[], term: 0 };
  const rawIo: IO = { ...io, until: async (ok, ms) => { const e = Date.now() + ms; while (!ok()) { if (Date.now() > e) return false; await sleep(10); } return true; },
    status: () => ({ phase: "running" }), freeze: (on) => { r.calls.push(on ? "STOP" : "CONT"); r.stopped = on; } };
  const proc = { exited: () => r.exited, code: () => r.code, kill: (g: string) => {
    r.calls.push(g);
    if (g === "SIGTERM") { r.term++; if (o.exitsOnTerm) (async () => { while (r.stopped) await sleep(5); await sleep(40); r.exited = true; r.code = 1; r.calls.push("teardown done"); })(); }
    if (g === "SIGKILL") { r.exited = true; r.code = null; r.calls.push("killed"); }
  } };
  return { r, rawIo, proc };
}
{
  const { r, rawIo, proc } = fakeRunner({ exitsOnTerm: true });
  const ender = makeEnder(rawIo, proc, { waitMs: 3000 });
  const handlers: Record<string, () => void> = {};
  let exitCode: number | null = null;
  guardSignals({ on: (sig, fn) => { handlers[sig] = fn; } }, () => ender.end(), (c) => { exitCode = c; }, { again: () => ender.hurry() });
  handlers["SIGINT"]!();                 // the signal handler's end ...
  const stopEnd = ender.end();           // ... and TourKit's stop() (finish()) at the same time
  await stopEnd;
  while (exitCode === null) await sleep(10);
  check("G1: the signal handler and stop() together send one SIGTERM (the composition, not guardSignals' own guard)", r.calls.filter((c) => c === "SIGTERM").length === 1, r.calls.join());
  check("N1: Ctrl-C on a stopped runner continues it, terminates it once, and waits for its teardown", r.calls.join() === "CONT,SIGTERM,teardown done", r.calls.join());
  check("N1: the film exits 130 after the teardown", exitCode === 130, String(exitCode));
  check("N1: all three signals are guarded", ["SIGINT", "SIGTERM", "SIGHUP"].every((g) => g in handlers));
  check("N7: an end before the final table is labelled aborted", (await ender.end()) === "aborted");
  check("G3: no hurry when the first end was enough", !ender.wasHurried());
}
{
  const { r, rawIo, proc } = fakeRunner({ exitsOnTerm: false });   // a runner that hangs in its teardown
  const ender = makeEnder(rawIo, proc, { waitMs: 5000 });
  const handlers: Record<string, () => void> = {};
  let exitCode: number | null = null;
  guardSignals({ on: (sig, fn) => { handlers[sig] = fn; } }, () => ender.end(), (c) => { exitCode = c; }, { again: () => ender.hurry() });
  handlers["SIGINT"]!();
  await sleep(100);
  check("G3: the first signal does not kill it", !r.calls.includes("SIGKILL"), r.calls.join());
  handlers["SIGINT"]!();                 // a second Ctrl-C
  while (exitCode === null) await sleep(10);
  check("G3: a second signal while ending SIGKILLs the runner at once, and the first end still finishes", r.calls.join() === "CONT,SIGTERM,SIGKILL,killed" && ender.wasHurried() && exitCode === 130, r.calls.join());
}
{
  const { r, rawIo, proc } = fakeRunner({ exitsOnTerm: false });
  const ender = makeEnder(rawIo, proc, { waitMs: 300 });
  ender.freeze(true);                    // before ending: a card may stop it
  const ending = ender.end();
  ender.freeze(true); ender.freeze(true);   // playScene's next card or caption: refused now
  await ending;
  check("F3: once the dance is being ended, freeze(true) is refused", r.calls.filter((c) => c === "STOP").length === 1, r.calls.join());
  check("F3: freeze(false) still goes through", (ender.freeze(false), r.calls.at(-1) === "CONT"), r.calls.join());
}

// ---- N3 and N2: a missed note is recorded; the first look runs from the end of the note caption
{
  const sc: Scene = { id: "n", title: "T", sub: "x", script: { lead: 0.3, speed: 8 }, note: { match: /the n note/, text: "n" }, caps: [] };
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

// ---- a model scene with a note (the typed yes): 6x, a 1x caption when the note shows, then 6x again
{
  const sc: Scene = { id: "m", title: "T", sub: "x", speed: 6, note: { match: /user types: yes/, text: "yes" }, caps: [] };
  let phase = "running", note = "";
  const sp: number[] = [], ev: string[] = [];
  const io3: IO = { status: () => ({ id: "m", phase, note }), freeze: () => {}, sleep, until: async (ok, ms) => { const e = Date.now() + ms; while (!ok()) { if (Date.now() > e) return false; await sleep(10); } return true; }, logFilled: () => true };
  const ui3: UI = { ...ui, sayNote: async () => { ev.push("note"); }, fast: async (x, fn) => { sp.push(x); ev.push("fast"); return fn(); }, must: () => {} };
  setTimeout(() => { note = "user types: yes"; }, 300);
  setTimeout(() => { phase = "result"; }, 900);
  await runPhase(io3, ui3, sc);
  check("model scene with a note: 6x, then the note captioned at 1x, then 6x again", ev.join() === "fast,note,fast" && sp.every((x) => x === 6), ev.join());
}
process.exit(bad ? 1 : 0);
