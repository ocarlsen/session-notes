.PHONY: test leak check hooks drift selftest-live selftest-watch dance-watch dance-stage stage-guard

# Everything CI runs, plus the private-term leak scan.
check: test leak stage-guard

# test_git_env.py runs tests/run_selftests.sh (with GIT_DIR set, as a git hook does) and prints
# its output, so the suite runs once.
test:
	python3 tests/test_git_env.py
	python3 tools/upstream_drift.py map

leak:
	python3 tests/leak_scan.py

# The dance stage's on-screen function text against the REAL screen-guard needles (needs the real HOME and the leak-terms
# file; prints a skip line without it). Read-only.
stage-guard:
	python3 tests/test_stage_guard.py

# Upstream changes not yet ported or marked local-only (maintainers with an upstream config).
# The file-mapping half of this (`map`) needs no upstream and already runs in `test`.
drift:
	python3 tools/upstream_drift.py check

# Point git at the repo's hooks (pre-commit leak scan + commit-msg scan).
hooks:
	git config core.hooksPath .githooks

# Real Claude Code and Codex CLI sessions in a sandbox (costs API credits, needs Keychain keys; not
# part of check). See tests/live/selftest_live.py and docs/tools.md.
selftest-live:
	python3 tests/live/selftest_live.py

# The same live run built to be watched and filmed: `tmux -L sn-watch attach` while it runs.
# Pass options through ARGS, e.g. make selftest-watch ARGS="--pace 2 --step".
selftest-watch:
	python3 tests/live/selftest_live.py --watch $(ARGS)

# The story film: a Claude and a Codex session work together (docs/tools.md, Dance scenario).
dance-watch:
	python3 tests/live/selftest_live.py --watch --scenario dance $(ARGS)

# The same sandbox and install, with a person typing the prompts for the film (docs/tools.md, Dance stage).
dance-stage:
	python3 tests/live/selftest_live.py --watch --scenario dance --stage $(ARGS)
