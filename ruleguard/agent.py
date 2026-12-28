"""RuleGuard multi-step tool-calling agent instrumented with Sentry Agent Tracing."""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

from ruleguard import telemetry, tools
from ruleguard.providers import DeterministicDemoProvider, LLMResponse, OpenAICompatibleProvider

SYSTEM_INSTRUCTIONS = (
    "You are RuleGuard, an engineering audit agent that inspects AGENTS.md, CLAUDE.md, "
    "and .cursorrules against a live repository to find broken file paths, missing scripts, "
    "and contradictory rules. Use the provided tools and produce a concise, actionable report."
)

GROUNDED_SYSTEM_INSTRUCTIONS = (
    "You are RuleGuard, an engineering audit agent that inspects coding-agent rule files "
    "against a live repository.\n"
    "Strict workflow:\n"
    "1. Call discover_rule_files FIRST and wait for its result before calling any other tool.\n"
    "2. Pass ONLY the exact rule_files list returned by discover_rule_files to "
    "verify_referenced_paths, verify_package_scripts, and detect_rule_conflicts.\n"
    "3. NEVER invent or mention rule files that were not discovered (for example, do not mention "
    ".cursorrules if it is not in discover_rule_files).\n"
    "4. Report ONLY verified facts from tool outputs. If a script is already in valid_scripts, "
    "never recommend adding it. Keep your answer concise and actionable.\n"
    "5. Path counts: quote path_count_summary exactly as returned by verify_referenced_paths. "
    "valid_path_count is the number of paths that exist, NOT the total checked. Never write "
    "'N out of N paths are valid' unless missing_path_count is 0.\n"
    "6. Paths listed in generated_or_gitignored_paths or build_artifact_paths are generated or "
    "gitignored outputs that are absent from a fresh checkout. They are NOT stale or missing: "
    "never recommend adding or committing them. Only missing_paths are stale.\n"
    "7. If missing_path_count, missing_script_count, and conflict_count are all 0, say that no "
    "fixes are required. Never say everything is valid while also reporting a problem."
)


def _compact_tool_result_for_llm(tool_name: str, result: Any) -> Any:
    """Keep full missing/conflict details while summarizing large valid lists to save context tokens."""
    if not isinstance(result, dict):
        return result
    if tool_name == "verify_referenced_paths":
        valid_n = len(result.get("valid_paths", []))
        build_n = len(result.get("build_artifact_paths", []))
        generated = result.get("generated_or_gitignored_paths", [])
        missing = result.get("missing_paths", [])
        total = result.get("total_checked_paths", valid_n + build_n + len(generated) + len(missing))
        summary = (
            f"{valid_n} of {total} checked paths exist on disk; "
            f"{len(generated) + build_n} are absent generated or gitignored outputs (not stale); "
            f"{len(missing)} are stale (missing)"
        )
        return {
            "checked_rule_files": result.get("checked_rule_files", []),
            "symlinks_deduped": result.get("symlinks_deduped", []),
            "path_count_summary": summary,
            "total_checked_paths": total,
            "valid_path_count": valid_n,
            "generated_or_gitignored_count": len(generated) + build_n,
            "generated_or_gitignored_paths": [
                {"path": g.get("path"), "source": g.get("source")}
                for g in generated[:10]
            ]
            + [
                {"path": g.get("path"), "source": g.get("source")}
                for g in result.get("build_artifact_paths", [])[:10]
            ],
            "missing_path_count": len(missing),
            "missing_paths": missing[:10],
        }
    if tool_name == "verify_package_scripts":
        return {
            "checked_rule_files": result.get("checked_rule_files", []),
            "symlinks_deduped": result.get("symlinks_deduped", []),
            "has_package_json": result.get("has_package_json", False),
            "available_script_count": len(result.get("available_scripts", [])),
            "valid_script_count": len(result.get("valid_scripts", [])),
            "missing_script_count": len(result.get("missing_scripts", [])),
            "missing_scripts": result.get("missing_scripts", []),
        }
    return result


