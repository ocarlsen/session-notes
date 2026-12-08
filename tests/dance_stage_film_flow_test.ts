// tests/dance_stage_film_flow_test.ts: drives the stage film's live logic (playStageScene, playStageEnd in
// tests/live/dance_film_flow.ts) against a scripted runner: the status file of a stage, where a person presses Enter at
// each card and again when the scene is done. No TourKit, no models. Run: node tests/dance_stage_film_flow_test.ts
// The runner honours SIGSTOP/SIGCONT like the real one: stopped, it reads no key and writes no phase, so an Enter
// pressed during a card waits until the card is over.
import { checkGuardHits, playStageEnd, playStageScene, REALDIRS, type IO, type StageCard, type UI } from "./live/dance_film_flow.ts";

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
let bad = 0;
const check = (name: string, ok: unknown, detail = "") => { console.log(`${ok ? "ok   " : "FAIL "}${name}${ok ? "" : ": " + detail}`); if (!ok) bad++; };

const cards: StageCard[] = [
  { id: "setup", title: "Two agents, one setup", sub: "x" },
  { id: "poem", title: "A poem, one line each", sub: "x" },
];
let st: any = { id: "install", phase: "result", result: "PASS", fail: 0 };
let frozen = false, keys = 0, final = false;
const log: string[] = [];
const tick = async (ms: number) => { const end = Date.now() + ms; while (Date.now() < end || frozen) await sleep(5); };
/** A key waits in the FIFO while the runner is stopped, and is read when it runs again. */
async function readKey(seen: number) { while (keys <= seen || frozen) await sleep(5); return keys; }

async function runner(titleOf: (c: StageCard) => string = (c) => c.title) {
  let seen = 0;
  for (const c of cards) {
    st = { id: c.id, title: titleOf(c), phase: "title", fail: 0, pass: 1 };
    log.push("title:" + c.id);
    await tick(60);
    seen = await readKey(seen);               // the person's Enter at the card
    st = { ...st, phase: "running" };
    log.push("running:" + c.id + (shown.includes(c.id) ? "" : " BEFORE ITS CARD"));
    seen = await readKey(seen);               // the person's Enter at the end of the scene
    st = { ...st, phase: "result", result: "DONE" };
    await tick(40);
  }
  st = { id: "realdirs", title: REALDIRS, phase: "title", fail: 0, pass: 1 };
  await tick(20);
  st = { ...st, phase: "result", result: "PASS" };
  await tick(20);
  st = { id: "done", title: "Finished", phase: "done", fail: 0, pass: 2 };
  final = true;
}

const shown: string[] = [];
const problems: string[] = [];
const events: string[] = [];
let frozenAtCard = true, fastSpans = 0;
const io: IO = {
  status: () => st,
  freeze: (on) => { frozen = on; },
  sleep,
  until: async (ok, ms, every = 20) => {
    const end = Date.now() + ms;
    while (!ok()) { if (Date.now() > end) return false; await sleep(Math.min(every, 20)); }
    return true;
  },
  logFilled: () => true,
};
const ui: UI = {
  real: true,
  chapter: async (t) => { shown.push(cards.find((c) => c.title === t)?.id ?? t); events.push("card:" + t); if (!frozen) frozenAtCard = false; await sleep(120); },
  showPanes: async () => {},
  sayNote: async () => { problems.push("a note caption was said"); },
  pin: async (text) => { problems.push("a caption was pinned: " + text); },
  fast: async (_s, fn) => { fastSpans++; return fn(); },
  must: (ok, what) => { if (!ok) problems.push(what); },
};

// the person: presses Enter 20 ms after each card appears (while the card still plays), and again later
const person = (async () => {
  for (let i = 0; i < cards.length; i++) {
    while (!log.includes("title:" + cards[i]!.id)) await sleep(5);
    await sleep(20); keys++;                  // early: the card is still on screen and the runner stopped
    await sleep(300); keys++;                 // the scene is done
  }
})();
const r = runner();
let n = 0;
for (const c of cards) await playStageScene(io, ui, c, n++ === 0 ? (fn) => ui.fast(6, fn) : undefined);
await playStageEnd(io, ui);
await Promise.all([r, person]);

check("no problems recorded", problems.length === 0, problems.join("; "));
check("each scene's card is shown, in order, with the runner stopped", shown.slice(0, 2).join() === "setup,poem" && frozenAtCard, shown.join());
check("an Enter pressed while a card plays does not start the scene before the card (the runner is stopped)",
  log.every((l) => !l.includes("BEFORE ITS CARD")), log.join());
check("the first card's wait plays through the wrapper it is given, and no other", fastSpans === 1, String(fastSpans));
check("no caption is placed against what is typed or answered", !problems.some((p) => p.includes("caption")));
check("the isolation card comes after the last scene", events.at(-1) === "card:" + REALDIRS, events.join());
check("the table is reached, and nothing says a scene passed", final && st.phase === "done");

// NEGATIVE controls
{
  problems.length = 0; shown.length = 0; log.length = 0; keys = 0; frozen = false;
  st = { id: "install", phase: "result" };
  const r2 = runner((c) => c.title + " (changed)");
  const p2 = (async () => { while (!log.includes("title:setup")) await sleep(5); await sleep(20); keys++; await sleep(300); keys++; })();
  await playStageScene(io, ui, cards[0]!);
  await Promise.all([p2]);
  check("NEGATIVE: a title the runner does not show is a recorded problem naming both", problems.some((p) => p.includes("setup") && p.includes("(changed)")), problems.join("; "));
  const pump = setInterval(() => { keys++; }, 10);  // let the scripted runner finish its remaining scenes
  await r2.catch(() => {});
  clearInterval(pump);
}
{
  problems.length = 0; frozen = false;
  st = { id: "done", title: "Finished", phase: "done", fail: 1, pass: 1 };
  await playStageEnd(io, ui);
  check("NEGATIVE: a stage that ends with a failed row (install or isolation) is a recorded problem", problems.some((p) => p.includes("1 failed")), problems.join("; "));
}
{
  // a guard hit the runner recorded reaches the film as a problem naming the scene, once
  problems.length = 0; frozen = false;
  const io3: IO = { ...io };  // its own report set
  st = { id: "poem", title: "A poem, one line each", phase: "result", result: "DONE", fail: 0, guard_hits: 1, guard_scenes: ["poem"] };
  checkGuardHits(io3, ui, "poem");
  checkGuardHits(io3, ui);
  check("a guard hit in a scene is a recorded problem naming the scene, reported once",
    problems.length === 1 && problems[0]!.startsWith("poem:") && problems[0]!.includes("retake"), problems.join("; "));
  problems.length = 0;
  st = { ...st, id: "done", phase: "done", guard_scenes: ["poem", "install"] };
  checkGuardHits(io3, ui);
  check("a later hit in another scene is reported at the end, the first not again",
    problems.length === 1 && problems[0]!.startsWith("install:"), problems.join("; "));
  problems.length = 0;
  st = { id: "done", title: "Finished", phase: "done", fail: 0, pass: 2 };
  checkGuardHits({ ...io }, ui);
  check("NEGATIVE: a stage with no hit records nothing", problems.length === 0, problems.join("; "));
  problems.length = 0; frozen = false;
  st = { id: "done", title: "Finished", phase: "done", fail: 0, pass: 2, guard_hits: 1, guard_scenes: ["guard"] };
  await playStageEnd({ ...io }, ui);
  check("playStageEnd reports a hit left in the status file", problems.some((p) => p.startsWith("guard:")), problems.join("; "));
}
process.exit(bad ? 1 : 0);
