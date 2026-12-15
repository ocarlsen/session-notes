#!/usr/bin/env python3
"""resume_size_guard.py -- Claude Code PreToolUse hook: refuse a RESUME.md write over its budget.

The Claude half of the write-time size guard (the Codex half is `codex_save.py commit`). Both
call the one predicate in bin/resume_guard.py, so the rule and the budget live once.

Judged tools (matcher Edit|Write|MultiEdit|Bash):
  * Edit / Write / MultiEdit whose target is a configured store's RESUME.md (the global store's
    or a scope's, shared or not): the result is simulated from the file on disk and handed to
    resume_guard.check_write. An Edit's delta is (len(new) - len(old)) x occurrences, because the
    result is built by really replacing every occurrence the edit would replace.
  * Bash: a command that WRITES such a file (redirect, tee, sed -i, cp/mv/rm, truncate, dd of=,
    inside bash -c / eval too, found with checkout_guard's own shell parser) is refused outright:
    its result cannot be simulated, so the model uses Edit or Write, where it can be judged.
Everything else exits 0 untouched, and a file not named RESUME.md never loads the config.

Fail loud: a RESUME.md target with a config that cannot be loaded is REFUSED (exit 2, naming the
config error), never waved through. An unreadable payload or an internal error exits 0 with one
line on stderr, so a hiccup cannot break unrelated writes. Exit 2 + stderr is the refusal.

The command is parsed BEFORE the config is loaded, so a broken config refuses only a command
that writes some RESUME.md or whose interpreter segment mentions "RESUME.md" (fail loud: the
carve-out below needs the config), never `cat`/`grep`/`git log` on one. The old RESUME.md of a scope
that migrated to a shared store is refused ("write the shared store's RESUME.md instead").
Also refused (#295): a shell segment whose command is an interpreter (python*, perl*, ruby*, node,
nodejs; also inside bash -c / eval) and whose text names a configured or legacy RESUME.md. The text
judged is the segment's own arguments after the interpreter name, plus that segment's here-strings
and, when it has any `<<`, EVERY heredoc body in the command. There is NO per-interpreter flag
parsing: which token is the program is never decided. A hit is a RESUME.md named as a resolved
absolute, `~/` or cwd-relative literal, or, failing that, a bare "RESUME.md" in an unresolvable form
while the cwd or a literal path in the text lies inside a configured store. One carve-out: an
argument that is exactly a known RESUME.md path is skipped, so `python3 script.py <R>` and
`python3 -m json.tool <R>` pass. Accepted false positives: a heredoc or argument naming <R> fed to a
script (`tool.py note - <<EOF`) from a store-related context, an interpreter that only reads it
(`python3 -c "print(len(open('<R>').read()))"`), and a python heredoc after an unrelated heredoc
that names <R>, and a stray unterminated `<<word` earlier in the command (`echo $((1<<n))`,
`git commit -m 'fix 1 <<n bug'`), which makes everything after it count as a heredoc body, so a
later `cat <R>` in a command that also has an interpreter heredoc is refused. Accepted miss: `python3 -c "open(sys.argv[1],'w')" <R>`.
Known limits, as with checkout_guard: a program that writes on its own (`python3 script.py`), piped
programs (`echo ... | python3`), `bash -c 'python3 -' <<EOF ... EOF` (the heredoc feeds the
enclosing shell's stdin and python reads it through that), `/usr/bin/env python3` (bare `env
python3` IS caught), `uv run python`, `$(...)` inside double
quotes, names built from pieces, home-relative literals (`Path.home()/'...RESUME.md'`), a quoted
`<<WORD` colliding with the real terminator, and a path (`$VAR` or `"$HOME/..."`) not expanded are
not seen. Also not caught, because
the parser knows redirects, tee, sed/perl -i, cp/mv/rm/install/ln/unlink, truncate and dd of=, and not: rsync, `git checkout --`,
patch, `sort -o`, sponge, ed and `find -delete`. This hook is a net for the common slip, not a wall.

    python3 resume_size_guard.py --selftest
"""
import json
import os
import re
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
sys.path.insert(0, BIN)
sys.path.insert(0, HERE)
import notes_config  # noqa: E402
import resume_guard  # noqa: E402

BASH_REFUSAL = ("%s is a RESUME.md: a shell command that writes it cannot be size-checked. Use the "
                "Edit or Write tool on it instead (a write that leaves it over its budget is then "
                "refused with the instruction to move finished items to RESUME-archive.md beside "
                "it, verbatim, then retry).")

