"""
ClintFlow Stage 5C Regression Suite
====================================
Tests for Document Text Extraction:
  - Unit tests for document_extractor.py:
      * Plain text (.txt) UTF-8, whitespace, invalid encoding, truncation at 100,000 chars.
      * Markdown (.md, .markdown) formatting preservation.
      * CSV (.csv) tabular format, quotation handling, empty CSV rejection.
      * JSON (.json) validation, pretty-printing, malformed JSON rejection.
      * PDF (.pdf) single-page, multi-page, blank/scanned PDF (OCR error classification),
        corrupted PDF, encrypted PDF, page-count capping at 100 pages.
      * Unsupported extensions.
  - Database persistence in db.py:
      * create_conversation_file with extraction metadata.
      * update_conversation_file_extraction with ownership scoping.
      * SQLite CHECK(status IN ('uploaded', 'ready', 'failed')) constraint enforcement.
  - Server endpoints in server.py:
      * Immediate text extraction during POST /api/conversations/<id>/files upload.
      * Safe error classification (status='failed') for malformed or scanned files.
      * GET /api/conversations/<id>/files/<file_id> (includes extracted_text, auth required, cross-user 404).
      * GET /api/conversations/<id>/files list (omits raw extracted_text to protect bandwidth).
      * POST /api/conversations/<id>/files/<file_id>/process (re-extracts stored file, auth required, cross-user 404).
      * Conversation deletion disk cleanup and cascading.

All tests use isolated temporary directories and SQLite databases.
The production database is NEVER touched.
"""

import http.client
import io
import json
import os
import secrets
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

# Ensure the project directory is on sys.path
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import db
import file_storage
import document_extractor
import pypdf


# ---------------------------------------------------------------------------
# Test Helpers & Ephemeral Server Context
# ---------------------------------------------------------------------------

