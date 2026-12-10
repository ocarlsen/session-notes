#!/usr/bin/env python3
"""The dance stage's film (tests/live/dance_stage_film.ts) and its prompt card must stay in step with the stage
(`selftest_live.py --scenario dance --stage`, tests/live/dance.py).

The film takes its card words from dance_film.ts (one source), plays the kept scenes in the stage's order, never
places a caption against typed text, and starts the runner with --stage. This offline test holds those, the card
file's writing rules, and runs tests/dance_stage_film_flow_test.ts (node 23.6+). The film itself is run with
TourKit: node <TourKit>/run.ts tests/live/dance_stage_film.ts --check (see docs/tools.md)."""
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "live"))
import dance  # noqa: E402

LIVE = os.path.join(ROOT, "tests", "live")
fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else ": " + detail))
    if not ok:
        fails.append(name)


def read(*p):
    with open(os.path.join(*p), encoding="utf-8") as fh:
        return fh.read()


film = read(LIVE, "dance_stage_film.ts")
dfilm = read(LIVE, "dance_film.ts")
flow = read(LIVE, "dance_film_flow.ts")
card = read(LIVE, "dance_stage_card.txt")
code = "\n".join(ln for ln in film.splitlines() if not ln.strip().startswith("//"))  # what the film DOES, not what its comments say
cards = film[film.index("const CARDS: StageCard[]"):film.index("const sleep")]
ids = re.findall(r'^  \{ id: "(\w+)"', cards, re.M)
check("stage film: its cards are the stage's kept scenes, in the runner's order (after the install)", ids == list(dance.STAGE_KEPT), str(ids))
check("stage film: the setup and memory titles and the setup's words come from dance_film.ts's SCENES (one source); the other titles are the runner's own",
      'title: sceneOf("setup").title, sub: sceneOf("setup").sub' in film and 'title: sceneOf("memory").title' in film
      and "export const SCENES" in dfilm and "SCENES.find" in film)
dfilm_titles = dict((i, t) for i, t in re.findall(r'\{ id: "(\w+)", title: "([^"]+)"', dfilm))
check("stage film: every card title taken from the dance film is a title the stage's status carries",
      all(dfilm_titles[i] == dance.STAGE_CHAPTERS[i] for i in dance.STAGE_CHAPTERS if i in dfilm_titles), str(dfilm_titles))
own = dict(re.findall(r'\{ id: "(exit|remember)", title: "([^"]+)"', cards))
check("stage film: the exit and remember cards carry the runner's own titles (dance.py STAGE_EXTRA_CHAPTERS), which pass the title rules",
      own == dance.STAGE_EXTRA_CHAPTERS and not any(dance.sl.title_problems(v) for v in dance.STAGE_EXTRA_CHAPTERS.values()), str(own))
subs = re.findall(r'sub: "([^"]+)"', cards)
check("stage film: the subs the film writes are at most 22 words and never say anyone types (with --autotype nobody does)",
      subs and all(len(x.split()) <= 22 and not re.search(r"\btyp(e|es|ed|ing)\b", x, re.I) for x in subs), str(subs))
check("stage film: the runner is started with --scenario dance --stage --autotype, detached, and held (no --no-hold-final)",
      '"--scenario", "dance", "--stage", "--autotype"]' in film and "detached: true" in film and '"--no-hold-final"' not in film)
check("stage film: it runs no scan of its own (the film's scan blanks the status pane that takes Enter and q)",
      "--scan-watch" not in code and "scan:" not in code and "scan" not in re.findall(r"const io: IO = \{([^}]*)\}", code)[0])
real = film[film.index("if (real) {"):film.index("} else {", film.index("if (real) {"))]
check("stage film: the install first, then each card, then the dance's own uninstall, then the final table",
      real.index("playScene(io, ui, INSTALL)") < real.index("playStageScene(") < real.index("playScene(io, ui, UNINSTALL)") < real.index("playStageEnd(") and 'id === "uninstall"' in film)
check("stage film: no isolation card (the runner still checks it and fails the run), and the flow honours isolation: false",
      "isolation: false" in real and "REALDIRS" not in code and 'o.isolation !== false' in flow)
check("stage film: no caption is placed against what is typed or answered by hand in the live branch (no pin, say or note); bubbles are the flow's own",
      "ui.pin" not in real and "sayAt" not in real and "sayNote" not in real and "bubbles" in film)
check("stage film: it never claims a scene passed (the dance's final caption is not used)", "FINAL_CAPTION" not in film and "playFinish" not in film)
check("stage film: the runner ends through the ender and signal guard, as the dance film's does",
      "makeEnder(" in film and "guardSignals(" in film and 'dance.kill("SIGTERM")' not in film)
check("stage film: it never kills the dance's tmux server (its agents socket is not sn-watch)",
      "tmux -L sn-watch" in code and "attach -r -t watch" in code and "agentSocket" not in code)
check("stage film: no sound (a film with sound cannot take the fast spans)", "sound: false" in film)
check("stage film: the flow's two new functions live in dance_film_flow.ts, and the dance film's own flow is untouched in shape",
      "export async function playStageScene" in flow and "export async function playStageEnd" in flow
      and "export async function playScene" in flow and "export async function playFinish" in flow)
