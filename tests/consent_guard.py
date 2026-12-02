#!/usr/bin/env python3
"""The real-HOME guard's judgment of the consent hook's grants.json (issue #166).

A live session's merge_consent hook rewrites ~/.local/state/session-notes-consent/grants.json
whenever its human answers a merge question, so "grants.json is newer than the run start" is not
a leak by itself. A test that forged a grant there still is. So run_selftests.sh snapshots the
file and the seen/ names at run start (`snap`), and at the end (`check`) every grant that is new
or changed must name a session that is a UUID AND already had a seen/<session> marker at run
start (a live session that had prompted before the run). A removed grant, unparseable JSON, or
any other session fails.

  consent_guard.py snap  <consent_dir> <snap_dir>
  consent_guard.py check <consent_dir> <snap_dir>   (prints one line per failure, rc 1 if any)
  consent_guard.py --selftest
"""
import json
import os
import re
import shutil
import sys
import tempfile

UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
GRANTS = "grants.json"


def _grants(text):
    """List of grant dicts, or raise ValueError. Empty text (no file) is no grants."""
    if text is None:
        return []
    d = json.loads(text)
    g = d.get("grants") if isinstance(d, dict) else None
    if not isinstance(g, list) or not all(isinstance(x, dict) for x in g):
        raise ValueError("no top-level grants list of objects")
    return g


def compare(old_text, new_text, seen):
    """Failure strings for the change from old_text to new_text (None = file absent)."""
    if old_text == new_text:
        return []
    try:
        old = _grants(old_text)
    except ValueError:
        old = []  # a bad snapshot is the live file's own state; judge only the new content
    try:
        new = _grants(new_text)
    except ValueError as e:
        return ["grants.json is not parseable after the run (%s)" % e]
    key = lambda g: json.dumps(g, sort_keys=True)
    old_keys = [key(g) for g in old]
    new_keys = [key(g) for g in new]
    fails = []
    for g in old:
        if key(g) not in new_keys and not _changed_in_place(g, new):
            fails.append("grants.json lost a grant: session=%r pr=%r repo=%r"
                         % (g.get("session"), g.get("pr"), g.get("repo")))
    for g in new:
        if key(g) in old_keys:
            continue
        s = g.get("session")
        if not (isinstance(s, str) and UUID.match(s) and s in seen):
            fails.append("grants.json has a new or changed grant from a session not seen at run "
                         "start: session=%r pr=%r repo=%r" % (s, g.get("pr"), g.get("repo")))
    return fails


def _changed_in_place(old_grant, new):
    """An old grant is replaced, not removed, when a new grant has the same session and PR (the
    hook replaces a live grant for the same PR when the human answers again)."""
    ident = lambda g: (g.get("session"), g.get("pr"))
    return any(ident(n) == ident(old_grant) for n in new)


def _read(path):
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return None


def snap(cdir, sdir):
    os.makedirs(sdir, exist_ok=True)
    text = _read(os.path.join(cdir, GRANTS))
    if text is not None:
        with open(os.path.join(sdir, GRANTS), "w") as fh:
            fh.write(text)
    try:
        names = sorted(os.listdir(os.path.join(cdir, "seen")))
    except OSError:
        names = []
    with open(os.path.join(sdir, "seen.txt"), "w") as fh:
        fh.write("\n".join(names))


def check(cdir, sdir):
    seen = set((_read(os.path.join(sdir, "seen.txt")) or "").split("\n"))
    return compare(_read(os.path.join(sdir, GRANTS)), _read(os.path.join(cdir, GRANTS)), seen)


def selftest():
    S1 = "11111111-1111-4111-8111-111111111111"
    S2 = "22222222-2222-4222-8222-222222222222"
    base = {"repo": "o/r", "pr": 1, "ts": 1.0, "prompt": "yes", "session": S1, "used": False}
    dump = lambda *gs: json.dumps({"grants": list(gs)})
    seen = {S1}
    bad = 0

    def ok(name, cond):
        nonlocal bad
        print(("ok   " if cond else "FAIL ") + name)
        bad += not cond

    old = dump(base)
    ok("unchanged passes", compare(old, old, seen) == [])
    ok("absent both ways passes", compare(None, None, seen) == [])
    new_g = dict(base, pr=2, ts=2.0)
    ok("new grant from a snapshotted session passes", compare(old, dump(base, new_g), seen) == [])
    used = dict(base, used=True, used_at=3.0, head="a" * 40)
    ok("used flip on an existing grant from a snapshotted session passes",
       compare(old, dump(used), seen) == [])
    forged = dict(base, pr=3, ts=3.0, session=S2)
    ok("new grant from a session NOT in the snapshot fails",
       len(compare(old, dump(base, forged), seen)) == 1)
    ok("non-UUID session fails even if in the snapshot",
       len(compare(old, dump(base, dict(new_g, session="default")), seen | {"default"})) == 1)
    ok("re-answer replacing a grant for the same session and PR passes",
       compare(old, dump(dict(base, ts=9.0)), seen) == [])
    ok("removed grant fails", len(compare(old, dump(), seen)) == 1)
    ok("unparseable JSON fails", len(compare(old, "{not json", seen)) == 1)
    ok("wrong shape fails", len(compare(old, "[1]", seen)) == 1)
    ok("used flip from a session not in the snapshot fails",
       len(compare(old, dump(used), set())) == 1)

    # end to end through snap/check with real files in a temp dir (never the real home)
    t = tempfile.mkdtemp()
    try:
        cd, sd = os.path.join(t, "c"), os.path.join(t, "snap")
        os.makedirs(os.path.join(cd, "seen"))
        open(os.path.join(cd, "seen", S1), "w").close()
        open(os.path.join(cd, GRANTS), "w").write(old)
        snap(cd, sd)
        ok("snap/check unchanged passes", check(cd, sd) == [])
        open(os.path.join(cd, GRANTS), "w").write(dump(base, new_g))
        ok("snap/check live-session grant passes", check(cd, sd) == [])
        open(os.path.join(cd, GRANTS), "w").write(dump(base, forged))
        ok("snap/check forged grant fails", len(check(cd, sd)) == 1)
        open(os.path.join(cd, "seen", S2), "w").close()  # seen AFTER the snapshot does not count
        ok("a seen marker created after run start does not excuse a grant", len(check(cd, sd)) == 1)
    finally:
        shutil.rmtree(t, ignore_errors=True)
    return 1 if bad else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a == ["--selftest"]:
        sys.exit(selftest())
    if len(a) == 3 and a[0] == "snap":
        snap(a[1], a[2])
    elif len(a) == 3 and a[0] == "check":
        f = check(a[1], a[2])
        print("\n".join(f))
        sys.exit(1 if f else 0)
    else:
        sys.exit(__doc__)
