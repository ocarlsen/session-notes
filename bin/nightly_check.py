#!/usr/bin/env python3
"""nightly_check -- the memory checks for every agent installed on this machine.

One run covers both agents when both are installed. For each one it runs
memory_hygiene_canary.py with SESSION_NOTES_AGENT set to that agent, so each
check sees only that agent's own stores (the two memories never mix). For
each it also runs `boot_budget.py check`, which measures that agent's boot
load: Claude Code's CLAUDE.md prefix, or Codex's AGENTS.md chain and SessionStart output.

An agent counts as installed when its home directory exists: paths.claude_home
for Claude, agent.codex_home for Codex.

    python3 nightly_check.py               # exit 0; prints only a could-not-check note or non-failing warnings when otherwise clean
    python3 nightly_check.py status        # one line (or nothing) from the last run's record
    python3 launch_agents.py install nightly-check   # run it every night (macOS)
    python3 nightly_check.py --selftest

It also runs `models_check.py` once in-process: the exact model ids in config [models] against
the vendors' model lists, only when ANTHROPIC_API_KEY or OPENAI_API_KEY is in the environment
(a missing id is a finding; an unreachable vendor is a could-not-check note, never a finding).

It also runs the skills_config check once: a configured `scopes[].manifest` or `[skills] local_dir`
that is missing or the wrong kind (a folder where a file belongs, or the reverse) is a finding.

Every run records itself in paths.last_check (default <state_dir>/last-check.json):
when it ran, the exit code, each check's outcome and the report. `status` reads that
file and prints at most one line, so a brief or prompt can show it: nothing when the
last run is clean (no warnings) and fresh; a warnings-only or findings summary, or a loud line when the last run
crashed, never ran, left an unreadable record, or is older than --max-age-days.

Exit codes: 0 clean, 3 findings (the report is on stdout), 1 a check crashed or the
record could not be written. `status` always exits 0.
"""
import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

BIN = os.path.dirname(os.path.realpath(__file__))
if BIN not in sys.path:
    sys.path.insert(0, BIN)

import boot_budget  # noqa: E402
import notes_config  # noqa: E402

EXIT_FINDINGS = 3
STATUS_VERSION = 1
REPORT_MAX_CHARS = 20000
DEFAULT_MAX_AGE_DAYS = 8


def claude_home_exists(home):
    """Claude Code's own directory exists. A directory holding only `session-notes` is the
    legacy runtime-state dir of a machine that ran these tools (Codex-only), not Claude."""
    if not os.path.isdir(home):
        return False
    try:
        names = os.listdir(home)
    except OSError:
        return False
    return not names or any(n != "session-notes" for n in names)


def installed_kinds(cfg_for):
    """The agent kinds whose home exists, in a fixed order. cfg_for(kind) -> config."""
    kinds = []
    if claude_home_exists(cfg_for("claude")["paths"]["claude_home"]):
        kinds.append("claude")
    if os.path.isdir(cfg_for("codex")["agent"]["codex_home"]):
        kinds.append("codex")
    return kinds


def checks_for(kind):
    """[(name, argv)] to run for one agent kind."""
    py = sys.executable or "python3"
    # boot_budget picks the agent's own mode from SESSION_NOTES_AGENT, which run_all sets per kind.
    return [("memory_hygiene_canary", [py, os.path.join(BIN, "memory_hygiene_canary.py")]),
            ("boot_budget", [py, os.path.join(BIN, "boot_budget.py"), "check"])]


# boot_budget's finding lines (its own tuple is the one source), plus HOOK, which is
# hook_registration's: an expected hook the agent's config does not register.
FINDING_PREFIXES = tuple(boot_budget.FINDING_PREFIXES) + ("HOOK ",)


def count_findings(name, text):
    """How many finding lines one check printed: the canary's "- " bullets, boot_budget's
    FILE / SCOPE / BLIND lines."""
    lines = text.splitlines()
    if name == "boot_budget":
        return sum(1 for ln in lines if ln.startswith(FINDING_PREFIXES))
    return sum(1 for ln in lines if ln.startswith("- "))


def last_check_path(env):
    """paths.last_check from the config, or None when no config can be loaded."""
    try:
        return notes_config.load(env=dict(env))["paths"]["last_check"]
    except notes_config.ConfigError:
        return None


def write_status(path, rc, checks, report, now):
    """Write the record atomically (temp file beside it, then os.replace)."""
    doc = {"version": STATUS_VERSION, "timestamp": now.isoformat(), "rc": rc,
           "checks": checks, "report": report[:REPORT_MAX_CHARS]}
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".last-check.", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run_all(env=None, run=None, out=None, now=None, models_opener=None):
    """Run every check for every installed agent, record the run, return the exit code.
    models_opener replaces urllib's urlopen for the models check (tests only)."""
    env = dict(os.environ if env is None else env)
    out = out or sys.stdout
    now = now or (lambda: datetime.now(timezone.utc))
    log = _Tee(out)
    checks = []
    rc = _run_checks(env, run or subprocess.run, log, checks, models_opener)
    path = last_check_path(env)
    if path:
        try:
            write_status(path, rc, checks, log.text, now())
        except (OSError, ValueError) as exc:
            out.write("nightly_check: cannot write the status file %s (%s: %s)\n"
                      % (path, type(exc).__name__, getattr(exc, "strerror", None) or exc))
            rc = 1
    return rc


class _Tee(object):
    """Writes through to `out` and keeps a copy for the status record."""

    def __init__(self, out):
        self.out, self.text = out, ""

    def write(self, s):
        self.text += s
        self.out.write(s)