check("stage film: the live window cuts or speeds up its still stretches through the UI the film gives (cut, screen), and the flow owns the rule",
      "export async function watchLive" in flow and "export function stillSig" in flow and "export const STAGE_IDLE" in flow
      and "cut: (fn) => t.cut(fn)" in flow and 'screen: () => t.paneScreen("watch")' in flow)
check("stage runner: it writes agents_busy while a scene's window is open (the film's only signal of whose time a still stretch is)",
      "agents_busy" in read(LIVE, "dance.py") and "stage_poll_busy" in read(LIVE, "dance.py"))
check("stage film: no em or en dash anywhere in the film, the flow or the card", not re.search("[‐-―−⸺⸻]", film + flow + card))
check("stage card: it says how a scene starts, ends and how to quit", "press Enter" in card and "quits and cleans up" in card and "uninstall runs on" in " ".join(card.split()))
check("stage card: one block per kept scene and the uninstall, in order, each under the stage's own card title",
      [m for m in re.findall(r"^Scene (\d), (.+?)\.", card, re.M)]
      == [(str(i), dict(dance.STAGE_CHAPTERS, **dance.STAGE_EXTRA_CHAPTERS)[f]) for i, f in enumerate(dance.STAGE_KEPT + ("uninstall",), 1)],
      str(re.findall(r"^Scene (\d), (.+?)\.", card, re.M)))
check("stage card: the memory scene is the five approved lines, claude saves, then codex refreshes, tests and saves; there is no pickup scene",
      all(w in card for w in ("  [claude] Write hello_world.py that prints a greeting, run it, and commit it.\n  [claude] /reflect\n  [codex] $refresh\n"
                              "  [codex] Write a test for the hello_world.py claude just wrote, run it, commit it, then tell claude on the bus that it's done.\n"
                              "  [codex] $reflect\n"))
      and "pickup" not in card.lower() and "picks up" not in card.lower() and "pickup" not in dance.STAGE_SCENES
      and 'id: "pickup"' not in film and "Codex picks up the mail" not in film + card + "".join(dance.STAGE_EXTRA_CHAPTERS.values()))
check("stage film: the memory card carries the wake caption and the bubbles for claude's save, codex's refresh, the go-ahead line and codex's save",
      all(w in cards for w in ("wake: WAKE", "Claude saves what it did and what comes next.", "Codex loads what Claude just saved, without a restart.",
                               "A person's typed words are the go-ahead; bus mail alone is only information.", "Now Codex saves its part.")))
check("stage film: the memory card has the hello world bubble anchored to the card's own line, and the boot bubbles carry a `to` from the card's question",
      "Claude writes a hello world program." in film and "cardLine(sceneOf(\"memory\").title" in film and "HELLO" in cards
      and "tailOf(BOOT_QUESTION(" in film and "Write hello_world.py" not in film)
check("stage film: the wake and every bubble wait for their target's row to hold still (rowOf) and are skipped, with a log line, when it never does",
      "rowOf" in flow and "ROW_STABLE_MS" in flow and "caption skipped" in flow)
check("stage card: the poem is gone from the stage (card, plan, storyboard)",
      "poem" not in card.lower() and "poem" not in code.lower() and "poem" not in "".join(dance.STAGE_SCENES))
check("stage card: scene 4 restarts both agents by hand-typed names and asks Where were we?",
      "Scene 4, Both agents remember" in card and card.count("Where were we?") == 2)
check("stage film: the waits for cards go through the flow's still-stretch logic, not a blanket fast span",
      "ui.fast(6" not in code and "smart ? await watchLive(io, ui, atTitle" in flow)
check("stage film: the install's render captions are one per agent, on that agent's own side, ABOVE their lines (they sit at the bottom of a filled pane); install lines below",
      "--target ${side}" in film and 'place: "above"' in film and 'place: "below" as const' in film and "codexSide" in film)
check("stage film: the runner types the card, and the film's own wording says nobody typed", "--autotype" in film)
check("stage card: plain words, no codeword and no `run exactly`", "exactly" not in card.lower() and "READY" not in card and "marker" not in card.lower())

node = shutil.which("node")
ver = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip() if node else ""
vm = re.match(r"v(\d+)\.(\d+)", ver)
major, minor = (int(vm.group(1)), int(vm.group(2))) if vm else (0, 0)
if (major, minor) >= (23, 6):  # unflagged TypeScript type stripping
    r = subprocess.run([node, os.path.join(ROOT, "tests", "dance_stage_film_flow_test.ts")], capture_output=True, text=True, timeout=120)
    print(r.stdout.rstrip())
    check("flow: the stage film's live logic passes against a scripted runner", r.returncode == 0, r.stdout + r.stderr)
else:
    print("skip flow: needs node 23.6+ (type stripping); found %r" % (ver or "no node"))

if fails:
    print("%d failed" % len(fails))
    sys.exit(1)
print("all passed")
