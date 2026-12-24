"""Safety and routing contracts; real subscription exercise is separate."""

import asyncio
import base64
import io
import json
from pathlib import Path
from urllib.parse import quote

import pytest
from nexus import grok_images, images
from nexus.errors import GatewayError
from PIL import Image


def req(**kwargs):
    return images.parse_request(json.dumps({"prompt": "a rabbit", **kwargs}).encode())


def test_environment_blocks_paid_keys_and_imports(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "not-a-real-key")
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    monkeypatch.setenv("GROK_CONFIG_PATH", "/untrusted")
    env = grok_images.environment()
    assert "XAI_API_KEY" not in env and "OPENAI_API_KEY" not in env
    assert "GROK_CONFIG_PATH" not in env
    assert env["GROK_DISABLE_API_KEY_AUTH"] == "1"
    assert env["GROK_CURSOR_HOOKS_ENABLED"] == "false"
    assert json.loads(env["GROK_CONFIG"])["features"]["image_gen"] is True


@pytest.mark.parametrize("options", [{"n": 2}, {"background": "transparent"}])
def test_unsupported_options_do_not_start_process(options, monkeypatch):
    monkeypatch.setattr(
        "nexus.backends.cli_exec.resolve_binary",
        lambda *_: pytest.fail("must validate first"),
    )
    with pytest.raises(GatewayError):
        asyncio.run(grok_images.generate_one(req(**options)))


def test_openai_size_and_quality_are_not_rejected(monkeypatch):
    monkeypatch.setattr("nexus.backends.cli_exec.resolve_binary", lambda *_: None)
    with pytest.raises(GatewayError) as caught:
        asyncio.run(grok_images.generate_one(req(size="1024x1024", quality="high")))
    assert caught.value.code == "grok_not_ready"


def test_only_explicit_grok_route(monkeypatch):
    monkeypatch.setattr(images, "environ_get", lambda _: None)
    assert images.images_backend("chatgpt", grok_images.MODEL) == "grok-build"
    monkeypatch.setattr(images, "chatgpt_ready", lambda: True)
    assert images.images_backend("grok-build", "gpt-image-2") == "chatgpt"
    monkeypatch.setattr(images, "environ_get", lambda _: "off")
    with pytest.raises(GatewayError):
        images.images_backend("grok-build", grok_images.MODEL)


def test_artifact_containment_conversion_and_symlinks(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cwd = "/private/work"
    root = tmp_path / ".grok/sessions" / quote(cwd, safe="") / "s-1/images"
    root.mkdir(parents=True)
    p = root / "1.jpg"
    Image.new("RGB", (4, 4), "orange").save(p)
    raw = {"type": "ImageGen", "path": str(p)}
    result = grok_images.image_bytes(raw, "s-1", cwd, "png")
    assert result.startswith(b"\x89PNG")
    assert Image.open(io.BytesIO(result)).size == (4, 4)
    for session, path in [("s-2", p), ("s-1", root / "../images/1.jpg")]:
        with pytest.raises(GatewayError):
            grok_images.image_bytes({"type": "ImageGen", "path": str(path)}, session, cwd, "png")
    link = root / "2.jpg"
    link.symlink_to(p)
    with pytest.raises(OSError):
        grok_images.image_bytes({"type": "ImageGen", "path": str(link)}, "s-1", cwd, "png")


def test_generate_dispatch_and_mime_no_fallback(monkeypatch):
    async def fake(req):
        buf = io.BytesIO()
        Image.new("RGB", (2, 2)).save(buf, "JPEG")
        return [{"b64_json": base64.b64encode(buf.getvalue()).decode()}]

    monkeypatch.setattr(images, "environ_get", lambda _: None)
    monkeypatch.setattr(grok_images, "generate_one", fake)
    body, backend, route = asyncio.run(
        images.generate(
            json.dumps(
                {
                    "model": grok_images.MODEL,
                    "prompt": "test",
                    "output_format": "jpeg",
                    "response_format": "url",
                }
            ).encode(),
            active="chatgpt",
        )
    )
    assert backend == "grok-build" and route == "grok-build-acp"
    assert body["data"][0]["url"].startswith("data:image/jpeg;base64,")

    async def failed(req):
        raise GatewayError(502, "failed", "upstream_error", "test")

    monkeypatch.setattr(grok_images, "generate_one", failed)
    with pytest.raises(GatewayError):
        asyncio.run(
            images.generate(
                json.dumps({"model": grok_images.MODEL, "prompt": "test"}).encode(),
                active="chatgpt",
            )
        )


def test_revised_prompt_and_url_format(monkeypatch):
    async def fake(req):
        buf = io.BytesIO()
        Image.new("RGB", (2, 2)).save(buf, "PNG")
        return [
            {
                "b64_json": base64.b64encode(buf.getvalue()).decode(),
                "revised_prompt": req.get("prompt"),
            }
        ]

    monkeypatch.setattr(images, "environ_get", lambda _: None)
    monkeypatch.setattr(grok_images, "generate_one", fake)

    # b64 case
    body, backend, route = asyncio.run(
        images.generate(
            json.dumps(
                {
                    "model": grok_images.MODEL,
                    "prompt": "a red square",
                    "response_format": "b64_json",
                }
            ).encode(),
            active="chatgpt",
        )
    )
    assert "revised_prompt" in body["data"][0]
    assert body["data"][0]["revised_prompt"] == "a red square"

    # url case
    body, _, _ = asyncio.run(
        images.generate(
            json.dumps(
                {
                    "model": grok_images.MODEL,
                    "prompt": "a blue circle",
                    "response_format": "url",
                    "output_format": "png",
                }
            ).encode(),
            active="chatgpt",
        )
    )
    assert "revised_prompt" in body["data"][0]
    assert body["data"][0]["url"].startswith("data:image/png;base64,")
