#!/usr/bin/env python3
"""models_check -- are the model ids in config [models] still in the vendors' model lists?

Reads the [models] table (defaults plus your overrides, via notes_config) and checks each
EXACT id against the vendor's model list: Anthropic's for Claude Code ids that start with
`claude-`, OpenAI's for every Codex id. A trailing bracketed suffix on a Claude id
(`claude-opus-4-6[1m]`, the long-context marker) is stripped for the lookup; the report still
names the id as configured. An Anthropic id also counts as present when the list has it only in
dated form (`claude-opus-4-5` for a listed `claude-opus-4-5-20251101`: the id plus `-` and an
8-digit date, nothing looser). Claude Code aliases (`fable`, `opus`, `sonnet`,
anything on the claude side without a `claude-` prefix) are skipped: Claude Code resolves
those itself.

    python3 models_check.py              # exit 0 clean, 3 findings
    python3 models_check.py --selftest

Keys come only from the environment (ANTHROPIC_API_KEY, OPENAI_API_KEY); no key file is
ever read and a key is never printed. Listing models is free and is the only API call made.

Output lines:
    MISSING <agent>.<role>[, ...]: <id> is not in <Vendor>'s model list   (a finding)
    FYI <agent>.<role>[, ...]: <id> has a newer sibling <id2>             (not a finding)
    <vendor>: skipped, no key                                             (a note)
    <vendor>: could not check (<ExceptionType | HTTP nnn>)                (a note)
    <vendor>: key rejected (HTTP 401 | HTTP 403)                          (a warning)
    claude: aliases not checked: fable, opus                              (a note)

A vendor that cannot be reached is a note, not a finding, the way nightly_check treats
environment_render's "could not check": the report shows it, the exit code stays 0, and
the nightly record stays clean. The one exception is a rejected key (HTTP 401 or 403): that
fails the same way every night, so it is also returned as a warning, which the nightly record
carries and the status line shows. Key headers are never re-sent on a redirect: any 3xx is
"could not check (HTTP 3xx)". The exception's message is never printed (it can echo input).

Family rule for FYI (conservative; when unsure it says nothing). Split an id on "-"; drop one
trailing 8-digit date token, or a trailing YYYY-MM-DD triple; every token that is all digits (dots allowed, so `6.2`) is a
version slot, replaced by "#". Two ids are in the same family when these templates are equal
(`claude-opus-4-5` -> `claude-opus-#-#`, `gpt-6.2-astra` -> `gpt-#-astra`). A sibling is newer
when its version tuple is strictly higher. Ids with `4o`-style tokens (so
`gpt-4o-2024-08-06` and its dashed-date siblings), or different shapes, never match, so they
never produce an FYI.

Exit codes: 0 clean, 3 findings, 1 crash.
"""
import argparse
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.request

BIN = os.path.dirname(os.path.realpath(__file__))
if BIN not in sys.path:
    sys.path.insert(0, BIN)

EXIT_FINDINGS = 3
TIMEOUT = 10
MAX_PAGES = 20
ANTHROPIC_URL = "https://api.anthropic.com/v1/models"
OPENAI_URL = "https://api.openai.com/v1/models"
VENDORS = {
    "anthropic": {"label": "Anthropic", "key_env": "ANTHROPIC_API_KEY"},
    "openai": {"label": "OpenAI", "key_env": "OPENAI_API_KEY"},
}
_NUM = re.compile(r"^\d+(\.\d+)*$")
_DATE = re.compile(r"^\d{8}$")
_SUFFIX = re.compile(r"\[[^\]]*\]$")


def strip_suffix(mid):
    """`claude-opus-4-6[1m]` -> `claude-opus-4-6` (the lookup id)."""
    return _SUFFIX.sub("", mid)


