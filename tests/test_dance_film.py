#!/usr/bin/env python3
"""The dance film's storyboard (tests/live/dance_film.ts) must stay in step with the dance.

It names each scene's chapter title and checks them against the status file's title at run time;
this offline test keeps the two lists equal, in order, and holds the storyboard to the repo's
writing rules (no em dash, no dash in a card or caption, word limits). The film itself is run
with TourKit: node <TourKit>/run.ts tests/live/dance_film.ts --check (see docs/tools.md)."""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "live"))
import dance  # noqa: E402

FILM = os.path.join(ROOT, "tests", "live", "dance_film.ts")
fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else ": " + detail))
    if not ok:
        fails.append(name)


with open(FILM, encoding="utf-8") as fh:
    src = fh.read()
scenes = re.findall(r'\{ id: "(\w+)", title: "([^"]+)",\s*\n\s*sub: "([^"]+)"', src)
check("film: ten scenes parsed", len(scenes) == 10, str(len(scenes)))
ids = [f for f, _t, _s in dance.FEATURES if f != "realdirs"]
check("film: scene ids are the dance's, in order", [s[0] for s in scenes] == ids, str([s[0] for s in scenes]))
check("film: chapter titles equal dance.py CHAPTERS",
      all(t == dance.CHAPTERS[i] for i, t, _ in scenes), str([(i, t) for i, t, _ in scenes if t != dance.CHAPTERS[i]]))
check("film: the isolation card's title is the dance's",
      'const REALDIRS = "%s"' % dance.CHAPTERS["realdirs"] in src)
check("film: sub lines are at most 22 words", all(len(s.split()) <= 22 for _i, _t, s in scenes),
      str([i for i, _t, s in scenes if len(s.split()) > 22]))
caps = re.findall(r'text: "([^"]+)"', src)
check("film: captions found", len(caps) >= 10, str(len(caps)))
check("film: captions are at most 18 words", all(len(c.split()) <= 18 for c in caps),
      str([c for c in caps if len(c.split()) > 18]))
check("film: no em or en dash anywhere", not re.search("[‒-―⸺⸻]", src))
check("film: no sound (a film with sound cannot take the 4x spans)", "sound: false" in src)
check("film: the film never kills the dance's tmux server (its agents socket is not sn-watch)",
      "agentSocket" not in src and 'tmux -L sn-watch attach -r' in src)

if fails:
    print("%d failed" % len(fails))
    sys.exit(1)
print("all passed")
