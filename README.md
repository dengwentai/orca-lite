# Orca Web (v0.2.0)

Offline, zero-dependency Web ADE replicating [stablyai/orca](https://github.com/stablyai/orca), built for air-gapped Citrix Linux and macOS environments.

- **Native Chat Web UI (zero prompt wrapping)**:
  - **Claude Code (`2.1.x`)**: speaks Claude Code's native bidirectional `--input-format stream-json --output-format stream-json` protocol with streaming Markdown, collapsible thinking & `Worked for Xs` summaries, expandable tool cards (`Read`, `Edit`, `Bash`), interactive approval cards (`Allow` / `Allow for session` / `Deny`), permission modes (`Ask`, `Accept Edits`, `Plan`, `Full Access`), and `--resume`.
  - **Codex CLI (`0.172.x`)**: speaks native `codex app-server` JSON-RPC 2.0 (with automatic fallback to `codex exec --json` on older CLIs) with streaming output, tool/command cards, interactive approvals, and `thread/resume`.
  - **1-click Chat <-> Terminal handoff**: click **Terminal** on any Chat session to resume the exact same conversation in a raw PTY/`tmux` CLI (`claude --resume` / `codex resume`), or open standalone `Shell` / `Raw CLI` / `OpenCode` terminal tabs.
- **Readable Session Identity & CLI History Import**: Auto-titles every session from its first prompt, supports inline double-click / `✎` rename, displays model and relative activity timestamps in the sidebar, and imports existing local `~/.claude/projects/` and `~/.codex/sessions/` conversations.
- **Worktree File Explorer & Workspace Code Viewer**: Browse repo files (`Files` tab with instant search), open files side-by-side with Chat in `Split 2` / `Grid 4`, view offline syntax-highlighted code with line numbers, select lines to send `@file:L10-L24` to Chat, and inline edit/save (with read-only protection on files truncated at 512 KB).
- **Orca Parallel Worktrees, Diff AI Notes & Dark/Light Themes**: Isolate parallel agents in Git worktrees, annotate unified diff lines and send review feedback straight into Chat or Terminal, and switch Dark/Light monochrome themes live (synced with `xterm.js`).
- **Zero external runtime dependencies**: Pure Python 3.8+ standard library backend + vendored offline `@xterm/xterm@5.5.0` and `@xterm/addon-fit@0.10.0`. No Node.js, no Docker, no `sudo`, no CDN, no `backdrop-filter`.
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

Configure Claude Code and Codex in `~/.bashrc` / `~/.zshrc` before starting `orca_web.py`. Child Chat and PTY sessions inherit them directly with zero API proxying or prompt wrapping:

```bash
export ANTHROPIC_BASE_URL="http://<internal-gateway>/anthropic"
export ANTHROPIC_AUTH_TOKEN="<internal-token>"
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

export OPENAI_BASE_URL="http://<internal-gateway>/v1"
export OPENAI_API_KEY="<internal-key>"
```

Open **Env** in the bottom-left sidebar to verify inherited URLs and confirm tokens/proxy credentials are redacted.

## CLI Options

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--host` | `127.0.0.1` | Bind address |
| `--port` | `8765` | Listen port (`0` for ephemeral) |
| `--token` | auto-generated | Explicit auth token (prefer `ORCA_WEB_TOKEN` or `--token-file` on shared hosts) |
| `--token-file` | none | Read auth token from a file |
| `--no-auth` | false | Disable token auth (isolated single-user VMs only) |
| `--db` | `~/.orca-web/orca.db` | SQLite database path (`0600`, auto-migrates v0.1 -> v0.2) |
| `--no-tmux` | false | Force direct PTY mode for terminal tabs even when `tmux` is installed |

## Tests

```bash
python3 -m unittest discover -s tests -v
```
