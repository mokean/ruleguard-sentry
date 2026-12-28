# RuleGuard: audit coding-agent rule files, traced with Sentry Agent Tracing

**RuleGuard** is a small multi-step tool-calling agent that checks coding-agent instruction files (`AGENTS.md`, `CLAUDE.md`, `.cursorrules`, `.github/copilot-instructions.md`, `GEMINI.md`) against the repository they describe. It looks for:

1. **Stale referenced paths**: files or directories named in a rule file that no longer exist (with a nearest-match suggestion, for example `src/legacy/auth.py` -> `src/auth.py`).
2. **Missing package scripts**: commands such as `npm run lint:strict` that are not defined in `package.json`.
3. **Conflicting instructions** across rule files, for example one file requiring pnpm while another requires `npm ci`.

Every model call and tool call is recorded with **Sentry Agent Tracing** (`sentry-sdk >= 3.0.0`: `gen_ai.invoke_agent`, `gen_ai.chat`, `gen_ai.execute_tool`, and `gen_ai.conversation.id` for multi-turn conversations).

## Demo

[![RuleGuard v2 CLI preview](docs/demo/ruleguard_v2_preview.gif)](https://cdn.jsdelivr.net/gh/mokean/ruleguard-sentry@73fedb5016c77d8edaaa86f74c12657ae60d43cf/docs/demo/ruleguard_v2_cli_recording.mp4)

[Watch the full recording](https://cdn.jsdelivr.net/gh/mokean/ruleguard-sentry@73fedb5016c77d8edaaa86f74c12657ae60d43cf/docs/demo/ruleguard_v2_cli_recording.mp4) of a v2 audit of `getsentry/sentry-mcp` with Qwen2.5-3B-Instruct.

## What changed in v2

v2 was built after running v1 with a real local model (Qwen2.5-3B-Instruct through llama.cpp) on [`getsentry/sentry-mcp`](https://github.com/getsentry/sentry-mcp) and reading the Sentry traces. The v1 trace looked healthy (0 tool errors) but the audit was wrong:

- The model copied the repository path with a typo (`target_reps`), and the v1 tools silently returned empty results for the missing directory.
- The model passed `.cursorrules` to the tools although the repository has no `.cursorrules`.
- `CLAUDE.md` is a symlink to `AGENTS.md`, so its contents were counted twice.
- Nested rule files such as `packages/cli/AGENTS.md` were not discovered.

v2 changes:

- **Bound repository path.** With an OpenAI-compatible provider in `fixed` mode, the harness injects `repo_path` into every tool call, so the model never has to copy it.
- **Strict validation.** A missing repository path or a requested rule file that does not exist raises `FileNotFoundError`, which shows up as an error span in Sentry instead of an empty "clean" result.
- **Monorepo discovery and symlink deduplication.** Rule files up to two directory levels deep are found, and symlinks to an already discovered file are skipped.
- **Generated and gitignored paths are classified separately.** A referenced path that is absent but matched by `.gitignore` (for example generated docs or `dist/` outputs) is reported as "generated/gitignored, not stale" instead of as a stale path.
- **Consistent counts.** Tool results include `total_checked_paths` and a `path_count_summary` such as "180 of 189 checked paths exist on disk".
- **Verified findings block.** After each model answer, the harness appends a findings block built only from the tool results, so the printed report cannot contradict them. Before the follow-up turn, the same findings are given to the model.
- **Grounding attributes.** `ruleguard.grounding.passed`, `ruleguard.grounding.hallucinated_files`, `ruleguard.repo_path_bound`, `ruleguard.mode`, `ruleguard.tool.checked_rule_files_count`, and `ruleguard.tool.silent_empty_result` are recorded on spans.
- **Live progress output.** `ruleguard audit` prints each model call and tool result as it happens. Use `--quiet` for the old report-only output.
- **Clean agent names.** The Sentry agent name is exactly what you pass with `--agent-name` (default `RuleGuard`); the mode is recorded as `ruleguard.mode`.
- **Optional output cap.** Set `RULEGUARD_MAX_TOKENS` to limit how many tokens the model may generate per call.

## Install

Requires Python 3.11 or newer.

```bash
git clone https://github.com/mokean/ruleguard-sentry.git
cd ruleguard-sentry
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Run with the built-in demo provider (no model or API key needed)

`--provider demo` uses `DeterministicDemoProvider` (`gen_ai.provider.name = "demo-local"`, model `demo-simulator`), a local simulator that drives the real repository tools. It is useful for checking the Sentry span layout, but it is not a language model.

```bash
ruleguard audit fixtures/sample_repo --follow-up "Prioritize the top fixes as a follow-up checklist."
ruleguard compare fixtures/sample_repo
```

## Run with a local model (llama.cpp)

1. Download a GGUF model, for example `qwen2.5-3b-instruct-q4_k_m.gguf`, and start an OpenAI-compatible server:

```bash
llama-server -m qwen2.5-3b-instruct-q4_k_m.gguf --host 127.0.0.1 --port 18080 -c 12288 --jinja --alias qwen2.5-3b-instruct
```

2. Point RuleGuard at it and run an audit:

```bash
git clone https://github.com/getsentry/sentry-mcp.git ../sentry-mcp

export OPENAI_BASE_URL="http://127.0.0.1:18080/v1"
export OPENAI_API_KEY="local"
export RULEGUARD_PROVIDER_NAME="llama.cpp"
export RULEGUARD_MAX_TOKENS="800"

ruleguard audit --provider openai-compatible --model qwen2.5-3b-instruct \
  --agent-name "RuleGuard v2-hardened" \
  --follow-up "Prioritize the top 3 concrete fixes we should make first." \
  ../sentry-mcp
```

The same flags work with other OpenAI-compatible servers such as Ollama (`OPENAI_BASE_URL=http://localhost:11434/v1`) or hosted APIs.

## Send traces to Sentry

RuleGuard reads `SENTRY_DSN` and `SENTRY_ENVIRONMENT` from the environment (it does not load `.env` files itself):

```bash
export SENTRY_DSN="https://<public-key>@o<org>.ingest.us.sentry.io/<project>"
export SENTRY_ENVIRONMENT="development"
```

Then run any audit command above. Traces appear under Traces, and multi-turn runs appear under the AI Agents Conversations view grouped by `gen_ai.conversation.id`.

## Span layout

```text
invoke_agent RuleGuard v2-hardened        [gen_ai.invoke_agent]
  ├── chat qwen2.5-3b-instruct            [gen_ai.chat]          decides to call discover_rule_files
  ├── execute_tool discover_rule_files    [gen_ai.execute_tool]
  ├── chat qwen2.5-3b-instruct            [gen_ai.chat]          requests the three checks
  ├── execute_tool verify_referenced_paths
  ├── execute_tool verify_package_scripts
  ├── execute_tool detect_rule_conflicts
  └── chat qwen2.5-3b-instruct            [gen_ai.chat]          writes the report
```

Each chat span closes before its tool spans start, so model latency and tool latency are separate. Messages are stored as structured `{role, parts}` payloads on `gen_ai.input.messages` and `gen_ai.output.messages`, and token usage comes from the provider response.

## CLI options for `ruleguard audit`

| Option | Meaning |
| --- | --- |
| `repo_path` | Repository to audit |
| `--provider {demo,openai-compatible}` | Model backend (default from `RULEGUARD_PROVIDER`, otherwise `demo`) |
| `--model MODEL` | Model name sent to the provider |
| `--mode {buggy,fixed}` | `fixed` is the default; `buggy` keeps the original demo behavior |
| `--follow-up TEXT` | Adds a second turn in the same Sentry conversation |
| `--conversation-id ID` | Sets `gen_ai.conversation.id` |
| `--agent-name NAME` | Sets `gen_ai.agent.name` (default `RuleGuard`) |
| `--quiet` | Prints only the final report and telemetry summary |

## Tests

```bash
pytest -v
```

The tests use the local demo provider and a local envelope collector, so they make no external network calls. The gitignore classification test uses `git` and is skipped if git is not installed.

## Sentry traces from the real-model runs

These screenshots are from the Qwen2.5-3B-Instruct runs on `getsentry/sentry-mcp`.

![Sentry Agents overview](docs/screenshots/05_v2_agents_overview.png)
![Baseline trace with the misspelled repository path](docs/screenshots/06_v2_baseline_trace.png)
![v2 trace with RuleGuard attributes](docs/screenshots/07_v2_polished_trace.png)
![v2 conversation with verified findings](docs/screenshots/08_v2_polished_conversation.png)

## License

MIT. See [LICENSE](LICENSE).
