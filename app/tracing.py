import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import sentry_sdk
from pydantic import ValidationError
from sentry_sdk import logger as sentry_logger
from sentry_sdk import metrics
from sentry_sdk.traces import SpanStatus

from app import config
from app.consistency import Inconsistency
from app.domain import Report, Status

AGENT_NAME = "Tramo"
PROVIDER = "ollama"
CONTENT_CHARS = 4000
RESULT_CHARS = 300
NANOSECONDS_PER_MS = 1_000_000
TASKS = {
    "TopicList": "extract_topics",
    "AssessmentBatch": "assess_topics",
    "Recommendation": "write_recommendation",
}

_parent: ContextVar[Any] = ContextVar("tramo_trace_parent", default=None)


def task_name(schema: str) -> str:
    return TASKS.get(schema, schema)


def content_enabled() -> bool:
    return config.settings.trace_content


def messages(*turns: tuple[str, str]) -> str:
    parts = [{"role": role, "parts": [{"type": "text", "content": text[:CONTENT_CHARS]}]} for role, text in turns]
    return json.dumps(parts, ensure_ascii=False)


def parent_options() -> dict[str, Any]:
    parent = _parent.get()
    return {} if parent is None else {"parent_span": parent}


@contextmanager
def under(span: Any) -> Iterator[None]:
    token = _parent.set(span)
    try:
        yield
    finally:
        _parent.reset(token)


def fail(span: Any, error_type: str) -> None:
    span.status = SpanStatus.ERROR
    span.set_attribute("error.type", error_type)


@contextmanager
def agent_run(model: str, source_chars: int, target_chars: int) -> Iterator[Any]:
    span = sentry_sdk.start_span(
        name=f"invoke_agent {AGENT_NAME}",
        parent_span=None,
        active=False,
        attributes={
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.provider.name": PROVIDER,
            "gen_ai.request.model": model,
            "tramo.source_chars": source_chars,
            "tramo.target_chars": target_chars,
        },
    )
    request = f"Compare an origin program of {source_chars} characters with a destination program of {target_chars} characters."
    span.set_attribute("gen_ai.input.messages", messages(("user", request)))
    try:
        yield span
    except GeneratorExit:
        fail(span, "cancelled")
        raise
    except Exception as error:
        fail(span, type(error).__name__)
        raise
    finally:
        span.end()


def finish_agent(span: Any, report: Report, origin_topics: int, by_model: bool, warnings: int) -> None:
    counts = {status: sum(match.status is status for match in report.matches) for status in Status}
    summary = (
        f"Coverage {round(report.coverage * 100)}%, verdict {report.verdict.value}: "
        f"{counts[Status.covered]} covered, {counts[Status.partial]} partial, {counts[Status.missing]} without evidence."
    )
    span.set_attributes(
        {
            "tramo.origin_topics": origin_topics,
            "tramo.destination_topics": len(report.matches),
            "tramo.coverage": round(report.coverage, 4),
            "tramo.verdict": report.verdict.value,
            "tramo.extracted_by_model": by_model,
            "tramo.warnings": warnings,
            "tramo.covered": counts[Status.covered],
            "tramo.partial": counts[Status.partial],
            "tramo.missing": counts[Status.missing],
            "gen_ai.output.messages": messages(("assistant", summary)),
        }
    )
    metrics.distribution("tramo.analysis.coverage", report.coverage, attributes={"verdict": report.verdict.value})
    metrics.distribution("tramo.analysis.destination_topics", len(report.matches))


@contextmanager
def model_call(model: str, schema: str, system: str, user: str, num_ctx: int, attempt: int) -> Iterator[Any]:
    attributes = {
        "sentry.op": "gen_ai.chat",
        "gen_ai.operation.name": "chat",
        "gen_ai.agent.name": AGENT_NAME,
        "gen_ai.provider.name": PROVIDER,
        "gen_ai.request.model": model,
        "gen_ai.request.temperature": 0.0,
        "tramo.task": task_name(schema),
        "tramo.attempt": attempt,
        "tramo.num_ctx": num_ctx,
        "tramo.prompt_chars": len(system) + len(user),
    }
    if content_enabled():
        attributes["gen_ai.system_instructions"] = system[:CONTENT_CHARS]
        attributes["gen_ai.input.messages"] = messages(("user", user))
    with sentry_sdk.start_span(name=f"chat {model}", attributes=attributes, **parent_options()) as span:
        yield span


