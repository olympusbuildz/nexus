"""/health must not call an unusable backend ready, and must not probe to find out.

Two failures are pinned here. A backend whose credential or model was already
proven dead was reported ``ready`` because a key file existed; and a fallback
nobody had checked was reported ``ready`` for the same reason. A third is the fix
that must not come back: ``aa67273`` removed a provider probe (and a CLI launch)
from every /health poll, and readiness still has to be honest without it.

So the row's readiness comes from evidence already observed — the active backend's
own cached check, and what real traffic through a backend proved. No evidence is
``unverified``, never a green.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from nexus import readiness_evidence
from nexus.app import create_app
from nexus.backends.base import ChatUpstream
from nexus.backends.nous import NousBackend
from nexus.backends.openrouter import OpenRouterBackend
from nexus.config import DEFAULT_MODEL
from nexus.errors import GatewayError

from tests.transport import HandlerTransport

CHAT = {"model": DEFAULT_MODEL, "messages": [{"role": "user", "content": "hi"}]}
NOUS_KEY = "nous-test-token"


def _models(*ids: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"data": [{"id": i, "object": "model", "created": 1, "owned_by": "x"} for i in ids]},
    )


def _auth(bridge_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {bridge_key}"}


@pytest.fixture
def openai_key(monkeypatch: pytest.MonkeyPatch) -> str:
    """A key on file for a backend that is not the active one."""
    secret = "sk-test-openai-key"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    return secret


class Step:
    """A fake backend whose describe/open_chat a test drives, counting calls."""

    def __init__(
        self, backend_id: str, *, kind: str = "rest", reachable: bool | None = None
    ) -> None:
        self.id = backend_id
        self.kind = kind
        self.reachable = reachable
        self.described = 0
        self.calls: list[dict[str, Any]] = []
        self.fail: GatewayError | None = None

    def describe(self) -> dict[str, Any]:
        self.described += 1
        if self.kind == "cli":
            return {
                "id": self.id,
                "name": self.id,
                "kind": "cli",
                "cli_present": True,
                "login": "ok",
                "ready": True,
                "hint": "ok",
            }
        return {
            "id": self.id,
            "name": self.id,
            "kind": "rest",
            "key_present": True,
            "ready": True,
            "hint": "ok",
        }

    async def list_models(self) -> list[dict[str, Any]]:
        return []

    async def model_reachable(self, model: str) -> bool | None:
        return self.reachable

    async def open_chat(self, payload: dict[str, Any], *, stream: bool) -> ChatUpstream:
        self.calls.append(dict(payload))
        if self.fail is not None:
            raise self.fail
        body = {
            "id": "x",
            "object": "chat.completion",
            "model": payload.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        }
        return ChatUpstream(200, "application/json", body=json.dumps(body).encode())


def _health(backend: Any) -> dict[str, Any]:
    with TestClient(create_app(backend=backend)) as client:
        return client.get("/health").json()


def test_a_backend_whose_last_probe_failed_is_not_ready(bridge_key: str, openai_key: str) -> None:
    """A refused key on a fallback is ``unusable``, not ``ready`` for having a file."""
    readiness_evidence.record(
        "openai",
        ok=False,
        reason=readiness_evidence.CREDENTIAL_REJECTED,
        detail="the provider refused its credential (HTTP 401)",
    )
    body = _health(Step("openrouter"))
    row = body["backends"]["openai"]
    assert row["state"] == "unusable"
    assert row["ready"] is True  # unchanged contract: this is what describe() saw
    assert "refused its credential" in row["hint"]
    assert "OpenAI cannot serve" in row["hint"]


def test_a_retired_model_is_unusable_not_ready(bridge_key: str, openai_key: str) -> None:
    readiness_evidence.record(
        "openai",
        ok=False,
        reason=readiness_evidence.MODEL_UNAVAILABLE,
        detail="its model is retired or not offered to this account (HTTP 404)",
    )
    row = _health(Step("openrouter"))["backends"]["openai"]
    assert row["state"] == "unusable"
    assert "retired" in row["hint"]


def test_a_backend_with_no_probe_evidence_is_unverified_not_ready(
    bridge_key: str, openai_key: str
) -> None:
    """A key on file that nothing has ever exercised is not a green."""
    row = _health(Step("openrouter"))["backends"]["openai"]
    assert row["state"] == "unverified"
    assert "Not verified" in row["hint"]


def test_a_genuinely_healthy_backend_still_reports_ready(bridge_key: str, openai_key: str) -> None:
    readiness_evidence.record("openai", ok=True, reason=readiness_evidence.OK)
    row = _health(Step("openrouter"))["backends"]["openai"]
    assert row["state"] == "ready"
    assert row["hint"] == "ok"


def test_traffic_is_the_evidence_a_poll_reuses(
    bridge_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request that succeeded makes the next poll ready, with no extra probe."""
    monkeypatch.setenv("NOUS_API_KEY", NOUS_KEY)
    nous = Step("nous")
    with TestClient(create_app(backend=nous)) as client:
        served = client.post("/v1/chat/completions", headers=_auth(bridge_key), json=CHAT)
        assert served.status_code == 200
        row = client.get("/health").json()["backends"]["nous"]
    assert row["state"] == "ready"
    assert readiness_evidence.lookup("nous") is not None


