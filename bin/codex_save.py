#!/usr/bin/env python3
"""codex_save.py -- save memory from Codex in two steps, so the desktop app never asks.

The Codex desktop app runs each chat in its own sandbox: writable in the project folder,
a per-thread scratch folder and /tmp, and nothing else. It ignores
sandbox_workspace_write.writable_roots in config.toml. So every write to
~/.codex/session-notes is an escalation, and the app asks for approval each time: the
lock, the memory file, the index line, the release. A saved approval rule matches only an
exact command line (the app wraps every command in `/bin/zsh -lc "<command>"`), so a
command whose arguments change can never be approved once and for all.

This splits a save into:

  stage   python3 <repo>/bin/codex_save.py stage --store global|project ...  < content
          Queues one change in /tmp/session-notes-<uid>/<thread>/ (below home-<hash>/ when HOME is
          not the account's own home). Writes only /tmp, which
          the sandbox allows, so it never asks. The arguments may differ every time.

  commit  python3 <repo>/bin/codex_save.py commit
          Always exactly this text, so one saved rule (install.sh --codex offers it)
          approves it for good. It takes the reflect lock (waiting for another holder),
          applies this thread's queue in order, releases the lock and clears the queue.
          If the global store moved, that queued change is set aside in a retired-*
          folder for review and restaging against the current global store. The first
          change that fails or is skipped (stale base hash, any error) stops the commit:
          it and every change after it are moved, not deleted, into a held-* folder in the
          queue, their paths are printed with how to recover, and commit exits nonzero.
          Held changes are never applied by a later commit.

What a staged change can be:
  --file NAME.md --base SHA      a memory file (content on stdin), created or replaced, only if the
                                 file on disk still hashes to SHA (`hash --store ... --file NAME.md`
                                 prints it, or `absent` for a new file); otherwise commit holds it
  --index-line "- [T](f.md) - h" a MEMORY.md line, through append_memory_index (cap,
                                 REFERENCE routing and duplicate checks included)
  --resume --base SHA            RESUME.md replaced by stdin, only if the file on disk still
                                 hashes to SHA (`codex_save.py hash --store ...` prints it);
                                 otherwise commit skips it and says to re-read and restage.

Everything resolves under the Codex store (notes_config in codex mode), or under the shared
store root (paths.shared_stores_dir) for a scope that opted in with `shared_store = true`: that
scope's project store is the same folder Claude reads and writes. A path outside both, a name
with a slash, or MEMORY.md/REFERENCE.md as a --file is refused at stage time.
A --resume write that would leave RESUME.md over its budget (boot_budget's resume_bytes) is
refused by resume_guard at stage time and again at commit: move finished items to
RESUME-archive.md first. `--harness claude|codex` on --file stamps `harness:` frontmatter and on
--index-line prefixes the hook with `[harness]`, so the other agent knows to skip what does not
apply to it (absent = applies to all).
Commit needs CODEX_THREAD_ID (set by Codex for every command) to find its own queue.

    codex_save.py hash --store global --file feedback_x.md        # a hash, or `absent` for a new file
    codex_save.py stage --store global --file feedback_x.md --base <hash or absent> < body.md
    codex_save.py stage --store global --index-line "- [X](feedback_x.md) - hook"
    codex_save.py hash --store project
    codex_save.py stage --store project --resume --base <sha> < new_resume.md
    codex_save.py commit
    codex_save.py --selftest
"""
import argparse
import hashlib
import json
import os
import pwd
import re
import sys
import tempfile
import time

BIN = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, BIN)
# This tool exists only for Codex: never resolve Claude's stores, whatever the env says.
os.environ["SESSION_NOTES_AGENT"] = "codex"
import notes_config  # noqa: E402
import append_memory_index  # noqa: E402
import memory_hygiene_canary  # noqa: E402
import memory_index_lint  # noqa: E402
import reflect_lock  # noqa: E402
import resume_guard  # noqa: E402
import shared_store  # noqa: E402

LOCK_TIMEOUT = 15 * 60
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.md$")


class SaveError(Exception):
    pass


