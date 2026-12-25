"""Sentry Agent Tracing (sentry-sdk 3.x) helpers and local HTTP envelope collector.

Follows Sentry's Python 3.x Manual Instrumentation specification:
- Span hierarchy: gen_ai.invoke_agent -> sibling gen_ai.chat and gen_ai.execute_tool spans
- Span ops via sentry.op + gen_ai.operation.name
- Structured {role, parts} gen_ai.input.messages / gen_ai.output.messages
- Token usage via gen_ai.usage.input_tokens / gen_ai.usage.output_tokens / gen_ai.usage.total_tokens
- Multi-turn grouping via gen_ai.conversation.id on sentry_sdk.new_scope()
"""

from __future__ import annotations

import gzip
import http.server
import json
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

import sentry_sdk


def init_sentry(
    dsn: str | None = None,
    environment: str | None = None,
    traces_sample_rate: float = 1.0,
) -> bool:
    """Initialize Sentry Python SDK 3.x with Agent Tracing enabled."""
    resolved_dsn = dsn if dsn is not None else os.environ.get("SENTRY_DSN", "").strip()
    if not resolved_dsn:
        return False

    sentry_sdk.init(
        dsn=resolved_dsn,
        environment=environment or os.environ.get("SENTRY_ENVIRONMENT", "development"),
        traces_sample_rate=traces_sample_rate,
        data_collection={
            "gen_ai": {
                "inputs": True,
                "outputs": True,
            }
        },
    )
    return True


@contextmanager
def conversation_scope(conversation_id: str) -> Iterator[Any]:
    """Attach gen_ai.conversation.id to a Sentry scope so all child AI spans group in Conversations."""
    with sentry_sdk.new_scope() as scope:
        sentry_sdk.new_trace()
        scope.set_attribute("gen_ai.conversation.id", conversation_id)
        yield scope


@contextmanager
def invoke_agent_span(
    agent_name: str,
    input_messages: list[dict[str, Any]],
    system_instructions: str,
    tool_definitions: list[dict[str, Any]],
    pipeline_name: str = "ruleguard-audit-pipeline",
    conversation_id: str | None = None,
) -> Iterator[Any]:
    """Create a gen_ai.invoke_agent root span."""
    attrs: dict[str, Any] = {
        "sentry.op": "gen_ai.invoke_agent",
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": agent_name,
        "gen_ai.pipeline.name": pipeline_name,
        "gen_ai.system_instructions": system_instructions,
        "gen_ai.tool.definitions": json.dumps(tool_definitions),
        "gen_ai.input.messages": json.dumps(input_messages),
    }
    if conversation_id:
        attrs["gen_ai.conversation.id"] = conversation_id

    with sentry_sdk.start_span(name=f"invoke_agent {agent_name}", attributes=attrs) as span:
        yield span


@contextmanager
def chat_span(
    provider_name: str,
    request_model: str,
    agent_name: str,
    input_messages: list[dict[str, Any]],
    system_instructions: str,
    tool_definitions: list[dict[str, Any]],
    pipeline_name: str = "ruleguard-audit-pipeline",
    conversation_id: str | None = None,
) -> Iterator[Any]:
    """Create a gen_ai.chat span for a single LLM request."""
    attrs: dict[str, Any] = {
        "sentry.op": "gen_ai.chat",
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": provider_name,
        "gen_ai.request.model": request_model,
        "gen_ai.agent.name": agent_name,
        "gen_ai.pipeline.name": pipeline_name,
        "gen_ai.system_instructions": system_instructions,
        "gen_ai.tool.definitions": json.dumps(tool_definitions),
        "gen_ai.input.messages": json.dumps(input_messages),
    }
    if conversation_id:
        attrs["gen_ai.conversation.id"] = conversation_id

    with sentry_sdk.start_span(name=f"chat {request_model}", attributes=attrs) as span:
        yield span