def milliseconds(value: int | None) -> float | None:
    return None if value is None else round(value / NANOSECONDS_PER_MS, 1)


def record_response(span: Any, response: Any, num_ctx: int, task: str) -> None:
    input_tokens = getattr(response, "prompt_eval_count", None)
    output_tokens = getattr(response, "eval_count", None)
    values = {
        "gen_ai.response.model": getattr(response, "model", None),
        "gen_ai.usage.input_tokens": input_tokens,
        "gen_ai.usage.output_tokens": output_tokens,
        "tramo.load_ms": milliseconds(getattr(response, "load_duration", None)),
        "tramo.prompt_eval_ms": milliseconds(getattr(response, "prompt_eval_duration", None)),
        "tramo.eval_ms": milliseconds(getattr(response, "eval_duration", None)),
    }
    if input_tokens is not None and output_tokens is not None:
        values["gen_ai.usage.total_tokens"] = input_tokens + output_tokens
    if input_tokens is not None:
        values["tramo.context_used"] = round(input_tokens / num_ctx, 3)
    done_reason = getattr(response, "done_reason", None)
    if done_reason:
        values["gen_ai.response.finish_reasons"] = json.dumps([done_reason])
    if content_enabled():
        values["gen_ai.output.messages"] = messages(("assistant", response.message.content))
    span.set_attributes({key: value for key, value in values.items() if value is not None})
    tags = {"task": task, "model": values["gen_ai.response.model"] or "unknown"}
    if output_tokens is not None:
        metrics.distribution("tramo.model.output_tokens", output_tokens, attributes=tags)
    if input_tokens is not None:
        metrics.distribution("tramo.model.input_tokens", input_tokens, attributes=tags)
    if values["tramo.eval_ms"] is not None:
        metrics.distribution("tramo.model.generation_time", values["tramo.eval_ms"], unit="millisecond", attributes=tags)


def invalid_reason(error: Exception) -> str:
    if isinstance(error, ValidationError) and not content_enabled():
        return ", ".join(sorted({item["type"] for item in error.errors()}))
    return str(error)[:RESULT_CHARS]


def mark_invalid(span: Any, error: Exception, task: str) -> None:
    fail(span, "invalid_output")
    span.set_attribute("tramo.invalid_reason", invalid_reason(error))
    metrics.count("tramo.model.invalid_output", 1, attributes={"task": task})
    sentry_logger.warning("Model returned an invalid answer for {task}", task=task)


@contextmanager
def tool_call(name: str, arguments: str) -> Iterator[Any]:
    attributes = {
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.agent.name": AGENT_NAME,
        "gen_ai.tool.name": name,
        "gen_ai.tool.call.arguments": arguments[:RESULT_CHARS],
    }
    with sentry_sdk.start_span(name=f"execute_tool {name}", attributes=attributes, **parent_options()) as span:
        yield span


def tool_result(span: Any, result: str) -> None:
    span.set_attribute("gen_ai.tool.call.result", result[:RESULT_CHARS])


def record_review_flags(agent: Any, tool: Any, flagged: list[Inconsistency]) -> None:
    by_status = {status: sum(item.status is status for item in flagged) for status in (Status.missing, Status.covered)}
    agent.set_attributes(
        {
            "tramo.review_flags_missing": by_status[Status.missing],
            "tramo.review_flags_covered": by_status[Status.covered],
        }
    )
    numbers = ", ".join(str(item.number) for item in flagged)
    tool_result(tool, f"{len(flagged)} topics to review" + (f": {numbers}" if flagged else ""))
    for status, total in by_status.items():
        metrics.count("tramo.analysis.review_flags", total, attributes={"status": status.value})
    for item in flagged:
        details: dict[str, Any] = {"topic_number": item.number, "status": item.status.value}
        if content_enabled():
            details["topic"] = item.topic
            details["reason"] = item.reason
        sentry_logger.warning(
            "Topic {topic_number} needs review: its reason describes a partial match but it was marked {status}",
            **details,
        )