def _run_checks(env, run, out, checks, models_opener=None):
    def cfg_for(kind):
        return notes_config.load(env=dict(env, SESSION_NOTES_AGENT=kind))

    try:
        kinds = installed_kinds(cfg_for)
    except notes_config.ConfigError as exc:
        out.write("nightly_check: bad config: %s\n" % exc)
        return 1
    if not kinds:
        out.write("nightly_check: no agent home found (neither Claude nor Codex)\n")
        return 1
    worst = 0
    for kind in kinds:
        shown_notes = set()  # a scope's note is printed once per agent, whichever check printed it
        for name, argv in checks_for(kind):
            try:
                r = run(argv, env=dict(env, SESSION_NOTES_AGENT=kind),
                        capture_output=True, text=True, timeout=600)
            except (subprocess.TimeoutExpired, OSError) as exc:
                # A hung or unlaunchable check is a crash of THAT check; the others
                # still run and the record is still written.
                checks.append({"agent": kind, "check": name, "status": "crashed", "findings": 0})
                out.write("== %s: %s (CRASHED %s: %s) ==\n" % (kind, name, type(exc).__name__, exc))
                worst = 1
                continue
            text = (r.stdout or "") + (r.stderr or "")
            if r.returncode == 0:
                row = {"agent": kind, "check": name, "status": "clean", "findings": 0}
                # boot_budget prints WARN lines at exit 0 (a RESUME near the Codex boot cliff):
                # recorded and shown, never counted as a finding or a failure.
                warns = [ln for ln in text.splitlines() if ln.startswith("WARN ")] \
                    if name == "boot_budget" else []
                if warns:
                    row["warnings"] = warns
                    out.write("== %s: %s (warnings) ==\n%s\n" % (kind, name, "\n".join(warns)))
                # A `NOTE ` line (macOS privacy blocked a read, so a scope was not checked) is
                # recorded and shown once per agent, never counted as a finding.
                notes = [ln for ln in text.splitlines() if ln.startswith("NOTE ")]
                if notes:
                    row["notes"] = notes
                    fresh = [ln for ln in notes if ln not in shown_notes]
                    shown_notes.update(notes)
                    if fresh:
                        out.write("== %s: %s (note) ==\n%s\n" % (kind, name, "\n".join(fresh)))
                checks.append(row)
                continue
            # boot_budget check exits 1 on a finding (each a FILE/SCOPE/BLIND/SHARED STORE/GLOBAL STORE line); the
            # canary exits 3. Anything else, a traceback, or a boot_budget 1 with no finding
            # line (a bad config, say) is a crash and outranks findings.
            if name == "boot_budget":
                crashed = r.returncode != 1 or not any(
                    ln.startswith(FINDING_PREFIXES) for ln in text.splitlines())
            else:
                crashed = r.returncode != EXIT_FINDINGS
            crashed = crashed or "Traceback" in text
            row = {"agent": kind, "check": name,
                   "status": "crashed" if crashed else "findings",
                   "findings": 0 if crashed else count_findings(name, text)}
            if not crashed:
                # Its NOTE lines sit inside the dump below; record them and count them as shown,
                # so another check's identical note is not printed a second time.
                notes = [ln for ln in text.splitlines() if ln.startswith("NOTE ")]
                if notes:
                    row["notes"] = notes
                    shown_notes.update(notes)
            checks.append(row)
            out.write("== %s: %s (%s) ==\n%s\n" % (
                kind, name, "CRASHED rc=%d" % r.returncode if crashed else "findings",
                text.rstrip()))
            if crashed:
                worst = 1
            elif worst != 1:
                worst = EXIT_FINDINGS
    worst = max_rc(worst, _hooks_check(env, out, checks, kinds))
    worst = max_rc(worst, _environment_check(env, out, checks))
    worst = max_rc(worst, _skills_config_check(env, out, checks))
    return max_rc(worst, _models_check(env, out, checks, models_opener))


def max_rc(a, b):
    """The worse of two exit codes: a crash (1) outranks findings (3) outranks clean (0)."""
    if 1 in (a, b):
        return 1
    return max(a, b)


def _hooks_check(env, out, checks, kinds):
    """hook_registration's check per installed agent, in-process: an expected hook the agent's
    live config (settings.json / hooks.json) does not register is a `HOOK` finding; an unreadable
    config is one BLIND line. Silent (nothing printed or recorded) when all is registered. Returns 0, 1 or 3."""
    worst = 0
    for kind in kinds:
        try:
            import hook_registration
            lines = hook_registration.check_kind(
                kind, notes_config.load(env=dict(env, SESSION_NOTES_AGENT=kind)))
        except Exception as exc:  # a crash of THIS check; the others already ran
            checks.append({"agent": kind, "check": "hook_registration", "status": "crashed", "findings": 0})
            out.write("== %s: hook_registration (CRASHED %s: %s) ==\n" % (kind, type(exc).__name__, exc))
            worst = 1
            continue
        if not lines:   # silence is the all-clear: no record row either, like the models check
            continue
        checks.append({"agent": kind, "check": "hook_registration", "status": "findings",
                       "findings": sum(1 for ln in lines if ln.startswith(FINDING_PREFIXES))})
        out.write("== %s: hook_registration (findings) ==\n%s\n" % (kind, "\n".join(lines)))
        worst = max_rc(worst, EXIT_FINDINGS)
    return worst