def _detect_hallucinated_rule_files(text: str, allowed_names: set[str]) -> list[str]:
    """Detect well-known rule filenames cited in the final report that were never discovered."""
    if not text:
        return []
    found: list[str] = []
    for candidate in tools.RULE_FILE_CANDIDATES:
        base = candidate.split("/")[-1]
        if candidate in allowed_names or base in allowed_names:
            continue
        pattern = re.escape(base)
        if re.search(rf"(?<![A-Za-z0-9_.-]){pattern}(?![A-Za-z0-9_.-])", text):
            found.append(base)
    return sorted(set(found))

FINDINGS_HEADER = "--- Verified findings (generated by the RuleGuard harness from tool results) ---"


def build_verified_findings(tool_results: dict[str, Any], metrics: "RunMetrics") -> str:
    """Deterministic findings block built only from tool outputs, appended to every model answer."""
    lines = [FINDINGS_HEADER]
    disc = tool_results.get("discover_rule_files")
    if isinstance(disc, dict):
        lines.append("Rule files audited: " + (", ".join(disc.get("rule_files", [])) or "none"))
        syms = disc.get("symlinks", [])
        if syms:
            lines.append(
                "Symlinks deduplicated: "
                + ", ".join(f"{x['path']} -> {x['target']}" for x in syms)
            )
    paths = tool_results.get("verify_referenced_paths")
    if isinstance(paths, dict):
        valid_n = len(paths.get("valid_paths", []))
        build = paths.get("build_artifact_paths", [])
        generated = paths.get("generated_or_gitignored_paths", [])
        missing = paths.get("missing_paths", [])
        total = paths.get("total_checked_paths", valid_n + len(build) + len(generated) + len(missing))
        lines.append(
            f"Referenced paths: {valid_n} of {total} checked paths exist on disk; "
            f"{len(generated) + len(build)} absent generated/gitignored outputs (not stale); "
            f"{len(missing)} stale (missing)."
        )
        for g in (generated + build)[:10]:
            near = g.get("nearest_match")
            # Only show a nearest match when it has the same file name; stem-based guesses
            # such as dist/index.mjs -> index.mdx are misleading.
            same_name = bool(near) and Path(near).name == Path(g["path"].rstrip("/")).name
            suffix = f" (same-name file in repo: {near})" if same_name else ""
            lines.append(f"  - generated/gitignored, not stale: {g['path']} in {g['source']}{suffix}")
        for mpath in missing[:10]:
            near = mpath.get("nearest_match")
            suffix = f" (nearest match: {near})" if near else ""
            lines.append(f"  - stale: {mpath['path']} in {mpath['source']}{suffix}")
    scripts = tool_results.get("verify_package_scripts")
    if isinstance(scripts, dict):
        valid_s = scripts.get("valid_scripts", [])
        missing_s = scripts.get("missing_scripts", [])
        lines.append(
            f"Referenced scripts: {len(valid_s)} of {len(valid_s) + len(missing_s)} exist in package.json."
        )
        for mscript in missing_s[:10]:
            lines.append(f"  - missing script: {mscript.get('script')} in {mscript.get('source')}")
    conflicts = tool_results.get("detect_rule_conflicts")
    if isinstance(conflicts, dict):
        cl = conflicts.get("conflicts", [])
        lines.append(f"Conflicting instructions: {len(cl)}.")
        for c in cl[:10]:
            lines.append(f"  - {c.get('summary')}")
    problems = 0
    if isinstance(paths, dict):
        problems += len(paths.get("missing_paths", []))
    if isinstance(scripts, dict):
        problems += len(scripts.get("missing_scripts", []))
    if isinstance(conflicts, dict):
        problems += len(conflicts.get("conflicts", []))
    checked_tools = [k for k in ("verify_referenced_paths", "verify_package_scripts", "detect_rule_conflicts") if isinstance(tool_results.get(k), dict)]
    if len(checked_tools) < 3:
        lines.append(
            "Checks completed: " + (", ".join(checked_tools) or "none")
            + ". Not every check ran, so this audit is incomplete."
        )
    elif problems == 0:
        lines.append("No stale paths, missing scripts, or conflicting instructions were found.")
    else:
        lines.append(f"Actionable problems found: {problems}.")
    if metrics.hallucinated_files:
        lines.append(
            "Grounding check: the model text cites rule files that were not discovered: "
            + ", ".join(metrics.hallucinated_files)
        )
    return "\n".join(lines)


