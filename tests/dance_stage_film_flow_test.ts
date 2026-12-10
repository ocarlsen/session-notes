// tests/dance_stage_film_flow_test.ts: drives the stage film's live logic (playStageScene, playStageEnd in
// tests/live/dance_film_flow.ts) against a scripted runner: the status file of a stage, where a person presses Enter at
// each card and again when the scene is done. No TourKit, no models. Run: node tests/dance_stage_film_flow_test.ts
// The runner honours SIGSTOP/SIGCONT like the real one: stopped, it reads no key and writes no phase, so an Enter
// pressed during a card waits until the card is over.
import { checkGuardHits, playStageEnd, playStageScene, REALDIRS, stillSig, STAGE_IDLE, SETTLE_MS, watchLive, type IdleRule, type IO, type StageCard, type UI } from "./live/dance_film_flow.ts";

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

// ---- the idle rule: the agents' still time is sped up and badged, the viewer's still time is cut, whatever moves stays 1x
{
  const rule: IdleRule = { stillMs: 120, fastSpeed: 6, pollMs: 10, maxAgeMs: 300, sceneMs: 4000 };
  type Span = { kind: "fast" | "cut"; speed?: number; from: number; to: number };
  let spans: Span[] = [], t0 = Date.now();
  let screen = "claude idle | codex idle", status: any = { id: "poem", phase: "running" }, over = false;
  const now = () => Date.now() - t0;
  /** The real runner stamps every reading (`agents_busy_at`, seconds): a status without its own stamp is read as fresh now. */
  const io4: IO = { ...io, status: () => ({ agents_busy_at: Date.now() / 1000, ...status }), until: async (ok, ms, every = 10) => { const end = Date.now() + ms; while (!ok()) { if (Date.now() > end) return false; await sleep(every); } return true; } };
  const record = (kind: "fast" | "cut", speed?: number) => async <T>(fn: () => Promise<T>) => { const from = now(); try { return await fn(); } finally { spans.push({ kind, speed, from, to: now() }); } };
  const ui4: UI = { ...ui, screen: () => screen, fast: (speed, fn) => record("fast", speed)(fn), cut: (fn) => record("cut")(fn) };
  const reset = () => { spans = []; t0 = Date.now(); screen = "claude idle | codex idle"; status = { id: "poem", phase: "running" }; over = false; };
  /** Runs watchLive while `script` drives the screen and the status; returns once both are done. */
  const play = async (script: () => Promise<void>) => {
    reset(); const w = watchLive(io4, ui4, () => over, rule); await script(); over = true;
    // a window must end within a few polls of the scene's result: never wait out the scene's own timeout
    if (await Promise.race([w, sleep(600).then(() => "hung")]) === "hung") { check("watchLive returns within a few polls of the scene's end", false, JSON.stringify(spans)); process.exit(1); }
    return w;
  };
  const d = (t: number) => t.toFixed(0);

  // stillSig: what moves on its own is not a change; typing and answers are
  const a = "left half | right half\n* Thinking (12s \u00b7 esc to interrupt) \u2502 codex waits\nbox: ";
  check("stillSig: a thinking agent's timer and spinner are not a change",
    stillSig(a) === stillSig(a.replace("12s", "13s").replace("*", "+").replace("Thinking", "Thinking.")), stillSig(a));
  check("stillSig: the OTHER half of the row with the hint still counts (the divider keeps it)",
    stillSig(a) !== stillSig(a.replace("codex waits", "codex answered")));
  check("stillSig: a tool's own timer is not a change", stillSig("Running... (12s)") === stillSig("Running... (1m 05s)"));
  check("stillSig: typing is a change", stillSig(a) !== stillSig(a + "h"));
  check("stillSig: an answer arriving is a change", stillSig(a) !== stillSig(a + "\nThe poem is done."));

  // A: both agents busy and the screen still: the agents' time, sped up and badged
  await play(async () => { status.agents_busy = true; await sleep(450); screen = "an answer"; await sleep(60); });
  check("busy still stretch: ONE badged fast span at the set speed, no cut",
    spans.length === 1 && spans[0]!.kind === "fast" && spans[0]!.speed === rule.fastSpeed, JSON.stringify(spans));
  check("...it opens only after the screen has been still for stillMs, and closes when the screen changes",
    spans[0]!.from >= rule.stillMs - 15 && spans[0]!.to >= 440 && spans[0]!.to <= 560, JSON.stringify(spans));

  // B: both idle at their prompts, nothing coming, screen still: the viewer's time, cut with no badge
  await play(async () => { status.agents_busy = false; await sleep(450); screen = "typing"; await sleep(60); });
  check("idle-both still stretch: ONE cut and no fast span (no badge)", spans.length === 1 && spans[0]!.kind === "cut" && spans[0]!.speed === undefined, JSON.stringify(spans));
  check("...it ends the moment the viewer types", spans[0]!.to >= 440 && spans[0]!.to <= 560, JSON.stringify(spans));

  // C: a screen that keeps changing stays 1x, busy or not
  for (const busy of [true, false]) {
    await play(async () => { status.agents_busy = busy; for (let i = 0; i < 25; i++) { screen = "typed " + i; await sleep(40); } });
    check(`a changing screen stays 1x (agents_busy ${busy}): no span at all`, spans.length === 0, JSON.stringify(spans));
  }

  // D: a stretch that turns busy mid-way splits into a cut, then a fast span, with no gap and no overlap
  await play(async () => { status.agents_busy = false; await sleep(400); status.agents_busy = true; await sleep(300); screen = "reply"; await sleep(60); });
  check("a stretch that turns busy mid-way is a cut, then a fast span",
    spans.length === 2 && spans[0]!.kind === "cut" && spans[1]!.kind === "fast", JSON.stringify(spans));
  check("...the second starts the moment the first ends (no 1x gap, the screen is still still), and they do not overlap",
    spans[1]!.from >= spans[0]!.to && spans[1]!.from - spans[0]!.to <= 40, JSON.stringify(spans));
  check("...the flip is read at the moment it happens, not at the next stretch", spans[0]!.to >= 390 && spans[0]!.to <= 480, JSON.stringify(spans));
  await play(async () => { status.agents_busy = true; await sleep(400); status.agents_busy = false; await sleep(300); screen = "typing"; await sleep(60); });
  check("and a stretch that goes idle mid-way is a fast span, then a cut", spans.length === 2 && spans[0]!.kind === "fast" && spans[1]!.kind === "cut", JSON.stringify(spans));

  // a reading the runner stopped refreshing is never cut on: a paused runner, a stale stamp, no stamp at all
  await play(async () => { status.agents_busy = false; status.paused = true; await sleep(400); screen = "typing"; await sleep(60); });
  check("NEGATIVE: a paused runner's last word (false) is never a cut; the stretch is sped up and badged",
    spans.length === 1 && spans[0]!.kind === "fast", JSON.stringify(spans));
  await play(async () => { status.agents_busy = false; status.agents_busy_at = Date.now() / 1000 - 60; await sleep(400); screen = "typing"; await sleep(60); });
  check("NEGATIVE: a reading a minute old is never a cut", spans.length === 1 && spans[0]!.kind === "fast", JSON.stringify(spans));
  await play(async () => { status.agents_busy = false; await sleep(300); status.agents_busy_at = Date.now() / 1000; await sleep(150); status.agents_busy_at = Date.now() / 1000 - 5; await sleep(300); screen = "typing"; await sleep(60); });
  check("a reading that goes stale mid-stretch ends the cut and the rest is badged (a cut, then a fast span)",
    spans.length === 2 && spans[0]!.kind === "cut" && spans[1]!.kind === "fast", JSON.stringify(spans));
  {
    reset(); let n = 0;
    const noStamp: IO = { ...io4, status: () => ({ id: "poem", phase: "running", agents_busy: false }) };
    over = false;
    const w = watchLive(noStamp, ui4, () => over, rule); await sleep(400); screen = "x"; await sleep(60); over = true; await w; n = spans.length;
    check("NEGATIVE: a runner that writes no stamp (an older one) is never cut", n === 1 && spans[0]!.kind === "fast", JSON.stringify(spans));
  }

  // F: nothing says the agents are idle: never a cut (sped up and badged instead)
  for (const v of [undefined, null]) {
    await play(async () => { if (v === null) status.agents_busy = null; await sleep(350); screen = "x"; await sleep(60); });
    check(`NEGATIVE: agents_busy ${v === null ? "null (unknown)" : "absent"} is never a cut`, spans.length === 1 && spans[0]!.kind === "fast", JSON.stringify(spans));
  }
  // a still stretch shorter than stillMs is not a span
  await play(async () => { status.agents_busy = false; await sleep(70); screen = "x"; await sleep(70); screen = "y"; await sleep(70); });
  check("NEGATIVE: a pause shorter than stillMs is left alone", spans.length === 0, JSON.stringify(spans));

  // E: the scene's result and the next card are never inside a span
  {
    reset();
    const chapters: { at: number; title: string }[] = [];
    const sc2: StageCard[] = [{ id: "poem", title: "A poem, one line each", sub: "x" }, { id: "guard", title: "The guard says no", sub: "x" }];
    status = { id: "poem", title: sc2[0]!.title, phase: "title", agents_busy: null };  // what the runner writes at a title before it has looked
    const ui5: UI = { ...ui4, chapter: async (title) => { chapters.push({ at: now(), title }); await sleep(30); } };
    const resultAt: number[] = [], runningAt: number[] = [];
    const runner2 = (async () => {                       // stopped (SIGSTOP) while a card plays, like the real runner
      await tick(300);                                   // the title: the film reads it within one poll and stops the runner
      status = { ...status, agents_busy: false };        // the runner looks while it waits for the first Enter: both agents at their prompts
      await tick(450);                                   // the viewer reads the prompt card: a still stretch, both idle, in the TITLE wait
      runningAt.push(now()); status = { ...status, phase: "running" };
      await tick(300);                                   // a still stretch, both idle, running when the scene ends
      resultAt.push(now()); status = { ...status, phase: "result" };
      await tick(80);
      status = { id: "guard", title: sc2[1]!.title, phase: "title", agents_busy: true };
      await tick(300);
      status = { ...status, phase: "running" };
      await tick(500);                                   // a still stretch, agents busy: fast, running when the scene ends
      resultAt.push(now()); status = { ...status, phase: "result" };
    })();
    // a span that outlives its scene must fail the test by name, never wait out the real 1 h and 2 h timeouts
    const watchdog = setTimeout(() => { check("two scenes play through within a few seconds (no span outlives its scene's result)", false, JSON.stringify(spans)); process.exit(1); }, 6000);
    for (const c of sc2) await playStageScene(io4, ui5, c, undefined, rule);
    await runner2;
    clearTimeout(watchdog);
    const cardAt = chapters.map((c) => c.at);
    check("each scene's card is shown once", chapters.length === 2 && chapters[0]!.title === sc2[0]!.title, JSON.stringify(chapters));
    const last = spans.length - 1;
    check("the viewer's wait at a title is a cut too (the runner writes its reading there)",
      spans.some((sp) => sp.kind === "cut" && sp.from < runningAt[0]! && sp.to > runningAt[0]! - 10), JSON.stringify({ spans, runningAt }));
    check("a span that is running when a scene ends closes within a poll of the result (never holds it)",
      spans[last]!.to >= resultAt[1]! - 5 && spans[last]!.to <= resultAt[1]! + 60 && spans.some((sp) => sp.to >= resultAt[0]! - 5 && sp.to <= resultAt[0]! + 60),
      JSON.stringify({ spans, resultAt }));
    check("no span holds a card: the first scene's spans are over before the second card starts, and none starts before the first window",
      spans.filter((sp) => sp.to <= resultAt[0]! + 60).every((sp) => sp.to <= cardAt[1]!) && spans[0]!.from >= cardAt[0]!, JSON.stringify({ spans, cardAt }));
    check("the first scene: sped up while the runner had not looked yet (unknown), then cut once both agents read idle; the second's (agents busy) was sped up",
      spans.filter((sp) => sp.to <= resultAt[0]! + 60).map((sp) => sp.kind).join() === "fast,cut" && spans[last]!.kind === "fast", JSON.stringify(spans));
  }
  check("the defaults: a still stretch is 1 s (TourKit keeps 0.5 s of a cut: about 1.5 s survives), the agents' time plays at 6x", STAGE_IDLE.stillMs === 1000 && STAGE_IDLE.fastSpeed === 6);
  // the window stays a plain wait when the UI cannot say what is on screen (an older UI): no spans, same result
  {
    reset();
    let n = 0;
    const plain: UI = { ...ui, fast: async (_s, fn) => { n++; return fn(); } };
    status = { id: "poem", title: "A poem, one line each", phase: "title" };
    const go = (async () => { await sleep(30); status = { ...status, phase: "running" }; await sleep(300); status = { ...status, phase: "result" }; })();
    await playStageScene(io4, plain, { id: "poem", title: "A poem, one line each", sub: "x" }, undefined, rule);
    await go;
    check("a UI with no screen or cut plays the window as a plain wait (no span)", n === 0 && spans.length === 0, String(n));
  }
}

