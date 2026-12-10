// tests/live/dance_film_flow.ts: the live logic of the dance film, apart from TourKit and from the process
// it films, so tests/dance_film_flow_test.ts can drive it against a scripted status.json sequence.
//
// Everything it touches comes in through two small objects: `io` (the dance's status file, the runner's
// SIGSTOP/SIGCONT, waiting) and `ui` (cards, captions, the fast spans, the screen). tests/live/dance_film.ts
// binds them to the real dance and to TourKit.

/** Which half of the watch screen a caption is about: the Claude pane (left), the Codex pane (right), or the status header (full width). */
export type Side = "claude" | "codex" | "status";

/** A caption that appears the moment its subject does (a typed prompt, a refusal, a command line), at 1x. */
export type Say = {
  text: string;
  side: Side;
  /** The line it is about, searched on its side only; the newest match wins (old scrollback never does). */
  at: RegExp;
  to?: RegExp;
  /** Only a match of `at` BELOW the newest line matching `after` counts (a repeated line, such as the second of two
   *  identical-looking count lines, is told apart from the first by what sits above it). No `after` line, no target. */
  after?: RegExp;
  /** Which side of the framed lines the balloon sits on, when the default would cover something that matters. */
  place?: "above" | "below" | "left" | "right";
  /** A beat that only some runs have (a fix round after CHANGES): never seen is not a failure, and it never blocks the next one. */
  optional?: boolean;
};

export type Scene = {
  id: string;
  /** The dance's chapter title (tests/live/dance.py CHAPTERS; tests/test_dance_film.py compares them). */
  title: string;
  /** The card's line under the title: what the scene demonstrates. At most 22 words. */
  sub: string;
  /** A script scene (install, uninstall): after `lead` seconds at 1x (from the end of its note caption) the rest, mostly
   *  nearly blank panes, plays at `speed`. */
  script?: { lead: number; speed: number };
  /** Model scenes: the whole running phase plays at `speed`, except around a note caption. */
  speed?: number;
  /** A line the status note shows mid-scene, captioned when it appears (the runner is stopped briefly meanwhile). */
  note?: { match: RegExp; text: string };
  /** Captions that fire mid-scene, each when its target is on screen, in this order (the note above is one more). A
   *  scene's runner is stopped while one plays. One that never shows is a failure that names it, unless it is optional. */
  says?: Say[];
  /** Captions at the scene's result: preferred lines (first one on screen wins), the text. `side` names the half
   *  (default: the status header, whose own row is the target when `at` is empty). No target on screen is a failure. */
  caps: { text: string; at?: RegExp[]; to?: RegExp; side?: Side; place?: Say["place"] }[];
  /** Sandbox files (under logs/) that must exist and be non-empty when the scene ends. */
  files?: string[];
};

export type IO = {
  status(): any;
  /** SIGSTOP (true) or SIGCONT (false) the dance's runner process. */
  freeze(on: boolean): void;
  sleep(ms: number): Promise<void>;
  /** Polls until ok(); false on timeout; throws if the dance ended and ok() is still false. */
  until(ok: () => boolean, ms: number, every?: number): Promise<boolean>;
  /** True when a sandbox log file exists and is not empty. */
  logFilled(name: string): boolean;
  /** The screen guard's scan of the watch screen, run by the film while the runner is stopped (its own guard cannot
   *  scan then): the classes of what it found, [] when clean. A hit has already cleared the panes. Absent in tests. */
  scan?(): Promise<string[]>;
};

export type UI = {
  real: boolean;
  chapter(title: string, sub: string): Promise<void>;
  showPanes(): Promise<void>;
  /** A caption on the scene's note row (the note's own text is the target). */
  sayNote(text: string, match: RegExp): Promise<void>;
  /** A caption on the first preferred line on screen on its side (the status side with no line: the scene's own
   *  status row). When none of them is on screen it records a failure; it never falls back to another row. */
  pin(text: string, scene: Scene, at?: RegExp[], to?: RegExp, side?: Side, place?: Say["place"]): Promise<void>;
  /** True when `at` is on screen right now, on that side (no problem recorded). */
  shows?(at: RegExp, side: Side, after?: RegExp): boolean;
  /** The caption of a Say, on its side, framed on its target. */
  sayAt?(say: Say, scene: Scene): Promise<void>;
  /** The screen row (0-based) of the newest line matching `at` on that side, null when it is not there. Absent in a test or an
   *  older UI: then a caption does not wait for its target's row to hold still. */
  rowOf?(at: RegExp, side: Side, after?: RegExp): number | null;
  /** Plays what fn waits for at `speed` times, badged. */
  fast<T>(speed: number, fn: () => Promise<T>): Promise<T>;
  /** Removes what fn waits for from the film (all but its last half second), with NO badge: only ever the viewer's own
   *  time (TourKit's `t.cut`). Absent in a test or an older UI: then a stage's live window is a plain wait at 1x. */
  cut?<T>(fn: () => Promise<T>): Promise<T>;
  /** The watch screen as text, for telling a still screen from a moving one. Absent as `cut` is. */
  screen?(): string;
  must(ok: unknown, what: string): void;
};

