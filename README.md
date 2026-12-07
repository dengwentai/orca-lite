<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/logo-light.svg" />
    <img src="docs/logo-light.svg" alt="Orca Lite logo" width="64" height="64" />
  </picture>
</p>

<h1 align="center">Orca Lite</h1>

<p align="center">
  <strong>Offline, zero-dependency Agentic Web IDE for Claude Code and Codex.</strong>
</p>

<p align="center">
  English | <a href="README.zh-CN.md">简体中文</a>
</p>

Run structured Claude Code and Codex sessions side by side with Git worktrees, diff review, file and image browsing, and companion shell terminals. Built for air-gapped Linux, WSL, and macOS hosts using only the Python 3.8+ standard library and build-free ES modules. Inspired by [stablyai/orca](https://github.com/stablyai/orca).

| Dark theme | Light theme |
| :---: | :---: |
| ![Orca Lite Dark Theme](docs/screenshot-dark.png) | ![Orca Lite Light Theme](docs/screenshot-light.png) |

## Core capabilities

- **Native Claude Code and Codex sessions**: Connects directly to Claude Code (`stream-json`) and Codex (`codex app-server` JSON-RPC 2.0, with `codex exec` fallback) without prompt wrapping. Supports streaming Markdown, offline KaTeX and Mermaid, image attachments, interactive approvals, FIFO follow-up queueing and mid-turn steer, rewind, fork, local transcript import, and companion `tmux`/PTY shells.
- **Multi-repo Git worktree IDE**: Organizes repositories, Git worktrees, and sessions in a three-pane workspace (`Single` / `Split 2` / `Grid 4`) with Diff / Stage / Commit review, syntax-highlighted code viewing and worktree editing, `@file` chat mentions, and read-only browsing for any host path (compact directory lists and offline image preview via chat links or the `Files` bar).
- **Cross-session orchestration (`orca-ctl`)**: Chat sessions receive `orca-ctl` on `PATH` by default so agents can add repositories, dispatch parallel sessions into new or existing worktrees, inspect sibling status, and render cross-session jump cards.
- **Dynamic discovery, zero hardcoded presets**: Probes installed `claude` and `codex` CLIs, local configs, and gateway environment variables for models, reasoning effort, `/` commands, and `$` skills.
- **Offline and zero-dependency**: Pure Python 3.8+ stdlib backend (`orca_lite/`) and locally vendored frontend assets (`static/vendor/`). Requires no `node`, `npm`, `pip`, `docker`, `sudo`, or external network access.

## Quickstart

Requirements: Python 3.8+, `git`, and at least one supported tool (`claude`, `codex`, or a POSIX shell).

```bash
git clone https://github.com/dengwentai/orca-lite.git
cd orca-lite
python3 orca_lite.py --host 127.0.0.1 --port 8765
```

For air-gapped machines, copy the `orca-lite` directory directly and run `python3 orca_lite.py`. Open `http://127.0.0.1:8765` and unlock with the printed token.

### Upgrading from `orca-web`

Move the SQLite data directory before starting `orca_lite.py` to keep existing repos and sessions:

```bash
mv ~/.orca-web ~/.orca-lite
```

### Authentication and internal gateways

On multi-user hosts, prefer `ORCA_LITE_TOKEN` or a `0600` `--token-file` over passing `--token` on the command line:

```bash
export ORCA_LITE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
python3 orca_lite.py --host 127.0.0.1 --port 18765
```

Child chat and shell sessions inherit internal LLM gateway variables (`ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_BASE_URL`, `OPENAI_API_KEY`) directly with no API proxying. Open **Env** in the bottom-left sidebar to verify inherited URLs and redacted credentials.

## Cross-session orchestration (`orca-ctl`)

Chat sessions automatically get `orca-ctl` on `PATH`, load [`skills/orca-ctl/SKILL.md`](skills/orca-ctl/SKILL.md) on demand, and support `/ctl <instruction>` in the composer:

```bash
# Dispatch a parallel task in a new worktree
orca-ctl dispatch --new-worktree fix-auth --agent codex --prompt "Fix token comparison and add tests"

# Check recent turns of another session (or parent via $ORCA_LITE_PARENT_SESSION_ID)
orca-ctl status <session_id>
```

## Project layout

```text
orca-lite/
├── orca_lite.py          # CLI entrypoint
├── orca_lite/            # Pure Python 3.8+ stdlib backend (HTTP/WS, SQLite, Git, Files, PTY)
│   └── chat/             # Native Claude Code and Codex adapters, discovery, transcript import
├── static/               # Build-free offline frontend (ES modules, domain CSS, vendored libs)
├── bin/orca-ctl          # Agent cross-session CLI
├── skills/orca-ctl/      # On-demand agent skill instructions
├── scripts/check.py      # Static hygiene and module-boundary gate
└── tests/                # Standard library unittest suite
```

## CLI reference

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--host` | `127.0.0.1` | Bind address |
| `--port` | `8765` | Listen port (`0` for ephemeral port) |
| `--token` | auto-generated | Explicit auth token (prefer `ORCA_LITE_TOKEN` or `--token-file` on shared hosts) |
| `--token-file` | none | Read auth token from a file |
| `--no-auth` | false | Disable token auth (isolated single-user VMs only) |
| `--db` | `~/.orca-lite/orca.db` | SQLite database path (`0600`, auto-migrates) |
| `--no-tmux` | false | Force direct PTY mode for shell tabs even when `tmux` is installed |

## Security model

- Binds to `127.0.0.1` by default with constant-time token auth and `HttpOnly; SameSite=Strict` cookies.
- Blocks cross-port `Origin` requests (CSWSH/CSRF) and non-JSON `POST` / `PUT` / `PATCH` requests.
- Restricts file writes (`PUT`) strictly inside registered worktrees; arbitrary host path viewing (`/api/fs/*`) is strictly read-only, and raw image responses set `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'; sandbox`.
- Stores `~/.orca-lite` (`0700`) and `orca.db` (`0600`) with owner-only permissions and redacts gateway/proxy credentials in **Env**.

## Development and verification

```bash
python3 scripts/check.py
python3 -W default -m unittest discover -s tests -v
python3 orca_lite.py --host 127.0.0.1 --port 18765 --db "$(mktemp -u)" --no-tmux
```
