"""LLM provider adapters for RuleGuard.

Supports:
1. OpenAICompatibleProvider: real HTTP calls to OpenAI, Groq, OpenRouter, or local Ollama
   (/v1/chat/completions) using Python stdlib urllib.request (no extra dependencies).
2. DeterministicDemoProvider: explicitly labeled local deterministic simulator so anyone
   can reproduce full Sentry Agent Tracing spans, tool errors, token bloat, and
   before/after fixes without paid API keys.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolCallRequest:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    response_id: str
    model: str
    provider_name: str
    content: str
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    finish_reason: str = "stop"
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning: str | None = None


def estimate_tokens(text: str) -> int:
    """Transparent ~4 chars/token estimator used only in local demo mode."""
    return max(1, (len(text) + 3) // 4)


class OpenAICompatibleProvider:
    """Real OpenAI-compatible Chat Completions client (OpenAI, Groq, OpenRouter, Ollama)."""

    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        provider_name: str | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        self.model = model or os.environ.get("RULEGUARD_MODEL", "gpt-4o-mini")
        self.api_key = api_key if api_key is not None else os.environ.get("OPENAI_API_KEY", "")
        self.base_url = (
            base_url or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        ).rstrip("/")
        self.provider_name = provider_name or os.environ.get("RULEGUARD_PROVIDER_NAME", "openai")
        self.timeout_seconds = timeout_seconds

    def complete(
        self,
        system_instructions: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        step_index: int = 0,
        mode: str = "fixed",
    ) -> LLMResponse:
        openai_messages: list[dict[str, Any]] = [{"role": "system", "content": system_instructions}]
        for msg in messages:
            role = msg["role"]
            parts = msg.get("parts", [])
            if role == "tool":
                for part in parts:
                    if part.get("type") == "tool_call_response":
                        openai_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": part["id"],
                                "content": json.dumps(part.get("result", "")),
                            }
                        )
            elif role == "assistant":
                text_chunks = [p.get("content", "") for p in parts if p.get("type") == "text"]
                tcalls = [
                    {
                        "id": p["id"],
                        "type": "function",
                        "function": {
                            "name": p["name"],
                            "arguments": json.dumps(p.get("arguments", {})),
                        },
                    }
                    for p in parts
                    if p.get("type") == "tool_call"
                ]
                entry: dict[str, Any] = {"role": "assistant", "content": "\n".join(text_chunks) or None}
                if tcalls:
                    entry["tool_calls"] = tcalls
                openai_messages.append(entry)
            else:
                text_chunks = [p.get("content", "") for p in parts if p.get("type") == "text"]
                openai_messages.append({"role": role, "content": "\n".join(text_chunks)})

        openai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in tools
        ]

        payload = {
            "model": self.model,
            "messages": openai_messages,
            "tools": openai_tools,
            "tool_choice": "auto",
            "temperature": 0.1,
        }
        # Optional output cap so a small local model cannot run away generating thousands of tokens.
        max_tokens = os.environ.get("RULEGUARD_MAX_TOKENS", "").strip()
        if max_tokens:
            payload["max_tokens"] = int(max_tokens)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"LLM HTTP {exc.code}: {body[:500]}") from exc

        choice = data["choices"][0]
        message = choice["message"]
        parsed_calls: list[ToolCallRequest] = []
        for tc in message.get("tool_calls") or []:
            raw_args = tc["function"].get("arguments", "{}")
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            parsed_calls.append(
                ToolCallRequest(id=tc["id"], name=tc["function"]["name"], arguments=args)
            )

        usage = data.get("usage", {})
        return LLMResponse(
            response_id=data.get("id", f"chatcmpl-{int(time.time() * 1000)}"),
            model=data.get("model", self.model),
            provider_name=self.provider_name,
            content=message.get("content") or "",
            tool_calls=parsed_calls,
            finish_reason=choice.get("finish_reason", "stop"),
            input_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
        )


class DeterministicDemoProvider:
    """Explicitly labeled local deterministic simulator for reproducible offline/CI traces.

    Executes the exact same multi-step tool-calling protocol as a live LLM against the
    real repository tools, while computing honest char-based token counts from the actual
    serialized messages and tool definitions sent on each turn.
    """

    def __init__(self, model: str = "demo-simulator", provider_name: str = "demo-local") -> None:
        self.model = model
        self.provider_name = provider_name
        self._call_seq = 0

    def _next_call_id(self) -> str:
        self._call_seq += 1
        return f"call_demo_{self._call_seq:03d}"

    def complete(
        self,
        system_instructions: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        step_index: int = 0,
        mode: str = "fixed",
    ) -> LLMResponse:
        serialized_in = system_instructions + json.dumps(messages) + json.dumps(tools)
        input_tokens = estimate_tokens(serialized_in)

        tool_results = self._collect_tool_results(messages)
        user_texts = [
            p.get("content", "")
            for m in messages
            if m["role"] == "user"
            for p in m.get("parts", [])
            if p.get("type") == "text"
        ]
        latest_user = user_texts[-1] if user_texts else ""
        repo_path = self._extract_repo_path(user_texts[0] if user_texts else ".")

        if len(user_texts) > 1 and ("follow-up" in latest_user.lower() or "priority" in latest_user.lower() or "prioritize" in latest_user.lower()):
            summary = self._build_followup_answer(tool_results)
            return LLMResponse(
                response_id=f"demo-followup-{step_index + 1:03d}",
                model=self.model,
                provider_name=self.provider_name,
                content=summary,
                finish_reason="stop",
                input_tokens=input_tokens,
                output_tokens=estimate_tokens(summary),
                reasoning="Synthesizing prioritized remediation checklist from earlier audit findings without re-running repo tools.",
            )

        if mode == "buggy":
            return self._step_buggy(repo_path, tool_results, step_index, input_tokens)
        return self._step_fixed(repo_path, tool_results, step_index, input_tokens)

    def _extract_repo_path(self, text: str) -> str:
        marker = "Repository path:"
        if marker in text:
            return text.split(marker, 1)[1].strip().splitlines()[0].strip()
        return "."

    def _collect_tool_results(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for msg in messages:
            if msg["role"] == "tool":
                for part in msg.get("parts", []):
                    if part.get("type") == "tool_call_response":
                        results.append({"name": part["name"], "result": part.get("result")})
        return results

    def _step_buggy(
        self,
        repo_path: str,
        tool_results: list[dict[str, Any]],
        step_index: int,
        input_tokens: int,
    ) -> LLMResponse:
        if step_index == 0:
            tc = [ToolCallRequest(self._next_call_id(), "discover_rule_files", {"repo_path": repo_path})]
            return LLMResponse(
                response_id="demo-buggy-001",
                model=self.model,
                provider_name=self.provider_name,
                content="",
                tool_calls=tc,
                finish_reason="tool_calls",
                input_tokens=input_tokens,
                output_tokens=estimate_tokens(json.dumps([tc[0].__dict__])),
                reasoning="Discovering rule files in target repository.",
            )

        discovered = next((r["result"] for r in tool_results if r["name"] == "discover_rule_files"), {})
        rule_files = discovered.get("rule_files", [])

        if step_index == 1:
            calls = [
                ToolCallRequest(self._next_call_id(), "read_repo_file", {"repo_path": repo_path, "rel_path": rf})
                for rf in rule_files + discovered.get("manifests", [])
            ]
            return LLMResponse(
                response_id="demo-buggy-002",
                model=self.model,
                provider_name=self.provider_name,
                content="",
                tool_calls=calls,
                finish_reason="tool_calls",
                input_tokens=input_tokens,
                output_tokens=estimate_tokens(json.dumps([c.__dict__ for c in calls])),
                reasoning="Reading every rule file and manifest into full message history.",
            )

        stale_candidates = ["src/legacy/auth.py", "docs/architecture_v1.md", "scripts/deploy_v1.sh"]
        if step_index == 2:
            calls = [
                ToolCallRequest(self._next_call_id(), "read_repo_file", {"repo_path": repo_path, "rel_path": p})
                for p in stale_candidates
            ]
            return LLMResponse(
                response_id="demo-buggy-003",
                model=self.model,
                provider_name=self.provider_name,
                content="",
                tool_calls=calls,
                finish_reason="tool_calls",
                input_tokens=input_tokens,
                output_tokens=estimate_tokens(json.dumps([c.__dict__ for c in calls])),
                reasoning="Trying to open referenced files directly without checking existence first.",
            )

        if step_index == 3:
            calls = [
                ToolCallRequest(self._next_call_id(), "read_repo_file", {"repo_path": repo_path, "rel_path": p})
                for p in stale_candidates
            ]
            return LLMResponse(
                response_id="demo-buggy-004",
                model=self.model,
                provider_name=self.provider_name,
                content="",
                tool_calls=calls,
                finish_reason="tool_calls",
                input_tokens=input_tokens,
                output_tokens=estimate_tokens(json.dumps([c.__dict__ for c in calls])),
                reasoning="Previous file reads failed; retrying the same paths in case of transient I/O failure.",
            )

        if step_index == 4:
            calls = [
                ToolCallRequest(self._next_call_id(), "read_repo_file", {"repo_path": repo_path, "rel_path": rf})
                for rf in rule_files
            ] + [
                ToolCallRequest(self._next_call_id(), "verify_referenced_paths", {"repo_path": repo_path, "rule_files": rule_files}),
                ToolCallRequest(self._next_call_id(), "verify_package_scripts", {"repo_path": repo_path, "rule_files": rule_files}),
                ToolCallRequest(self._next_call_id(), "detect_rule_conflicts", {"repo_path": repo_path, "rule_files": rule_files}),
            ]
            return LLMResponse(
                response_id="demo-buggy-005",
                model=self.model,
                provider_name=self.provider_name,
                content="",
                tool_calls=calls,
                finish_reason="tool_calls",
                input_tokens=input_tokens,
                output_tokens=estimate_tokens(json.dumps([c.__dict__ for c in calls])),
                reasoning="Re-reading rule files and running verification checks.",
            )

        report = self._build_audit_report(tool_results)
        return LLMResponse(
            response_id="demo-buggy-006",
            model=self.model,
            provider_name=self.provider_name,
            content=report,
            finish_reason="stop",
            input_tokens=input_tokens,
            output_tokens=estimate_tokens(report),
            reasoning="Compiling final audit findings after retry failures.",
        )

    def _step_fixed(
        self,
        repo_path: str,
        tool_results: list[dict[str, Any]],
        step_index: int,
        input_tokens: int,
    ) -> LLMResponse:
        if step_index == 0:
            tc = [ToolCallRequest(self._next_call_id(), "discover_rule_files", {"repo_path": repo_path})]
            return LLMResponse(
                response_id="demo-fixed-001",
                model=self.model,
                provider_name=self.provider_name,
                content="",
                tool_calls=tc,
                finish_reason="tool_calls",
                input_tokens=input_tokens,
                output_tokens=estimate_tokens(json.dumps([tc[0].__dict__])),
                reasoning="Discovering rule files once before running batched structured audits.",
            )

        discovered = next((r["result"] for r in tool_results if r["name"] == "discover_rule_files"), {})
        rule_files = discovered.get("rule_files", [])

        if step_index == 1:
            calls = [
                ToolCallRequest(self._next_call_id(), "verify_referenced_paths", {"repo_path": repo_path, "rule_files": rule_files}),
                ToolCallRequest(self._next_call_id(), "verify_package_scripts", {"repo_path": repo_path, "rule_files": rule_files}),
                ToolCallRequest(self._next_call_id(), "detect_rule_conflicts", {"repo_path": repo_path, "rule_files": rule_files}),
            ]
            return LLMResponse(
                response_id="demo-fixed-002",
                model=self.model,
                provider_name=self.provider_name,
                content="",
                tool_calls=calls,
                finish_reason="tool_calls",
                input_tokens=input_tokens,
                output_tokens=estimate_tokens(json.dumps([c.__dict__ for c in calls])),
                reasoning="Running structured path, script, and conflict checks directly without blind file-read retries.",
            )

        report = self._build_audit_report(tool_results)
        return LLMResponse(
            response_id="demo-fixed-003",
            model=self.model,
            provider_name=self.provider_name,
            content=report,
            finish_reason="stop",
            input_tokens=input_tokens,
            output_tokens=estimate_tokens(report),
            reasoning="Synthesizing concise remediation report from structured audit results.",
        )

    def _build_audit_report(self, tool_results: list[dict[str, Any]]) -> str:
        paths = next((r["result"] for r in tool_results if r["name"] == "verify_referenced_paths"), {})
        scripts = next((r["result"] for r in tool_results if r["name"] == "verify_package_scripts"), {})
        conflicts = next((r["result"] for r in tool_results if r["name"] == "detect_rule_conflicts"), {})

        lines = ["## RuleGuard Audit Report", ""]
        missing_paths = paths.get("missing_paths", [])
        lines.append(f"### 1. Stale / Missing Referenced Paths ({len(missing_paths)})")
        for item in missing_paths:
            hint = f" -> nearest match: `{item['nearest_match']}`" if item.get("nearest_match") else " -> no match found"
            lines.append(f"- `{item['source']}`: missing `{item['path']}`{hint}")

        missing_scripts = scripts.get("missing_scripts", [])
        lines.append("")
        lines.append(f"### 2. Missing Package Scripts ({len(missing_scripts)})")
        for item in missing_scripts:
            lines.append(f"- `{item['source']}`: script `{item['script']}` not in `package.json`")

        conflict_list = conflicts.get("conflicts", [])
        lines.append("")
        lines.append(f"### 3. Cross-File Rule Conflicts ({len(conflict_list)})")
        for item in conflict_list:
            lines.append(f"- [{item['severity'].upper()}] {item['summary']} ({json.dumps(item['files'])})")

        return "\n".join(lines)

    def _build_followup_answer(self, tool_results: list[dict[str, Any]]) -> str:
        return (
            "### Prioritized Fix Order\n"
            "1. **High - Resolve package manager conflict**: standardize `.cursorrules`, `AGENTS.md`, and `CLAUDE.md` on `pnpm` (remove `npm ci` from `.cursorrules`).\n"
            "2. **High - Fix broken CI/test commands**: replace `npm run lint:strict`, `npm run typecheck:ci`, and `pytest tests/legacy/` with existing commands (`npm run lint`, `npm run build`, `pytest tests/`).\n"
            "3. **Medium - Update stale file paths**: point `src/legacy/auth.py` -> `src/auth.py`, `docs/architecture_v1.md` -> `docs/architecture.md`, and remove deleted `scripts/deploy_v1.sh`.\n"
            "4. **Medium - Align indentation**: pick 2 spaces or tabs consistently between `AGENTS.md` and `.cursorrules`."
        )