// ---- H: the poem's first bus_nudge wake line gets one caption, anchored to the line, never inside a span
{
  const rule: IdleRule = { stillMs: 100, fastSpeed: 6, pollMs: 10, maxAgeMs: 300, sceneMs: 4000 };
  const wake = { at: /\[bus-nudge\] You have/, text: "bus_nudge wakes the agent" };
  let screen = "claude idle | codex idle", over = false, inSpan = 0;
  const said: { side: string; inSpan: number; frozen: boolean }[] = [];
  const ioW: IO = { ...io, status: () => ({ id: "poem", phase: "running", agents_busy: true, agents_busy_at: Date.now() / 1000 }),
    freeze: (on) => { frozen = on; }, until: async (ok, ms, every = 10) => { const end = Date.now() + ms; while (!ok()) { if (Date.now() > end) return false; await sleep(every); } return true; } };
  const span = async <T>(fn: () => Promise<T>) => { inSpan++; try { return await fn(); } finally { inSpan--; } };
  const uiW: UI = { ...ui, screen: () => screen, fast: (_s, fn) => span(fn), cut: (fn) => span(fn),
    shows: (at, side) => (side === "codex" ? at.test(screen.split("|")[1] ?? "") : at.test(screen.split("|")[0] ?? "")),
    sayAt: async (say) => { said.push({ side: say.side, inSpan, frozen }); } };
  frozen = false;
  const w = watchLive(ioW, uiW, () => over, rule, wake);
  await sleep(400);  // a still screen: the fast span is running
  screen = "claude idle | [bus-nudge] You have mail";
  await sleep(200);
  screen = "claude idle | [bus-nudge] You have mail, again";
  await sleep(200);
  over = true; await w;
  check("H: the wake line is captioned once, on the side it showed, with the runner stopped and outside any span",
    said.length === 1 && said[0]!.side === "codex" && said[0]!.inSpan === 0 && said[0]!.frozen === true, JSON.stringify(said));
  said.length = 0; over = false; screen = "claude idle | codex idle"; frozen = false;
  const w2 = watchLive(ioW, uiW, () => over, rule, wake);
  await sleep(400); over = true; await w2;
  check("H: NEGATIVE control, no wake line on screen, no caption", said.length === 0, JSON.stringify(said));
  said.length = 0; over = false; screen = "[bus-nudge] You have mail | codex idle";
  const w3 = watchLive(ioW, uiW, () => over, rule, undefined);
  await sleep(300); over = true; await w3;
  check("H: a card with no wake caption says nothing about a wake line", said.length === 0, JSON.stringify(said));
}