/** The column of tmux's vertical border between the two panes, read off the watch screen (the column that holds
 *  the border character on most rows), or null when no such column is there. */
export function dividerCol(screen: string): number | null {
  const n = new Map<number, number>();
  for (const line of screen.split("\n")) {
    let cell = 0;
    for (const ch of line) {
      if (ch === "\u2502") n.set(cell, (n.get(cell) ?? 0) + 1);
      cell += cellsOf(ch);
    }
  }
  let best: number | null = null, most = 0;
  for (const [col, c] of n) if (c > most) { best = col; most = c; }
  return most >= 20 ? best : null;
}

/** Terminal cells one character takes: 2 for wide glyphs (CJK, emoji), 0 for combining marks, else 1. TourKit's `cols`
 *  counts cells, so the divider is a cell column, and a wide glyph left of the border moves it by one more. */
export function cellsOf(ch: string): number {
  const c = ch.codePointAt(0)!;
  if ((c >= 0x300 && c <= 0x36f) || (c >= 0x200b && c <= 0x200f) || (c >= 0xfe00 && c <= 0xfe0f)) return 0;
  if ((c >= 0x1100 && c <= 0x115f) || (c >= 0x2e80 && c <= 0xa4cf) || (c >= 0xac00 && c <= 0xd7a3) || (c >= 0xf900 && c <= 0xfaff) ||
      (c >= 0xfe30 && c <= 0xfe6f) || (c >= 0xff00 && c <= 0xff60) || (c >= 0xffe0 && c <= 0xffe6) ||
      (c >= 0x1f300 && c <= 0x1f64f) || (c >= 0x1f900 && c <= 0x1f9ff) || (c >= 0x20000 && c <= 0x3fffd)) return 2;
  return 1;
}

/** The column range [from, to) a caption's search and frame are limited to: the left half for claude, the right half
 *  for codex, undefined (the full width) for status, and null when the divider cannot be found on this screen. */
export function halfCols(side: Side, screen: string): [number, number] | undefined | null {
  if (side === "status") return undefined;
  const d = dividerCol(screen);
  if (d === null) return null;
  return side === "claude" ? [0, d] : [d + 1, 1000];
}

/** The rows of a screen limited to the cell columns [from, to) (all of each row when `cols` is undefined). */
export function rowsIn(screen: string, cols: [number, number] | undefined): string[] {
  return screen.split("\n").map((line) => {
    if (!cols) return line;
    let cell = 0, out = "";
    for (const ch of line) {
      if (cell >= cols[0] && cell < cols[1]) out += ch;
      cell += cellsOf(ch);
    }
    return out;
  });
}

export const REALDIRS = "Isolation: the real home stays untouched";
export const REALDIRS_SUB = "Last, the real home folders are compared with before the run.";
export const FINAL_CAPTION = "Every scene passed on both agents. This is the harness's own table.";

export const esc = (x: string) => x.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
/** The regex of a scene's own row on the status header ("3/11 \u00b7 Mail between models"). */
export const statusRowOf = (scene: Scene) => new RegExp(`\\d+/\\d+ \u00b7 ${esc(scene.title.slice(0, 30))}`);

/** The film's UI over TourKit's TermTour (`t`: paneScreen, shows, say, must, chapter, showPanes, fast). Every caption is
 *  searched on its own half (halfCols) and prefers the newest matching line; one whose target is not on screen is a
 *  recorded failure, never a pin on another row. `real` false is --check: a stand-in screen with a line on every side. */
