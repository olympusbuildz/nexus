"""A skipped fallback must say the actual reason, and never a wrong one.

The defect: on a plain text request the error said the Nous fallback's model
"does not take images", when the real cause was a rejected key and a retired
model. Each cause now has its own words, so a text request cannot be told an
image problem and a dead credential cannot be reported as a request-shape issue.
"""

from __future__ import annotations

import pytest
from nexus.app import create_app
from nexus.backends.base import ChatUpstream
from nexus.errors import GatewayError
from nexus.failover import (
    SKIP_IMAGES,
    SKIP_NO_CREDENTIAL,
    SKIP_NOT_SIGNED_IN,
    SKIP_TOOLS,
    FailoverState,
)

TEXT = [{"role": "user", "content": "hello"}]
IMAGE = [
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        ],
    }
]
TOOLS = [{"type": "function", "function": {"name": "f", "parameters": {}}}]


class Fake:
    """A backend the tests drive: what it would answer, and whether it is set up."""

    def __init__(
        self,
        backend_id: str,
        *,
        fail: GatewayError | None = None,
        present: bool = True,
        kind: str = "rest",
        takes_images: bool | None = None,
    ) -> None:
        self.id = backend_id
        self.kind = kind
        self.present = present
        self.fail = fail
        self.takes_images = takes_images
        self.calls: list[dict] = []

    def describe(self) -> dict:
        if self.kind == "cli":
            return {
                "id": self.id,
                "name": self.id,
                "kind": "cli",
                "cli_present": self.present,
                "login": "ok" if self.present else "unchecked",
                "ready": self.present,
                "hint": "ok",
            }
        return {
            "id": self.id,
            "name": self.id,
            "kind": "rest",
            "key_present": self.present,
            "ready": self.present,
            "hint": "ok",
        }

    async def list_models(self) -> list[dict]:
        return []

    async def accepts_images(self, model: str) -> bool | None:
        return self.takes_images

    async def open_chat(self, payload: dict, *, stream: bool) -> ChatUpstream:
        self.calls.append(dict(payload))
        if self.fail is not None:
            raise self.fail
        import json

        body = {
            "id": "x",
            "object": "chat.completion",
            "model": payload.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        }
        return ChatUpstream(200, "application/json", body=json.dumps(body).encode())


def _quota(backend: str = "chatgpt") -> GatewayError:
    return GatewayError(
        429,
        "usage limit reached",
        "rate_limit_error",
        f"{backend}_quota",
        extra={
            "upstream": {
                "backend": backend,
                "upstream_status": 429,
                "upstream_body": '{"error":{"type":"usage_limit_reached"}}',
            }
        },
    )


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, bridge_key: str):
    monkeypatch.setenv("NEXUS_BACKEND", "chatgpt")
    monkeypatch.setenv("NEXUS_FALLBACK", "chatgpt,nous")

    def build(fallback: Fake) -> tuple:
        fakes = {"chatgpt": Fake("chatgpt", fail=_quota()), "nous": fallback}
        app = create_app(backend=fakes["chatgpt"])
        app.state.failover = FailoverState()
        app.state.backend_factory = fakes.__getitem__
        from fastapi.testclient import TestClient

        client = TestClient(app, raise_server_exceptions=False)
        return client, fakes, {"Authorization": f"Bearer {bridge_key}"}

    return build


def _post(client, headers, *, messages=None, tools=None):
    body = {"model": "gpt-6-astra", "messages": messages or TEXT}
    if tools:
        body["tools"] = tools
    return client.post("/v1/chat/completions", headers=headers, json=body)


def test_a_text_request_is_never_told_the_fallback_does_not_take_images(rig) -> None:
    """The reported defect, pinned. Text in, so images cannot be the cause.

    A text-only fallback serves a text request, and nothing in the answer mentions
    images. The old code asked the image question on every request and blamed it.
    """
    client, fakes, headers = rig(Fake("nous", takes_images=False))
    response = _post(client, headers)
    assert response.status_code == 200, response.text
    assert "image" not in response.text
    assert fakes["nous"].calls, "the text request should have reached the fallback"