// ---- I: the wake caption waits for the screen to settle (TourKit fails a caption whose target moved while shown)
{
  const rule: IdleRule = { stillMs: 100, fastSpeed: 6, pollMs: 10, maxAgeMs: 300, sceneMs: 6000 };
  const wake = { at: /\[bus-nudge\] You have/, text: "bus_nudge wakes the agent" };
  let screen = "claude idle | codex idle", over = false, lastChange = 0, saidAt = 0, saidScreen = "";
  const ioW: IO = { ...io, status: () => ({ id: "poem", phase: "running", agents_busy: true, agents_busy_at: Date.now() / 1000 }),
    freeze: () => {}, until: async (ok, ms, every = 10) => { const end = Date.now() + ms; while (!ok()) { if (Date.now() > end) return false; await sleep(every); } return true; } };
  const uiW: UI = { ...ui, screen: () => screen, fast: (_s, fn) => fn(), cut: (fn) => fn(),
    shows: (at, side) => side === "codex" && at.test(screen.split("|")[1] ?? ""),
    sayAt: async () => { saidAt = Date.now(); saidScreen = screen; over = true; } };
  const w = watchLive(ioW, uiW, () => over, rule, wake);
  await sleep(200);
  for (let i = 0; i < 12; i++) { screen = "claude idle | [bus-nudge] You have mail " + "x".repeat(i); lastChange = Date.now(); await sleep(100); }
  await w;
  check("I: the wake caption is not said while the screen is still moving, only after it held still SETTLE_MS",
    saidAt > 0 && saidAt - lastChange >= SETTLE_MS - 150 && saidScreen === screen, JSON.stringify({ gap: saidAt - lastChange, SETTLE_MS }));
}