export function makeUi(t: any, real: boolean): UI {
  const CHECK_ROW = /check: nothing live/;
  const CHECK_STATUS = /0\/0 - check: nothing live/;
  /** The columns of a side on the screen as it is now; null when the divider is not there (then nothing on that side can be found). */
  const colsOf = (side: Side) => halfCols(side, t.paneScreen("watch"));
  const where = (cols: [number, number] | undefined) => (cols ? { cols } : {});
  return {
    real,
    chapter: (title, sub) => t.chapter(title, sub),
    showPanes: () => t.showPanes(),
    sayNote: (text, match) => t.say(text, { pane: "watch", at: real ? match : CHECK_STATUS, soft: true }),
    shows: (at, side, after) => {
      const c = colsOf(side);
      if (c === null) return false;
      if (!after) return t.shows(at, "watch", where(c));
      const rows = rowsIn(t.paneScreen("watch"), c);
      let from = -1;
      rows.forEach((r, i) => { if (after.test(r)) from = i; });
      return from >= 0 && rows.slice(from + 1).some((r) => at.test(r));
    },
    rowOf: (at, side, after) => {
      const c = colsOf(side);
      if (c === null) return null;
      const rows = rowsIn(t.paneScreen("watch"), c);
      let from = -1;
      if (after) rows.forEach((r, i) => { if (after.test(r)) from = i; });
      for (let i = rows.length - 1; i > from; i--) if (at.test(rows[i]!)) return i;
      return null;
    },
    sayAt: async (s) => {
      const c = colsOf(s.side);
      if (c === null) { t.must(false, `caption "${s.text}": the divider between the two halves is not on screen`); return; }
      await t.say(s.text, { pane: "watch", at: real ? s.at : s.side === "status" ? CHECK_STATUS : CHECK_ROW, to: real ? s.to : undefined,
        place: s.place, soft: true, last: true, ...where(c) });
    },
    pin: async (text, scene, at = [], to, side = "status", place) => {
      const c = colsOf(side);
      if (c === null) { t.must(false, `caption "${text}": the divider between the two halves is not on screen`); return; }
      if (!real) return t.say(text, { pane: "watch", at: side === "status" ? CHECK_STATUS : CHECK_ROW, place, soft: true, last: true, ...where(c) });
      const targets = at.length ? at : side === "status" ? [statusRowOf(scene)] : [];
      const hit = targets.find((re) => t.shows(re, "watch", where(c)));
      if (!hit) { t.must(false, `${scene.id}: caption "${text}": none of ${targets.join(", ") || "(no target)"} is on the ${side} side`); return; }
      return t.say(text, { pane: "watch", at: hit, to, place, soft: true, last: true, ...where(c) });
    },
    fast: (speed, fn) => t.fast(speed, fn),
    cut: (fn) => t.cut(fn),
    screen: () => t.paneScreen("watch"),
    must: (ok, what) => t.must(!real || ok, what),
  };
}

/** One pass of the screen guard over the dance's watch window (selftest_live.py --scan-watch): the hit lines
 *  (`<pane>:<classes>`), [] when clean. Only exit 0 with no output is clean, and only exit 1 WITH hit lines is a hit.
 *  Anything else (a Python traceback also exits 1, but prints no hit line; exit 2 is a window it could not read; a
 *  spawn error) rejects, so the caption in progress fails the film loudly and a crashed scanner is never read as clean. */
export const parseScan = (code: number | null, out: string, err: string): string[] => {
  const lines = out.split("\n").filter(Boolean);
  if (code === 0 && !lines.length) return [];
  if (code === 1 && lines.length && lines.every((l) => /^[^\s:][^:]*:\S/.test(l))) return lines;
  throw new Error(`the film's screen scan failed (rc ${code}), so the screen is not known to be clean: ${(err.trim() || out.trim()).slice(0, 200)}`);
};

/** Runs one caption (`fn`) with the screen guard scanning the watch screen once a second while it plays, and once more
 *  when it ends. The runner is stopped for a caption, so its own guard does not look then, while the two agents keep
 *  printing: this is the same scan, run by the film (`io.scan`; none in a test or in --check, then `fn` runs alone).
 *  A hit ends the caption at once with an error that names the classes (never the text); the scan has cleared the panes. */
export async function withScan<T>(io: IO, fn: () => Promise<T>, everyMs = 1000): Promise<T> {
  if (!io.scan) return fn();
  let over = false;
  let trip!: (e: Error) => void;
  const hit = new Promise<never>((_, rej) => { trip = rej; });
  hit.catch(() => {});
  const started: Promise<string[]>[] = [];  // every scan, so one still running when the caption ends is still judged
  const look = () => {
    const p = io.scan!();
    started.push(p);
    p.then((found) => {
      if (found.length && !over) trip(new Error(`screen guard: the watch screen showed ${found.join(", ")} while a caption was on screen; the panes were cleared`));
    }, (e) => { if (!over) trip(e instanceof Error ? e : new Error(String(e))); });
  };
  const timer = setInterval(look, everyMs);
  try {
    const run = fn();
    run.catch(() => {});
    const out = await Promise.race([run, hit]);
    over = true;
    clearInterval(timer);
    const last = await io.scan!();
    // A scan that began during the caption may finish after it: the panes it found a hit in are already cleared,
    // so the end scan reads clean. Its hit (or its crash) still fails the film.
    const late = (await Promise.all(started)).flat();
    const all = [...late, ...last];
    if (all.length) throw new Error(`screen guard: the watch screen showed ${all.join(", ")} during or at the end of a caption; the panes were cleared`);
    return out;
  } finally {
    over = true;
    clearInterval(timer);
  }
}

