"""Extração de texto e imagens de PDFs (MonkeyOCR, pypdf, Docling, Tesseract)."""
from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import Any

import httpx

from ragops.knowledge import text_processing as tp
from ragops.knowledge._common import (
    _ChunkRecord,
    logger,
)


_IMAGE_DESCRIPTION_PROMPT = (
    "Describe this image extracted from a technical book or document. "
    "State the type (diagram, chart, graph, screenshot, figure, table, photo), "
    "the main subject, key labels, technical concepts, and any data shown. "
    "Be specific and detailed so the description is searchable. Max 3 sentences."
)


class ExtractionMixin:
    # ── Text extraction & chunking ────────────────────────────────────────────

    def _extract_text(self, path: Path) -> str:
        text, _report = self._extract_text_with_report(path)
        return text

    def _extract_text_with_report(self, path: Path) -> tuple[str, dict[str, Any]]:
        """Extração em cascata — da mais rica para a mais simples.

        Pass 0 — MonkeyOCR  (sidecar em MONKEYOCR_API_URL; melhor para tabelas/fórmulas/multi-coluna)
        Pass 1 — pypdf      (camada de texto nativa; só é aceita se for utilizável — ver
                             tp.text_layer_quality. O pypdf devolve marcadores de página mesmo
                             em PDF escaneado, então "texto não vazio" não basta.)
        Pass 2 — Docling    (layout + tabelas; ENABLE_DOCLING_PDF_PARSER)
        Pass 3 — Tesseract  (OCR para PDFs escaneados; ENABLE_TESSERACT_PDF_OCR)
        Pass 4 — pypdf fraco (se nada melhor funcionou, usa o pouco texto que houver)
        Pass 5 — sidecar    (arquivo .txt ao lado do PDF, ground truth manual)
        """
        suffix = path.suffix.lower()
        report: dict[str, Any] = {
            "source_path": str(path),
            "file_name": path.name,
            "file_type": suffix or "unknown",
            "selected_engine": "",
            "used_monkeyocr": False,
            "output_dir": "",
            "files": [],
            "attempts": [],
        }

        def record_attempt(engine: str, text: str, **meta: Any) -> tuple[str, dict[str, Any]]:
            success = bool(text.strip())
            report["attempts"].append(
                {
                    "engine": engine,
                    "success": success,
                    **{key: value for key, value in meta.items() if value not in (None, "", [], {})},
                }
            )
            if success and not report["selected_engine"]:
                report["selected_engine"] = engine
                report["used_monkeyocr"] = engine == "monkeyocr"
                if meta.get("output_dir"):
                    report["output_dir"] = meta["output_dir"]
                if meta.get("files"):
                    report["files"] = meta["files"]
            return text, report

        if suffix == ".pdf":
            # ── Pass 0: MonkeyOCR sidecar (melhor qualidade) ──────────────────
            if self.settings.enable_monkeyocr_pdf_parser:
                text, meta = self._monkeyocr_with_report(path)
                text, report = record_attempt("monkeyocr", text, **meta)
                if text.strip():
                    return text, report

            # ── Pass 1: pypdf — aceito só se a camada de texto for utilizável ──
            pypdf_text = self._pypdf(path)
            quality = tp.text_layer_quality(pypdf_text) if pypdf_text else {"usable": False}
            report["text_layer"] = quality
            if quality.get("usable"):
                return record_attempt("pypdf", pypdf_text, **{"text_page_ratio": quality.get("text_page_ratio")})
            report["attempts"].append({"engine": "pypdf", "success": False, "reason": "camada de texto insuficiente", **quality})

            # ── Pass 2: Docling ───────────────────────────────────────────────
            if self.settings.enable_docling_pdf_parser:
                text = self._docling(path)
                text, report = record_attempt("docling", text)
                if text.strip():
                    return text, report

            # ── Pass 3: OCR (Tesseract via pdf2image) ─────────────────────────
            if self.settings.enable_tesseract_pdf_ocr:
                text = self._ocr_tesseract(path)
                if not tp.text_layer_quality(text).get("total_alnum_chars"):
                    text = ""
                text, report = record_attempt("tesseract", text)
                if text.strip():
                    return text, report

            # ── Pass 4: pypdf com pouco texto (melhor que nada) ───────────────
            if quality.get("total_alnum_chars"):
                report["warnings"] = [
                    "PDF com pouca camada de texto (provavelmente escaneado) e sem OCR disponível; "
                    "habilite ENABLE_TESSERACT_PDF_OCR ou MonkeyOCR para indexar o conteúdo completo."
                ]
                return record_attempt("pypdf-weak", pypdf_text)

        if suffix in {".txt", ".md"}:
            text = path.read_text(encoding="utf-8", errors="replace")
            text, report = record_attempt("plain-text", text)
            return text, report

        # ── Pass 5: sidecar ───────────────────────────────────────────────────
        for candidate in (Path(str(path) + ".txt"), path.with_suffix(".txt")):
            if candidate.exists():
                text = candidate.read_text(encoding="utf-8", errors="replace")
                text, report = record_attempt("sidecar-txt", text, sidecar_path=str(candidate))
                return text, report

        return "", report

    def _monkeyocr(self, path: Path) -> str:
        text, _meta = self._monkeyocr_with_report(path)
        return text

    def _monkeyocr_with_report(self, path: Path) -> tuple[str, dict[str, Any]]:
        """MonkeyOCR v1.5 via FastAPI sidecar local.

        Usa o paradigma SRR (Structure-Recognition-Relation): detecta primeiro os
        blocos de layout (onde?), depois classifica cada bloco (o quê?), depois
        prevê a relação de leitura (como está organizado?). É o melhor extrator
        disponível para artigos científicos com fórmulas LaTeX, tabelas complexas
        e layouts multi-coluna — supera Docling, Docling, Gemini 2.5-Pro e GPT-4o
        no OmniDocBench (Fev 2026).

        Para subir o sidecar:
            # Instala MonkeyOCR
            git clone https://github.com/Yuliang-Liu/MonkeyOCR
            cd MonkeyOCR && pip install -e .
            python tools/download_model.py -n MonkeyOCR-pro-1.2B   # 1.2B = ~4GB, roda em 8GB VRAM
            uvicorn api.main:app --port 8000                        # ou --port 7861 no Docker

        Endpoint usado: POST /parse  →  {success, output_dir, files}
        O markdown é lido do output_dir (mesmo host).

        Variável de ambiente:
            MONKEYOCR_API_URL  (padrão: http://localhost:8001)

        Retorna string vazia se o sidecar não estiver disponível (cascada para
        Docling automaticamente).
        """
        import os
        base_url = (
            self.settings.monkeyocr_api_url
            if self.settings.monkeyocr_api_url
            else os.environ.get("MONKEYOCR_API_URL", "http://localhost:8001")
        ).rstrip("/")
        try:
            with open(path, "rb") as fh:
                resp = httpx.post(
                    f"{base_url}/parse",
                    files={"file": (path.name, fh, "application/pdf")},
                    timeout=300.0,
                )
            if resp.status_code != 200:
                return "", {"endpoint": base_url, "status_code": resp.status_code}
            data = resp.json()
            if not data.get("success"):
                return "", {"endpoint": base_url, "status_code": resp.status_code}

            # MonkeyOCR /parse saves markdown to output_dir on disk (same machine).
            # Find the .md file and read it; fall back to .txt if no .md present.
            output_dir = data.get("output_dir")
            files = [str(item) for item in (data.get("files") or []) if isinstance(item, str)]
            if output_dir and Path(output_dir).is_dir():
                md_files = sorted(Path(output_dir).glob("**/*.md"))
                if md_files:
                    parts = [f.read_text(encoding="utf-8", errors="replace") for f in md_files]
                    return "\n\n".join(parts).strip(), {"endpoint": base_url, "output_dir": str(output_dir), "files": files}
                txt_files = sorted(Path(output_dir).glob("**/*.txt"))
                if txt_files:
                    parts = [f.read_text(encoding="utf-8", errors="replace") for f in txt_files]
                    return "\n\n".join(parts).strip(), {"endpoint": base_url, "output_dir": str(output_dir), "files": files}

            # Inline content fallback (older API shape)
            for key in ("content", "markdown", "text"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip(), {"endpoint": base_url, "output_dir": str(output_dir or ""), "files": files}
            return "", {"endpoint": base_url, "output_dir": str(output_dir or ""), "files": files}
        except Exception:
            # sidecar não está rodando — fallback silencioso para Docling
            return "", {"endpoint": base_url}

    @staticmethod
    def _docling(path: Path) -> str:
        """Docling: extrai Markdown estruturado preservando tabelas, colunas e cabeçalhos.
        É a melhor opção para artigos científicos com múltiplas colunas e figuras.
        Requer: pip install docling
        """
        try:
            from docling.document_converter import DocumentConverter  # type: ignore[import-untyped]
            converter = DocumentConverter()
            result = converter.convert(str(path))
            return result.document.export_to_markdown().strip()
        except Exception:
            return ""

    @staticmethod
    def _pypdf(path: Path) -> str:
        """pypdf: extrai a camada de texto nativa do PDF.
        Rápido e leve. Funciona bem em PDFs born-digital, falha em PDFs escaneados.
        Requer: pip install pypdf
        """
        try:
            from pypdf import PdfReader  # type: ignore[import-untyped]
            reader = PdfReader(str(path))
            parts = [
                f"[[PAGE_BREAK:{index + 1}]]\n{page.extract_text() or ''}"
                for index, page in enumerate(reader.pages)
            ]
            return "\n\n".join(parts).strip()
        except Exception:
            return ""

    @staticmethod
    def _ocr_tesseract(path: Path) -> str:
        """OCR via Tesseract + pdf2image.
        Usado quando o PDF é uma imagem escaneada (conteúdo em pixels, sem camada de texto).
        Requer: pip install pytesseract pdf2image  +  tesseract-ocr instalado no SO.
        """
        try:
            import pytesseract  # type: ignore[import-untyped]
            from pdf2image import convert_from_path  # type: ignore[import-untyped]
            images = convert_from_path(str(path), dpi=300)
            parts = [
                f"[[PAGE_BREAK:{index + 1}]]\n{pytesseract.image_to_string(img, lang='por+eng')}"
                for index, img in enumerate(images)
            ]
            return "\n\n".join(parts).strip()
        except Exception:
            return ""

    # ── Extração de imagens de PDFs ───────────────────────────────────────────

    def _images_root(self) -> Path:
        return Path(self.settings.knowledge_dir) / "images"

    def _extract_pdf_images(
        self,
        pdf_path: Path,
        doc_id: str,
        monkeyocr_output_dir: str = "",
        markdown_text: str = "",
        notes: list[str] | None = None,
    ) -> list[_ChunkRecord]:
        """Extrai imagens relevantes de um PDF como _ChunkRecord(chunk_kind="figure").

        1. MonkeyOCR output_dir (legendas vêm do markdown ![caption](arquivo))
        2. pypdf (imagens embutidas por página)

        Livros têm centenas de ícones, logos e enfeites repetidos. Por isso:
          * ignora imagens menores que PDF_IMAGE_MIN_BYTES ou com lado < PDF_IMAGE_MIN_SIDE px
          * deduplica por hash (o mesmo logo em toda página entra uma vez)
          * no máximo MAX_PDF_IMAGES_PER_DOC imagens e MAX_IMAGE_DESCRIPTIONS_PER_DOC
            chamadas de visão por documento
          * só descreve com Gemini se ENABLE_IMAGE_DESCRIPTION=true E o provedor for
            permitido pelo modo de confidencialidade
        As imagens ficam em KNOWLEDGE_DIR/images/{doc_id}/.
        """
        images_root = self._images_root()
        images_dir = images_root / doc_id
        if images_dir.exists():
            shutil.rmtree(images_dir, ignore_errors=True)
        images_dir.mkdir(parents=True, exist_ok=True)

        image_suffixes = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
        limit = max(0, int(self.settings.max_pdf_images_per_doc))
        describe_budget = [max(0, int(self.settings.max_image_descriptions_per_doc))]
        describer = (self.settings.image_description_provider or "ollama").strip().lower()
        can_describe = bool(self.settings.enable_image_description) and self.settings.allows_provider(
            "gemini" if describer == "gemini" else "ollama"
        )
        seen_hashes: set[str] = set()
        records: list[_ChunkRecord] = []

        def accept(data: bytes) -> bool:
            if len(data) < int(self.settings.pdf_image_min_bytes):
                return False
            digest = hashlib.sha1(data).hexdigest()
            if digest in seen_hashes:
                return False
            seen_hashes.add(digest)
            min_side = int(self.settings.pdf_image_min_side)
            if min_side > 0:
                try:
                    import io

                    from PIL import Image  # type: ignore[import-untyped]

                    with Image.open(io.BytesIO(data)) as image:
                        if min(image.size) < min_side:
                            return False
                except Exception:
                    pass  # formato que o PIL não abre: fica só o filtro por tamanho
            return True

        def add(dest: Path, caption: str, page_num: int | None) -> None:
            describe = can_describe and describe_budget[0] > 0
            if describe:
                describe_budget[0] -= 1
            content, description = self._build_figure_content(
                dest, caption, pdf_path.stem, page_num, describe=describe, notes=notes
            )
            label = caption or (description[:180] if description else "")
            records.append(_ChunkRecord(
                content=content,
                chunk_kind="figure",
                page_number=page_num,
                page_span=self._page_span(page_num),
                figure_caption=label or None,
                local_context=f"image_path:{dest}",
            ))

        # ── Estratégia 1: MonkeyOCR output_dir ───────────────────────────
        if monkeyocr_output_dir and Path(monkeyocr_output_dir).is_dir():
            caption_map: dict[str, str] = {}
            for match in re.finditer(r"!\[([^\]]*)\]\(([^)]+)\)", markdown_text):
                caption_map[Path(match.group(2).strip()).name] = match.group(1).strip()
            for img_file in sorted(Path(monkeyocr_output_dir).rglob("*")):
                if len(records) >= limit:
                    break
                if img_file.suffix.lower() not in image_suffixes or not img_file.is_file():
                    continue
                data = img_file.read_bytes()
                if not accept(data):
                    continue
                dest = images_dir / img_file.name
                dest.write_bytes(data)
                page_match = re.search(r"page[_-]?(\d+)", img_file.stem, re.IGNORECASE)
                add(dest, caption_map.get(img_file.name, ""), int(page_match.group(1)) if page_match else None)
            if records:
                return records

        # ── Estratégia 2: pypdf ──────────────────────────────────────────
        try:
            from pypdf import PdfReader  # type: ignore[import-untyped]

            reader = PdfReader(str(pdf_path))
            counter = 0
            for page_idx, page in enumerate(reader.pages):
                if len(records) >= limit:
                    break
                try:
                    page_images = list(page.images)
                except Exception:
                    continue
                for image in page_images:
                    if len(records) >= limit:
                        break
                    data = getattr(image, "data", b"") or b""
                    if not accept(data):
                        continue
                    counter += 1
                    ext = Path(getattr(image, "name", "") or "").suffix.lower() or ".png"
                    if ext not in image_suffixes:
                        ext = ".png"
                    dest = images_dir / f"page{page_idx + 1:03d}_img{counter:03d}{ext}"
                    dest.write_bytes(data)
                    add(dest, "", page_idx + 1)
        except Exception as exc:
            logger.warning("Extração de imagens via pypdf falhou para %s: %s", pdf_path.name, exc)

        return records

    def _build_figure_content(
        self,
        image_path: Path,
        caption: str,
        doc_title: str,
        page_num: int | None,
        *,
        describe: bool = False,
        notes: list[str] | None = None,
    ) -> tuple[str, str]:
        """Texto indexável de uma imagem: descrição (visão) + legenda. Retorna (conteúdo, descrição).

        Sem descrição e sem legenda o conteúdo fica vazio e a imagem não é indexada
        (antes virava um chunk "Documento: X | Página: N | Arquivo: ..." que só poluía a busca).
        """
        description = self._describe_image(image_path, notes) if describe else ""
        parts: list[str] = []
        if description:
            parts.append(description)
        if caption:
            parts.append(f"Legenda: {caption}")
        return " ".join(parts).strip(), description

    def _describe_image(self, image_path: Path, notes: list[str] | None = None) -> str:
        """Descreve uma imagem com o provedor configurado (IMAGE_DESCRIPTION_PROVIDER).

        Falhas não derrubam a ingestão, mas deixam uma nota em `notes` (a primeira de cada tipo)
        para virar aviso no resultado: sem isso a imagem some do índice em silêncio.
        """
        provider = (self.settings.image_description_provider or "ollama").strip().lower()
        try:
            if provider == "gemini":
                text = self._describe_image_gemini(image_path)
                if not text:
                    raise RuntimeError("sem resposta do Gemini (confira GEMINI_API_KEY ou GOOGLE_APPLICATION_CREDENTIALS)")
            else:
                text = self._describe_image_ollama(image_path)
                if not text:
                    raise RuntimeError(f"o modelo {self.settings.ollama_vision_model} respondeu vazio")
            return text
        except Exception as exc:
            message = f"Descrição de imagem via {provider} falhou: {exc}"
            logger.warning(message)
            if notes is not None and message not in notes:
                notes.append(message)
            return ""

    def _describe_image_ollama(self, image_path: Path) -> str:
        """Descreve uma imagem com um modelo de visão local no Ollama (padrão: gemma4)."""
        import base64 as _b64

        model = self.settings.ollama_vision_model
        base = self.settings.ollama_base_url.rstrip("/")
        payload = {
            "model": model,
            "stream": False,
            "think": False,
            "options": {"num_predict": 240, "temperature": 0.2},
            "messages": [
                {
                    "role": "user",
                    "content": _IMAGE_DESCRIPTION_PROMPT,
                    "images": [_b64.b64encode(image_path.read_bytes()).decode("utf-8")],
                }
            ],
        }
        timeout = httpx.Timeout(connect=10.0, read=float(self.settings.image_description_timeout_seconds), write=60.0, pool=10.0)
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(f"{base}/api/chat", json=payload)
        except httpx.ConnectError as exc:
            raise RuntimeError(f"Ollama indisponível em {base}") from exc
        if resp.status_code == 404:
            raise RuntimeError(f"modelo '{model}' não encontrado no Ollama (rode: ollama pull {model})")
        resp.raise_for_status()
        return str((resp.json().get("message") or {}).get("content") or "").strip()

    def _describe_image_gemini(self, image_path: Path) -> str:
        """Descreve uma imagem via Gemini Vision (Vertex AI ou chave direta).
        Retorna string vazia se nenhuma credencial disponível.
        """
        import base64 as _b64

        _MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}
        mime = _MIME.get(image_path.suffix.lower(), "image/png")

        try:
            b64_data = _b64.b64encode(image_path.read_bytes()).decode("utf-8")
        except Exception:
            return ""

        prompt = _IMAGE_DESCRIPTION_PROMPT

        payload: dict = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": mime, "data": b64_data}},
                    ],
                }
            ],
            "generationConfig": {"responseMimeType": "text/plain"},
        }

        timeout = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=10.0)

        # Tenta Vertex AI primeiro (GCP service account)
        try:
            from ragops.providers.google_vertex_auth import GoogleVertexAuth
            auth = GoogleVertexAuth(self.settings)
            if auth.is_available():
                url = auth.build_generate_content_url(self.settings.gemini_model)
                with httpx.Client(timeout=timeout) as client:
                    resp = client.post(url, headers=auth.build_headers(), json=payload)
                    resp.raise_for_status()
                    for candidate in resp.json().get("candidates", []):
                        for part in candidate.get("content", {}).get("parts", []):
                            if part.get("text"):
                                return str(part["text"]).strip()
        except Exception:
            pass

        # Fallback: Gemini direct API key
        if self.settings.gemini_api_key:
            try:
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models"
                    f"/{self.settings.gemini_model}:generateContent"
                )
                with httpx.Client(timeout=timeout) as client:
                    resp = client.post(url, params={"key": self.settings.gemini_api_key}, json=payload)
                    resp.raise_for_status()
                    for candidate in resp.json().get("candidates", []):
                        for part in candidate.get("content", {}).get("parts", []):
                            if part.get("text"):
                                return str(part["text"]).strip()
            except Exception:
                pass

        return ""
