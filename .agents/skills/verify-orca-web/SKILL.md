---
name: verify-orca-web
description: >-
  End-to-end verification skill for Orca Web (Python 3 stdlib backend and
  offline xterm.js 3-pane Web IDE). Use when verifying changes to orca-web
  against the live running server and browser.
---

# Verify Orca Web

## Launch

Prepare a disposable git repo and start Orca Web against an isolated SQLite DB:

```bash
rm -rf /tmp/orca-verify-repo /tmp/.orca-worktrees /tmp/orca-verify.db*
mkdir -p /tmp/orca-verify-repo && cd /tmp/orca-verify-repo
git init -b main && git config user.name "Tester" && git config user.email "t@corp.local"
printf 'def hello():\n    return "hi"\n' > app.py
git add . && git commit -m "initial commit"

cd /Users/yanfu/.gemini/antigravity/scratch/orca-web
ANTHROPIC_BASE_URL="http://llm.corp.local/anthropic" \
ANTHROPIC_AUTH_TOKEN="secret-value" \
HTTP_PROXY="http://user:pass@proxy.corp.local:8080" \
python3 orca_web.py --host 127.0.0.1 --port 18765 --token verify-token --db /tmp/orca-verify.db
```

Readiness signal: stdout prints `Orca Web v0.1.0 listening on http://127.0.0.1:18765` and `GET /api/auth/status` returns `200`.

## Doctor

```bash
curl -s http://127.0.0.1:18765/api/auth/status
curl -s -H "X-Orca-Token: verify-token" http://127.0.0.1:18765/api/health
```

Confirm `auth_required: true`, `ok: true`, `ANTHROPIC_AUTH_TOKEN` is `"***set***"`, and `HTTP_PROXY` is `"http://***@proxy.corp.local:8080"`.

## Drive

1. Run backend test suite: `python3 -m unittest discover -s tests -v`.
2. Open `http://127.0.0.1:18765` at `1280x800` via the `browser` subagent:
   - Unlock Auth Gate with `verify-token` (`data-testid="auth-token-input"`, `data-testid="auth-submit-btn"`).
   - Add `/tmp/orca-verify-repo`, create worktree `feat/verify`, launch two `Shell` sessions, switch to `Split 2`.
   - Use Direct Input (`Paste into CLI input (no Enter)` unchecked) to run `echo ORCA_OK && echo 'def bye(): return "bye"' >> app.py`; confirm `ORCA_OK` prints without manual Enter.
   - Open `Changes & Diff` -> `app.py` -> click added line -> save inline note -> switch to `Review Notes` -> keep `Auto-submit` unchecked -> click `Send Feedback to Agent`; confirm multiline text pastes into zsh without executing line 1.
   - Stage & commit; confirm toast appears at top-center (not over `Commit`) and commit appears in `Commits`.
   - Open `Gateway Env` modal and verify secret/proxy credential redaction.

## Evidence

- Backend test output (`Ran 27 tests ... OK`).
- Browser screenshot at `1280x800` proving single-row toolbar, dark scrollbars, Split 2 live xterm.js output, zero console errors, and zero external requests.

## Cleanup

Stop only the spawned `orca_web.py` task/PID and remove `/tmp/orca-verify-repo`, `/tmp/.orca-worktrees`, and `/tmp/orca-verify.db*`. Keep proof screenshots in the Brain artifact directory.
