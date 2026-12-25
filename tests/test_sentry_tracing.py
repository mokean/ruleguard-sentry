"""End-to-end tests verifying real sentry-sdk 3.x Agent Tracing envelopes."""

from pathlib import Path
import sentry_sdk

from ruleguard.agent import RuleGuardAgent
from ruleguard.providers import DeterministicDemoProvider
from ruleguard.telemetry import LocalEnvelopeCollector, init_sentry

SAMPLE_REPO = str(Path(__file__).resolve().parents[1] / "fixtures" / "sample_repo")


def _run_with_collector(mode: str):
    collector = LocalEnvelopeCollector()
    dsn = collector.start()
    try:
        init_sentry(dsn=dsn, environment=f"test-{mode}")
        agent = RuleGuardAgent(provider=DeterministicDemoProvider(), mode=mode)
        metrics = agent.run_audit(
            repo_path=SAMPLE_REPO,
            conversation_id=f"test-conv-{mode}",
            follow_up_question="Prioritize the top fixes as a follow-up checklist.",
        )
        sentry_sdk.flush(timeout=5.0)
    finally:
        collector.stop()
    return metrics, collector.summarize_spans(), collector.all_spans()


def test_buggy_vs_fixed_sentry_envelopes():
    buggy_metrics, buggy_sum, buggy_spans = _run_with_collector("buggy")
    fixed_metrics, fixed_sum, fixed_spans = _run_with_collector("fixed")

    # Both emit real sentry-sdk 3.x streamed span envelopes with all 3 AI ops
    for summary in (buggy_sum, fixed_sum):
        assert summary["envelope_count"] >= 1
        assert summary["spans_by_op"].get("gen_ai.invoke_agent") == 2  # 2 turns in same conversation
        assert summary["spans_by_op"].get("gen_ai.chat", 0) >= 3
        assert summary["spans_by_op"].get("gen_ai.execute_tool", 0) >= 4
        assert summary["total_input_tokens"] > 0
        assert summary["total_output_tokens"] > 0

    # Conversation ID propagated to every AI span
    assert buggy_sum["conversation_ids"] == ["test-conv-buggy"]
    assert fixed_sum["conversation_ids"] == ["test-conv-fixed"]

    # Buggy mode reproduces real FileNotFoundError tool errors (6 = 3 paths x 2 attempts)
    assert buggy_metrics.tool_errors == 6
    assert buggy_sum["tool_error_count"] == 6
    assert all(e["error_type"] == "FileNotFoundError" for e in buggy_sum["tool_errors"])

    # Fixed mode eliminates all tool errors and dramatically cuts tokens & LLM calls
    assert fixed_metrics.tool_errors == 0
    assert fixed_sum["tool_error_count"] == 0
    assert fixed_sum["total_tokens"] < buggy_sum["total_tokens"]
    assert fixed_metrics.llm_calls < buggy_metrics.llm_calls
    assert fixed_metrics.tool_calls < buggy_metrics.tool_calls

    # Verify sibling hierarchy: chat & execute_tool spans parent to invoke_agent, not to each other
    agent_ids = {
        sp["span_id"]
        for sp in fixed_spans
        if sp.get("attributes", {}).get("sentry.op", {}).get("value") == "gen_ai.invoke_agent"
    }
    for sp in fixed_spans:
        op = sp.get("attributes", {}).get("sentry.op", {}).get("value")
        if op in {"gen_ai.chat", "gen_ai.execute_tool"}:
            assert sp.get("parent_span_id") in agent_ids
