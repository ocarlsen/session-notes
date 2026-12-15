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
    Also refused: an interpreter (python, perl, ruby, node) run with an INLINE program (a heredoc
    or here-string on its stdin, or a -c / -e / -E / -p argument; inside bash -c / eval too) whose
    text names a configured (or legacy) RESUME.md. A path is matched as an absolute path, a
    `~/` path, or a path relative to the command's cwd. A RESUME.md named in a form that cannot
    be resolved (`os.path.join(d, 'RESUME.md')`, `$VAR/RESUME.md`, f-strings) is refused when the
    cwd, or any literal absolute/`~/` path in the program, lies inside a configured store. The
    program is not run or judged, so a READ by an interpreter is refused too (accepted false
    positive: read with cat or the Read tool).
Everything else exits 0 untouched, and a file not named RESUME.md never loads the config.

Fail loud: a RESUME.md target with a config that cannot be loaded is REFUSED (exit 2, naming the
config error), never waved through. An unreadable payload or an internal error exits 0 with one
line on stderr, so a hiccup cannot break unrelated writes. Exit 2 + stderr is the refusal.

The command is parsed BEFORE the config is loaded, so a broken config refuses only a command
that writes some RESUME.md or runs an inline interpreter program whose text contains "RESUME.md"
(even `python3 -c "print('RESUME.md')"`), never `cat`/`grep`/`git log` on one. The old RESUME.md of a scope
that migrated to a shared store is refused ("write the shared store's RESUME.md instead").
Known limits, as with checkout_guard: a program that writes on its own (`python3 script.py`: its
text is not in the command), a program piped in (`echo '...' | python3`), an interpreter
program that builds the name from pieces (`'RESUME' + '.md'`) or reaches a store only through a
chdir the command does not show, and a shell path built from `$VAR` or `"$HOME/..."` (not
expanded) are not seen. Also not seen: an interpreter reached through a wrapper the parser does
not strip (`/usr/bin/env python3 -c ...`, `uv run python -c ...`), a program inside `$(...)`
within double quotes (`echo "$(python3 -c ...)"`, `python3 -c "$(cat <<'EOF' ...)"`), and a
home-relative literal built at run time (`Path.home() / '.../RESUME.md'`,
`os.environ['HOME'] + '/.../RESUME.md'`). A heredoc fed to a script file
(`python3 tool.py note - <<EOF`) is data, not a program, and is not judged. Also not caught, because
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
_PROG_FLAG_RE = re.compile(r"^-[A-Za-z0-9]*[ceEp]$")
_PROG_ATTACHED_RE = re.compile(r"^-[ceE](.+)$")
_RESUME_TOKEN_RE = re.compile(r"[A-Za-z0-9_~./+@${}-]*RESUME\.md")
_ABS_LITERAL_RE = re.compile(r"(?:~|/)[A-Za-z0-9_./~+@-]*")


def _heredoc_bodies(cmd):
    """Heredoc bodies of cmd in operator order, parsed like checkout_guard.strip_heredocs (which
    drops them). An unterminated heredoc yields None (strip_heredocs leaves it alone)."""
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
                bodies.append(None)
    return bodies


_VALUE_FLAGS = {"python": ("-X", "-W"), "perl": ("-I", "-M", "-m"), "ruby": ("-I", "-r"),
                "node": ("-r", "--require")}


def _scan_interp(argv):
    """(inline programs from -c/-e/-E/-p args, stdin_is_program) for an interpreter argv.
    stdin is the program only when there is no script operand (or it is `-` or /dev/stdin)."""
    kind = re.match(r"[a-z]+", os.path.basename(argv[0])).group(0)
    kind = "node" if kind == "nodejs" else kind
    vflags = _VALUE_FLAGS.get(kind, ())
    progs, i = [], 1
    while i < len(argv):
        a = argv[i]
        if a in ("-", "/dev/stdin"):
            return progs, True
        if not a.startswith("-"):
            return progs, False  # a script operand: stdin is its data
        if a in vflags:
            i += 2
            continue
        m = _PROG_ATTACHED_RE.match(a)
        if m:
            progs.append(m.group(1))
        elif (_PROG_FLAG_RE.match(a) or a == "--eval") and i + 1 < len(argv):
            progs.append(argv[i + 1])
            i += 2
            continue
        elif a == "-m" and kind == "python":
            return progs, False  # `python -m mod`: stdin is data
        i += 1
    return progs, True


def interpreter_programs(cmd, cwd, depth=0):
    """(program text, cwd) for every inline interpreter program in a shell command: a heredoc or
    here-string on an interpreter's stdin, or its -c / -e / -E argument; also inside bash -c / eval."""
    import checkout_guard as cg
    out = []
    bodies = _heredoc_bodies(cmd)
    ins = []
    segs = cg.split_segments(cg.strip_heredocs(cmd), stdin=ins)
    k = 0
    nops = sum(1 for sin in ins for op, _w in sin if op in ("<<", "<<skip"))
    # operator count and body count disagree (a `<<` in a comment, quote or $((..))), or a body
    # is unterminated: fail safe by handing EVERY body to every interpreter segment
    misaligned = nops != len(bodies) or any(b is None for b in bodies)
    for (seg, _writes, _sub), sin in zip(segs, ins):
        mine = []
        for op, word in sin:
            if op in ("<<", "<<skip"):
                if not misaligned and op == "<<":
                    mine.append(bodies[k])
                k += 1
            elif op == "<<<":
                mine.append(word)
        if misaligned and any(op in ("<<", "<<skip") for op, _w in sin):
            mine += [b for b in bodies if b]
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
            continue
        if _INTERP_RE.match(name):
            progs, stdin_prog = _scan_interp(argv)
            out += [(t, cwd) for t in progs]
            if stdin_prog:
                out += [(b, cwd) for b in mine if b]
        elif name in cg.SHELLS and depth < 3:
            script = cg._script_of(argv)
            if script:
                out += interpreter_programs(script, cwd, depth + 1)
            out += [x for b in mine if b for x in interpreter_programs(b, cwd, depth + 1)]
        elif name == "eval" and depth < 3 and len(argv) > 1:
            out += interpreter_programs(" ".join(argv[1:]), cwd, depth + 1)
    return out


