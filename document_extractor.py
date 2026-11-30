"""
ClintFlow Document Text Extractor (Phase 5C)

Provides reliable, bounded text extraction from supported document formats:
  - Plain Text (.txt)
  - Markdown (.md, .markdown)
  - CSV (.csv)
  - JSON (.json)
  - PDF (.pdf) using pypdf

Enforces strict safety limits:
  - 100,000 maximum extracted characters per file
  - 100 maximum PDF pages processed per file
  - Meaningful error classification for scanned/image-only PDFs (OCR not yet supported)
  - Safe handling of empty, corrupted, and encrypted files
"""

import csv
import io
import json
import os
import sys

# Maximum extracted characters stored per file (Stage 5C safety boundary)
MAX_EXTRACTED_CHARACTERS = 100_000

# Maximum PDF pages processed per document to prevent memory / DoS exhaustion
MAX_PDF_PAGES = 100


def _truncate_text_if_needed(text: str) -> str:
    """Safely bounds extracted text to MAX_EXTRACTED_CHARACTERS with a visible marker."""
    if len(text) <= MAX_EXTRACTED_CHARACTERS:
        return text
    return (
        text[:MAX_EXTRACTED_CHARACTERS]
        + "\n\n[Note: Document text truncated at 100,000 character limit.]"
    )


def _extract_txt(file_bytes: bytes) -> tuple[bool, str | None, str | None]:
    """Extracts text from plain text file with UTF-8 decoding."""
    if not file_bytes:
        return False, None, "Document contains no content."
    try:
        text = file_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, None, "Invalid text encoding in document (UTF-8 required)."

    cleaned = text.strip()
    if not cleaned:
        return False, None, "Document contains no readable text content."

    return True, _truncate_text_if_needed(cleaned), None


def _extract_markdown(file_bytes: bytes) -> tuple[bool, str | None, str | None]:
    """Extracts text from Markdown file, preserving formatting markup."""
    return _extract_txt(file_bytes)


def _extract_csv(file_bytes: bytes) -> tuple[bool, str | None, str | None]:
    """
    Extracts text from CSV file in a readable tabular format.
    Ensures no rows or columns are silently discarded.
    """
    if not file_bytes:
        return False, None, "Document contains no content."
    try:
        raw_text = file_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, None, "Invalid text encoding in CSV document (UTF-8 required)."

    if not raw_text.strip():
        return False, None, "CSV document contains no readable data."

    try:
        reader = csv.reader(io.StringIO(raw_text))
        rows = list(reader)
    except Exception as e:
        # Fallback to raw text if csv.reader encounters an unexpected error
        rows = None

    if not rows:
        return True, _truncate_text_if_needed(raw_text.strip()), None

    lines = []
    for row in rows:
        if not row:
            continue
        cleaned_cells = [cell.strip().replace("\n", " ") for cell in row]
        lines.append(" | ".join(cleaned_cells))

    formatted = "\n".join(lines).strip()
    if not formatted:
        return False, None, "CSV document contains no readable text cells."

    return True, _truncate_text_if_needed(formatted), None


def _extract_json(file_bytes: bytes) -> tuple[bool, str | None, str | None]:
    """
    Extracts and pretty-prints JSON document text.
    Validates complete JSON syntax.
    """
    if not file_bytes:
        return False, None, "Document contains no content."
    try:
        raw_text = file_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, None, "Invalid text encoding in JSON document (UTF-8 required)."

    if not raw_text.strip():
        return False, None, "JSON document contains no content."

    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return False, None, "Malformed JSON: file does not contain valid JSON syntax."

    formatted = json.dumps(data, indent=2, ensure_ascii=False).strip()
    return True, _truncate_text_if_needed(formatted), None


def _extract_pdf(file_bytes: bytes) -> tuple[bool, str | None, str | None]:
    """
    Extracts text from PDF documents using pypdf.
    Handles page limits, multi-page PDFs, encrypted PDFs, corrupted PDFs,
    and image-only/scanned PDFs.
    """
    if not file_bytes:
        return False, None, "PDF document contains no content."

    try:
        import pypdf
    except ImportError:
        return False, None, "PDF extraction library (pypdf) is not installed on this server."

    try:
        stream = io.BytesIO(file_bytes)
        reader = pypdf.PdfReader(stream)
    except Exception:
        return False, None, "Corrupted or invalid PDF file: unable to parse document structure."

    # Check encryption
    if reader.is_encrypted:
        try:
            # Check if decryptable with empty password
            decrypt_result = reader.decrypt("")
            # In pypdf, PasswordType.NOT_DECRYPTED is 0
            if getattr(decrypt_result, "value", decrypt_result) == 0:
                return False, None, "Password-protected or encrypted PDF documents are not supported."
        except Exception:
            return False, None, "Password-protected or encrypted PDF documents are not supported."

    total_pages = len(reader.pages)
    if total_pages == 0:
        return False, None, "PDF document contains no pages."

    pages_to_process = min(total_pages, MAX_PDF_PAGES)
    page_texts = []

    for idx in range(pages_to_process):
        try:
            page = reader.pages[idx]
            page_content = page.extract_text() or ""
            cleaned = page_content.strip()
            if cleaned:
                page_texts.append(f"--- Page {idx + 1} ---\n{cleaned}")
        except Exception:
            # Skip unreadable individual page and continue processing remaining pages
            pass

    full_text = "\n\n".join(page_texts).strip()

    # If no text could be extracted from any page, classify clearly
    if not full_text:
        return (
            False,
            None,
            "No extractable text found in PDF. Scanned or image-only documents requiring OCR are not yet supported.",
        )

    if total_pages > MAX_PDF_PAGES:
        full_text += f"\n\n[Note: Extraction capped at {MAX_PDF_PAGES} pages. Document contains {total_pages} pages.]"

    return True, _truncate_text_if_needed(full_text), None


def extract_document_text(file_bytes: bytes, file_type: str, original_filename: str = "") -> dict:
    """
    Primary entrypoint for Stage 5C text extraction.

    Args:
        file_bytes: Raw binary bytes of the uploaded file.
        file_type: Normalized file extension/type (e.g., 'txt', 'md', 'csv', 'json', 'pdf').
        original_filename: User-supplied or sanitized filename.

    Returns dict:
    {
        "success": bool,
        "status": "ready" | "failed",
        "extracted_text": str | None,
        "text_length": int,
        "error_message": str | None,
    }
    """
    normalized_type = (file_type or "").lower().strip().lstrip(".")
    if normalized_type == "markdown":
        normalized_type = "md"

    if normalized_type == "txt":
        ok, text, err = _extract_txt(file_bytes)
    elif normalized_type == "md":
        ok, text, err = _extract_markdown(file_bytes)
    elif normalized_type == "csv":
        ok, text, err = _extract_csv(file_bytes)
    elif normalized_type == "json":
        ok, text, err = _extract_json(file_bytes)
    elif normalized_type == "pdf":
        ok, text, err = _extract_pdf(file_bytes)
    else:
        ok, text, err = False, None, f"Unsupported file type '{normalized_type}' for document extraction."

    if ok and text:
        return {
            "success": True,
            "status": "ready",
            "extracted_text": text,
            "text_length": len(text),
            "error_message": None,
        }
    else:
        return {
            "success": False,
            "status": "failed",
            "extracted_text": None,
            "text_length": 0,
            "error_message": err or "Failed to extract text from document.",
        }
