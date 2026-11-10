"""The model sees the plot, not only the sentence "1 plot(s)"."""

from __future__ import annotations

from pathlib import Path

from loom.agent.model import _image_block, _to_message
from loom.agent.transcript import TOOL, TranscriptEntry


def _png(tmp_path: Path, name: str = "plot-1.png") -> Path:
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    return path


def test_a_tool_answer_with_a_plot_carries_the_image(tmp_path: Path) -> None:
    entry = TranscriptEntry(role=TOOL, content="run_python: 1 plot(s)", tool_call_id="call-1")

    message = _to_message(entry, [(_png(tmp_path), "image/png")])

    assert isinstance(message.content, list)
    assert message.content[0] == {"type": "text", "text": "run_python: 1 plot(s)"}
    url = message.content[1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")


def test_a_missing_or_unreadable_image_degrades_to_text(tmp_path: Path) -> None:
    entry = TranscriptEntry(role=TOOL, content="run_python: 1 plot(s)", tool_call_id="call-1")

    message = _to_message(entry, [(str(tmp_path / "gone.png"), "image/png")])

    assert message.content == "run_python: 1 plot(s)"


def test_an_oversized_image_is_not_inlined(tmp_path: Path, monkeypatch) -> None:
    from loom.agent import model

    path = _png(tmp_path)
    monkeypatch.setattr(model, "_MAX_INLINE_IMAGE_BYTES", 8)

    assert _image_block(str(path), "image/png") is None


def test_a_tool_answer_without_images_keeps_the_plain_text() -> None:
    entry = TranscriptEntry(role=TOOL, content="ok", tool_call_id="call-1")

    assert _to_message(entry).content == "ok"