INTERP_REFUSAL = ("%s: an inline interpreter program (python, perl, ruby, node) names a RESUME.md, "
                  "and what it writes cannot be size-checked. To edit it use the Edit or Write tool "
                  "(judged against the budget; if over budget, move finished items to "
                  "RESUME-archive.md beside it, verbatim, then retry). To read or count it use the "
                  "Read tool, `cat` or `wc -m`. If the text only mentions it, drop the path from "
                  "the text.")


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def _load_or_refuse():
    """(cfg, None) or (None, refusal text): a broken config is a refusal, never a pass."""
    try:
        return notes_config.load(), None
    except notes_config.ConfigError as exc:
        return None, ("resume_size_guard: cannot judge a RESUME.md write, the config does not "
                      "load: %s. Fix the config (the write is refused, not waved through)." % exc)


def simulate(tool, ti, old):
    """The file's text after an Edit/Write/MultiEdit, or None when the tool call will fail on
    its own (an old_string that is not there) and so changes nothing."""
    if tool == "Write":
        return ti.get("content") if isinstance(ti.get("content"), str) else None
    edits = [ti] if tool == "Edit" else (ti.get("edits") or [])
    text = old
    for e in edits:
        o, n = e.get("old_string"), e.get("new_string")
        if not isinstance(o, str) or not isinstance(n, str) or (o == "" and text):
            return None
        if o not in text:
            return None
        text = text.replace(o, n) if e.get("replace_all") else text.replace(o, n, 1)
    return text


def bash_resume_targets(cmd, cwd, depth=0):
    """Realpaths of every file named RESUME.md a shell command writes (parsed with
    checkout_guard's parser, no config needed). A `$VAR` or `"$HOME/..."` path is not expanded
    and so is not seen."""
    import checkout_guard as cg
    out = []
    for seg, writes, _sub in cg.split_segments(cg.strip_heredocs(cmd)):
        try:
            argv = shlex.split(seg)
        except ValueError:
            argv = []
        argv = cg.strip_prefix(argv) if argv else argv
        if argv and os.path.basename(argv[0]) in ("cd", "pushd") and len(argv) > 1:
            cwd = cg._literal_dir(argv[1], cwd) or cwd  # a literal `cd DIR && ...` moves the base
            continue
        for target, _g, _r in cg._write_targets(argv, writes, cwd):
            if not target or target.startswith("-") or os.path.basename(target) != "RESUME.md" \
                    or "$" in target or "`" in target:
                continue
            t = os.path.expanduser(target)
            out.append(os.path.realpath(t if os.path.isabs(t) else os.path.join(cwd, t)))
        if argv and os.path.basename(argv[0]) in cg.SHELLS and depth < 3:
            script = cg._script_of(argv)
            if script:
                out += bash_resume_targets(script, cwd, depth + 1)
        if argv and argv[0] == "eval" and depth < 3 and len(argv) > 1:
            out += bash_resume_targets(" ".join(argv[1:]), cwd, depth + 1)
    return out


_INTERP_RE = re.compile(r"^(?:python[0-9.]*|perl[0-9.]*|ruby[0-9.]*|node(?:js)?)$")
_RESUME_TOKEN_RE = re.compile(r"[A-Za-z0-9_~./+@${}-]*RESUME\.md")
_ABS_LITERAL_RE = re.compile(r"(?:~|/)[A-Za-z0-9_./~+@-]*")


def _heredoc_bodies(cmd):
    """Heredoc bodies of cmd, found like checkout_guard.strip_heredocs (which drops them). A `<<`
    that never finds its terminator (none, or one with trailing whitespace) runs to the end of the
    command, as bash treats end of input: its body is the rest of the text."""
    import checkout_guard as cg
    lines = cmd.split("\n")
    bodies, i = [], 0
    while i < len(lines):
        line = lines[i]
        i += 1
        for m in cg._HEREDOC_RE.finditer(line):
            dash, term = m.group(1) == "-", m.group(2) or m.group(3) or m.group(4)
            j = i
            while j < len(lines):
                if (lines[j].lstrip("\t") if dash else lines[j]) == term:
                    break
                j += 1
            if j < len(lines):
                bodies.append("\n".join(lines[i:j]))
                i = j + 1
            else:
                bodies.append("\n".join(lines[i:]))
    return bodies


_RECURSION_BUDGET = 60  # total nested parses interpreter_segments may spend on one command


