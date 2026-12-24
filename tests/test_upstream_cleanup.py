"""Cleanup when an upstream request is cancelled or its error body is cut short.

Three gaps, all offline: a ChatGPT open cancelled before the headers arrive, a REST
open cancelled the same way, and either path interrupted while reading an error
response. Each must close its client, and none may turn into a second execution.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from nexus.backends import chatgpt as chatgpt_backend
from nexus.backends.base import ChatUpstream
from nexus.backends.chatgpt import ChatGPTBackend
from nexus.backends.upstream import Upstream
from nexus.errors import GatewayError
from nexus.failover import FailoverBackend, FailoverState

from tests.test_chatgpt import _jwt, _sse, _text_events, _write_auth
from tests.transport import HandlerTransport

SSE = {"content-type": "text/event-stream"}


@pytest.fixture
def auth_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "codex-auth.json"
    _write_auth(path, _jwt(time.time() + 3600))
    monkeypatch.setenv("NEXUS_CHATGPT_AUTH_FILE", str(path))
    monkeypatch.setenv("NEXUS_BACKEND", "chatgpt")
    chatgpt_backend._models_cache.clear()
    return path


@pytest.fixture
def closed(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count each AsyncClient.aclose() that actually finished.

    Appending after the real close, not before it, is what makes an interrupted
    cleanup visible: a close that a cancellation cuts short never counts.
    """
    calls: list[int] = []
    original = httpx.AsyncClient.aclose

    async def counting(self: httpx.AsyncClient) -> None:
        await original(self)
        calls.append(1)

    monkeypatch.setattr(httpx.AsyncClient, "aclose", counting)
    return calls


