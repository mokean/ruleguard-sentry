"""RuleGuard multi-step tool-calling agent instrumented with Sentry Agent Tracing."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ruleguard import telemetry, tools
from ruleguard.providers import DeterministicDemoProvider, LLMResponse, OpenAICompatibleProvider

SYSTEM_INSTRUCTIONS = (
    "You are RuleGuard, an engineering audit agent that inspects AGENTS.md, CLAUDE.md, "
    "and .cursorrules against a live repository to find broken file paths, missing scripts, "
    "and contradictory rules. Use the provided tools and produce a concise, actionable report."
)


@dataclass
class RunMetrics:
    mode: str
    provider: str
    model: str
    conversation_id: str
    llm_calls: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    cache_hits: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    duration_ms: float = 0.0
    final_report: str = ""
    followup_response: str | None = None
    turns: int = 1
    errors_seen: list[str] = field(default_factory=list)


class RuleGuardAgent:
    """Multi-step agent that audits coding-agent rule files with Sentry Agent Tracing."""

    def __init__(
        self,
        provider: DeterministicDemoProvider | OpenAICompatibleProvider | None = None,
        mode: str = "fixed",
        agent_name: str = "RuleGuard",
        max_steps: int = 8,
    ) -> None:
        if mode not in {"buggy", "fixed"}:
            raise ValueError("mode must be 'buggy' or 'fixed'")
        self.provider = provider or DeterministicDemoProvider()
        self.mode = mode
        self.agent_name = f"{agent_name} ({mode})"
        self.max_steps = max_steps
        self._tool_registry = {
            "discover_rule_files": tools.discover_rule_files,
            "read_repo_file": tools.read_repo_file,
            "verify_referenced_paths": tools.verify_referenced_paths,
            "verify_package_scripts": tools.verify_package_scripts,
            "detect_rule_conflicts": tools.detect_rule_conflicts,
        }
        self._tool_descriptions = {t["name"]: t["description"] for t in tools.TOOL_DEFINITIONS}

    def run_audit(
        self,
        repo_path: str,
        conversation_id: str | None = None,
        follow_up_question: str | None = None,
    ) -> RunMetrics:
        conv_id = conversation_id or f"ruleguard-{self.mode}-{uuid.uuid4().hex[:8]}"
        t0 = time.perf_counter()
        metrics = RunMetrics(
            mode=self.mode,
            provider=self.provider.provider_name,
            model=self.provider.model,
            conversation_id=conv_id,
        )

        initial_prompt = (
            f"Audit all coding-agent rule files in this repository for stale paths, "
            f"missing scripts, and conflicting instructions.\nRepository path: {repo_path}"
        )
        messages: list[dict[str, Any]] = [
            {"role": "user", "parts": [{"type": "text", "content": initial_prompt}]}
        ]

        tool_cache: dict[str, Any] = {}

        with telemetry.conversation_scope(conv_id):
            metrics.final_report = self._execute_turn(
                messages=messages,
                metrics=metrics,
                tool_cache=tool_cache,
                conversation_id=conv_id,
            )

            if follow_up_question:
                metrics.turns += 1
                messages.append(
                    {"role": "user", "parts": [{"type": "text", "content": follow_up_question}]}
                )
                metrics.followup_response = self._execute_turn(
                    messages=messages,
                    metrics=metrics,
                    tool_cache=tool_cache,
                    conversation_id=conv_id,
                )

        metrics.duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return metrics

    def _execute_turn(
        self,
        messages: list[dict[str, Any]],
        metrics: RunMetrics,
        tool_cache: dict[str, Any],
        conversation_id: str,
    ) -> str:
        final_text = ""
        turn_input_snapshot = list(messages)

        with telemetry.invoke_agent_span(
            agent_name=self.agent_name,
            input_messages=turn_input_snapshot,
            system_instructions=SYSTEM_INSTRUCTIONS,
            tool_definitions=tools.TOOL_DEFINITIONS,
            conversation_id=conversation_id,
        ) as agent_span:
            turn_in_tokens = 0
            turn_out_tokens = 0

            for step_index in range(self.max_steps):
                # 1. Model call span — ended BEFORE executing any requested tools
                with telemetry.chat_span(
                    provider_name=self.provider.provider_name,
                    request_model=self.provider.model,
                    agent_name=self.agent_name,
                    input_messages=messages,
                    system_instructions=SYSTEM_INSTRUCTIONS,
                    tool_definitions=tools.TOOL_DEFINITIONS,
                    conversation_id=conversation_id,
                ) as cspan:
                    llm_resp: LLMResponse = self.provider.complete(
                        system_instructions=SYSTEM_INSTRUCTIONS,
                        messages=messages,
                        tools=tools.TOOL_DEFINITIONS,
                        step_index=step_index,
                        mode=self.mode,
                    )
                    metrics.llm_calls += 1
                    metrics.total_input_tokens += llm_resp.input_tokens
                    metrics.total_output_tokens += llm_resp.output_tokens
                    turn_in_tokens += llm_resp.input_tokens
                    turn_out_tokens += llm_resp.output_tokens

                    out_parts: list[dict[str, Any]] = []
                    if llm_resp.reasoning:
                        out_parts.append({"type": "reasoning", "content": llm_resp.reasoning})
                    if llm_resp.content:
                        out_parts.append({"type": "text", "content": llm_resp.content})
                    for tc in llm_resp.tool_calls:
                        out_parts.append(
                            {
                                "type": "tool_call",
                                "id": tc.id,
                                "name": tc.name,
                                "arguments": tc.arguments,
                            }
                        )
                    assistant_msg = {"role": "assistant", "parts": out_parts}

                    cspan.set_attribute("gen_ai.response.model", llm_resp.model)
                    cspan.set_attribute("gen_ai.response.id", llm_resp.response_id)
                    cspan.set_attribute("gen_ai.output.messages", json.dumps([assistant_msg]))
                    cspan.set_attribute(
                        "gen_ai.response.finish_reasons", json.dumps([llm_resp.finish_reason])
                    )
                    cspan.set_attribute("gen_ai.usage.input_tokens", llm_resp.input_tokens)
                    cspan.set_attribute("gen_ai.usage.output_tokens", llm_resp.output_tokens)
                    cspan.set_attribute(
                        "gen_ai.usage.total_tokens", llm_resp.input_tokens + llm_resp.output_tokens
                    )

                messages.append(assistant_msg)

                if not llm_resp.tool_calls:
                    final_text = llm_resp.content
                    break

                # 2. Execute each requested tool as a sibling gen_ai.execute_tool span
                for tc in llm_resp.tool_calls:
                    try:
                        tool_result = self._run_tool(
                            name=tc.name,
                            arguments=tc.arguments,
                            metrics=metrics,
                            tool_cache=tool_cache,
                            conversation_id=conversation_id,
                        )
                    except Exception as exc:
                        tool_result = {"error": type(exc).__name__, "message": str(exc)}

                    payload_for_history = (
                        self._compact_tool_result(tc.name, tool_result)
                        if self.mode == "fixed"
                        else tool_result
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "parts": [
                                {
                                    "type": "tool_call_response",
                                    "id": tc.id,
                                    "name": tc.name,
                                    "result": payload_for_history,
                                }
                            ],
                        }
                    )

            agent_span.set_attribute(
                "gen_ai.output.messages",
                json.dumps([{"role": "assistant", "parts": [{"type": "text", "content": final_text}]}]),
            )
            agent_span.set_attribute("gen_ai.usage.input_tokens", turn_in_tokens)
            agent_span.set_attribute("gen_ai.usage.output_tokens", turn_out_tokens)
            agent_span.set_attribute("gen_ai.usage.total_tokens", turn_in_tokens + turn_out_tokens)

        return final_text

    def _run_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        metrics: RunMetrics,
        tool_cache: dict[str, Any],
        conversation_id: str,
    ) -> Any:
        cache_key = f"{name}:{json.dumps(arguments, sort_keys=True)}"
        if self.mode == "fixed" and cache_key in tool_cache:
            metrics.cache_hits += 1
            return tool_cache[cache_key]

        fn = self._tool_registry.get(name)
        if fn is None:
            raise ValueError(f"Unknown tool: {name}")

        metrics.tool_calls += 1
        call_kwargs = dict(arguments)
        if name == "read_repo_file":
            call_kwargs["strict_raise"] = self.mode == "buggy"

        with telemetry.execute_tool_span(
            tool_name=name,
            tool_description=self._tool_descriptions.get(name, ""),
            arguments=arguments,
            agent_name=self.agent_name,
            conversation_id=conversation_id,
        ) as tspan:
            try:
                result = fn(**call_kwargs)
                tspan.set_attribute("gen_ai.tool.call.result", json.dumps(result))
                if self.mode == "fixed":
                    tool_cache[cache_key] = result
                return result
            except Exception as exc:
                metrics.tool_errors += 1
                metrics.errors_seen.append(f"{type(exc).__name__}: {exc}")
                raise

    def _compact_tool_result(self, tool_name: str, result: Any) -> Any:
        if tool_name == "read_repo_file" and isinstance(result, dict) and result.get("content"):
            text = result["content"]
            return {
                "path": result["path"],
                "exists": result["exists"],
                "line_count": result.get("line_count"),
                "preview": text[:240],
            }
        return result