def interpreter_segments(cmd, cwd, depth=0, outer=(), budget=None):
    """[(argv after the interpreter name, extra texts, cwd)] for every shell segment whose command
    is an interpreter, also inside bash -c / eval. Extra texts are the segment's here-strings and,
    when it has any `<<`, every heredoc body of cmd and of the commands enclosing it (no operator/
    body alignment: strip_heredocs removes a body that sits inside a quoted `bash -c` script
    before that script is read, so the outer bodies are handed down)."""
    import checkout_guard as cg
    if budget is None:
        budget = [_RECURSION_BUDGET]
    if budget[0] <= 0:
        # Work budget spent (repeated unterminated heredocs make the bodies overlap): fail safe,
        # judge the unparsed text and the enclosing heredoc bodies (strip_heredocs may have moved
        # a write out of cmd into them) as an interpreter program, so a write hidden here is seen.
        return [([cmd], list(outer), cwd)]
    budget[0] -= 1
    out = []
    bodies = list(dict.fromkeys(_heredoc_bodies(cmd) + list(outer)))  # dedupe by text, keep order
    ins = []
    segs = cg.split_segments(cg.strip_heredocs(cmd), stdin=ins)
    for (seg, _writes, _sub), sin in zip(segs, ins):
        extra = [w for op, w in sin if op == "<<<"]
        if any(op in ("<<", "<<skip") for op, _w in sin):
            extra += bodies
        try:
            argv = shlex.split(seg)
        except ValueError:
            argv = []
        argv = cg.strip_prefix(argv) if argv else argv
        if not argv:
            continue
        name = os.path.basename(argv[0])
        if name in ("cd", "pushd") and len(argv) > 1:
            cwd = cg._literal_dir(argv[1], cwd) or cwd
        elif _INTERP_RE.match(name):
            out.append((argv[1:], extra, cwd))
        elif name in cg.SHELLS and depth < 3:
            script = cg._script_of(argv)
            if script:
                out += interpreter_segments(script, cwd, depth + 1, bodies, budget)
            for b in extra:
                out += interpreter_segments(b, cwd, depth + 1, bodies, budget)
        elif name == "eval" and depth < 3 and len(argv) > 1:
            out += interpreter_segments(" ".join(argv[1:]), cwd, depth + 1, bodies, budget)
    return out


def _inside(path, dirs):
    return any(path == d or path.startswith(d + os.sep) for d in dirs)


def program_hit(text, cwd, known):
    """The known RESUME.md that text names, else None. A RESUME.md named in a form that cannot be
    resolved counts as a hit when the cwd or a literal path in the text lies inside a configured
    store (fail safe)."""
    dirs = {os.path.dirname(k) for k in known}
    ambiguous = False
    for m in _RESUME_TOKEN_RE.finditer(text):
        tok = m.group(0)
        if "$" in tok or "{" in tok or "}" in tok:
            ambiguous = True
            continue
        t = os.path.expanduser(tok)
        if os.path.isabs(t):
            real = os.path.realpath(t)
            if real in known:
                return real
            continue
        ambiguous = True  # relative: resolves against the cwd only if the program never chdirs
        real = os.path.realpath(os.path.join(cwd, t))
        if real in known:
            return real
    if ambiguous:
        for cand in [os.path.realpath(cwd)] + [os.path.realpath(os.path.expanduser(lit))
                                               for lit in _ABS_LITERAL_RE.findall(text)]:
            for d in sorted(dirs):
                if _inside(cand, [d]):
                    return os.path.join(d, "RESUME.md")
    return None


def interpreter_hit(args, extra, cwd, known):
    """The known RESUME.md an interpreter segment names, else None. An argument that is itself
    exactly a known RESUME.md path is skipped (a script's operand, not program text)."""
    kept = [a for a in args
            if os.path.realpath(os.path.join(cwd, os.path.expanduser(a))) not in known]
    return program_hit("\n".join([" ".join(kept)] + extra), cwd, known)


WARNINGS = []  # non-blocking notes decide() collected for main to report in the hook's stdout JSON


def decide(payload):
    """The refusal text, or None to allow. May raise (main fails open on that)."""
    tool = payload.get("tool_name")
    ti = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()
    if tool in ("Edit", "Write", "MultiEdit"):
        path = ti.get("file_path")
        if not isinstance(path, str) or os.path.basename(path) != "RESUME.md":
            return None
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            path = os.path.join(cwd, path)
        cfg, err = _load_or_refuse()
        if err:
            return err
        legacy = resume_guard.legacy_refusal(path, cfg)
        if legacy:
            return legacy
        if not resume_guard.is_configured_resume(path, cfg):
            return None
        old = _read(path)
        new = simulate(tool, ti, old)
        if new is None:
            return None
        refusal = resume_guard.check_write(path, old, new)
        if refusal is None:  # allowed: a near-the-cliff Codex pack is a warning, never a block
            try:
                warn = resume_guard.codex_boot_warning(path, new)
            except Exception:
                warn = None  # the signal must never break an allowed write
            if warn:
                WARNINGS.append(warn)
        return refusal
    if tool == "Bash":
        cmd = ti.get("command")
        if not isinstance(cmd, str) or "RESUME.md" not in cmd:
            return None
        targets = bash_resume_targets(cmd, cwd)
        segs = [x for x in interpreter_segments(cmd, cwd)
                if "RESUME.md" in "\n".join([" ".join(x[0])] + x[1])]
        if not targets and not segs:
            return None  # nothing it writes is a RESUME.md: no config needed, none loaded
        cfg, err = _load_or_refuse()
        if err:
            return err
        known = resume_guard.configured_resumes(cfg) | set(resume_guard.legacy_resumes(cfg))
        hit = next((t for t in targets if t in known), None)
        if hit:
            return BASH_REFUSAL % hit
        for args, extra, c in segs:
            hit = interpreter_hit(args, extra, c, known)
            if hit:
                return INTERP_REFUSAL % hit
        return None
    return None


