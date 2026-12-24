"""OS3 shows a picture only after report_result_files, not after a text claim."""

from __future__ import annotations

import json
from pathlib import Path

from nexus.image_handoff import display_request, handoff_body, node_id, save_png


def test_node_id_matches_this_machine(monkeypatch) -> None:
    monkeypatch.setattr("nexus.image_handoff.socket.gethostname", lambda: "test-host.local")
    payload = {
        "messages": [
            {
                "role": "system",
                "content": '<node id="other" default="true"><hostname>elsewhere</hostname></node>'
                '<node id="mini"><hostname>test-host.local</hostname></node>',
            }
        ]
    }
    assert node_id(payload) == "mini"


def test_show_request_is_not_a_plain_chat() -> None:
    assert display_request({"messages": [{"role": "user", "content": "hi"}]}) is None
    shown = {"messages": [{"role": "user", "content": "display the image you made"}]}
    assert display_request(shown) == "show"
    created = {"messages": [{"role": "user", "content": "create an image of a red circle"}]}
    assert display_request(created) == "create"


def test_handoff_points_at_the_saved_png(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("nexus.image_handoff._DIR", tmp_path)
    monkeypatch.setattr("nexus.image_handoff._LATEST", tmp_path / "latest.json")
    png = b"\x89PNG\r\n\x1a\n" + b"not-a-real-body"
    path = save_png(png)
    body = handoff_body(path, "mini", model="grok-4.6")
    call = body["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "report_result_files"
    files = json.loads(call["function"]["arguments"])["files"]
    assert files == [{"node_id": "mini", "path": str(path), "deliverToUser": True}]
    assert path.read_bytes() == png