def queue_root():
    """The queue lives under /tmp (the only place the Codex desktop sandbox can write). The account's
    real HOME keeps the original path, so items already queued there stay found; any other HOME (a test
    or selftest under a temp HOME) gets its own folder below it, so it never shares a queue with live
    Codex threads."""
    base = os.path.join("/tmp", "session-notes-%d" % os.getuid())
    try:
        real = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        real = None
    raw = os.environ.get("HOME")
    if raw is None:
        if real is None:
            raise SaveError("HOME is not set and this user has no passwd home: set HOME to an absolute folder")
        raw = real
    if not raw or not os.path.isabs(raw):
        raise SaveError("HOME must be an absolute folder, got %r: set HOME and run again" % raw)
    home = os.path.realpath(raw)
    if real is not None and home == real:
        return base
    return os.path.join(base, "home-" + hashlib.sha256(home.encode("utf-8")).hexdigest()[:12])


_BASE_RE = re.compile(r"[0-9a-f]{64}")


def check_base(base):
    """--base is `absent` or the 64 hex characters `codex_save.py hash` prints; refuse anything else
    now, while the model can fix it (a bad value would otherwise be held at commit as 'changed')."""
    if base and base != "absent" and not _BASE_RE.fullmatch(base):
        raise SaveError("--base must be `absent` or the 64-character hash `codex_save.py hash` prints,"
                        " got %r" % base)


def _thread():
    t = (os.environ.get("CODEX_THREAD_ID") or "").strip()
    if not t or "/" in t or t.startswith("."):
        raise SaveError("CODEX_THREAD_ID is not set: run this from a Codex session")
    if t.startswith("home-"):
        raise SaveError("CODEX_THREAD_ID may not start with `home-` (that prefix names per-HOME queue folders)")
    return t


def queue_dir():
    return os.path.join(queue_root(), _thread())


def resolve_store(which, cwd=None):
    cfg = notes_config.load()
    stores = notes_config.stores_for(cwd or os.getcwd(), cfg)
    path = stores["global"] if which == "global" else stores["project"]
    if not path:
        raise SaveError("no project store for %s (not in a configured scope or a git repo);"
                        " use --store global" % (cwd or os.getcwd()))
    check_root(path, cfg)
    return path


def check_root(path, cfg):
    """A store must sit under the Codex home's session-notes folder or the shared stores root;
    anything else is refused."""
    base = os.path.join(cfg["agent"]["codex_home"], "session-notes")
    shared = cfg["paths"]["shared_stores_dir"]
    if not (notes_config._under(path, base) or notes_config._under(path, shared)):
        raise SaveError("store %s is outside %s and the shared stores root %s" % (path, base, shared))


