import contextvars
import dataclasses
import json

import pytest
import sentry_sdk
from sentry_sdk.integrations._wsgi_common import _filter_headers
from sentry_sdk.transport import Transport

from app import config
from app.advisor import Advisor
from app.assessment import TopicAssessor
from app.llm import OllamaLLM
from app.policy import EquivalencePolicy
from app.service import EquivalenceService
from app.topics import TopicExtractor

ORIGIN = '{"topics": ["Bucles", "Arreglos"]}'
DESTINATION = '{"topics": ["Bucles y ciclos", "Arreglos y objetos"]}'
ASSESSMENT = json.dumps(
    {
        "assessments": [
            {"target_number": 1, "status": "cubierto", "source_numbers": [1], "reason": "Igual."},
            {"target_number": 2, "status": "parcial", "source_numbers": [2], "reason": "Parte."},
        ]
    }
)
RECOMMENDATION = '{"recommendation": "Revisar objetos."}'


class CapturingTransport(Transport):
    def __init__(self, options=None) -> None:
        super().__init__(options)
        self.spans: list[dict] = []
        self.logs: list[dict] = []
        self.metrics: list[dict] = []

    def capture_envelope(self, envelope) -> None:
        for item in envelope.items:
            if item.type == "span":
                self.spans += item.payload.json["items"]
            elif item.type == "log":
                self.logs += item.payload.json["items"]
            elif item.type == "trace_metric":
                self.metrics += item.payload.json["items"]


class OllamaReply:
    def __init__(self, content: str) -> None:
        self.message = type("Message", (), {"content": content})()
        self.model = "gemma4:e4b"
        self.prompt_eval_count = 3072
        self.eval_count = 120
        self.done_reason = "stop"
        self.load_duration = 2_000_000
        self.prompt_eval_duration = 5_000_000
        self.eval_duration = 9_000_000


class OllamaClient:
    def __init__(self, *replies: str) -> None:
        self._replies = list(replies)

    def chat(self, **request):
        return OllamaReply(self._replies.pop(0))


@pytest.fixture
def transport():
    capturing = CapturingTransport()
    sentry_sdk.init(dsn="https://key@o0.ingest.sentry.io/0", transport=capturing, traces_sample_rate=1.0)
    yield capturing
    sentry_sdk.get_client().close()
    sentry_sdk.init()


def run(*replies: str):
    llm = OllamaLLM(OllamaClient(*replies), "gemma4:e4b", 12288, 2)
    service = EquivalenceService(
        TopicExtractor(llm), TopicAssessor(llm, 12), Advisor(llm), EquivalencePolicy(0.5), llm.model
    )
    events = service.analyze_events("origen", "destino")
    last = None
    while True:
        try:
            last = contextvars.copy_context().run(next, events)
        except StopIteration:
            return last


def collect(transport: CapturingTransport) -> list[dict]:
    sentry_sdk.flush()
    spans = []
    for span in transport.spans:
        attributes = {key: value["value"] for key, value in span["attributes"].items()}
        spans.append({**span, "attributes": attributes})
    return spans


def test_every_step_hangs_from_one_agent_span_across_stream_chunks(transport):
    run(ORIGIN, DESTINATION, ASSESSMENT, RECOMMENDATION)
    spans = collect(transport)
    agent = next(span for span in spans if span["attributes"]["sentry.op"] == "gen_ai.invoke_agent")
    children = [span for span in spans if span is not agent]
    assert {span["attributes"].get("gen_ai.tool.name") for span in children} >= {"check_consistency"}
    assert agent.get("parent_span_id") is None
    assert all(span["parent_span_id"] == agent["span_id"] for span in children)
    assert agent["attributes"]["tramo.verdict"] == "equivalencia_parcial"
    assert (agent["attributes"]["tramo.covered"], agent["attributes"]["tramo.partial"]) == (1, 1)
    tasks = [span["attributes"]["tramo.task"] for span in children if span["attributes"]["sentry.op"] == "gen_ai.chat"]
    assert tasks == ["extract_topics", "extract_topics", "assess_topics", "write_recommendation"]
    tools = {span["attributes"]["gen_ai.tool.name"] for span in children if "gen_ai.tool.name" in span["attributes"]}
    assert tools == {"apply_equivalence_rule", "verify_recommendation", "check_injection", "check_consistency"}


def test_model_spans_report_tokens_and_context_use(transport):
    run(ORIGIN, DESTINATION, ASSESSMENT, RECOMMENDATION)
    chat = next(span for span in collect(transport) if span["attributes"]["sentry.op"] == "gen_ai.chat")
    attributes = chat["attributes"]
    assert attributes["gen_ai.usage.input_tokens"] == 3072
    assert attributes["gen_ai.usage.total_tokens"] == 3192
    assert attributes["tramo.context_used"] == 0.25
    assert attributes["gen_ai.response.finish_reasons"] == '["stop"]'