def test_a_refused_request_marks_a_backend_unusable_for_the_next_poll(
    bridge_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOUS_API_KEY", NOUS_KEY)
    nous = Step("nous")
    nous.fail = GatewayError(
        401,
        "refused",
        "api_error",
        "nous_invalid_api_key",
        extra={"upstream": {"backend": "nous", "upstream_status": 401}},
    )
    with TestClient(create_app(backend=nous), raise_server_exceptions=False) as client:
        refused = client.post("/v1/chat/completions", headers=_auth(bridge_key), json=CHAT)
        assert refused.status_code == 401
        row = client.get("/health").json()["backends"]["nous"]
    assert row["state"] == "unusable"
    assert "refused its credential" in row["hint"]


def test_an_expired_saved_credential_is_unusable_without_a_probe(
    bridge_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token whose own ``exp`` has passed cannot serve, and no request is needed."""
    import base64
    import json as jsonlib
    import time

    claims = {"exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200}
    payload = base64.urlsafe_b64encode(jsonlib.dumps(claims).encode()).decode().rstrip("=")
    token = f"header.{payload}.signature"
    monkeypatch.setenv("NOUS_API_KEY", token)
    body = _health(Step("openrouter"))
    row = body["backends"]["nous"]
    assert row["state"] == "unusable"
    assert "expired" in row["hint"]
    assert token not in jsonlib.dumps(body)


def test_a_live_nous_key_is_still_ready(bridge_key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same rules on the real adapter, when the provider accepts the key."""

    def handler(request: httpx.Request) -> httpx.Response:
        return _models("meituan/longcat-2.5-preview:free")

    monkeypatch.setenv("NOUS_API_KEY", NOUS_KEY)
    body = _health(NousBackend(transport=HandlerTransport(handler)))
    row = body["backends"]["nous"]
    assert row["state"] == "ready"
    assert body["model_ready"] is True


def test_a_dead_nous_key_is_not_reported_ready(
    bridge_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defect this task started from: a key present, the provider refusing it."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, json={"error": {"message": "Your API key is invalid, blocked or out of funds"}}
        )

    monkeypatch.setenv("NOUS_API_KEY", NOUS_KEY)
    body = _health(NousBackend(transport=HandlerTransport(handler)))
    row = body["backends"]["nous"]
    assert row["state"] == "unusable"
    assert body["ready"] is False
    assert body["model_ready"] is False
    assert "rejected the API key" in row["hint"]
    assert NOUS_KEY not in json.dumps(body)


def test_the_poll_does_not_start_a_provider_probe(bridge_key: str, openrouter_key: str) -> None:
    """Two polls a moment apart ask the provider once, and never once per poll.

    ``aa67273`` removed a CLI launch from every /health poll; this keeps a live
    probe from coming back in through the readiness overlay.
    """
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"label": "test"}})
        return _models(DEFAULT_MODEL)

    backend = OpenRouterBackend(transport=HandlerTransport(handler))
    app = create_app(backend=backend)
    with TestClient(app) as client:
        client.get("/health")
        first = len(seen)
        assert first > 0
        client.get("/health")
        client.get("/health")
        second = len(seen)
    assert second == first, f"/health probed upstream again: {seen}"


def test_a_cli_row_keeps_its_cached_probe_verdict(
    bridge_key: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CLI row's own probe is evidence, so a signed-in CLI stays ready."""
    from tests.test_subscription import _calls, _install_cli

    log = _install_cli(tmp_path, monkeypatch, mode="ok")
    body = _health(Step("openrouter"))
    row = body["backends"]["codex"]
    assert row["state"] == "ready"
    assert row["login"] == "ok"
    before = len(_calls(log))
    _health(Step("openrouter"))
    assert len(_calls(log)) == before, "a second poll started the CLI again"
