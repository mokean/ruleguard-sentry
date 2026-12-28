"""CLI for RuleGuard — audit repos, compare buggy vs fixed telemetry, or capture local Sentry envelopes."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import sentry_sdk

from ruleguard.agent import RuleGuardAgent, RunMetrics
from ruleguard.providers import DeterministicDemoProvider, OpenAICompatibleProvider
from ruleguard.telemetry import LocalEnvelopeCollector, init_sentry


def _build_provider(provider_kind: str, model: str | None) -> Any:
    if provider_kind == "openai-compatible":
        return OpenAICompatibleProvider(model=model)
    return DeterministicDemoProvider(model=model or "demo-simulator")


def _metrics_dict(m: RunMetrics) -> dict[str, Any]:
    d = {
        "mode": m.mode,
        "provider": m.provider,
        "model": m.model,
        "conversation_id": m.conversation_id,
        "turns": m.turns,
        "llm_calls": m.llm_calls,
        "tool_calls": m.tool_calls,
        "tool_errors": m.tool_errors,
        "cache_hits": m.cache_hits,
        "total_input_tokens": m.total_input_tokens,
        "total_output_tokens": m.total_output_tokens,
        "total_tokens": m.total_input_tokens + m.total_output_tokens,
        "duration_ms": m.duration_ms,
        "trace_ids": m.trace_ids,
        "discovered_rule_files": m.discovered_rule_files,
        "symlinks_deduped": m.symlinks_deduped,
        "grounding_passed": m.grounding_passed,
        "hallucinated_files": m.hallucinated_files,
    }
    return d


def cmd_audit(args: argparse.Namespace) -> int:
    sentry_active = init_sentry()
    provider = _build_provider(args.provider, args.model)
    progress = None
    if not args.quiet:
        def progress(line: str) -> None:
            print(line, flush=True)
        print(
            f"RuleGuard audit | agent: {args.agent_name} | mode: {args.mode} | "
            f"provider: {getattr(provider, 'provider_name', args.provider)} | "
            f"model: {getattr(provider, 'model', '')}",
            flush=True,
        )
    agent = RuleGuardAgent(
        provider=provider, mode=args.mode, agent_name=args.agent_name, progress=progress
    )
    metrics = agent.run_audit(
        repo_path=args.repo_path,
        conversation_id=args.conversation_id,
        follow_up_question=args.follow_up,
    )
    if sentry_active:
        sentry_sdk.flush(timeout=5.0)

    if progress is None:
        print(metrics.final_report)
        if metrics.followup_response:
            print("\n--- Follow-up Turn ---")
            print(metrics.followup_response)
    print("\n--- Telemetry Summary ---")
    print(json.dumps({"sentry_enabled": sentry_active, **_metrics_dict(metrics)}, indent=2))
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    sentry_active = init_sentry()
    results = {}
    for mode in ("buggy", "fixed"):
        provider = _build_provider(args.provider, args.model)
        agent = RuleGuardAgent(provider=provider, mode=mode)
        m = agent.run_audit(
            repo_path=args.repo_path,
            follow_up_question=args.follow_up,
        )
        results[mode] = _metrics_dict(m)

    if sentry_active:
        sentry_sdk.flush(timeout=5.0)

    b, f = results["buggy"], results["fixed"]
    token_saved = b["total_tokens"] - f["total_tokens"]
    token_pct = round((token_saved / b["total_tokens"]) * 100, 1) if b["total_tokens"] else 0.0
    print(
        json.dumps(
            {
                "sentry_enabled": sentry_active,
                "buggy": b,
                "fixed": f,
                "delta": {
                    "llm_calls_reduced": b["llm_calls"] - f["llm_calls"],
                    "tool_calls_reduced": b["tool_calls"] - f["tool_calls"],
                    "tool_errors_eliminated": b["tool_errors"] - f["tool_errors"],
                    "tokens_saved": token_saved,
                    "tokens_saved_pct": token_pct,
                },
            },
            indent=2,
        )
    )
    return 0


def cmd_capture_envelope(args: argparse.Namespace) -> int:
    """Run both buggy and fixed modes against a local HTTP collector to prove real SDK envelopes."""
    followup = "Prioritize the top fixes as a follow-up checklist."
    runs: dict[str, Any] = {}

    for mode in ("buggy", "fixed"):
        collector = LocalEnvelopeCollector()
        local_dsn = collector.start()
        try:
            init_sentry(dsn=local_dsn, environment=f"local-envelope-proof-{mode}")
            provider = _build_provider(args.provider, args.model)
            agent = RuleGuardAgent(provider=provider, mode=mode)
            metrics = agent.run_audit(
                repo_path=args.repo_path,
                conversation_id=f"conv-ruleguard-{mode}-demo",
                follow_up_question=followup,
            )
            sentry_sdk.flush(timeout=5.0)
        finally:
            collector.stop()

        runs[mode] = {
            "metrics": _metrics_dict(metrics),
            "envelope_summary": collector.summarize_spans(),
            "captured_envelopes": collector.envelopes,
        }

    b_sum = runs["buggy"]["envelope_summary"]
    f_sum = runs["fixed"]["envelope_summary"]
    tokens_saved = b_sum["total_tokens"] - f_sum["total_tokens"]
    tokens_saved_pct = round((tokens_saved / b_sum["total_tokens"]) * 100, 1) if b_sum["total_tokens"] else 0.0

    proof = {
        "disclaimer": (
            "LOCAL SDK ENVELOPE CAPTURE PROOF — intercepted via local HTTP collector from "
            "the real sentry-sdk Python transport (NOT a Sentry cloud UI screenshot)."
        ),
        "sentry_sdk_version": sentry_sdk.VERSION,
        "repo_audited": str(Path(args.repo_path).resolve()),
        "comparison": {
            "buggy_spans": b_sum["total_spans"],
            "fixed_spans": f_sum["total_spans"],
            "buggy_tool_errors": b_sum["tool_error_count"],
            "fixed_tool_errors": f_sum["tool_error_count"],
            "buggy_total_tokens": b_sum["total_tokens"],
            "fixed_total_tokens": f_sum["total_tokens"],
            "tokens_saved": tokens_saved,
            "tokens_saved_pct": tokens_saved_pct,
        },
        "runs": runs,
    }

    out_path = Path(args.output)
    out_path.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    print(f"Wrote local Sentry envelope proof to {out_path} ({out_path.stat().st_size} bytes)")
    print(json.dumps(proof["comparison"], indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ruleguard",
        description="RuleGuard: AI agent that audits AGENTS.md / CLAUDE.md / .cursorrules with Sentry Agent Tracing.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_audit = sub.add_parser("audit", help="Run a single audit against a repository")
    p_audit.add_argument("repo_path", help="Path to repository to audit")
    p_audit.add_argument("--mode", choices=("buggy", "fixed"), default="fixed")
    p_audit.add_argument(
        "--provider",
        choices=("demo", "openai-compatible"),
        default=os.environ.get("RULEGUARD_PROVIDER", "demo"),
    )
    p_audit.add_argument("--model", default=os.environ.get("RULEGUARD_MODEL"))
    p_audit.add_argument("--conversation-id", default=None)
    p_audit.add_argument("--follow-up", default=None, help="Optional second turn in the same Sentry Conversation")
    p_audit.add_argument("--agent-name", default="RuleGuard", help="Agent name recorded in Sentry (gen_ai.agent.name)")
    p_audit.add_argument("--quiet", action="store_true", help="Only print the final report and telemetry summary")
    p_audit.set_defaults(func=cmd_audit)

    p_cmp = sub.add_parser("compare", help="Run buggy vs fixed modes side-by-side")
    p_cmp.add_argument("repo_path", help="Path to repository to audit")
    p_cmp.add_argument(
        "--provider",
        choices=("demo", "openai-compatible"),
        default=os.environ.get("RULEGUARD_PROVIDER", "demo"),
    )
    p_cmp.add_argument("--model", default=os.environ.get("RULEGUARD_MODEL"))
    p_cmp.add_argument(
        "--follow-up",
        default="Prioritize the top fixes as a follow-up checklist.",
    )
    p_cmp.set_defaults(func=cmd_compare)

    p_cap = sub.add_parser(
        "capture-envelope",
        help="Capture real sentry-sdk HTTP envelopes locally (buggy vs fixed) and write proof JSON",
    )
    p_cap.add_argument("repo_path", help="Path to repository to audit")
    p_cap.add_argument("--output", default="capture_envelope_proof.json")
    p_cap.add_argument(
        "--provider",
        choices=("demo", "openai-compatible"),
        default="demo",
    )
    p_cap.add_argument("--model", default=None)
    p_cap.set_defaults(func=cmd_capture_envelope)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
