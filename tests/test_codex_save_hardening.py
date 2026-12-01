#!/usr/bin/env python3
"""codex_save hardening: a --file edit carries a base hash, a failed item is held (never deleted) and
stops the commit, and the queue root follows HOME.

Everything runs under a temp HOME. The in-process cases point codex_save's queue into the sandbox;
the queue-root cases only compute paths and stage under two temp HOMEs, and clean up what they make
under /tmp. No install.sh, no API key, no CLI."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
sys.path.insert(0, BIN)

FAILS = []
BODY = "---\nname: x\ndescription: d\nmetadata:\n  type: user\n---\nbody\n"


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(detail)))
    if not ok:
        FAILS.append(name)


def under(path, root):
    return os.path.realpath(path).startswith(os.path.realpath(root) + os.sep)


class Sandbox:
    """codex_save in-process under a temp HOME, queue inside the sandbox."""

    def __init__(self, tmp):
        self.home = os.path.realpath(tmp)
        self.codex = os.path.join(self.home, "codex")
        self.cfg = os.path.join(self.home, "c.toml")
        with open(self.cfg, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s/claude"\n[agent]\ncodex_home = "%s"\n' % (self.home, self.codex))
        self.glob = os.path.join(self.codex, "session-notes", "global")
        self.queue = os.path.join(self.home, "queue")
        self.repo = os.path.join(self.home, "repo")
        os.makedirs(self.repo)
        subprocess.run(["git", "init", "-q", self.repo], check=True)

    def __enter__(self):
        import codex_save
        import reflect_lock
        self.cs, self.rl = codex_save, reflect_lock
        self.saved = {k: os.environ.get(k) for k in ("HOME", "SESSION_NOTES_CONFIG", "CODEX_THREAD_ID")}
        os.environ.update(HOME=self.home, SESSION_NOTES_CONFIG=self.cfg, CODEX_THREAD_ID="thr-hard")
        self.real_queue_root = codex_save.queue_root
        codex_save.queue_root = lambda: self.queue
        reflect_lock.LOCK = None
        self.here = os.getcwd()
        os.chdir(self.repo)
        return self

    def __exit__(self, *exc):
        os.chdir(self.here)
        self.cs.queue_root = self.real_queue_root
        self.rl.LOCK = None
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def run(self, argv, stdin=""):
        out, err, old = io.StringIO(), io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    rc = self.cs.main(argv)
                except SystemExit as exc:  # argparse refusing an unknown option
                    rc = exc.code
        finally:
            sys.stdin = old
        return rc, out.getvalue(), err.getvalue()

    def held(self):
        qd = os.path.join(self.queue, "thr-hard")
        found = []
        if os.path.isdir(qd):
            for n in sorted(os.listdir(qd)):
                if n.startswith("held-"):
                    found += [os.path.join(qd, n, f) for f in sorted(os.listdir(os.path.join(qd, n)))]
        return found

    def top_json(self):
        qd = os.path.join(self.queue, "thr-hard")
        return [n for n in os.listdir(qd) if n.endswith(".json")] if os.path.isdir(qd) else []


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def test_file_base(tmp):
    with Sandbox(tmp) as s:
        rc, out, err = s.run(["stage", "--store", "global", "--file", "user_a.md"], BODY)
        check("fix1: --file without --base is refused at stage time, naming the hash command",
              rc == 2 and "--base" in err and "hash" in err and "--file" in err, (rc, out, err))
        check("fix1: the refused stage queued nothing", not s.top_json())

        rc, out, err = s.run(["hash", "--store", "global", "--file", "user_a.md"])
        check("fix1: hash --file of an absent file prints absent", rc == 0 and out.strip() == "absent", (rc, out, err))

        rc, out, err = s.run(["stage", "--store", "global", "--file", "user_a.md", "--base", "absent"], BODY)
        check("fix1: --file with --base absent stages", rc == 0 and "staged file" in out, (rc, out, err))
        rc, out, err = s.run(["commit"])
        path = os.path.join(s.glob, "user_a.md")
        check("fix1: create applies when the file is still absent", rc == 0 and os.path.isfile(path), (rc, out, err))

        rc, out, _ = s.run(["hash", "--store", "global", "--file", "user_a.md"])
        h = out.strip()
        check("fix1: hash --file of an existing file is its sha256", h == sha(open(path).read()), (rc, out))
        new = BODY.replace("body", "edited")
        s.run(["stage", "--store", "global", "--file", "user_a.md", "--base", h], new)
        rc, out, err = s.run(["commit"])
        check("fix1: replace applies on a matching base", rc == 0 and "edited" in open(path).read(), (rc, out, err))

        # stale replace: a sibling edits the file after the hash was read
        rc, out, _ = s.run(["hash", "--store", "global", "--file", "user_a.md"])
        stale = out.strip()
        s.run(["stage", "--store", "global", "--file", "user_a.md", "--base", stale], BODY.replace("body", "stale writer"))
        with open(path, "a") as fh:
            fh.write("sibling edit\n")
        rc, out, err = s.run(["commit"])
        text = open(path).read()
        check("fix1: a stale base is not applied and the newer edit survives",
              rc == 1 and "SKIPPED" in out and "sibling edit" in text and "stale writer" not in text, (rc, out, text))
        held = s.held()
        check("fix1: the stale proposal is kept, content intact",
              len(held) == 1 and "stale writer" in open(held[0]).read(), held)

        # create race: staged as absent, the file appeared before commit
        s.run(["stage", "--store", "global", "--file", "user_b.md", "--base", "absent"], BODY.replace("body", "late create"))
        with open(os.path.join(s.glob, "user_b.md"), "w") as fh:
            fh.write("appeared first\n")
        rc, out, err = s.run(["commit"])
        check("fix1: a file that appeared since an `absent` base is a mismatch",
              rc == 1 and "SKIPPED" in out and open(os.path.join(s.glob, "user_b.md")).read() == "appeared first\n", (rc, out))


def test_hold_on_failure(tmp):
    with Sandbox(tmp) as s:
        # a: applies; b: stale (fails); c: its index line; d: an unrelated later file
        s.run(["stage", "--store", "global", "--file", "user_ok.md", "--base", "absent"], BODY)
        s.run(["stage", "--store", "global", "--file", "user_bad.md", "--base", "absent"], BODY.replace("body", "bad"))
        s.run(["stage", "--store", "global", "--index-line", "- [Bad](user_bad.md) - points at the bad note"])
        s.run(["stage", "--store", "global", "--file", "user_later.md", "--base", "absent"], BODY.replace("body", "later"))
        os.makedirs(s.glob, exist_ok=True)
        with open(os.path.join(s.glob, "user_bad.md"), "w") as fh:
            fh.write("someone else wrote this\n")
        rc, out, err = s.run(["commit"])
        memory = os.path.join(s.glob, "MEMORY.md")
        index_text = open(memory).read() if os.path.exists(memory) else ""
        check("fix2: commit returns nonzero", rc != 0, (rc, out, err))
        check("fix2: the item before the failure is applied", os.path.isfile(os.path.join(s.glob, "user_ok.md")), out)
        check("fix2: the index line after the failed note is NOT applied", "user_bad.md" not in index_text, index_text)
        check("fix2: nothing after the failure is applied", not os.path.exists(os.path.join(s.glob, "user_later.md")))
        held = s.held()
        check("fix2: the failed item and every later one are held", len(held) == 3, held)
        check("fix2: nothing is left to re-apply at the top of the queue", not s.top_json(), s.top_json())
        check("fix2: each held path is printed with a recovery instruction",
              all(h in out for h in held) and "hash" in out.lower() and "restage" in out.lower(), out)
        rc2, out2, _ = s.run(["commit"])
        check("fix2: a later commit does not re-apply held items",
              rc2 == 0 and "nothing staged" in out2 and not os.path.exists(os.path.join(s.glob, "user_later.md")), (rc2, out2))
        check("fix2: held files survive the later commit", all(os.path.exists(h) for h in held))

    os.makedirs(tmp + "-oserr")
    with Sandbox(tmp + "-oserr") as s:
        # an exception (a directory where the note should be written) holds too, never unlinks
        os.makedirs(os.path.join(s.glob, "user_dir.md"))
        s.run(["stage", "--store", "global", "--file", "user_dir.md", "--base", "absent"], BODY)
        s.run(["stage", "--store", "global", "--index-line", "- [Dir](user_dir.md) - hook"])
        rc, out, err = s.run(["commit"])
        check("fix2: an OSError holds the item and its index line instead of deleting them",
              rc != 0 and len(s.held()) == 2 and not s.top_json(), (rc, out, s.held()))


def test_queue_root_home(tmp):
    import codex_save
    uid_root = os.path.join("/tmp", "session-notes-%d" % os.getuid())
    saved = os.environ.get("HOME")
    homes = []
    for n in ("h1", "h2"):
        p = os.path.join(tmp, n)
        os.makedirs(p)
        homes.append(p)
    try:
        roots = []
        for p in homes:
            os.environ["HOME"] = p
            roots.append(codex_save.queue_root())
        check("fix3: two temp HOMEs get different queue roots", roots[0] != roots[1], roots)
        check("fix3: neither temp-HOME root is the real-HOME root", all(r != uid_root for r in roots), roots)
        check("fix3: a temp-HOME root stays under /tmp/session-notes-<uid>/",
              all(r.startswith(uid_root + os.sep) for r in roots), roots)
        import pwd
        os.environ["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
        check("fix3: the account's real HOME keeps the original path", codex_save.queue_root() == uid_root,
              codex_save.queue_root())
    finally:
        if saved is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved

    # end to end: stage under each temp HOME, find the item only under that HOME's root
    thread = "hard-%d" % os.getpid()
    made = []
    try:
        for p in homes:
            cfg = os.path.join(p, "c.toml")
            with open(cfg, "w") as fh:
                fh.write('[agent]\ncodex_home = "%s/codex"\n' % p)
            repo = os.path.join(p, "repo")
            os.makedirs(repo)
            subprocess.run(["git", "init", "-q", repo], check=True)
            env = dict(os.environ, HOME=p, SESSION_NOTES_CONFIG=cfg, CODEX_THREAD_ID=thread)
            r = subprocess.run([sys.executable, os.path.join(BIN, "codex_save.py"), "stage", "--store", "global",
                                "--index-line", "- [Q](q.md) - queue root probe"],
                               cwd=repo, env=env, capture_output=True, text=True, timeout=120)
            check("fix3: stage under a temp HOME works", r.returncode == 0, r.stdout + r.stderr)
            code = "import sys; sys.path.insert(0, %r); import codex_save; print(codex_save.queue_root())" % BIN
            q = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True).stdout.strip()
            made.append(q)
            check("fix3: the item sits in that HOME's own root", os.path.isdir(os.path.join(q, thread)), q)
        check("fix3: the real-HOME root never got the thread folder", not os.path.exists(os.path.join(uid_root, thread)))
    finally:
        shutil.rmtree(os.path.join(uid_root, thread), ignore_errors=True)
        for q in made:
            if q != uid_root:
                shutil.rmtree(q, ignore_errors=True)


def main():
    for fn in (test_file_base, test_hold_on_failure, test_queue_root_home):
        tmp = tempfile.mkdtemp(prefix="sn-hard-")
        try:
            if os.path.realpath(tmp).startswith(os.path.realpath(os.path.expanduser("~/.claude"))):
                raise SystemExit("sandbox under the real ~/.claude")
            fn(tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.rmtree(tmp + "-oserr", ignore_errors=True)
    print("%d failed" % len(FAILS) if FAILS else "all ok")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