@contextmanager
def execute_tool_span(
    tool_name: str,
    tool_description: str,
    arguments: dict[str, Any],
    agent_name: str,
    pipeline_name: str = "ruleguard-audit-pipeline",
    conversation_id: str | None = None,
) -> Iterator[Any]:
    """Create a gen_ai.execute_tool span. Marks span status='error' on exception."""
    attrs: dict[str, Any] = {
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.agent.name": agent_name,
        "gen_ai.pipeline.name": pipeline_name,
        "gen_ai.tool.name": tool_name,
        "gen_ai.tool.description": tool_description,
        "gen_ai.tool.call.arguments": json.dumps(arguments),
    }
    if conversation_id:
        attrs["gen_ai.conversation.id"] = conversation_id

    with sentry_sdk.start_span(name=f"execute_tool {tool_name}", attributes=attrs) as span:
        try:
            yield span
        except Exception as exc:
            span.status = "error"
            span.set_attribute("sentry.status.message", repr(exc))
            span.set_attribute("error.type", type(exc).__name__)
            raise


def parse_sentry_envelope(raw_text: str) -> dict[str, Any]:
    """Parse a Sentry NDJSON envelope into header + typed items."""
    lines = [line for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return {"envelope_header": {}, "items": []}

    envelope_header = json.loads(lines[0])
    items: list[dict[str, Any]] = []
    idx = 1
    while idx + 1 < len(lines):
        item_header = json.loads(lines[idx])
        payload_line = lines[idx + 1]
        try:
            payload = json.loads(payload_line)
        except json.JSONDecodeError:
            payload = payload_line
        items.append({"header": item_header, "payload": payload})
        idx += 2
    return {"envelope_header": envelope_header, "items": items}


@dataclass
class LocalEnvelopeCollector:
    """Zero-dependency local HTTP collector that intercepts real sentry-sdk envelopes."""

    envelopes: list[dict[str, Any]] = field(default_factory=list)
    _server: http.server.HTTPServer | None = None
    _thread: threading.Thread | None = None
    port: int = 0

    def start(self) -> str:
        collector = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                if self.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                decoded = raw.decode("utf-8", errors="replace")
                parsed = parse_sentry_envelope(decoded)
                collector.envelopes.append(
                    {
                        "path": self.path,
                        "byte_length": len(raw),
                        "envelope": parsed,
                    }
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"id":"local-collector-ok"}')

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://publickey@127.0.0.1:{self.port}/1"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def all_spans(self) -> list[dict[str, Any]]:
        """Extract all individual span objects from captured span.v2 envelopes."""
        spans: list[dict[str, Any]] = []
        for entry in self.envelopes:
            for item in entry["envelope"].get("items", []):
                if item.get("header", {}).get("type") == "span":
                    payload = item.get("payload", {})
                    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
                        spans.extend(payload["items"])
        return spans

    def summarize_spans(self) -> dict[str, Any]:
        """Summarize captured Sentry AI spans (counts, errors, tokens, conversations)."""
        spans = self.all_spans()
        by_op: dict[str, int] = {}
        tool_errors: list[dict[str, Any]] = []
        total_input_tokens = 0
        total_output_tokens = 0
        conversation_ids: set[str] = set()
        trace_ids: set[str] = set()

        for sp in spans:
            attrs = sp.get("attributes", {})
            op = attrs.get("sentry.op", {}).get("value", "unknown")
            by_op[op] = by_op.get(op, 0) + 1
            if sp.get("trace_id"):
                trace_ids.add(sp["trace_id"])
            conv = attrs.get("gen_ai.conversation.id", {}).get("value")
            if conv:
                conversation_ids.add(conv)
            if op == "gen_ai.chat":
                total_input_tokens += int(attrs.get("gen_ai.usage.input_tokens", {}).get("value", 0))
                total_output_tokens += int(attrs.get("gen_ai.usage.output_tokens", {}).get("value", 0))
            if op == "gen_ai.execute_tool" and sp.get("status") == "error":
                tool_errors.append(
                    {
                        "span_name": sp.get("name"),
                        "tool_name": attrs.get("gen_ai.tool.name", {}).get("value"),
                        "error_type": attrs.get("error.type", {}).get("value"),
                        "arguments": attrs.get("gen_ai.tool.call.arguments", {}).get("value"),
                    }
                )

        return {
            "sentry_sdk_version": sentry_sdk.VERSION,
            "envelope_count": len(self.envelopes),
            "trace_ids": sorted(trace_ids),
            "conversation_ids": sorted(conversation_ids),
            "total_spans": len(spans),
            "spans_by_op": by_op,
            "tool_error_count": len(tool_errors),
            "tool_errors": tool_errors,
            "total_input_tokens": total_input_tokens,
            "total_output_tokens": total_output_tokens,
            "total_tokens": total_input_tokens + total_output_tokens,
        }