// ---- I2: the wake caption also waits for its target's ROW to hold still; a row that never does is skipped and logged
{
  const rule: IdleRule = { stillMs: 100, fastSpeed: 6, pollMs: 10, maxAgeMs: 300, sceneMs: 6000, rowStableMs: 300, rowMaxMs: 1500 };
  const wake = { at: /\[bus-nudge\] You have/, text: "bus_nudge wakes the agent" };
  const run = async (moving: boolean) => {
    let row = 36, over = false, saidAt = 0, saidRow = -1, lastMove = 0;
    const ioW: IO = { ...io, status: () => ({ id: "poem", phase: "running", agents_busy: true, agents_busy_at: Date.now() / 1000 }),
      freeze: () => {}, until: async (ok, ms, every = 10) => { const end = Date.now() + ms; while (!ok()) { if (Date.now() > end) return false; await sleep(every); } return true; } };
    const uiW: UI = { ...ui, screen: () => "codex idle | still", fast: (_s, fn) => fn(), cut: (fn) => fn(),
      shows: (at, side) => side === "codex" && at.test("[bus-nudge] You have mail"),
      rowOf: () => row,
      sayAt: async () => { saidAt = Date.now(); saidRow = row; over = true; } };
    const w = watchLive(ioW, uiW, () => over, rule, wake);
    const mover = (async () => { for (let i = 0; i < (moving ? 40 : 3); i++) { await sleep(60); if (moving || i < 3) { row -= 1; lastMove = Date.now(); } } })();
    if (moving) { await mover; over = true; } else { await mover; }
    await w;
    return { saidAt, saidRow, lastMove };
  };
  const settled = await run(false);
  check("I2: a moving target is not captioned until its row has held still, then it is said on the settled row",
    settled.saidAt > 0 && settled.saidAt - settled.lastMove >= 250 && settled.saidRow === 33, JSON.stringify(settled));
  const drifting = await run(true);
  check("I2: NEGATIVE control, a target that never holds still within the bound is skipped, not shown drifting", drifting.saidAt === 0, JSON.stringify(drifting));
}