def _missing(path, want_dir):
    """True when `path` is definitely absent or the wrong kind (ENOENT, ENOTDIR, a file where a
    folder belongs and the reverse); False when present; None when it cannot be told (a
    permission block, e.g. macOS privacy), which is never a finding."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return None
    return not (stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode))


def _skills_config_check(env, out, checks):
    """A configured `scopes[].manifest` or `[skills] local_dir` that does not exist is a finding:
    /reflect and /refresh read them and skip a missing one (reflect Step 6 reports the skip), so
    this is the standing check that shows it without a session. Runs once (both agents share the config). Silent when all is present or unset.
    Returns 0, 1 or 3."""
    try:
        cfg = notes_config.load(env=dict(env))
        lines, notes = [], []
        wanted = [("MANIFEST %s" % s["name"], s["manifest"], False)
                  for s in cfg["scopes"] if s["manifest"]]
        if cfg["skills"]["local_dir"]:
            wanted.append(("SKILL ADDENDA", cfg["skills"]["local_dir"], True))
        for label, path, want_dir in wanted:
            gone = _missing(path, want_dir)
            if gone:
                if os.path.exists(path):
                    what = "is a %s, not a %s" % ("file" if want_dir else "folder",
                                                  "folder" if want_dir else "file")
                else:
                    what = "does not exist"
                lines.append("%s: %s %s (the skills skip it)" % (label, path, what))
            elif gone is None:
                notes.append("NOTE %s: could not check %s" % (label, path))
    except Exception as exc:  # a crash of THIS check; the others already ran
        checks.append({"agent": "all", "check": "skills_config", "status": "crashed", "findings": 0})
        out.write("== all: skills_config (CRASHED %s: %s) ==\n" % (type(exc).__name__, exc))
        return 1
    if not lines:
        if notes:   # could-not-check: shown, never a finding
            checks.append({"agent": "all", "check": "skills_config", "status": "clean",
                           "findings": 0, "notes": notes})
            out.write("== all: skills_config (note) ==\n%s\n" % "\n".join(notes))
        return 0
    checks.append({"agent": "all", "check": "skills_config", "status": "findings",
                   "findings": len(lines)})
    if notes:
        checks[-1]["notes"] = notes
    out.write("== all: skills_config (findings) ==\n%s\n" % "\n".join(lines + notes))
    return EXIT_FINDINGS


def _environment_check(env, out, checks):
    """environment_render.py's drift check, run in-process. It covers both agents' targets
    at once, so it runs once, not per agent, and only when an environment source file exists
    (nothing is recorded or printed when the feature is not set up). Returns 0, 1 or 3."""
    try:
        import environment_render
        ran, rc, text = environment_render.check(dict(env))
    except Exception as exc:  # a crash of THIS check; the others already ran
        checks.append({"agent": "all", "check": "environment_render", "status": "crashed",
                       "findings": 0})
        out.write("== all: environment_render (CRASHED %s: %s) ==\n" % (type(exc).__name__, exc))
        return 1
    if not ran:
        return 0
    if rc == 0:
        checks.append({"agent": "all", "check": "environment_render", "status": "clean",
                       "findings": 0})
        if text.strip():   # a could-not-check note: in the report, never a finding
            out.write("== all: environment_render (note) ==\n%s\n" % text.rstrip())
        return 0
    findings = sum(1 for ln in text.splitlines() if ln.startswith(("claude: ", "codex: ", "upstream ")))
    checks.append({"agent": "all", "check": "environment_render", "status": "findings",
                   "findings": findings})
    out.write("== all: environment_render (findings) ==\n%s\n" % text.rstrip())
    return EXIT_FINDINGS


def _models_check(env, out, checks, opener=None):
    """models_check.py's vendor-list check, run in-process once (it covers both agents' [models]).
    With no API key in the environment nothing is queried: nothing is printed or recorded.
    An unreachable vendor is a could-not-check note in the report, never a finding, like
    environment_render's. Returns 0, 1 or 3."""
    try:
        import models_check
        models = notes_config.load(env=dict(env))["models"]
        res = models_check.run_check(models, dict(env), opener)
    except Exception as exc:  # a crash of THIS check; the others already ran
        checks.append({"agent": "all", "check": "models_check", "status": "crashed", "findings": 0})
        out.write("== all: models_check (CRASHED %s) ==\n" % type(exc).__name__)
        return 1
    if not res["queried"]:
        return 0
    # Only could-not-check notes reach the report; "aliases not checked" and "no key" are
    # routine and stay in the standalone CLI output.
    notes = [n for n in res["notes"] if "could not check" in n]
    if not res["findings"]:
        row = {"agent": "all", "check": "models_check", "status": "clean", "findings": 0}
        if res.get("warnings"):   # a rejected key: recorded so the status line surfaces it
            row["warnings"] = list(res["warnings"])
        checks.append(row)
        text = "\n".join(res["fyi"] + notes)
        if text:
            out.write("== all: models_check (note) ==\n%s\n" % text)
        return 0
    row = {"agent": "all", "check": "models_check", "status": "findings",
           "findings": len(res["findings"])}
    if res.get("warnings"):
        row["warnings"] = list(res["warnings"])
    checks.append(row)
    out.write("== all: models_check (findings) ==\n%s\n" % "\n".join(res["findings"] + res["fyi"] + notes))
    return EXIT_FINDINGS


def status_line(path, max_age_days=DEFAULT_MAX_AGE_DAYS, now=None):
    """The one line `status` prints, or "" when the last run is clean, warning-free and fresh.
    Fails closed: anything it cannot positively read as clean is a loud line."""
    now = now or datetime.now(timezone.utc)
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return "MEMORY CHECKS NEVER RAN: no record at %s" % path
    except (OSError, ValueError) as exc:
        return "MEMORY CHECKS STATUS UNREADABLE: %s (%s)" % (path, type(exc).__name__)
    try:
        ran = datetime.fromisoformat(doc["timestamp"])
        if ran.tzinfo is None:
            raise ValueError("no UTC offset")
        if ran < datetime(1970, 1, 1, tzinfo=timezone.utc):
            # Explicit, not left to astimezone(): that overflows only in zones west of UTC.
            raise ValueError("timestamp before the epoch")
        rc, checks = doc["rc"], doc["checks"]
        rows = [(c["agent"], c["check"], c["status"], int(c["findings"])) for c in checks]
        age = (now - ran).total_seconds() / 86400.0
        # Range check on the aware UTC value, BEFORE astimezone(): that overflows for a
        # year-9999 stamp only in some zones, which made the message depend on the local TZ.
        future = age < -1
        day = None if future else ran.astimezone().strftime("%Y-%m-%d")
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return "MEMORY CHECKS STATUS UNREADABLE: %s (malformed record)" % path
    if type(rc) is not int or rc not in (0, 1, EXIT_FINDINGS):
        return "MEMORY CHECKS STATUS UNREADABLE: %s (unknown rc %r)" % (path, rc)
    if future:
        return "MEMORY CHECKS STATUS UNREADABLE: timestamp in the future (%s)" % path
    if age > max_age_days:
        return "MEMORY CHECKS STALE: last run %s, %d days ago" % (day, int(age))
    bad = ", ".join("%s %s" % (a, n) for a, n, st, _ in rows if st not in ("clean", "findings"))
    if bad or rc == 1:
        return "MEMORY CHECKS CRASHED (%s): %s" % (day, bad or "see nightly_check.py")
    found = [(a, n, f) for a, n, st, f in rows if st == "findings"]
    nwarn = 0
    for c in checks:
        if not isinstance(c, dict):
            continue
        w = c.get("warnings", [])
        if not isinstance(w, list):
            return "MEMORY CHECKS STATUS UNREADABLE: %s (malformed warnings)" % path
        nwarn += len(w)
    if rc == 0 and not found and nwarn:
        return ("Memory checks (%s): %d warning(s), nothing failing; run nightly_check.py for the "
                "report" % (day, nwarn))
    if rc == 0 and not found:
        return ""
    if not found:
        return "Memory checks (%s): findings reported; run nightly_check.py for the report" % day
    total = sum(f for _, _, f in found)
    return ("Memory checks (%s): %d findings (%s); run nightly_check.py for the report"
            % (day, total, ", ".join("%s %s %d" % x for x in found)))


