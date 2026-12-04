#!/usr/bin/env python3
"""The real-HOME guard's judgment of the consent hook's files (issue #166).

A live session's consent hook rewrites ~/.local/state/session-notes-consent/grants.json
whenever its human answers a merge question, so "grants.json is newer than the run start" is not
a leak by itself. A test that forged a grant there still is. So run_selftests.sh snapshots the
file and the seen/ names at run start (`snap`, taken BEFORE the start marker is created), and at
the end (`check`) judges the file by content, comparing grants as a multiset:
  * every grant that is new in this run must name a session that is a UUID AND already had a
    seen/<session> marker at the snapshot (a live session that had prompted before the run);
  * every grant in the end state must have a UUID-shaped session, so a forged grant left by an
    earlier run cannot become part of the baseline and pass forever;
  * a snapshot grant that is gone is fine only when the hook itself would have dropped it:
    older than the hook's KEEP (read from the hook's source, never restated here), or replaced by
    a new grant for the same PR and the same repo or the same session (add_grant, or
    consume_grant's used/head update);
  * a grants.json written during the run whose grant set did not change fails: no live hook
    write leaves the set unchanged;
  * unparseable JSON fails.
Known limit, by design: a forged grant that reuses a REAL snapshotted session id (for example the
invoking session's own id) is indistinguishable from that session's own grant.
`filter` applies the name rule to the other paths under the consent dir: only grants.json and
refusals.json (each with .lock and .<digits>.tmp siblings) are exempt; everything else is a leak.

  consent_guard.py snap   <consent_dir> <snap_dir>
  consent_guard.py check  <consent_dir> <snap_dir> <start_marker>  (one line per failure, rc 1)
  consent_guard.py filter <consent_dir>     (paths on stdin; prints the ones that are leaks)
  consent_guard.py --selftest
"""
import ast
import collections
import json
import os
import re
import shutil
import sys
import tempfile
import time

UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
GRANTS = "grants.json"
EXEMPT = re.compile(r"^(grants|refusals)\.json(\.lock|\.[0-9]+\.tmp)?$")
HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "hooks", "merge_consent.py")
UNDECODABLE = "\x00undecodable"


def hook_keep():
    """The hook's KEEP (seconds a grant is retained), evaluated from its source: nothing in the
    hook runs and no grants file is touched."""
    with open(HOOK) as fh:
        tree = ast.parse(fh.read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "KEEP" for t in node.targets):
            return float(eval(compile(ast.Expression(node.value), HOOK, "eval"), {"__builtins__": {}}))
    raise RuntimeError("KEEP not found in " + HOOK)


def _grants(text):
    """List of grant dicts, or raise ValueError. None (no file) is no grants."""
    if text is None:
        return []
    d = json.loads(text)
    g = d.get("grants") if isinstance(d, dict) else None
    if not isinstance(g, list) or not all(isinstance(x, dict) for x in g):
        raise ValueError("no top-level grants list of objects")
    return g


def _key(g):
    return json.dumps(g, sort_keys=True)


def _describe(g):
    return "session=%r pr=%r repo=%r" % (g.get("session"), g.get("pr"), g.get("repo"))


def _uuid(s):
    return isinstance(s, str) and bool(UUID.match(s))


def compare(old_text, new_text, seen, now=None, keep=None, rewritten=False):
    """Failure strings for the change from old_text to new_text (None = file absent).
    `rewritten` says the file was written during the run."""
    now = time.time() if now is None else now
    keep = hook_keep() if keep is None else keep
    try:
        new = _grants(new_text)
    except ValueError as e:
        return ["grants.json is not parseable after the run (%s)" % e]
    try:
        old = _grants(old_text)
    except ValueError:
        old = []  # the snapshot's own state; judge only the new content
    oc = collections.Counter(_key(g) for g in old)
    nc = collections.Counter(_key(g) for g in new)
    fails = []
    for g in new:
        if not _uuid(g.get("session")):
            fails.append("grants.json holds a grant whose session is not a UUID: " + _describe(g))
    for k, n in nc.items():
        if n > 1:
            fails.append("grants.json holds %d identical copies of a grant: %s" % (n, _describe(json.loads(k))))
    added = [json.loads(k) for k in (nc - oc).elements()]
    good_added = []
    for g in added:
        if _uuid(g.get("session")) and g["session"] in seen:
            good_added.append(g)
        elif _uuid(g.get("session")):
            fails.append("grants.json has a new or changed grant from a session not seen at run "
                         "start: " + _describe(g))
    for k in (oc - nc).elements():
        r = json.loads(k)
        try:
            expired = now - float(r.get("ts") or 0) > keep
        except (TypeError, ValueError):
            expired = False
        replaced = any(a.get("pr") == r.get("pr")
                       and (a.get("repo") == r.get("repo") or a.get("session") == r.get("session"))
                       for a in good_added)
        if not (expired or replaced):
            fails.append("grants.json lost a grant: " + _describe(r))
    if rewritten and old_text is not None and oc == nc:
        fails.append("grants.json was rewritten during the run but its grants did not change")
    return fails