def file_hash(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except FileNotFoundError:
        return "absent"


HARNESSES = shared_store.HARNESSES


def _new_resume_text(content):
    return content if content.endswith("\n") else content + "\n"


def guard_resume(path, content):
    """Refuse (SaveError) a RESUME.md write that leaves it over budget (resume_guard)."""
    try:
        with open(path, encoding="utf-8") as fh:
            old = fh.read()
    except FileNotFoundError:
        old = ""
    msg = resume_guard.check_write(path, old, _new_resume_text(content), cwd=os.getcwd())
    if msg:
        raise SaveError(msg)
    try:
        warn = resume_guard.codex_boot_warning(path, _new_resume_text(content), cwd=os.getcwd())
    except Exception:
        warn = None  # the signal must never break an allowed write
    if warn:
        print("codex_save: " + warn, file=sys.stderr)


_FRONTMATTER_FORM = ("---\nname: descriptive-kebab-slug\ndescription: one line saying when this is relevant\n"
                     "metadata:\n  type: user | feedback | project | reference\n---")


def check_frontmatter(name, content):
    """Refuse (SaveError) a memory file whose `type:` sits at the top level of its frontmatter: the
    canary's format is `metadata:` with `type:` nested under it. Parsed by the canary's own parser."""
    fm = memory_hygiene_canary.parse_frontmatter(content.lstrip("\ufeff"))  # a BOM must not hide the frontmatter
    if fm is not None and fm["top_type"] is not None:
        raise SaveError("%s: `type:` must be nested under `metadata:`, not at the top level of the frontmatter. "
                        "Re-stage the whole file in this form:\n%s" % (name, _FRONTMATTER_FORM))


def stage(args, content):
    store = resolve_store(args.store)
    item = {"store": store, "store_kind": args.store, "ts": time.time()}
    harness = getattr(args, "harness", None)
    if harness and not (args.file or args.index_line):
        raise SaveError("--harness goes with --file or --index-line")
    if args.file:
        if not _NAME_RE.match(args.file) or args.file in ("MEMORY.md", "REFERENCE.md", "RESUME.md"):
            raise SaveError("--file must be a plain NAME.md (not MEMORY.md, REFERENCE.md or"
                            " RESUME.md; use --index-line or --resume): %r" % args.file)
        if not content.strip():
            raise SaveError("--file needs the memory body on stdin")
        check_frontmatter(args.file, content)
        try:
            labeled = shared_store.with_harness(content, harness)
        except ValueError as exc:
            raise SaveError("%s: %s" % (args.file, exc)) from None
        check_base(args.base)
        if not args.base:
            raise SaveError("--file needs --base: the hash of %s as you read it, or `absent` for a new file"
                            " (run `codex_save.py hash --store %s --file %s` when you read it)"
                            % (args.file, args.store, args.file))
        item.update(kind="file", name=args.file, content=labeled, base=args.base)
    elif args.index_line:
        line = args.index_line.strip()
        if harness:
            if not shared_store._INDEX_RE.match(line):
                raise SaveError("--harness needs an index line shaped `- [Title](file.md) - hook`")
            line = shared_store.label_index_line(line, harness)
        # Refuse an over-cap line now, while the model can still shorten it.
        result = memory_index_lint.check_line(line)
        if not result["ok"]:
            raise SaveError(result["message"])
        item.update(kind="index", line=line, pin=bool(args.pin))
    elif args.resume:
        check_base(args.base)
        if not args.base:
            raise SaveError("--resume needs --base (from `codex_save.py hash --store ...`)")
        if not content.strip():
            raise SaveError("--resume needs the whole new RESUME.md on stdin")
        guard_resume(os.path.join(store, "RESUME.md"), content)
        item.update(kind="resume", base=args.base, content=content)
    else:
        raise SaveError("stage needs one of --file, --index-line, --resume")
    d = queue_dir()
    for attempt in range(3):
        # A concurrent commit can remove the (empty) queue dir or its per-HOME parent between any two of
        # these steps, so the whole create-then-list-then-write runs again, at most three times.
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            name = "%017.6f-%d.json" % (time.time(), os.getpid())
            if item["kind"] in ("file", "resume"):
                # Restaging the same note (or the same store's RESUME) before commit replaces the queued one IN
                # PLACE (keeping its position, so its index line still follows it); otherwise the first copy lands
                # and the correction is held.
                for old in sorted(n for n in os.listdir(d) if n.endswith(".json") and not n.startswith(".")):
                    try:
                        with open(os.path.join(d, old), encoding="utf-8") as fh:
                            prev = json.load(fh)
                    except (OSError, ValueError):
                        continue
                    if isinstance(prev, dict) and prev.get("kind") == item["kind"] \
                            and prev.get("store") == item["store"] and prev.get("name") == item.get("name"):
                        name = old
                        break
            tmp = os.path.join(d, "." + name)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(item, fh)
            os.replace(tmp, os.path.join(d, name))
            break
        except FileNotFoundError:
            if attempt == 2:
                raise
    print("staged %s for %s (run: codex_save.py commit)" % (item["kind"], store))


def _atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp-%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")
    os.replace(tmp, path)


def apply_item(item, cfg=None):
    """Apply one staged change. Returns a one-line report."""
    store = item["store"]
    check_root(store, cfg or notes_config.load())
    if item["kind"] == "file":
        path = os.path.join(store, item["name"])
        base = item.get("base")
        if base is None:
            return ("SKIPPED %s: it was staged without a base hash; hash the file,"
                    " merge, and stage --file again with --base" % path)
        if file_hash(path) != base:
            return ("SKIPPED %s: it changed since you read it (another session wrote it, or it appeared"
                    " after you staged it as new); re-read it, merge, re-hash and stage --file again" % path)
        _atomic_write(path, item["content"])
        return "wrote %s" % path
    if item["kind"] == "index":
        index = os.path.join(store, "MEMORY.md")
        added = append_memory_index.append_line(index, item["line"], pin=item.get("pin", False))
        dest = append_memory_index.target_path_for(index, item["line"], pin=item.get("pin", False))
        return ("indexed in %s" if added else "already indexed in %s") % dest
    if item["kind"] == "resume":
        path = os.path.join(store, "RESUME.md")
        now = file_hash(path)
        if now != item["base"]:
            return ("SKIPPED %s: it changed since you read it (another session wrote it);"
                    " re-read it, merge, and stage --resume again" % path)
        guard_resume(path, item["content"])
        _atomic_write(path, item["content"])
        return "wrote %s" % path
    raise SaveError("unknown staged kind %r" % item.get("kind"))


def commit_lock_paths(qdir, names, cfg=None):
    """The locks a commit takes, from the stores its queued items write (never the cwd): the state
    lock first, then <store>/.reflect.lock for each distinct item store under the shared stores
    dir, sorted, so every writer takes them in the same order as `reflect_lock.py`."""
    cfg = cfg or notes_config.load()
    root = os.path.realpath(cfg["paths"]["shared_stores_dir"])
    stores = set()
    for n in names:
        try:
            with open(os.path.join(qdir, n), encoding="utf-8") as fh:
                store = json.load(fh).get("store")
        except (OSError, ValueError):
            continue
        if isinstance(store, str) and notes_config._under(store, root) and os.path.realpath(store) != root:
            stores.add(os.path.realpath(store))
    glock = reflect_lock.global_store_lock(cfg)
    if glock:  # every reflect takes the shared global store's lock, as reflect_lock.py does
        stores.add(os.path.realpath(os.path.dirname(glock)))
    return [notes_config.state_path("reflect.lock", cfg=cfg)] + [
        os.path.join(st, ".reflect.lock") for st in sorted(stores)]


def _queued_global_store_moved(item, cfg):
    paths = cfg["paths"]
    store = os.path.realpath(item["store"])
    if store == os.path.realpath(paths["global_store"]):
        return False
    if "store_kind" in item:
        return item["store_kind"] == "global"
    # Queues created before store_kind carry only the original destination.
    return notes_config.global_shared(cfg) and store == os.path.realpath(paths["codex_global_store"])


def commit(timeout=LOCK_TIMEOUT):
    d = queue_dir()
    names = sorted(n for n in os.listdir(d) if n.endswith(".json")) if os.path.isdir(d) else []
    if not names:
        print("nothing staged for this thread")
        return 0
    cfg = notes_config.load()
    queued = set()
    for n in names:
        try:
            with open(os.path.join(d, n), encoding="utf-8") as fh:
                store = json.load(fh).get("store")
        except (OSError, ValueError):
            continue
        if isinstance(store, str) and store:
            queued.add(store)
    for st in sorted(queued):
        refusal = shared_store.check_or_record(cfg, st)
        if refusal:
            print("REFUSED: " + refusal + " (queue kept)", file=sys.stderr)
            return 2
    ident, label, pid, pid_source = reflect_lock.my_identity()
    deadline = time.monotonic() + timeout
    said = False
    while True:
        lock_list = commit_lock_paths(d, names)
        r = reflect_lock.acquire_all(ident, label, pid, pid_source, paths=lock_list)
        if r in ("acquired", "mine"):
            # The switch may finish while this commit is waiting for the state lock.
            # Confirm the other required locks against the config protected by that lock.
            stable = False
            try:
                cfg = notes_config.load()
                stable = lock_list == commit_lock_paths(d, names, cfg)
            finally:
                if not stable and r == "acquired":
                    reflect_lock.release_all(ident, label, paths=lock_list)
            if stable:
                break
            if time.monotonic() >= deadline:
                print("reflect lock locations changed; retry commit (queue kept)", file=sys.stderr)
                return 2
            continue
        if time.monotonic() >= deadline:
            print("timeout after %ds: reflect lock still held by %s; nothing written" % (timeout, r),
                  file=sys.stderr)
            return 2
        if not said:
            print("waiting for the reflect lock (held by %s)" % r)
            said = True
        time.sleep(reflect_lock.POLL_SECS)
    took_it = r == "acquired"
    rc = 0
    retired = None
    try:
        for i, n in enumerate(names):
            p = os.path.join(d, n)
            failure = None
            kind = n
            try:
                with open(p, encoding="utf-8") as fh:
                    item = json.load(fh)
                kind = item.get("kind") or n
                if _queued_global_store_moved(item, cfg):
                    if retired is None:
                        retired = tempfile.mkdtemp(prefix="retired-", dir=d)
                    saved = os.path.join(retired, n)
                    os.rename(p, saved)
                    print("SKIPPED %s: the global store moved. Saved queued change in %s. "
                          "Review the saved JSON against %s, then use codex_save.py stage --store global "
                          "to restage it. For a RESUME, merge with the current file and use its fresh hash."
                          % (item["store"], saved, cfg["paths"]["global_store"]))
                    rc = 1
                    continue
                report = apply_item(item, cfg)
                print(report)
                if report.startswith("SKIPPED"):
                    failure = report
            except Exception as exc:  # any failure stops the commit; the item is kept, never dropped
                failure = "FAILED %s: %s" % (kind, exc)
                print(failure)
            if failure is None:
                os.unlink(p)
                continue
            # Stop at the first failure: later items (an index line for a note that was not written)
            # must not land without it. Keep this item and every unprocessed one, in order.
            rc = 1
            held = tempfile.mkdtemp(prefix="held-", dir=d)
            kept = []
            for m in names[i:]:
                src = os.path.join(d, m)
                if os.path.exists(src):
                    os.rename(src, os.path.join(held, m))
                    kept.append(os.path.join(held, m))
            print("STOPPED: this change was not applied, and nothing after it was. %d queued change(s) kept, "
                  "not deleted, in %s:" % (len(kept), held))
            for k in kept:
                print("  kept: " + k)
            print("To recover: re-read the memory file(s) as they are now, merge the proposed content "
                  "(the \"content\" field in each kept JSON), re-hash with `codex_save.py hash --store ... "
                  "[--file NAME.md]`, and restage EVERY kept change in the order listed above: files and "
                  "RESUME with --base <that hash>, index lines as they are (the \"line\" field, plus \"pin\"), "
                  "then commit again. Held changes are never applied automatically.")
            break
        try:
            os.rmdir(d)  # only succeeds when the queue is empty
            if os.path.basename(os.path.dirname(d)).startswith("home-"):
                os.rmdir(os.path.dirname(d))  # a per-HOME root, only when nothing else is in it
        except OSError:
            pass
    finally:
        if took_it:
            reflect_lock.release_all(ident, label, paths=lock_list)
            print("released the reflect lock")
    return rc


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("stage")
    s.add_argument("--store", choices=["global", "project"], required=True)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--file")
    g.add_argument("--index-line")
    g.add_argument("--resume", action="store_true")
    s.add_argument("--base")
    s.add_argument("--pin", action="store_true")
    s.add_argument("--harness", choices=HARNESSES)
    h = sub.add_parser("hash")
    h.add_argument("--store", choices=["global", "project"], required=True)
    h.add_argument("--file", help="hash this memory file (NAME.md) instead of RESUME.md; `absent` if it does not exist")
    sub.add_parser("commit")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "stage":
            content = "" if args.index_line else sys.stdin.read()
            stage(args, content)
            return 0
        if args.cmd == "hash":
            name = args.file or "RESUME.md"
            if not _NAME_RE.match(name) or name in ("MEMORY.md", "REFERENCE.md"):
                raise SaveError("--file must be a plain NAME.md (not MEMORY.md or REFERENCE.md): %r" % name)
            target = os.path.join(resolve_store(args.store), name)
            try:
                print(file_hash(target))
            except OSError as exc:
                raise SaveError("cannot hash %s: %s" % (target, exc.strerror or exc)) from None
            return 0
        if args.cmd == "commit":
            return commit()
    except (SaveError, notes_config.ConfigError) as exc:
        print("codex_save: %s" % exc, file=sys.stderr)
        return 2
    ap.print_help()
    return 2


def selftest():
    import io
    import contextlib
    import subprocess
    import tempfile
    fails = []

    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(detail)))
        if not cond:
            fails.append(name)

    def run(argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        old = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main(argv)
        finally:
            sys.stdin = old
        return rc, out.getvalue(), err.getvalue()

    global queue_root
    real_queue_root = queue_root
    saved_env = {k: os.environ.get(k) for k in ("SESSION_NOTES_CONFIG", "CODEX_THREAD_ID")}
    with tempfile.TemporaryDirectory() as d:
        d = os.path.realpath(d)
        cfgf = os.path.join(d, "c.toml")
        with open(cfgf, "w") as fh:
            # resume_bytes is raised past the default Codex boot cap so a RESUME can sit under the
                # budget and still be too big for the SessionStart pack, whatever that default is
                fh.write('[paths]\nclaude_home = "%s/claude"\n[agent]\ncodex_home = "%s/codex"\n'
                         '[budgets]\nresume_bytes = %d\n'
                         % (d, d, 2 * notes_config.DEFAULTS["agent"]["codex_boot_bytes"]))
        os.environ["SESSION_NOTES_CONFIG"] = cfgf
        os.environ["CODEX_THREAD_ID"] = "thr-test"
        queue_root = lambda: os.path.join(d, "queue")  # noqa: E731
        reflect_lock.LOCK = None
        repo = os.path.join(d, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        here = os.getcwd()
        os.chdir(repo)
        try:
            g = os.path.join(d, "codex", "session-notes", "global")
            rc, out, _ = run(["stage", "--store", "global", "--file", "user_x.md", "--base", "absent"], "---\nname: x\n---\nbody\n")
            check("stage a file", rc == 0 and "staged file" in out)
            rc, _, _ = run(["stage", "--store", "global", "--index-line", "- [X](user_x.md) - hook"])
            check("stage an index line", rc == 0)
            check("nothing written before commit", not os.path.exists(os.path.join(g, "user_x.md")))
            rc, out, _ = run(["commit"])
            check("commit applies in order", rc == 0 and os.path.isfile(os.path.join(g, "user_x.md"))
                  and "- [X](user_x.md) - hook" in open(os.path.join(g, "MEMORY.md")).read())
            check("commit releases the lock", reflect_lock.read_lock()[0] is None)
            check("queue cleared", run(["commit"])[1].strip() == "nothing staged for this thread")
            check("empty queue folder removed", not os.path.exists(queue_dir()))

            rc, _, err = run(["stage", "--store", "global", "--file", "../evil.md"], "x")
            check("path traversal refused", rc == 2 and "plain NAME.md" in err)
            rc, _, err = run(["stage", "--store", "global", "--file", "MEMORY.md"], "x")
            check("MEMORY.md as a file refused", rc == 2)
            rc, _, err = run(["stage", "--store", "global", "--file", "user_t.md"],
                             "---\nname: t\ndescription: d\ntype: reference\n---\nbody\n")
            check("a top-level type: is refused with the correct form shown",
                  rc == 2 and "metadata:" in err and "  type:" in err, (rc, err))
            rc, _, err = run(["stage", "--store", "global", "--file", "user_t.md"],
                             "\ufeff---\nname: t\ndescription: d\ntype: reference\n---\nbody\n")
            check("a top-level type: behind a BOM is refused too", rc == 2 and "metadata:" in err, (rc, err))
            rc, out, _ = run(["stage", "--store", "global", "--file", "user_t.md", "--base", "absent"],
                             "---\nname: t\ndescription: d\nmetadata:\n  type: reference\n---\nbody\n")
            check("the nested metadata type is accepted", rc == 0 and "staged file" in out, (rc, out))
            run(["commit"])
            rc, _, _ = run(["stage", "--store", "global", "--index-line", "- [T](user_t.md) - type: reference"])
            check("an index line mentioning type: is unaffected", rc == 0)
            run(["commit"])
            rc, _, err = run(["stage", "--store", "global", "--index-line", "- [X](user_x.md) - " + "h" * 200])
            check("over-cap index line refused at stage time", rc == 2)

            # RESUME: applied when the base matches, skipped when another session wrote it.
            rc, base, _ = run(["hash", "--store", "project"])
            check("hash of an absent RESUME", base.strip() == "absent")
            run(["stage", "--store", "project", "--resume", "--base", base.strip()], "# RESUME\n- one\n")
            rc, out, _ = run(["commit"])
            p = notes_config.codex_project_store(repo, os.path.join(d, "codex"))
            check("resume written on a matching base", rc == 0 and "- one" in open(os.path.join(p, "RESUME.md")).read())
            rc, base, _ = run(["hash", "--store", "project"])
            run(["stage", "--store", "project", "--resume", "--base", base.strip()], "# RESUME\n- two\n")
            with open(os.path.join(p, "RESUME.md"), "a") as fh:
                fh.write("- sibling wrote this\n")
            rc, out, _ = run(["commit"])
            check("stale resume skipped, not clobbered", rc == 1 and "SKIPPED" in out
                  and "sibling wrote this" in open(os.path.join(p, "RESUME.md")).read())

            # The Codex boot cap: under resume_bytes (set above to twice the default cap) but too big for the SessionStart pack.
            rc, base, _ = run(["hash", "--store", "project"])
            rc, _, err = run(["stage", "--store", "project", "--resume", "--base", base.strip()],
                             "".join("- line %04d\n" % i for i in range(
                                 notes_config.DEFAULTS["agent"]["codex_boot_bytes"] // 12 + 50)))  # 12 chars a line: just over the cap, under resume_bytes
            check("a RESUME under the budget that Codex's boot pack would drop is refused at stage",
                  rc == 2 and "would not load in Codex" in err and "codex_boot_bytes" in err, (rc, err))

            # The 90% warning: the largest RESUME that still loads whole stages and commits, with a
            # non-blocking warning on stderr; a small one is silent.
            def lines(n):
                return "".join("- line %04d\n" % i for i in range(n))
            fit = None
            for n in range(notes_config.DEFAULTS["agent"]["codex_boot_bytes"] // 12 + 50, 500, -1):
                rc, base, _ = run(["hash", "--store", "project"])
                rc, _, err = run(["stage", "--store", "project", "--resume", "--base", base.strip()], lines(n))
                if rc == 0:
                    fit = (n, err)
                    break
            check("the largest RESUME that still loads stages with a warning, not a refusal",
                  fit is not None and "warning:" in fit[1] and "RESUME-archive.md" in fit[1], fit)
            rc, out, err = run(["commit"])
            check("commit of that RESUME succeeds and repeats the warning on stderr",
                  rc == 0 and "warning:" in err and os.path.getsize(os.path.join(p, "RESUME.md")) > 5000, (rc, err))
            rc, base, _ = run(["hash", "--store", "project"])
            rc, _, err = run(["stage", "--store", "project", "--resume", "--base", base.strip()], lines(10))
            check("a small RESUME stages silently", rc == 0 and "warning" not in err, (rc, err))
            run(["commit"])

            # Lock contention: another holder makes commit wait, then time out without writing.
            run(["stage", "--store", "global", "--file", "user_y.md", "--base", "absent"], "body\n")
            reflect_lock.try_acquire("codex-other", "other", os.getpid(), "shell")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = commit(timeout=0)
            check("held lock: commit waits and writes nothing", rc == 2
                  and not os.path.exists(os.path.join(g, "user_y.md")))
            os.unlink(reflect_lock.lock_path())
            check("queued item survives a timeout", run(["commit"])[0] == 0
                  and os.path.isfile(os.path.join(g, "user_y.md")))
            check("nothing under claude_home", not os.path.exists(os.path.join(d, "claude")))

            os.environ.pop("CODEX_THREAD_ID")
            rc, _, err = run(["commit"])
            check("no thread id refused", rc == 2 and "CODEX_THREAD_ID" in err)
        finally:
            os.chdir(here)
            queue_root = real_queue_root
            reflect_lock.LOCK = None
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    sys.exit(main())
