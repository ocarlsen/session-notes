// tests/dance_film_flow_test.ts: drives the dance film's live logic (tests/live/dance_film_flow.ts) against a
// scripted runner: a status.json sequence title -> running -> result for each scene, a quick isolation step,
// then `done` HELD until the film ends it. Run: node tests/dance_film_flow_test.ts (no TourKit, no models).
// The runner honours SIGSTOP/SIGCONT/SIGTERM like the real one: stopped it makes no progress and ignores
// SIGTERM, and it writes `running` only some time after it wakes from its title hold.
import { dividerCol, endDance, FINAL_CAPTION, guardSignals, halfCols, makeEnder, makeUi, once, parseScan, playFinish, playScene, rowsIn, runPhase, REALDIRS, withScan, type IO, type Say, type Scene, type Side, type UI } from "./live/dance_film_flow.ts";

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
      check("N2: the 8x span starts a full lead after the note caption ended", fastAt - noteEnd >= 280, `${fastAt - noteEnd} ms`);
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

// ---- captions that fire when their subject shows (says): a scripted scene whose screen gains lines at set times
type Rig = { events: string[]; problems: string[]; frozenAtSay: boolean[]; fastAtSay: boolean[]; phaseAtSay: string[]; spans: number; frozenAtEnd: boolean };
async function rigScene(says: Say[], shows: Record<string, number>, runMs: number, extra: Partial<Scene> = {}): Promise<Rig> {
  const sc: Scene = { id: "t", title: "Trig scene", sub: "x", speed: 6, says, caps: [], ...extra };
  const r: Rig = { events: [], problems: [], frozenAtSay: [], fastAtSay: [], phaseAtSay: [], spans: 0, frozenAtEnd: false };
  let phase = "title", frozen2 = false, inFast = false, t0 = 0;
  const tick2 = async (ms: number) => { const end = Date.now() + ms; while (Date.now() < end || frozen2) await sleep(5); };
  const run = (async () => {
    await tick2(40); phase = "running"; t0 = Date.now();
    await tick2(runMs);
    phase = "result"; await tick2(40);
  })();
  const key = (at: RegExp, side: Side) => `${side}:${at.source}`;
  const io2: IO = {
    status: () => ({ id: sc.id, title: sc.title, phase, result: "PASS" }),
    freeze: (on) => { frozen2 = on; },
    sleep,
    until: async (ok, ms, every = 20) => { const e = Date.now() + ms; while (!ok()) { if (Date.now() > e) return false; await sleep(Math.min(every, 20)); } return true; },
    logFilled: () => true,
  };
  const ui2: UI = {
    real: true, chapter: async () => {}, showPanes: async () => {}, sayNote: async () => {},
    pin: async () => {},
    shows: (at, side) => { const k = key(at, side); return k in shows && phase !== "title" && (shows[k]! < 0 ? phase === "result" : Date.now() - t0 >= shows[k]!); },
    sayAt: async (x) => { r.events.push(x.text); r.frozenAtSay.push(frozen2); r.fastAtSay.push(inFast); r.phaseAtSay.push(phase); await sleep(30); },
    fast: async (_s, fn) => { r.spans++; inFast = true; try { return await fn(); } finally { inFast = false; } },
    must: (ok, what) => { if (!ok) r.problems.push(what); },
  };
  await playScene(io2, ui2, sc);
  r.frozenAtEnd = frozen2;
  await run;
  return r;
}
const sayA: Say = { text: "say A", side: "claude", at: /prompt A/ };
const sayB: Say = { text: "say B", side: "codex", at: /prompt B/ };
{
  const r = await rigScene([sayA, sayB], { "claude:prompt A": 300, "codex:prompt B": 900 }, 1600);
  check("says: both captions fire, in their listed order", r.events.join() === "say A,say B", r.events.join());
  check("says: each caption plays with the runner stopped, and at 1x (outside any fast span)", r.frozenAtSay.every(Boolean) && r.fastAtSay.every((x) => !x), `${r.frozenAtSay} ${r.fastAtSay}`);
  check("says: the scene plays at speed before, between and after them (a new span each time)", r.spans >= 3, String(r.spans));
  check("says: the runner is stopped only as the caption is said, and it ends the scene running", !r.frozenAtEnd && r.problems.length === 0, r.problems.join("; "));
}
{
  const r = await rigScene([sayA, sayB], { "codex:prompt B": 200 }, 800);
  check("says: a caption that never appears is a failure that names it", r.problems.length === 1 && /say A/.test(r.problems[0]!) && /never found its target/.test(r.problems[0]!), r.problems.join("; "));
  check("says: they fire in their listed order, so one that shows early waits behind the missing one (it is said on the held result)",
    r.events.join() === "say B" && r.frozenAtSay[0] === true && r.problems.length === 1, `${r.events} ${r.frozenAtSay}`);
}
{
  const r = await rigScene([{ ...sayA, optional: true }, sayB], { "codex:prompt B": 200 }, 800);
  check("says: an optional caption never seen is no failure and does not block the next one",
    r.problems.length === 0 && r.events.join() === "say B" && r.fastAtSay[0] === false, `${r.problems} ${r.events}`);
  check("says: F3: the optional skip lets the next caption fire while the scene is still running, not only on the held result",
    r.phaseAtSay[0] === "running" && r.spans >= 2, `${r.phaseAtSay} ${r.spans}`);
}
{
  const r = await rigScene([sayA], { "claude:prompt A": -1 }, 400);   // -1: on screen only once the result phase is reached
  check("says: a target that only shows once the scene ended is captioned on the held result, runner stopped",
    r.events.join() === "say A" && r.frozenAtSay[0] === true && r.problems.length === 0, `${r.events} ${r.problems}`);
}
{
  const r = await rigScene([sayA], { "codex:prompt A": 100 }, 400);
  check("says: a target on the other side does not count (the side is part of the target)", r.problems.length === 1 && r.events.length === 0, `${r.events} ${r.problems}`);
}