// ---- J: Codex's and Claude's animated welcome art does not make a still screen read as moving
{
  const logoA = "\u2590\u259b\u2588\u2588\u2588\u259c\u258c  Claude Code v2\n\u2819\u2839\u28b8 OpenAI Codex\n$ ready";
  const logoB = "\u259d\u259c\u2588\u2588\u2588\u259b\u2598  Claude Code v2\n\u28f4\u28e6\u28c4 OpenAI Codex\n$ ready";
  check("J: two screens that differ only in the welcome art have one stillSig", stillSig(logoA) === stillSig(logoB), stillSig(logoA) + " | " + stillSig(logoB));
  check("J: NEGATIVE control, a change in text is still a change", stillSig(logoA) !== stillSig(logoB.replace("ready", "done")));
}

// ---- K: a replay modelled on take 5's spans: no stretch of 1x still survives past the limit
{
  // 1 s ticks: [seconds, agents_busy, screen]. Take 5: a still shell read None (sped up, never cut), the title waits, an idle result.
  const rule: IdleRule = { stillMs: 100, fastSpeed: 6, pollMs: 10, maxAgeMs: 300, sceneMs: 20000 };
  const script: [number, boolean | null, string][] = [
    [600, null, "$ \n"],                    // a booting/blank stage shell: unknown, sped up
    [600, false, "$ \n"],                   // two shells at rest (runner says False): cut
    [400, true, "claude working \u2590\u2588\u258c a"], // an agent working, screen changing then still: sped up
    [600, true, "claude working \u2590\u2588\u258c a"],
    [600, false, "answer shown\n$ \n"],     // idle after an answer: cut
  ];
  let screen = "", busy: boolean | null = null, over = false;
  const spans: { kind: string; from: number; to: number }[] = [];
  const t0 = Date.now();
  const io2: IO = { ...io, status: () => ({ id: "x", phase: "running", agents_busy: busy, agents_busy_at: Date.now() / 1000 }),
    freeze: () => {}, until: async (ok, ms, every = 10) => { const end = Date.now() + ms; while (!ok()) { if (Date.now() > end) return false; await sleep(every); } return true; } };
  const span = (kind: string) => async (fn: () => Promise<any>) => { const from = Date.now() - t0; try { return await fn(); } finally { spans.push({ kind, from, to: Date.now() - t0 }); } };
  const ui2: UI = { ...ui, screen: () => screen, fast: (_s, fn) => span("fast")(fn), cut: (fn) => span("cut")(fn), shows: () => false };
  const w = watchLive(io2, ui2, () => over, rule);
  const marks: [number, number][] = [];  // [start, end] of each constant-screen, nobody-working stretch the script plays
  for (const [ms, b, scr] of script) { const at = Date.now() - t0; busy = b; screen = scr; await sleep(ms); marks.push([at, Date.now() - t0]); }
  over = true; await w;
  // every viewer-time stretch (busy false) longer than the limit must lie mostly inside a cut span (what is left is the kept tail)
  const LIMIT = 250;  // stillMs 100 plus the kept tail and a poll, scaled down from the real 1 s + 0.5 s
  const left = (from: number, to: number) => { let rest = to - from; for (const sp of spans.filter((x) => x.kind === "cut")) rest -= Math.max(0, Math.min(to, sp.to) - Math.max(from, sp.from)); return rest; };
  const viewerStretches = marks.filter((_, i) => script[i]![1] === false);
  check("K: every stretch of the viewer's still time is cut, and the 1x rest is under the limit",
    viewerStretches.length === 2 && viewerStretches.every(([a, b]) => left(a, b) <= LIMIT) && spans.some((sp) => sp.kind === "cut"), JSON.stringify({ spans, marks }));
  check("K: the unknown and busy stretches are sped up, never cut", spans.filter((sp) => sp.kind === "fast").length >= 1);
}

