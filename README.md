# Orca Web

Offline, zero-dependency Web ADE replicating [stablyai/orca](https://github.com/stablyai/orca), built for air-gapped Citrix Linux and macOS environments.

- **Native Chat Web UI (zero prompt wrapping)**:
  - **Claude Code (`2.1.x`)**: speaks Claude Code's native bidirectional `--input-format stream-json --output-format stream-json` protocol with streaming Markdown, native image attachments (clipboard paste, drag-and-drop, file picker, lightbox), collapsible thinking & `Worked for Xs` summaries, expandable tool cards (`Read`, `Edit`, `Bash`), interactive approval cards (`Allow` / `Allow for session` / `Deny`), permission modes (`Full Access` default, `Read Only`), mid-turn **Steer**, confirmed **Rewind** (`--resume-session-at` / clean restart), turn-end **Fork** (`--fork-session`), and dynamic model & `--effort` switching.
  - **Codex CLI (`0.172.x`)**: speaks native `codex app-server` JSON-RPC 2.0 (with automatic fallback to `codex exec --json`) with streaming output, native `localImage` / `--image` attachments, tool/command cards, interactive approvals, mid-turn **Steer** (`turn/steer`), confirmed **Rewind** (`thread/revert`), turn-end **Fork** (`thread/fork` with `lastTurnId`), and dynamic `model/list` + `effort` switching.
  - **Companion Shell Terminals**: open standalone `Shell` (`bash`/`zsh`) or `+ Custom` command terminals backed by `tmux` (when installed) or direct PTY alongside Chat and Code Viewer tabs.
- **100% Dynamic Models, Reasoning Effort & Slash Commands**: Queries models, supported reasoning effort levels, and live `/` slash commands / Codex `$` skills directly from your installed `claude` and `codex` CLIs (plus `~/.claude/settings.json`, `~/.codex/config.toml`, and gateway env vars) — zero hardcoded presets, plus custom model ID input for internal LLM gateways.
- **Offline KaTeX Math & Mermaid Diagrams**: Renders inline/display LaTeX (`$...$`, `$$...$$`, `\(...\)`, `\[...\]`) without mangling currency like `$4/$20`, and renders ```` ```mermaid ```` diagrams offline with Dark/Light theme switching and Source/Diagram toggle.
- **Readable Session Identity, Turn Folding, Quick Anchors & Unread Alerts**: Auto-titles sessions from their first prompt, supports inline double-click / `✎` rename, auto-collapses each completed turn's intermediate steps into a one-line summary toggle, provides a left turn anchor rail with hover outline & one-click jump, surfaces finished background Chat sessions as top-left / sidebar unread `Done` jump alerts (clearing on view), and imports existing local `~/.claude/projects/` and `~/.codex/sessions/` conversations.
- **Worktree File Explorer, Code Viewer & Git Diffs**: Browse repo files (`Files` tab), open files side-by-side with Chat in `Split 2` / `Grid 4`, view offline syntax-highlighted code with line numbers, click local Markdown file links directly into Code Viewer & `Files`, select lines to send `@file:L10-L24` to Chat, edit/save (with read-only guard on files >512 KB), and inspect/stage unified git diffs.
- **Zero external runtime dependencies**: Pure Python 3.8+ standard library backend (`orca_web/chat/` modular package, `file_service.py`, `git_service.py`, `pty_manager.py`, `websocket.py`, `store.py`, `server.py`) + vendored offline `xterm.js`, `KaTeX`, and `Mermaid`. No Node.js, no Docker, no `sudo`, no CDN, no `backdrop-filter`.
- **Shared-host Citrix security**: Binds `127.0.0.1` by default, enforces constant-time token auth (`HttpOnly; SameSite=Strict`), blocks cross-port `Origin` CSWSH/CSRF and non-JSON `POST`/`PUT`/`PATCH`, creates SQLite DB with `0700`/`0600` permissions, and redacts gateway tokens and proxy URL credentials.

## Quickstart (Offline Citrix Linux & macOS)

Copy the `orca-web` folder onto your Citrix Linux machine (for example `tar -czf orca-web.tar.gz orca-web`). Only `python3` (3.8+) and `git` are required.

```bash
cd orca-web
python3 orca_web.py --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765` in your browser and unlock with the printed token.

### Recommended Citrix Shared-Host Setup

Pass the auth token via environment variable or a `0600` file instead of `--token` (which is visible in `/proc/<pid>/cmdline`):

```bash
export ORCA_WEB_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
python3 orca_web.py --host 127.0.0.1 --port 18765
```

Or:

```bash
python3 orca_web.py --host 127.0.0.1 --port 18765 --token-file ~/.orca-web/token
```

### Internal LLM Gateway Environment

Configure Claude Code and Codex in `~/.bashrc` / `~/.zshrc` before starting `orca_web.py`. Child Chat and Shell sessions inherit them directly with zero API proxying or prompt wrapping:

```bash
export ANTHROPIC_BASE_URL="http://<internal-gateway>/anthropic"
export ANTHROPIC_AUTH_TOKEN="<internal-token>"
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

export OPENAI_BASE_URL="http://<internal-gateway>/v1"
export OPENAI_API_KEY="<internal-key>"
```

Open **Env** in the bottom-left sidebar to verify inherited URLs and confirm tokens/proxy credentials are redacted.

## Cross-Session Handoffs (`orca-ctl`)

Chat sessions have `orca-ctl` pre-configured on `PATH` whenever the global **orca-ctl** switch in the bottom-left sidebar is on (enabled by default). Agents read [`skills/orca-ctl/SKILL.md`](skills/orca-ctl/SKILL.md) on demand for cross-session handoffs, and you can also invoke `/ctl <instruction>` directly from the chat input.

```bash
# Hand off a parallel fix in a new worktree of the current repo to Codex
orca-ctl dispatch --new-worktree fix-auth --agent codex --prompt "Fix token refresh race condition and add regression tests"

# Check recent conversation turns of another session (or parent via $ORCA_WEB_PARENT_SESSION_ID)
orca-ctl status <session_id> --tail 16
```

## CLI Options

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--host` | `127.0.0.1` | Bind address |
| `--port` | `8765` | Listen port (`0` for ephemeral) |
| `--token` | auto-generated | Explicit auth token (prefer `ORCA_WEB_TOKEN` or `--token-file` on shared hosts) |
| `--token-file` | none | Read auth token from a file |
| `--no-auth` | false | Disable token auth (isolated single-user VMs only) |
| `--db` | `~/.orca-web/orca.db` | SQLite database path (`0600`, auto-migrates cleanly) |
| `--no-tmux` | false | Force direct PTY mode for shell tabs even when `tmux` is installed |

## Tests

```bash
python3 -m unittest discover -s tests -v
```
