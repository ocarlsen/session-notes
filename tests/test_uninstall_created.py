#!/usr/bin/env python3
"""A file install.sh created is removed by the uninstall when it ends empty; any other emptied file is kept.

install.sh records, before it writes, which of the agent's config files do not exist yet
(bin/created_record.py). bin/uninstall.py removes a recorded file only when the uninstall leaves it empty.
Checked here without running install.sh for real: the record tool and the uninstall run on fixture trees in
a temp dir, and `install.sh --dry-run` runs only to prove it writes no record. Red proofs run the same
scenario on a COPY of bin/ with one behaviour broken and require the matching check to FAIL there."""
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))
import rules_block  # noqa: E402
FAILS = []
REC = ".session-notes-created.json"


def check(name, ok, detail=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  " + str(detail)[-400:]))
    if not ok:
        FAILS.append(name)


def write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(text)


def rules_text():
    return ('prefix_rule(pattern=["/bin/zsh", "-lc", "python3 %s/bin/codex_save.py commit"], decision="allow")\n'
            'prefix_rule(pattern=["python3", "%s/bin/codex_save.py", "commit"], decision="allow")\n' % (ROOT, ROOT))


def agents_text():
    return "%s\nstanding rules\n%s\n" % (rules_block.BEGIN, rules_block.END)


def tool(bindir, name, *args, home):
    env = {"HOME": home, "PATH": os.environ.get("PATH", ""), "SESSION_NOTES_CONFIG": os.path.join(home, "c.toml"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([sys.executable, os.path.join(bindir, name)] + list(args), env=env, capture_output=True,
                       text=True, timeout=120, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


def scenario(bindir, case):
    """case: 'created' (record, files made after), 'unrecorded' (no record: an older install),
    'preexisting' (files were there before the mark), 'userline' (a recorded file gets a user line),
    'nothing' (marked but install wrote none of the files), 'symlink' (AGENTS.md became a link to a file
    elsewhere), 'mode' (the files are 0600), 'aliased' (the config dir is named through a symlinked root),
    'rulesdir' (rules/ existed before the install), 'rulesdirlink' (the recorded rules/ became a symlink
    to a directory elsewhere). -> dict of what the uninstall left and printed."""
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-created-"))
    try:
        home = os.path.join(tmp, "home")
        codex = os.path.join(home, ".codex")
        os.makedirs(codex)
        write(os.path.join(home, "c.toml"), "")
        alias = None
        if case == "aliased":
            alias = os.path.join(tmp, "alias")
            os.symlink(os.path.join(home, ".codex"), alias)
            codex = alias
        if case == "preexisting":
            write(os.path.join(codex, "AGENTS.md"), "")
            write(os.path.join(codex, "rules", "default.rules"), "")
        if case == "rulesdir":
            os.makedirs(os.path.join(codex, "rules"))
        if case != "unrecorded":
            rc, out = tool(bindir, "created_record.py", "mark", "--dir", codex, "config.toml", "hooks.json",
                           "AGENTS.md", "rules/default.rules", home=home)
            assert rc == 0, out
        if case != "nothing":
            write(os.path.join(codex, "AGENTS.md"), agents_text() + ("my own line\n" if case == "userline" else ""))
            write(os.path.join(codex, "rules", "default.rules"), rules_text())
        target = os.path.join(tmp, "dotfiles", "AGENTS.md")
        if case == "symlink":
            os.remove(os.path.join(codex, "AGENTS.md"))
            write(target, agents_text())
            os.symlink(target, os.path.join(codex, "AGENTS.md"))
        elsewhere = os.path.join(tmp, "dotfiles", "rules")
        if case == "rulesdirlink":
            shutil.move(os.path.join(codex, "rules"), elsewhere)
            os.symlink(elsewhere, os.path.join(codex, "rules"))
        if case == "mode":
            for f in ("AGENTS.md", os.path.join("rules", "default.rules")):
                os.chmod(os.path.join(codex, f), 0o600)
        rc, out = tool(bindir, "uninstall.py", "--repo", ROOT, "--codex", "--codex-dir", codex, "--yes", home=home)
        res = {"rc": rc, "out": out,
               "agents": os.path.exists(os.path.join(codex, "AGENTS.md")),
               "rules": os.path.exists(os.path.join(codex, "rules", "default.rules")),
               "record": os.path.exists(os.path.join(codex, REC)),
               "recorded": set(json.load(open(os.path.join(codex, REC)))["created"]) if os.path.exists(os.path.join(codex, REC)) else set(),
               "islink": os.path.islink(os.path.join(codex, "AGENTS.md")),
               "target": open(target).read() if os.path.exists(target) else None,
               "rulesdir": os.path.isdir(os.path.join(codex, "rules")),
               "rulesislink": os.path.islink(os.path.join(codex, "rules")),
               "elsewhere": os.path.isdir(elsewhere),
               "bakmodes": sorted(oct(os.stat(os.path.join(dp, f)).st_mode & 0o777) for dp, _d, fs in os.walk(codex)
                                  for f in fs if ".bak-session-notes-" in f),
               "baks": sorted(f for dp, _d, fs in os.walk(codex) for f in fs if ".bak-session-notes-" in f)}
        if res["agents"]:
            res["agents_text"] = open(os.path.join(codex, "AGENTS.md")).read()
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_cases(bindir, label):
    out = {}
    a = scenario(bindir, "created")
    out["created: both files are gone, with a backup each"] = (
        a["rc"] == 0 and not a["agents"] and not a["rules"] and len(a["baks"]) == 2, a)
    out["created: the record goes with its last entry, and no `will be empty` note is printed"] = (
        not a["record"] and "will be empty" not in a["out"], a)
    b = scenario(bindir, "unrecorded")
    out["older install, no record: the emptied files stay and each keeps today's note"] = (
        b["rc"] == 0 and b["agents"] and b["rules"] and b["out"].count("will be empty") == 2, b)
    c = scenario(bindir, "preexisting")
    out["files that existed before the install are never recorded, so they stay"] = (
        c["agents"] and c["rules"] and not c["recorded"].intersection({"AGENTS.md", "rules/default.rules"}), c)
    d = scenario(bindir, "userline")
    out["a recorded file that holds a user line is edited, not removed, and stays recorded"] = (
        d["agents"] and "my own line" in d["agents_text"] and rules_block.BEGIN not in d["agents_text"] and d["record"], d)
    e = scenario(bindir, "nothing")
    out["F1: a record for files install never wrote is pruned on the nothing-to-remove path"] = (
        e["rc"] == 0 and "Nothing to remove" in e["out"] and not e["record"], e)
    f = scenario(bindir, "symlink")
    out["F2: a recorded file that became a symlink keeps its link and loses the block in its target"] = (
        f["islink"] and f["target"] is not None and rules_block.BEGIN not in f["target"], f)
    g = scenario(bindir, "mode")
    out["F3: the removal backups keep the 0600 mode"] = (
        g["rc"] == 0 and not g["agents"] and g["bakmodes"] == ["0o600", "0o600"], g)
    h = scenario(bindir, "aliased")
    out["F4: a config dir named through a symlinked root still removes the created files"] = (
        h["rc"] == 0 and not h["agents"] and not h["rules"], h)
    i = scenario(bindir, "created")
    out["cosmetic: rules/ goes with its last file when install created it"] = (not i["rulesdir"], i)
    j = scenario(bindir, "rulesdir")
    out["cosmetic: a rules/ that existed before the install stays"] = (
        j["rulesdir"] and not j["rules"], j)
    k = scenario(bindir, "rulesdirlink")
    out["N1: a recorded rules/ that became a symlink stays, and the uninstall still exits 0"] = (
        k["rc"] == 0 and k["rulesislink"] and k["elsewhere"] and "error:" not in k["out"], k)
    return out


# ---- the live (unbroken) bin
res = run_cases(os.path.join(ROOT, "bin"), "live")
for name, (ok, detail) in res.items():
    check(name, ok, detail)

# ---- record tool
with tempfile.TemporaryDirectory() as t:
    t = os.path.realpath(t)
    home = os.path.join(t, "h")
    os.makedirs(home)
    write(os.path.join(home, "c.toml"), "")
    d = os.path.join(home, ".codex")
    write(os.path.join(d, "hooks.json"), "{}")
    tool(os.path.join(ROOT, "bin"), "created_record.py", "mark", "--dir", d, "hooks.json", "AGENTS.md", home=home)
    names = json.load(open(os.path.join(d, REC)))["created"]
    check("mark records the missing file and skips the existing one", names == ["AGENTS.md"], names)
    write(os.path.join(d, "AGENTS.md"), "x")
    tool(os.path.join(ROOT, "bin"), "created_record.py", "mark", "--dir", d, "AGENTS.md", home=home)
    names = json.load(open(os.path.join(d, REC)))["created"]
    check("a second mark after the file exists keeps the first record (an update install does not erase it)",
          names == ["AGENTS.md"], names)
    write(os.path.join(d, REC), "{not json")
    import created_record
    check("a malformed record is no record", created_record.load(d) == set())
    write(os.path.join(d, REC), json.dumps({"created": ["../escape", "/abs", "ok.md"]}))
    check("a record naming a path outside the directory is ignored for that entry", created_record.load(d) == {"ok.md"})

# ---- install.sh: marks on both paths, and a dry run writes no record
src = open(os.path.join(ROOT, "install.sh")).read()
flat = " ".join(src.replace("\\\n", " ").split())
check("install.sh marks the Codex files and the Claude files, never on a dry run",
      flat.count('[ "$DRY" = 1 ] || python3 "$REPO/bin/created_record.py" mark --dir') == 2
      and 'mark --dir "$CODEX_DIR" config.toml hooks.json AGENTS.md rules/default.rules || true' in flat
      and 'mark --dir "$CLAUDE_DIR" settings.json CLAUDE.md || true' in flat)
with tempfile.TemporaryDirectory() as t:
    t = os.path.realpath(t)
    home = os.path.join(t, "home")
    os.makedirs(home)
    write(os.path.join(home, "c.toml"), "")
    env = {"HOME": home, "PATH": os.environ.get("PATH", ""), "SESSION_NOTES_CONFIG": os.path.join(home, "c.toml"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    outs = []
    for agent in ("--claude", "--codex"):
        # --codex refuses a linked git worktree; run it from a copy without .git
        repo = os.path.join(t, "repo" + agent)
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        r = subprocess.run(["sh", "install.sh", agent, "--dry-run"], cwd=repo, env=env, capture_output=True, text=True,
                           timeout=120, stdin=subprocess.DEVNULL)
        outs.append(r.returncode)
    left = [os.path.join(dp, f) for dp, _d, fs in os.walk(home) for f in fs if f == REC]
    check("install.sh --dry-run writes no created-files record", outs == [0, 0] and not left, (outs, left))

# ---- red proofs: the same cases on a broken copy of bin/ must FAIL the matching check
def broken(name, edits):
    with tempfile.TemporaryDirectory() as t:
        b = os.path.join(t, "bin")
        shutil.copytree(os.path.join(ROOT, "bin"), b, ignore=shutil.ignore_patterns("__pycache__"))
        for fname, old, new in edits:
            p = os.path.join(b, fname)
            s = open(p).read()
            assert s.count(old) == 1, (fname, old)   # the anchor is unique, so the mutation really applies
            open(p, "w").write(s.replace(old, new))
        got = run_cases(b, name)
    return {k: v[0] for k, v in got.items()}


r1 = broken("uninstall ignores the record", [("uninstall.py", "if empty and mine and not os.path.islink(path):", "if False and mine:")])
check("red proof: an uninstall that ignores the record keeps the created files (the created-removal check fails)",
      not r1["created: both files are gone, with a backup each"])
r2 = broken("mark records existing files", [("created_record.py", "        if os.path.lexists(os.path.join(d, n)):\n            continue\n", "")])
check("red proof: a mark that records existing files removes a file you had (the preexisting check fails)",
      not r2["files that existed before the install are never recorded, so they stay"])
r3 = broken("removes any emptied recorded file", [("uninstall.py", "    empty = not new.strip() or new.strip() == \"{}\"\n",
                                                    "    empty = True\n")])
check("red proof: removing a recorded file that still holds user text fails the user-line check",
      not r3["a recorded file that holds a user line is edited, not removed, and stays recorded"])
r4 = broken("forget not called", [("uninstall.py", "            created_record.forget(*mine)\n", ""),
                      ("uninstall.py", "        created_record.prune(d)   # entries", "        pass   # entries")])
check("red proof: an uninstall that never prunes the record leaves it behind (the record check fails)",
      not r4["created: the record goes with its last entry, and no `will be empty` note is printed"])

r5 = broken("no prune when nothing to remove", [("uninstall.py", "                created_record.prune(d)\n        print(\"Nothing", "                pass\n        print(\"Nothing")])
check("red proof: no prune on the nothing-to-remove path leaves the stale record (F1 check fails)",
      not r5["F1: a record for files install never wrote is pruned on the nothing-to-remove path"])
r6 = broken("symlink unlinked", [("uninstall.py", " and not os.path.islink(path):", ":")])
check("red proof: removing a recorded symlink unlinks it and leaves its target (F2 check fails)",
      not r6["F2: a recorded file that became a symlink keeps its link and loses the block in its target"])
r7 = broken("no copymode", [("uninstall.py", "            shutil.copymode(os.path.realpath(path), bak)\n            os.unlink(path)", "            os.unlink(path)")])
check("red proof: a removal backup without copymode loosens the mode (F3 check fails)",
      not r7["F3: the removal backups keep the 0600 mode"])
r8 = broken("rules dir kept", [("uninstall.py", "if made_dir and not os.path.islink(parent) and not os.listdir(parent):", "if False:")])
check("red proof: never removing the emptied directory leaves rules/ behind (cosmetic check fails)",
      not r8["cosmetic: rules/ goes with its last file when install created it"])
r10 = broken("rmdir on a symlinked dir", [("uninstall.py", "if made_dir and not os.path.islink(parent) and not os.listdir(parent):",
                                         "if made_dir and not os.listdir(parent):")])
check("red proof: rmdir on a recorded rules/ that is a symlink errors and exits 1 (N1 check fails)",
      not r10["N1: a recorded rules/ that became a symlink stays, and the uninstall still exits 0"])
r9 = broken("rules dir always removed", [("created_record.py", "if sub not in have and sub not in added and not os.path.lexists(os.path.join(d, sub)):",
                                          "if sub not in have and sub not in added:")])
check("red proof: recording a directory that already existed removes it (the pre-existing rules/ check fails)",
      not r9["cosmetic: a rules/ that existed before the install stays"])

print("FAILED: %s" % FAILS if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
