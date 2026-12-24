"""The image route's request trace: what was asked, sent, reported, and how it ended.

Offline only. The trace is an observation of Nexus's own dispatch, so a model name
here is what the upstream said, never proof of what ran.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from nexus import request_trace as rt
from nexus.errors import GatewayError

from tests.test_chatgpt import _jwt, _write_auth
from tests.test_images import BODY, PNG, _client, _responses_events

ROUTE = "POST /v1/images/generations"


@pytest.fixture
def plan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A signed-in ChatGPT plan, as tests/test_images.py sets it up."""
    from nexus.backends import chatgpt as chatgpt_backend

    path = tmp_path / "codex-auth.json"
    _write_auth(path, _jwt(time.time() + 3600))
    monkeypatch.setenv("NEXUS_CHATGPT_AUTH_FILE", str(path))
    monkeypatch.setenv("NEXUS_BACKEND", "chatgpt")
    monkeypatch.delenv("NEXUS_IMAGES_BACKEND", raising=False)
    monkeypatch.delenv("NEXUS_ENABLE_NOUS_IMAGES", raising=False)
    chatgpt_backend._models_cache.clear()
    return path


def _trace(client: TestClient) -> dict[str, Any]:
    entries = client.get("/dashboard/pulse").json()["entries"]
    entry = next(item for item in entries if item["route"] == ROUTE)
    return entry["trace"]


def _ok_with_model(model: str | None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images/generations"):
            body: dict[str, Any] = {"created": 1, "data": [{"b64_json": PNG}]}
            if model is not None:
                body["model"] = model
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    return handler


def test_successful_image_request_is_traced(plan: Path, auth_header: dict[str, str]) -> None:
    client, _ = _client(_ok_with_model("gpt-image-2"))
    r = client.post("/v1/images/generations", json=BODY, headers=auth_header)
    assert r.status_code == 200, r.text

    trace = _trace(client)
    assert trace["request_id"] == r.headers["x-nexus-request-id"]
    assert trace["scope"] == "nexus_observed"
    assert trace["provider"] == trace["dispatched_provider"] == "chatgpt"
    assert trace["requested_model"] == "gpt-image-2"
    assert trace["selected_model"] == "gpt-image-2"
    assert trace["dispatched_model"] == "gpt-image-2"
    assert trace["response_model"] == "gpt-image-2"
    assert trace["fallback"] is False
    assert trace["truncated"] is False
    assert len(trace["attempts"]) == 1
    attempt = trace["attempts"][0]
    assert attempt["provider"] == "chatgpt"
    assert attempt["sent_model"] == "gpt-image-2"
    assert attempt["response_model"] == "gpt-image-2"
    assert attempt["outcome"] == "response"
    assert attempt["status"] == 200
    assert isinstance(attempt["latency_ms"], int) and attempt["latency_ms"] >= 0
    # The prompt is never part of the trace.
    assert "a cat" not in json.dumps(trace)


def test_failed_image_request_records_the_failure(plan: Path, auth_header: dict[str, str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"type": "usage_limit_reached"}})

    client, _ = _client(handler)
    r = client.post("/v1/images/generations", json=BODY, headers=auth_header)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "chatgpt_quota"

    trace = _trace(client)
    assert trace["requested_model"] == "gpt-image-2"
    assert trace["attempts"], trace
    attempt = trace["attempts"][-1]
    assert attempt["provider"] == "chatgpt"
    assert attempt["sent_model"] == "gpt-image-2"
    assert attempt["outcome"] == "error_response"
    assert attempt["status"] == 429
    assert attempt["response_model"] is None
    # A failed attempt proves no provider served the request.
    assert trace["provider"] is None
    assert trace["dispatched_model"] is None
    assert trace["response_model"] is None
    assert trace["model_evidence"] == "unknown"
    assert trace["actual_model"] is None