def test_a_dead_credential_is_named_as_a_dead_credential(rig) -> None:
    refused = GatewayError(
        401,
        "refused",
        "api_error",
        "nous_invalid_api_key",
        extra={
            "upstream": {
                "backend": "nous",
                "upstream_status": 401,
                "upstream_body": '{"error":{"message":"invalid, blocked or out of funds"}}',
            }
        },
    )
    client, fakes, headers = rig(Fake("nous", fail=refused))
    error = _post(client, headers).json()["error"]
    hint = error["hint"]
    assert "refused its credential" in hint
    assert "HTTP 401" in hint
    assert "image" not in hint
    assert error["fallback"]["skipped"] == ["nous"]
    assert "credential" in error["fallback"]["skipped_reasons"]["nous"]
    assert fakes["nous"].calls, "the fallback was tried before being written off"


def test_a_retired_model_is_named_as_a_retired_model(rig) -> None:
    gone = GatewayError(
        404,
        "no longer free",
        "invalid_request_error",
        "nous_model_unavailable",
        extra={
            "upstream": {
                "backend": "nous",
                "upstream_status": 404,
                "upstream_body": '{"error":{"message":"This model is no longer free."}}',
            }
        },
    )
    client, _fakes, headers = rig(Fake("nous", fail=gone))
    error = _post(client, headers).json()["error"]
    assert "retired or not offered to this account" in error["hint"]
    assert "image" not in error["hint"]


def test_an_image_request_on_a_text_only_fallback_says_images(rig) -> None:
    """The one case where the image wording is right, and it still appears."""
    client, _fakes, headers = rig(Fake("nous", takes_images=False))
    error = _post(client, headers, messages=IMAGE).json()["error"]
    assert SKIP_IMAGES in error["hint"]
    assert error["fallback"]["skipped_reasons"]["nous"] == SKIP_IMAGES


def test_a_tool_request_targeting_a_cli_fallback_says_tools(monkeypatch, bridge_key) -> None:
    """A tool request cannot go to a command-line backend, and the error says that."""
    monkeypatch.setenv("NEXUS_BACKEND", "chatgpt")
    monkeypatch.setenv("NEXUS_FALLBACK", "chatgpt,codex")
    fakes = {
        "chatgpt": Fake("chatgpt", fail=_quota()),
        "codex": Fake("codex", kind="cli"),
    }
    app = create_app(backend=fakes["chatgpt"])
    app.state.failover = FailoverState()
    app.state.backend_factory = fakes.__getitem__
    from fastapi.testclient import TestClient

    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {bridge_key}"},
        json={"model": "gpt-6-astra", "messages": TEXT, "tools": TOOLS},
    )
    error = response.json()["error"]
    assert error["fallback"]["skipped_reasons"]["codex"] == SKIP_TOOLS
    assert "tool calls" in error["hint"]
    assert "image" not in error["hint"]
    assert fakes["codex"].calls == [], "a tool request must not reach a CLI backend"


def test_a_fallback_with_no_credential_says_so(rig) -> None:
    client, _fakes, headers = rig(Fake("nous", present=False))
    error = _post(client, headers).json()["error"]
    assert error["fallback"]["skipped"] == ["nous"]
    assert error["fallback"]["skipped_reasons"]["nous"] == SKIP_NO_CREDENTIAL
    assert SKIP_NO_CREDENTIAL in error["hint"]
    assert "image" not in error["hint"]


def test_the_skip_reasons_are_distinct_codes() -> None:
    """Each cause reads differently, so no cause can borrow another's words."""
    reasons = {SKIP_IMAGES, SKIP_TOOLS, SKIP_NO_CREDENTIAL, SKIP_NOT_SIGNED_IN}
    assert len(reasons) == 4
    assert not any("image" in r for r in reasons - {SKIP_IMAGES})
