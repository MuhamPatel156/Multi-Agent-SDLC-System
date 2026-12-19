"""Tests for 20,000+ word requirements briefs and PDF text + OCR extraction."""

from __future__ import annotations

import os
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from multi_agent_sdlc.agents.provider import MockProvider, ModelGateway
from multi_agent_sdlc.core.limits import MAX_REQUIREMENTS_CHARS
from multi_agent_sdlc.core.settings import get_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import get_db, make_engine
from multi_agent_sdlc.documents.pdf_extractor import PdfExtractionError, extract_pdf_text_and_ocr
from multi_agent_sdlc.main import app
from multi_agent_sdlc.security.rate_limit import rate_limiter


def _build_mixed_pdf_bytes() -> bytes:
    """Build a 3-page PDF with native text, an embedded image, and a scanned page."""
    import pymupdf

    # Render a small high-contrast image containing text for OCR testing.
    def _make_text_png(label: str) -> bytes:
        tmp_doc = pymupdf.open()
        tmp_page = tmp_doc.new_page(width=420, height=120)
        tmp_page.insert_text((20, 70), label, fontsize=22, color=(0, 0, 0))
        pix = tmp_page.get_pixmap(dpi=200)
        png = pix.tobytes("png")
        tmp_doc.close()
        return png

    doc = pymupdf.open()

    # Page 1: Native selectable text only.
    p1 = doc.new_page(width=595, height=400)
    p1.insert_text((40, 80), "REQ-NATIVE-01 Build an invoicing web application.", fontsize=16)

    # Page 2: Native heading + embedded image with text (tests embedded-image OCR).
    p2 = doc.new_page(width=595, height=400)
    p2.insert_text((40, 60), "Architecture Diagram Note:", fontsize=14)
    p2.insert_image(pymupdf.Rect(40, 90, 460, 210), stream=_make_text_png("EMBEDDED OCR TOKEN"))

    # Page 3: Pure image-only scanned page (no native text layer; tests full-page OCR).
    p3 = doc.new_page(width=595, height=400)
    p3.insert_image(pymupdf.Rect(40, 80, 460, 200), stream=_make_text_png("SCANNED PAGE CHECK"))

    data = doc.tobytes()
    doc.close()
    return data


class LargeRequirementsAndPdfTests(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        tmp_dir = self._stack.enter_context(tempfile.TemporaryDirectory(prefix="sdlc-pdf-"))
        root = Path(tmp_dir)
        self._db_url = f"sqlite:///{(root / 'pdf_test.sqlite').as_posix()}"
        self._stack.callback(get_settings.cache_clear)
        self._stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "APP_ENV": "development",
                    "DATABASE_URL": self._db_url,
                    "LLM_PROVIDER": "mock",
                    "ARTIFACT_ROOT": str(root / "artifacts"),
                    "GENERATED_PROJECT_ROOT": str(root / "generated"),
                    "RATE_LIMIT_AUTH_PER_MINUTE": "100",
                    "RATE_LIMIT_API_PER_MINUTE": "100",
                },
            )
        )
        get_settings.cache_clear()
        self._engine = make_engine(self._db_url)
        self._stack.callback(self._engine.dispose)
        Base.metadata.create_all(self._engine)
        test_session_local = sessionmaker(bind=self._engine, expire_on_commit=False, class_=Session)

        def _override_db() -> Iterator[Session]:
            with test_session_local() as session:
                yield session

        app.dependency_overrides[get_db] = _override_db
        self._stack.callback(app.dependency_overrides.clear)
        rate_limiter.reset()

    def tearDown(self) -> None:
        rate_limiter.reset()
        self._stack.close()

    def test_accepts_over_20000_words_end_to_end(self) -> None:
        # 21,000 words (~126,000 chars), comfortably over 20,000 words and under 250,000 chars.
        big_brief = " ".join(f"req{i}" for i in range(21_000))
        self.assertGreater(len(big_brief.split()), 20_000)
        self.assertLess(len(big_brief), MAX_REQUIREMENTS_CHARS)

        # ModelGateway must allow 21,000-word objective.
        gateway = ModelGateway(provider=MockProvider(), max_calls=1)
        out = gateway.generate_requirements(big_brief, "Elicit requirements")
        self.assertIn("requirements", out)

        with TestClient(app) as client:
            reg = client.post(
                "/api/v1/customer/auth/register",
                json={"email": "big@example.com", "password": "StrongPassword123!"},
            )
            self.assertEqual(reg.status_code, 201)
            created = client.post(
                "/api/v1/customer/projects",
                json={"name": "21k Word Project", "requirements": big_brief},
            )
            self.assertEqual(created.status_code, 201, created.text)
            proj = client.post(
                "/api/v1/projects",
                json={"name": "Operator 21k Project", "description": big_brief},
            )
            self.assertEqual(proj.status_code, 201, proj.text)

    def test_pdf_rejects_invalid_and_empty_inputs(self) -> None:
        with self.assertRaises(PdfExtractionError):
            extract_pdf_text_and_ocr(b"")
        with self.assertRaises(PdfExtractionError):
            extract_pdf_text_and_ocr(b"not a real pdf document")

    def test_pdf_text_and_ocr_extraction_via_api(self) -> None:
        pdf_bytes = _build_mixed_pdf_bytes()
        result = extract_pdf_text_and_ocr(pdf_bytes, filename="mixed.pdf")
        self.assertEqual(result.page_count, 3)
        self.assertIn("REQ-NATIVE-01", result.text)
        if result.ocr_available:
            # Verify embedded image OCR (page 2) and scanned-page OCR (page 3).
            self.assertGreaterEqual(result.ocr_images, 1)
            self.assertIn("EMBEDDED", result.text.upper())
            self.assertIn("SCANNED", result.text.upper())

        with TestClient(app) as client:
            # Customer endpoint requires authentication.
            unauth = client.post(
                "/api/v1/customer/extract-pdf",
                content=pdf_bytes,
                headers={"Content-Type": "application/pdf"},
            )
            self.assertEqual(unauth.status_code, 401)

            reg = client.post(
                "/api/v1/customer/auth/register",
                json={"email": "pdf@example.com", "password": "StrongPassword123!"},
            )
            self.assertEqual(reg.status_code, 201)

            resp = client.post(
                "/api/v1/customer/extract-pdf",
                content=pdf_bytes,
                headers={"Content-Type": "application/pdf", "X-Filename": "mixed.pdf"},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            payload = resp.json()
            self.assertEqual(payload["page_count"], 3)
            self.assertIn("REQ-NATIVE-01", payload["text"])

            # Non-PDF rejected with 400.
            bad = client.post(
                "/api/v1/customer/extract-pdf",
                content=b"hello world",
                headers={"Content-Type": "application/pdf"},
            )
            self.assertEqual(bad.status_code, 400)