def test_unreachable_upstream_is_a_failed_attempt(plan: Path, auth_header: dict[str, str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    client, _ = _client(handler)
    r = client.post("/v1/images/generations", json=BODY, headers=auth_header)
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "chatgpt_unreachable"

    attempt = _trace(client)["attempts"][-1]
    assert attempt["outcome"] == "failed"
    assert attempt["status"] == 502
    assert attempt["response_model"] is None


def test_auth_retry_is_two_attempts(
    plan: Path, auth_header: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        if len(seen) == 1:
            return httpx.Response(401, json={"error": {"type": "unauthorized"}})
        return httpx.Response(200, json={"created": 1, "data": [{"b64_json": PNG}]})

    from nexus import chatgpt_auth

    async def no_refresh(force_refresh: bool = False) -> Any:
        return chatgpt_auth.Credentials(
            access_token="tok-secret-xyz", account_id="acct-test-123", expires_at=time.time() + 3600
        )

    monkeypatch.setattr(chatgpt_auth, "access", no_refresh)
    client, _ = _client(handler)
    r = client.post("/v1/images/generations", json=BODY, headers=auth_header)
    assert r.status_code == 200, r.text

    trace = _trace(client)
    assert [a["status"] for a in trace["attempts"]] == [401, 200]
    assert [a["outcome"] for a in trace["attempts"]] == ["error_response", "response"]
    assert trace["provider"] == "chatgpt"


def test_responses_fallback_is_traced(plan: Path, auth_header: dict[str, str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images/generations"):
            return httpx.Response(404, json={"detail": "Not Found"})
        return httpx.Response(
            200, content=_responses_events(), headers={"content-type": "text/event-stream"}
        )

    client, _ = _client(handler)
    r = client.post("/v1/images/generations", json=BODY, headers=auth_header)
    assert r.status_code == 200, r.text
    assert r.headers["x-nexus-image-route"] == "responses"

    trace = _trace(client)
    assert [a["status"] for a in trace["attempts"]] == [404, 200]
    assert trace["attempts"][-1]["outcome"] == "response"
    assert trace["provider"] == "chatgpt"


def test_nous_image_request_is_traced(
    monkeypatch: pytest.MonkeyPatch, auth_header: dict[str, str]
) -> None:
    monkeypatch.setenv("NEXUS_IMAGES_BACKEND", "nous")
    monkeypatch.setenv("NEXUS_ENABLE_NOUS_IMAGES", "1")
    monkeypatch.setenv("NOUS_API_KEY", "nous-test-key")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "google/gemini-nano-banana-2.1",
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "images": [
                                {
                                    "type": "image_url",
                                    "image_url": {"url": f"data:image/png;base64,{PNG}"},
                                }
                            ],
                        }
                    }
                ],
            },
        )

    client, _ = _client(handler)
    r = client.post("/v1/images/generations", json=BODY, headers=auth_header)
    assert r.status_code == 200, r.text

    trace = _trace(client)
    assert trace["provider"] == "nous"
    assert trace["dispatched_model"] == "google/gemini-nano-banana-2.1"
    assert trace["response_model"] == "google/gemini-nano-banana-2.1"
    assert trace["attempts"][0]["outcome"] == "response"


@pytest.mark.parametrize("reported", ["gpt-image-2", None])
def test_model_evidence_is_an_upstream_report(
    plan: Path, auth_header: dict[str, str], reported: str | None
) -> None:
    client, _ = _client(_ok_with_model(reported))
    r = client.post("/v1/images/generations", json=BODY, headers=auth_header)
    assert r.status_code == 200, r.text

    trace = _trace(client)
    # Nothing here attests which model ran, whatever the upstream claimed.
    assert trace["actual_model"] is None
    if reported is None:
        assert trace["response_model"] is None
        assert trace["model_evidence"] == "unknown"
    else:
        assert trace["response_model"] == reported
        assert trace["model_evidence"] == "upstream_report_not_independent_attestation"


def test_grok_image_failure_is_traced(monkeypatch: pytest.MonkeyPatch) -> None:
    """The subscription route has no HTTP status, so the attempt carries the error's."""
    from nexus import grok_images, images

    monkeypatch.setattr("nexus.backends.cli_exec.resolve_binary", lambda *_: None)
    req = images.parse_request(json.dumps({"prompt": "a rabbit"}).encode())

    async def scenario() -> dict[str, Any]:
        token = rt.begin()
        try:
            with pytest.raises(GatewayError):
                await grok_images.generate_one(req)
            return rt.current().snapshot()
        finally:
            rt.end(token)

    import asyncio

    trace = asyncio.run(scenario())
    attempt = trace["attempts"][0]
    assert attempt["provider"] == "grok-build"
    assert attempt["sent_model"] == "grok-imagine-subscription"
    assert attempt["outcome"] == "failed"
    assert attempt["status"] == 503
    assert trace["model_evidence"] == "unknown"
    assert trace["actual_model"] is None


def test_no_trace_context_is_harmless(monkeypatch: pytest.MonkeyPatch) -> None:
    """Outside a traced request the image route still works and records nothing."""
    assert rt.current() is None
    assert rt.note_image_attempt("chatgpt", "gpt-image-2") is None
    rt.note_image_outcome(None, status=200, outcome="response")


def test_trace_does_not_change_the_response(plan: Path, auth_header: dict[str, str]) -> None:
    client, _ = _client(_ok_with_model("gpt-image-2"))
    r = client.post("/v1/images/generations", json=BODY, headers=auth_header)
    assert r.json() == {"created": r.json()["created"], "data": [{"b64_json": PNG}]}
    assert r.headers["x-os3-backend"] == "chatgpt"
    assert r.headers["x-nexus-image-route"] == "images"


def test_traced_attempts_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The image route shares the chat path's attempt cap and truncation flag."""
    token = rt.begin()
    try:
        for _ in range(rt.MAX_ATTEMPTS + 1):
            note = rt.note_image_attempt("chatgpt", "gpt-image-2")
            rt.note_image_outcome(note, status=200, outcome="response")
        trace = rt.current().snapshot()
    finally:
        rt.end(token)
    assert len(trace["attempts"]) == rt.MAX_ATTEMPTS
    assert trace["truncated"] is True
    assert trace["provider"] is None
    assert trace["fallback"] is None