/** One scene: its title card (the runner held on the title), the running phase, then the result captions. */
export async function playScene(io: IO, ui: UI, sc: Scene) {
  const here = () => { const s = io.status(); return !!s && s.id === sc.id ? s : null; };
  ui.must(await io.until(() => !!here(), 1200000), `${sc.id}: the dance never reached it`);
  io.freeze(true);  // on its title: nothing is working yet
  ui.must(io.status()?.title === sc.title, `${sc.id}: the dance's chapter title is "${io.status()?.title}", not "${sc.title}"`);
  await ui.chapter(sc.title, sc.sub);
  await ui.showPanes();
  io.freeze(false);
  // The runner writes `running` only after it wakes from the title hold: reading now would see `title` still.
  ui.must(await io.until(() => !!here() && here().phase !== "title", 120000), `${sc.id}: it never left its title`);
  const left = await runPhase(io, ui, sc);
  ui.must(await io.until(() => !!here() && here().phase === "result", 120000), `${sc.id}: no result phase`);
  io.freeze(true);  // the result: no model is working; hold it while the captions play
  ui.must(io.status()?.result === "PASS", `${sc.id}: the scene did not PASS (${io.status()?.result})`);
  for (const f of sc.files ?? []) ui.must(io.logFilled(f), `${sc.id}: ${f} is missing or empty`);
  for (const s of left) {  // a caption whose subject only showed as the scene ended: it still gets its turn, on the held screen
    if (ui.shows!(s.at, s.side, s.after)) await withScan(io, () => ui.sayAt!(s, sc));
    else if (!s.optional) ui.must(false, `${sc.id}: the caption "${s.text}" never found its target ${s.at} on the ${s.side} side`);
  }
  for (const c of sc.caps) await withScan(io, () => ui.pin(c.text, sc, c.at, c.to, c.side, c.place));
  io.freeze(false);
}

/** The running phase of a scene: at speed from the start; 1x for the note caption and for each caption (`says`) the
 *  moment its target is on screen, with the runner stopped meanwhile. Returns the captions that never showed during the
 *  phase (the caller gives them one more look on the held result, then fails the ones still absent). */
export async function runPhase(io: IO, ui: UI, sc: Scene): Promise<Say[]> {
  let began = Date.now();  // a script scene's first look at 1x is measured from the end of its last caption
  const running = () => { const s = io.status(); return !!s && s.id === sc.id && s.phase === "running"; };
  let noted = !sc.note;
  const fresh = () => !noted && sc.note!.match.test(io.status()?.note ?? "");
  const pending = [...(sc.says ?? [])];
  /** Index of the first pending caption whose target is on screen, in order: an optional one in front that is not
   *  there is skipped over, a required one in front blocks the rest (they fire in their listed order). */
  const due = () => {
    for (let i = 0; i < pending.length; i++) {
      if (ui.shows!(pending[i]!.at, pending[i]!.side, pending[i]!.after)) return i;
      if (!pending[i]!.optional) return -1;
    }
    return -1;
  };
  const every = pending.length ? 200 : 400;
  const held = () => io.status()?.cmd_hold === true;
  while (running()) {
    if (fresh()) {  // the runner holds its note a couple of seconds before it acts: stop it while the caption plays
      io.freeze(true);
      await withScan(io, () => ui.sayNote(sc.note!.text, sc.note!.match));
      noted = true;
      io.freeze(false);
      began = Date.now();
      continue;
    }
    const k = due();
    if (k >= 0) {  // its subject is on screen now: stop the runner, say it at 1x, go on
      io.freeze(true);
      await withScan(io, () => ui.sayAt!(pending[k]!, sc));
      pending.splice(0, k + 1);
      io.freeze(false);
      began = Date.now();
      continue;
    }
    if (sc.script) {
      // A stage holds each command on screen before it runs (status `cmd_hold`, dance.py STAGE_CMD_HOLD): the viewer
      // reads it, so the hold plays at 1x, never in a fast span (and a span ends the moment a hold starts).
      if (held()) { await io.sleep(100); continue; }
      if (Date.now() - began >= sc.script.lead * 1000 && noted) {
        await ui.fast(sc.script.speed, () => io.until(() => !running() || fresh() || due() >= 0 || held(), 900000, every));
      } else await io.sleep(250);
      continue;
    }
    // A model scene plays at speed from the start, and stops only for a caption (TourKit forbids a caption
    // inside a fast span, so the span ends when the note or a target shows up).
    await ui.fast(sc.speed ?? 6, () => io.until(() => !running() || fresh() || due() >= 0, 900000, every));
  }
  ui.must(noted, `${sc.id}: its note never appeared on the status row (dance.py's wording changed?), so it was not captioned`);
  return pending;
}

