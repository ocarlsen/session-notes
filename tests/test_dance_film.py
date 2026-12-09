#!/usr/bin/env python3
"""The dance film's storyboard (tests/live/dance_film.ts) must stay in step with the dance.

It names each scene's chapter title and checks them against the status file's title at run time;
this offline test keeps the two lists equal, in order, and holds the storyboard to the repo's
writing rules (no em dash, no dash in a card or caption, word limits). The film itself is run
with TourKit: node <TourKit>/run.ts tests/live/dance_film.ts --check (see docs/tools.md)."""
import os
import re
import shutil
import subprocess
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
with open(os.path.join(ROOT, "tests", "live", "dance_film_flow.ts"), encoding="utf-8") as fh:
    flow = fh.read()
scenes = re.findall(r'\{ id: "(\w+)", title: "([^"]+)",\s*\n\s*sub: "([^"]+)"', src)
check("film: ten scenes parsed", len(scenes) == 10, str(len(scenes)))
ids = [f for f, _t, _s in dance.FEATURES if f != "realdirs"]
check("film: scene ids are the dance's, in order", [s[0] for s in scenes] == ids, str([s[0] for s in scenes]))
check("film: chapter titles equal dance.py CHAPTERS",
      all(t == dance.CHAPTERS[i] for i, t, _ in scenes), str([(i, t) for i, t, _ in scenes if t != dance.CHAPTERS[i]]))
check("film: the isolation card's title is the dance's",
      'REALDIRS = "%s"' % dance.CHAPTERS["realdirs"] in open(os.path.join(ROOT, "tests", "live", "dance_film_flow.ts"), encoding="utf-8").read())
check("film: sub lines are at most 22 words", all(len(s.split()) <= 22 for _i, _t, s in scenes),
      str([i for i, _t, s in scenes if len(s.split()) > 22]))
caps = re.findall(r'text: "([^"]+)"', src)
check("film: captions found", len(caps) >= 10, str(len(caps)))
check("film: captions are at most 18 words", all(len(c.split()) <= 18 for c in caps),
      str([c for c in caps if len(c.split()) > 18]))
check("film: no em or en dash anywhere (film and flow)", not re.search("[\u2012-\u2015\u2e3a\u2e3b]", src + flow))
flow_text = [re.search(r'%s = "([^"]+)"' % n, flow).group(1) for n in ("REALDIRS_SUB", "FINAL_CAPTION")]
check("film: the isolation sub and the final caption live in the flow file only (the film imports them)",
      all(t not in src for t in flow_text) and "FINAL_CAPTION" in src and "REALDIRS_SUB" in src)
check("film: the flow file's card and caption words are within the limits",
      len(flow_text[0].split()) <= 22 and len(flow_text[1].split()) <= 18, str(flow_text))
dance_src = open(os.path.join(ROOT, "tests", "live", "dance.py"), encoding="utf-8").read()
notes = re.findall(r"match: /([^/]+)/", src)
check("film: the three note matches are found", len(notes) == 3, str(notes))
check("film: dance.py still writes each status note the film waits for",
      all(n in dance_src for n in notes), str([n for n in notes if n not in dance_src]))
# Every install/uninstall caption anchor must match the `$ ` line the dance prints for its command
# (scene 0 and scene 9 print "$ " + the argv): a flag change in dance.py that the film misses fails here, offline.
import types  # noqa: E402
_stub = types.SimpleNamespace(bin="/sandbox/bin")
_lines = ["$ " + " ".join(a) for _l, a in dance.Dance.install_commands(_stub) + dance.Dance.uninstall_commands(_stub)]
_anchors = re.findall(r"at: /(\\\$ sh install\\\.sh[^/]*)/", src)
_unmatched = [a for a in _anchors if not any(re.search(a.replace("\\/", "/"), ln) for ln in _lines)]
check("film: the four install and uninstall caption anchors each match a command line the dance prints",
      len(_anchors) == 4 and not _unmatched, str((_anchors, _unmatched, _lines)))
check("film: no sound (a film with sound cannot take the fast spans)", "sound: false" in src)
check("film: the film never kills the dance's tmux server (its agents socket is not sn-watch)",
      "agentSocket" not in src and 'tmux -L sn-watch attach -r' in src)

check("film: the dance is started WITHOUT --no-hold-final (it must hold the table the film captions)",
      '"--scenario", "dance"]' in src and '"--no-hold-final"' not in src)
uni = src[src.index('{ id: "uninstall"'):]
rem = [ln for ln in uni.splitlines() if "Removed" in ln and "at:" in ln]
cmd = [i for i, ln in enumerate(uni.splitlines()) if "uninstall --codex/" in ln and "at:" in ln]
check("film: the uninstall count caption stands on its own line (no `after`, so it never needs the second command and its count on screen together)",
      len(rem) == 1 and "after:" not in rem[0] and "optional" not in rem[0], str(rem))
check("film: the count caption comes between the two command captions (the first uninstall's count shows while the second is held)",
      len(cmd) == 1 and uni.index("Removed") < uni.index("uninstall --codex/") and uni.index("uninstall --claude/") < uni.index("Removed"))
check("film: scenes with a card have unique captions", len(caps) == len(set(caps)))

check("film: the runner is spawned detached (its own process group)",
      re.search(r'spawn\("python3", args, \{[^}]*detached: true', src) is not None)
check("film: finish() goes through the ender (one CONT/SIGTERM for the signal handler and stop())",
      "ender.end()" in src and "makeEnder(" in src and 'dance.kill("SIGTERM")' not in src)
check("film: a second signal hurries the runner, and cards cannot re-stop it while it is ended",
      "again: () => { ender?.hurry(); }" in src and "ender.freeze(on)" in src)

# The film's live logic against a scripted runner (tests/dance_film_flow_test.ts). Needs node with type stripping.
node = shutil.which("node")
ver = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip() if node else ""
vm = re.match(r"v(\d+)\.(\d+)", ver)
major, minor = (int(vm.group(1)), int(vm.group(2))) if vm else (0, 0)
if (major, minor) >= (23, 6):  # unflagged TypeScript type stripping
    r = subprocess.run([node, os.path.join(ROOT, "tests", "dance_film_flow_test.ts")], capture_output=True, text=True, timeout=120)
    print(r.stdout.rstrip())
    check("flow: the film's live logic passes against a scripted status.json sequence", r.returncode == 0, r.stdout + r.stderr)
else:
    print("skip flow: needs node 23.6+ (type stripping); found %r" % (ver or "no node"))

if fails:
    print("%d failed" % len(fails))
    sys.exit(1)
print("all passed")
