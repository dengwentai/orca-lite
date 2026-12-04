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
  - **Claude Code**: Uses bidirectional stream-json protocol with streaming Markdown, image attachments (paste, drag-and-drop, picker, lightbox), collapsible thinking and turn summaries, expandable tool cards (`Read`, `Edit`, `Bash`), interactive approval and question cards, two-tier permission modes (`Full Access` and `Read Only`), mid-turn steer, confirmed rewind, turn-end fork, and dynamic model and reasoning-effort switching.
  - **Codex CLI**: Uses `codex app-server` JSON-RPC 2.0 (with fallback to `codex exec --json`) with streaming output, native image attachments, tool and subagent cards, interactive approvals, mid-turn steer, confirmed rewind, turn-end fork, and dynamic model and reasoning-effort switching.
  - **Companion shell terminals**: Runs `Shell` (`bash`, `zsh`, `fish`) or `+ Custom` commands backed by `tmux` (when installed) or direct PTY alongside Chat and Code Viewer tabs.
- **Dynamic discovery with zero hardcoded presets**: Queries installed `claude` and `codex` CLIs, local CLI configs, and gateway environment variables for models, reasoning-effort levels, `/` slash commands, and `$` skills. Includes a custom model ID input for internal gateways.
- **Three-pane worktree IDE**: Manages multiple repositories and Git worktrees, `Single` / `Split 2` / `Grid 4` layouts, scrollable session and file tabs, syntax-highlighted Code Viewer with `@file:L10-L24` chat mentions, inline file editing (with read-only protection for large files), and unified Diff / Stage / Commit inspection.
- **Readable history and background tracking**: Auto-titles sessions from the first prompt, supports inline rename and direct sidebar close, folds completed turn steps into one-line toggles, provides a turn anchor rail, flags finished background sessions as unread `Done` alerts, and imports existing local Claude and Codex session transcripts.
- **Offline KaTeX and Mermaid**: Renders inline and display LaTeX (`$...$`, `$$...$$`, `\(...\)`, `\[...\]`) without mangling currency such as `$4/$20`, and renders `mermaid` code fences offline with Dark/Light synchronization and Source/Diagram toggle.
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

On multi-user hosts, avoid passing `--token` on the command line (which is visible in process listings). Use an environment variable or a `0600` token file instead:

```bash
export ORCA_LITE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
python3 orca_lite.py --host 127.0.0.1 --port 18765
```

Or:

```bash
python3 orca_lite.py --host 127.0.0.1 --port 18765 --token-file ~/.orca-lite/token
```

### Internal LLM gateway configuration

Configure gateway variables in your shell profile before starting `orca_lite.py`. Child chat and shell sessions inherit them directly with no API proxying:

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
orca-ctl status <session_id>
```

## Project layout

Module boundaries, acyclic imports, and runtime constraints are enforced statically by `scripts/check.py`:

```text
orca-lite/
├── orca_lite.py          # CLI entrypoint
├── orca_lite/            # Pure Python 3.8+ stdlib backend (HTTP/WS, SQLite, Git, Files, PTY)
│   └── chat/             # Native Claude Code and Codex CLI adapters, discovery, transcript import
├── static/               # Build-free offline frontend (ES modules, SVG icon sprite)
│   ├── css/              # Domain stylesheets
│   └── vendor/           # Vendored offline xterm.js, KaTeX, Mermaid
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

- Binds to `127.0.0.1` by default.
- Enforces constant-time token authentication with `HttpOnly; SameSite=Strict` cookies.
- Rejects cross-port `Origin` headers (CSWSH/CSRF protection) and non-JSON `POST` / `PUT` / `PATCH` requests.
- Creates `~/.orca-lite` (`0700`) and `orca.db` (`0600`) with owner-only permissions.
- Redacts gateway tokens and embedded proxy URL credentials in `/api/health` and the **Env** modal.

## Development and verification

Run the static hygiene gate:

```bash
python3 scripts/check.py
```

Run the unit test suite with warnings enabled:

```bash
python3 -W default -m unittest discover -s tests -v
```

Test changes locally against an isolated port and temporary database so `~/.orca-lite/orca.db` stays untouched:

```bash
python3 orca_lite.py --host 127.0.0.1 --port 18765 --db "$(mktemp -u)" --no-tmux
```