# ---------------------------------------------------------------- selftest
def selftest():
    fails = []

    def check(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    class R(object):
        def __init__(self, rc, so=""):
            self.returncode, self.stdout, self.stderr = rc, so, ""

    with tempfile.TemporaryDirectory() as d:
        claude_home = os.path.join(d, "claude")
        codex_home = os.path.join(d, "codex")
        conf = os.path.join(d, "config.toml")
        with open(conf, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s"\nstate_dir = "%s"\n[agent]\ncodex_home = "%s"\n'
                     % (claude_home, os.path.join(d, "state"), codex_home))
        env = {"SESSION_NOTES_CONFIG": conf, "HOME": d}

        def fake(results):
            calls = []

            def run(argv, env=None, **kw):
                name = os.path.basename(argv[1])
                calls.append((env["SESSION_NOTES_AGENT"], name))
                return results.get((env["SESSION_NOTES_AGENT"], name), R(0))
            return run, calls

        run, calls = fake({})
        buf = _Buf()
        check("no agent home: exit 1", run_all(env, run, buf) == 1 and not calls)

        # session-notes' own legacy state dir under the Claude home is not a Claude install
        os.makedirs(os.path.join(claude_home, "session-notes", "state"))
        check("a Claude home holding only session-notes state is not Claude installed",
              not claude_home_exists(claude_home))
        run, calls = fake({})
        buf = _Buf()
        check("... so no Claude checks run on it", run_all(env, run, buf) == 1 and not calls)
        os.makedirs(os.path.join(claude_home, "projects"))
        check("a Claude home with anything else in it is Claude installed", claude_home_exists(claude_home))
        command_rm = __import__("shutil").rmtree
        command_rm(claude_home)
        os.makedirs(claude_home)
        run, calls = fake({})
        buf = _Buf()
        rc = run_all(env, run, buf)
        check("claude only: canary + boot_budget under SESSION_NOTES_AGENT=claude, silent, 0",
              rc == 0 and buf.text == "" and calls == [
                  ("claude", "memory_hygiene_canary.py"), ("claude", "boot_budget.py")])

        os.makedirs(codex_home)
        run, calls = fake({("codex", "memory_hygiene_canary.py"): R(3, "## Store: global\n- x")})
        buf = _Buf()
        rc = run_all(env, run, buf)
        check("both agents: each agent's canary and boot_budget run with its own kind",
              calls == [("claude", "memory_hygiene_canary.py"), ("claude", "boot_budget.py"),
                        ("codex", "memory_hygiene_canary.py"), ("codex", "boot_budget.py")])
        check("a finding exits 3 and names the agent", rc == 3 and "== codex: memory_hygiene_canary"
              " (findings)" in buf.text)

        run, _ = fake({("claude", "boot_budget.py"): R(1, "FILE x: over budget"),
                       ("codex", "memory_hygiene_canary.py"): R(3, "x")})
        check("boot_budget's exit 1 is a finding, not a crash", run_all(env, run, _Buf()) == 3)
        run, _ = fake({("claude", "boot_budget.py"): R(1, "boot_budget: bad config: x")})
        check("boot_budget's exit 1 with no FILE/SCOPE line is a crash", run_all(env, run, _Buf()) == 1)

        run, _ = fake({("claude", "memory_hygiene_canary.py"): R(1, "Traceback (most recent")})
        buf = _Buf()
        check("a crash outranks findings: exit 1, labelled CRASHED",
              run_all(env, run, buf) == 1 and "CRASHED" in buf.text)

        run, _ = fake({("claude", "memory_hygiene_canary.py"): R(1, "Traceback"),
                       ("codex", "memory_hygiene_canary.py"): R(3, "x")})
        check("a later finding does not mask an earlier crash", run_all(env, run, _Buf()) == 1)

        run, _ = fake({("claude", "boot_budget.py"): R(
            1, "BLIND ~/p/.claude/settings.json: cannot read (PermissionError: Operation not "
               "permitted); the check is blind for scope /p")})
        buf = _Buf()
        check("a boot_budget BLIND line is a finding, not a crash",
              run_all(env, run, buf) == 3 and "(findings)" in buf.text)

        # every finding line boot_budget can print is a finding, never a crash (exit 1)
        for fl in ("RESUME NOT LOADED x: never loaded", "MEMORY NOT LOADED x: not imported",
                   "NATIVE CUT ~/m.md: 3 of 9 lines load", "DOUBLE LOAD ~/m.md: may double-load",
                   "OLD STORE NAME x: old-name store", "CODEX HOOKS: handler limit too low"):
            run, _ = fake({("claude", "boot_budget.py"): R(1, fl + "\n")})
            nbuf, nchecks = _Buf(), []
            nrc = _run_checks(env, run, nbuf, nchecks)
            nrow = [c for c in nchecks if c["agent"] == "claude" and c["check"] == "boot_budget"][0]
            check("boot_budget %r is a scored finding (rc 3), not a crash" % fl.split(":")[0],
                  nrc == EXIT_FINDINGS and nrow["status"] == "findings" and nrow["findings"] == 1)

        # a NOTE line at exit 0 (macOS privacy blocked a read): shown under "(note)", recorded on
        # the row, never a finding; the same note from both checks of one agent is shown once
        nl = "NOTE ~/Documents/Ledger: not checked: macOS privacy protection blocks /usr/bin/python3 from reading ~/Documents (2 files)."
        run, _ = fake({("claude", "boot_budget.py"): R(0, nl + "\n"),
                       ("claude", "memory_hygiene_canary.py"): R(0, nl + "\n")})
        nbuf, nchecks = _Buf(), []
        nrc = _run_checks(env, run, nbuf, nchecks)
        nrows = [c for c in nchecks if c["agent"] == "claude"]
        check("a NOTE at exit 0: rc 0, rows stay clean with findings 0 and the line under notes",
              nrc == 0 and all(c["status"] == "clean" and c["findings"] == 0 and c["notes"] == [nl]
                               for c in nrows) and len(nrows) == 2)
        check("... shown once under '(note)' although both checks printed it",
              nbuf.text.count(nl) == 1 and "== claude: memory_hygiene_canary (note) ==" in nbuf.text
              and "(findings)" not in nbuf.text)
        # a NOTE inside a findings dump counts as shown: the other check's identical note is not repeated
        run, _ = fake({("claude", "memory_hygiene_canary.py"): R(3, "## Store: x\n- a finding\n" + nl + "\n"),
                       ("claude", "boot_budget.py"): R(0, nl + "\n")})
        nbuf2, nchecks2 = _Buf(), []
        nrc2 = _run_checks(env, run, nbuf2, nchecks2)
        crow = [c for c in nchecks2 if c["agent"] == "claude" and c["check"] == "memory_hygiene_canary"][0]
        check("canary rc 3 with a finding + NOTE, boot_budget rc 0 with the same NOTE: rc 3, canary row has notes, "
              "the NOTE appears once (in the dump), no '(note)' section",
              nrc2 == EXIT_FINDINGS and crow["notes"] == [nl] and crow["findings"] == 1
              and nbuf2.text.count(nl) == 1 and "(note)" not in nbuf2.text)
        npath = os.path.join(d, "note-status.json")
        write_status(npath, 0, nchecks, nbuf.text, datetime.now(timezone.utc))
        check("status stays silent for a clean run that only has notes", status_line(npath) == "")

        # a WARN line at exit 0 is recorded and shown, never a finding or a crash
        wl = "WARN ~/x/RESUME.md: 900 of 1,000 chars of the room the SessionStart pack leaves it"
        run, _ = fake({("claude", "boot_budget.py"): R(0, wl + "\n")})
        wbuf, wchecks = _Buf(), []
        wrc = _run_checks(env, run, wbuf, wchecks)
        wrow = [c for c in wchecks if c["check"] == "boot_budget" and c["agent"] == "claude"][0]
        check("a boot_budget WARN at exit 0: rc 0, still status clean, the line recorded under warnings",
              wrc == 0 and wrow["status"] == "clean" and wrow["findings"] == 0
              and wrow["warnings"] == [wl] and wl in wbuf.text)
        wpath = os.path.join(d, "warn-status.json")
        write_status(wpath, 0, wchecks, wbuf.text, datetime.now(timezone.utc))
        wline = status_line(wpath)
        check("status line mentions the warning without calling it a crash or a finding",
              "1 warning" in wline and "CRASHED" not in wline and "STALE" not in wline)

        # --- environment_render's could-not-check note reaches the report, not the rc
        import environment_render
        saved_check = environment_render.check
        environment_render.check = lambda env=None: (True, 0, "upstream: could not check (no codex)\n")
        try:
            nbuf = _Buf()
            nchecks = []
            nrc = _environment_check({}, nbuf, nchecks)
        finally:
            environment_render.check = saved_check
        check("environment note: in the report text, rc 0, recorded clean not as a finding",
              nrc == 0 and "could not check" in nbuf.text
              and nchecks == [{"agent": "all", "check": "environment_render", "status": "clean",
                               "findings": 0}])

        # --- skills_config: a configured scope manifest / skills.local_dir that is missing
        sd = os.path.join(d, "sk")
        os.makedirs(os.path.join(sd, "root"))
        sconf = os.path.join(sd, "config.toml")
        senv = {"SESSION_NOTES_CONFIG": sconf, "HOME": sd}

        def sk_run(toml):
            with open(sconf, "w") as fh:
                fh.write(toml)
            sbuf, schecks = _Buf(), []
            return _skills_config_check(senv, sbuf, schecks), sbuf.text, schecks

        src, stext, schecks = sk_run("")
        check("skills_config: nothing configured: rc 0, silent, no row",
              src == 0 and stext == "" and schecks == [])
        scope = '[[scopes]]\nname = "s1"\nroot = "%s"\nmanifest = "scope.md"\n' % os.path.join(sd, "root")
        src, stext, schecks = sk_run(scope)
        check("skills_config: a missing manifest is a finding naming scope and path",
              src == EXIT_FINDINGS and "MANIFEST s1: %s" % os.path.join(sd, "root", "scope.md") in stext
              and schecks == [{"agent": "all", "check": "skills_config", "status": "findings",
                               "findings": 1}])
        open(os.path.join(sd, "root", "scope.md"), "w").close()
        src, stext, schecks = sk_run(scope)
        check("skills_config: a present manifest: rc 0, silent", src == 0 and stext == "" and schecks == [])
        ldir = os.path.join(sd, "addenda")
        src, stext, schecks = sk_run(scope + '[skills]\nlocal_dir = "%s"\n' % ldir)
        check("skills_config: a missing local_dir is a finding",
              src == EXIT_FINDINGS and "SKILL ADDENDA: %s" % ldir in stext
              and schecks[0]["findings"] == 1)
        open(ldir, "w").close()
        src, stext, _ = sk_run('[skills]\nlocal_dir = "%s"\n' % ldir)
        check("skills_config: local_dir that is a file, not a folder, is a finding",
              src == EXIT_FINDINGS and "SKILL ADDENDA" in stext)
        check("skills_config: wrong kind is reported as wrong kind, not missing",
              "is a file, not a folder" in stext and "does not exist" not in stext)
        os.remove(ldir)
        os.makedirs(ldir)
        src, stext, schecks = sk_run(scope + '[skills]\nlocal_dir = "%s"\n' % ldir)
        check("skills_config: manifest and local_dir present: rc 0, silent",
              src == 0 and stext == "" and schecks == [])
        src, stext, schecks = sk_run('[skills]\nlocal_dir = 3\n')
        check("skills_config: a bad config is a crash of this check (rc 1), not a finding",
              src == 1 and "CRASHED" in stext and schecks[0]["status"] == "crashed")

        # --- models_check: in-process, opener injected, no network
        import models_check as mc
        import urllib.error
        mkeys = dict(env, ANTHROPIC_API_KEY="k1", OPENAI_API_KEY="k2")

        def opener_for(openai_ids, boom=None):
            def op(req, timeout=None):
                if boom is not None:
                    raise boom
                return mc._Resp({"data": [{"id": i} for i in openai_ids]})
            return op
        run, _ = fake({})
        mbuf, mchecks = _Buf(), []
        mrc = _run_checks(mkeys, run, mbuf, mchecks, opener_for(["gpt-6.2-astra", "gpt-6.2-sol"]))
        check("models_check: all ids listed: rc 0, recorded clean, silent",
              mrc == 0 and mbuf.text == "" and {"agent": "all", "check": "models_check",
                                                "status": "clean", "findings": 0} in mchecks)
        mbuf, mchecks = _Buf(), []
        mrc = _run_checks(mkeys, run, mbuf, mchecks, opener_for(["gpt-6.2-sol"]))
        check("models_check: a missing id is rc 3, counted, '== all: models_check (findings) =='",
              mrc == 3 and "== all: models_check (findings) ==" in mbuf.text
              and {"agent": "all", "check": "models_check", "status": "findings", "findings": 1}
              in mchecks)
        mbuf, mchecks = _Buf(), []
        mrc = _run_checks(mkeys, run, mbuf, mchecks, opener_for([], boom=OSError("echo k1")))
        check("models_check: unreachable vendor is a note: rc 0, clean row, no message text",
              mrc == 0 and "openai: could not check (OSError)" in mbuf.text and "echo" not in mbuf.text
              and {"agent": "all", "check": "models_check", "status": "clean", "findings": 0} in mchecks)
        mbuf, mchecks = _Buf(), []
        mrc = _run_checks(mkeys, run, mbuf, mchecks,
                          opener_for([], boom=urllib.error.HTTPError("u", 401, "x", {}, None)))
        wrow = [c for c in mchecks if c["check"] == "models_check"]
        check("models_check: a rejected key (401) is rc 0 with a warnings row, still status clean",
              mrc == 0 and wrow and wrow[0]["status"] == "clean"
              and wrow[0]["warnings"] == ["openai: key rejected (HTTP 401)"])
        wpath2 = os.path.join(d, "wk.json")
        with open(wpath2, "w") as fh:
            json.dump({"timestamp": datetime.now(timezone.utc).isoformat(), "rc": 0,
                       "checks": wrow}, fh)
        check("models_check: the status line surfaces the rejected-key warning",
              "1 warning" in status_line(wpath2))
        rbuf, rchecks = _Buf(), []
        check("models_check: no key means nothing printed or recorded",
              _run_checks(env, run, rbuf, rchecks, opener_for([])) == 0 and rbuf.text == ""
              and all(c["check"] != "models_check" for c in rchecks))
        mbuf = _Buf()
        check("models_check: run_all threads the opener and exits 3 on a finding",
              run_all(mkeys, run, mbuf, models_opener=opener_for(["gpt-6.2-sol"])) == 3
              and "models_check (findings)" in mbuf.text)
        saved_run_check = mc.run_check
        mc.run_check = lambda *a, **k: 1 / 0
        try:
            cbuf, cchecks = _Buf(), []
            crc = _models_check(mkeys, cbuf, cchecks)
        finally:
            mc.run_check = saved_run_check
        check("models_check: a crash is rc 1, recorded crashed",
              crc == 1 and cchecks[0]["status"] == "crashed" and "CRASHED ZeroDivisionError" in cbuf.text)

        # --- hook_registration through run_all ---
        run, _ = fake({})
        import setup_claude
        sp = os.path.join(claude_home, "settings.json")
        good = json.dumps({"hooks": json.loads(setup_claude.hooks_json("~/sn"))})
        buf = _Buf()
        check("no settings.json (not installed): silent rc 0", run_all(env, run, buf) == 0 and buf.text == "")
        with open(sp, "w") as fh:
            fh.write(good.replace("resume_size_guard.py", "other_guard.py"))
        buf = _Buf()
        rc = run_all(env, run, buf)
        check("an unregistered hook: rc 3 and one HOOK line naming it",
              rc == EXIT_FINDINGS and buf.text.count("HOOK claude PreToolUse resume_size_guard.py: not registered in ") == 1
              and "== claude: hook_registration (findings) ==" in buf.text)
        with open(os.path.join(d, "state", "last-check.json")) as fh:
            rows = [c for c in json.load(fh)["checks"] if c["check"] == "hook_registration"]
        check("... recorded as one findings row", rows == [{"agent": "claude", "check": "hook_registration",
                                                            "status": "findings", "findings": 1}])
        check("count_findings-style prefix: HOOK lines are findings",
              "HOOK " in FINDING_PREFIXES and "BLIND " in FINDING_PREFIXES)
        with open(sp, "w") as fh:
            fh.write("{broken")
        buf = _Buf()
        rc = run_all(env, run, buf)
        check("unparseable settings.json: rc 3 with one BLIND line, no crash",
              rc == EXIT_FINDINGS and buf.text.count("BLIND claude: cannot read ") == 1)
        with open(sp, "w") as fh:
            fh.write(good)
        buf = _Buf()
        check("registered again: silent rc 0", run_all(env, run, buf) == 0 and buf.text == "")
        os.unlink(sp)

        # --- the status record ---
        status_file = os.path.join(d, "state", "last-check.json")
        t0 = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
        run, _ = fake({("claude", "memory_hygiene_canary.py"): R(3, "# r\n- a\n- b\n"),
                       ("claude", "boot_budget.py"): R(1, "FILE x: 9 chars over budget 1\n"
                                                       "SCOPE y: total\nBLIND z: cannot read\n")})
        buf = _Buf()
        rc = run_all(env, run, buf, now=lambda: t0)
        with open(status_file) as fh:
            doc = json.load(fh)
        check("run_all writes the status file at the derived default path", doc["rc"] == rc == 3)
        check("record: version, UTC timestamp with offset",
              doc["version"] == 1 and doc["timestamp"] == "2026-01-10T12:00:00+00:00")
        check("record: per-check outcome and finding counts",
              {(c["agent"], c["check"]): (c["status"], c["findings"]) for c in doc["checks"]}
              == {("codex", "memory_hygiene_canary"): ("clean", 0), ("codex", "boot_budget"): ("clean", 0),
                  ("claude", "memory_hygiene_canary"): ("findings", 2),
                  ("claude", "boot_budget"): ("findings", 3)})
        check("record: report is the stdout text", doc["report"] == buf.text)
        run, _ = fake({("claude", "memory_hygiene_canary.py"): R(1, "Traceback x")})
        run_all(env, run, _Buf(), now=lambda: t0)
        with open(status_file) as fh:
            doc = json.load(fh)
        check("a crash is recorded: rc 1, status crashed",
              doc["rc"] == 1 and doc["checks"][0]["status"] == "crashed")
        run, _ = fake({("claude", "memory_hygiene_canary.py"): R(3, "x" * 30000)})
        run_all(env, run, _Buf(), now=lambda: t0)
        with open(status_file) as fh:
            check("the report is truncated to 20000 chars", len(json.load(fh)["report"]) == 20000)
        run, _ = fake({})
        run_all(env, run, _Buf(), now=lambda: t0)
        with open(status_file) as fh:
            doc = json.load(fh)
        check("a clean run is recorded too (rc 0, all clean)",
              doc["rc"] == 0 and all(c["status"] == "clean" for c in doc["checks"]))
        check("no temp file is left beside the record",
              os.listdir(os.path.dirname(status_file)) == ["last-check.json"])

        # a failure to write the record is loud and rc 1
        blocker = os.path.join(d, "blocker")
        with open(blocker, "w") as fh:
            fh.write("a file where a directory is needed")
        bad_conf = os.path.join(d, "bad.toml")
        with open(bad_conf, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s"\nlast_check = "%s"\n'
                     % (claude_home, os.path.join(blocker, "sub", "x.json")))
        buf = _Buf()
        rc = run_all({"SESSION_NOTES_CONFIG": bad_conf, "HOME": d}, run, buf, now=lambda: t0)
        check("a status file that cannot be written: reported on stdout, rc 1",
              rc == 1 and "cannot write the status file" in buf.text)

        # no agent home: still recorded
        empty = os.path.join(d, "empty.toml")
        with open(empty, "w") as fh:
            fh.write('[paths]\nclaude_home = "%s"\nstate_dir = "%s"\n[agent]\ncodex_home = "%s"\n'
                     % (os.path.join(d, "nohome1"), os.path.join(d, "state2"), os.path.join(d, "nohome2")))
        rc = run_all({"SESSION_NOTES_CONFIG": empty, "HOME": d}, run, _Buf(), now=lambda: t0)
        with open(os.path.join(d, "state2", "last-check.json")) as fh:
            check("no agent home: rc 1 and the record says so",
                  rc == 1 and json.load(fh)["rc"] == 1)

        # --- status ---
        def rec(rc, checks, when=t0, name="rec.json"):
            p = os.path.join(d, name)
            with open(p, "w") as fh:
                json.dump({"version": 1, "timestamp": when.isoformat(), "rc": rc,
                           "checks": checks, "report": ""}, fh)
            return p
        later = t0 + timedelta(days=1)
        clean = [{"agent": "claude", "check": "boot_budget", "status": "clean", "findings": 0}]
        check("status: clean and fresh prints nothing",
              status_line(rec(0, clean), 8, later) == "")
        check("status: rc 3 with no finding rows is a findings line, never '0 findings ()'",
              status_line(rec(3, clean), 8, later).startswith("Memory checks (")
              and "0 findings" not in status_line(rec(3, clean), 8, later))
        line = status_line(rec(3, [
            {"agent": "claude", "check": "memory_hygiene_canary", "status": "findings", "findings": 2},
            {"agent": "codex", "check": "memory_hygiene_canary", "status": "findings", "findings": 1}]),
            8, later)
        check("status: findings are summarised on one line",
              line.startswith("Memory checks (2026-01-") and "3 findings" in line
              and "claude memory_hygiene_canary 2" in line and "codex memory_hygiene_canary 1" in line
              and "\n" not in line and line.endswith("run nightly_check.py for the report"))
        line = status_line(rec(1, [{"agent": "claude", "check": "boot_budget",
                                    "status": "crashed", "findings": 0}]), 8, later)
        check("status: a crash is loud and names the check",
              line.startswith("MEMORY CHECKS CRASHED (") and "claude boot_budget" in line)
        check("status: no record = NEVER RAN",
              status_line(os.path.join(d, "absent.json"), 8, later).startswith("MEMORY CHECKS NEVER RAN"))
        garbage = os.path.join(d, "garbage.json")
        with open(garbage, "w") as fh:
            fh.write("{not json")
        check("status: a malformed record is UNREADABLE, with the path",
              status_line(garbage, 8, later).startswith("MEMORY CHECKS STATUS UNREADABLE")
              and garbage in status_line(garbage, 8, later))
        wrong = os.path.join(d, "wrong.json")
        with open(wrong, "w") as fh:
            fh.write('{"rc": 0}')
        check("status: a record missing fields is UNREADABLE",
              status_line(wrong, 8, later).startswith("MEMORY CHECKS STATUS UNREADABLE"))
        old = t0 + timedelta(days=9)
        check("status: older than max age = STALE, even when clean",
              status_line(rec(0, clean), 8, old).startswith("MEMORY CHECKS STALE: last run 2026-01-")
              and "9 days ago" in status_line(rec(0, clean), 8, old))
        check("status: stale outranks findings",
              status_line(rec(3, [{"agent": "claude", "check": "x", "status": "findings",
                                   "findings": 1}]), 8, old).startswith("MEMORY CHECKS STALE"))
        check("status: --max-age-days is honoured",
              status_line(rec(0, clean), 20, old) == "")

        # --- the future check runs on the UTC value: same message in every TZ ---
        far = rec(0, clean, when=datetime(9999, 12, 31, 23, 0, tzinfo=timezone.utc), name="far.json")
        code = ("import sys; sys.path.insert(0, %r); import nightly_check as n; "
                "print(n.status_line(%r, 8))" % (os.path.dirname(os.path.abspath(__file__)), far))
        msgs = {}
        for tz in ("UTC", "America/Chicago", "Etc/GMT-14"):
            msgs[tz] = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                      env=dict(os.environ, TZ=tz)).stdout.strip()
        check("status: a year-9999 stamp gives the identical 'future' message in every TZ",
              len(set(msgs.values())) == 1
              and "timestamp in the future" in msgs["UTC"])

        # --- fix round 1: a check that hangs or cannot launch still gets recorded ---
        for exc in (subprocess.TimeoutExpired(["x"], 600), FileNotFoundError(2, "No such file")):
            seen = []

            def boom(argv, env=None, **kw):
                seen.append(os.path.basename(argv[1]))
                if os.path.basename(argv[1]) == "memory_hygiene_canary.py" and env[
                        "SESSION_NOTES_AGENT"] == "claude":
                    raise exc
                return R(0)
            buf = _Buf()
            rc = run_all(env, boom, buf, now=lambda: t0)
            with open(status_file) as fh:
                doc = json.load(fh)
            check("%s from a check: rc 1, CRASHED block naming it, record rewritten, others still run"
                  % type(exc).__name__,
                  rc == 1 and "CRASHED %s" % type(exc).__name__ in buf.text
                  and doc["rc"] == 1 and doc["checks"][0]["status"] == "crashed"
                  and "boot_budget.py" in seen and len(doc["checks"]) == 4)

        def rec2(doc_over, name="rec2.json"):
            base = {"version": 1, "timestamp": t0.isoformat(), "rc": 0, "checks": clean, "report": ""}
            base.update(doc_over)
            p = os.path.join(d, name)
            with open(p, "w") as fh:
                fh.write(json.dumps(base))
            return p
        check("status: unknown rc is UNREADABLE",
              status_line(rec2({"rc": 2}), 8, later).startswith("MEMORY CHECKS STATUS UNREADABLE"))
        check("status: rc 'true' is not rc 1",
              status_line(rec2({"rc": True}), 8, later).startswith("MEMORY CHECKS STATUS UNREADABLE"))
        for bad_w in (5, "oops", {"a": 1}, 0, "", {}):
            wrow = [dict(clean[0], warnings=bad_w)] + list(clean[1:])
            check("status: a malformed warnings value %r is UNREADABLE, not a traceback" % (bad_w,),
                  status_line(rec2({"checks": wrow}), 8, later)
                  .startswith("MEMORY CHECKS STATUS UNREADABLE"))
        bad_row = [{"agent": "claude", "check": "x", "status": "weird", "findings": 0}]
        check("status: an unknown row status is loud CRASHED",
              status_line(rec2({"checks": bad_row}), 8, later).startswith("MEMORY CHECKS CRASHED"))
        crow = [{"agent": "claude", "check": "x", "status": "crashed", "findings": 0}]
        check("status: a crashed row with rc 0 is still loud CRASHED",
              status_line(rec2({"checks": crow}), 8, later).startswith("MEMORY CHECKS CRASHED"))
        check("status: a crashed row with rc 3 is still loud CRASHED",
              status_line(rec2({"rc": 3, "checks": crow}), 8, later).startswith("MEMORY CHECKS CRASHED"))
        check("status: year 0001 timestamp is UNREADABLE, not a traceback",
              status_line(rec2({"timestamp": "0001-01-01T00:00:00+00:00"}), 8, later)
              .startswith("MEMORY CHECKS STATUS UNREADABLE"))
        inf = os.path.join(d, "inf.json")
        with open(inf, "w") as fh:
            fh.write('{"version": 1, "timestamp": "%s", "rc": 3, "report": "", "checks": ['
                     '{"agent": "claude", "check": "x", "status": "findings", "findings": Infinity}]}'
                     % t0.isoformat())
        check("status: findings Infinity is UNREADABLE, not a traceback",
              status_line(inf, 8, later).startswith("MEMORY CHECKS STATUS UNREADABLE"))
        check("status: a timestamp more than a day in the future is loud",
              status_line(rec2({}), 8, t0 - timedelta(days=3)).startswith(
                  "MEMORY CHECKS STATUS UNREADABLE: timestamp in the future"))
        check("status: a naive timestamp is UNREADABLE",
              status_line(rec2({"timestamp": "2026-01-10T12:00:00"}), 8, later)
              .startswith("MEMORY CHECKS STATUS UNREADABLE"))


    print("all ok" if not fails else "%d FAILED" % len(fails))
    return 0 if not fails else 1


class _Buf(object):
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    st = sub.add_parser("status", help="one line from the last run's record; silent when clean and warning-free")
    st.add_argument("--max-age-days", type=float, default=DEFAULT_MAX_AGE_DAYS)
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if a.cmd == "status":
        try:
            path = notes_config.load()["paths"]["last_check"]
        except notes_config.ConfigError as exc:
            print("MEMORY CHECKS STATUS UNREADABLE: bad config (%s)" % exc)
            return 0
        try:
            line = status_line(path, a.max_age_days)
        except Exception as exc:  # noqa: BLE001 -- status must never traceback
            line = "MEMORY CHECKS STATUS UNREADABLE: %s (%s)" % (path, type(exc).__name__)
        if line:
            print(line)
        return 0
    return run_all()


if __name__ == "__main__":
    sys.exit(main())
