"""Extract selectable text and OCR text from images/scanned pages in PDF briefs."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from multi_agent_sdlc.core.limits import (
    MAX_PDF_OCR_IMAGES,
    MAX_PDF_PAGES,
    MAX_REQUIREMENTS_CHARS,
    MAX_UPLOAD_BYTES,
    OCR_MIN_IMAGE_DIM,
    OCR_PAGE_TEXT_THRESHOLD,
    OCR_TIMEOUT_SECONDS,
)


class PdfExtractionError(ValueError):
    """Raised when a PDF upload is invalid, oversized, encrypted, or unreadable."""


@dataclass(frozen=True)
class PdfExtractionResult:
    text: str
    word_count: int
    char_count: int
    page_count: int
    ocr_pages: int
    ocr_images: int
    ocr_available: bool
    truncated: bool
    warnings: list[str] = field(default_factory=list)


def _find_tesseract() -> str | None:
    return shutil.which("tesseract")


def _run_tesseract(tesseract_bin: str, image_path: Path) -> str:
    """Run local Tesseract OCR on a single image file safely without a shell."""
    proc = subprocess.run(
        [tesseract_bin, str(image_path), "stdout", "--oem", "3", "--psm", "6"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=OCR_TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def extract_pdf_text_and_ocr(data: bytes, *, filename: str = "upload.pdf") -> PdfExtractionResult:
    """Extract native PDF text plus Tesseract OCR text from embedded images and scanned pages."""
    if not data:
        raise PdfExtractionError("PDF file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise PdfExtractionError(
            f"PDF exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit."
        )
    if not data.lstrip().startswith(b"%PDF-"):
        raise PdfExtractionError("File does not appear to be a valid PDF document.")

    try:
        import pymupdf
    except ImportError as exc:
        raise PdfExtractionError(
            "PDF extraction dependency (pymupdf) is not installed on this server."
        ) from exc

    tesseract_bin = _find_tesseract()
    warnings: list[str] = []
    if not tesseract_bin:
        warnings.append("Tesseract OCR is not installed; only selectable PDF text was extracted.")

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise PdfExtractionError(f"Could not open PDF '{filename}': {exc}") from exc

    if doc.is_encrypted:
        doc.close()
        raise PdfExtractionError("Encrypted/password-protected PDFs are not supported.")

    total_pages = len(doc)
    pages_to_process = min(total_pages, MAX_PDF_PAGES)
    if total_pages > MAX_PDF_PAGES:
        warnings.append(
            f"PDF has {total_pages} pages; only the first {MAX_PDF_PAGES} pages were processed."
        )

    sections: list[str] = []
    seen_xrefs: set[int] = set()
    ocr_images = 0
    ocr_pages = 0
    total_chars = 0
    truncated = False

    with tempfile.TemporaryDirectory(prefix="sdlc-pdf-ocr-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        try:
            for page_index in range(pages_to_process):
                page = doc.load_page(page_index)
                page_parts: list[str] = []

                native_text = (page.get_text("text") or "").strip()
                if native_text:
                    page_parts.append(native_text)

                image_ocr_parts: list[str] = []
                if tesseract_bin and ocr_images < MAX_PDF_OCR_IMAGES:
                    for img_idx, img_info in enumerate(page.get_images(full=True), start=1):
                        if ocr_images >= MAX_PDF_OCR_IMAGES:
                            warnings.append(
                                f"Reached the {MAX_PDF_OCR_IMAGES}-image OCR limit; "
                                "remaining embedded images were skipped."
                            )
                            break
                        xref = int(img_info[0])
                        if xref in seen_xrefs:
                            continue
                        seen_xrefs.add(xref)
                        try:
                            extracted = doc.extract_image(xref)
                        except Exception:
                            continue
                        width = int(extracted.get("width", 0))
                        height = int(extracted.get("height", 0))
                        if width < OCR_MIN_IMAGE_DIM or height < OCR_MIN_IMAGE_DIM:
                            continue
                        ext = str(extracted.get("ext", "png")).lower()
                        if ext not in {"png", "jpg", "jpeg", "bmp", "tif", "tiff", "webp"}:
                            ext = "png"
                        img_bytes = extracted.get("image")
                        if not isinstance(img_bytes, (bytes, bytearray)):
                            continue
                        img_path = tmp_root / f"p{page_index + 1}_img{img_idx}.{ext}"
                        img_path.write_bytes(bytes(img_bytes))
                        try:
                            ocr_text = _run_tesseract(tesseract_bin, img_path)
                        except subprocess.TimeoutExpired:
                            warnings.append(f"OCR timed out on page {page_index + 1} image.")
                            continue
                        ocr_images += 1
                        if ocr_text:
                            image_ocr_parts.append(f"[Image {img_idx} OCR]\n{ocr_text}")

                # Full-page OCR fallback for scanned / image-only pages.
                if (
                    tesseract_bin
                    and len(native_text) < OCR_PAGE_TEXT_THRESHOLD
                    and not image_ocr_parts
                ):
                    pix = page.get_pixmap(dpi=200)
                    page_png = tmp_root / f"page_{page_index + 1}.png"
                    pix.save(str(page_png))
                    try:
                        page_ocr = _run_tesseract(tesseract_bin, page_png)
                    except subprocess.TimeoutExpired:
                        warnings.append(f"Full-page OCR timed out on page {page_index + 1}.")
                        page_ocr = ""
                    if page_ocr:
                        ocr_pages += 1
                        page_parts.append(f"[Page {page_index + 1} OCR]\n{page_ocr}")

                page_parts.extend(image_ocr_parts)
                if page_parts:
                    block = f"--- Page {page_index + 1} ---\n" + "\n\n".join(page_parts)
                    if total_chars + len(block) > MAX_REQUIREMENTS_CHARS:
                        remaining = MAX_REQUIREMENTS_CHARS - total_chars
                        if remaining > 0:
                            sections.append(block[:remaining])
                        truncated = True
                        warnings.append(
                            f"Extracted text exceeded {MAX_REQUIREMENTS_CHARS:,} characters "
                            "and was truncated."
                        )
                        break
                    sections.append(block)
                    total_chars += len(block) + 2
        finally:
            doc.close()

    combined = "\n\n".join(sections).strip()
    if not combined:
        raise PdfExtractionError("No readable text or OCR text could be extracted from this PDF.")
    words = len(combined.split())
    return PdfExtractionResult(
        text=combined,
        word_count=words,
        char_count=len(combined),
        page_count=total_pages,
        ocr_pages=ocr_pages,
        ocr_images=ocr_images,
        ocr_available=bool(tesseract_bin),
        truncated=truncated,
        warnings=warnings,
    )
