"""Run: python3 test_find_session.py  (self-sandboxing: makes its own temp HOME and config)"""
import json
import os
import pwd
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.realpath(os.path.join(HERE, "..", "..", "bin"))
sys.path.insert(0, HERE)
sys.path.insert(0, BIN)
import find_session as fs  # noqa: E402

# The account's real home, from the passwd db, not $HOME (which may already be a sandbox).
# Captured at import, before any test changes HOME; falls back to ~ for a uid with no entry.
_INITIAL_HOME = os.path.expanduser("~")
try:
    REAL_HOME = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
except KeyError:
    REAL_HOME = os.path.realpath(_INITIAL_HOME)


def under(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root + os.sep)


class T(unittest.TestCase):
    def setUp(self):
        self.old_env = {k: os.environ.get(k)
                        for k in ("HOME", "SESSION_NOTES_CONFIG", "SESSION_NOTES_AGENT")}
        os.environ.pop("SESSION_NOTES_AGENT", None)
        self.old_path = list(sys.path)
        self.old_attrs = (fs.session_lineage, fs._LINEAGE_ERROR,
                          fs.session_lineage.registry_path if fs.session_lineage else None)
        self.home = tempfile.mkdtemp(prefix="fs-test-home-")
        self.addCleanup(shutil.rmtree, self.home, True)
        # A sandbox that landed under the real HOME is refused before any write.
        self.assertFalse(under(self.home, REAL_HOME), "sandbox HOME is under the real HOME")
        os.environ["HOME"] = self.home
        self.conf = os.path.join(self.home, "config.toml")
        open(self.conf, "w").close()
        os.environ["SESSION_NOTES_CONFIG"] = self.conf

    def tearDown(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        sys.path[:] = self.old_path
        fs.session_lineage, fs._LINEAGE_ERROR, resolver = self.old_attrs
        if fs.session_lineage is not None:
            fs.session_lineage.registry_path = resolver

    def test_fixture_registry_maps_live_pane(self):
        reg = os.path.join(self.home, "session_panes.json")
        with open(reg, "w") as fh:
            json.dump({"%1": {"session_id": "abc", "claude_pid": "42", "cwd": "/x"},
                       "%2": {"session_id": "old", "claude_pid": "99", "cwd": "/y"}}, fh)
        panes = [
            {"pane_id": "%1", "pane_pid": "42", "tmux_session": "sess", "is_claude": True},
            {"pane_id": "%2", "pane_pid": "7", "tmux_session": "other", "is_claude": True},
        ]
        mapping, unmapped = fs.live_sessions(reg, panes)
        self.assertEqual(mapping, {"abc": ("sess", "/x")})
        self.assertNotIn("old", mapping)   # pid mismatch: stale registration ignored
        self.assertEqual(unmapped, 1)

    def test_resolver_success_path(self):
        session_lineage = fs.session_lineage
        path = fs.paths()[1]
        self.assertTrue(under(path, self.home), path)
        self.assertFalse(under(path, REAL_HOME), path)
        self.assertTrue(path.endswith("session_panes.json"), path)
        self.assertEqual(path, session_lineage.registry_path())

    def test_paths_follows_the_passed_cfg(self):
        import notes_config
        other = os.path.join(self.home, "other-state")
        conf2 = os.path.join(self.home, "other.toml")
        with open(conf2, "w") as fh:
            fh.write('[paths]\nstate_dir = "%s"\n' % other)
        cfg = notes_config.load(path=conf2)
        env_path = fs.paths()[1]
        passed = fs.paths(cfg)[1]
        self.assertEqual(passed, os.path.join(other, "session_panes.json"))
        self.assertNotEqual(passed, env_path)

    def test_unresolvable_resolver_fails_loudly(self):
        def boom(cfg=None):
            raise RuntimeError("no resolver")
        fs.session_lineage.registry_path = boom
        with self.assertRaises(SystemExit) as cm:
            fs.paths()
        self.assertEqual(cm.exception.code, 2)

    def test_failed_import_fails_loudly(self):
        fs.session_lineage = None
        fs._LINEAGE_ERROR = ImportError("no session_lineage")
        with self.assertRaises(SystemExit) as cm:
            fs.paths()
        self.assertEqual(cm.exception.code, 2)

    def test_real_import_guard_records_the_error(self):
        # Drives the module-level try/except itself, not hand-set globals.
        import importlib
        real = sys.modules.get("session_lineage") or __import__("session_lineage")
        sys.modules["session_lineage"] = None   # makes `import session_lineage` raise ImportError
        try:
            importlib.reload(fs)
            self.assertIsInstance(fs._LINEAGE_ERROR, ImportError)
            self.assertIsNone(fs.session_lineage)
            with self.assertRaises(SystemExit) as cm:
                fs.paths()
            self.assertEqual(cm.exception.code, 2)
        finally:
            sys.modules["session_lineage"] = real
            importlib.reload(fs)


if __name__ == "__main__":
    unittest.main()
