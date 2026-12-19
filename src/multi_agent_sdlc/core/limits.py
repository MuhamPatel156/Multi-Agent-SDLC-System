"""Central limits for requirements input and document extraction."""

MAX_REQUIREMENTS_CHARS = 250_000  # Supports ~35,000-45,000 English words (>20,000 words guaranteed)
MAX_REQUIREMENTS_WORDS = 40_000
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB upload cap for PDF/TXT/MD briefs
MAX_PDF_PAGES = 100
MAX_PDF_OCR_IMAGES = 40
OCR_MIN_IMAGE_DIM = 40  # Skip tiny decorative icons/bullets
OCR_PAGE_TEXT_THRESHOLD = 30  # Render full page for OCR if native text is below this
OCR_TIMEOUT_SECONDS = 15