/** After the last scene: the isolation card, then the final table, captioned while the runner HOLDS it (the
 *  dance runs without --no-hold-final, so its window, sandbox and status file stay until the film ends it). */
export async function playFinish(io: IO, ui: UI) {
  await io.until(() => { const s = io.status(); return !!s && (s.id === "realdirs" || s.phase === "done"); }, 300000);
  io.freeze(true);
  if (io.status()?.id === "realdirs") {
    await ui.chapter(REALDIRS, REALDIRS_SUB);
    await ui.showPanes();
  }
  io.freeze(false);
  ui.must(await io.until(() => io.status()?.phase === "done", 300000), "the dance never reached its final table");
  await io.sleep(600);  // the table is zoomed just after the status is written
  const s = io.status();
  ui.must(s && s.fail === 0, `the run finished with ${s?.fail} failed scenes`);
  await ui.showPanes();
  await withScan(io, () => ui.pin(FINAL_CAPTION, { id: "done", title: "Finished", sub: "", caps: [] }, [/pass\s+\d+\s+fail\s+0/], undefined, "status"));
}

const hitReported = new WeakMap<object, Set<string>>();
/** The runner's screen guard blanks a hit and goes on, so the film cannot see it in the frames: it reads the status file
 *  (`guard_scenes`, the scene ids a hit landed in) and records a problem naming each scene once, so a take with a hit is
 *  known to need a retake or a cut. Frames are never edited out. */
export function checkGuardHits(io: IO, ui: UI, only?: string) {
  const seen = hitReported.get(io) ?? new Set<string>();
  hitReported.set(io, seen);
  const scenes: string[] = io.status()?.guard_scenes ?? [];
  for (const id of new Set(scenes)) {
    if ((only && id !== only) || seen.has(id)) continue;
    seen.add(id);
    ui.must(false, `${id}: a screen-guard hit landed in this scene (guard hit: retake this scene): the take needs a retake or a cut`);
  }
}

/** A card of the stage film: a kept scene the viewer plays (tests/live/dance_stage_film.ts). */
export type StageCard = { id: string; title: string; sub: string;
  /** A caption said once, the first time `at` is on screen in either pane (the poem's bus_nudge wake line): anchored to that
   *  line, never to a time, and played outside any cut or fast span (the span ends when the line shows). */
  wake?: { at: RegExp; text: string };
  /** Bubbles on an agent's own output, each said once, the first time its target is on screen (optional: one whose anchor never
   *  shows is not a failure, the take just has no bubble there). `after`, `side` and `place` are a Say's (place defaults to below; an anchor at the bottom of its pane says "above"). `to` frames from `at` through the first later line matching it (a wrapped line), and the bubble is said only once both show. */
  bubbles?: { text: string; side: Side; at: RegExp; to?: RegExp; after?: RegExp; place?: Say["place"] }[] };

/** The idle rule of a stage scene's live window, while the viewer types and the agents answer at 1x.
 *  A stretch is STILL when the watch screen has not changed (stillSig) for `stillMs`. A still stretch is the AGENTS' time
 *  when the runner says an agent is busy (status.json `agents_busy` true: a turn running, or mail waiting that bus_nudge
 *  will deliver) or does not know (null or absent): it plays at `fastSpeed`, badged, as the model scenes do. It is the
 *  VIEWER's time only when the runner says `agents_busy` is false (both agents show an input box, nothing coming) in a
 *  reading no older than `maxAgeMs` while the runner is not paused: it is cut from the film, no badge, all but TourKit's short tail. Whatever the screen does (typing, an answer) is 1x again. */
