from __future__ import annotations

from pathlib import Path

import httpx

from ragops.core.config import Settings
from ragops.knowledge.extraction import ExtractionMixin


class _Extractor(ExtractionMixin):
    def __init__(self, **overrides) -> None:
        values = {"ENABLE_IMAGE_DESCRIPTION": True, **overrides}
        self.settings = Settings(_env_file=None, **values)


def _image(tmp_path: Path) -> Path:
    path = tmp_path / "figura.png"
    path.write_bytes(b"\x89PNG fake image bytes")
    return path


def _mock_ollama(monkeypatch, handler):
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *args, **kwargs: real_client(*args, transport=httpx.MockTransport(handler), **kwargs),
    )


def test_defaults_use_local_gemma4():
    settings = Settings(_env_file=None)
    assert settings.image_description_provider == "ollama"
    assert settings.ollama_vision_model == "gemma4:latest"


def test_describes_image_with_local_ollama_model(tmp_path, monkeypatch):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"message": {"content": "Diagrama de replicação com líder e seguidores."}})

    _mock_ollama(monkeypatch, handler)
    notes: list[str] = []
    content, description = _Extractor()._build_figure_content(
        _image(tmp_path), "Figura 3.1", "livro", 12, describe=True, notes=notes
    )

    assert seen["url"].endswith("/api/chat")
    assert seen["body"]["model"] == "gemma4:latest"
    assert seen["body"]["stream"] is False and seen["body"]["think"] is False
    assert seen["body"]["messages"][0]["images"]
    assert description == "Diagrama de replicação com líder e seguidores."
    assert "Legenda: Figura 3.1" in content
    assert notes == []


def test_missing_model_leaves_a_note_instead_of_failing_silently(tmp_path, monkeypatch):
    _mock_ollama(monkeypatch, lambda request: httpx.Response(404, json={"error": "model not found"}))
    notes: list[str] = []
    content, description = _Extractor()._build_figure_content(
        _image(tmp_path), "", "livro", 1, describe=True, notes=notes
    )

    assert content == "" and description == ""
    assert len(notes) == 1
    assert "ollama pull gemma4:latest" in notes[0]


def test_ollama_down_is_reported(tmp_path, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    _mock_ollama(monkeypatch, handler)
    notes: list[str] = []
    _Extractor()._build_figure_content(_image(tmp_path), "", "livro", 1, describe=True, notes=notes)
    assert notes and "indisponível" in notes[0]


def test_gemini_without_credentials_is_reported(tmp_path):
    notes: list[str] = []
    extractor = _Extractor(IMAGE_DESCRIPTION_PROVIDER="gemini")
    extractor._describe_image_gemini = lambda path: ""  # type: ignore[method-assign]
    assert extractor._describe_image(_image(tmp_path), notes) == ""
    assert notes and "GEMINI_API_KEY" in notes[0]