// ---- F4: the screen guard scans during a caption, and a hit ends it
{
  const mk = (hits: string[][]) => { let n = 0; const calls: number[] = []; const scan = async () => { calls.push(Date.now()); return hits[Math.min(n++, hits.length - 1)]!; }; return { scan, calls }; };
  const base = { ...io, scan: undefined } as IO;
  let ended = false;
  const clean = mk([[]]);
  await withScan({ ...base, scan: clean.scan }, async () => { await sleep(350); ended = true; }, 100);
  check("F4: a caption of 350 ms is scanned about every 100 ms while it plays, and once more at its end", ended && clean.calls.length >= 4, String(clean.calls.length));
  const mid = mk([[], [], ["claude:username"]]);
  let finished = false, err = "";
  try { await withScan({ ...base, scan: mid.scan }, async () => { await sleep(2000); finished = true; }, 50); } catch (e: any) { err = String(e.message); }
  check("F4: a hit during the caption ends it at once with an error that names the class and not the text", !finished && /screen guard/.test(err) && /username/.test(err), err);
  const endHit = mk([["codex:leak term"]]);  // the 5 s interval never fires: the first scan is the end-of-caption one
  err = "";
  try { await withScan({ ...base, scan: endHit.scan }, async () => { await sleep(10); }, 5000); } catch (e: any) { err = String(e.message); }
  check("F4: a hit found only by the scan at the end of the caption is an error too", /leak term/.test(err), err);
  let ran = false;
  await withScan(base, async () => { ran = true; });
  check("F4: with no scan (a test, --check) the caption just runs", ran);
}
// R1: a hit from an interval scan that is still running when the caption ends still fails the film
{
  const base = { ...io, scan: undefined } as IO;
  let n = 0;
  const slowHit = async () => { n++; if (n === 1) { await sleep(300); return ["claude:leak term"]; } return []; };  // the panes were cleared: later scans read clean
  let err = "";
  try { await withScan({ ...base, scan: slowHit }, async () => { await sleep(120); }, 50); } catch (e: any) { err = String(e.message); }
  check("R1: a hit found by a scan that finishes after the caption ended is still an error", /leak term/.test(err), err);
  let m = 0;
  const crash = async () => { m++; if (m === 1) { await sleep(200); throw new Error("scanner crashed"); } return []; };
  err = "";
  try { await withScan({ ...base, scan: crash }, async () => { await sleep(100); }, 50); } catch (e: any) { err = String(e.message); }
  check("R1: a scan that crashes, even one finishing after the caption, is an error, never clean", /scanner crashed/.test(err), err);
}
// R2: only exit 0 with no output is clean, only exit 1 with hit lines is a hit, anything else is a loud error
{
  const tryScan = (code: number | null, out: string, err = "") => { try { return parseScan(code, out, err); } catch (e: any) { return String(e.message); } };
  check("R2: exit 0 and no output is clean", JSON.stringify(tryScan(0, "")) === "[]");
  check("R2: exit 1 with a pane:class line is a hit", JSON.stringify(tryScan(1, "claude:leak term\n")) === JSON.stringify(["claude:leak term"]));
  check("R2: exit 1 with a traceback and no hit line is an error, not a hit and not clean", /scan failed/.test(String(tryScan(1, "", "Traceback (most recent call last):"))) && /Traceback/.test(String(tryScan(1, "", "Traceback (most recent call last):"))));
  check("R2: exit 2 (window or pane unreadable) is an error", /scan failed \(rc 2\)/.test(String(tryScan(2, "", "scan-watch: tmux did not answer"))));
  check("R2: exit 0 with output, and a null exit (killed), are errors", /scan failed/.test(String(tryScan(0, "x:y"))) && /scan failed/.test(String(tryScan(null, ""))));
}
// the whole scene: every caption (mid-scene say, and result caption) is scanned, and a hit stops the scene
{
  let scans = 0;
  const sc: Scene = { id: "t", title: "Trig scene", sub: "x", speed: 6, says: [{ text: "say A", side: "claude", at: /prompt A/ }], caps: [{ text: "cap" }] };
  let phase = "title", t0 = 0;
  const run = (async () => { await sleep(40); phase = "running"; t0 = Date.now(); await sleep(500); phase = "result"; await sleep(40); })();
  const io4: IO = { status: () => ({ id: sc.id, title: sc.title, phase, result: "PASS" }), freeze: () => {}, sleep,
    until: async (ok, ms, every = 20) => { const e = Date.now() + ms; while (!ok()) { if (Date.now() > e) return false; await sleep(Math.min(every, 20)); } return true; },
    logFilled: () => true, scan: async () => { scans++; return []; } };
  const ui4: UI = { real: true, chapter: async () => {}, showPanes: async () => {}, sayNote: async () => {}, pin: async () => { await sleep(30); },
    shows: (at) => phase === "running" && Date.now() - t0 > 100 && /prompt A/.test(String(at)),
    sayAt: async () => { await sleep(30); }, fast: async (_s, fn) => fn(), must: () => {} };
  await playScene(io4, ui4, sc);
  await run;
  check("F4: playScene scans around the mid-scene caption and the result caption (at least the end-of-caption pass of each)", scans >= 2, String(scans));
}