def main():
    try:
        payload = json.loads(sys.stdin.read())
    except Exception as exc:
        sys.stderr.write("resume_size_guard: unreadable payload: %s\n" % exc)
        return 0
    try:
        msg = decide(payload)
    except Exception as exc:
        sys.stderr.write("resume_size_guard: %s: %s\n" % (type(exc).__name__, exc))
        return 0
    if msg:
        sys.stderr.write(msg + "\n")
        return 2
    if WARNINGS:
        # Claude Code never shows stderr of a hook that exits 0: the documented route is one
        # JSON object on stdout (additionalContext for the model, systemMessage for the user).
        text = "resume_size_guard: " + " ".join(WARNINGS)
        sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                           "additionalContext": text},
                                     "systemMessage": text}))
    return 0


def selftest():
    import tempfile
    fails = []

    def check(name, cond, detail=""):
        print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(detail)))
        if not cond:
            fails.append(name)

    with tempfile.TemporaryDirectory() as d:
        d = os.path.realpath(d)
        home = os.path.join(d, "home")
        os.makedirs(home)
        cfgf = os.path.join(d, "c.toml")
        store = os.path.join(d, "store")
        os.makedirs(store)
        gstore = os.path.join(d, "g")
        os.makedirs(gstore)
        with open(cfgf, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s/claude"\nglobal_store = "%s"\n'
                     '[budgets]\nresume_bytes = 100\n'
                     '[[scopes]]\nname = "a"\nroot = "%s/a"\nstore = "%s"\n'
                     '[[scopes]]\nname = "m"\nroot = "%s/m"\nshared_store = true\n' % (d, gstore, d, store, d))
        env = {k: v for k, v in os.environ.items() if not k.startswith("SESSION_NOTES_")}
        env.update(HOME=home, SESSION_NOTES_CONFIG=cfgf)
        resume = os.path.join(store, "RESUME.md")

        last_out = [""]

        def run(payload, e=None):
            r = subprocess.run([sys.executable, os.path.abspath(__file__)], input=json.dumps(payload),
                               capture_output=True, text=True, env=e or env, cwd=d)
            last_out[0] = r.stdout
            return r.returncode, r.stderr

        def w(path, text):
            with open(path, "w") as fh:
                fh.write(text)

        w(resume, "a\n" * 20)  # 40 chars
        rc, err = run({"tool_name": "Write", "tool_input": {"file_path": resume, "content": "x" * 200}})
        check("Write that crosses the budget is refused (exit 2) with the archive text",
              rc == 2 and "RESUME-archive.md" in err and "verbatim" in err, (rc, err))
        rc, err = run({"tool_name": "Write", "tool_input": {"file_path": resume, "content": "x" * 99}})
        check("Write under the budget passes", rc == 0 and err == "", (rc, err))
        w(resume, "a" * 60 + "\nb\n")
        # Edit delta = (len(new)-len(old)) x occurrences: 3 occurrences x +20 crosses 100
        w(resume, "q q q " + "z" * 40)
        rc, err = run({"tool_name": "Edit", "tool_input": {"file_path": resume, "old_string": "q",
                                                           "new_string": "q" * 21, "replace_all": True}})
        check("replace_all Edit is judged on its result, delta x occurrences", rc == 2, (rc, err))
        rc, err = run({"tool_name": "Edit", "tool_input": {"file_path": resume, "old_string": "q",
                                                           "new_string": "q" * 21}})
        check("single Edit of the same text passes (1 occurrence)", rc == 0, (rc, err))
        rc, err = run({"tool_name": "Edit", "tool_input": {"file_path": resume, "old_string": "nope",
                                                           "new_string": "x" * 500}})
        check("an Edit whose old_string is absent changes nothing: passes", rc == 0, (rc, err))
        lines = "".join("entry number %02d\n" % i for i in range(30))  # 480 chars, over the 100 budget
        w(resume, lines)
        rc, err = run({"tool_name": "Edit", "tool_input": {"file_path": resume, "old_string": "entry number 05\n",
                                                           "new_string": ""}})
        check("an Edit that only removes a line of an over-budget file passes", rc == 0, (rc, err))
        rc, err = run({"tool_name": "Edit", "tool_input": {"file_path": resume, "old_string": "entry number 05\n",
                                                           "new_string": "entry number 5\n"}})
        check("the 1-char swap (shorter, but a new line) is refused while over budget", rc == 2
              and "only remove lines" in err, (rc, err))
        rc, err = run({"tool_name": "Edit", "tool_input": {"file_path": resume, "old_string": "entry number 05",
                                                           "new_string": "entry number 055"}})
        check("a growing Edit of an over-budget file is refused", rc == 2, (rc, err))
        rc, err = run({"tool_name": "MultiEdit", "tool_input": {"file_path": resume, "edits": [
            {"old_string": "entry number 05\n", "new_string": ""}, {"old_string": "entry number 06\n", "new_string": ""}]}})
        check("MultiEdit is judged on the final result (two removals pass)", rc == 0, (rc, err))
        rc, err = run({"tool_name": "MultiEdit", "tool_input": {"file_path": resume, "edits": [
            {"old_string": "entry number 05\n", "new_string": ""}, {"old_string": "entry number 06", "new_string": "entry number 66"}]}})
        check("MultiEdit that removes one line and changes another is refused", rc == 2, (rc, err))
        rc, err = run({"tool_name": "Write", "tool_input": {"file_path": resume, "content": "short\n"}})
        check("a rewrite that lands under budget passes", rc == 0, (rc, err))
        w(resume, "a\n" * 20)
        import shared_store
        mcfg = notes_config.load(cfgf, env={})
        mscope = [x for x in mcfg["scopes"] if x["name"] == "m"][0]
        legacy = os.path.join(shared_store.legacy_stores(mcfg, mscope)["claude"], "RESUME.md")
        rc, err = run({"tool_name": "Write", "tool_input": {"file_path": legacy, "content": "x"}})
        check("the old RESUME.md of a migrated scope is refused: write the shared store",
              rc == 2 and "migrated to a shared store" in err and os.sep + "stores" + os.sep in err, (rc, err))
        rc, err = run({"tool_name": "Bash", "tool_input": {"command": "echo x >> %s" % legacy}})
        check("a Bash write to the old RESUME.md is refused too", rc == 2, (rc, err))
        other = os.path.join(store, "feedback_x.md")
        rc, err = run({"tool_name": "Write", "tool_input": {"file_path": other, "content": "x" * 5000}})
        check("a non-RESUME file in the store is ignored", rc == 0 and err == "", (rc, err))
        stray = os.path.join(d, "elsewhere", "RESUME.md")
        rc, err = run({"tool_name": "Write", "tool_input": {"file_path": stray, "content": "x" * 5000}})
        check("a RESUME.md outside every configured store is ignored", rc == 0, (rc, err))
        rc, err = run({"tool_name": "Write", "tool_input": {"file_path": os.path.join(gstore, "RESUME.md"),
                                                            "content": "x" * 500}})
        check("the global store's RESUME.md is guarded too", rc == 2, (rc, err))
        for cmd in ('echo hi >> %s' % resume, 'tee %s < /dev/null' % resume, "sed -i '' s/a/b/ %s" % resume,
                    'bash -c "cat x > %s"' % resume, 'cd %s && mv x RESUME.md' % store, 'rm %s' % resume):
            rc, err = run({"tool_name": "Bash", "tool_input": {"command": cmd}})
            check("Bash write refused outright: %s" % cmd[:40],
                  rc == 2 and "Edit or Write" in err and "RESUME-archive.md" in err, (rc, err))
        for cmd in ('cat %s' % resume, 'grep -n a %s | head' % resume, 'wc -c %s' % resume,
                    'echo RESUME.md > /tmp/x-not-resume'):
            rc, err = run({"tool_name": "Bash", "tool_input": {"command": cmd}})
            check("Bash read of RESUME.md passes: %s" % cmd[:30], rc == 0, (rc, err))
        # missing / broken config fails loud for a RESUME target, and stays out of the way otherwise
        bad = dict(env, SESSION_NOTES_CONFIG=os.path.join(d, "missing.toml"))
        rc, err = run({"tool_name": "Write", "tool_input": {"file_path": resume, "content": "x"}}, bad)
        check("missing config: a RESUME write is refused loudly, not passed",
              rc == 2 and "config does not load" in err and "missing.toml" in err, (rc, err))
        rc, err = run({"tool_name": "Write", "tool_input": {"file_path": other, "content": "x"}}, bad)
        check("missing config: a non-RESUME write is untouched", rc == 0 and err == "", (rc, err))
        rc, err = run({"tool_name": "Bash", "tool_input": {"command": "echo x > %s" % resume}}, bad)
        check("missing config: a Bash RESUME write is refused loudly", rc == 2, (rc, err))
        for cmd in ('cat %s' % resume, 'grep -n a docs/RESUME.md', 'git log -- RESUME.md', 'wc -c RESUME.md'):
            rc, err = run({"tool_name": "Bash", "tool_input": {"command": cmd}}, bad)
            check("broken config: a command that writes no RESUME.md is not refused: %s" % cmd[:24], rc == 0 and err == "", (rc, err))
        rc, err = run({"tool_name": "Bash", "tool_input": {"command": "echo x > docs/RESUME.md"}}, bad)
        check("broken config: a command that DOES write a RESUME.md is refused loudly", rc == 2 and "missing.toml" in err, (rc, err))
        rc, err = run({"tool_name": "Bash", "tool_input": {"command": 'echo x > "$HOME/RESUME.md"'}}, bad)
        check("known limit: a $HOME path is not expanded, so it is not seen", rc == 0, (rc, err))
        # #295: an inline interpreter program (or its heredoc / here-string) that names a RESUME.md
        R = resume

        def bash(cmd, e=None, cwd=None):
            pl = {"tool_name": "Bash", "tool_input": {"command": cmd}}
            if cwd:
                pl["cwd"] = cwd
            return run(pl, e)
        py_w = "open('%s','w').write('x')" % R
        refused = [
            ("python3 heredoc", "python3 - <<'EOF'\n%s\nEOF" % py_w),
            ("python3 -c", 'python3 -c "open(\'%s\',\'a\').write(\'x\')"' % R),
            ("bash -c python3 -c", 'bash -c "python3 -c \\"%s\\""' % py_w),
            ("here-string", "python3 - <<< \"%s\"" % py_w),
            ("eval", 'eval "python3 -c \\"%s\\""' % py_w),
            ("python3 -E -c", 'python3 -E -c "%s"' % py_w),
            ("python3 -s -E -c", 'python3 -s -E -c "%s"' % py_w),
            ("python3 -Wignore -c", 'python3 -Wignore -c "%s"' % py_w),
            ("python3 -Wonce -c", 'python3 -Wonce -c "%s"' % py_w),
            ("perl -p -e", 'perl -p -e "%s"' % py_w),
            ("perl -MEncode -e", 'perl -MEncode -e "%s"' % py_w),
            ("perl -MStorable -e", 'perl -MStorable -e "%s"' % py_w),
            ("ruby -rdate -e", 'ruby -rdate -e "%s"' % py_w),
            ("ruby -rtempfile -e", 'ruby -rtempfile -e "%s"' % py_w),
            ("node -p -e", 'node -p -e "%s"' % py_w),
            ("python3 -W ignore -c", 'python3 -W ignore -c "%s"' % py_w),
            ("python3 -X dev -c", 'python3 -X dev -c "%s"' % py_w),
            ("perl -I lib -e", 'perl -I lib -e "%s"' % py_w),
            ("node -r mod -e", 'node -r mod -e "%s"' % py_w),
            ("attached -c'...'", "python3 -c'%s'" % py_w),
            ("node --eval", 'node --eval "%s"' % py_w),
            ("os.path.join literal", "python3 -c \"import os;open(os.path.join('%s','RESUME.md'),'a')\"" % store),
            ("~/ literal under HOME", "python3 -c \"open('~/../store/RESUME.md','w')\""),
        ]
        py_hd = "python3 - <<'EOF'\n%s\nEOF" % py_w
        for pre in ("# shift: 1 <<n\n", "echo 'a <<X' ;\n", "echo $((1<<n));\n"):
            refused.append(("stray << before a heredoc: %s" % pre.strip()[:16], pre + py_hd))
        refused.append(("unrelated heredoc then python heredoc",
                        "cat > /tmp/x <<'A'\nhi\nA\npython3 - <<'EOF'\nopen('%s')\nEOF" % R))
        q_hd = "python3 - <<'EOF'\n%s\nEOF\n" % py_w
        refused += [
            ("bash -c dq, heredoc, terminator own line", 'bash -c "%s"' % q_hd),
            ("bash -c sq, heredoc, terminator own line", "bash -c '%s'" % q_hd),
            ("eval sq, heredoc, terminator own line", "eval '%s'" % q_hd),
            ("bash -c dq, heredoc, EOF\" glued", 'bash -c "%s"' % q_hd.rstrip("\n")),
            ("unterminated heredoc", "python3 - <<'EOF'\n%s\n" % py_w),
            ("terminator with trailing space", "python3 - <<'EOF'\n%s\nEOF \n" % py_w),
        ]
        for name, cmd in refused:
            rc, err = bash(cmd)
            check("interpreter naming a RESUME.md refused: %s" % name,
                  rc == 2 and "inline interpreter program" in err, (rc, err))
        rc, err = bash("python3 -c \"open('RESUME.md','a')\"", cwd=store)
        check("interpreter with cwd inside a store naming bare RESUME.md refused", rc == 2, (rc, err))
        rc, err = bash("cd %s && python3 -c \"open('RESUME.md','a')\"" % store)
        check("cd <store> && python3 -c naming RESUME.md refused", rc == 2, (rc, err))
        rc, err = bash("python3 tool.py %s 'RESUME.md'" % other)
        check("ambiguous fallback names the store's RESUME.md, not <literal>/RESUME.md",
              rc == 2 and err.startswith(resume + ":") and other + "/RESUME.md" not in err, (rc, err))
        rc, err = bash("python3 -c \"open('%s','w')\"" % R)
        check("interpreter-hit refusal says Read/cat/wc -m and does not suggest a script file",
              rc == 2 and "Read tool, `cat` or `wc -m`" in err and "Edit or Write" in err
              and "script" not in err, (rc, err))
        # accepted false positives, pinned
        for name, cmd in (("script heredoc naming R (accepted FP)",
                           "python3 tool.py note - <<EOF\nmoved items out of %s\nEOF" % R),
                          ("stdin-read heredoc naming R (accepted FP)",
                           "python3 -c 'import sys;print(sys.stdin.read())' <<EOF\n%s\nEOF" % R)):
            rc, err = bash(cmd)
            check("pinned: %s" % name, rc == 2, (rc, err))
        # anti-population: none of these may be refused
        passes = [
            ("script file operand", "python3 script.py %s" % R, None),
            ("cd store then script RESUME.md", "cd %s && python3 fix.py RESUME.md" % store, None),
            ("python3 -m json.tool", "python3 -m json.tool %s" % R, None),
            ("cat piped to python", "cat %s | python3 -c \"import sys; print(len(sys.stdin.read()))\"" % R, None),
            ("wc then python", "wc -m %s && python3 -c 'print(1)'" % R, None),
            ("git add then wt.py in store", "git add RESUME.md && python3 /x/wt.py pr", store),
            ("git commit msg then wt.py", "git commit -m 'trim RESUME.md' && python3 bin/wt.py pr", None),
            ("script heredoc, cwd outside stores", "python3 tool.py note - <<EOF\ntrimmed RESUME.md today\nEOF", None),
            ("live.py note naming RESUME.md", "python3 bin/live.py note \"see RESUME.md\"", None),
            ("heredoc naming a non-RESUME store file", "cat <<EOF\n%s\nEOF" % other, None),
            ("python heredoc naming RESUME.md outside stores",
             "python3 - <<'EOF'\nopen('%s','w')\nEOF" % stray, None),
            ("cat R", "cat %s" % R, None),
            ("grep R", "grep -n a %s" % R, None),
            ("wc R", "wc -m %s" % R, None),
            ("echo RESUME.md", "echo RESUME.md", None),
        ]
        for name, cmd, cwd_ in passes:
            rc, err = bash(cmd, cwd=cwd_)
            check("interpreter anti-population passes: %s" % name, rc == 0 and err == "", (rc, err))
        # #304 follow-up: repeated unterminated heredocs must parse fast and still fail safe
        import time
        many = "bash <<X\n" * 12
        for name, term in (("unterminated", ""), ("trailing-space terminator", "X \n")):
            hidden = many + "python3 - <<P\nopen('%s','w')\nP\n" % R + term
            t0 = time.monotonic()
            rc, err = bash(hidden)
            dt = time.monotonic() - t0
            check("12 nested unterminated heredocs then a python write: refused (%s)" % name,
                  rc == 2 and "inline interpreter program" in err, (rc, err))
            check("12 nested unterminated heredocs parse in under 2 s (%s)" % name, dt < 2.0, dt)
        t0 = time.monotonic()
        rc, err = bash(many + "echo hi")
        check("12 nested unterminated heredocs with no RESUME.md mention pass fast",
              rc == 0 and err == "" and time.monotonic() - t0 < 2.0, (rc, err))
        # budget spent before a quoted bash -c whose heredoc body only the outer parse saw: the
        # fallback must still judge that body (#306 review finding 1)
        for lead in ("bash -c true;", "eval true;"):
            tail = "bash -c 'python3 - <<P\nopen(\"%s\",\"w\")\nP\n'" % R
            rc, err = bash(lead * 59 + tail)
            check("budget spent by 59x %r, then a bash -c heredoc write: refused" % lead,
                  rc == 2 and "inline interpreter program" in err, (rc, err))
        # widened no-alignment false positive (accepted, pinned): a stray << swallows a later cat
        rc, err = bash("echo $((1<<n)); python3 - <<EOF\nprint(1)\nEOF\ncat %s" % R)
        check("pinned accepted false positive: stray << then python heredoc then cat R", rc == 2, (rc, err))
        # known limit, pinned: python reads the heredoc through the enclosing shell's stdin
        rc, err = bash("bash -c 'python3 -' <<EOF\n%s\nEOF" % py_w)
        check("known limit: bash -c 'python3 -' fed by a heredoc is not seen", rc == 0 and err == "", (rc, err))
        rc, err = bash('python3 bin/live.py note "see RESUME.md"', bad)
        check("broken config: an interpreter segment mentioning RESUME.md is refused loudly",
              rc == 2 and "missing.toml" in err, (rc, err))
        rc, err = bash("python3 -c 'print(1)'", bad)
        check("broken config: python3 -c 'print(1)' is untouched", rc == 0 and err == "", (rc, err))
        # Codex boot pack: a shared scope's RESUME that still loads but is near the cliff warns, never blocks
        def set_cap(n):
            with open(cfgf) as fh:
                t = fh.read()
            t = re.sub(r"\[agent\]\ncodex_home = [^\n]*\ncodex_boot_bytes = \d+\n", "", t)
            with open(cfgf, "w") as fh:
                fh.write('[agent]\ncodex_home = "%s/cx"\ncodex_boot_bytes = %d\n' % (d, n) + t)
        saved_home = os.environ.get("HOME")
        os.environ["HOME"] = home  # `~` in the shared store path expands from the process HOME
        try:
            hscope = [x for x in notes_config.load(cfgf, env={})["scopes"] if x["name"] == "m"][0]
        finally:
            if saved_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved_home
        mstore = os.path.join(hscope["store"], "RESUME.md")
        assert os.path.realpath(mstore).startswith(d), "selftest path escaped the sandbox"
        small = "# R\n- one\n- two\n"
        saved_cfg = os.environ.get("SESSION_NOTES_CONFIG")
        os.environ["SESSION_NOTES_CONFIG"] = cfgf
        os.environ["HOME"] = home
        try:
            tight = None
            for n in range(100, 3000):
                set_cap(n)
                if resume_guard.check_write(mstore, "", small) is None:
                    tight = n
                    break
        finally:
            if saved_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved_home
            if saved_cfg is None:
                os.environ.pop("SESSION_NOTES_CONFIG", None)
            else:
                os.environ["SESSION_NOTES_CONFIG"] = saved_cfg
        check("found the smallest cap at which the shared RESUME still loads", tight is not None)
        if tight is not None:
            set_cap(tight)
            rc, err = run({"tool_name": "Write", "tool_input": {"file_path": mstore, "content": small}})
            try:
                warn_out = json.loads(last_out[0])
            except ValueError:
                warn_out = None
            check("a Write that loads but uses >=90% of its room is allowed with a warning as JSON on stdout",
                  rc == 0 and err == "" and isinstance(warn_out, dict)
                  and warn_out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
                  and "warning:" in warn_out["hookSpecificOutput"]["additionalContext"]
                  and "RESUME-archive.md" in warn_out["systemMessage"], (rc, err, warn_out))
            set_cap(tight - 1)
            rc, err = run({"tool_name": "Write", "tool_input": {"file_path": mstore, "content": small}})
            check("one char less room: the same Write is refused", rc == 2 and "would not load in Codex" in err, (rc, err))
            set_cap(tight + 3000)
            rc, err = run({"tool_name": "Write", "tool_input": {"file_path": mstore, "content": small}})
            check("plenty of room: allowed, silent (no stdout, no stderr)",
                  rc == 0 and err == "" and last_out[0] == "", (rc, err))
        rc, err = subprocess.run([sys.executable, os.path.abspath(__file__)], input="not json",
                                 capture_output=True, text=True, env=env).returncode, ""
        check("an unreadable payload fails open", rc == 0)
    print("%d failed" % len(fails) if fails else "all ok")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    sys.exit(main())
