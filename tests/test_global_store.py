#!/usr/bin/env python3
"""The shared GLOBAL store (session-notes #118): the switch, the resolver, the Codex second
SessionStart handler, the reflect lock, the CLAUDE.md import block, and the launch-folder warning.

Every case runs under a temp HOME with a config of its own, and every path a case writes is
asserted to sit under that sandbox. install.sh runs only with --dry-run; nothing here touches the
real ~/.claude, ~/.codex, ~/.config/session-notes or ~/.local/{share,state}/session-notes, and no
Codex live row runs."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


_COPY = []


def install_sh():
    """install.sh from a .git-free copy of this checkout: install.sh refuses a linked git worktree
    (#260), and every wt worktree is one. One copy per run, removed at exit."""
    if not _COPY:
        import atexit
        import shutil
        d = os.path.realpath(tempfile.mkdtemp(prefix="sn-install-copy-"))
        atexit.register(shutil.rmtree, d, True)
        shutil.copytree(ROOT, os.path.join(d, "repo"), ignore=shutil.ignore_patterns(".git", "__pycache__"))
        _COPY.append(os.path.join(d, "repo", "install.sh"))
    return _COPY[0]
BIN, HOOKS = os.path.join(ROOT, "bin"), os.path.join(ROOT, "hooks")
sys.path.insert(0, BIN)
sys.path.insert(0, HOOKS)
FAILS = []


def check(name, ok, detail=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  " + str(detail)[:1200]))
    if not ok:
        FAILS.append(name)


def snap(*dirs):
    out = {}
    for top in dirs:
        for cur, _d, fs in os.walk(top):
            for f in fs:
                p = os.path.join(cur, f)
                if os.path.islink(p):
                    out[p] = "link:" + os.readlink(p)
                else:
                    with open(p, "rb") as fh:
                        out[p] = hashlib.sha256(fh.read()).hexdigest()
    return out


def w(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def r(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class Box:
    """One sandbox: HOME, a config, both agent homes (claude/codex dirs exist unless told)."""

    def __init__(self, tmp, name, extra="", claude=True, codex=True):
        self.home = os.path.join(tmp, name)
        os.makedirs(self.home)
        self.claude, self.codex = os.path.join(self.home, ".claude"), os.path.join(self.home, ".codex")
        if claude:
            os.makedirs(self.claude)
        if codex:
            os.makedirs(self.codex)
        self.cfg = os.path.join(self.home, "config.toml")
        w(self.cfg, extra)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("SESSION_NOTES_", "CLAUDE_", "CODEX_", "TMUX"))}
        self.env.update(HOME=self.home, SESSION_NOTES_CONFIG=self.cfg, TERM="dumb", PYTHONDONTWRITEBYTECODE="1")
        import notes_config
        os.environ["HOME"] = self.home          # in-process load() expands ~ from the PROCESS home
        self.slug = notes_config.encode_project_dir("~")
        self.shared = os.path.join(self.home, ".local", "share", "session-notes", "stores", self.slug)
        self.old_claude = os.path.join(self.claude, "projects", notes_config.claude_project_dir("~"), "memory")
        self.old_codex = os.path.join(self.codex, "session-notes", "global")

    def run(self, script, *args, agent=None, cwd=None, stdin=""):
        env = dict(self.env)
        if agent:
            env["SESSION_NOTES_AGENT"] = agent
        p = subprocess.run([sys.executable, script] + list(args), env=env, cwd=cwd or self.home,
                           input=stdin, capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout, p.stderr

    def under(self, paths):
        return all(os.path.realpath(p).startswith(os.path.realpath(self.home) + os.sep) for p in paths)


SS = os.path.join(BIN, "shared_store.py")
RB = os.path.join(BIN, "rules_block.py")


def seed_old(b):
    w(os.path.join(b.old_claude, "MEMORY.md"), "# Index\n\n- [Tabs](tabs.md) - tabs over spaces\n")
    w(os.path.join(b.old_claude, "RESUME.md"), "# RESUME\n\n- claude line\n")
    w(os.path.join(b.old_claude, "tabs.md"), "---\nname: tabs\n---\ntabs\n")
    w(os.path.join(b.old_codex, "MEMORY.md"), "# Index\n\n- [Quiet](quiet.md) - codex fact\n")
    w(os.path.join(b.old_codex, "quiet.md"), "---\nname: quiet\n---\nquiet\n")


def test_switch(tmp):
    # state words
    b = Box(tmp, "single", codex=False)
    check("global-state: only one agent home -> single-agent", b.run(SS, "global-state")[1].strip() == "single-agent")
    b = Box(tmp, "new")
    check("global-state: both agents, no old content -> new", b.run(SS, "global-state")[1].strip() == "new")
    seed_old(b)
    check("global-state: old content -> upgrade", b.run(SS, "global-state")[1].strip() == "upgrade")

    # plan: says it is shared in EVERY folder, isolated scopes too; writes nothing; names old import lines
    w(os.path.join(b.claude, "CLAUDE.md"), "# mine\n@%s/MEMORY.md\n" % b.old_claude)
    before = snap(b.home)
    rc, out, err = b.run(SS, "global-plan")
    check("global-plan: dry run, exit 0, writes nothing", rc == 0 and snap(b.home) == before, err)
    check("global-plan: says shared in EVERY folder, isolated scopes included",
          "SHARED IN EVERY FOLDER" in out and "isolated scopes included" in out
          and 'a scope with live = "none" still never shares its SCOPE store' in out, out)
    check("global-plan: names the old @import line to remove and the old stores' fate",
          "REMOVE `@%s/MEMORY.md`" % b.old_claude in out and "copied, never moved" in out, out)

    # enable: copy, verify, then config; old stores byte-identical afterwards
    olds = snap(b.old_claude, b.old_codex)
    rc, out, err = b.run(SS, "enable-global")
    check("enable-global: exit 0", rc == 0, out + err)
    check("enable-global: old stores untouched (every byte)", snap(b.old_claude, b.old_codex) == olds)
    check("enable-global: both stores' entries merged into the shared store",
          os.path.isfile(os.path.join(b.shared, "tabs.md")) and os.path.isfile(os.path.join(b.shared, "quiet.md"))
          and "tabs over spaces" in r(os.path.join(b.shared, "MEMORY.md"))
          and "codex fact" in r(os.path.join(b.shared, "MEMORY.md"))
          and "claude line" in r(os.path.join(b.shared, "RESUME.md")))
    cfg_text = r(b.cfg)
    check("enable-global: a marked [global] block in the config, and a backup of the old config",
          "session-notes:global-store begin" in cfg_text and "[global]\nshared = true" in cfg_text
          and any(n.startswith("config.toml.bak-session-notes") for n in os.listdir(b.home)))
    check("enable-global: everything written sits under the sandbox", b.under(snap(b.home).keys()))
    import notes_config
    os.environ["HOME"] = b.home
    cc = notes_config.load(b.cfg, env={"SESSION_NOTES_AGENT": "claude"})
    cx = notes_config.load(b.cfg, env={"SESSION_NOTES_AGENT": "codex"})
    check("both agents now resolve the shared global store",
          cc["paths"]["global_store"] == cx["paths"]["global_store"] == b.shared)
    check("global-state afterwards: shared", b.run(SS, "global-state")[1].strip() == "shared")
    check("enable-global again: already shared, nothing changes",
          b.run(SS, "enable-global")[1].startswith("already shared") and r(b.cfg) == cfg_text)

    # refusals leave NOTHING written: a symlink, an unknown file, an existing [global] table
    for tag, mk in (("a symlinked memory file", lambda x: os.symlink(os.path.join(x.old_claude, "tabs.md"),
                                                                       os.path.join(x.old_claude, "link.md"))),
                    ("an unknown file", lambda x: w(os.path.join(x.old_codex, "notes.txt"), "x")),
                    ("a subfolder", lambda x: os.makedirs(os.path.join(x.old_codex, "sub")))):
        bb = Box(tmp, "refuse-" + "-".join(tag.split()))
        seed_old(bb)
        mk(bb)
        pre = snap(bb.home)
        rc, out, err = bb.run(SS, "enable-global")
        post = snap(bb.home)
        check("enable-global refuses %s: exit nonzero, nothing written anywhere" % tag,
              rc != 0 and post == pre and not os.path.exists(bb.shared),
              "%s %s %s %s" % (rc, sorted(set(post) ^ set(pre)), out, err))
    bb = Box(tmp, "own-table", extra="[global]\n")
    seed_old(bb)
    pre = snap(bb.home)
    rc, out, err = bb.run(SS, "enable-global")
    check("enable-global refuses an existing [global] table: nothing copied, config untouched",
          rc == 2 and snap(bb.home) == pre and "by hand" in err, out + err)
    # a writer's lock file is not a memory file
    bl = Box(tmp, "lockfile")
    seed_old(bl)
    w(os.path.join(bl.old_claude, "RESUME.md.lock"), "{}")
    check("a *.md.lock file in an old store is skipped, not an unknown file",
          bl.run(SS, "enable-global")[0] == 0 and not os.path.exists(os.path.join(bl.shared, "RESUME.md.lock")))
    # a new install: nothing to merge, the shared store is still created and the switch made
    bn = Box(tmp, "fresh")
    rc, out, err = bn.run(SS, "enable-global")
    check("enable-global on a new install (no old stores): shared, nothing to merge",
          rc == 0 and "shared = true" in r(bn.cfg) and os.path.isdir(bn.shared), out + err)


def test_global_import(tmp):
    b = Box(tmp, "imp", extra='[global]\nshared = true\n')
    md = os.path.join(b.claude, "CLAUDE.md")
    w(md, "# mine\n@~/somewhere/else.md\n")
    rc, out, _ = b.run(RB, "global-import", "--file", md, "--dry-run")
    check("global-import --dry-run: shows a diff, writes nothing", rc == 0 and "global-store:begin" in out
          and r(md) == "# mine\n@~/somewhere/else.md\n")
    rc, out, _ = b.run(RB, "global-import", "--file", md)
    text = r(md)
    check("global-import: a marked block imports the shared MEMORY.md and RESUME.md, the user's line stays",
          rc == 0 and "@~/somewhere/else.md" in text and text.count("global-store:begin") == 1
          and "@~/.local/share/session-notes/stores/%s/MEMORY.md" % b.slug in text
          and "/RESUME.md" in text and "REFERENCE.md" not in text, text)
    check("global-import: a backup copy is kept", any(".bak-session-notes" in n for n in os.listdir(b.claude)))
    check("global-import: a second run changes nothing", "unchanged" in b.run(RB, "global-import", "--file", md)[1])
    # the user wires the lines by hand: the block is removed, never duplicated
    import rules_block as rb
    w(md, text.split(rb.GLOBAL_BEGIN)[0]
      + "@~/.local/share/session-notes/stores/%s/MEMORY.md\n@~/.local/share/session-notes/stores/%s/RESUME.md\n"
      % (b.slug, b.slug) + rb.GLOBAL_BEGIN + "\n@stale\n" + rb.GLOBAL_END + "\n")
    b.run(RB, "global-import", "--file", md)
    check("global-import: lines wired by hand outside the block remove a stale block",
          rb.GLOBAL_BEGIN not in r(md) and r(md).count("MEMORY.md") == 1, r(md))
    w(md, "x\n" + rb.GLOBAL_BEGIN + "\n")
    rc, out, err = b.run(RB, "global-import", "--file", md)
    check("global-import: a damaged block (one marker) is refused, file untouched",
          rc == 2 and r(md) == "x\n" + rb.GLOBAL_BEGIN + "\n", err)
    check("global-import: only the sandbox was written", b.under(snap(b.home).keys()))


def test_codex_handlers(tmp):
    import notes_config
    import codex_hooks
    saved = os.environ.get("SESSION_NOTES_AGENT")
    b = Box(tmp, "hooks", extra='[agent]\ncodex_boot_bytes = 2000\n[live]\npath = "%s/live.md"\n' % tmp)
    seed_old(b)
    os.environ["SESSION_NOTES_CONFIG"] = b.cfg
    import codex_global_start as gs
    import codex_session_start as css
    if saved is None:
        os.environ.pop("SESSION_NOTES_AGENT", None)
    else:
        os.environ["SESSION_NOTES_AGENT"] = saved
    cx = lambda: notes_config.load(b.cfg, env={"SESSION_NOTES_AGENT": "codex"})
    check("global handler is silent while the global store is not shared", gs.plan_global(cx()) == ("", []))
    check("project handler still loads the Codex global store when not shared",
          "codex fact" in css.build_context(b.home, cx()))
    w(b.cfg, r(b.cfg) + "[global]\nshared = true\n")
    w(os.path.join(b.shared, "MEMORY.md"), "# Index\n" + "".join("- [T%d](t%d.md) - hook %d\n" % (i, i, i)
                                                                  for i in range(1200)))
    w(os.path.join(b.shared, "RESUME.md"), "# RESUME\n\n- global resume line\n")
    w(os.path.join(b.shared, "REFERENCE.md"), "# Ref\n- cold\n")
    cfg = cx()
    text, ents = gs.plan_global(cfg)
    memory_chars = len(r(os.path.join(b.shared, "MEMORY.md")))
    check("the index is bigger than the project handler's whole 2000-char cap, yet loads WHOLE",
          memory_chars > 20000 and "hook 1199" in text and "global resume line" in text
          and [(os.path.basename(e["path"]), e["status"]) for e in ents]
          == [("MEMORY.md", "loaded"), ("RESUME.md", "loaded")], [e["status"] for e in ents])
    check("REFERENCE.md stays the cold index: named, never loaded",
          "REFERENCE.md" in text and "- cold" not in text)
    check("the global output is under its own cap, which is 30,000 tokens at the project ratio",
          len(text) <= codex_hooks.GLOBAL_BOOT_BYTES == 90000 and codex_hooks.GLOBAL_CONTEXT_TOKENS == 30000)
    check("project handler no longer loads the global store (its cap and live block are unchanged)",
          "hook 1199" not in css.build_context(b.home, cfg) and "global resume line" not in css.build_context(b.home, cfg)
          and cfg["agent"]["codex_boot_bytes"] == 2000)
    w(os.path.join(b.shared, "MEMORY.md"), "# Index\n" + "x" * (codex_hooks.GLOBAL_BOOT_BYTES + 10))
    text2, ents2 = gs.plan_global(cfg)
    check("an index past the global cap becomes a pointer, and the RESUME still loads",
          ents2[0]["status"] == "dropped" and "NOT loaded" in text2 and "global resume line" in text2)
    # the hook end to end: JSON on stdout, nothing outside the sandbox written
    rc, out, err = b.run(os.path.join(HOOKS, "codex_global_start.py"), stdin="{}")
    check("the hook script prints one additionalContext JSON object", rc == 0
          and json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith("session-notes GLOBAL"), out + err)
    # registration: a second handler with an explicit limit; the project handler's entry is unchanged
    d = codex_hooks.desired("/opt/bin/session-notes")["SessionStart"]
    flat = [h for g in d for h in g["hooks"]]
    proj = next(h for h in flat if h["command"].endswith("hook codex_session_start"))
    glob = next(h for h in flat if h["command"].endswith("hook codex_global_start"))
    check("hooks.json: the project handler's additionalContextLimit follows codex_boot_bytes",
          proj["additionalContextLimit"] == codex_hooks.context_tokens(
              cfg["agent"]["codex_boot_bytes"]) and proj["timeout"] == 10)
    check("hooks.json: the global handler is a SECOND handler with additionalContextLimit 30000",
          glob["additionalContextLimit"] == 30000 and glob is not proj)
    check("hooks.json: launch_warning is registered on SessionStart",
          any(h["command"].endswith("hook launch_warning") for h in flat))
    check("hooks.json: every registered hook name resolves to a script in hooks/",
          all(os.path.isfile(os.path.join(HOOKS, n)) for n in codex_hooks.OWNED))
    os.environ.pop("SESSION_NOTES_CONFIG", None)


def test_launch_warning(tmp):
    gitc = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    scope, flat, plain = (os.path.join(tmp, n) for n in ("lwscope", "lwflat", "lwplain"))
    nested = os.path.join(scope, "checkout")
    for x in (nested, flat, plain, os.path.join(nested, "sub"), os.path.join(scope, "docs"), os.path.join(tmp, "lwoutside")):
        os.makedirs(x, exist_ok=True)
    for x in (nested, flat):
        subprocess.run(gitc + ["init", "-q", x], check=True)
    # the shared-store offer is off here: tests/test_shared_offer.py covers it
    b = Box(tmp, "lw", extra='[[scopes]]\nname = "s"\nroot = "%s"\nshared_store_offer = false\n'
                             '[[scopes]]\nname = "f"\nroot = "%s"\nshared_store_offer = false\n'
                             '[[scopes]]\nname = "p"\nroot = "%s"\nshared_store_offer = false\n' % (scope, flat, plain))
    hook = os.path.join(HOOKS, "launch_warning.py")

    def run(cwd, agent):
        rc, out, err = b.run(hook, agent=agent, stdin=json.dumps({"cwd": cwd}))
        return rc, out, err

    for agent in ("claude", "codex"):
        rc, out, err = run(os.path.join(nested, "sub"), agent)
        obj = json.loads(out) if out.strip() else {}
        line = obj.get("hookSpecificOutput", {}).get("additionalContext", "")
        check("%s: a checkout nested under a scope root prints ONE warning line" % agent,
              rc == 0 and out.count("\n") == 1 and line.count("\n") == 0 and scope in line
              and "may not load here" in line and ("systemMessage" in obj) == (agent == "claude"), out + err)
        for tag, cwd in (("the scope root", scope), ("a plain subfolder", os.path.join(scope, "docs")),
                         ("outside every scope", os.path.join(tmp, "lwoutside")),
                         ("a scope root that is its own git root", flat), ("a scope root with no git", plain)):
            rc, out, err = run(cwd, agent)
            check("%s: silent at %s" % (agent, tag), rc == 0 and out == "" and err == "", out + err)
    rc, out, err = b.run(hook, stdin="not json")
    check("a payload that is not JSON never fails the session", rc == 0, err)


def test_boot_budget_and_lock(tmp):
    import notes_config
    b = Box(tmp, "bb", extra='[global]\nshared = true\n')
    seed_old(b)
    rc, out, err = b.run(SS, "enable-global")
    check("boot_budget fixture migrated both old stores", rc == 0, out + err)
    BB = os.path.join(BIN, "boot_budget.py")
    w(os.path.join(b.claude, "CLAUDE.md"), "# mine\n")
    rc, out, _ = b.run(BB, "check")
    check("boot_budget: a shared global store the CLAUDE.md chain does not import is a GLOBAL STORE finding",
          rc == 1 and out.count("GLOBAL STORE: Claude's boot set does not import") == 2, out)
    b.run(RB, "global-import", "--file", os.path.join(b.claude, "CLAUDE.md"))
    # The full setup now includes the home autoMemoryDirectory line, because auto memory is on by default.
    _rc, sl, _ = b.run(SS, "settings-line", "--scope", "global")
    w(os.path.join(b.claude, "settings.local.json"), json.dumps(
        {"autoMemoryDirectory": [ln for ln in sl.splitlines() if "autoMemoryDirectory" in ln][0].split('"')[3]}))
    rc, out, _ = b.run(BB, "check")
    check("boot_budget: after global-import the check is clean", rc == 0 and "GLOBAL STORE" not in out, out)
    w(os.path.join(b.claude, "CLAUDE.md"), r(os.path.join(b.claude, "CLAUDE.md")) + "@%s/MEMORY.md\n" % b.old_claude)
    rc, out, _ = b.run(BB, "check")
    check("boot_budget: a line still importing the OLD global store is named",
          rc == 1 and "still imports" in out and "old global store" in out, out)
    rc, out, _ = b.run(BB, "--agent", "codex", "report")
    check("boot_budget --agent codex report: lists the shared global files from the global handler",
          rc == 0 and ".local/share/session-notes/stores" in out, out)

    # the reflect lock and the codex_save commit: both take <global store>/.reflect.lock
    os.environ["HOME"] = b.home
    import reflect_lock
    import codex_save
    os.environ["SESSION_NOTES_CONFIG"] = b.cfg
    cfg = notes_config.load(b.cfg, env={"SESSION_NOTES_AGENT": "codex"})
    glock = os.path.join(b.shared, ".reflect.lock")
    check("reflect_lock: the global store's lock is in the list", reflect_lock.global_store_lock(cfg) == glock)
    q = os.path.join(tmp, "qdir")
    os.makedirs(q)
    saved_tid = os.environ.get("CODEX_THREAD_ID")
    check("codex_save commit: takes the state lock, then the global lock, even for a project-only queue",
          codex_save.commit_lock_paths(q, [])[-1] == glock)
    os.environ.pop("SESSION_NOTES_CONFIG", None)
    # end to end, as Codex runs it: stage to the global store, commit, no lock left, file under the sandbox
    body = "---\nname: shared-fact\ndescription: a fact\nmetadata:\n  type: user\n---\nbody\n"
    cs = os.path.join(BIN, "codex_save.py")
    env_extra = {"CODEX_THREAD_ID": "thr-global"}
    b.env.update(env_extra)
    rc, out, err = b.run(cs, "stage", "--store", "global", "--file", "shared_fact.md", "--base", "absent", agent="codex", stdin=body)
    rc2, out2, err2 = b.run(cs, "commit", agent="codex")
    check("codex_save: stage + commit write the one shared global store",
          rc == 0 and rc2 == 0
          and r(os.path.join(b.shared, "shared_fact.md")).strip() == body.strip(), out + err + out2 + err2)
    _qroot = codex_save.queue_root()  # HOME is the Box's here: a home-* folder; clear it if the commit left it
    if os.path.basename(_qroot).startswith("home-"):
        shutil.rmtree(_qroot, ignore_errors=True)
    check("codex_save: the lock is released and nothing leaked outside the sandbox",
          not os.path.exists(glock) and b.under(snap(b.home).keys()), out2 + err2)
    # the approval rule: install.sh's rule text names exactly this command line, which commit still takes
    inst = r(os.path.join(ROOT, "install.sh"))
    check("codex_save commit keeps matching the saved approval rule (install.sh text unchanged)",
          'prefix_rule(pattern=["/bin/zsh", "-lc", "python3 $REPO/bin/codex_save.py commit"], decision="allow")' in inst
          and 'prefix_rule(pattern=["python3", "$REPO/bin/codex_save.py", "commit"], decision="allow")' in inst)
    if saved_tid is None:
        os.environ.pop("CODEX_THREAD_ID", None)


def test_install_dry_run(tmp):
    b = Box(tmp, "inst")
    seed_old(b)
    before = snap(b.home)
    env = dict(b.env, PATH=os.pathsep.join([os.path.dirname(shutil.which("python3") or "/usr/bin/python3"), "/usr/bin", "/bin"]))
    p = subprocess.run(["sh", install_sh(), "--dry-run"], cwd=b.home, env=env, capture_output=True,
                       text=True, stdin=subprocess.DEVNULL, timeout=180)
    out = p.stdout
    check("install.sh --dry-run: shows the global store plan with the every-folder message, writes nothing",
          p.returncode == 0 and "Global store (one store for Claude and Codex):" in out
          and "SHARED IN EVERY FOLDER" in out and snap(b.home) == before, out[-600:] + p.stderr[-300:])
    check("install.sh --dry-run: tells how to add the global @import block to CLAUDE.md",
          "5. So Claude loads the global memory store" in out
          and "bin/rules_block.py global-import --file ~/.claude/CLAUDE.md" in out, out[-600:])
    check("install.sh --dry-run: registers launch_warning on Claude's SessionStart",
          "hooks/launch_warning.py" in out and '"matcher": "startup|resume"' in out)
    bs = Box(tmp, "inst-single", codex=False)
    p = subprocess.run(["sh", install_sh(), "--dry-run"], cwd=bs.home, env=dict(env, HOME=bs.home,
                       SESSION_NOTES_CONFIG=bs.cfg), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=180)
    check("install.sh --dry-run with one agent: says nothing to share yet",
          "only one agent's home was found" in p.stdout, p.stdout[-500:])


def test_review_round_144(tmp):
    """Review round on #144 (B1, B2, B3): each assertion fails on c24f9e6."""
    import notes_config
    import codex_hooks
    saved = os.environ.get("SESSION_NOTES_AGENT")
    # B1: the real-size case (index 58,651 chars + RESUME 5,087 chars) loads with no cut and under the cap
    b = Box(tmp, "b1", extra="[global]\nshared = true\n")
    os.environ["SESSION_NOTES_CONFIG"] = b.cfg
    import codex_global_start as gs
    idx = "# Index\n" + "".join("- [T%d](t%d.md) - %s\n" % (i, i, "x" * 100) for i in range(1)) 
    idx = idx + "y" * (58651 - len(idx) - 1) + "\n"
    res = "# RESUME\n\n" + "".join("- entry %d %s\n" % (i, "z" * 40) for i in range(90))
    res = res + "q" * (5087 - len(res) - 1) + "\n"
    w(os.path.join(b.shared, "MEMORY.md"), idx)
    w(os.path.join(b.shared, "RESUME.md"), res)
    text, ents = gs.plan_global(notes_config.load(b.cfg, env={"SESSION_NOTES_AGENT": "codex"}))
    check("B1: real-size index (58,651) + RESUME (5,087) both load whole, no cut",
          len(idx) == 58651 and len(res) == 5087
          and [(os.path.basename(e["path"]), e["status"]) for e in ents] == [("MEMORY.md", "loaded"), ("RESUME.md", "loaded")]
          and "lines not shown" not in text, [(e["status"], e["reason"]) for e in ents])
    check("B1: output stays under the cap and the cap is the decided 30,000 tokens / 90,000 chars",
          len(text) <= codex_hooks.GLOBAL_BOOT_BYTES == 90000, len(text))
    if saved is None:
        os.environ.pop("SESSION_NOTES_AGENT", None)

    # B2: the flag is on, the shared store was never filled, the old stores have content
    b = Box(tmp, "b2", extra="[global]\nshared = true\n")
    seed_old(b)
    BB = os.path.join(BIN, "boot_budget.py")
    check("B2: flag on + empty shared store + old content is `unmigrated`, not `shared`",
          b.run(SS, "global-state")[1].strip() == "unmigrated")
    rc, out, err = b.run(BB, "check")
    check("B2: boot_budget check reports the empty shared store as a GLOBAL STORE finding",
          rc == 1 and "shared global store" in out and "missing or empty" in out, out + err)
    cfg_before = r(b.cfg)
    rc, out, err = b.run(SS, "enable-global")
    check("B2: enable-global on an unmigrated store copies the old stores and leaves the config alone",
          rc == 0 and os.path.isfile(os.path.join(b.shared, "MEMORY.md"))
          and "tabs over spaces" in r(os.path.join(b.shared, "MEMORY.md")) and r(b.cfg) == cfg_before
          and b.under(snap(b.home).keys()), out + err)
    check("B2: after the copy the state is `shared`", b.run(SS, "global-state")[1].strip() == "shared")
    # an existing [global] table: the plan agrees with enable-global (both refuse, plan is RED) and the text is actionable
    b = Box(tmp, "b2t", extra="[global]\nshared = false\n")
    seed_old(b)
    rc, out, err = b.run(SS, "global-plan")
    rc2, out2, err2 = b.run(SS, "enable-global")
    check("B2: an existing [global] table is a PROBLEM in the plan, and enable-global refuses with a next step",
          rc == 1 and "PROBLEM" in out and rc2 != 0 and "enable-global" in err2 and "run" in err2,
          out + err + out2 + err2)
    # a symlinked config: the plan names the real target
    b = Box(tmp, "b2l")
    seed_old(b)
    real = os.path.join(b.home, "tracked", "config.toml")
    w(real, "")
    os.remove(b.cfg)
    os.symlink(real, b.cfg)
    rc, out, err = b.run(SS, "global-plan")
    check("B2: a symlinked config: the plan names the real target file", real in out, out + err)

    # B3: shared is on, Codex's second handler is not registered
    b = Box(tmp, "b3", extra="[global]\nshared = true\n")
    w(os.path.join(b.shared, "MEMORY.md"), "# Index\n")
    w(os.path.join(b.shared, "RESUME.md"), "# RESUME\n")
    w(os.path.join(b.claude, "CLAUDE.md"), "# mine\n")
    b.run(RB, "global-import", "--file", os.path.join(b.claude, "CLAUDE.md"))
    w(os.path.join(b.codex, "hooks.json"), json.dumps({"hooks": {"SessionStart": [{"hooks": [
        {"type": "command", "command": "SESSION_NOTES_AGENT=codex x hook codex_session_start"}]}]}}))
    rc, out, err = b.run(BB, "check")
    check("B3: boot_budget check flags shared-on with no codex_global_start in hooks.json",
          rc == 1 and "codex_global_start" in out and "install.sh --codex" in out, out + err)
    rc, out, err = b.run(BB, "--agent", "codex", "check")
    check("B3: the codex-mode check flags it too", rc == 1 and "codex_global_start" in out, out + err)
    w(os.path.join(b.codex, "hooks.json"), json.dumps({"hooks": {"SessionStart": [{"hooks": [
        {"type": "command", "command": "SESSION_NOTES_AGENT=codex x hook codex_global_start"}]}]}}))
    rc, out, err = b.run(BB, "check")
    check("B3: registered handler: no finding about it", "codex_global_start" not in out, out + err)
    b = Box(tmp, "b3e")
    seed_old(b)
    rc, out, err = b.run(SS, "global-plan")
    check("B3: the plan names the Codex step", "install.sh --codex" in out or "trust" in out, out)
    rc, out, err = b.run(SS, "enable-global")
    check("B3: enable-global prints the Codex step (rerun install.sh --codex, trust the hook)",
          rc == 0 and "install.sh --codex" in out and "trust" in out, out + err)


def test_honest_output_144(tmp):
    """#144 review nits (honest output): each check fails on the pre-fix head."""
    BB = os.path.join(BIN, "boot_budget.py")
    # round 1 N5: a marked block edited to shared = false must not be reported as "shared"
    b = Box(tmp, "n5")
    seed_old(b)
    w(b.cfg, "# session-notes:global-store begin (shared_store.py enable-global wrote this block)\n"
             "[global]\nshared = false\n# session-notes:global-store end\n")
    rc, out, err = b.run(SS, "enable-global")
    check("N5: marked block says shared = false: no 'added' and no 'is now shared' claim, says it is NOT shared",
          rc == 0 and "added the [global]" not in out and "Global store is now shared" not in out
          and "NOT shared" in out, out + err)
    # round 2 N4: no old stores at all, flag on: do not claim a copy
    b = Box(tmp, "r2n4", extra="[global]\nshared = true\n")
    rc, out, err = b.run(SS, "enable-global")
    check("R2N4: no old stores: does not say the old stores are now copied, says there was nothing to copy",
          rc == 0 and "now copied" not in out and "nothing was copied" in out, out + err)
    # round 2 N3: an empty store holding a dot entry: the refusal names the hand step
    b = Box(tmp, "r2n3")
    seed_old(b)
    os.makedirs(os.path.join(b.shared, ".backups"))
    pre = snap(b.home)
    rc, out, err = b.run(SS, "enable-global")
    check("R2N3: dot entry in the empty shared store: refuses, names the hand step, writes nothing",
          rc == 2 and ".backups" in err and "By hand" in err and "mv " in err and "enable-global again" in err
          and snap(b.home) == pre, out + err)


def test_migration_followups(tmp):
    b = Box(tmp, "resume-limit")
    seed_old(b)
    w(b.cfg, '[[budget_file]]\npath = "%s/RESUME.md"\nbytes = 41\n' % b.old_claude)
    w(os.path.join(b.old_codex, "RESUME.md"), "# RESUME\n\n- codex line\n")
    for cmd in ("global-plan", "enable-global"):
        rc, out, err = b.run(SS, cmd)
        check(cmd + " warns about the merged RESUME against its followed budget",
              rc == 0 and "WARN" in out and "RESUME.md" in out and "41" in out, out + err)

    lock = os.path.join(BIN, "reflect_lock.py")
    for agent in ("claude", "codex"):
        b = Box(tmp, "busy-switch-" + agent)
        seed_old(b)
        rc, out, err = b.run(lock, "acquire", "--session", "active-reflect", agent=agent)
        check(agent + " owns the lock before switching", rc == 0, out + err)
        pre = snap(b.home)
        rc, out, err = b.run(SS, "enable-global")
        check("enable-global refuses a busy " + agent + " reflect and preserves config and stores",
              rc != 0 and snap(b.home) == pre, out + err)
        b.run(lock, "release", "--session", "active-reflect", agent=agent)
        check("enable-global succeeds after " + agent + " releases", b.run(SS, "enable-global")[0] == 0)
        w(os.path.join(b.shared, "MEMORY.md"), "edited after the copy\n")
        check("normal edits after migration keep the shared state",
              b.run(SS, "global-state")[1].strip() == "shared")

    b = Box(tmp, "write-before-copy", extra="[global]\nshared = true\n")
    seed_old(b)
    w(os.path.join(b.shared, "fresh.md"), "new memory\n")
    w(os.path.join(b.shared, "MEMORY.md"), "- [Fresh](fresh.md) - new memory\n")
    pre = snap(b.home)
    check("first write leaves uncopied old stores unmigrated",
          b.run(SS, "global-state")[1].strip() == "unmigrated")
    rc, out, err = b.run(SS, "global-plan")
    check("plan still describes the outstanding copy after a write",
          "already shared" not in out.lower() and snap(b.home) == pre, out + err)
    for agent in ("claude", "codex"):
        rc, out, err = b.run(os.path.join(BIN, "boot_budget.py"), "--agent", agent, "check")
        check(agent + " reports the outstanding copy after a write",
              rc == 1 and "enable-global" in out, out + err)
    rc, out, err = b.run(SS, "enable-global")
    check("repair refuses to overwrite the newer index and explains how to retry",
          rc != 0 and "enable-global" in err and snap(b.home) == pre
          and b.run(SS, "global-state")[1].strip() == "unmigrated", out + err)
    aside = os.path.join(b.home, "saved-before-repair")
    os.rename(b.shared, aside)
    rc, out, err = b.run(SS, "enable-global")
    check("after setting the newer files aside, retry copies both old stores and clears the finding",
          rc == 0 and b.run(SS, "global-state")[1].strip() == "shared"
          and all(os.path.isfile(os.path.join(b.shared, n)) for n in ("quiet.md", "tabs.md"))
          and r(os.path.join(aside, "fresh.md")) == "new memory\n"
          and "enable-global" not in b.run(os.path.join(BIN, "boot_budget.py"), "--agent", "codex", "check")[1],
          out + err)

    # An older/manual copy can already match exactly. Verify it and record completion once.
    os.unlink(os.path.join(b.shared, "MIGRATED-FROM.txt"))
    check("matching files alone do not claim migration",
          b.run(SS, "global-state")[1].strip() == "unmigrated")
    old_bytes = snap(b.old_claude, b.old_codex)
    rc, out, err = b.run(SS, "enable-global")
    check("a verified matching copy gains a migration record and leaves its sources untouched",
          rc == 0 and b.run(SS, "global-state")[1].strip() == "shared"
          and snap(b.old_claude, b.old_codex) == old_bytes, out + err)


def test_review_154(tmp):
    b = Box(tmp, "queued-before-switch")
    seed_old(b)
    runner = os.path.join(b.home, "run-save.py")
    queue = os.path.join(b.home, "queue")
    w(runner, "import sys\nsys.path.insert(0, %r)\nimport codex_save\n"
              "codex_save.queue_root = lambda: %r\nsys.exit(codex_save.main())\n" % (BIN, queue))
    b.env["CODEX_THREAD_ID"] = "writer"
    rc, out, err = b.run(runner, "stage", "--store", "global", "--file", "queued.md", "--base", "absent", stdin="queued work\n")
    check("stage a Codex global write before the switch", rc == 0, out + err)
    old = snap(b.old_codex)
    check("switch with a staged write", b.run(SS, "enable-global")[0] == 0)
    rc, out, err = b.run(runner, "commit")
    check("a pre-switch commit preserves pending work and the retired store",
          rc != 0 and snap(b.old_codex) == old
          and any("queued work" in r(path) for path in snap(queue)), out + err)

    staged = [path for path in snap(queue) if "queued work" in r(path)]
    check("the refusal names the saved queue item or its directory",
          len(staged) == 1 and (staged[0] in out + err or os.path.dirname(staged[0]) in out + err), out + err)
    rc, out, err = b.run(runner, "stage", "--store", "global", "--file", "after.md", "--base", "absent", stdin="after switch\n")
    check("stage a fresh write against the shared store", rc == 0, out + err)
    rc, out, err = b.run(runner, "commit")
    check("fresh commits still work while the retired write awaits recovery",
          rc == 0 and r(os.path.join(b.shared, "after.md")) == "after switch\n"
          and len(staged) == 1 and os.path.isfile(staged[0]), out + err)

    b = Box(tmp, "restored-source")
    w(os.path.join(b.old_claude, "MEMORY.md"), "# Index\n")
    check("switch while one old store is missing", b.run(SS, "enable-global")[0] == 0)
    w(os.path.join(b.old_codex, "restored.md"), "restored later\n")
    check("a restored source is outstanding until copied",
          b.run(SS, "global-state")[1].strip() == "unmigrated")

    # The original #144 receipt listed both paths even when a source was absent.
    legacy = ("Merged by shared_store.py migrate from:\n  claude: %s\n  codex:  %s\n"
              "Those stores were left untouched; delete them when you are satisfied.\n"
              "A scope manifest (the `manifest` key) was NOT copied: it stays where the config "
              "points, so do not delete it with the old store.\n")
    marker = os.path.join(b.shared, "MIGRATED-FROM.txt")
    w(marker, legacy % (b.old_claude, b.old_codex))
    check("the old receipt cannot hide a restored source that never reached the destination",
          b.run(SS, "global-state")[1].strip() == "unmigrated")

    b = Box(tmp, "legacy-receipt")
    seed_old(b)
    check("create a complete fixture for the original receipt", b.run(SS, "enable-global")[0] == 0)
    old_receipt = legacy % (b.old_claude, b.old_codex)
    w(os.path.join(b.shared, "MIGRATED-FROM.txt"), old_receipt)
    rc, out, err = b.run(SS, "enable-global")
    check("a verified older migration can be upgraded without losing the original receipt",
          rc == 0 and any(r(path) == old_receipt for path in snap(b.shared)), out + err)
    w(os.path.join(b.shared, "MEMORY.md"), "edited after the receipt upgrade\n")
    check("edits after confirming a legacy migration keep the completed state",
          b.run(SS, "global-state")[1].strip() == "shared")

    b = Box(tmp, "path-alias")
    seed_old(b)
    alias = os.path.join(b.home, "alias-parent")
    os.symlink(os.path.dirname(b.old_claude), alias)
    rc, out, err = b.run(SS, "enable-global", "--claude-store", os.path.join(alias, os.path.basename(b.old_claude)))
    check("an equivalent path to the source keeps a verified copy shared",
          rc == 0 and b.run(SS, "global-state")[1].strip() == "shared", out + err)
    marker = os.path.join(b.shared, "MIGRATED-FROM.txt")
    w(marker, "keep my recovery notes\n")
    rc, out, err = b.run(SS, "enable-global")
    check("repair preserves existing recovery notes",
          any(r(path) == "keep my recovery notes\n" for path in snap(b.shared)), out + err)

    b = Box(tmp, "edited-block")
    seed_old(b)
    rc, out, err = b.run(SS, "enable-global")
    check("switch before editing the config", rc == 0, out + err)
    edited = r(b.cfg).replace("shared = true", "shared = false").replace("\n", "\r\n")
    with open(b.cfg, "wb") as fh:
        fh.write(edited.encode())
    before = snap(b.home)
    rc, out, err = b.run(SS, "enable-global")
    check("an unchanged edited block keeps its bytes and creates no backup",
          rc == 0 and snap(b.home) == before, out + err)


def test_project_migration_retry(tmp):
    import notes_config
    b = Box(tmp, "project-retry")
    project = os.path.join(b.home, "pilot")
    os.makedirs(project)
    w(b.cfg, '[[scopes]]\nname = "pilot"\nroot = "%s"\nshared_store = true\n' % project)
    slug = notes_config.encode_project_dir(project)
    old = os.path.join(b.claude, "projects", notes_config.claude_project_dir(project), "memory")
    w(os.path.join(old, "fact.md"), "copied fact\n")
    os.makedirs(os.path.join(b.codex, "session-notes", "projects", slug))
    dest = os.path.join(os.path.dirname(b.shared), slug)
    os.makedirs(os.path.join(dest, ".backups"))
    rc, out, err = b.run(SS, "migrate", "--scope", "pilot")
    check("obstructed project migration points back to the project command",
          rc != 0 and "migrate --scope pilot" in err and "enable-global" not in err, out + err)


def main():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="sn-global-store-"))
    real_home = os.environ.get("HOME")
    try:
        for fn in (test_switch, test_global_import, test_codex_handlers, test_launch_warning,
                   test_boot_budget_and_lock, test_install_dry_run, test_review_round_144,
                   test_honest_output_144, test_migration_followups, test_review_154, test_project_migration_retry):
            fn(tmp)
    finally:
        if real_home is not None:
            os.environ["HOME"] = real_home
        shutil.rmtree(tmp, ignore_errors=True)
    print("%d failed" % len(FAILS) if FAILS else "all ok")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