export const STAGE_IDLE = {
  stillMs: 1000,
  fastSpeed: 6,
  pollMs: 150,
  /** A reading older than this (the runner stamps each look, `agents_busy_at`, seconds) is not trusted: a paused or stalled
   *  runner leaves its last word in the file, and the film never cuts on a word it cannot tell is current. */
  maxAgeMs: 2500,
  /** The longest a scene's window may last before the film gives up on it. */
  sceneMs: 7200000,
};
export type IdleRule = typeof STAGE_IDLE & { rowStableMs?: number; rowMaxMs?: number };

/** The watch screen with what moves on its own taken out, so a thinking agent reads as a still screen: the cell that
 *  carries a running turn's hint ("esc to interrupt", with its spinner, timer and token count) and every duration
 *  ("12s", "1m 05s") are dropped, each half of a row on its own (the divider keeps the other agent's text). */
export function stillSig(screen: string): string {
  return screen.split("\n").map((row) =>
    row.split("\u2502").filter((cell) => !/esc to interrupt/i.test(cell)).join("\u2502")
      .replace(ART, " ")  // a welcome logo that animates is drawn in these glyphs: its frames read as one
      .replace(/\b\d+(?:h \d+m \d+s|m \d+s|h \d+m|[hms])\b/g, "#").trimEnd()).join("\n");
}
/** Block elements and braille: how the agents draw their animated welcome art (a mascot, a logo). Text is never drawn in them. */
const ART = /[\u2580-\u259f\u2800-\u28ff]/g;

/** The wake caption waits for the watch screen to be unchanged this long (at most SETTLE_MAX_MS) before it is said. */
export const SETTLE_MS = 800, SETTLE_MAX_MS = 8000;
/** And its target's own row must have stayed the same row for ROW_STABLE_MS (a line that scrolls as an agent starts its turn is
 *  still moving even when the rest of the screen reads as calm). Not stable within ROW_MAX_MS: the caption is skipped and logged. */
export const ROW_STABLE_MS = 1200, ROW_MAX_MS = 10000;

/** Waits out a stage scene's live window (until `over`), cutting or speeding up its still stretches (STAGE_IDLE). Each
 *  stretch is one span that lasts until the screen changes, `over` is true, or the busy reading flips (then the other kind
 *  starts at once: the screen is still still). A span never holds a card or the scene's result: it ends the moment the
 *  runner writes the result. False when `rule.sceneMs` ran out first. */
