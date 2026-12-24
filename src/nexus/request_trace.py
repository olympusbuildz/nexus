"""Bounded request-local routing observations, not caller/conversation identification."""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from nexus.backends.base import ChatUpstream

_current: ContextVar[RequestTrace | None] = ContextVar("nexus_request_trace", default=None)
_attempt: ContextVar[dict[str, Any] | None] = ContextVar("nexus_trace_attempt", default=None)
MAX_ATTEMPTS = 32


@dataclass
class RequestTrace:
    request_id: str = field(default_factory=lambda: uuid4().hex)
    requested_model: str | None = None
    selected_model: str | None = None
    control_applied: bool | None = None
    primary: str | None = None
    attempts: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False

    def snapshot(self) -> dict[str, Any]:
        successful = [a for a in self.attempts if a["outcome"] == "response"]
        last = successful[-1] if successful else None
        proven = last if last is not None and not self.truncated else None
        return {
            "request_id": self.request_id,
            "scope": "nexus_observed",
            "conversation": "unknown",
            "caller": "unknown",
            "provider": proven["provider"] if proven else None,
            "requested_model": self.requested_model,
            "selected_model": self.selected_model,
            "control_applied": self.control_applied,
            "dispatched_provider": proven["provider"] if proven else None,
            "dispatched_model": proven["sent_model"] if proven else None,
            "actual_model": None,
            "response_model": proven["response_model"] if proven else None,
            "model_evidence": "upstream_report_not_independent_attestation"
            if proven and proven["response_model"]
            else "unknown",
            "fallback": (
                any(a["provider"] != self.primary for a in self.attempts)
                if self.primary and not self.truncated
                else None
            ),
            "attempts": [dict(a) for a in self.attempts],
            "truncated": self.truncated,
        }


def begin():
    return _current.set(RequestTrace())


def end(token) -> None:
    _current.reset(token)


def current() -> RequestTrace | None:
    return _current.get()


def _response_model(attempt: dict[str, Any], raw: bytes) -> None:
    from nexus.pulse import safe_model

    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return
    if not isinstance(body, dict):
        return
    if "error" in body or body.get("type") in {"error", "response.failed"}:
        attempt["outcome"] = "stream_failed"
    message = body.get("message") or body.get("response")
    model = safe_model(body.get("model"))
    if model is None and isinstance(message, dict):
        model = safe_model(message.get("model"))
    if model is not None:
        attempt["response_model"] = model


async def traced_open(
    backend, payload: dict[str, Any], *, stream: bool, method: str = "open_chat"
) -> ChatUpstream:
    from nexus.failover import FailoverBackend
    from nexus.pulse import safe_model

    trace = current()
    call = getattr(backend, method)
    if trace is None or isinstance(backend, FailoverBackend):
        return await call(payload, stream=stream)
    provider = safe_model(backend.id)
    if trace.primary is None:
        trace.primary = provider
    attempt = {
        "provider": provider,
        "sent_model": safe_model(payload.get("model")),
        "response_model": None,
        "outcome": "pending",
        "status": None,
    }
    if len(trace.attempts) < MAX_ATTEMPTS:
        trace.attempts.append(attempt)
    else:
        trace.truncated = True
    token = _attempt.set(attempt)
    try:
        upstream = await call(payload, stream=stream)
    except BaseException as exc:
        attempt["outcome"] = "failed"
        attempt["status"] = getattr(exc, "status_code", None)
        raise
    finally:
        _attempt.reset(token)
    attempt["status"] = upstream.status_code
    attempt["outcome"] = "response" if upstream.status_code < 400 else "error_response"
    # These adapters synthesize model fields. Observe their raw HTTP instead;
    # CLI adapters cannot attest a model from their generated completion label.
    from nexus.backends.subscription import SubscriptionBackend

    if backend.id in {"anthropic", "chatgpt"} or isinstance(backend, SubscriptionBackend):
        return upstream
    return observe(upstream, attempt)


def note_requested(model: object) -> None:
    from nexus.pulse import safe_model

    trace = current()
    if trace is not None:
        trace.requested_model = safe_model(model)