// ---- L: an autotype scene ends with no result phase: the film moves on when the runner has gone to the next step
{
  const rule: IdleRule = { stillMs: 100, fastSpeed: 6, pollMs: 10, maxAgeMs: 300, sceneMs: 6000 };
  st = { id: "setup", title: "Two agents, one setup", phase: "title", fail: 0, pass: 1 };
  frozen = false;
  setTimeout(() => { st = { ...st, phase: "running" }; }, 100);
  const sc: StageCard = { id: "setup", title: "Two agents, one setup", sub: "x" };
  shown.length = 0;
  setTimeout(() => { st = { id: "memory", title: "t", phase: "title", fail: 0, pass: 1 }; }, 300);  // straight to the next title, no `result`
  const done = await Promise.race([playStageScene(io, ui, sc, undefined, rule).then(() => true), sleep(3000).then(() => false)]);
  check("L: a scene whose runner moves on without writing a result still ends", done === true);
}

// ---- M: bubbles on agent output are said once, when their anchor shows, and a missing anchor is not a failure
{
  const rule: IdleRule = { stillMs: 100, fastSpeed: 6, pollMs: 10, maxAgeMs: 300, sceneMs: 6000 };
  let screen = "claude idle | codex idle", over = false;
  const said: string[] = [];
  const ioM: IO = { ...io, status: () => ({ id: "p", phase: "running", agents_busy: true, agents_busy_at: Date.now() / 1000 }), freeze: () => {},
    until: async (ok, ms, every = 10) => { const end = Date.now() + ms; while (!ok()) { if (Date.now() > end) return false; await sleep(every); } return true; } };
  const uiM: UI = { ...ui, screen: () => screen, fast: (_s, fn) => fn(), cut: (fn) => fn(),
    shows: (at, side, after) => { const half = screen.split("|")[side === "claude" ? 0 : 1] ?? ""; return at.test(half) && (!after || true); },
    sayAt: async (s) => { said.push(`${s.side}:${s.text}`); } };
  const bubbles = [{ text: "codex saves", side: "codex" as const, at: /\$reflect/ }, { text: "never shown", side: "claude" as const, at: /NEVERSHOWN/ }];
  const w = watchLive(ioM, uiM, () => over, rule, undefined, bubbles);
  await sleep(150); screen = "claude idle | $reflect now"; await sleep(1500); over = true; await w;
  check("M: a bubble is said once, on its side, when its anchor shows; one that never shows says nothing", said.join() === "codex:codex saves", said.join());
}

