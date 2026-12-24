"""Real ASGI dispatch checks; no provider calls or production settings."""

import copy

import pytest
from fastapi.testclient import TestClient
from nexus import model_control
from nexus.app import create_app

from tests.test_nexus_api import Fake


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("NEXUS_MODEL_CONTROL_FILE", str(tmp_path / "control.json"))
    monkeypatch.setenv("NEXUS_MODEL", "selected-model-b")


@pytest.mark.parametrize("stream", [False, True])
def test_dispatch_uses_selected_model(bridge_key, stream):
    model_control.save(True)
    fake = Fake()
    with TestClient(create_app(backend=fake)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {bridge_key}"},
            json={
                "model": "rabbit-model-a",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": stream,
            },
        )
        assert response.status_code == 200
        assert fake.calls[-1]["model"] == "selected-model-b"
        assert response.headers["x-nexus-selected-model"] == "selected-model-b"
        entry = next(
            item
            for item in client.get("/dashboard/pulse").json()["entries"]
            if item["route"] == "POST /v1/chat/completions"
        )
    trace = entry["trace"]
    assert trace["requested_model"] == "rabbit-model-a"
    assert trace["control_applied"] is True
    assert trace["selected_model"] == "selected-model-b"
    assert trace["dispatched_model"] == "selected-model-b"
    assert trace["conversation"] == "unknown"
    assert "hello" not in str(trace)


def test_off_and_persistence():
    payload = {"model": "rabbit-model-a", "messages": []}
    assert not model_control.enabled()
    assert not model_control.apply(payload)
    assert payload["model"] == "rabbit-model-a"
    model_control.save(True)
    assert model_control.enabled()
    model_control.save(False)
    assert not model_control.enabled()


@pytest.mark.parametrize(
    "payload",
    [
        {"model": "grok-imagine-subscription", "messages": []},
        {
            "model": "vision-a",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}
                    ],
                }
            ],
        },
        {
            "model": "worker-a",
            "messages": [{"role": "system", "content": "You are a worker agent"}],
        },
        {"model": "bg-a", "tools": [{"type": "function", "function": {"name": "emit_facts"}}]},
    ],
)
def test_special_routes_untouched(payload):
    model_control.save(True)
    before = copy.deepcopy(payload)
    assert not model_control.apply(payload)
    assert payload == before


def test_chat_role_and_explicit_override(monkeypatch):
    model_control.save(True)
    payload = {"model": "a", "messages": [{"role": "user", "content": "hi"}]}
    assert model_control.apply(payload)
    assert payload["model"] == "selected-model-b"
    monkeypatch.setenv("NEXUS_MODEL_BACKGROUND", "role-c")
    payload["model"] = "a"
    assert not model_control.apply(payload)
    assert payload["model"] == "a"


def test_tool_turns_are_not_locked_to_grok():
    model_control.save(True)
    payload = {
        "model": "a",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "create_task"}}],
    }
    assert not model_control.apply(payload)
    assert payload["model"] == "a"


def test_corrupt_file_disables():
    model_control.control_path().write_text("not json")
    assert not model_control.enabled()


def test_bad_control_rejected_before_settings_write():
    model_control.save(False)
    with TestClient(create_app(backend=Fake())) as client:
        response = client.post(
            "/dashboard/config",
            json={"backend": "grok-build", "model": "x", "control_client_model": "yes"},
        )
    assert response.status_code == 400
    assert not model_control.enabled()


def test_selected_provider_never_resolves_fallback(monkeypatch, bridge_key):
    model_control.save(True)

    def forbidden(*args):
        raise AssertionError("fallback must not be resolved")

    monkeypatch.setattr("nexus.app._resolve_chat", forbidden)
    fake = Fake()
    with TestClient(create_app(backend=fake)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {bridge_key}"},
            json={"model": "old", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 200


def test_real_sse_terminates(monkeypatch, bridge_key):
    from nexus.backends.base import ChatUpstream

    model_control.save(True)

    class Streaming(Fake):
        async def open_chat(self, payload, *, stream):
            self.calls.append(payload)

            async def chunks():
                yield b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'

            return ChatUpstream(200, "text/event-stream", stream=chunks())

    fake = Streaming()
    with TestClient(create_app(backend=fake)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {bridge_key}"},
            json={"model": "old", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 200
    assert response.text.count("data: [DONE]") == 1
    assert fake.calls[-1]["model"] == "selected-model-b"


def test_unlisted_model_rejected_without_activation(monkeypatch):
    async def catalog(name):
        return {"models": [{"id": "allowed"}]}

    monkeypatch.setattr("nexus.app.models_payload", catalog)

    def forbidden(**kwargs):
        raise AssertionError("invalid model must not be saved")

    monkeypatch.setattr("nexus.app.apply_dashboard_choice", forbidden)
    with TestClient(create_app(backend=Fake())) as client:
        response = client.post(
            "/dashboard/config",
            json={"backend": "grok-build", "model": "wrong", "control_client_model": True},
        )
    assert response.status_code == 400
    assert not model_control.enabled()
