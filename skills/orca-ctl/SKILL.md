---
name: orca-ctl
description: Hand off tasks to separate visible sessions, switch between Claude and Codex, spin up isolated git worktrees, delegate across registered repositories, or inspect and message sibling sessions using the pre-configured `orca-ctl` CLI.
---

# `orca-ctl` — Cross-Session Handoff & Workspace Control

`orca-ctl` is pre-configured on `PATH` and talks directly to the running local workspace server. Run `orca-ctl <cmd> --help` for full flag details.

## When to Use `orca-ctl`

Prefer `orca-ctl` over raw `claude`, `codex`, or `git worktree` shell commands when the user asks to:
- **Start a separate visible session or switch agents (`claude` <-> `codex`)**: e.g., "let Codex review this", "hand this off to a fresh Claude session", "continue this in a new session".
- **Spin up an isolated worktree for parallel work**: e.g., "open a new worktree to fix auth", "don't edit here, create a worktree for this".
- **Work in another registered repository**: check `orca-ctl repos` first if you are unsure of the target repo name, then `orca-ctl dispatch --repo <name> ...`.
- **Inspect or message another existing session**: `orca-ctl sessions`, `orca-ctl status <session_id>`, `orca-ctl send <session_id> --prompt "..."` (add `--queue` to queue behind a busy turn, or `--steer` to interrupt/steer a running turn).
- **Create a worktree without starting a session**: `orca-ctl worktree create --branch <name>`.
- **Register an existing repo or initialize a brand-new project**: `orca-ctl repo add <path>` (add `--init [--branch main]` to create the directory and `git init` before registering into the workspace server).

## When NOT to Use `orca-ctl`

- **Local, ephemeral subtasks inside the current session** (e.g., parallel codebase research, auditing files, running checks whose results you need back in this turn): use built-in subagents or normal tools instead.
- **Unprompted mutations**: read-only queries (`repos`, `sessions`, `status`) are safe whenever context helps; only run mutating commands (`dispatch`, `send`, `worktree create`, `repo add`) when aligned with the user's request.

## Handoff Rules

1. **Write a self-contained `--prompt`**: The new session starts with a fresh context window. Include the goal, settled decisions, key file paths, constraints, and verification expectations in `--prompt` (or `--prompt-file -` via stdin for multiline briefs) so the receiving agent can act immediately without re-asking the user.
2. **Choose the right workspace defaults**:
   - Omit `--repo` to target the current repository automatically.
   - Omit `--worktree` / `--new-worktree` in the current repo to land in the current worktree (ideal for reviews or fresh continuations on the same branch).
   - Pass `--new-worktree <slug>` when the user wants an isolated branch/worktree for parallel edits.
   - Omit `--permission` to use `full` (default); pass `--permission read_only` only if the user explicitly asks for read-only analysis/planning.
3. **`dispatch` is fire-and-forget — NEVER poll**: Do not run `sleep` loops or repeated `orca-ctl status` checks waiting for a dispatched session to finish. Summarize what you dispatched (target repo/worktree, agent, session ID) and end your turn.
4. **Pulling parent context (when you ARE a dispatched session)**: If `$ORCA_LITE_PARENT_SESSION_ID` is set in your environment and the handoff prompt lacks background details you need, run:
   ```
   orca-ctl status "$ORCA_LITE_PARENT_SESSION_ID"
   ```
   This returns the parent session's recent conversation turns cleanly (filtering out raw tool noise). Pass `--tail 30` or `--include-tools` only if you need deeper history.

## Command Quick Reference

```bash
orca-ctl repos
orca-ctl repo add <path> [--init] [--branch <name>]
orca-ctl sessions [--repo <name>] [--worktree <name>]
orca-ctl dispatch [--repo <name>] [--worktree <name> | --new-worktree <slug>] [--agent claude|codex] [--permission full|read_only] --prompt "..."
orca-ctl status <session_id> [--tail 16] [--include-tools]
orca-ctl send <session_id> --prompt "..." [--steer | --queue]
orca-ctl worktree create [--repo <name>] --branch <name> [--name <dir>] [--base <ref>]
```