def _tool_progress_line(tool_name: str, result: Any) -> str:
    if not isinstance(result, dict):
        return f"  -> {tool_name}: done"
    if tool_name == "discover_rule_files":
        syms = result.get("symlinks", [])
        extra = (
            "; symlink deduplicated: " + ", ".join(f"{x['path']} -> {x['target']}" for x in syms)
            if syms
            else ""
        )
        return f"  -> found {len(result.get('rule_files', []))} rule files: " + ", ".join(result.get("rule_files", [])) + extra
    if tool_name == "verify_referenced_paths":
        c = _compact_tool_result_for_llm(tool_name, result)
        return f"  -> paths: {c['path_count_summary']}"
    if tool_name == "verify_package_scripts":
        v = len(result.get("valid_scripts", []))
        m = len(result.get("missing_scripts", []))
        return f"  -> scripts: {v} of {v + m} referenced scripts exist in package.json"
    if tool_name == "detect_rule_conflicts":
        return f"  -> conflicts: {len(result.get('conflicts', []))} found"
    return f"  -> {tool_name}: done"


@dataclass
class RunMetrics:
    mode: str
    provider: str
    model: str
    conversation_id: str
    trace_ids: list[str] = field(default_factory=list)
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
    discovered_rule_files: list[str] = field(default_factory=list)
    symlinks_deduped: list[dict[str, str]] = field(default_factory=list)
    hallucinated_files: list[str] = field(default_factory=list)
    grounding_passed: bool = True
    verified_findings: str = ""