class _Hangs(httpx.AsyncBaseTransport):
    """Never answers: the request is still waiting for its headers."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.started.set()
        await asyncio.Event().wait()  # until the task is cancelled
        raise AssertionError("unreachable")  # pragma: no cover


class _BrokenBody(httpx.AsyncByteStream):
    """A response whose body dies partway through, as a reset connection does."""

    def __init__(self, error: Exception, first: bytes = b"") -> None:
        self.error = error
        self.first = first

    async def __aiter__(self) -> AsyncIterator[bytes]:  # type: ignore[override]
        if self.first:
            yield self.first
        raise self.error


def _cancel_after_start(coro: Any, transport: _Hangs) -> BaseException | None:
    """Run ``coro``, cancel it once the transport is waiting, return what it raised."""

    async def scenario() -> BaseException | None:
        task = asyncio.ensure_future(coro)
        await asyncio.wait_for(transport.started.wait(), timeout=5)
        task.cancel()
        try:
            await task
        except BaseException as exc:  # noqa: BLE001 - the point of the test
            return exc
        return None

    return asyncio.run(scenario())


def test_chatgpt_open_cancelled_before_headers_closes_its_client(
    auth_file: Path,  # noqa: F811
    closed: list[int],
) -> None:
    transport = _Hangs()
    backend = ChatGPTBackend(transport=transport)
    body = {"model": "gpt-6-luna", "input": [], "stream": True}

    raised = _cancel_after_start(backend._open(body), transport)

    assert isinstance(raised, asyncio.CancelledError)
    assert closed, "the client was left open after a pre-header cancellation"


def test_rest_open_cancelled_before_headers_closes_its_client(
    monkeypatch: pytest.MonkeyPatch,
    closed: list[int],
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    transport = _Hangs()
    upstream = Upstream(
        backend_id="openrouter",
        label="OpenRouter",
        env_var="OPENROUTER_API_KEY",
        key_path=lambda: Path("/nonexistent"),
        headers=lambda key: {"Authorization": f"Bearer {key}"},
        transport=transport,
    )

    raised = _cancel_after_start(
        upstream.open_stream("https://example.invalid/v1/chat/completions", {"model": "m"}),
        transport,
    )

    assert isinstance(raised, asyncio.CancelledError)
    assert closed, "the client was left open after a pre-header cancellation"


def test_chatgpt_error_body_cut_short_closes_its_client(
    auth_file: Path,  # noqa: F811
    closed: list[int],
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            headers={"content-type": "application/json"},
            stream=_BrokenBody(httpx.ReadError("connection reset by peer")),
        )

    backend = ChatGPTBackend(transport=HandlerTransport(handler))
    body = {"model": "gpt-6-luna", "input": [], "stream": True}

    with pytest.raises(GatewayError) as caught:
        asyncio.run(backend._open(body))

    assert caught.value.code == "chatgpt_unreachable"
    assert closed, "the client was left open after an interrupted error read"


def test_rest_error_body_cut_short_closes_its_client(
    monkeypatch: pytest.MonkeyPatch,
    closed: list[int],
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            headers={"content-type": "application/json"},
            stream=_BrokenBody(httpx.ReadError("connection reset by peer")),
        )

    upstream = Upstream(
        backend_id="openrouter",
        label="OpenRouter",
        env_var="OPENROUTER_API_KEY",
        key_path=lambda: Path("/nonexistent"),
        headers=lambda key: {"Authorization": f"Bearer {key}"},
        transport=HandlerTransport(handler),
    )

    with pytest.raises(GatewayError) as caught:
        asyncio.run(upstream.open_stream("https://example.invalid/v1/chat/completions", {}))

    assert caught.value.code == "openrouter_unreachable"
    assert closed, "the client was left open after an interrupted error read"


class _Other:
    """A fallback backend that must never be reached once a stream has started."""

    id = "claude-code"

    def __init__(self) -> None:
        self.calls = 0

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "kind": "cli", "cli_present": True, "login": "ok", "ready": True}

    async def list_models(self) -> list[dict[str, Any]]:
        return []

    async def model_reachable(self, model: str) -> bool | None:
        return True

    async def open_chat(self, payload: dict[str, Any], *, stream: bool) -> ChatUpstream:
        self.calls += 1
        raise AssertionError("a started stream must not fail over")


def test_a_partial_stream_is_not_retried_or_failed_over(
    auth_file: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One open, one execution: a stream that dies mid-answer is not re-sent."""
    monkeypatch.setenv("NEXUS_CHATGPT_OPEN_RETRIES", "4")
    monkeypatch.setattr(chatgpt_backend, "_open_backoff", lambda retry: 0.0)
    first = _sse(_text_events("hello there")[:2])
    opens: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        opens.append(request)
        return httpx.Response(
            200, headers=SSE, stream=_BrokenBody(httpx.ReadError("reset"), first=first)
        )

    primary = ChatGPTBackend(transport=HandlerTransport(handler))
    other = _Other()
    resolve = {"claude-code": other}.__getitem__
    backend = FailoverBackend(primary, ["chatgpt", "claude-code"], FailoverState(), 900.0, resolve)

    async def run() -> list[bytes]:
        upstream = await backend.open_chat({"model": "gpt-6-luna", "messages": []}, stream=True)
        assert upstream.stream is not None
        return [chunk async for chunk in upstream.stream]

    chunks = asyncio.run(run())
    text = b"".join(chunks).decode()

    assert len(opens) == 1, "the request was sent again after its stream had started"
    assert other.calls == 0, "a started stream failed over to another provider"
    assert "hel" in text
    assert '"code": "chatgpt_unreachable"' in text
    assert text.rstrip().endswith("data: [DONE]")
    assert text.count("[DONE]") == 1


def test_a_partial_stream_sends_the_prompt_exactly_once(
    auth_file: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The prompt reaches the provider once, even with retries and a chain configured."""
    monkeypatch.setenv("NEXUS_CHATGPT_OPEN_RETRIES", "4")
    monkeypatch.setattr(chatgpt_backend, "_open_backoff", lambda retry: 0.0)
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers=SSE,
            stream=_BrokenBody(httpx.ReadError("reset"), first=_sse(_text_events("hi")[:1])),
        )

    primary = ChatGPTBackend(transport=HandlerTransport(handler))
    other = _Other()
    resolve = {"claude-code": other}.__getitem__
    backend = FailoverBackend(primary, ["chatgpt", "claude-code"], FailoverState(), 900.0, resolve)

    async def run() -> None:
        upstream = await backend.open_chat(
            {"model": "gpt-6-luna", "messages": [{"role": "user", "content": "SECRET-PROMPT"}]},
            stream=True,
        )
        assert upstream.stream is not None
        async for _ in upstream.stream:
            pass

    asyncio.run(run())

    assert len(bodies) == 1
    assert other.calls == 0
    assert "SECRET-PROMPT" in json.dumps(bodies[0])
