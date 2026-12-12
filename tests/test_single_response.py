from __future__ import annotations

import pytest

from aigineering.agent.llm import LLMWorker, ProviderError
from aigineering.agent.worker import WorkerExecutionError
from aigineering.protocol.types import Contract
from aigineering.fleet_config import load_fleet_config


def test_single_response_accepts_one_exec_and_sends_no_tools():
    seen = []

    def transport(url, headers, payload):
        seen.append(payload)
        return {
            "choices": [{"message": {"content": '/exec {"outputs":{"report":"ok"}}'}}]
        }

    worker = LLMWorker(model="m", transport=transport, single_response=True)
    assert worker.invoke(Contract(id="c"), []).raw_output.startswith("/exec ")
    assert len(seen) == 1 and "tools" not in seen[0]


@pytest.mark.parametrize(
    "response",
    [
        {
            "choices": [
                {"message": {"content": '/exec {"outputs":{"report":"x"}}'}},
                {"message": {"content": ""}},
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [{"function": {"name": "x", "arguments": "{}"}}]
                    }
                }
            ]
        },
        {"choices": [{"message": {"content": 'planner: do this then /exec {"x":1}'}}]},
        {"choices": [{"message": {"content": '/tool {"name":"x"}'}}]},
    ],
)
def test_single_response_rejects_non_direct_single_exec(response):
    worker = LLMWorker(
        model="m", transport=lambda *args: response, single_response=True
    )
    with pytest.raises(WorkerExecutionError):
        worker.invoke(Contract(id="c"), [])


def test_single_response_disables_retry():
    calls = 0

    def transport(*args):
        nonlocal calls
        calls += 1
        raise ProviderError(503, "unavailable")

    worker = LLMWorker(
        model="m", transport=transport, single_response=True, max_retries=5
    )
    with pytest.raises(ProviderError):
        worker.invoke(Contract(id="c"), [])
    assert calls == 1


def test_fleet_single_response_config(tmp_path):
    config = tmp_path / "fleet.toml"
    config.write_text(
        '[[workers]]\nid="writer"\nkind="llm"\nmodel="m"\nsingle_response=true\n'
    )
    assert load_fleet_config(config).workers[0].single_response is True


@pytest.mark.parametrize(
    "text",
    [
        '/exec {"report":"ok"}\n/exec {"report":"again"}',
        '/exec {"report":"ok"} trailing',
        '/exec {"outputs":{"a":"x"},"tool":"leak"}',
        '/exec {"report":"first","report":"second"}',
        "/exec {}",
        '/plan {"tasks":[]}',
        '<think>/tool {}</think>/exec {"report":"ok"}',
    ],
)
def test_one_exact_action_only(text):
    worker = LLMWorker(
        model="m",
        single_response=True,
        transport=lambda *_: {"choices": [{"message": {"content": text}}]},
    )
    with pytest.raises(WorkerExecutionError):
        worker.invoke(Contract(id="c"), [])


@pytest.mark.parametrize(
    "extra",
    [{"function_call": {"name": "x"}}, {"tool_calls": "bad"}, {"tool_calls": [{}]}],
)
def test_mixed_text_and_native_call_refused(extra):
    worker = LLMWorker(
        model="m",
        single_response=True,
        transport=lambda *_: {
            "choices": [{"message": {"content": '/exec {"report":"ok"}', **extra}}]
        },
    )
    with pytest.raises(WorkerExecutionError):
        worker.invoke(Contract(id="c"), [])


def test_native_tools_rejected_before_provider():
    worker = LLMWorker(
        model="m",
        single_response=True,
        capabilities=frozenset({"tool_calling"}),
        transport=lambda *_: pytest.fail("unexpected request"),
    )
    with pytest.raises(WorkerExecutionError):
        worker.invoke(Contract(id="c"), [])


def test_json_object_direct_exec():
    worker = LLMWorker(
        model="m",
        single_response=True,
        response_format="json_object",
        transport=lambda *_: {
            "choices": [
                {"message": {"content": '{"type":"exec","outputs":{"x":"ok"}}'}}
            ]
        },
    )
    assert worker.invoke(Contract(id="c"), []).raw_output.startswith("/exec ")


@pytest.mark.parametrize(
    "config",
    [
        'single_response="true"',
        'single_response=true\ntool_registry="x"',
        'single_response=true\nprovider_capabilities=["tool_calling"]',
    ],
)
def test_fleet_rejects_bad_single_response(tmp_path, config):
    path = tmp_path / "fleet.toml"
    path.write_text('[[workers]]\nid="writer"\nkind="llm"\nmodel="m"\n' + config)
    with pytest.raises(ValueError, match="single_response"):
        load_fleet_config(path)


def test_single_response_prevents_followup_redirects(monkeypatch):
    import urllib.request
    import urllib.error

    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 307, "redirect", {}, None)

    def opener(handler):
        assert issubclass(handler, urllib.request.HTTPRedirectHandler)
        assert (
            handler().redirect_request(
                None, None, 307, "redirect", {}, "https://other.invalid"
            )
            is None
        )
        return Opener()

    monkeypatch.setattr(urllib.request, "build_opener", opener)
    worker = LLMWorker(
        model="m",
        api_key="fixture",
        base_url="https://example.invalid",
        single_response=True,
    )
    with pytest.raises(ProviderError):
        worker.invoke(Contract(id="c"), [])
    assert calls == ["https://example.invalid/chat/completions"]
