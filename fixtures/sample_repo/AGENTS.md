# AGENTS.md — Workspace Engineering Rules

## Package Manager & Scripts
- Use `pnpm` exclusively for all JavaScript dependencies. Never run `npm install` or `npm ci`.
- Before opening a PR, always run `npm run lint:strict` and `npm run test`.

## Code Style
- Indentation: use tabs for all source files.
- Keep authentication logic inside `src/legacy/auth.py` and update `docs/architecture_v1.md` whenever endpoints change.

## Release Checklist
- Run `scripts/deploy_v1.sh` before tagging a release.