def exempt_name(rel):
    return bool(EXEMPT.match(rel))


def filter_paths(cdir, paths):
    """The paths that are leaks: everything but the hook's own lock/temp/grants names directly
    under the consent dir."""
    prefix = cdir.rstrip("/") + "/"
    return [p for p in paths if not (p.startswith(prefix) and exempt_name(p[len(prefix):]))]


def _read(path):
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return None
    except UnicodeDecodeError:
        return UNDECODABLE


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


def check(cdir, sdir, mark, now=None):
    seen = set((_read(os.path.join(sdir, "seen.txt")) or "").split("\n"))
    path = os.path.join(cdir, GRANTS)
    try:
        rewritten = os.stat(path).st_mtime > os.stat(mark).st_mtime
    except OSError:
        rewritten = False
    return compare(_read(os.path.join(sdir, GRANTS)), _read(path), seen, now=now, rewritten=rewritten)


def selftest():
    S1 = "11111111-1111-4111-8111-111111111111"
    S2 = "22222222-2222-4222-8222-222222222222"
    NOW = 1000000.0
    KEEP = hook_keep()
    base = {"repo": "o/r", "pr": 1, "ts": NOW - 60, "prompt": "yes", "session": S1, "used": False}
    dump = lambda *gs: json.dumps({"grants": list(gs)})
    seen = {S1}
    bad = 0

    def ok(name, cond):
        nonlocal bad
        print(("ok   " if cond else "FAIL ") + name)
        bad += not cond

    def cmp(o, n, sn=seen, **kw):
        return compare(o, n, sn, now=NOW, keep=KEEP, **kw)

    old = dump(base)
    ok("KEEP is read from the hook", KEEP == 24 * 3600)
    ok("unchanged passes", cmp(old, old) == [])
    ok("absent both ways passes", cmp(None, None) == [])
    new_g = dict(base, pr=2, ts=NOW - 30)
    ok("new grant from a snapshotted session passes", cmp(old, dump(base, new_g)) == [])
    used = dict(base, used=True, used_at=NOW, head="a" * 40)
    ok("used flip on an existing grant from a snapshotted session passes", cmp(old, dump(used)) == [])
    forged = dict(base, pr=3, ts=NOW - 20, session=S2)
    ok("new grant from a session NOT in the snapshot fails", len(cmp(old, dump(base, forged))) == 1)
    ok("non-UUID session fails even if in the snapshot",
       cmp(old, dump(base, dict(new_g, session="default")), sn=seen | {"default"}) != [])
    ok("recent plain removal fails", len(cmp(old, dump())) == 1)
    ok("re-answer replacing a grant for the same session and PR passes",
       cmp(old, dump(dict(base, ts=NOW - 5))) == [])
    ok("unparseable JSON fails", len(cmp(old, "{not json")) == 1)
    ok("wrong shape fails", len(cmp(old, "[1]")) == 1)
    ok("used flip from a session not in the snapshot fails", cmp(old, dump(used), sn=set()) != [])

    stale = dict(base, pr=7, ts=NOW - KEEP - 60)
    ok("a grant older than KEEP dropped alongside a live grant passes",
       cmp(dump(stale, base), dump(base, new_g)) == [])
    ok("a grant younger than KEEP dropped for no reason fails",
       len(cmp(dump(dict(base, pr=7, ts=NOW - KEEP + 600), base), dump(base, new_g))) == 1)
    other = dict(base, pr=5, session=S2)
    ok("cross-session replacement for the same repo and PR passes",
       cmp(dump(other), dump(dict(base, pr=5, ts=NOW - 3)), sn={S1, S2}) == [])
    ok("replacement for a different PR does not excuse a removal",
       len(cmp(dump(other), dump(dict(base, pr=6, ts=NOW - 3)), sn={S1, S2})) == 1)
    ok("deleting a live grant while an unchanged one survives fails",
       len(cmp(dump(used, base), dump(used))) == 1)
    ok("exact duplicate of a live grant fails (multiset)", len(cmp(old, dump(base, base))) == 1)
    ok("rewritten with an unchanged grant set fails", len(cmp(old, old, rewritten=True)) == 1)
    ok("rewritten with a changed set passes", cmp(old, dump(base, new_g), rewritten=True) == [])
    ok("forged non-UUID grant in the baseline still fails", len(cmp(dump(base, dict(base, session="s1", pr=12)),
       dump(base, dict(base, session="s1", pr=12)))) == 1)

    for rel, want in [("grants.json", True), ("grants.json.lock", True), ("grants.json.4242.tmp", True),
                      ("other.txt", False), ("grants.json.abc.tmp", False), ("grants.json..tmp", False),
                      ("grants.json.-1.tmp", False), ("grants.json.1e5.tmp", False),
                      ("grants.json.12.tmp.bak", False), ("grants.json.lock2", False),
                      ("xgrants.json.1.tmp", False), ("seen/notuuid", False), ("sub/grants.json", False),
                      ("sub/grants.json.lock", False), ("grants.json.7.tmp.d", False),
                      ("refusals.json", True), ("refusals.json.lock", True), ("refusals.json.4242.tmp", True),
                      ("refusals.json.abc.tmp", False), ("refusals.json.lock2", False), ("sub/refusals.json", False),
                      ("refusals.jsonx", False), ("xrefusals.json", False)]:
        got = filter_paths("/c", ["/c/" + rel]) == []
        ok("name filter %s: %s" % (rel, "exempt" if want else "leak"), got == want)
    ok("name filter: a path outside the dir is a leak", filter_paths("/c", ["/d/grants.json"]) == ["/d/grants.json"])

    # end to end through snap/check with real files in a temp dir (never the real home)
    t = tempfile.mkdtemp()
    try:
        cd, sd = os.path.join(t, "c"), os.path.join(t, "snap")
        mark = os.path.join(t, "mark")
        os.makedirs(os.path.join(cd, "seen"))
        open(os.path.join(cd, "seen", S1), "w").close()
        gp = os.path.join(cd, GRANTS)
        open(gp, "w").write(old)
        snap(cd, sd)
        open(mark, "w").close()
        os.utime(mark, (1, 1))
        os.utime(gp, (1, 1))
        ok("snap/check untouched file passes", check(cd, sd, mark, now=NOW) == [])
        open(gp, "w").write(dump(base, new_g))
        ok("snap/check live-session grant passes", check(cd, sd, mark, now=NOW) == [])
        # ratchet: run 1 forges a non-UUID grant, run 2 snapshots it and rewrites the same set
        leak = dict(base, pr=12, session="s1", ts=NOW - 10)
        open(gp, "w").write(dump(base, leak))
        ok("ratchet run 1: forged grant fails", len(check(cd, sd, mark, now=NOW)) >= 1)
        sd2 = os.path.join(t, "snap2")
        snap(cd, sd2)
        ok("ratchet run 2: the forged grant in the baseline still fails", len(check(cd, sd2, mark, now=NOW)) >= 1)
        # ratchet with a UUID-shaped forged session: run 2 must fail on the rewrite
        f2 = dict(base, pr=13, session=S2, ts=NOW - 10)
        open(gp, "w").write(dump(base, f2))
        ok("ratchet (UUID) run 1: unseen session fails", len(check(cd, sd, mark, now=NOW)) == 1)
        snap(cd, sd2)
        os.utime(mark, (1, 1))
        open(gp, "w").write(dump(base, f2))  # the leak rewrites the same content
        ok("ratchet (UUID) run 2: rewrite with unchanged set fails", len(check(cd, sd2, mark, now=NOW)) == 1)
        open(gp, "wb").write(b"\xff\xfe{")
        r = check(cd, sd, mark, now=NOW)
        ok("undecodable grants.json is a failure line, not a traceback", len(r) == 1)
    finally:
        shutil.rmtree(t, ignore_errors=True)
    return 1 if bad else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a == ["--selftest"]:
        sys.exit(selftest())
    if len(a) == 3 and a[0] == "snap":
        snap(a[1], a[2])
    elif len(a) == 4 and a[0] == "check":
        f = check(a[1], a[2], a[3])
        print("\n".join(f))
        sys.exit(1 if f else 0)
    elif len(a) == 2 and a[0] == "filter":
        left = filter_paths(a[1], [p for p in sys.stdin.read().split("\n") if p])
        print("\n".join(left))
    else:
        sys.exit(__doc__)
