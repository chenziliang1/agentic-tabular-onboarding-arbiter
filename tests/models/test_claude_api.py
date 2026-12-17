"""
The real Strands model and Anthropic client against a stand-in for the API that
refuses what Claude Sonnet 5.5 refuses.
"""

import gc
import http.server
import json
import threading

import anthropic
import pytest

from onboarding_arbiter.core.agent import AgentAnswer, ask, new_agent
from onboarding_arbiter.core.dossier import FieldReport
from onboarding_arbiter.core.pipeline import onboard
from onboarding_arbiter.models import claude_api
from onboarding_arbiter.models.claude_api import claude_api_model
from onboarding_arbiter.use_cases.distributor_sales import (
    ONBOARDING_CONFIG,
    OrderFields,
    get_golden_case,
)

USAGE = {
    "input_tokens": 10,
    "cache_read_input_tokens": 100,
    "cache_creation_input_tokens": 20,
    "output_tokens": 5,
}
FORCED = 'tool_choice: type "tool" and "any" are not supported for this model.'


def sse(*events: dict) -> str:
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )


def message(*blocks: dict, stop_reason: str) -> str:
    """The event stream of one reply. A block is a text or a tool call."""
    start = {
        **{"id": "msg_1", "type": "message", "role": "assistant", "content": []},
        **{"model": "claude-sonnet-5-5", "stop_reason": None, "stop_sequence": None},
        "usage": USAGE,
    }
    events = [{"type": "message_start", "message": start}]
    for index, block in enumerate(blocks):
        if "text" in block:
            opened = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        else:
            opened = {"type": "tool_use", "id": f"toolu_{index}", "input": {}}
            opened["name"] = block["name"]
            part = json.dumps(block["input"])
            delta = {"type": "input_json_delta", "partial_json": part}
        events += [
            {"type": "content_block_start", "index": index, "content_block": opened},
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    delta = {"stop_reason": stop_reason, "stop_sequence": None}
    events += [
        {"type": "message_delta", "delta": delta, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    return sse(*events)


class FakeApi:
    """Answers with ``script(request body)`` and keeps every request."""

    def __init__(self, script, url: str):
        self.script = script
        self.url = url
        self.requests = []

    def reply(self, body: dict) -> tuple[int, str, str]:
        self.requests.append(body)
        if body.get("tool_choice", {}).get("type") in ("any", "tool"):
            error = {"type": "invalid_request_error", "message": FORCED}
            text = json.dumps({"type": "error", "error": error})
            return 400, "application/json", text
        return 200, "text/event-stream", self.script(body)

    def model(self):
        args = {"api_key": "test", "max_retries": 0, "base_url": self.url}
        return claude_api_model(client_args=args)


@pytest.fixture
def fake_api():
    """Serve a script over real connections."""
    servers = []

    def serve(script) -> FakeApi:
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # keeps connections open, as the API does

            def do_POST(self):
                length = int(self.headers["content-length"])
                status, kind, text = api.reply(json.loads(self.rfile.read(length)))
                data = text.encode()
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        servers.append(server)
        api = FakeApi(script, f"http://127.0.0.1:{server.server_port}")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return api

    yield serve
    for server in servers:
        server.shutdown()
        server.server_close()


def test_request(fake_api):
    api = fake_api(lambda body: message({"text": "hi"}, stop_reason="end_turn"))
    new_agent(api.model, "Be brief.", [])("go")
    (body,) = api.requests
    assert body["model"] == "claude-sonnet-5-5"
    assert body["output_config"] == {"effort": "medium"}
    assert "cache_control" in json.dumps(body["system"])
    assert "cache_control" in json.dumps(body["messages"])
    # All of these are refused by Claude Sonnet 5.5.
    assert not {"temperature", "top_p", "top_k"} & body.keys()
    assert "thinking" not in body


@pytest.mark.parametrize("answer_model", [FieldReport, AgentAnswer])
def test_an_answer_is_got_without_forcing_the_tool(fake_api, answer_model):
    """
    When an agent stops without its structured answer, Strands asks again and
    demands the tool, which this model refuses.
    """
    answers = {
        FieldReport: {
            "recommended_column": "ID",
            "confidence": 0.9,
            "summary": "It fits.",
            "assessments": [],
            "issue_kind": "none",
            "issue_candidates": [],
            "suggestion": "",
            "message_to_arbiter": "",
        },
        AgentAnswer: {"decisions": []},
    }

    def script(body):
        if body.get("tool_choice") == {"type": "none"}:
            assert body["output_config"]["format"]["type"] == "json_schema"
            assert body["output_config"]["effort"] == "medium"
            text = json.dumps(answers[answer_model])
            return message({"text": text}, stop_reason="end_turn")
        return message({"text": "I am done."}, stop_reason="end_turn")

    api = fake_api(script)
    answer, run = ask(new_agent(api.model, "", []), "go", answer_model, max_turns=5)
    assert isinstance(answer, answer_model)
    assert run.error is None


def test_cached_tokens_are_counted(fake_api):
    api = fake_api(
        lambda body: message(
            {"name": "AgentAnswer", "input": {"decisions": []}}, stop_reason="tool_use"
        )
    )
    _, run = ask(new_agent(api.model, "", []), "go", AgentAnswer, max_turns=5)
    assert run.turns == 1
    assert (run.input_tokens, run.output_tokens, run.total_tokens) == (130, 5, 135)
    assert run.cache_read_tokens == 100


def test_a_refusal_is_no_answer(fake_api):
    api = fake_api(lambda body: message(stop_reason="refusal"))
    answer, run = ask(new_agent(api.model, "", []), "go", AgentAnswer, max_turns=5)
    assert answer is None
    assert run.error


@pytest.mark.parametrize("shared", [False, True])
def test_onboarding_a_file(fake_api, tmp_path, monkeypatch, caplog, shared):
    """
    Subagents, dossier, arbiter, gate, and executor over the real client. Every
    connection is closed in the event loop that opened it.
    """
    clients = []

    class Recorded(anthropic.AsyncAnthropic):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            clients.append(self)

    monkeypatch.setattr(claude_api.anthropic, "AsyncAnthropic", Recorded)
    case = get_golden_case("01-clean.tsv")

    def script(body):
        system = json.dumps(body["system"])
        if "You are the arbiter" in system:
            if len(body["messages"]) == 1:
                paths = [f"fields/{name}/analysis.json" for name in case.sources]
                call = {"name": "read_files", "input": {"paths": paths}}
                return message(call, stop_reason="tool_use")
            decisions = [
                {
                    "field_name": name,
                    "source_column": column,
                    "confidence": 0.95,
                    "rationale": "The analyses agree.",
                    "issue_kind": "none",
                }
                for name, column in case.sources.items()
            ]
            call = {"name": "AgentAnswer", "input": {"decisions": decisions}}
            return message(call, stop_reason="tool_use")
        field = next(name for name in case.sources if f"`{name}`" in system[:2000])
        answer = {
            "recommended_column": case.sources[field],
            "confidence": 0.95,
            "summary": "It fits.",
            "issue_kind": "none",
        }
        return message({"name": "FieldReport", "input": answer}, stop_reason="tool_use")

    api = fake_api(script)
    result = onboard(
        OrderFields,
        case.path,
        model=api.model() if shared else api.model,
        onboarding_config=ONBOARDING_CONFIG,
        runs_dir=tmp_path,
    )
    assert result.status == "success"
    assert result.agent_run.model_id == "claude-sonnet-5-5"
    used = [c for c in clients if c.is_closed()]
    assert len(used) == len(api.requests)
    clients.clear()
    gc.collect()
    assert "Event loop is closed" not in caplog.text


def test_without_credentials_nothing_is_sent(monkeypatch, tmp_path):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(Exception, match="authentication method") as e:
        new_agent(claude_api_model, "", [])("go")
    assert not isinstance(e.value, anthropic.APIStatusError)
