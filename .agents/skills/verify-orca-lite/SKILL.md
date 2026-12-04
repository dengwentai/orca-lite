---
name: verify-orca-lite
description: >-
  End-to-end verification skill for Orca Lite (Python 3 stdlib backend and
  offline xterm.js 3-pane Web IDE). Use when verifying changes to orca-lite
  against the live running server and browser.
---

# Verify Orca Lite

Run all commands from the repository root (`REPO_ROOT="$(pwd)"`). Never hardcode user-specific or machine-specific absolute paths.

## Launch

Prepare a disposable git repo and start Orca Lite against an isolated SQLite DB:

```bash
REPO_ROOT="$(pwd)"
TMP_DIR="$(mktemp -d -t orca-verify-XXXXXX)"
mkdir -p "$TMP_DIR/repo" && cd "$TMP_DIR/repo"
git init -b main && git config user.name "Tester" && git config user.email "t@corp.local"
printf 'def hello():\n    return "hi"\n' > app.py
git add . && git commit -m "initial commit"

cd "$REPO_ROOT"
ANTHROPIC_BASE_URL="http://llm.corp.local/anthropic" \
ANTHROPIC_AUTH_TOKEN="secret-value" \
HTTP_PROXY="http://user:pass@proxy.corp.local:8080" \
python3 orca_lite.py --host 127.0.0.1 --port 18765 --token verify-token --db "$TMP_DIR/orca-verify.db"
```

Readiness signal: stdout prints `Orca Lite v... listening on http://127.0.0.1:18765` and `GET /api/auth/status` returns `200`.

## Doctor

```bash
curl -s http://127.0.0.1:18765/api/auth/status
curl -s -H "X-Orca-Token: verify-token" http://127.0.0.1:18765/api/health
```

Confirm `auth_required: true`, `ok: true`, `ANTHROPIC_AUTH_TOKEN` is `"***set***"`, and `HTTP_PROXY` is `"http://***@proxy.corp.local:8080"`.

## Drive

1. Run hygiene gate and unit test suite from the repository root:
   - `python3 scripts/check.py`
   - `python3 -W default -m unittest discover -s tests -v`
2. Open `http://127.0.0.1:18765` at `1280x800` in the browser:
   - Unlock Auth Gate with `verify-token` (`data-testid="auth-token-input"`, `data-testid="auth-submit-btn"`).
   - Add `"$TMP_DIR/repo"`, create worktree `feat/verify`, launch two `Shell` sessions, switch to `Split 2`.
   - Use Direct Input to run `echo ORCA_OK && echo 'def bye(): return "bye"' >> app.py`; confirm `ORCA_OK` prints without manual Enter.
   - Open `Diff` -> `app.py` -> verify the unified diff renders added lines cleanly, scrolls smoothly, and toggles stage/unstage.
   - Stage and commit; confirm toast appears at top-center (not over `Commit`) and commit appears in `Commits`.
   - Open **Env** modal and verify secret and proxy credential redaction.

## Evidence

- Hygiene gate passes with zero issues and full unit test suite passes with zero warnings.
- Browser screenshots (Dark and Light) at `1280x800` proving layout alignment, Split 2 live xterm.js output, zero console errors, and zero external requests.

## Cleanup

Stop only the spawned `orca_lite.py` process and remove `"$TMP_DIR"`.
