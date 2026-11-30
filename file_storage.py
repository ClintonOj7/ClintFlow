"""
ClintFlow File Storage & Inspection Module (Phase 5B)

Handles secure storage, file validation, path traversal defense,
and disk cleanup using Python standard library only.
"""

import json
import os
import re
import secrets
import sys

# Default upload directory: isolated under user home directory (~/.clintflow/uploads),
# physically outside the publicly served HTTP document root.
DEFAULT_UPLOAD_DIR = os.environ.get(
    "CLINTFLOW_UPLOAD_DIR",
    os.path.join(os.path.expanduser("~"), ".clintflow", "uploads")
)

# Supported extensions and their allowed MIME types
SUPPORTED_EXTENSIONS = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
}

# Maximum size per file: 10 MiB
MAX_FILE_SIZE = 10 * 1024 * 1024

# Maximum request body size: 12 MiB
MAX_REQUEST_SIZE = 12 * 1024 * 1024


def get_upload_dir(base_dir=None) -> str:
    """Returns the effective upload directory path and ensures it exists."""
    upload_dir = base_dir or DEFAULT_UPLOAD_DIR
    if not os.path.exists(upload_dir):
        os.makedirs(upload_dir, exist_ok=True)
    return os.path.abspath(upload_dir)


def generate_storage_id() -> str:
    """Generates a cryptographically random 32-character hexadecimal storage identifier."""
    return secrets.token_hex(16)


def sanitize_filename(filename: str) -> str:
    """
    Sanitizes an untrusted user-supplied filename:
    - Strips path traversal characters and directory components
    - Restricts characters to a safe whitelist [a-zA-Z0-9._-]
    - Truncates long filenames while preserving the extension
    - Fallbacks to 'unnamed_file' if the result is empty
    """
    if not filename or not isinstance(filename, str):
        return "unnamed_file"

    # Strip both Windows and Unix path separators
    base = os.path.basename(filename.replace("\\", "/")).strip()
    if not base or base in (".", ".."):
        return "unnamed_file"

    # Separate extension and stem
    stem, ext = os.path.splitext(base)
    # Sanitize characters
    clean_stem = re.sub(r"[^a-zA-Z0-9._-]", "_", stem)
    clean_ext = re.sub(r"[^a-zA-Z0-9.]", "", ext).lower()

    # Limit stem to 80 chars, extension to 20 chars
    clean_stem = clean_stem[:80]
    clean_ext = clean_ext[:20]

    safe_name = f"{clean_stem}{clean_ext}".strip("._-")
    return safe_name if safe_name else "unnamed_file"


def get_storage_path(storage_id: str, upload_dir=None) -> str:
    """
    Resolves the canonical on-disk path for a given storage identifier.
    Guarantees the resolved path cannot escape the designated upload directory
    using canonical path resolution (os.path.realpath) and os.path.commonpath.
    Raises ValueError if storage_id is invalid or path traversal is detected.
    """
    if not storage_id or not isinstance(storage_id, str):
        raise ValueError("Invalid storage identifier.")

    # Storage ID must strictly be 32 hexadecimal characters
    if not re.match(r"^[a-f0-9]{32}$", storage_id):
        raise ValueError("Invalid storage identifier format.")

    target_dir = get_upload_dir(upload_dir)
    real_dir = os.path.realpath(target_dir)

    target_path = os.path.join(real_dir, f"{storage_id}.dat")
    real_target = os.path.realpath(target_path)

    # Canonical path containment defense: must share real_dir as common path
    try:
        common = os.path.commonpath([real_dir, real_target])
    except ValueError:
        raise ValueError("Path traversal attempt detected: cross-drive path.")

    if common != real_dir:
        raise ValueError("Path traversal attempt detected.")

    # Strict containment: target must be directly within real_dir with exact name
    if os.path.dirname(real_target) != real_dir or os.path.basename(real_target) != f"{storage_id}.dat":
        raise ValueError("Invalid storage target location.")

    return real_target