// ---- a caption told apart from an identical earlier line by what sits above it (the second uninstall's count)
{
  const screen = ["status", "$ sh install.sh --uninstall --all", "Removed 12 of 12 items; left 0.", "$ sh install.sh --uninstall --codex"].join("\n");
  const cmd2 = /\$ sh install\.sh --uninstall --codex/, count = /Removed \d+ of \d+ item/;
  let scr = screen;
  const fakeT: any = { paneScreen: () => scr, shows: (at: RegExp) => scr.split("\n").some((r) => at.test(r)), say: async () => {}, must: () => {}, chapter: async () => {}, showPanes: async () => {}, fast: async (_s: number, fn: any) => fn() };
  const u = makeUi(fakeT, true);
  check("after: the first count line, above the second command, is not the target", u.shows!(count, "status", cmd2) === false);
  check("after: with no `after` line on screen there is no target", u.shows!(count, "status", /nowhere/) === false);
  scr = screen + "\nRemoved 30 of 30 items; left 0.";
  check("after: the count below the second command is the target", u.shows!(count, "status", cmd2) === true);
  check("after: rowsIn limits rows to cell columns", JSON.stringify(rowsIn("abcdef\nxy", [1, 3])) === JSON.stringify(["bc", "y"]));
}

// ---- the halves: where the divider is, and what the film's UI hands TourKit
const screenOf = (rows: number, border: number, boxRows = 0) =>
  Array.from({ length: 3 }, () => "status row").concat(Array.from({ length: rows }, (_, i) => {
    const l = [...(" ".repeat(border) + "\u2502" + " ".repeat(40))];
    if (i < boxRows) l[0] = "\u2502";
    return l.join("");
  })).join("\n");
{
  const scr = screenOf(46, 89, 6);
  check("halves: the divider is the column that holds the border on most rows, not a box edge on a few", dividerCol(scr) === 89, String(dividerCol(scr)));
  check("halves: claude is the columns before the divider, codex the columns after it, status the full width",
    JSON.stringify(halfCols("claude", scr)) === "[0,89]" && JSON.stringify(halfCols("codex", scr)) === "[90,1000]" && halfCols("status", scr) === undefined);
  check("halves: no divider on screen is null (nothing on a side can be found), a few box edges are no divider",
    halfCols("claude", "just text\nmore") === null && dividerCol(screenOf(0, 5, 0) + "\n\u2502 a\n\u2502 b") === null);
  const wideRows = Array.from({ length: 30 }, (_, i) => (i < 4 ? "\u4f60\u597d" + " ".repeat(85) : " ".repeat(89)) + "\u2502 x").join("\n");
  check("halves: the divider is a cell column: a few rows with wide glyphs left of it do not move it", dividerCol(wideRows) === 89, String(dividerCol(wideRows)));
  const allWide = Array.from({ length: 30 }, () => "\u4f60" + " ".repeat(87) + "\u2502 x").join("\n");
  check("halves: wide glyphs count two cells (a border after one wide glyph and 87 spaces is cell 89)", dividerCol(allWide) === 89, String(dividerCol(allWide)));
  const other = screenOf(46, 60);
  check("halves: the divider is read off the screen, not fixed at 89", dividerCol(other) === 60);
}
{
  const calls: any[] = [], probs: string[] = [];
  let screen = screenOf(46, 89);
  const seen = (at: RegExp, pane: string, w: any) => ({ at: String(at), w });
  const fakeT: any = {
    paneScreen: () => screen,
    shows: (at: RegExp, _pane: string, w: any) => { calls.push({ shows: String(at), w }); return /on screen/.test(String(at)); },
    say: async (text: string, o: any) => { calls.push({ say: text, o }); },
    must: (ok: boolean, what: string) => { if (!ok) probs.push(what); },
    chapter: async () => {}, showPanes: async () => {}, fast: async (_s: number, fn: any) => fn(),
  };
  const u = makeUi(fakeT, true);
  await u.sayAt!({ text: "codex cap", side: "codex", at: /on screen/ }, { id: "x", title: "T", sub: "", caps: [] });
  await u.sayAt!({ text: "claude cap", side: "claude", at: /on screen/, place: "below" }, { id: "x", title: "T", sub: "", caps: [] });
  await u.sayAt!({ text: "status cap", side: "status", at: /on screen/ }, { id: "x", title: "T", sub: "", caps: [] });
  const said = (t: string) => calls.find((c) => c.say === t)?.o;
  check("UI: a codex caption is limited to the right half and prefers the newest match", JSON.stringify(said("codex cap")?.cols) === "[90,1000]" && said("codex cap")?.last === true && said("codex cap")?.pane === "watch", JSON.stringify(said("codex cap")));
  check("UI: a claude caption is limited to the left half, and keeps its placement", JSON.stringify(said("claude cap")?.cols) === "[0,89]" && said("claude cap")?.place === "below", JSON.stringify(said("claude cap")));
  check("UI: a status caption keeps the full width", said("status cap") && !("cols" in said("status cap")) && said("status cap").last === true, JSON.stringify(said("status cap")));
  calls.length = 0;
  check("UI: shows looks on one side only (the codex half's columns)", u.shows!(/on screen/, "codex") && JSON.stringify(calls[0]?.w?.cols) === "[90,1000]", JSON.stringify(calls[0]));
  calls.length = 0;
  await u.pin("lost cap", { id: "x", title: "Some scene", sub: "", caps: [] }, [/absent one/, /absent two/], undefined, "codex");
  check("UI: a result caption whose target is absent is a recorded failure and says nothing (no pin on the status row)",
    probs.length === 1 && /absent one/.test(probs[0]!) && !calls.some((c) => c.say), `${probs} ${JSON.stringify(calls)}`);
  probs.length = 0; calls.length = 0;
  await u.pin("status cap", { id: "x", title: "Some scene", sub: "", caps: [] }, [], undefined, "status");
  check("UI: a status caption with no line targets the scene's own status row; absent, it fails", probs.length === 1 && /Some scene/.test(probs[0]!) && !calls.some((c) => c.say), `${probs}`);
  screen = "no divider here\nat all";
  probs.length = 0; calls.length = 0;
  await u.sayAt!({ text: "no divider", side: "claude", at: /on screen/ }, { id: "x", title: "T", sub: "", caps: [] });
  check("UI: with no divider on screen a half caption is a failure, and shows is false", probs.length === 1 && !calls.some((c) => c.say) && u.shows!(/on screen/, "claude") === false, `${probs}`);
}
// ---- a stage's command hold (status cmd_hold) plays at 1x: no fast span runs while it is on, and one that was running ends when it starts
{
  const sc: Scene = { id: "h", title: "T", sub: "x", script: { lead: 0.05, speed: 8 }, note: { match: /the h note/, text: "h" }, caps: [] };
  let phase = "running", hold = false;
  const ev: string[] = [];
  const io4: IO = { status: () => ({ id: "h", phase, note: "the h note", cmd_hold: hold }), freeze: () => {}, sleep, until: async (ok, ms) => { const e = Date.now() + ms; while (!ok()) { if (Date.now() > e) return false; await sleep(10); } return true; }, logFilled: () => true };
  const ui4: UI = { ...ui, sayNote: async () => {}, fast: async (x, fn) => { ev.push("fast:" + (hold ? "during-hold" : "free")); const r = await fn(); ev.push("fast-end:" + (hold ? "hold" : "nohold")); return r; }, must: () => {} };
  setTimeout(() => { hold = true; }, 500);
  setTimeout(() => { hold = false; }, 900);
  setTimeout(() => { phase = "result"; }, 1300);
  await runPhase(io4, ui4, sc);
  const iHold = ev.indexOf("fast-end:hold");
  check("cmd_hold: a fast span that was running ends the moment a hold starts", iHold >= 0, ev.join());
  check("cmd_hold: NO span starts while the hold is on (the hold plays at 1x)", !ev.includes("fast:during-hold"), ev.join());
  check("cmd_hold: positive control, the fast span comes back after the hold", ev.slice(iHold + 1).includes("fast:free"), ev.join());
}
process.exit(bad ? 1 : 0);