export async function watchLive(io: IO, ui: UI, over: () => boolean, rule: IdleRule = STAGE_IDLE, wake?: StageCard["wake"],
  bubbles: NonNullable<StageCard["bubbles"]> = []): Promise<boolean> {
  const end = Date.now() + rule.sceneMs;
  type Pending = { at: RegExp; to?: RegExp; text: string; side?: Side; after?: RegExp; place?: Say["place"] };
  /** Captions still to say: the wake line (either pane) first, then each bubble. Each is said once. */
  const pending: Pending[] = [...(wake ? [{ at: wake.at, text: wake.text }] : []), ...bubbles];
  /** The first pending caption whose target is on screen now, and the side it is on. */
  const dueNow = (): { i: number; side: Side } | undefined => {
    if (!ui.shows) return undefined;
    for (let i = 0; i < pending.length; i++) {
      const p = pending[i]!;
      const side = (p.side ? [p.side] : (["claude", "codex"] as Side[])).find((sd) => ui.shows!(p.at, sd, p.after) && (!p.to || ui.shows!(p.to, sd, p.at)));
      if (side) return { i, side };
    }
    return undefined;
  };
  const sigNow = () => stillSig(ui.screen!());
  /** A cut only on a current, explicit `false` of a runner that is not paused; anything else is the agents' time. */
  const kind = () => {
    const s = io.status();
    const fresh = typeof s?.agents_busy_at === "number" && Date.now() - s.agents_busy_at * 1000 <= rule.maxAgeMs;
    return s?.agents_busy === false && fresh && !s?.paused ? "cut" : "fast";
  };
  let sig = sigNow();
  let since = Date.now();
  while (!over()) {
    if (Date.now() > end) return false;
    const due = dueNow();
    if (due && ui.sayAt) {  // the line is on screen now: stop the runner, say it at 1x, go on
      io.freeze(true);
      // The agents keep printing while the runner is stopped: the caption needs a line that is not still moving (TourKit
      // fails a caption whose target moved while shown), so wait for the watch screen to hold still first.
      let calm = sigNow(), calmSince = Date.now();
      const settleEnd = Date.now() + SETTLE_MAX_MS;
      while (Date.now() - calmSince < SETTLE_MS && Date.now() < settleEnd) {
        await io.sleep(100);
        const cur = sigNow();
        if (cur !== calm) { calm = cur; calmSince = Date.now(); }
      }
      const again = dueNow();
      if (!again) { io.freeze(false); sig = sigNow(); since = Date.now(); continue; }  // it scrolled away while settling: look again
      const p = pending[again.i]!;
      if (ui.rowOf) {  // the target's row must hold still too: TourKit fails a caption whose target moves while it is shown
        const stableMs = rule.rowStableMs ?? ROW_STABLE_MS, giveUpAt = Date.now() + (rule.rowMaxMs ?? ROW_MAX_MS);
        let row = ui.rowOf(p.at, again.side, p.after), rowSince = Date.now();
        while (row !== null && Date.now() - rowSince < stableMs && Date.now() < giveUpAt) {
          await io.sleep(100);
          const cur = ui.rowOf(p.at, again.side, p.after);
          if (cur !== row) { row = cur; rowSince = Date.now(); }
        }
        if (row === null || Date.now() - rowSince < stableMs) {  // gone, or never stopped moving: no drifting caption
          pending.splice(again.i, 1);
          console.log(`film: caption skipped, its target ${row === null ? "scrolled away" : "never held still"}: ${p.text}`);
          io.freeze(false); sig = sigNow(); since = Date.now(); continue;
        }
      }
      pending.splice(again.i, 1);
      try { await ui.sayAt({ text: p.text, side: again.side, at: p.at, to: p.to, after: p.after, place: p.place ?? "below" }, { id: "wake", title: "", sub: "", caps: [] }); } finally { io.freeze(false); }
      sig = sigNow();
      since = Date.now();
      continue;
    }
    const now = sigNow();
    if (now !== sig) {
      sig = now;
      since = Date.now();
    } else if (Date.now() - since >= rule.stillMs) {
      const k = kind();
      const stretch = () => io.until(() => over() || sigNow() !== sig || kind() !== k || !!dueNow(), Math.max(1, end - Date.now()), rule.pollMs);
      await (k === "cut" ? ui.cut!(stretch) : ui.fast(rule.fastSpeed, stretch));
      continue;
    }
    await io.sleep(rule.pollMs);
  }
  return true;
}

/** One stage scene: its card when the runner shows the scene's title (the runner is stopped while the card plays, so a
 *  key pressed early waits in the FIFO), then the live window while the viewer types, until the runner ends the scene
 *  (the second Enter). Nothing here reads a model's answer or a prompt: the viewer's own typing is on screen as it is.
 *  The live window plays at 1x except for its still stretches (watchLive). `wait` plays the wait for the title
 *  (sessions booting, a scene being retaken) through a wrapper such as a fast span. */
export async function playStageScene(io: IO, ui: UI, sc: StageCard, wait?: <T>(fn: () => Promise<T>) => Promise<T>,
  idle: IdleRule = STAGE_IDLE) {
  const here = () => { const s = io.status(); return !!s && s.id === sc.id ? s : null; };
  // `running` at this id counts as reached too: an autotype runner leaves its title after a fixed hold, and a film that looks late
  // must still play the card (the runner is stopped from then on) rather than wait for a phase that has passed.
  const atTitle = () => !!here() && (here().phase === "title" || here().phase === "running");
  const smart = !!(ui.screen && ui.cut);
  // The wait for a card is nobody's time unless an agent is working or mail is in flight: it goes through the same still
  // stretches as a live window (cut only when the runner says both agents are at rest, else sped up), never a blanket fast span.
  const reached = wait ? await wait(() => io.until(atTitle, 3600000, 150))
    : smart ? await watchLive(io, ui, atTitle, idle) : await io.until(atTitle, 3600000, 150);
  ui.must(reached, `${sc.id}: the stage never showed its card`);
  io.freeze(true);
  ui.must(io.status()?.title === sc.title, `${sc.id}: the stage's chapter title is "${io.status()?.title}", not "${sc.title}"`);
  await ui.chapter(sc.title, sc.sub);
  await ui.showPanes();
  io.freeze(false);
  // Over when the runner writes the result, or has already moved on to the next step (an autotype scene ends with no result hold).
  const over = () => { const s = io.status(); return !!s && (s.id !== sc.id || s.phase === "result"); };
  const ended = smart ? await watchLive(io, ui, over, idle, sc.wake, sc.bubbles) : await io.until(over, idle.sceneMs, 200);
  ui.must(ended, `${sc.id}: the scene never ended (no second Enter?)`);
  checkGuardHits(io, ui, sc.id);
}