// ---- N: the film arrives after the autotype runner already left the title: the card is still played, with the runner stopped
{
  st = { id: "setup", title: "Two agents, one setup", phase: "running", fail: 0, pass: 1 };
  frozen = false; shown.length = 0;
  const calls: string[] = [];
  const uiN: UI = { ...ui, chapter: async (t) => { calls.push("chapter:" + t + ":frozen=" + frozen); } };
  setTimeout(() => { st = { ...st, phase: "result", result: "DONE" }; }, 200);
  const sc: StageCard = { id: "setup", title: "Two agents, one setup", sub: "x" };
  const rule: IdleRule = { stillMs: 100, fastSpeed: 6, pollMs: 10, maxAgeMs: 300, sceneMs: 6000 };
  const done = await Promise.race([playStageScene(io, uiN, sc, undefined, rule).then(() => true), sleep(3000).then(() => false)]);
  check("N: a runner already past its title (running, same id) still gets its card, played with the runner stopped", done && calls.length === 1 && calls[0]!.endsWith("frozen=true"), JSON.stringify(calls));
}

// ---- O: the storyboard's bubbles on typed lines come from the card: the boot question's frame covers both rows, the hello line has its bubble
{
  const film = await import("./live/dance_stage_film.ts");
  const { readFileSync } = await import("node:fs");
  const cardText = readFileSync(new URL("./live/dance_stage_card.txt", import.meta.url), "utf8");
  const lines = film.cardLines(cardText);
  const q = lines["Two agents, one setup"]!.find((l) => l.pane === "claude" && /first heading/.test(l.text))!.text;
  // the agent's TUI breaks the question into rows at its width; try several widths, as the two agents differ
  const wrap = (text: string, w: number) => { const rows: string[] = []; let cur = ""; for (const wd of text.split(" ")) { if ((cur + " " + wd).trim().length > w) { rows.push(cur); cur = wd; } else cur = (cur + " " + wd).trim(); } rows.push(cur); return rows; };
  const boot = film.CARDS.find((c) => c.id === "setup")!.bubbles!;
  const two = [70, 76, 82].every((w) => {
    const rows = wrap(q, w);
    return rows.length >= 2 && boot.length === 2 && boot.every((b) => b.to && b.at.test(rows[0]!) && !b.to.test(rows[0]!) && b.to.test(rows[rows.length - 1]!) && !b.at.test(rows[rows.length - 1]!) && b.place === "below");
  });
  check("O: the boot bubbles frame from the question's first row through its LAST row (a `to` that matches the tail and not the first row), bubble below", two, JSON.stringify(boot.map((b) => [String(b.at), String(b.to), b.place])));
  check("O: NEGATIVE control, a `to` made from the question's first words would match its first row", film.headOf(q, 3).test(wrap(q, 76)[0]!));
  const hello = lines["One memory, both agents"]!.find((l) => l.pane === "claude")!.text;
  const hb = film.CARDS.find((c) => c.id === "memory")!.bubbles!.find((b) => b.text === "Claude writes a hello world program.");
  check("O: the memory card has the requested bubble on Claude's hello world line, anchored to the card's own line",
    !!hb && hb.side === "claude" && hello === "Write hello_world.py that prints a greeting, run it, and commit it." && hb.at.test(hello) && !hb.at.test("Write a test for the hello_world.py"),
    JSON.stringify(hb));
}

