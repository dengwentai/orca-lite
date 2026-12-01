# Orca Web

Offline, cross-platform Web ADE inspired by [stablyai/orca](https://github.com/stablyai/orca), built for air-gapped Citrix Linux and macOS environments.

- **Zero prompt wrapping**: Runs native `claude`, `codex`, `opencode`, `$SHELL`, or custom commands directly inside OS PTYs (backed by `tmux` when installed).
- **Zero external runtime dependencies**: Pure Python 3.8+ standard library backend + vendored offline `@xterm/xterm@5.5.0` and `@xterm/addon-fit@0.10.0`. No Node.js, no Docker, no `sudo`, no CDN.
- **Orca core workflow**: Multi-repo parallel Git worktrees, `Single` / `Split 2` / `Grid 4` native terminal fleet, `Needs You` live attention queue, unified diff viewer with inline line annotations sent back to native agent CLIs (using bracketed paste), and Git staging/commit.
- **Shared-host Citrix security**: Binds `127.0.0.1` by default, enforces constant-time token auth (`HttpOnly; SameSite=Strict`), rejects cross-port `Origin` CSWSH/CSRF and non-JSON `POST`s, stores SQLite WAL DB with `0700`/`0600` permissions, and redacts gateway tokens and proxy URL credentials.

## Quickstart (Offline Citrix Linux & macOS)

Copy the `orca-web` folder onto your Citrix Linux machine (for example via `tar czf orca-web.tar.gz orca-web`). Only `python3` (3.8+) and `git` are required.

```bash
cd orca-web
python3 orca_web.py --host 127.0.0.1 --port 8765
```

On startup, Orca Web prints the URL and a random access token. Open `http://127.0.0.1:8765` in your local browser and unlock with the token.

### Recommended Citrix Shared-Host Setup

Pass the auth token via environment variable or a `0600` token file instead of `--token` (which is visible in `/proc/<pid>/cmdline`):

```bash
export ORCA_WEB_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
python3 orca_web.py --host 127.0.0.1 --port 18765
```

Or using `--token-file`:

```bash
python3 orca_web.py --host 127.0.0.1 --port 18765 --token-file ~/.orca-web/token
```

If `tmux` is installed on the host, Orca Web automatically spawns sessions inside `tmux` (`orca-<id>`) and strips inherited `$TMUX` variables so sessions survive Citrix disconnects and server restarts. Pass `--no-tmux` to force direct PTY mode.

### Internal LLM Gateway Environment

Configure Claude Code and Codex in your shell profile (`~/.bashrc` / `~/.zshrc`) before starting `orca_web.py`. Child PTY sessions inherit them automatically without any prompt or API proxying:

```bash
export ANTHROPIC_BASE_URL="http://<internal-gateway>/anthropic"
export ANTHROPIC_AUTH_TOKEN="<internal-token>"
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

export OPENAI_BASE_URL="http://<internal-gateway>/v1"
export OPENAI_API_KEY="<internal-key>"
```

Open **Gateway Env** in the bottom-left sidebar to verify inherited URLs and confirm secret tokens/proxy credentials are redacted.

## CLI Options

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--host` | `127.0.0.1` | Bind address |
| `--port` | `8765` | Listen port (`0` for ephemeral) |
| `--token` | auto-generated | Explicit auth token (prefer `ORCA_WEB_TOKEN` or `--token-file` on shared hosts) |
| `--token-file` | none | Read auth token from a file |
| `--no-auth` | false | Disable token auth (isolated single-user VMs only) |
| `--db` | `~/.orca-web/orca.db` | SQLite database path (`0600`) |
| `--no-tmux` | false | Force direct PTY mode even when `tmux` is installed |

## Tests

```bash
python3 -m unittest discover -s tests -v
```