/** After the last stage scene: the isolation card, then the final table (the runner holds it until q or the film's
 *  SIGTERM). No caption says "every scene passed": a stage checks no scene. */
export async function playStageEnd(io: IO, ui: UI, o: { isolation?: boolean } = {}) {
  await io.until(() => { const s = io.status(); return !!s && (s.id === "realdirs" || s.phase === "done"); }, 300000);
  io.freeze(true);
  // `isolation: false` (the stage film): the runner still runs the real-dirs check and fails the run on it, the film shows no card for it
  if (io.status()?.id === "realdirs" && o.isolation !== false) {
    await ui.chapter(REALDIRS, REALDIRS_SUB);
    await ui.showPanes();
  }
  io.freeze(false);
  ui.must(await io.until(() => io.status()?.phase === "done", 300000), "the stage never reached its final table");
  await io.sleep(600);  // the table is zoomed just after the status is written
  const s = io.status();
  ui.must(s && s.fail === 0, `the stage finished with ${s?.fail} failed rows (the install, the uninstall or the isolation check)`);
  checkGuardHits(io, ui);
  await ui.showPanes();
}

/** The end of the run, whatever state the dance is in: continue it (a stopped process ignores SIGTERM), ask it to
 *  quit (SIGTERM, which the runner turns into its own teardown: the sn-watch link, the sandbox, the tmux server),
 *  and wait. At the held final table that is a clean quit (exit 0) or, with failed scenes, exit 1; anywhere else it
 *  is an abort. Returns how it ended. */
export async function endDance(io: IO, p: { exited(): boolean; code(): number | null; kill(sig: string): void },
  waitMs = 180000): Promise<"already ended" | "clean" | "failed scenes" | "aborted" | "killed"> {
  if (p.exited()) return "already ended";
  const atTable = io.status()?.phase === "done";
  io.freeze(false);
  p.kill("SIGTERM");
  const ended = await io.until(() => p.exited(), waitMs, 100).catch(() => p.exited());
  if (!ended) { p.kill("SIGKILL"); return "killed"; }
  if (!atTable) return "aborted";
  return p.code() === 0 ? "clean" : "failed scenes";
}

const SIGNUM: Record<string, number> = { SIGHUP: 1, SIGINT: 2, SIGTERM: 15 };

/** Ctrl-C, a closed terminal or a kill of the film must not leave a stopped runner behind (it never sees a pending
 *  SIGTERM): run `end` (the ender's end and its report), wait for the dance's teardown, then exit 128+signal. A
 *  further signal while ending runs `again` (the ender's hurry: kill the runner now), not a second end. */
export function guardSignals(proc: { on(sig: string, fn: () => void): unknown }, end: () => Promise<unknown>,
  exit: (code: number) => void, o: { again?: () => void; sigs?: string[] } = {}) {
  let ending = false;
  for (const sig of o.sigs ?? Object.keys(SIGNUM)) proc.on(sig, () => {
    if (ending) { o.again?.(); return; }
    ending = true;
    end().catch(() => {}).finally(() => exit(128 + SIGNUM[sig]!));
  });
}

export type Proc = { exited(): boolean; code(): number | null; kill(sig: string): void };

/** Everything the film does to end the dance, in one place so it can be tested as composed: `end` is memoised (the
 *  signal handler and TourKit's stop() share one CONT/SIGTERM), `hurry` kills the runner at once (a second Ctrl-C),
 *  and `freeze` refuses to stop the runner again once it is being ended (a card or caption must not re-stop it
 *  during its teardown). `io` is the raw io: its freeze is what `freeze(false)` uses. */
export function makeEnder(io: IO, p: Proc, o: { waitMs?: number; report?: (how: Awaited<ReturnType<typeof endDance>>) => void } = {}) {
  let ending = false, hurried = false;
  const end = once(async () => {
    ending = true;
    const how = await endDance(io, p, o.waitMs);
    o.report?.(how);
    return how;
  });
  return {
    end,
    freeze: (on: boolean) => { if (on && ending) return; io.freeze(on); },
    hurry: () => { if (!p.exited()) { hurried = true; p.kill("SIGKILL"); } },
    isEnding: () => ending,
    wasHurried: () => hurried,
  };
}

/** Runs fn on the first call; every later call (even while the first is still running) gets the first call's promise. */
export function once<T>(fn: () => Promise<T>): () => Promise<T> {
  let pr: Promise<T> | null = null;
  return () => (pr ??= fn());
}