def split_ids(models):
    """(vendor_ids, aliases): vendor_ids = {vendor: {id: [agent.role, ...]}};
    aliases = {agent: [alias, ...]} (claude-side ids without the `claude-` prefix)."""
    vendor_ids = {"anthropic": {}, "openai": {}}
    aliases = {}
    for agent in sorted(models):
        for role in sorted(models[agent]):
            mid = models[agent][role]["model"]
            if agent == "claude":
                if not mid.startswith("claude-"):
                    aliases.setdefault(agent, [])
                    if mid not in aliases[agent]:
                        aliases[agent].append(mid)
                    continue
                vendor = "anthropic"
            elif agent == "codex":
                vendor = "openai"
            else:
                continue
            vendor_ids[vendor].setdefault(mid, []).append("%s.%s" % (agent, role))
    return vendor_ids, aliases


def family(mid):
    """(template, version tuple) for the conservative family rule, or None."""
    toks = mid.split("-")
    if len(toks) > 1 and _DATE.match(toks[-1]):
        toks = toks[:-1]
    elif (len(toks) > 3 and re.match(r"^\d{4}$", toks[-3]) and re.match(r"^\d{2}$", toks[-2])
          and re.match(r"^\d{2}$", toks[-1])):
        toks = toks[:-3]
    tmpl, ver = [], []
    for t in toks:
        if _NUM.match(t):
            tmpl.append("#")
            ver.append(tuple(int(x) for x in t.split(".")))
        else:
            tmpl.append(t)
    if not ver:
        return None
    return "-".join(tmpl), tuple(ver)


def newer_sibling(mid, listed):
    """The highest-version id in `listed` in mid's family and strictly newer, else None."""
    fam = family(mid)
    if fam is None:
        return None
    best = None
    for other in listed:
        f = family(other)
        if f and f[0] == fam[0] and f[1] > fam[1] and (best is None or f[1] > best[0]):
            best = (f[1], other)
    return best[1] if best else None


