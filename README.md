<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/logo-light.svg" />
    <img src="docs/logo-light.svg" alt="Orca Lite logo" width="64" height="64" />
  </picture>
</p>

<h1 align="center">Orca Lite</h1>

<p align="center">
  <strong>Offline, zero-dependency web IDE for native Claude Code and Codex CLI sessions.</strong>
</p>

<p align="center">
  English | <a href="README.zh-CN.md">简体中文</a>
</p>

Run native Claude Code and Codex CLI sessions side by side with Git worktrees, unified diffs, code browsing, and companion shell terminals. Built for air-gapped Linux, WSL, and macOS hosts with Python 3.8+ standard library on the backend and build-free ES modules on the frontend. Inspired by [stablyai/orca](https://github.com/stablyai/orca).

| Dark theme | Light theme |
| :---: | :---: |
| ![Orca Lite Dark Theme](docs/screenshot-dark.png) | ![Orca Lite Light Theme](docs/screenshot-light.png) |

## Core capabilities

- **Native agent protocols without prompt wrapping**
  - **Claude Code (`2.1.x`)**: Uses bidirectional `--input-format stream-json --output-format stream-json` with streaming Markdown, image attachments (paste, drag-and-drop, picker, lightbox), collapsible thinking and `Worked for Xs` summaries, expandable tool cards (`Read`, `Edit`, `Bash`), interactive approval and question cards, two-tier permission modes (`Full Access` and `Read Only`), mid-turn steer, confirmed rewind (`--resume-session-at`), turn-end fork (`--fork-session`), and dynamic model and reasoning-effort switching.
  - **Codex CLI (`0.172.x`)**: Uses `codex app-server` JSON-RPC 2.0 (with fallback to `codex exec --json`) with streaming output, `localImage` and `--image` attachments, tool and subagent cards, interactive approvals, mid-turn steer (`turn/steer`), confirmed rewind (`thread/revert`), turn-end fork (`thread/fork`), and dynamic `model/list` and effort switching.
  - **Companion shell terminals**: Runs `Shell` (`bash`, `zsh`, `fish`) or `+ Custom` commands backed by `tmux` (when installed) or direct PTY alongside Chat and Code Viewer tabs.
- **Dynamic discovery with zero hardcoded presets**: Queries installed `claude` and `codex` CLIs, `~/.claude/settings.json`, `~/.codex/config.toml`, and gateway environment variables for models, reasoning-effort levels, `/` slash commands, and `$` skills. Includes a custom model ID input for internal gateways.
- **Three-pane worktree IDE**: Manages multiple repositories and Git worktrees, `Single` / `Split 2` / `Grid 4` layouts, scrollable session and file tabs, syntax-highlighted Code Viewer with `@file:L10-L24` chat mentions, inline file editing (with read-only protection above 512 KB), and unified Diff / Stage / Commit inspection.
- **Readable history and background tracking**: Auto-titles sessions from the first prompt, supports inline rename and direct sidebar close, folds completed turn steps into one-line toggles, provides a turn anchor rail, flags finished background sessions as unread `Done` alerts, and imports existing local `~/.claude/projects/` and `~/.codex/sessions/` transcripts.
- **Offline KaTeX and Mermaid**: Renders inline and display LaTeX (`$...$`, `$$...$$`, `\(...\)`, `\[...\]`) without mangling prices such as `$4/$20`, and renders `mermaid` code fences offline with Dark/Light synchronization and Source/Diagram toggle.
- **Zero external runtime dependencies**: Pure Python 3.8+ stdlib backend (`orca_lite/`) and offline vendored `xterm.js`, `KaTeX`, and `Mermaid` assets (`static/vendor/`). Requires no `node`, `npm`, `pip`, `docker`, `sudo`, or CDN access.

## Quickstart

Requirements: Python 3.8+, `git`, and at least one supported CLI (`claude`, `codex`, or a POSIX shell).

```bash
git clone https://github.com/dengwentai/orca-lite.git
cd orca-lite
python3 orca_lite.py --host 127.0.0.1 --port 8765
```

For air-gapped machines, copy the `orca-lite` directory directly (for example `tar -czf orca-lite.tar.gz orca-lite`) and run `python3 orca_lite.py`. Open `http://127.0.0.1:8765` in your browser and unlock with the printed token.

### Upgrading from `orca-web`

Existing sessions and repository settings live in SQLite. Move the data directory before starting `orca_lite.py` to keep your history:

```bash
mv ~/.orca-web ~/.orca-lite
```

### Shared-host authentication

On multi-user hosts, avoid passing `--token` on the command line (which is visible in `/proc/<pid>/cmdline`). Use an environment variable or a `0600` token file instead:

```bash
export ORCA_LITE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
python3 orca_lite.py --host 127.0.0.1 --port 18765
```

Or:

```bash
python3 orca_lite.py --host 127.0.0.1 --port 18765 --token-file ~/.orca-lite/token
```

### Internal LLM gateway configuration

Configure gateway variables in `~/.bashrc`, `~/.zshrc`, or `config.fish` before starting `orca_lite.py`. Child chat and shell sessions inherit them directly with no API proxying:

```bash
export ANTHROPIC_BASE_URL="http://<internal-gateway>/anthropic"
export ANTHROPIC_AUTH_TOKEN="<internal-token>"
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

export OPENAI_BASE_URL="http://<internal-gateway>/v1"
export OPENAI_API_KEY="<internal-key>"
```

Open **Env** in the bottom-left sidebar to verify inherited URLs and confirm tokens and proxy credentials are redacted.

## Cross-session orchestration (`orca-ctl`)

When the global **orca-ctl** toggle in the bottom-left sidebar is enabled (default), chat sessions receive `orca-ctl` on `PATH` and can inspect or dispatch sibling sessions across repositories and worktrees. Agents load [`skills/orca-ctl/SKILL.md`](skills/orca-ctl/SKILL.md) on demand, and you can type `/ctl <instruction>` directly in the chat composer.

```bash
# Dispatch a parallel fix in a new worktree of the current repository
orca-ctl dispatch --new-worktree fix-auth --agent codex --prompt "Fix token comparison and add tests"

# Read recent conversation turns of another session (or parent via $ORCA_LITE_PARENT_SESSION_ID)
orca-ctl status <session_id> --tail 16
```

## Architecture

The codebase is structured as an acyclic, single-owner module graph enforced by `scripts/check.py`:

```text
orca-lite/
├── orca_lite.py                # CLI entrypoint
├── bin/orca-ctl                # Agent cross-session CLI wrapper
├── skills/orca-ctl/SKILL.md    # On-demand agent instructions for orca-ctl
├── orca_lite/                  # Pure Python 3.8+ stdlib backend
│   ├── __init__.py             # Single source of truth for __version__
│   ├── models.py               # Domain dataclasses, enums, validators
│   ├── store.py                # SQLite schema, migrations, CRUD
│   ├── attachments.py          # Attachment file I/O, cloning, cleanup
│   ├── websocket.py            # RFC 6455 WebSocket + EventHub
│   ├── file_service.py         # Sandboxed workspace file explorer and editor
│   ├── git_service.py          # Git CLI wrapper and unified diff parser
│   ├── pty_manager.py          # tmux and direct PTY terminal sessions
│   ├── ctl.py                  # orca-ctl HTTP client
│   ├── app.py                  # OrcaApp composition root and orchestration
│   ├── server.py               # HTTP, static ETag, auth, and WS transport edge
│   └── chat/                   # Native agent protocol layer
│       ├── process.py          # Subprocess pipe and JSON-RPC lifecycle
│       ├── common.py           # Tool/diff/question/todo formatting helpers
│       ├── codex_items.py      # Pure Codex item and subagent-card reducers
│       ├── claude_adapter.py   # Claude Code stream-json adapter
│       ├── codex_adapter.py    # Codex app-server adapter
│       ├── codex_exec.py       # Codex exec fallback and thread fork helper
│       ├── discovery.py        # Dynamic CLI capability, model, and command probes
│       ├── transcripts.py      # Native Claude/Codex JSONL session import
│       └── session.py          # ChatSession and ChatManager
├── static/                     # Build-free offline frontend
│   ├── index.html              # Single-page shell
│   ├── icons.svg               # Offline SVG icon sprite
│   ├── css/                    # 7 domain stylesheets (base, layout, chat_*, markdown, inspector, modals)
│   ├── vendor/                 # Vendored xterm.js, KaTeX, Mermaid
│   └── *.js                    # Acyclic ES modules (app, store, sidebar, workspace_stage, inspector, chat_*, modals, notifications)
├── scripts/check.py            # Sub-second static hygiene and boundary gate
└── tests/                      # Domain-organized stdlib unittest suite (81 tests)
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

- Binds to `127.0.0.1` by default.
- Enforces constant-time token authentication with `HttpOnly; SameSite=Strict` cookies.
- Rejects cross-port `Origin` headers (CSWSH/CSRF protection) and non-JSON `POST` / `PUT` / `PATCH` requests.
- Creates `~/.orca-lite` (`0700`) and `orca.db` (`0600`) with owner-only permissions.
- Redacts gateway tokens and embedded proxy URL credentials in `/api/health` and the **Env** modal.

## Development and verification

Run the static hygiene gate (Python 3.8 syntax, stdlib-only imports, zero comments, offline rules, CSS variable parity, DOM ID parity, acyclic import graph, and file-size budgets):

```bash
python3 scripts/check.py
```

Run the full unit test suite with warnings enabled:

```bash
python3 -W default -m unittest discover -s tests -v
```

Test changes locally against an isolated port and database so your live `~/.orca-lite/orca.db` stays untouched:

```bash
python3 orca_lite.py --host 127.0.0.1 --port 18765 --db /tmp/orca-lite-dev.db --no-tmux
```