def _free_port():
    """Return a free ephemeral TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_multipart(field_name, filename, file_bytes, content_type="application/octet-stream"):
    """Build a minimal multipart/form-data body. Returns (body_bytes, boundary_str)."""
    boundary = "TestBoundary" + secrets.token_hex(8)
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n"
        f"\r\n"
    ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, boundary


def _build_minimal_text_pdf(text="Hello Stage 5C PDF Extraction!"):
    """Builds a minimal valid PDF containing the given text."""
    clean_text = text.replace("(", "\\(").replace(")", "\\)")
    stream_content = (
        f"BT\n/F1 24 Tf\n100 700 Td\n({clean_text}) Tj\nET\n"
    ).encode("utf-8")
    stream_len = len(stream_content)

    pdf_bytes = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
        b"4 0 obj << /Length " + str(stream_len).encode("utf-8") + b" >> stream\n"
        + stream_content +
        b"endstream endobj\n"
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
        b"xref\n0 6\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"0000000115 00000 n \n"
        b"0000000266 00000 n \n"
        b"0000000373 00000 n \n"
        b"trailer << /Size 6 /Root 1 0 R >>\n"
        b"startxref\n456\n%%EOF"
    )
    return pdf_bytes


def _build_blank_pdf():
    """Builds a valid PDF with one blank page (no text stream)."""
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _build_encrypted_pdf(password="secret123"):
    """Builds a password-protected PDF."""
    pdf_bytes = _build_minimal_text_pdf("Confidential text")
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    writer = pypdf.PdfWriter()
    writer.append(reader)
    writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class _ServerContext:
    """Spins up an isolated ClintFlow in-process server for testing."""

    def __init__(self):
        self.tmp_dir = os.path.realpath(tempfile.mkdtemp(prefix="cf_test_5c_"))
        self.db_path = os.path.join(self.tmp_dir, "test.db")
        self.upload_dir = os.path.join(self.tmp_dir, "uploads")
        os.makedirs(self.upload_dir, exist_ok=True)
        self.port = _free_port()
        self._server = None
        self._thread = None

    def start(self):
        import http.server

        db.DEFAULT_DB_PATH = self.db_path
        db.init_db(self.db_path)

        file_storage.DEFAULT_UPLOAD_DIR = self.upload_dir

        import server as srv
        srv._file_storage.DEFAULT_UPLOAD_DIR = self.upload_dir

        handler = srv.ClintFlowHandler
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self._server.timeout = 1
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        time.sleep(0.25)
        return self

    def _serve(self):
        try:
            self._server.serve_forever()
        except Exception:
            pass

    def stop(self):
        if self._server:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
        self._server = None

    def create_user_and_session(self, email="user@example.com", password="Password123!"):
        pwd_hash = db.hash_password(password)
        user_id = db.create_user(email, pwd_hash, db_path=self.db_path)
        token = secrets.token_urlsafe(32)
        db.create_session(token, user_id, db_path=self.db_path)
        return user_id, token

    def create_conversation(self, user_id, title="Test Chat"):
        return db.create_conversation(user_id, title=title, db_path=self.db_path)


# ---------------------------------------------------------------------------
# Suite 1: Document Extractor Unit Tests
# ---------------------------------------------------------------------------

class TestDocumentExtractorUnit(unittest.TestCase):
    """Unit tests for document_extractor.py logic across all supported formats."""

    def test_txt_valid(self):
        content = "Hello, ClintFlow!\nThis is a plain text file.".encode("utf-8")
        res = document_extractor.extract_document_text(content, "txt", "sample.txt")
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "ready")
        self.assertIn("Hello, ClintFlow!", res["extracted_text"])
        self.assertEqual(res["text_length"], len(res["extracted_text"]))
        self.assertIsNone(res["error_message"])

    def test_txt_empty_fails(self):
        res = document_extractor.extract_document_text(b"", "txt", "empty.txt")
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "failed")
        self.assertIsNone(res["extracted_text"])
        self.assertEqual(res["text_length"], 0)
        self.assertIn("no content", res["error_message"].lower())

    def test_txt_whitespace_only_fails(self):
        res = document_extractor.extract_document_text(b"   \n\t  \r\n", "txt", "blank.txt")
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "failed")
        self.assertIsNone(res["extracted_text"])
        self.assertIn("no readable text", res["error_message"].lower())

    def test_txt_invalid_encoding_fails(self):
        bad_bytes = b"\xff\xfe\x00\x00\x80\x81\xff"
        res = document_extractor.extract_document_text(bad_bytes, "txt", "bad.txt")
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("encoding", res["error_message"].lower())

    def test_txt_truncation_limit(self):
        # 120,000 characters
        large_text = ("ClintFlow Text " * 8000).encode("utf-8")
        self.assertGreater(len(large_text), document_extractor.MAX_EXTRACTED_CHARACTERS)
        res = document_extractor.extract_document_text(large_text, "txt", "large.txt")
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "ready")
        self.assertIn("[Note: Document text truncated at 100,000 character limit.]", res["extracted_text"])
        # Should be bounded to 100,000 + notice length
        self.assertLess(res["text_length"], 101_000)

    def test_markdown_valid(self):
        md_bytes = b"# Heading 1\n\n- Item 1\n- Item 2\n\n```python\nprint(1)\n```"
        res = document_extractor.extract_document_text(md_bytes, "md", "notes.md")
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "ready")
        self.assertIn("# Heading 1", res["extracted_text"])
        self.assertIn("- Item 1", res["extracted_text"])

    def test_markdown_alias(self):
        md_bytes = b"## Subheading\nSome text."
        res = document_extractor.extract_document_text(md_bytes, "markdown", "notes.markdown")
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "ready")
        self.assertIn("## Subheading", res["extracted_text"])

    def test_csv_valid(self):
        csv_bytes = b"Name,Age,Role\nAlice,30,Developer\nBob,25,Designer\n\"Charlie, Jr.\",40,\"Manager, Eng\""
        res = document_extractor.extract_document_text(csv_bytes, "csv", "team.csv")
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "ready")
        text = res["extracted_text"]
        self.assertIn("Name | Age | Role", text)
        self.assertIn("Alice | 30 | Developer", text)
        self.assertIn("Charlie, Jr. | 40 | Manager, Eng", text)

    def test_csv_empty_fails(self):
        res = document_extractor.extract_document_text(b"", "csv", "empty.csv")
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "failed")

    def test_json_valid(self):
        raw = {"project": "ClintFlow", "version": 5, "features": ["auth", "search", "documents"]}
        json_bytes = json.dumps(raw).encode("utf-8")
        res = document_extractor.extract_document_text(json_bytes, "json", "config.json")
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "ready")
        self.assertIn('"project": "ClintFlow"', res["extracted_text"])
        self.assertIn('"version": 5', res["extracted_text"])

    def test_json_malformed_fails(self):
        broken_json = b'{"project": "ClintFlow", "missing_bracket": '
        res = document_extractor.extract_document_text(broken_json, "json", "broken.json")
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("Malformed JSON", res["error_message"])

    def test_pdf_single_page_valid(self):
        pdf_bytes = _build_minimal_text_pdf("Single Page Document Text")
        res = document_extractor.extract_document_text(pdf_bytes, "pdf", "single.pdf")
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "ready")
        self.assertIn("--- Page 1 ---", res["extracted_text"])
        self.assertIn("Single Page Document Text", res["extracted_text"])

    def test_pdf_multi_page_valid(self):
        base_pdf = _build_minimal_text_pdf("Multi Page Content")
        reader = pypdf.PdfReader(io.BytesIO(base_pdf))
        writer = pypdf.PdfWriter()
        writer.add_page(reader.pages[0])
        writer.add_page(reader.pages[0])
        out = io.BytesIO()
        writer.write(out)

        res = document_extractor.extract_document_text(out.getvalue(), "pdf", "multi.pdf")
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "ready")
        self.assertIn("--- Page 1 ---", res["extracted_text"])
        self.assertIn("--- Page 2 ---", res["extracted_text"])

    def test_pdf_blank_scanned_fails_with_ocr_message(self):
        blank_pdf = _build_blank_pdf()
        res = document_extractor.extract_document_text(blank_pdf, "pdf", "blank.pdf")
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "failed")
        self.assertIsNone(res["extracted_text"])
        self.assertEqual(res["text_length"], 0)
        self.assertIn("scanned or image-only", res["error_message"].lower())
        self.assertIn("ocr", res["error_message"].lower())

    def test_pdf_corrupted_fails(self):
        corrupt_bytes = b"%PDF-1.4\ncorrupted garbage binary data\x00\xff\xfe"
        res = document_extractor.extract_document_text(corrupt_bytes, "pdf", "corrupt.pdf")
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("corrupted or invalid pdf", res["error_message"].lower())

    def test_pdf_encrypted_fails(self):
        enc_bytes = _build_encrypted_pdf("secretpass")
        res = document_extractor.extract_document_text(enc_bytes, "pdf", "locked.pdf")
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("encrypted", res["error_message"].lower())

    def test_pdf_page_limit_capping(self):
        base_pdf = _build_minimal_text_pdf("Repeated Page")
        reader = pypdf.PdfReader(io.BytesIO(base_pdf))
        writer = pypdf.PdfWriter()
        # Add 105 pages (exceeding MAX_PDF_PAGES = 100)
        for _ in range(105):
            writer.add_page(reader.pages[0])
        out = io.BytesIO()
        writer.write(out)

        res = document_extractor.extract_document_text(out.getvalue(), "pdf", "huge.pdf")
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "ready")
        self.assertIn("[Note: Extraction capped at 100 pages. Document contains 105 pages.]", res["extracted_text"])
        self.assertIn("--- Page 100 ---", res["extracted_text"])
        self.assertNotIn("--- Page 101 ---", res["extracted_text"])

    def test_unsupported_type_fails(self):
        res = document_extractor.extract_document_text(b"some binary", "exe", "app.exe")
        self.assertFalse(res["success"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("unsupported", res["error_message"].lower())


# ---------------------------------------------------------------------------
# Suite 2: Database Persistence & Scoping Unit Tests
# ---------------------------------------------------------------------------

class TestDatabaseExtractionPersistence(unittest.TestCase):
    """Unit tests for db.py extraction updates, creation, and scoping."""

    def setUp(self):
        self.tmp_dir = os.path.realpath(tempfile.mkdtemp(prefix="cf_test_db_5c_"))
        self.db_path = os.path.join(self.tmp_dir, "test.db")
        db.init_db(self.db_path)
        self.u1 = db.create_user("u1@example.com", "hash1", db_path=self.db_path)
        self.u2 = db.create_user("u2@example.com", "hash2", db_path=self.db_path)
        self.c1 = db.create_conversation(self.u1, "Conv 1", db_path=self.db_path)
        self.c2 = db.create_conversation(self.u2, "Conv 2", db_path=self.db_path)

    def test_create_conversation_file_with_extraction(self):
        file_id = db.create_conversation_file(
            conversation_id=self.c1,
            user_id=self.u1,
            storage_id="storage_123",
            original_filename="doc.txt",
            file_type="txt",
            mime_type="text/plain",
            file_size=120,
            status="ready",
            extracted_text="Extracted plain text",
            text_length=20,
            error_message=None,
            db_path=self.db_path,
        )
        self.assertGreater(file_id, 0)

        record = db.get_conversation_file(file_id, self.c1, self.u1, db_path=self.db_path)
        self.assertIsNotNone(record)
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["extracted_text"], "Extracted plain text")
        self.assertEqual(record["text_length"], 20)
        self.assertIsNone(record["error_message"])

    def test_update_conversation_file_extraction_success(self):
        file_id = db.create_conversation_file(
            conversation_id=self.c1,
            user_id=self.u1,
            storage_id="storage_456",
            original_filename="notes.md",
            file_type="md",
            mime_type="text/markdown",
            file_size=200,
            status="uploaded",
            db_path=self.db_path,
        )

        ok = db.update_conversation_file_extraction(
            file_id=file_id,
            conversation_id=self.c1,
            user_id=self.u1,
            status="ready",
            extracted_text="# Title\nUpdated extraction",
            text_length=26,
            error_message=None,
            db_path=self.db_path,
        )
        self.assertTrue(ok)

        record = db.get_conversation_file(file_id, self.c1, self.u1, db_path=self.db_path)
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["extracted_text"], "# Title\nUpdated extraction")
        self.assertEqual(record["text_length"], 26)

    def test_update_conversation_file_extraction_failed_status(self):
        file_id = db.create_conversation_file(
            conversation_id=self.c1,
            user_id=self.u1,
            storage_id="storage_bad",
            original_filename="blank.pdf",
            file_type="pdf",
            mime_type="application/pdf",
            file_size=500,
            status="uploaded",
            db_path=self.db_path,
        )

        ok = db.update_conversation_file_extraction(
            file_id=file_id,
            conversation_id=self.c1,
            user_id=self.u1,
            status="failed",
            extracted_text=None,
            text_length=0,
            error_message="No extractable text found in PDF.",
            db_path=self.db_path,
        )
        self.assertTrue(ok)

        record = db.get_conversation_file(file_id, self.c1, self.u1, db_path=self.db_path)
        self.assertEqual(record["status"], "failed")
        self.assertIsNone(record["extracted_text"])
        self.assertEqual(record["text_length"], 0)
        self.assertEqual(record["error_message"], "No extractable text found in PDF.")

    def test_update_conversation_file_scoping_prevents_cross_user(self):
        file_id = db.create_conversation_file(
            conversation_id=self.c1,
            user_id=self.u1,
            storage_id="storage_u1",
            original_filename="secret.txt",
            file_type="txt",
            mime_type="text/plain",
            file_size=10,
            status="ready",
            extracted_text="Secret text",
            text_length=11,
            db_path=self.db_path,
        )

        # Attempt to update as user 2
        modified = db.update_conversation_file_extraction(
            file_id=file_id,
            conversation_id=self.c1,
            user_id=self.u2,
            status="failed",
            error_message="Hacked",
            db_path=self.db_path,
        )
        self.assertFalse(modified)

        # Verify record remains unmodified
        record = db.get_conversation_file(file_id, self.c1, self.u1, db_path=self.db_path)
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["extracted_text"], "Secret text")

    def test_status_check_constraint_enforced(self):
        # The schema restricts status to ('uploaded', 'ready', 'failed')
        with self.assertRaises(sqlite3.IntegrityError):
            db.create_conversation_file(
                conversation_id=self.c1,
                user_id=self.u1,
                storage_id="storage_inv",
                original_filename="test.txt",
                file_type="txt",
                mime_type="text/plain",
                file_size=10,
                status="pending",  # Invalid status
                db_path=self.db_path,
            )


# ---------------------------------------------------------------------------
# Suite 3: Server HTTP Integration Tests
# ---------------------------------------------------------------------------

class TestServerExtractionIntegration(unittest.TestCase):
    """Integration tests verifying HTTP endpoints with automatic text extraction."""

    @classmethod
    def setUpClass(cls):
        cls.ctx = _ServerContext().start()
        cls.u1_id, cls.u1_token = cls.ctx.create_user_and_session("alice@example.com")
        cls.u2_id, cls.u2_token = cls.ctx.create_user_and_session("bob@example.com")
        cls.c1_id = cls.ctx.create_conversation(cls.u1_id, "Alice Chat")
        cls.c2_id = cls.ctx.create_conversation(cls.u2_id, "Bob Chat")

    @classmethod
    def tearDownClass(cls):
        cls.ctx.stop()

    def _request(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.ctx.port, timeout=5)
        headers = headers or {}
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        resp_body = resp.read()
        conn.close()
        try:
            parsed = json.loads(resp_body.decode("utf-8"))
        except Exception:
            parsed = resp_body
        return resp.status, parsed

    def _auth_header(self, token):
        return {"Cookie": f"clintflow_session={token}"}

    def _upload_file(self, conv_id, token, filename, file_bytes, content_type="application/octet-stream"):
        body, boundary = _make_multipart("file", filename, file_bytes, content_type)
        headers = self._auth_header(token)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        headers["Content-Length"] = str(len(body))
        return self._request("POST", f"/api/conversations/{conv_id}/files", headers=headers, body=body)

    # --- Upload Extraction Tests ---

    def test_upload_txt_extracts_automatically(self):
        text_content = "ClintFlow automated extraction test."
        status, data = self._upload_file(
            self.c1_id, self.u1_token, "test.txt", text_content.encode("utf-8"), "text/plain"
        )
        self.assertEqual(status, 201)
        file_obj = data["file"]
        self.assertEqual(file_obj["status"], "ready")
        self.assertEqual(file_obj["text_length"], len(text_content))
        self.assertIsNone(file_obj["error_message"])

    def test_upload_markdown_extracts_automatically(self):
        md_content = "# ClintFlow Documentation\n\nFeature extraction test."
        status, data = self._upload_file(
            self.c1_id, self.u1_token, "guide.md", md_content.encode("utf-8"), "text/markdown"
        )
        self.assertEqual(status, 201)
        self.assertEqual(data["file"]["status"], "ready")
        self.assertEqual(data["file"]["text_length"], len(md_content))

    def test_upload_csv_extracts_automatically(self):
        csv_content = "Name,Department\nEve,Security\nMallory,Adversary"
        status, data = self._upload_file(
            self.c1_id, self.u1_token, "users.csv", csv_content.encode("utf-8"), "text/csv"
        )
        self.assertEqual(status, 201)
        self.assertEqual(data["file"]["status"], "ready")
        self.assertGreater(data["file"]["text_length"], 0)

    def test_upload_json_extracts_automatically(self):
        json_content = '{"app": "ClintFlow", "status": "active"}'
        status, data = self._upload_file(
            self.c1_id, self.u1_token, "meta.json", json_content.encode("utf-8"), "application/json"
        )
        self.assertEqual(status, 201)
        self.assertEqual(data["file"]["status"], "ready")

    def test_upload_malformed_json_rejected_at_validation(self):
        bad_json = b'{"app": "ClintFlow", broken'
        status, data = self._upload_file(
            self.c1_id, self.u1_token, "bad.json", bad_json, "application/json"
        )
        self.assertEqual(status, 415)
        self.assertIn("Malformed JSON", data["error"])

    def test_upload_encrypted_pdf_fails_extraction_safely(self):
        enc_pdf = _build_encrypted_pdf("secretpass")
        status, data = self._upload_file(
            self.c1_id, self.u1_token, "locked_doc.pdf", enc_pdf, "application/pdf"
        )
        self.assertEqual(status, 201)
        self.assertEqual(data["file"]["status"], "failed")
        self.assertEqual(data["file"]["text_length"], 0)
        self.assertIn("encrypted", data["file"]["error_message"].lower())

    def test_upload_blank_pdf_fails_extraction_with_ocr_message(self):
        blank_pdf = _build_blank_pdf()
        status, data = self._upload_file(
            self.c1_id, self.u1_token, "scanned_doc.pdf", blank_pdf, "application/pdf"
        )
        self.assertEqual(status, 201)
        self.assertEqual(data["file"]["status"], "failed")
        self.assertEqual(data["file"]["text_length"], 0)
        self.assertIn("OCR", data["file"]["error_message"])

    def test_upload_valid_pdf_extracts_successfully(self):
        pdf_bytes = _build_minimal_text_pdf("ClintFlow Stage 5C PDF Content")
        status, data = self._upload_file(
            self.c1_id, self.u1_token, "whitepaper.pdf", pdf_bytes, "application/pdf"
        )
        self.assertEqual(status, 201)
        self.assertEqual(data["file"]["status"], "ready")
        self.assertGreater(data["file"]["text_length"], 0)

    # --- GET /api/conversations/<id>/files/<file_id> Tests ---

    def test_get_file_unauthenticated_returns_401(self):
        status, data = self._request("GET", f"/api/conversations/{self.c1_id}/files/1")
        self.assertEqual(status, 401)

    def test_get_file_nonexistent_returns_404(self):
        status, data = self._request(
            "GET", f"/api/conversations/{self.c1_id}/files/99999", headers=self._auth_header(self.u1_token)
        )
        self.assertEqual(status, 404)

    def test_get_file_cross_user_returns_404(self):
        # Alice uploads a file
        _, up_data = self._upload_file(
            self.c1_id, self.u1_token, "alice_private.txt", b"Private Alice data", "text/plain"
        )
        file_id = up_data["file"]["id"]

        # Bob attempts to fetch Alice's file
        status, _ = self._request(
            "GET", f"/api/conversations/{self.c1_id}/files/{file_id}", headers=self._auth_header(self.u2_token)
        )
        self.assertEqual(status, 404)

    def test_get_file_returns_extracted_text(self):
        text_content = "This text should be returned in full by the single-file endpoint."
        _, up_data = self._upload_file(
            self.c1_id, self.u1_token, "details.txt", text_content.encode("utf-8"), "text/plain"
        )
        file_id = up_data["file"]["id"]

        status, data = self._request(
            "GET", f"/api/conversations/{self.c1_id}/files/{file_id}", headers=self._auth_header(self.u1_token)
        )
        self.assertEqual(status, 200)
        file_obj = data["file"]
        self.assertEqual(file_obj["id"], file_id)
        self.assertEqual(file_obj["extracted_text"], text_content)
        self.assertEqual(file_obj["text_length"], len(text_content))
        self.assertEqual(file_obj["status"], "ready")

    def test_list_files_omits_raw_extracted_text(self):
        # Verify GET /api/conversations/<id>/files does not include extracted_text
        status, data = self._request(
            "GET", f"/api/conversations/{self.c1_id}/files", headers=self._auth_header(self.u1_token)
        )
        self.assertEqual(status, 200)
        self.assertIn("files", data)
        self.assertGreater(len(data["files"]), 0)
        for f in data["files"]:
            self.assertNotIn("extracted_text", f)
            self.assertIn("text_length", f)
            self.assertIn("status", f)

    # --- POST /api/conversations/<id>/files/<file_id>/process Tests ---

    def test_process_file_unauthenticated_returns_401(self):
        status, data = self._request(
            "POST", f"/api/conversations/{self.c1_id}/files/1/process"
        )
        self.assertEqual(status, 401)

    def test_process_file_cross_user_returns_404(self):
        # Alice uploads a file
        _, up_data = self._upload_file(
            self.c1_id, self.u1_token, "reproc.txt", b"Initial text", "text/plain"
        )
        file_id = up_data["file"]["id"]

        # Bob attempts to trigger processing
        status, _ = self._request(
            "POST", f"/api/conversations/{self.c1_id}/files/{file_id}/process", headers=self._auth_header(self.u2_token)
        )
        self.assertEqual(status, 404)

    def test_process_file_reextracts_and_updates_db(self):
        # Alice uploads a file
        _, up_data = self._upload_file(
            self.c1_id, self.u1_token, "reproc_target.txt", b"Reprocess me anytime.", "text/plain"
        )
        file_id = up_data["file"]["id"]

        # Manually reset status to 'uploaded' in database to simulate a pending/reprocess scenario
        db.update_conversation_file_extraction(
            file_id=file_id,
            conversation_id=self.c1_id,
            user_id=self.u1_id,
            status="uploaded",
            extracted_text=None,
            text_length=0,
            db_path=self.ctx.db_path,
        )

        # Trigger process endpoint
        status, data = self._request(
            "POST", f"/api/conversations/{self.c1_id}/files/{file_id}/process", headers=self._auth_header(self.u1_token)
        )
        self.assertEqual(status, 200)
        file_obj = data["file"]
        self.assertEqual(file_obj["id"], file_id)
        self.assertEqual(file_obj["status"], "ready")
        self.assertEqual(file_obj["text_length"], len("Reprocess me anytime."))

        # Verify DB has updated extracted_text
        record = db.get_conversation_file(file_id, self.c1_id, self.u1_id, db_path=self.ctx.db_path)
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["extracted_text"], "Reprocess me anytime.")

    def test_conversation_deletion_cleans_up_files_and_disk(self):
        # Create a fresh conversation for Alice
        conv_id = self.ctx.create_conversation(self.u1_id, "Temporary Chat")
        _, up_data = self._upload_file(
            conv_id, self.u1_token, "temp_doc.txt", b"Disposable text", "text/plain"
        )
        file_id = up_data["file"]["id"]

        # Fetch storage_id directly from DB
        record = db.get_conversation_file(file_id, conv_id, self.u1_id, db_path=self.ctx.db_path)
        storage_id = record["storage_id"]
        disk_path = file_storage.get_storage_path(storage_id)
        self.assertTrue(os.path.exists(disk_path))

        # Delete conversation
        del_status, _ = self._request(
            "DELETE", f"/api/conversations/{conv_id}", headers=self._auth_header(self.u1_token)
        )
        self.assertEqual(del_status, 200)

        # Verify physical file deleted from disk
        self.assertFalse(os.path.exists(disk_path))

        # Verify database record deleted
        db_file = db.get_conversation_file(file_id, conv_id, self.u1_id, db_path=self.ctx.db_path)
        self.assertIsNone(db_file)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main(verbosity=2)