def test_an_invalid_answer_is_a_failed_model_span_followed_by_a_retry(transport):
    run(ORIGIN, "no es json", DESTINATION, ASSESSMENT, RECOMMENDATION)
    chats = [span for span in collect(transport) if span["attributes"]["sentry.op"] == "gen_ai.chat"]
    failed = [span for span in chats if span["status"] == "error"]
    assert len(failed) == 1
    assert failed[0]["attributes"]["error.type"] == "invalid_output"
    assert chats[2]["attributes"]["tramo.attempt"] == 2


def test_document_content_stays_out_of_traces_by_default(transport, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, trace_content=False))
    run(ORIGIN, DESTINATION, ASSESSMENT, RECOMMENDATION)
    payload = json.dumps(collect(transport), ensure_ascii=False)
    assert "Bucles" not in payload and "Revisar objetos" not in payload


def test_an_invalid_answer_stays_out_of_traces_by_default(transport, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, trace_content=False))
    run(ORIGIN, '{"topics": ["Recursividad avanzada"', DESTINATION, ASSESSMENT, RECOMMENDATION)
    spans = collect(transport)
    assert "Recursividad" not in json.dumps(spans, ensure_ascii=False)
    failed = next(span for span in spans if span["status"] == "error")
    assert failed["attributes"]["tramo.invalid_reason"] == "json_invalid"


def test_content_is_recorded_only_when_enabled(transport, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, trace_content=True))
    run(ORIGIN, DESTINATION, ASSESSMENT, RECOMMENDATION)
    chat = next(span for span in collect(transport) if span["attributes"]["sentry.op"] == "gen_ai.chat")
    assert "Bucles" in chat["attributes"]["gen_ai.output.messages"]


def test_telemetry_starts_only_with_a_dsn_and_keeps_programs_out_of_events():
    from app.telemetry import init_telemetry

    assert init_telemetry(dataclasses.replace(config.settings, sentry_dsn="")) is False
    enabled = dataclasses.replace(config.settings, sentry_dsn="https://key@o0.ingest.sentry.io/0", trace_content=False)
    try:
        assert init_telemetry(enabled) is True
        collection = sentry_sdk.get_client().options["data_collection"]
        assert collection["http_bodies"] == [] and collection["user_info"] is False
        assert collection["stack_frame_variables"] is False
        assert collection["gen_ai"] == {"inputs": False, "outputs": False}
        assert sentry_sdk.get_client().options["server_name"] == ""
        headers = _filter_headers({"X-Forwarded-For": "203.0.113.7", "X-Real-IP": "203.0.113.7", "Accept": "*/*"})
        assert headers["X-Forwarded-For"] == headers["X-Real-IP"] == "[Filtered]"
        assert headers["Accept"] == "*/*"
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.init()


CONTRADICTION = json.dumps(
    {
        "assessments": [
            {"target_number": 1, "reason": "Igual.", "status": "cubierto", "source_numbers": [1]},
            {
                "target_number": 2,
                "reason": "El origen trata arreglos, pero no menciona objetos.",
                "status": "sin_evidencia",
                "source_numbers": [],
            },
        ]
    }
)


def test_a_reason_that_contradicts_its_status_is_traced_logged_and_counted(transport, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, trace_content=False))
    report = run(ORIGIN, DESTINATION, CONTRADICTION, RECOMMENDATION)
    spans = collect(transport)
    agent = next(span for span in spans if span["attributes"]["sentry.op"] == "gen_ai.invoke_agent")
    check = next(span for span in spans if span["attributes"].get("gen_ai.tool.name") == "check_consistency")
    assert agent["attributes"]["tramo.review_flags_missing"] == 1
    assert check["attributes"]["gen_ai.tool.call.result"] == "1 topics to review: 2"
    log = next(log for log in transport.logs if "needs review" in log["body"])
    assert log["body"].startswith("Topic 2 needs review")
    assert any("Arreglos y objetos" in warning for warning in report.warnings)
    assert log["trace_id"] == agent["trace_id"]
    assert "Arreglos" not in json.dumps(transport.logs, ensure_ascii=False)
    counted = {metric["name"] for metric in transport.metrics}
    assert {"tramo.analysis.review_flags", "tramo.model.output_tokens", "tramo.analysis.coverage"} <= counted


def test_an_invalid_answer_is_counted_as_a_metric(transport):
    run(ORIGIN, "no es json", DESTINATION, ASSESSMENT, RECOMMENDATION)
    collect(transport)
    invalid = [metric for metric in transport.metrics if metric["name"] == "tramo.model.invalid_output"]
    assert len(invalid) == 1 and invalid[0]["attributes"]["task"]["value"] == "extract_topics"


def test_error_events_keep_relative_paths_only():
    from app.telemetry import without_local_paths

    frame = {"filename": "app/service.py", "abs_path": "C:\\Users\\Ana Perez\\tramo\\app\\service.py"}
    event = {
        "exception": {"values": [{"stacktrace": {"frames": [dict(frame)]}}]},
        "threads": {"values": [{"stacktrace": {"frames": [dict(frame)]}}]},
    }
    cleaned = without_local_paths(event, {})
    assert "Ana Perez" not in json.dumps(cleaned)
    assert cleaned["exception"]["values"][0]["stacktrace"]["frames"][0]["filename"] == "app/service.py"