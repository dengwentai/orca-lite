# AGENTS.md

## Git Workflow
- Never develop or commit directly on `main`. Create a dedicated branch (`feat/...`, `fix/...`, `chore/...`, `docs/...`) from `main` for every change.
- Before merging or pushing, run `git fetch origin`; if `origin/main` has advanced, rebase and resolve conflicts cleanly. Never force-push `main`.
- Merge into `main` with `--no-ff` only after all tests, static checks, and verification pass, then delete the merged feature branch.
- Keep `orca_lite/__init__.py` (`__version__`) as the single source of truth for version bumps and tag releases as `vX.Y.Z`.

## Development Process (Antigravity)
- Follow the `agy-pstack` workflow: research and align with the user on ambiguous trade-offs before implementing; run independent adversarial review, comment audit (zero narration comments), automated tests, and live verification before merging to `main`.
- Prefer KISS solutions; do not overengineer.

## Hard Runtime Constraints
- **Backend**: Pure Python 3.8+ standard library (`from __future__ import annotations`). Zero third-party pip/npm runtime dependencies; do not assume `node`, `npm`, `docker`, or `tmux` are installed.
- **Frontend**: 100% offline. No external URLs, CDNs, or remote fonts; no `backdrop-filter`; use theme CSS variables so Dark and Light themes stay consistent.
- **No Hardcoding / Hallucinations**: Never hardcode model names, reasoning effort presets, or CLI slash command lists—always discover them dynamically from the installed CLIs and local configs.

## Verification Commands
- Hygiene gate: `python3 scripts/check.py` (must pass in <1s with zero issues).
- Unit tests: `python3 -W default -m unittest discover -s tests -v` (must pass with zero `ResourceWarning`s).
- Local E2E / manual testing: run against a temporary port and temporary `--db /tmp/...` so the live running instance and `~/.orca-lite/orca.db` remain untouched until changes are merged to `main`.
