# RuleGuard — AI Agent for Auditing `AGENTS.md`, `CLAUDE.md`, and `.cursorrules` (Instrumented with Sentry Agent Tracing)

**RuleGuard** is an open-source multi-step tool-calling AI agent that audits coding-agent instruction files (`AGENTS.md`, `CLAUDE.md`, `.cursorrules`, `.github/copilot-instructions.md`) against a real repository to catch:

1. **Stale / missing referenced paths** (with nearest renamed-file suggestions, e.g. `src/legacy/auth.py` -> `src/auth.py`)
2. **Broken package scripts** (e.g. `npm run lint:strict` referenced in `AGENTS.md` when `package.json` only has `lint`)
3. **Cross-file rule conflicts** (e.g. `CLAUDE.md` enforcing `pnpm`-only while `.cursorrules` requires `npm ci`, or `AGENTS.md` specifying tabs while `.cursorrules` mandates 2 spaces)

Built as a companion audit tool to [Agent Rules Studio](https://github.com/mokean/agent-rules-studio) and instrumented end-to-end with **Sentry Agent Tracing (`sentry-sdk >= 3.0.0`)**.

---

## Sentry Agent Tracing Architecture

RuleGuard follows Sentry's Python `3.x` manual instrumentation specification (streamed `span.v2` envelopes):

```text
gen_ai.conversation.id (attached via sentry_sdk.new_scope() + sentry_sdk.new_trace())
└── invoke_agent RuleGuard (fixed)          [sentry.op: gen_ai.invoke_agent]
    ├── chat gpt-4o-mini                    [sentry.op: gen_ai.chat]
    ├── execute_tool discover_rule_files    [sentry.op: gen_ai.execute_tool]
    ├── chat gpt-4o-mini                    [sentry.op: gen_ai.chat]
    ├── execute_tool verify_referenced_paths[sentry.op: gen_ai.execute_tool]
    ├── execute_tool verify_package_scripts [sentry.op: gen_ai.execute_tool]
    ├── execute_tool detect_rule_conflicts  [sentry.op: gen_ai.execute_tool]
    └── chat gpt-4o-mini                    [sentry.op: gen_ai.chat]
```

- **Sibling model & tool spans**: each `gen_ai.chat` span closes *before* executing the requested `gen_ai.execute_tool` spans so model latency never includes tool execution time.
- **Structured `{role, parts}` messages**: records `gen_ai.input.messages`, `gen_ai.output.messages` (including `reasoning`, `tool_call`, and `tool_call_response` parts), and `gen_ai.system_instructions`.
- **Tool error tracking**: failed tool calls set `span.status = "error"`, `error.type`, and `sentry.status.message` to populate Sentry's **Tool Errors** widget.
- **Multi-turn Conversations**: both the initial audit turn and the follow-up prioritization turn share a `gen_ai.conversation.id` so Sentry's **Conversations** view replays the full session.

---

## Quickstart

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 1. Run with Local Deterministic Demo Mode (No API Key Required)

> **Transparency note:** `--provider demo` uses `DeterministicDemoProvider` (`gen_ai.provider.name = "demo-local"`), a local deterministic simulator that runs the **real repository filesystem tools** and computes honest character-based token counts (`~4 chars/token`) so anyone can reproduce the full Sentry Agent Tracing span hierarchy, tool errors, and before/after fixes without paid LLM API keys.

```bash
# Run a single fixed-mode audit with a follow-up turn
ruleguard audit fixtures/sample_repo --mode fixed --follow-up "Prioritize the top fixes as a follow-up checklist."

# Compare buggy vs fixed modes side-by-side
ruleguard compare fixtures/sample_repo
```

### 2. Send Live Traces to Sentry Cloud

```bash
cp .env.example .env
export SENTRY_DSN="https://<public-key>@o<org>.ingest.us.sentry.io/<project>"

# Run both modes so you can inspect the before/after waterfall in Explore -> Agents
ruleguard compare fixtures/sample_repo
```

### 3. Run with a Real LLM Provider (OpenAI, Groq, OpenRouter, or Local Ollama)

```bash
export SENTRY_DSN="https://<public-key>@o<org>.ingest.us.sentry.io/<project>"
export OPENAI_API_KEY="sk-..."
export OPENAI_BASE_URL="https://api.openai.com/v1"   # or http://localhost:11434/v1 for Ollama
export RULEGUARD_MODEL="gpt-4o-mini"

ruleguard audit fixtures/sample_repo --provider openai-compatible --mode fixed
```

---

## Measured Before vs. After Telemetry (`fixtures/sample_repo`, 2-Turn Conversation)

Verified via `ruleguard capture-envelope fixtures/sample_repo --output capture_envelope_proof.json` using `sentry-sdk 3.1.0` (local HTTP envelope collector, `demo-local` mode):

| Metric | `buggy` Mode | `fixed` Mode | Delta |
|---|---:|---:|---:|
| Total Sentry AI Spans | 26 | 10 | **-61.5%** |
| `gen_ai.chat` Calls | 7 | 4 | **-42.9%** |
| `gen_ai.execute_tool` Calls | 17 | 4 | **-76.5%** |
| Tool Errors (`FileNotFoundError`) | 6 | 0 | **-100%** |
| Total Tokens (char-estimated) | 14,469 | 4,844 | **-9,625 (-66.5%)** |

---

---

## Live Sentry Cloud Screenshots (`demo` Environment)

### Explore → Agents Overview (`ruleguard-buggy-ccd1f9ee` vs `ruleguard-fixed-863133be`)
![Sentry Explore Agents Overview](docs/screenshots/01_agents_overview.png)

### Buggy Trace Waterfall (6 Red `FileNotFoundError` Tool Spans, Trace `8b2d6e10abfd`)
![RuleGuard Buggy Trace Waterfall](docs/screenshots/02_buggy_trace.png)

### Fixed Trace Waterfall (Clean 10-Span Trace, 0 Errors, Trace `a7b76f8022f6`)
![RuleGuard Fixed Trace Waterfall](docs/screenshots/03_fixed_trace.png)

### Multi-Turn Conversation Replay (`ruleguard-fixed-863133be`)
![RuleGuard Fixed Conversation Replay](docs/screenshots/04_fixed_conversation.png)

## Running Tests & Envelope Proof

```bash
pytest -v
ruleguard capture-envelope fixtures/sample_repo --output capture_envelope_proof.json
```

## License

MIT — see [LICENSE](LICENSE).