// ---- P: a bubble with a `to` is said only once the later row shows too
{
  const rule: IdleRule = { stillMs: 100, fastSpeed: 6, pollMs: 10, maxAgeMs: 300, sceneMs: 6000 };
  let rows = ["What is the first heading"], over = false, said = 0, sawBoth = false;
  const ioW: IO = { ...io, status: () => ({ id: "setup", phase: "running", agents_busy: true, agents_busy_at: Date.now() / 1000 }), freeze: () => {},
    until: async (ok, ms, every = 10) => { const end = Date.now() + ms; while (!ok()) { if (Date.now() > end) return false; await sleep(every); } return true; } };
  const uiW: UI = { ...ui, screen: () => rows.join("\n"), fast: (_s, fn) => fn(), cut: (fn) => fn(),
    shows: (at, side, after) => { if (side !== "claude") return false; const i = after ? rows.map((r) => after.test(r)).lastIndexOf(true) : -1; return (after && i < 0) ? false : rows.slice(i + 1).some((r) => at.test(r)); },
    sayAt: async () => { said++; sawBoth = rows.length === 2; over = true; } };
  const w = watchLive(ioW, uiW, () => over, rule, undefined, [{ side: "claude", at: /first heading/, to: /anything/, text: "b" }]);
  await sleep(400);
  const before = said;
  rows = ["What is the first heading", "without running anything."];
  await w;
  check("P: a bubble with `to` waits for the later row, then is said once", before === 0 && said === 1 && sawBoth, JSON.stringify({ before, said, sawBoth }));
}
process.exit(bad ? 1 : 0);