def detect_file_type_and_validate(header_bytes: bytes, filename: str) -> tuple[bool, str, str, str | None]:
    """
    Validates file extension and inspects content bytes/signatures.
    Returns (is_valid: bool, file_type: str, mime_type: str, error_msg: str | None).

    Supported formats:
      - PDF: must begin with b'%PDF-'
      - Plain Text (.txt): valid UTF-8, no binary null bytes
      - Markdown (.md, .markdown): valid UTF-8, no binary null bytes
      - CSV (.csv): valid UTF-8, no binary null bytes
      - JSON (.json): valid UTF-8, no binary null bytes
    """
    if not filename or not isinstance(filename, str):
        return False, "", "", "Invalid filename."

    ext = os.path.splitext(filename.lower())[1]
    if ext not in SUPPORTED_EXTENSIONS:
        return False, "", "", f"Unsupported file type '{ext}'. Allowed formats: PDF, TXT, MD, CSV, JSON."

    normalized_type = ext.lstrip(".")
    if normalized_type == "markdown":
        normalized_type = "md"

    mime_type = SUPPORTED_EXTENSIONS[ext]

    if not header_bytes:
        return False, "", "", "File content is empty."

    # 1. PDF Validation: Header magic bytes
    if ext == ".pdf":
        sample = header_bytes[:1024]
        if not sample.startswith(b"%PDF-"):
            # Some PDFs may have leading bytes/comments, search first 1024 bytes
            if b"%PDF-" not in sample:
                return False, "", "", "File signature mismatch: expected valid PDF header."
        return True, "pdf", "application/pdf", None

    # 2. JSON Validation: full UTF-8 decoding and json.loads()
    if ext == ".json":
        if b"\x00" in header_bytes:
            return False, "", "", "Binary content detected in JSON document."
        try:
            text = header_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return False, "", "", "Invalid text encoding in JSON document (UTF-8 required)."
        try:
            json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return False, "", "", "Malformed JSON: file does not contain valid JSON syntax."
        return True, "json", "application/json", None

    # 3. Text-based files: TXT, MD, CSV
    sample = header_bytes[:8192]
    # Check for binary null bytes
    if b"\x00" in sample:
        return False, "", "", f"Binary content detected in {normalized_type.upper()} text document."

    # Verify UTF-8 decodability
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return False, "", "", f"Invalid text encoding in {normalized_type.upper()} document (UTF-8 required)."

    return True, normalized_type, mime_type, None


def save_file_stream(file_bytes: bytes, storage_id: str, upload_dir=None) -> int:
    """
    Writes file bytes to disk at the secure storage path.
    Enforces maximum file size limit.
    Cleans up partial files on any error.
    Returns total byte size written.
    """
    if len(file_bytes) > MAX_FILE_SIZE:
        raise ValueError(f"File exceeds maximum allowed size of {MAX_FILE_SIZE // (1024 * 1024)} MiB.")

    file_path = get_storage_path(storage_id, upload_dir)
    try:
        with open(file_path, "wb") as f:
            f.write(file_bytes)
        return len(file_bytes)
    except Exception as e:
        # Clean up partial file on failure
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass
        raise e


def delete_stored_file(storage_id: str, upload_dir=None) -> bool:
    """
    Deletes a file from the upload storage directory.
    Guarantees canonical path containment before deletion.
    If the target is a symlink, safely unlinks it without following.
    Returns True if deleted, False if file did not exist.
    """
    try:
        file_path = get_storage_path(storage_id, upload_dir)
        if os.path.islink(file_path):
            os.unlink(file_path)
            return True
        if os.path.isfile(file_path):
            os.remove(file_path)
            return True
        return False
    except (ValueError, OSError) as e:
        print(f"[WARN] Failed to delete stored file {storage_id}: {e}", file=sys.stderr)
        return False
