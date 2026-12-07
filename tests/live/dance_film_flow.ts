// tests/live/dance_film_flow.ts: the live logic of the dance film, apart from TourKit and from the process
// it films, so tests/dance_film_flow_test.ts can drive it against a scripted status.json sequence.
//
// Everything it touches comes in through two small objects: `io` (the dance's status file, the runner's
// SIGSTOP/SIGCONT, waiting) and `ui` (cards, captions, the fast spans, the screen). tests/live/dance_film.ts
// binds them to the real dance and to TourKit.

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
  /** Captions at the scene's result: preferred lines (first one on screen wins), the text. */
  caps: { text: string; at?: RegExp[]; to?: RegExp }[];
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
};

export type UI = {
  real: boolean;
  chapter(title: string, sub: string): Promise<void>;
  showPanes(): Promise<void>;
  /** A caption on the scene's note row (the note's own text is the target). */
  sayNote(text: string, match: RegExp): Promise<void>;
  /** A caption on the first preferred line on screen, else the scene's status row. */
  pin(text: string, scene: Scene, at?: RegExp[], to?: RegExp): Promise<void>;
  /** Plays what fn waits for at `speed` times, badged. */
  fast<T>(speed: number, fn: () => Promise<T>): Promise<T>;
  must(ok: unknown, what: string): void;
};

export const REALDIRS = "Isolation: the real home stays untouched";
export const REALDIRS_SUB = "Last, the real home folders are compared with before the run.";
export const FINAL_CAPTION = "Every scene passed on both agents. This is the harness's own table.";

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
  await runPhase(io, ui, sc);
  ui.must(await io.until(() => !!here() && here().phase === "result", 120000), `${sc.id}: no result phase`);
  io.freeze(true);  // the result: no model is working; hold it while the captions play
  ui.must(io.status()?.result === "PASS", `${sc.id}: the scene did not PASS (${io.status()?.result})`);
  for (const f of sc.files ?? []) ui.must(io.logFilled(f), `${sc.id}: ${f} is missing or empty`);
  for (const c of sc.caps) await ui.pin(c.text, sc, c.at, c.to);
  io.freeze(false);
}

/** The running phase of a scene: at speed from the start, 1x only for a caption on its note. */
export async function runPhase(io: IO, ui: UI, sc: Scene) {
  let began = Date.now();  // a script scene's first look at 1x is measured from the end of its note caption
  const running = () => { const s = io.status(); return !!s && s.id === sc.id && s.phase === "running"; };
  let noted = !sc.note;
  const fresh = () => !noted && sc.note!.match.test(io.status()?.note ?? "");
  while (running()) {
    if (fresh()) {  // the runner holds its note a couple of seconds before it acts: stop it while the caption plays
      io.freeze(true);
      await ui.sayNote(sc.note!.text, sc.note!.match);
      noted = true;
      io.freeze(false);
      began = Date.now();
      continue;
    }
    if (sc.script) {
      if (Date.now() - began >= sc.script.lead * 1000 && noted) {
        await ui.fast(sc.script.speed, () => io.until(() => !running(), 900000, 400));
      } else await io.sleep(250);
      continue;
    }
    // A model scene plays at speed from the start, and stops only for a note caption (TourKit forbids a caption
    // inside a fast span, so the span ends when the note shows up).
    await ui.fast(sc.speed ?? 6, () => io.until(() => !running() || fresh(), 900000, 400));
  }
  ui.must(noted, `${sc.id}: its note never appeared on the status row (dance.py's wording changed?), so it was not captioned`);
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
  await ui.pin(FINAL_CAPTION, { id: "done", title: "Finished", sub: "", caps: [] }, [/pass\s+\d+\s+fail\s+0/]);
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
