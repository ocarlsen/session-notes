#!/usr/bin/env python3
"""created_record.py -- which config files install.sh itself created, so uninstall can remove them.

    created_record.py mark --dir DIR NAME [NAME ...]

install.sh calls `mark` before it writes anything for an agent: every NAME (a path under DIR) that
does not exist yet is added, with any parent directory of it that does not exist yet to DIR/.session-notes-created.json. A NAME that already exists is never
added, so a file you had before is never recorded (a second install adds nothing for it).
bin/uninstall.py removes a recorded file only when the uninstall leaves it empty; any other emptied
file is kept with a note. An install from before this record existed has none, so those files keep
the note. The record file itself goes when its last entry does."""
import json
import os
import sys

RECORD = ".session-notes-created.json"


def _path(d):
    return os.path.join(d, RECORD)


def load(d):
    """The recorded names for DIR (a set); anything unreadable or malformed is no record."""
    try:
        with open(_path(d), encoding="utf-8") as fh:
            doc = json.load(fh)
        names = doc["created"]
        return {n for n in names if isinstance(n, str) and n and not os.path.isabs(n) and ".." not in n.split("/")}
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def _save(d, names):
    p = _path(d)
    if not names:
        if os.path.lexists(p):
            os.unlink(p)
        return
    os.makedirs(d, exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "created": sorted(names)}, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, p)


def mark(d, names):
    """Record every name under DIR that does not exist yet. Returns the names added."""
    have = load(d)
    added = []
    for n in names:
        if os.path.lexists(os.path.join(d, n)):
            continue
        # a directory that does not exist yet is install's too (uninstall drops it once it is empty)
        parts = n.split("/")
        for i in range(1, len(parts)):
            sub = "/".join(parts[:i])
            if sub not in have and sub not in added and not os.path.lexists(os.path.join(d, sub)):
                added.append(sub)
        if n not in have and n not in added:
            added.append(n)
    if added:
        _save(d, have | set(added))
    return added


def forget(d, name):
    """Drop NAME from the record; the record file goes with its last entry."""
    have = load(d)
    if name in have:
        _save(d, have - {name})


def prune(d):
    """Drop every entry whose file does not exist (install never made it, or the uninstall removed it)."""
    have = load(d)
    keep = {n for n in have if os.path.lexists(os.path.join(d, n))}
    if keep != have:
        _save(d, keep)


def main(argv):
    if len(argv) >= 4 and argv[0] == "mark" and argv[1] == "--dir":
        mark(os.path.expanduser(argv[2]), argv[3:])
        return 0
    print(__doc__.split("\n\n")[0], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
