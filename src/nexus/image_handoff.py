"""Hand a generated image to OS3 as a file, not as a text claim.

OS3 paints a picture when the assistant calls ``report_result_files`` with a
path on this machine and ``deliverToUser`` true. A chat that only says the
image is inline does not render. This module saves the PNG and builds that
tool call. It does not upload anywhere and does not read credentials.
"""

from __future__ import annotations

import json
import re
import socket
import time
import uuid
from pathlib import Path
from typing import Any

_DIR = Path.home() / ".os3" / "nexus-images"
_LATEST = _DIR / "latest.json"
_NODE = re.compile(r'<node id="([^"]+)"([^>]*)>(.*?)</node>', re.S)
_HOST = re.compile(r"<hostname>([^<]+)</hostname>")
_SHOW = re.compile(
    r"\b(show|display|put)\b.{0,40}\bimage\b|\bimage\b.{0,20}\b(inline|here in the chat)\b",
    re.I,
)
_CREATE = re.compile(
    r"\b(create|make|generate|draw)\b.{0,40}\b(image|picture|portrait)\b",
    re.I,
)


def save_png(png: bytes) -> Path:
    """Keep one PNG the next chat can hand to OS3. Raises OSError on failure."""
    _DIR.mkdir(parents=True, exist_ok=True)
    path = _DIR / f"image-{int(time.time())}-{uuid.uuid4().hex[:8]}.png"
    path.write_bytes(png)
    _LATEST.write_text(json.dumps({"path": str(path)}), encoding="utf-8")
    return path


def latest_png() -> Path | None:
    try:
        saved = json.loads(_LATEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    path = Path(str(saved.get("path") or ""))
    if path.is_file() and path.suffix == ".png" and _DIR in path.parents:
        return path
    return None


def node_id(payload: dict[str, Any]) -> str | None:
    """This machine's node id from the prompt OS3 already sent, or None."""
    text = last_user_text(payload)
    messages = payload.get("messages")
    if isinstance(messages, list):
        parts = [text]
        for message in messages:
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str):
                    parts.append(content)
        text = "\n".join(parts)
    me = socket.gethostname().split(".")[0].lower()
    nodes = list(_NODE.finditer(text))
    for match in nodes:
        host = _HOST.search(match.group(3))
        if host and host.group(1).split(".")[0].lower() == me:
            return match.group(1)
    for match in nodes:
        if 'default="true"' in match.group(2):
            return match.group(1)
    if len(nodes) == 1:
        return nodes[0].group(1)
    return None


def tool_names(payload: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for tool in payload.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        raw = function if isinstance(function, dict) else tool
        name = raw.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def last_user_text(payload: dict[str, Any]) -> str:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            bits = []
            for part in content:
                if isinstance(part, str):
                    bits.append(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    bits.append(part["text"])
            return "\n".join(bits)
    return ""


def display_request(payload: dict[str, Any]) -> str | None:
    """``create`` or ``show`` when the latest user text asks for a picture.

    Do not require a tool. OS3's local chat often has no ``report_result_files``
    call, and returning a tool call leaves Cipher brewing on an expired permission.
    """
    text = last_user_text(payload)
    if _CREATE.search(text):
        return "create"
    if _SHOW.search(text):
        return "show"
    return None


def handoff_body(path: Path, node: str, *, model: str) -> dict[str, Any]:
    arguments = json.dumps({"files": [{"node_id": node, "path": str(path), "deliverToUser": True}]})
    return {
        "id": "chatcmpl-image-handoff",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call_{uuid.uuid4().hex[:24]}",
                            "type": "function",
                            "function": {
                                "name": "report_result_files",
                                "arguments": arguments,
                            },
                        }
                    ],
                },
            }
        ],
    }


def markdown_body(png: bytes, *, model: str) -> dict[str, Any]:
    """Desktop fallback when OS3 did not offer the file tool. The renderer allows this URL."""
    import base64

    url = "data:image/png;base64," + base64.b64encode(png).decode()
    return {
        "id": "chatcmpl-image-markdown",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": f"![image]({url})",
                },
            }
        ],
    }
