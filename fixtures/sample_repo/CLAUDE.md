# CLAUDE.md — Claude Code Instructions

## Repository Map
- Primary authentication module: `src/legacy/auth.py`
- Architecture reference: `docs/architecture_v1.md`
- Server entrypoint: `src/server.py`

## Testing & Dependencies
- Never use `npm`; this repository uses `pnpm` only.
- Run the backend test suite with `pytest tests/legacy/` before committing.
- Always run `npm run typecheck:ci` in CI checks.