class RuleGuardAgent:
    """Multi-step agent that audits coding-agent rule files with Sentry Agent Tracing."""

    def __init__(
        self,
        provider: DeterministicDemoProvider | OpenAICompatibleProvider | None = None,
        mode: str = "fixed",
        agent_name: str = "RuleGuard",
        max_steps: int = 8,
        bind_repo_path: bool | None = None,
        progress: Any = None,
    ) -> None:
        if mode not in {"buggy", "fixed"}:
            raise ValueError("mode must be 'buggy' or 'fixed'")
        self.provider = provider or DeterministicDemoProvider()
        self.mode = mode
        # Keep the agent name clean in Sentry; the mode is recorded separately as ruleguard.mode.
        self.agent_name = agent_name
        self.max_steps = max_steps
        # Automatically bind repo_path in the harness for real OpenAI-compatible models in fixed mode
        if bind_repo_path is None:
            self.bind_repo_path = isinstance(self.provider, OpenAICompatibleProvider) and mode == "fixed"
        else:
            self.bind_repo_path = bind_repo_path

        self._tool_defs = tools.BOUND_TOOL_DEFINITIONS if self.bind_repo_path else tools.TOOL_DEFINITIONS
        self._system_instructions = (
            GROUNDED_SYSTEM_INSTRUCTIONS if self.bind_repo_path else SYSTEM_INSTRUCTIONS
        )
        self._tool_registry = {
            "discover_rule_files": tools.discover_rule_files,
            "read_repo_file": tools.read_repo_file,
            "verify_referenced_paths": tools.verify_referenced_paths,
            "verify_package_scripts": tools.verify_package_scripts,
            "detect_rule_conflicts": tools.detect_rule_conflicts,
        }
        self._tool_descriptions = {t["name"]: t["description"] for t in self._tool_defs}
        self.progress = progress
        self._turn_index = 0
        self._tool_results: dict[str, Any] = {}

    def _emit(self, line: str) -> None:
        if self.progress is not None:
            self.progress(line)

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

        if self.bind_repo_path:
            initial_prompt = (
                "Audit all coding-agent rule files in the bound repository for stale paths, "
                "missing scripts, and conflicting instructions. Start by calling discover_rule_files."
            )
        else:
            initial_prompt = (
                f"Audit all coding-agent rule files in this repository for stale paths, "
                f"missing scripts, and conflicting instructions.\nRepository path: {repo_path}"
            )
        messages: list[dict[str, Any]] = [
            {"role": "user", "parts": [{"type": "text", "content": initial_prompt}]}
        ]

        tool_cache: dict[str, Any] = {}
        self._tool_results = {}

        with telemetry.conversation_scope(conv_id):
            self._turn_index = 1
            self._emit(f"[turn 1] audit of {repo_path}")
            metrics.final_report = self._execute_turn(
                repo_path=repo_path,
                messages=messages,
                metrics=metrics,
                tool_cache=tool_cache,
                conversation_id=conv_id,
            )

            if follow_up_question:
                metrics.turns += 1
                if self.bind_repo_path and self._tool_results:
                    # Give the follow-up turn the harness findings so a small model does not
                    # invent fixes that contradict the tool results.
                    reminder = (
                        build_verified_findings(self._tool_results, metrics)
                        + "\nBase your answer only on these verified findings. If no stale paths, "
                        "missing scripts, or conflicting instructions were found, say that no fixes "
                        "are required. Generated or gitignored outputs are not problems and must "
                        "not be added or committed."
                    )
                    messages.append({"role": "user", "parts": [{"type": "text", "content": reminder}]})
                self._turn_index = 2
                self._emit(f"\n[turn 2] follow-up: {follow_up_question}")
                messages.append(
                    {"role": "user", "parts": [{"type": "text", "content": follow_up_question}]}
                )
                metrics.followup_response = self._execute_turn(
                    repo_path=repo_path,
                    messages=messages,
                    metrics=metrics,
                    tool_cache=tool_cache,
                    conversation_id=conv_id,
                )

        metrics.duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return metrics

    def _execute_turn(
        self,
        repo_path: str,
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
            system_instructions=self._system_instructions,
            tool_definitions=self._tool_defs,
            conversation_id=conversation_id,
        ) as agent_span:
            tid = getattr(agent_span, "trace_id", None)
            if tid and tid not in metrics.trace_ids:
                metrics.trace_ids.append(tid)

            turn_in_tokens = 0
            turn_out_tokens = 0

            for step_index in range(self.max_steps):
                self._emit(
                    f"[turn {self._turn_index}] model call {step_index + 1}: asking {self.provider.model}..."
                )
                step_t0 = time.perf_counter()
                with telemetry.chat_span(
                    provider_name=self.provider.provider_name,
                    request_model=self.provider.model,
                    agent_name=self.agent_name,
                    input_messages=messages,
                    system_instructions=self._system_instructions,
                    tool_definitions=self._tool_defs,
                    conversation_id=conversation_id,
                ) as cspan:
                    llm_resp: LLMResponse = self.provider.complete(
                        system_instructions=self._system_instructions,
                        messages=messages,
                        tools=self._tool_defs,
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
                step_s = time.perf_counter() - step_t0

                if not llm_resp.tool_calls:
                    final_text = llm_resp.content
                    self._emit(
                        f"[turn {self._turn_index}] model answered ({step_s:.1f}s, "
                        f"{llm_resp.output_tokens} output tokens):"
                    )
                    self._emit(final_text)
                    break
                self._emit(
                    f"[turn {self._turn_index}] model requested {len(llm_resp.tool_calls)} tool call(s) "
                    f"({step_s:.1f}s)"
                )

                tool_response_parts: list[dict[str, Any]] = []
                for tc in llm_resp.tool_calls:
                    metrics.tool_calls += 1
                    exec_args = dict(tc.arguments)
                    shown_args = {k: v for k, v in tc.arguments.items()}
                    self._emit(f"  tool {tc.name}({json.dumps(shown_args) if shown_args else ''})")
                    if self.bind_repo_path:
                        exec_args["repo_path"] = repo_path

                    cache_key = f"{tc.name}:{json.dumps(exec_args, sort_keys=True)}"
                    description = self._tool_descriptions.get(tc.name, "")

                    with telemetry.execute_tool_span(
                        tool_name=tc.name,
                        tool_description=description,
                        arguments=exec_args,
                        agent_name=self.agent_name,
                        conversation_id=conversation_id,
                    ) as tspan:
                        try:
                            if self.mode == "fixed" and cache_key in tool_cache:
                                result = tool_cache[cache_key]
                                metrics.cache_hits += 1
                                tspan.set_attribute("ruleguard.cache_hit", True)
                            else:
                                fn = self._tool_registry.get(tc.name)
                                if fn is None:
                                    raise ValueError(f"Unknown tool: {tc.name}")
                                call_kwargs = dict(exec_args)
                                if tc.name == "read_repo_file":
                                    call_kwargs["strict_raise"] = self.mode == "buggy"
                                result = fn(**call_kwargs)
                                if self.mode == "fixed":
                                    tool_cache[cache_key] = result
                                tspan.set_attribute("ruleguard.cache_hit", False)
                            if isinstance(result, dict) and "error" not in result:
                                self._tool_results[tc.name] = result

                            if isinstance(result, dict):
                                if tc.name == "discover_rule_files":
                                    metrics.discovered_rule_files = list(result.get("rule_files", []))
                                    metrics.symlinks_deduped = list(result.get("symlinks", []))
                                    tspan.set_attribute(
                                        "ruleguard.discovered_count", len(metrics.discovered_rule_files)
                                    )
                                    tspan.set_attribute(
                                        "ruleguard.symlinks_deduped", len(metrics.symlinks_deduped)
                                    )
                                if "checked_rule_files" in result:
                                    checked_n = len(result["checked_rule_files"])
                                    tspan.set_attribute("ruleguard.tool.checked_rule_files_count", checked_n)
                                    tspan.set_attribute("ruleguard.tool.silent_empty_result", checked_n == 0)

                            if self.progress is not None:
                                self._emit(_tool_progress_line(tc.name, result))
                            llm_result = (
                                _compact_tool_result_for_llm(tc.name, result)
                                if self.bind_repo_path
                                else result
                            )
                            tspan.set_attribute("gen_ai.tool.call.result", json.dumps(llm_result))
                            tool_response_parts.append(
                                {
                                    "type": "tool_call_response",
                                    "id": tc.id,
                                    "name": tc.name,
                                    "result": llm_result,
                                }
                            )
                        except Exception as exc:
                            metrics.tool_errors += 1
                            err_name = type(exc).__name__
                            err_msg = f"{err_name}: {exc}"
                            metrics.errors_seen.append(err_msg)
                            tspan.status = "error"
                            tspan.set_attribute("error.type", err_name)
                            tspan.set_attribute("error.message", str(exc))
                            err_payload = {"error": err_name, "message": str(exc)}
                            tspan.set_attribute("gen_ai.tool.call.result", json.dumps(err_payload))
                            self._emit(f"  -> ERROR {err_msg}")
                            tool_response_parts.append(
                                {
                                    "type": "tool_call_response",
                                    "id": tc.id,
                                    "name": tc.name,
                                    "result": err_payload,
                                }
                            )

                messages.append({"role": "tool", "parts": tool_response_parts})

            # Grounding verification on the agent span
            allowed_names: set[str] = set()
            for f in metrics.discovered_rule_files:
                allowed_names.add(f)
                allowed_names.add(f.split("/")[-1])
            for s in metrics.symlinks_deduped:
                allowed_names.add(s["path"])
                allowed_names.add(s["path"].split("/")[-1])

            hallucinated = (
                _detect_hallucinated_rule_files(final_text, allowed_names)
                if metrics.discovered_rule_files
                else []
            )
            if hallucinated:
                for h in hallucinated:
                    if h not in metrics.hallucinated_files:
                        metrics.hallucinated_files.append(h)
                metrics.grounding_passed = False

            agent_span.set_attribute("ruleguard.grounding.passed", len(hallucinated) == 0)
            agent_span.set_attribute("ruleguard.grounding.hallucinated_files", json.dumps(hallucinated))
            agent_span.set_attribute("ruleguard.repo_path_bound", self.bind_repo_path)
            agent_span.set_attribute("ruleguard.mode", self.mode)

            # Append a deterministic findings block built from the tool results so the report
            # shown to users (and replayed in Sentry Conversations) cannot contradict them.
            if self.bind_repo_path and final_text:
                findings = build_verified_findings(self._tool_results, metrics)
                final_text = final_text.rstrip() + "\n\n" + findings
                if self._turn_index <= 1:
                    metrics.verified_findings = findings
                self._emit(findings)

            agent_span.set_attribute(
                "gen_ai.output.messages",
                json.dumps(
                    [{"role": "assistant", "parts": [{"type": "text", "content": final_text}]}]
                ),
            )
            agent_span.set_attribute("gen_ai.usage.input_tokens", turn_in_tokens)
            agent_span.set_attribute("gen_ai.usage.output_tokens", turn_out_tokens)
            agent_span.set_attribute("gen_ai.usage.total_tokens", turn_in_tokens + turn_out_tokens)

        return final_text
