#!/usr/bin/env python3
"""install.sh names the agent: --claude and --codex, full by default, in either order.

Each scenario runs under a temp HOME with a temp bin dir and a stubbed launchctl first on PATH, from a
COPY of this checkout (install.sh --codex refuses a linked git worktree; a copy has no .git). Nothing
here touches the real home, the real launchctl or a real tmux server.

What it pins:
  - a plain `install.sh` and `install.sh --claude` end in the same state; `--all` is a no-op beside them
  - `--claude --codex` in one run is refused, before anything is written
  - a Claude install alone is full (every skill, every command, the optional hooks), and a Codex
    install alone is full too, so neither needs the other first
  - Claude then Codex and Codex then Claude end with the same files, links, hooks, blocks and jobs
  - uninstall in either order ends in the same state, and the first one leaves what the other still needs
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def check(name, ok, detail=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  " + str(detail)[-500:]))
    if not ok:
        FAILS.append(name)


class Box:
    """One sandbox: a home, a bin dir, a launchctl stub, all under one temp dir; repo is shared."""

    def __init__(self, tmp, name, repo):
        self.repo = repo
        self.base = os.path.join(tmp, name)
        self.home = os.path.join(self.base, "home")
        self.bin = os.path.join(self.base, "bin")
        stubs = os.path.join(self.base, "stubs")
        for d in (self.home, self.bin, stubs):
            os.makedirs(d)
        self.calls = os.path.join(self.base, "launchctl-calls.txt")
        with open(os.path.join(stubs, "launchctl"), "w") as fh:
            fh.write('#!/bin/sh\necho "$@" >> "%s"\nexit 0\n' % self.calls)
        os.chmod(os.path.join(stubs, "launchctl"), 0o755)
        py = os.path.dirname(shutil.which("python3") or "/usr/bin/python3")
        path = os.pathsep.join([stubs, py, "/usr/bin", "/bin"])
        cfg = os.path.join(self.base, "config.toml")
        open(cfg, "w").close()
        self.env = {"HOME": self.home, "PATH": path, "SESSION_NOTES_CONFIG": cfg, "TERM": "dumb",
                    "LANG": "en_US.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        if shutil.which("launchctl", path=path) != os.path.join(stubs, "launchctl"):
            raise SystemExit("FAIL the launchctl stub is not first on PATH; refusing to run install.sh")
        real_home = os.path.realpath(os.path.expanduser("~"))
        if os.path.realpath(self.home) == real_home or not os.path.realpath(self.home).startswith(os.path.realpath(tmp)):
            raise SystemExit("FAIL the sandbox home is not under the temp dir")

    def sh(self, *args):
        r = subprocess.run(["sh", "install.sh"] + list(args), cwd=self.repo, env=self.env, capture_output=True,
                           text=True, timeout=180, stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout + r.stderr

    def install(self, *flags):
        return self.sh(*flags, "--yes", "--bin-dir", self.bin)

    def state(self):
        """{relative path: content} for every file, dir and symlink under the home and bin dir, with the
        per-box paths and timestamps normalized so two boxes compare equal."""
        out = {}
        for tag, root in (("home", self.home), ("bin", self.bin)):
            for dp, dn, fn in os.walk(root):
                for name in sorted(dn + fn):
                    p = os.path.join(dp, name)
                    rel = tag + ":" + self.norm(os.path.relpath(p, root))
                    if os.path.islink(p):
                        out[rel] = "-> " + self.norm(os.readlink(p))
                    elif os.path.isdir(p):
                        out[rel] = "<dir>"
                    else:
                        with open(p, "rb") as fh:
                            out[rel] = self.norm(fh.read().decode("utf-8", "replace"))
        if os.path.exists(self.calls):
            with open(self.calls) as fh:
                out["launchctl"] = "\n".join(sorted(self.norm(ln) for ln in fh.read().splitlines()))
        return out

    def norm(self, text):
        sys.path.insert(0, os.path.join(ROOT, "bin"))
        import notes_config
        text = text.replace(notes_config.claude_project_dir(self.home), "<HOME-DASHED>")   # Claude's per-project dir name
        text = text.replace(self.home, "<HOME>").replace(self.bin, "<BIN>").replace(self.base, "<BOX>")
        text = re.sub(r"\d{8}-\d{6}(-\d+)?", "<TS>", text)   # .bak-session-notes-YYYYmmdd-HHMMSS[-n]: how many collide in a second is timing
        return re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[.\d]*Z?", "<TS>", text)


def diff_states(a, b):
    keys = sorted(set(a) | set(b))
    return [k for k in keys if a.get(k) != b.get(k)]


def state_floor_problems(st):
    """What a compared state must contain for an empty-vs-empty or half-vs-half match not to pass. Structural,
    so it holds on macOS (with LaunchAgent plists) and on Linux (without)."""
    out = []
    if "home:.claude/settings.json" not in st:
        out.append("no Claude settings.json")
    if "home:.codex/hooks.json" not in st:
        out.append("no Codex hooks.json")
    if not any(k.startswith("bin:") and v.startswith("-> ") for k, v in st.items()):
        out.append("no command link in the bin dir")
    return out


def main():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-install-agents-"))
    try:
        repo = os.path.join(tmp, "repo")
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        skills = sorted(n for n in os.listdir(os.path.join(repo, "skills"))
                        if n != "codex" and os.path.isdir(os.path.join(repo, "skills", n)))
        with open(os.path.join(repo, "install.sh")) as fh:
            src = fh.read()
        tools_all = re.search(r'TOOLS="handoff_session session_peers bcast wt"\nTOOLS_ALL="\$TOOLS((?:[^"]|\n)*)"', src)
        tools = ["handoff_session", "session_peers", "bcast", "wt"] + tools_all.group(1).replace("\\\n", " ").split()
        check("the repo has more than the three core skills and four core commands", len(skills) > 3 and len(tools) > 4)

        # --claude --codex together: refused, nothing written
        b = Box(tmp, "both", repo)
        rc, out = b.install("--claude", "--codex")
        check("--claude --codex together is refused (exit 2, names both flags, run once per agent)",
              rc == 2 and "--claude" in out and "--codex" in out and "once per agent" in out, out)
        check("a refused run writes nothing", b.state() == {}, sorted(b.state()))
        rc, out = b.sh("--uninstall", "--claude", "--codex", "--yes")
        check("--uninstall --claude --codex is refused too", rc != 0 and "--claude" in out, out)

        # plain, --claude and --all: one state
        plain, cl, al = Box(tmp, "plain", repo), Box(tmp, "claude", repo), Box(tmp, "all", repo)
        rcs = [plain.sh("--yes", "--bin-dir", plain.bin)[0], cl.install("--claude")[0], al.install("--all")[0]]
        check("plain, --claude and --all installs all exit 0", rcs == [0, 0, 0], rcs)
        sp, sc, sa = plain.state(), cl.state(), al.state()
        check("a plain install equals --claude", not diff_states(sp, sc), diff_states(sp, sc)[:5])
        check("--all is a no-op: it equals --claude", not diff_states(sa, sc), diff_states(sa, sc)[:5])

        # a Claude install alone is full
        got_skills = sorted(os.listdir(os.path.join(cl.home, ".claude", "skills")))
        check("--claude alone links every skill in skills/", got_skills == skills, (got_skills, skills))
        missing = [t for t in tools if not os.path.islink(os.path.join(cl.bin, t))]
        check("--claude alone links every command into --bin-dir", not missing, missing)
        settings = open(os.path.join(cl.home, ".claude", "settings.json")).read()
        check("--claude alone registers the optional hooks (time_sense, em_dash_guard)",
              "time_sense" in settings and "em_dash_guard" in settings)
        check("--claude alone writes nothing under ~/.codex", not os.path.exists(os.path.join(cl.home, ".codex")))

        # Codex alone is full and needs no Claude
        cx = Box(tmp, "codex", repo)
        rc, out = cx.install("--codex")
        missing = [t for t in tools if not os.path.islink(os.path.join(cx.bin, t))]
        check("--codex alone: exit 0, every command linked, nothing under ~/.claude",
              rc == 0 and not missing and not os.path.exists(os.path.join(cx.home, ".claude")), (rc, missing, out[-300:]))

        # order independence of install
        ab, ba = Box(tmp, "claude-first", repo), Box(tmp, "codex-first", repo)
        r1 = [ab.install("--claude")[0], ab.install("--codex")[0]]
        r2 = [ba.install("--codex")[0], ba.install("--claude")[0]]
        check("both install orders exit 0", r1 == [0, 0] and r2 == [0, 0], (r1, r2))
        s_ab, s_ba = ab.state(), ba.state()
        d = diff_states(s_ab, s_ba)
        floor = state_floor_problems(s_ab) + state_floor_problems(s_ba)
        check("both order states hold what makes the comparison meaningful (Claude settings, Codex hooks, a command link)",
              not floor, floor)
        check("Claude then Codex ends with the same files, links, hooks, blocks and jobs as Codex then Claude",
              not d, d[:6])
        # each order is a superset of each agent alone, so neither install is cut down by the other
        for label, box in (("claude-first", ab), ("codex-first", ba)):
            st = box.state()
            only_cl = [k for k in sc if k.startswith("home:.claude") and k not in st]
            only_cx = [k for k in cx.state() if k.startswith("home:.codex") and k not in st]
            check("%s keeps everything each agent's own install makes" % label, not only_cl and not only_cx,
                  (only_cl[:3], only_cx[:3]))

        # uninstall in either order
        for box in (ab, ba):
            box.base_state = box.state()
        rc_c1, out_c1 = ab.sh("--uninstall", "--claude", "--yes", "--bin-dir", ab.bin)
        rc_x1, out_x1 = ab.sh("--uninstall", "--codex", "--yes", "--bin-dir", ab.bin)
        rc_x2, out_x2 = ba.sh("--uninstall", "--codex", "--yes", "--bin-dir", ba.bin)
        rc_c2, out_c2 = ba.sh("--uninstall", "--claude", "--yes", "--bin-dir", ba.bin)
        check("uninstall exits 0 in both orders", [rc_c1, rc_x1, rc_x2, rc_c2] == [0, 0, 0, 0],
              (out_c1[-200:], out_x1[-200:], out_x2[-200:], out_c2[-200:]))
        check("the first uninstall leaves the shared links and says why, in either order",
              "left:" in out_c1 and "Codex" in out_c1 and "left:" in out_x2 and "Claude" in out_x2,
              (out_c1[-400:], out_x2[-400:]))
        du = diff_states(ab.state(), ba.state())
        check("uninstall Claude then Codex ends in the same state as Codex then Claude", not du, du[:6])
        links_left = [k for k, v in ab.state().items() if k.startswith("bin:") and v.startswith("-> ")]
        check("after both uninstalls no command link remains", not links_left, links_left)
        # after only the first uninstall, the other agent still has its commands
        mid1, mid2 = Box(tmp, "mid1", repo), Box(tmp, "mid2", repo)
        for m in (mid1, mid2):
            m.install("--claude")
            m.install("--codex")
        mid1.sh("--uninstall", "--claude", "--yes", "--bin-dir", mid1.bin)
        mid2.sh("--uninstall", "--codex", "--yes", "--bin-dir", mid2.bin)
        for label, m in (("claude uninstalled first", mid1), ("codex uninstalled first", mid2)):
            missing = [t for t in tools if not os.path.islink(os.path.join(m.bin, t))]
            check("%s: the commands the other agent needs are still linked" % label, not missing, missing)
        check("claude uninstalled first: the Codex install is intact",
              os.path.exists(os.path.join(mid1.home, ".codex", "hooks.json"))
              and os.path.islink(os.path.join(mid1.home, ".codex", "skills", "reflect")))
        check("codex uninstalled first: the Claude skills are intact",
              sorted(os.listdir(os.path.join(mid2.home, ".claude", "skills"))) == skills)

        # --- a linked git worktree is refused by either agent's install, before any write (#260) ---
        gitrepo = os.path.join(tmp, "gitrepo")
        shutil.copytree(ROOT, gitrepo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        gitenv = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        gitc = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], gitc + ["commit", "-q", "-m", "x"]):
            subprocess.run(cmd, cwd=gitrepo, env=gitenv, check=True, capture_output=True)
        gitwt = os.path.join(tmp, "gitwt")
        subprocess.run(["git", "worktree", "add", "-q", "-b", "side", gitwt], cwd=gitrepo, env=gitenv,
                       check=True, capture_output=True)
        for flag in ("--claude", "--codex"):
            for repo_dir, label, want in ((gitwt, "a linked worktree", 1), (gitrepo, "a plain clone", 0)):
                b = Box(tmp, "wt%s%d" % (flag.strip("-"), want), repo_dir)
                rc, out = b.sh(flag, "--dry-run", "--bin-dir", b.bin)
                check("install.sh %s from %s: %s" % (flag, label, "refused" if want else "accepted"),
                      (rc == 0) == (want == 0) and ("linked git worktree" in out) == bool(want), (rc, out[-400:]))
                if want:
                    check("install.sh %s from a linked worktree: refused before any write or step" % flag,
                          not b.state() and "would:" not in out, (b.state(), out[-300:]))

        # --- the end-of-install summary of skipped links ---
        clean = Box(tmp, "skipclean", repo)
        rc, out = clean.install("--claude")
        check("a clean Claude install prints no 'Not linked' summary", rc == 0 and "Not linked" not in out, out[-400:])
        sk = Box(tmp, "skipsome", repo)
        os.makedirs(os.path.join(sk.home, ".claude", "skills", "reflect"))
        elsewhere = os.path.join(sk.base, "elsewhere")
        os.makedirs(elsewhere)
        os.makedirs(sk.bin, exist_ok=True)
        os.symlink(elsewhere, os.path.join(sk.bin, "wt"))
        rc, out = sk.install("--claude")
        tail = out.split("Not linked", 1)[1] if "Not linked" in out else ""
        check("a real dir and a foreign symlink in the way are listed once, with the fix, in the summary",
              rc == 0 and out.count("Not linked") == 1 and "  ~/.claude/skills/reflect\n" in tail
              and "wt\n" in tail and "move each aside" in tail and "skip: " in out, out[-700:])
        dry = Box(tmp, "skipdry", repo)
        os.makedirs(os.path.join(dry.home, ".codex", "skills", "reflect"))
        rc, out = dry.sh("--codex", "--dry-run")
        check("a Codex --dry-run lists the skipped skill too",
              rc == 0 and "Not linked" in out and "~/.codex/skills/reflect" in out.split("Not linked", 1)[1], out[-500:])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n%d failed" % len(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