def _inside(path, dirs):
    return any(path == d or path.startswith(d + os.sep) for d in dirs)


def program_hit(text, cwd, known):
    """The known RESUME.md an inline interpreter program names, else None. A RESUME.md named in a
    form that cannot be resolved counts as a hit when the cwd or a literal path in the text lies
    inside a configured store (fail safe)."""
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
        if _inside(os.path.realpath(cwd), dirs):
            return os.path.join(os.path.realpath(cwd), "RESUME.md")
        for lit in _ABS_LITERAL_RE.findall(text):
            real = os.path.realpath(os.path.expanduser(lit))
            if _inside(real, dirs):
                return os.path.join(real, "RESUME.md")
    return None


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
        progs = [(t, c) for t, c in interpreter_programs(cmd, cwd) if "RESUME.md" in t]
        if not targets and not progs:
            return None  # nothing it writes is a RESUME.md: no config needed, none loaded
        cfg, err = _load_or_refuse()
        if err:
            return err
        known = resume_guard.configured_resumes(cfg) | set(resume_guard.legacy_resumes(cfg))
        hit = next((t for t in targets if t in known), None)
        if not hit:
            hit = next((h for h in (program_hit(t, c, known) for t, c in progs) if h), None)
        return BASH_REFUSAL % hit if hit else None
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
        # inline interpreter programs naming a RESUME.md (issue #295)
        for cmd in ("python3 - <<'EOF'\np = '%s'\nopen(p, 'w').write('x')\nEOF" % resume,
                    "python3 -c \"open('%s','a').write('x')\"" % resume,
                    "bash -c 'python3 -c \"open(\\\"%s\\\",\\\"a\\\")\"'" % resume,
                    "perl -e 'open(F, \">>%s\")'" % resume,
                    "python3 - <<'EOF'\nopen('~/../store/RESUME.md','w')\nEOF",
                    "python3 - <<'EOF'\nimport os\nopen(os.path.join('%s', 'RESUME.md'), 'a')\nEOF" % store,
                    "cd %s && python3 -c \"open('RESUME.md','a')\"" % store):
            rc, err = run({"tool_name": "Bash", "tool_input": {"command": cmd}})
            check("interpreter program naming a store RESUME refused: %s" % cmd[:44].replace("\n", " "),
                  rc == 2 and "Edit or Write" in err, (rc, err))
        for cmd in ("python3 - <<'EOF'\nopen('%s','w')\nEOF" % other,
                    "python3 - <<'EOF'\nopen('%s','w').write('x')\nEOF" % stray,
                    "python3 -c \"print(open('%s').read())\"" % other,
                    "grep -n a %s && wc -l %s" % (resume, resume),
                    "echo RESUME.md",
                    "python3 -c 'print(1)'"):
            rc, err = run({"tool_name": "Bash", "tool_input": {"command": cmd}})
            check("interpreter anti-population passes: %s" % cmd[:44].replace("\n", " "),
                  rc == 0 and err == "", (rc, err))
        rc, err = run({"tool_name": "Bash", "tool_input": {"command": "python3 -c 'print(1)'"}}, bad)
        check("broken config: an interpreter program that names no RESUME.md is untouched",
              rc == 0 and err == "", (rc, err))
        rc, err = run({"tool_name": "Bash", "tool_input": {"command": "python3 script.py %s" % resume}})
        check("known limit: a script FILE is not seen", rc == 0, (rc, err))
        # round 1 of PR #298: script-file stdin is data, misaligned heredocs fail safe, value flags
        py_hd = "python3 - <<'EOF'\nopen('%s','w').write('x')\nEOF" % resume
        for pre in ("# shift: 1 <<n\n", "echo 'a <<X' ;\n", "echo $((1<<n));\n"):
            rc, err = run({"tool_name": "Bash", "tool_input": {"command": pre + py_hd}})
            check("stray << before an interpreter heredoc still refused: %s" % pre.strip()[:20],
                  rc == 2 and "Edit or Write" in err, (rc, err))
        rc, err = run({"tool_name": "Bash", "tool_input": {"command":
                       "python3 -W ignore -c \"open('%s','w')\"" % resume}})
        check("a value-taking flag before -c does not hide the program", rc == 2, (rc, err))
        rc, err = run({"tool_name": "Bash", "tool_input": {"command":
                       "perl -I lib -e 'open(F, \">%s\")'" % resume}})
        check("perl -I DIR -e is still seen", rc == 2, (rc, err))
        rc, err = run({"tool_name": "Bash", "tool_input": {"command":
                       "python3 tool.py note - <<'EOF'\nmoved items out of %s\nEOF" % resume}})
        check("a heredoc fed to a script FILE is data: passes", rc == 0 and err == "", (rc, err))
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
