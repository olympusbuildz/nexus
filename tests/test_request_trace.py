"""Offline provenance fixtures: no provider calls or conversation attribution."""

import asyncio
import json

import pytest
from nexus import request_trace as rt
from nexus.backends.base import ChatUpstream
from nexus.errors import GatewayError
from nexus.failover import FailoverBackend, FailoverState


class Fake:
    def __init__(self, name="openai", model=None, fail=False):
        self.id, self.model, self.fail = name, model, fail

    def describe(self):
        return {"ready": True, "kind": "rest", "key_present": True}

    async def open_chat(self, payload, *, stream):
        await asyncio.sleep(0)
        if self.fail:
            raise GatewayError(429, "limit", "rate_limit_error", "codex_usage_limit")
        body = {"model": self.model} if self.model else {}
        return ChatUpstream(200, "application/json", json.dumps(body).encode())


def run(coro):
    return asyncio.run(coro)


def test_concurrent_isolation_and_unknown_identity():
    async def one(model):
        token = rt.begin()
        try:
            rt.note_requested(model)
            await rt.traced_open(Fake(model=model + "-reported"), {"model": model}, stream=False)
            return rt.current().snapshot()
        finally:
            rt.end(token)

    async def both():
        return await asyncio.gather(one("a"), one("b"))

    a, b = run(both())
    assert a["request_id"] != b["request_id"]
    for trace, model in ((a, "a"), (b, "b")):
        assert trace["requested_model"] == model
        assert trace["attempts"][0]["sent_model"] == model
        assert trace["response_model"] == model + "-reported"
        assert trace["actual_model"] is None
        assert trace["conversation"] == trace["caller"] == "unknown"
    assert rt.current() is None


def test_fallback_attempt_order():
    async def scenario():
        token = rt.begin()
        try:
            primary = Fake("codex", fail=True)
            fallback = Fake("openrouter", model="upstream-model")
            backend = FailoverBackend(
                primary, ["codex", "openrouter"], FailoverState(), 900, lambda _: fallback
            )
            await rt.traced_open(backend, {"model": "asked"}, stream=False)
            return rt.current().snapshot()
        finally:
            rt.end(token)

    trace = run(scenario())
    assert [a["provider"] for a in trace["attempts"]] == ["codex", "openrouter"]
    assert trace["attempts"][0]["status"] == 429
    assert trace["fallback"] is True
    assert trace["provider"] == "openrouter"
    assert trace["response_model"] == "upstream-model"


@pytest.mark.parametrize("name", ["anthropic", "chatgpt"])
def test_generated_labels_are_not_provider_evidence(name):
    async def scenario():
        token = rt.begin()
        try:
            await rt.traced_open(Fake(name, model="synthetic"), {"model": "sent"}, stream=False)
            return rt.current().snapshot()
        finally:
            rt.end(token)

    trace = run(scenario())
    assert trace["response_model"] is None
    assert trace["model_evidence"] == "unknown"


@pytest.mark.parametrize("nested", [None, "message", "response"])
def test_raw_adapter_models_and_sent_remap(nested):
    class Adapter(Fake):
        async def open_chat(self, payload, *, stream):
            rt.note_sent("remapped")
            body = {"model": "reported"}
            if nested:
                body = {nested: body}
            rt.observe(ChatUpstream(200, "application/json", json.dumps(body).encode()))
            return ChatUpstream(200, "application/json", b'{"model":"synthetic"}')

    async def scenario():
        token = rt.begin()
        try:
            await rt.traced_open(Adapter("chatgpt"), {"model": "asked"}, stream=False)
            return rt.current().snapshot()
        finally:
            rt.end(token)

    trace = run(scenario())
    assert trace["response_model"] == "reported"
    assert trace["attempts"][0]["sent_model"] == "remapped"


@pytest.mark.parametrize("failed", [False, True])
def test_split_sse_and_failure(failed):
    class Streaming(Fake):
        async def open_chat(self, payload, *, stream):
            async def chunks():
                for chunk in [b'data: {"model":"re', b'ported"}\r', b"\n\r\n"]:
                    yield chunk
                if failed:
                    yield b'data: {"error":{"message":"failed"}}\n\n'

            return ChatUpstream(200, "text/event-stream", stream=chunks())

    async def scenario():
        token = rt.begin()
        try:
            upstream = await rt.traced_open(Streaming(), {}, stream=True)
            data = b"".join([c async for c in upstream.stream])
            return rt.current().snapshot(), data
        finally:
            rt.end(token)

    trace, data = run(scenario())
    assert b"reported" in data
    assert trace["attempts"][0]["response_model"] == "reported"
    assert trace["response_model"] == (None if failed else "reported")


def test_attempt_bound_does_not_claim_final_provider():
    async def scenario():
        token = rt.begin()
        try:
            for _ in range(rt.MAX_ATTEMPTS + 1):
                await rt.traced_open(Fake(model="reported"), {}, stream=False)
            return rt.current().snapshot()
        finally:
            rt.end(token)

    trace = run(scenario())
    assert len(trace["attempts"]) == rt.MAX_ATTEMPTS
    assert trace["truncated"] is True
    assert trace["provider"] is trace["response_model"] is trace["fallback"] is None