class CouldNotCheck(Exception):
    """Carries only a short label, never the underlying message."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so a key header is never re-sent to another host: the 3xx
    surfaces as an HTTPError, which _get_json turns into "could not check (HTTP 3xx)"."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def default_opener(req, timeout=None):
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


def _get_json(opener, url, headers, timeout):
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener(req, timeout=timeout) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise CouldNotCheck("HTTP %d" % exc.code)
    except (socket.timeout, TimeoutError):   # the same class on 3.10+, a different name on 3.9
        raise CouldNotCheck("timeout")
    except Exception as exc:  # noqa: BLE001 -- label by type only; the message can echo input
        raise CouldNotCheck(type(exc).__name__)
    if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
        raise CouldNotCheck("bad response")
    return doc


def _ids(doc):
    return {m["id"] for m in doc["data"] if isinstance(m, dict) and isinstance(m.get("id"), str)}


def list_anthropic(key, opener, timeout=TIMEOUT):
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    found, after = set(), None
    for _ in range(MAX_PAGES):
        url = ANTHROPIC_URL + "?limit=1000" + ("&after_id=" + after if after else "")
        doc = _get_json(opener, url, headers, timeout)
        found |= _ids(doc)
        last = doc.get("last_id")
        if not doc.get("has_more"):
            return found
        if not isinstance(last, str) or not last or last == after:
            raise CouldNotCheck("bad pagination")
        after = last
    raise CouldNotCheck("too many pages")


def list_openai(key, opener, timeout=TIMEOUT):
    return _ids(_get_json(opener, OPENAI_URL, {"Authorization": "Bearer " + key}, timeout))


LISTERS = {"anthropic": list_anthropic, "openai": list_openai}


_DATED = re.compile(r"-\d{8}$")


def _dated_listed(mid, listed):
    """True when the list has `mid` followed by `-` and an 8-digit date (Anthropic accepts the
    undated id; its list may carry only the dated one). Exact prefix + date only."""
    return any(x.startswith(mid + "-") and _DATED.fullmatch(x[len(mid):]) for x in listed)


def run_check(models, env, opener=None, timeout=TIMEOUT):
    """-> {"findings": [...], "fyi": [...], "notes": [...], "queried": [vendor, ...]}."""
    opener = opener or default_opener
    vendor_ids, aliases = split_ids(models)
    out = {"findings": [], "fyi": [], "notes": [], "warnings": [], "queried": []}
    for agent in sorted(aliases):
        out["notes"].append("%s: aliases not checked: %s" % (agent, ", ".join(sorted(aliases[agent]))))
    for vendor in ("anthropic", "openai"):
        ids = vendor_ids[vendor]
        if not ids:
            continue
        label = VENDORS[vendor]["label"]
        key = (env.get(VENDORS[vendor]["key_env"]) or "").strip()
        if not key:
            out["notes"].append("%s: skipped, no key" % vendor)
            continue
        out["queried"].append(vendor)
        try:
            listed = LISTERS[vendor](key, opener, timeout)
        except CouldNotCheck as exc:
            out["notes"].append("%s: could not check (%s)" % (vendor, exc))
            if str(exc) in ("HTTP 401", "HTTP 403"):
                out["warnings"].append("%s: key rejected (%s)" % (vendor, exc))
            continue
        for mid in sorted(ids):
            who = ", ".join(ids[mid])
            lookup = strip_suffix(mid) if vendor == "anthropic" else mid
            if lookup not in listed and not (vendor == "anthropic" and _dated_listed(lookup, listed)):
                out["findings"].append("MISSING %s: %s is not in %s's model list" % (who, mid, label))
            sib = newer_sibling(lookup, listed)
            if sib:
                out["fyi"].append("FYI %s: %s has a newer sibling %s" % (who, mid, sib))
    return out


def render(res):
    return "\n".join(res["findings"] + res.get("warnings", []) + res["fyi"] + res["notes"])


def models_from_config(env=None):
    import notes_config
    return notes_config.load(env=dict(os.environ if env is None else env))["models"]


# ---------------------------------------------------------------- selftest
class _Resp(object):
    def __init__(self, doc):
        self.body = json.dumps(doc).encode("utf-8")

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake(pages):
    """An opener serving `pages` ({url-prefix: [doc, ...]}) in order; records requests."""
    calls = []

    def opener(req, timeout=None):
        calls.append((req.full_url, dict(req.header_items()), timeout))
        for prefix, docs in pages.items():
            if req.full_url.startswith(prefix):
                d = docs.pop(0)
                if isinstance(d, BaseException):
                    raise d
                return _Resp(d)
        raise AssertionError("unexpected url " + req.full_url)
    opener.calls = calls
    return opener


def selftest():
    fails = []

    def check(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    def mt(**roles):
        return {a: {r: {"model": m, "effort": "medium"} for r, m in rs.items()}
                for a, rs in roles.items()}

    def data(*ids, **extra):
        d = {"data": [{"id": i} for i in ids]}
        d.update(extra)
        return d

    keys = {"ANTHROPIC_API_KEY": "sk-ant-TESTKEY", "OPENAI_API_KEY": "sk-TESTKEY"}
    A, O = ANTHROPIC_URL, OPENAI_URL

    # family rule
    check("family: version slots templated, date dropped",
          family("claude-opus-4-5-20251101") == ("claude-opus-#-#", ((4,), (5,)))
          and family("gpt-6.2-astra") == ("gpt-#-astra", ((6, 2),)) and family("opus") is None)
    check("newer sibling: higher version in the same family only",
          newer_sibling("claude-opus-4-1", {"claude-opus-4-5", "claude-sonnet-9-9", "claude-opus-4-1"})
          == "claude-opus-4-5"
          and newer_sibling("gpt-6.2-astra", {"gpt-6.3-astra", "gpt-6.3-sol"}) == "gpt-6.3-astra"
          and newer_sibling("gpt-4o", {"gpt-5o"}) is None
          and newer_sibling("claude-opus-4-5", {"claude-opus-4-5-20251101"}) is None
          and newer_sibling("gpt-6.2-astra", {"gpt-6.2-astra"}) is None)

    # N1: bracketed suffix
    op = _fake({A: [data("claude-opus-4-6")]})
    r = run_check(mt(claude={"session": "claude-opus-4-6[1m]"}), keys, op)
    check("a [1m] suffix is stripped for the lookup: clean", not r["findings"] and render(r) == "")
    op = _fake({A: [data("claude-opus-4-5")]})
    r = run_check(mt(claude={"session": "claude-opus-4-6[1m]"}), keys, op)
    check("a missing suffixed id is reported under the configured id",
          r["findings"] == ["MISSING claude.session: claude-opus-4-6[1m] is not in Anthropic's model list"])
    op = _fake({O: [data("gpt-6.2-astra")]})
    r = run_check(mt(codex={"session": "gpt-6.2-astra[x]"}), keys, op)
    check("a bracketed suffix on a Codex id is not stripped: reported missing",
          r["findings"] == ["MISSING codex.session: gpt-6.2-astra[x] is not in OpenAI's model list"])

    # N1 (#204): an undated Anthropic id is present when the list carries only its dated form
    op = _fake({A: [data("claude-opus-4-5-20251101")]})
    r = run_check(mt(claude={"session": "claude-opus-4-5"}), keys, op)
    check("undated anthropic id present via the dated listing: clean", not r["findings"])
    op = _fake({A: [data("claude-opus-4-5-20251101")]})
    r = run_check(mt(claude={"session": "claude-opus-4-5[1m]"}), keys, op)
    check("undated id with a [1m] suffix present via the dated listing: clean", not r["findings"])
    op = _fake({A: [data("claude-opus-4-5-20251101")]})
    r = run_check(mt(claude={"session": "claude-sonnet-4-5"}), keys, op)
    check("an id whose dated form is absent is still MISSING",
          r["findings"] == ["MISSING claude.session: claude-sonnet-4-5 is not in Anthropic's model list"])
    op = _fake({A: [data("claude-opus-4-5-20251101")]})
    r = run_check(mt(claude={"session": "claude-opus-4"}), keys, op)
    check("a prefix collision (claude-opus-4 vs claude-opus-4-5-20251101) is still MISSING",
          r["findings"] == ["MISSING claude.session: claude-opus-4 is not in Anthropic's model list"])
    op = _fake({O: [data("gpt-6.2-astra-20251101")]})
    r = run_check(mt(codex={"session": "gpt-6.2-astra"}), keys, op)
    check("the dated-form rule is Anthropic only: an OpenAI id stays exact",
          r["findings"] == ["MISSING codex.session: gpt-6.2-astra is not in OpenAI's model list"])

    # N2: dashed dates
    check("dashed-date snapshots never give an FYI; a trailing date triple is dropped",
          newer_sibling("gpt-4o-2024-08-06", {"gpt-4o-2024-11-20"}) is None
          and family("claude-opus-4-5-2025-01-01") == ("claude-opus-#-#", ((4,), (5,))))

    # aliases skipped
    m = mt(claude={"session": "opus", "builder": "sonnet"}, codex={"session": "gpt-6.2-astra"})
    op = _fake({O: [data("gpt-6.2-astra")]})
    r = run_check(m, {"OPENAI_API_KEY": "k"}, op)
    check("claude aliases are skipped with a one-line note, no Anthropic call, no key needed",
          r["notes"] == ["claude: aliases not checked: opus, sonnet"] and r["queried"] == ["openai"]
          and not r["findings"] and len(op.calls) == 1)

    # exact id present
    op = _fake({A: [data("claude-opus-4-5")], O: [data("gpt-6.2-astra")]})
    r = run_check(mt(claude={"session": "claude-opus-4-5"}, codex={"session": "gpt-6.2-astra"}),
                  keys, op)
    check("exact ids present: clean, no output", render(r) == "" and r["queried"] == ["anthropic", "openai"])
    h = op.calls[0][1]
    check("Anthropic request: key and version headers, short timeout",
          h.get("X-api-key") == "sk-ant-TESTKEY" and h.get("Anthropic-version") == "2023-06-01"
          and op.calls[0][2] == TIMEOUT)
    check("OpenAI request: bearer header", op.calls[1][1].get("Authorization") == "Bearer sk-TESTKEY")
    check("the key never appears in the report", "TESTKEY" not in render(r))

    # missing
    op = _fake({A: [data("claude-opus-4-5")]})
    r = run_check(mt(claude={"builder": "claude-sonnet-4", "reviewer_docs": "claude-sonnet-4"}),
                  keys, op)
    check("missing exact id: one MISSING finding naming every role using it",
          r["findings"] == ["MISSING claude.builder, claude.reviewer_docs: claude-sonnet-4 is not in "
                            "Anthropic's model list"])

    # newer sibling FYI
    op = _fake({O: [data("gpt-6.2-astra", "gpt-6.3-astra")]})
    r = run_check(mt(codex={"session": "gpt-6.2-astra"}), keys, op)
    check("newer family sibling: FYI, not a finding",
          r["fyi"] == ["FYI codex.session: gpt-6.2-astra has a newer sibling gpt-6.3-astra"]
          and not r["findings"])

    # no key
    op = _fake({})
    r = run_check(mt(claude={"session": "claude-opus-4-5"}, codex={"session": "gpt-6.2-astra"}), {}, op)
    check("no key: '<vendor>: skipped, no key', not a finding, no request",
          r["notes"] == ["anthropic: skipped, no key", "openai: skipped, no key"]
          and not r["findings"] and not op.calls and not r["queried"])
    r = run_check(mt(codex={"session": "gpt-6.2-astra"}), {"OPENAI_API_KEY": "  "}, op)
    check("a blank key counts as no key", r["notes"] == ["openai: skipped, no key"])

    # pagination
    op = _fake({A: [data("claude-a-1", has_more=True, last_id="claude-a-1"),
                    data("claude-opus-4-5", has_more=False, last_id="claude-opus-4-5")]})
    r = run_check(mt(claude={"session": "claude-opus-4-5"}), keys, op)
    check("pagination: after_id follows last_id; an id on page 2 is found",
          not r["findings"] and len(op.calls) == 2 and "after_id=claude-a-1" in op.calls[1][0]
          and "after_id" not in op.calls[0][0])
    op = _fake({A: [data("x", has_more=True, last_id="x"), data("y", has_more=True, last_id="x")]})
    r = run_check(mt(claude={"session": "claude-opus-4-5"}), keys, op)
    check("a stuck cursor is could-not-check, not a loop",
          r["notes"] == ["anthropic: could not check (bad pagination)"] and not r["findings"])

    # HTTP error, timeout, junk
    herr = urllib.error.HTTPError(A, 401, "secret message sk-ant-TESTKEY", {}, None)
    r = run_check(mt(claude={"session": "claude-opus-4-5"}), keys, _fake({A: [herr]}))
    check("HTTP error: status only, not a finding, message and key never printed",
          r["notes"] == ["anthropic: could not check (HTTP 401)"] and not r["findings"]
          and "secret" not in render(r) and "TESTKEY" not in render(r))
    check("a 401 is also a warning row (key rejected); a 500 is only a note",
          r["warnings"] == ["anthropic: key rejected (HTTP 401)"])
    check("the CLI output shows the key-rejected warning", "anthropic: key rejected (HTTP 401)" in render(r))
    herr5 = urllib.error.HTTPError(A, 500, "x", {}, None)
    r5 = run_check(mt(claude={"session": "claude-opus-4-5"}), keys, _fake({A: [herr5]}))
    check("HTTP 500: note only, no warning", r5["warnings"] == [] and len(r5["notes"]) == 1)
    herr3 = urllib.error.HTTPError(A, 403, "x", {}, None)
    r3 = run_check(mt(codex={"session": "gpt-6.2-astra"}), keys, _fake({O: [herr3]}))
    check("HTTP 403 warns too", r3["warnings"] == ["openai: key rejected (HTTP 403)"])
    r = run_check(mt(codex={"session": "gpt-6.2-astra"}), keys,
                  _fake({O: [socket.timeout("echoed input sk-TESTKEY")]}))
    check("timeout: exception TYPE only, not a finding",
          r["notes"] == ["openai: could not check (timeout)"] and "echoed" not in render(r))
    r = run_check(mt(codex={"session": "gpt-6.2-astra"}), keys,
                  _fake({O: [urllib.error.URLError("dns echoed")]}))
    check("URLError: type only", r["notes"] == ["openai: could not check (URLError)"])
    r = run_check(mt(codex={"session": "gpt-6.2-astra"}), keys, _fake({O: [{"nope": 1}]}))
    check("an unexpected body is could-not-check, not 'every id missing'",
          r["notes"] == ["openai: could not check (bad response)"] and not r["findings"])
    r = run_check(mt(claude={"session": "claude-opus-4-5"}, codex={"session": "gpt-6.2-astra"}), keys,
                  _fake({A: [herr], O: [data("gpt-6.2-astra")]}))
    check("one vendor down does not stop the other", r["queried"] == ["anthropic", "openai"]
          and not r["findings"] and len(r["notes"]) == 1)

    # N4: the default opener refuses redirects (local server, no external network)
    import http.server
    import threading

    class _H(http.server.BaseHTTPRequestHandler):
        seen = []

        def do_GET(self):
            _H.seen.append((self.path, self.headers.get("x-api-key")))
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/next")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"data": []}')

        def log_message(self, *a):
            pass
    saved_proxy = {k: os.environ.pop(k) for k in list(os.environ)
                   if k.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = "http://127.0.0.1:%d/start" % srv.server_address[1]
        try:
            _get_json(default_opener, url, {"x-api-key": "k"}, 5)
            msg = None
        except CouldNotCheck as exc:
            msg = str(exc)
        check("default opener: a 302 is could-not-check (HTTP 302), the target is never requested",
              msg == "HTTP 302" and [p for p, _ in _H.seen] == ["/start"])
    finally:
        srv.shutdown()
        srv.server_close()
        os.environ.update(saved_proxy)

    # real defaults: shape check only, never a network call
    import tempfile
    import notes_config
    with tempfile.TemporaryDirectory() as d:
        cfg = notes_config.load(os.path.join(d, "none.toml"))
    vi, al = split_ids(cfg["models"])
    check("config defaults: claude aliases skipped, codex ids go to OpenAI",
          not vi["anthropic"] and "gpt-6.2-astra" in vi["openai"] and "opus" in al["claude"])

    # CLI exit codes through main() with a stubbed opener
    global _OPENER
    _OPENER = _fake({O: [data("gpt-9")]})
    with tempfile.TemporaryDirectory() as d:
        conf = os.path.join(d, "c.toml")
        open(conf, "w").close()
        env = {"SESSION_NOTES_CONFIG": conf, "HOME": d, "OPENAI_API_KEY": "k"}
        buf = _Buf()
        rc = main([], env=env, out=buf)
        check("main: missing codex ids exit 3 with MISSING lines", rc == EXIT_FINDINGS
              and ": gpt-6.2-astra is not in OpenAI's model list" in buf.text)
        _OPENER = None
        buf = _Buf()
        rc = main([], env=dict(env, OPENAI_API_KEY=""), out=buf)
        check("main: no keys exit 0 and say skipped", rc == 0 and "openai: skipped, no key" in buf.text)

    print("all ok" if not fails else "%d FAILED" % len(fails))
    return 0 if not fails else 1


class _Buf(object):
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s


_OPENER = None   # tests only: main() uses it instead of urlopen when set


def main(argv=None, env=None, out=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    env = dict(os.environ if env is None else env)
    out = out or sys.stdout
    try:
        models = models_from_config(env)
    except Exception as exc:  # noqa: BLE001
        out.write("models_check: bad config (%s)\n" % type(exc).__name__)
        return 1
    res = run_check(models, env, _OPENER)
    text = render(res)
    if text:
        out.write(text + "\n")
    return EXIT_FINDINGS if res["findings"] else 0


if __name__ == "__main__":
    sys.exit(main())
