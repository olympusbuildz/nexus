"""A dropped or silent upstream ends the request in seconds, never a hang.

The stalled-upstream cases use a real loopback socket, because only a real socket
exercises httpx's read timeout; everything else stays in-process.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from nexus.app import create_app
from nexus.backends.chatgpt import ChatGPTBackend
from nexus.backends.openrouter import OpenRouterBackend
from nexus.backends.upstream import http_timeout
from nexus.config import upstream_connect_timeout

from tests import conftest
from tests.test_chatgpt import _sse, _text_events, auth_file  # noqa: F401
from tests.transport import HandlerTransport

SSE_HEAD = (
    b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"
)


def _chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


class _StalledUpstream:
    """Loopback HTTP server: /models is a 404, /responses sends ``first`` then goes silent."""

    def __init__(self, first: bytes) -> None:
        self.first = first
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = int(self.sock.getsockname()[1])
        self.held: list[socket.socket] = []
        self.stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            head = b""
            while b"\r\n\r\n" not in head:
                part = conn.recv(65536)
                if not part:
                    break
                head += part
            if b" /responses" not in head.split(b"\r\n", 1)[0]:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\ncontent-length: 0\r\n\r\n")
                conn.close()
                continue
            if self.first:
                conn.sendall(self.first)
            self.held.append(conn)

    def close(self) -> None:
        self.stop.set()
        for conn in self.held:
            conn.close()
        self.sock.close()


@pytest.fixture
def loopback_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", conftest._ORIGINAL_CONNECT)
    monkeypatch.setattr(socket, "create_connection", conftest._ORIGINAL_CREATE_CONNECTION)


@contextmanager
def _stalled(monkeypatch: pytest.MonkeyPatch, first: bytes) -> Iterator[_StalledUpstream]:
    server = _StalledUpstream(first)
    monkeypatch.setenv("NEXUS_CHATGPT_BASE", f"http://127.0.0.1:{server.port}")
    monkeypatch.setenv("NEXUS_UPSTREAM_TIMEOUT", "1")
    try:
        yield server
    finally:
        server.close()


def _chat(headers: dict[str, str], *, stream: bool) -> tuple[httpx.Response, float]:
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": stream}
    app = create_app(backend=ChatGPTBackend())
    with TestClient(app, raise_server_exceptions=False) as client:
        started = time.monotonic()
        response = client.post("/v1/chat/completions", json=body, headers=headers)
        return response, time.monotonic() - started


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_an_upstream_that_never_answers_is_a_prompt_504(
    stream: bool,
    monkeypatch: pytest.MonkeyPatch,
    loopback_network: None,
    auth_file: Path,  # noqa: F811
    auth_header: dict[str, str],
) -> None:
    with _stalled(monkeypatch, b""):
        response, elapsed = _chat(auth_header, stream=stream)
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "chatgpt_timeout"
    assert elapsed < 5


def test_a_stream_that_goes_silent_mid_response_ends_with_an_error_and_done(
    monkeypatch: pytest.MonkeyPatch,
    loopback_network: None,
    auth_file: Path,  # noqa: F811
    auth_header: dict[str, str],
) -> None:
    first = SSE_HEAD + _chunk(_sse(_text_events("hello there")[:2]))
    with _stalled(monkeypatch, first):
        response, elapsed = _chat(auth_header, stream=True)
    assert response.status_code == 200
    assert '"code": "chatgpt_timeout"' in response.text
    assert response.text.rstrip().endswith("data: [DONE]")
    assert response.text.count("[DONE]") == 1
    assert elapsed < 5


def test_connect_gets_its_own_short_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    timeout = http_timeout(120.0)
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (
        10.0,
        120.0,
        120.0,
        120.0,
    )
    assert http_timeout(2.0).connect == 2.0
    monkeypatch.setenv("NEXUS_UPSTREAM_CONNECT_TIMEOUT", "3")
    assert upstream_connect_timeout() == 3.0
    monkeypatch.setenv("NEXUS_UPSTREAM_CONNECT_TIMEOUT", "nope")
    assert upstream_connect_timeout() == 10.0
    monkeypatch.setenv("NEXUS_UPSTREAM_TIMEOUT", "5")
    monkeypatch.setenv("NEXUS_UPSTREAM_CONNECT_TIMEOUT", "30")
    assert upstream_connect_timeout() == 5.0


def test_both_upstream_clients_use_the_connect_budget() -> None:
    assert ChatGPTBackend()._client(120.0).timeout.connect == 10.0
    assert OpenRouterBackend()._http.client().timeout.connect == 10.0


TEXT = b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'


class _Dropped(httpx.AsyncByteStream):
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __aiter__(self):  # type: ignore[override]
        yield TEXT
        raise self.error


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (httpx.ReadError("connection reset by peer"), "openrouter_unreachable"),
        (httpx.ReadTimeout("timed out"), "openrouter_timeout"),
    ],
    ids=["reset", "read-timeout"],
)
def test_rest_stream_dropped_mid_response_ends_with_an_error_and_done(
    error: Exception,
    code: str,
    auth_header: dict[str, str],
    openrouter_key: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        headers = {"content-type": "text/event-stream"}
        return httpx.Response(200, headers=headers, stream=_Dropped(error))

    backend = OpenRouterBackend(transport=HandlerTransport(handler))
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": True}
    with TestClient(create_app(backend=backend), raise_server_exceptions=False) as client:
        response = client.post("/v1/chat/completions", headers=auth_header, json=body)
    assert response.status_code == 200
    assert response.content.startswith(TEXT)
    assert f'"code": "{code}"' in response.text
    assert response.text.rstrip().endswith("data: [DONE]")
    assert response.text.count("[DONE]") == 1