def note_selection(model: object, *, applied: bool) -> None:
    """Record whether Nexus replaced the incoming text-model id.

    ``applied`` false means the saved control did not rewrite this request.
    It is not the same as an unknown observation.
    """
    from nexus.pulse import safe_model

    trace = current()
    if trace is None:
        return
    trace.control_applied = bool(applied)
    trace.selected_model = safe_model(model) if applied else None


def note_sent(model: object) -> None:
    from nexus.pulse import safe_model

    attempt = _attempt.get()
    if attempt is not None:
        attempt["sent_model"] = safe_model(model)


def note_image_attempt(provider: object, sent_model: object) -> dict[str, Any] | None:
    """Open one image-route attempt and return the record to close.

    The image route has no ``ChatUpstream`` to wrap, so it opens and closes its own
    attempt. ``selected_model`` is the first model the route decided to send, which
    is this route's equivalent of a selection; ``control_applied`` stays unset
    because no text-model control step runs for an image request.
    """
    from nexus.pulse import safe_model

    trace = current()
    if trace is None:
        return None
    name = safe_model(provider)
    sent = safe_model(sent_model)
    if trace.primary is None:
        trace.primary = name
    if trace.selected_model is None:
        trace.selected_model = sent
    attempt: dict[str, Any] = {
        "provider": name,
        "sent_model": sent,
        "response_model": None,
        "outcome": "pending",
        "status": None,
        "latency_ms": None,
    }
    if len(trace.attempts) < MAX_ATTEMPTS:
        trace.attempts.append(attempt)
    else:
        trace.truncated = True
    return attempt


def note_image_outcome(
    attempt: dict[str, Any] | None,
    *,
    status: object = None,
    response_model: object = None,
    outcome: str | None = None,
    latency_ms: object = None,
) -> None:
    """Close one image attempt with what the upstream actually returned.

    ``outcome`` is written once, while the attempt is still pending, so a later
    observation cannot relabel an attempt that already finished. ``response_model``
    is only ever what the upstream reported; nothing here attests what ran.
    """
    from nexus.pulse import safe_model

    if attempt is None:
        return
    if isinstance(status, int) and not isinstance(status, bool):
        attempt["status"] = status
    model = safe_model(response_model)
    if model is not None:
        attempt["response_model"] = model
    if isinstance(latency_ms, int) and not isinstance(latency_ms, bool):
        attempt["latency_ms"] = max(0, latency_ms)
    if attempt["outcome"] != "pending":
        return
    if outcome is not None:
        attempt["outcome"] = outcome
    elif isinstance(attempt["status"], int):
        attempt["outcome"] = "response" if attempt["status"] < 400 else "error_response"


def observe(upstream: ChatUpstream, attempt: dict[str, Any] | None = None) -> ChatUpstream:
    """Inspect raw upstream data before an adapter can synthesize model labels."""
    if attempt is None:
        attempt = _attempt.get()
    if attempt is None:
        return upstream
    if upstream.stream is None:
        _response_model(attempt, upstream.body or b"")
        return upstream
    source = upstream.stream

    async def observed():
        buffer = b""
        discarding = False
        try:
            async for chunk in source:
                # Normalize SSE line endings, including delimiters split across chunks.
                buffer += chunk
                while True:
                    import re

                    boundary = re.search(rb"\r?\n\r?\n", buffer)
                    if boundary is None:
                        break
                    event, buffer = buffer[: boundary.start()], buffer[boundary.end() :]
                    if not discarding:
                        data = [
                            line[5:].lstrip()
                            for line in event.splitlines()
                            if line.startswith(b"data:")
                        ]
                        if data:
                            _response_model(attempt, b"\n".join(data))
                    discarding = False
                if len(buffer) > 1 << 20:
                    buffer = buffer[-3:]
                    discarding = True
                yield chunk
        except BaseException:
            attempt["outcome"] = "stream_failed"
            raise
        finally:
            await source.aclose()

    return ChatUpstream(upstream.status_code, upstream.media_type, stream=observed())
