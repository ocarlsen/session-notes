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
cards = re.search(r'CARDS: StageCard\[\] = \[([^\]]*)\]', film).group(1)
ids = re.findall(r'"(\w+)"', cards)
check("stage film: its kept scenes are the stage's, in order (after the install)", ids == list(dance.STAGE_KEPT), str(ids))
check("stage film: the card words come from dance_film.ts's SCENES (one source), not a copy",
      "SCENES.find" in film and "export const SCENES" in dfilm and not re.search(r'sub: "', film))
dfilm_titles = dict((i, t) for i, t in re.findall(r'\{ id: "(\w+)", title: "([^"]+)"', dfilm))
check("stage film: every card title the film can show is a title the stage's status carries",
      all(dfilm_titles[i] == dance.STAGE_CHAPTERS[i] for i in dance.STAGE_SCENES), str(dfilm_titles))
check("stage film: the runner is started with --scenario dance --stage, detached, and held (no --no-hold-final)",
      '"--scenario", "dance", "--stage"]' in film and "detached: true" in film and '"--no-hold-final"' not in film)
check("stage film: it runs no scan of its own (the film's scan blanks the status pane that takes Enter and q)",
      "--scan-watch" not in code and "scan:" not in code and "scan" not in re.findall(r"const io: IO = \{([^}]*)\}", code)[0])
real = film[film.index("if (real) {"):film.index("} else {", film.index("if (real) {"))]
check("stage film: the uninstall plays after the last card and before the final table, from the dance film's own scene",
      real.index("playStageScene(") < real.index("playScene(io, ui, UNINSTALL)") < real.index("playStageEnd(") and 'id === "uninstall"' in film)
check("stage film: no caption is placed against what is typed or answered (no pin, say or note in the live branch)",
      "ui.pin" not in real and "sayAt" not in real and "sayNote" not in real and "playScene(io, ui, INSTALL)" in real
      and "playStageScene(" in real and "playStageEnd(" in real)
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
check("stage card: it says how a scene starts, ends and how to quit", "Press Enter" in card and "quits and cleans up" in card and "uninstall runs on" in card)
check("stage card: one block per kept scene, in order, each under the stage's own card title",
      [m for m in re.findall(r"^Scene (\d), (.+?)\.", card, re.M)]
      == [(str(i), dance.STAGE_CHAPTERS[f]) for i, f in enumerate(dance.STAGE_KEPT, 1)], str(re.findall(r"^Scene (\d), (.+?)\.", card, re.M)))
check("stage card: scene 4 types just /reflect in claude, with no hints after it",
      re.search(r"^  In claude:\n    /reflect\n  In codex:", card, re.M) is not None
      and "We left off" not in card)
check("stage card: the poem prompt names the bus, for every hop, in plain words",
      re.search(r"tell codex on the bus", card, re.I) is not None and "comes back on the bus" in card
      and "send the next one" in card)
check("stage card: scene 3 tells the person to type /exit and then codex, so a fresh Codex starts by hand",
      "type /exit, then type codex to start a fresh one" in card and "starts in the same tab" not in card)
start_t = re.search(r'START: StageCard = \{ id: "start", title: "([^"]+)"', film)
exit_t = re.search(r'EXIT: StageCard = \{ id: "exit", title: "([^"]+)"', film)
check("stage film: the start and exit cards carry the runner's own titles (dance.py STAGE_EXTRA_CHAPTERS), and they pass the title rules",
      start_t and exit_t and start_t.group(1) == dance.STAGE_EXTRA_CHAPTERS["start"] and exit_t.group(1) == dance.STAGE_EXTRA_CHAPTERS["exit"]
      and not any(dance.sl.title_problems(v) for v in dance.STAGE_EXTRA_CHAPTERS.values()), str(dance.STAGE_EXTRA_CHAPTERS))
check("stage film: the start card comes right after the install and the exit card right before the uninstall",
      code.index("playScene(io, ui, INSTALL)") < code.index("playStageScene(io, ui, START") < code.index("for (const c of CARDS) await playStageScene")
      < code.index("playStageScene(io, ui, EXIT") < code.index("playScene(io, ui, UNINSTALL)"))
check("stage film: Codex's install, the render and Codex's uninstall are captioned on the codex side, Claude's on the claude side, and no status-row note is captioned",
      "codexSide" in film and "--codex|environment_render" in film and "note: undefined" in film)
check("stage film: the environment render's caption sits ABOVE its line (it is the bottom line of the codex pane, no room below)",
      "atBottom" in film and '"above" : "below"' in film)
check("stage card: the first and last steps tell the person to type claude and codex, and /exit",
      "type claude in the claude tab and codex in the codex tab" in card and "type /exit in the claude tab and in the codex tab" in card)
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
