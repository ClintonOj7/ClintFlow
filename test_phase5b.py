"""
ClintFlow Stage 5B Regression Suite
====================================
Tests for:
  - Phase 5B database migration (idempotency, table/column creation, existing data preserved)
  - file_storage module (sanitize_filename, get_storage_path, detect_file_type_and_validate,
    save_file_stream, delete_stored_file)
  - Server endpoints via in-process ThreadingHTTPServer on an ephemeral port
      POST   /api/conversations/<id>/files   (upload)
      GET    /api/conversations/<id>/files   (list)
      DELETE /api/conversations/<id>/files/<file_id>   (delete)
      DELETE /api/conversations/<id>         (cascade deletes disk files)
      GET    /data/<anything>                (403 forbidden)

All tests use isolated temporary directories and SQLite databases.
The production clintflow.db is NEVER touched.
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

# ---------------------------------------------------------------------------
# Ensure the project directory is on sys.path so we can import the modules
# ---------------------------------------------------------------------------
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import db
import file_storage


# ---------------------------------------------------------------------------
# Helpers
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


class _ServerContext:
    """Spins up an isolated ClintFlow in-process server for testing."""

    def __init__(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="cf_test_")
        self.db_path = os.path.join(self.tmp_dir, "test.db")
        self.upload_dir = os.path.join(self.tmp_dir, "uploads")
        os.makedirs(self.upload_dir, exist_ok=True)
        self.port = _free_port()
        self._server = None
        self._thread = None

    def start(self):
        import http.server

        # Redirect db to our isolated test database BEFORE server imports it
        db.DEFAULT_DB_PATH = self.db_path
        db.init_db(self.db_path)

        # Redirect file_storage to our isolated upload directory
        file_storage.DEFAULT_UPLOAD_DIR = self.upload_dir

        # Import server (or reload to pick up the patched db/file_storage references)
        import server as srv
        # Also patch _file_storage inside the server module to use our upload dir
        srv._file_storage.DEFAULT_UPLOAD_DIR = self.upload_dir

        handler = srv.ClintFlowHandler
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self._server.timeout = 1
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        time.sleep(0.25)  # let the server bind
        return self

    def _serve(self):
        try:
            self._server.serve_forever(poll_interval=0.05)
        except Exception:
            pass

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        # Cleanup temp dir
        import shutil
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Convenience DB helpers (operate on the isolated test db)
    # ------------------------------------------------------------------
    def create_user(self, email="test@x.com", password_hash="hash"):
        return db.create_user(email, password_hash, db_path=self.db_path)

    def create_session(self, user_id):
        token = secrets.token_hex(32)
        db.create_session(token, user_id, db_path=self.db_path)
        return token

    def create_conversation(self, user_id, title="Test Conv"):
        return db.create_conversation(user_id, title, db_path=self.db_path)

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------
    def _conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)

    def get(self, path, headers=None):
        conn = self._conn()
        conn.request("GET", path, headers=headers or {})
        return conn.getresponse()

    def post_json(self, path, body, headers=None):
        data = json.dumps(body).encode("utf-8")
        h = {"Content-Type": "application/json", "Content-Length": str(len(data))}
        if headers:
            h.update(headers)
        conn = self._conn()
        conn.request("POST", path, body=data, headers=h)
        return conn.getresponse()

    def post_file(self, path, filename, file_bytes, mime="application/octet-stream", cookie=None, field="file"):
        body, boundary = _make_multipart(field, filename, file_bytes, mime)
        h = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        }
        if cookie:
            h["Cookie"] = f"clintflow_session={cookie}"
        conn = self._conn()
        conn.request("POST", path, body=body, headers=h)
        return conn.getresponse()

    def delete(self, path, cookie=None):
        h = {}
        if cookie:
            h["Cookie"] = f"clintflow_session={cookie}"
        conn = self._conn()
        conn.request("DELETE", path, headers=h)
        return conn.getresponse()

    def json_body(self, resp):
        return json.loads(resp.read().decode("utf-8"))


# ===========================================================================
# 1. Database Migration Tests
# ===========================================================================

class TestPhase5BDatabase(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="cf_db_test_")
        self.db_path = os.path.join(self.tmp_dir, "test.db")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _table_exists(self, conn, table):
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
        )
        return cur.fetchone() is not None

    def _column_exists(self, conn, table, column):
        cur = conn.execute(f"PRAGMA table_info({table})")
        return any(row[1] == column for row in cur.fetchall())

    def test_migration_creates_conversation_files_table(self):
        db.init_db(self.db_path)
        with sqlite3.connect(self.db_path) as conn:
            self.assertTrue(self._table_exists(conn, "conversation_files"))

    def test_migration_creates_messages_file_ids_column(self):
        db.init_db(self.db_path)
        with sqlite3.connect(self.db_path) as conn:
            self.assertTrue(self._column_exists(conn, "messages", "file_ids"))

    def test_migration_is_idempotent(self):
        """Running init_db multiple times must not raise."""
        for _ in range(3):
            db.init_db(self.db_path)

    def test_existing_messages_preserved(self):
        db.init_db(self.db_path)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO users (email, password_hash) VALUES ('e@e.com', 'h')"
            )
            uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO conversations (user_id, title) VALUES (?,?)", (uid, "Old Conv")
            )
            cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?,?,?)",
                (cid, "user", "hello"),
            )
        # Re-run migration
        db.init_db(self.db_path)
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT content FROM messages WHERE role='user'").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "hello")

    def test_conversation_files_table_columns(self):
        db.init_db(self.db_path)
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("PRAGMA table_info(conversation_files)")
            cols = {row[1] for row in cur.fetchall()}
        expected = {
            "id", "conversation_id", "user_id", "storage_id",
            "original_filename", "file_type", "mime_type", "file_size",
            "extracted_text", "text_length", "status", "error_message", "created_at",
        }
        self.assertTrue(expected.issubset(cols), f"Missing columns: {expected - cols}")

    def test_create_and_list_conversation_file_record(self):
        db.init_db(self.db_path)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("INSERT INTO users (email, password_hash) VALUES ('u2@e.com', 'h')")
            uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute("INSERT INTO conversations (user_id, title) VALUES (?,?)", (uid, "C1"))
            cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        file_id = db.create_conversation_file(
            conversation_id=cid,
            user_id=uid,
            storage_id="a" * 32,
            original_filename="test.txt",
            file_type="txt",
            mime_type="text/plain",
            file_size=42,
            db_path=self.db_path,
        )
        rec = db.get_conversation_file(file_id, cid, uid, db_path=self.db_path)
        self.assertEqual(rec["original_filename"], "test.txt")
        self.assertEqual(rec["status"], "uploaded")

        files = db.list_conversation_files(cid, uid, db_path=self.db_path)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["original_filename"], "test.txt")

    def test_delete_conversation_file_record(self):
        db.init_db(self.db_path)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("INSERT INTO users (email, password_hash) VALUES ('u3@e.com', 'h')")
            uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute("INSERT INTO conversations (user_id, title) VALUES (?,?)", (uid, "C2"))
            cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        file_id = db.create_conversation_file(
            cid, uid, "b" * 32, "del.txt", "txt", "text/plain", 10,
            db_path=self.db_path,
        )
        db.delete_conversation_file(file_id, cid, uid, db_path=self.db_path)
        files = db.list_conversation_files(cid, uid, db_path=self.db_path)
        self.assertEqual(len(files), 0)


# ===========================================================================
# 2. file_storage Module Tests
# ===========================================================================

class TestFileStorage(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="cf_fs_test_")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    # sanitize_filename ---------------------------------------------------
    def test_sanitize_normal_filename(self):
        self.assertEqual(file_storage.sanitize_filename("report.txt"), "report.txt")

    def test_sanitize_strips_path_traversal(self):
        result = file_storage.sanitize_filename("../../etc/passwd")
        self.assertNotIn("..", result)
        self.assertNotIn("/", result)

    def test_sanitize_windows_path(self):
        result = file_storage.sanitize_filename("C:\\Users\\evil\\secret.txt")
        self.assertNotIn("\\", result)
        self.assertNotIn(":", result)

    def test_sanitize_special_chars_replaced(self):
        result = file_storage.sanitize_filename("my file (1).txt")
        self.assertRegex(result, r"^[a-zA-Z0-9._-]+$")

    def test_sanitize_empty_returns_fallback(self):
        self.assertEqual(file_storage.sanitize_filename(""), "unnamed_file")
        self.assertEqual(file_storage.sanitize_filename(None), "unnamed_file")

    def test_sanitize_long_stem_truncated(self):
        long_name = "a" * 200 + ".txt"
        result = file_storage.sanitize_filename(long_name)
        self.assertLessEqual(len(result), 110)  # 80 stem + extension + some buffer

    # get_storage_path ---------------------------------------------------
    def test_get_storage_path_valid(self):
        storage_id = "a" * 32
        path = file_storage.get_storage_path(storage_id, self.tmp_dir)
        self.assertTrue(path.startswith(os.path.realpath(self.tmp_dir)))
        self.assertTrue(path.endswith(".dat"))

    def test_get_storage_path_rejects_non_hex(self):
        with self.assertRaises(ValueError):
            file_storage.get_storage_path("ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ", self.tmp_dir)

    def test_get_storage_path_rejects_wrong_length(self):
        with self.assertRaises(ValueError):
            file_storage.get_storage_path("abc", self.tmp_dir)

    def test_get_storage_path_rejects_empty(self):
        with self.assertRaises(ValueError):
            file_storage.get_storage_path("", self.tmp_dir)

    # detect_file_type_and_validate --------------------------------------
    def test_detect_valid_txt(self):
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b"Hello, world!", "readme.txt"
        )
        self.assertTrue(ok)
        self.assertEqual(ft, "txt")
        self.assertEqual(mt, "text/plain")
        self.assertIsNone(err)

    def test_detect_valid_pdf(self):
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b"%PDF-1.4 fake content", "doc.pdf"
        )
        self.assertTrue(ok)
        self.assertEqual(ft, "pdf")

    def test_detect_invalid_pdf_missing_header(self):
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b"This is not a PDF file", "doc.pdf"
        )
        self.assertFalse(ok)
        self.assertIsNotNone(err)

    def test_detect_txt_with_null_byte_rejected(self):
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b"Hello\x00world", "file.txt"
        )
        self.assertFalse(ok)
        self.assertIsNotNone(err)

    def test_detect_unsupported_extension(self):
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b"<html>", "page.html"
        )
        self.assertFalse(ok)
        self.assertIsNotNone(err)

    def test_detect_csv(self):
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b"col1,col2\n1,2\n", "data.csv"
        )
        self.assertTrue(ok)
        self.assertEqual(ft, "csv")

    def test_detect_json(self):
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b'{"key": "value"}', "config.json"
        )
        self.assertTrue(ok)
        self.assertEqual(ft, "json")

    def test_detect_markdown(self):
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b"# Title\n\nBody text.", "notes.md"
        )
        self.assertTrue(ok)
        self.assertIn(ft, ("md", "markdown"))

    # save_file_stream and delete_stored_file ----------------------------
    def test_save_and_delete_file(self):
        storage_id = file_storage.generate_storage_id()
        self.assertEqual(len(storage_id), 32)
        content = b"test content"
        file_storage.save_file_stream(content, storage_id, self.tmp_dir)
        stored_path = file_storage.get_storage_path(storage_id, self.tmp_dir)
        self.assertTrue(os.path.exists(stored_path))
        deleted = file_storage.delete_stored_file(storage_id, self.tmp_dir)
        self.assertTrue(deleted)
        self.assertFalse(os.path.exists(stored_path))

    def test_delete_nonexistent_returns_false(self):
        storage_id = file_storage.generate_storage_id()
        result = file_storage.delete_stored_file(storage_id, self.tmp_dir)
        self.assertFalse(result)

    def test_save_oversized_raises(self):
        storage_id = file_storage.generate_storage_id()
        big = b"x" * (file_storage.MAX_FILE_SIZE + 1)
        with self.assertRaises((ValueError, Exception)):
            file_storage.save_file_stream(big, storage_id, self.tmp_dir)

    def test_default_upload_dir_outside_doc_root(self):
        # FIX 1: Verify default upload dir is physically outside project root
        project_root = os.path.dirname(os.path.abspath(__file__))
        default_dir = os.path.realpath(file_storage.DEFAULT_UPLOAD_DIR)
        real_project = os.path.realpath(project_root)
        self.assertNotEqual(
            os.path.commonpath([real_project, default_dir]),
            real_project,
            "DEFAULT_UPLOAD_DIR must be outside project document root"
        )

    def test_detect_json_malformed_rejected(self):
        # FIX 3: Malformed JSON syntax must be rejected
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b'{"key": "value", unclosed', "broken.json"
        )
        self.assertFalse(ok)
        self.assertIn("Malformed JSON", err)

    def test_detect_json_plain_text_rejected(self):
        # FIX 3: Valid UTF-8 plain text must not pass as JSON
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            b"Plain text message is not JSON", "not_json.json"
        )
        self.assertFalse(ok)
        self.assertIn("Malformed JSON", err)

    def test_detect_json_large_valid_accepted(self):
        # FIX 3: Valid JSON larger than 8 KB must be accepted
        large_dict = {"items": [{"id": i, "name": f"item_{i}" * 10} for i in range(200)]}
        large_json_bytes = json.dumps(large_dict).encode("utf-8")
        self.assertGreater(len(large_json_bytes), 8192)
        ok, ft, mt, err = file_storage.detect_file_type_and_validate(
            large_json_bytes, "large.json"
        )
        self.assertTrue(ok)
        self.assertEqual(ft, "json")
        self.assertIsNone(err)

    def test_get_storage_path_canonical_containment(self):
        # FIX 2: Resolves canonical path and validates direct containment
        storage_id = file_storage.generate_storage_id()
        path = file_storage.get_storage_path(storage_id, self.tmp_dir)
        self.assertEqual(os.path.dirname(path), os.path.realpath(self.tmp_dir))
        self.assertEqual(os.path.basename(path), f"{storage_id}.dat")


# ===========================================================================
# 3. Server Integration Tests
# ===========================================================================

class TestPhase5BServerIntegration(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.ctx = _ServerContext()
        cls.ctx.start()

        # Create two users
        cls.user1_id = cls.ctx.create_user("alice@test.com", "hash1")
        cls.user1_token = cls.ctx.create_session(cls.user1_id)
        cls.user2_id = cls.ctx.create_user("bob@test.com", "hash2")
        cls.user2_token = cls.ctx.create_session(cls.user2_id)

        # Create a conversation owned by user1
        cls.conv1_id = cls.ctx.create_conversation(cls.user1_id, "Alice Conv")
        # Create a conversation owned by user2
        cls.conv2_id = cls.ctx.create_conversation(cls.user2_id, "Bob Conv")

    @classmethod
    def tearDownClass(cls):
        cls.ctx.stop()

    def _upload(self, conv_id, filename, content, mime="text/plain", token=None):
        token = token or self.user1_token
        path = f"/api/conversations/{conv_id}/files"
        return self.ctx.post_file(path, filename, content, mime, cookie=token)

    # ------------------------------------------------------------------ auth
    def test_upload_unauthenticated_returns_401(self):
        resp = self.ctx.post_file(
            f"/api/conversations/{self.conv1_id}/files",
            "test.txt", b"hello", cookie=None
        )
        self.assertEqual(resp.status, 401)

    def test_list_files_unauthenticated_returns_401(self):
        resp = self.ctx.get(f"/api/conversations/{self.conv1_id}/files")
        self.assertEqual(resp.status, 401)

    def test_delete_file_unauthenticated_returns_401(self):
        resp = self.ctx.delete(f"/api/conversations/{self.conv1_id}/files/9999")
        self.assertEqual(resp.status, 401)

    # ------------------------------------------------------------------ cross-user
    def test_upload_to_other_users_conversation_returns_404(self):
        # user2 tries to upload to user1's conversation
        resp = self._upload(self.conv1_id, "evil.txt", b"content", token=self.user2_token)
        self.assertEqual(resp.status, 404)

    def test_list_files_other_users_conversation_returns_404(self):
        resp = self.ctx.get(
            f"/api/conversations/{self.conv1_id}/files",
            headers={"Cookie": f"clintflow_session={self.user2_token}"},
        )
        self.assertEqual(resp.status, 404)

    # ------------------------------------------------------------------ happy-path uploads
    def test_upload_txt_returns_201_with_metadata(self):
        resp = self._upload(self.conv1_id, "hello.txt", b"Hello, world!")
        self.assertEqual(resp.status, 201)
        body = self.ctx.json_body(resp)
        self.assertIn("file", body)
        f = body["file"]
        self.assertEqual(f["original_filename"], "hello.txt")
        self.assertEqual(f["file_type"], "txt")
        self.assertNotIn("storage_id", f)

    def test_upload_md_returns_201(self):
        resp = self._upload(self.conv1_id, "notes.md", b"# Title\nContent")
        self.assertEqual(resp.status, 201)

    def test_upload_csv_returns_201(self):
        resp = self._upload(self.conv1_id, "data.csv", b"col1,col2\n1,2\n")
        self.assertEqual(resp.status, 201)

    def test_upload_json_returns_201(self):
        resp = self._upload(self.conv1_id, "cfg.json", b'{"k": "v"}')
        self.assertEqual(resp.status, 201)

    def test_upload_pdf_returns_201(self):
        resp = self._upload(self.conv1_id, "doc.pdf", b"%PDF-1.4 fake content",
                            mime="application/pdf")
        self.assertEqual(resp.status, 201)

    # ------------------------------------------------------------------ validation
    def test_upload_unsupported_extension_returns_415(self):
        resp = self._upload(self.conv1_id, "page.html", b"<html>")
        self.assertEqual(resp.status, 415)

    def test_upload_txt_with_null_bytes_returns_415(self):
        resp = self._upload(self.conv1_id, "bad.txt", b"Hello\x00World")
        self.assertEqual(resp.status, 415)

    def test_upload_fake_pdf_returns_415(self):
        resp = self._upload(self.conv1_id, "fake.pdf", b"This is NOT a PDF",
                            mime="application/pdf")
        self.assertEqual(resp.status, 415)

    def test_upload_oversized_file_returns_413(self):
        big = b"x" * (file_storage.MAX_FILE_SIZE + 1)
        resp = self._upload(self.conv1_id, "big.txt", big)
        self.assertEqual(resp.status, 413)

    def test_upload_wrong_field_name_returns_400(self):
        body, boundary = _make_multipart("document", "test.txt", b"content")
        h = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
            "Cookie": f"clintflow_session={self.user1_token}",
        }
        conn = http.client.HTTPConnection("127.0.0.1", self.ctx.port, timeout=5)
        conn.request("POST", f"/api/conversations/{self.conv1_id}/files", body=body, headers=h)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)

    def test_upload_path_traversal_filename_sanitized(self):
        # A path-traversal filename should be sanitized, not cause a 500
        resp = self._upload(self.conv1_id, "../../etc/passwd.txt", b"content")
        # Either 201 (sanitized and accepted) or 415 (extension check strips to no ext)
        self.assertIn(resp.status, (201, 400, 415))
        resp.read()

    def test_upload_non_multipart_returns_400(self):
        data = b"plain body"
        h = {
            "Content-Type": "application/json",
            "Content-Length": str(len(data)),
            "Cookie": f"clintflow_session={self.user1_token}",
        }
        conn = http.client.HTTPConnection("127.0.0.1", self.ctx.port, timeout=5)
        conn.request("POST", f"/api/conversations/{self.conv1_id}/files", body=data, headers=h)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)

    # ------------------------------------------------------------------ list
    def test_list_files_returns_uploaded_files(self):
        # Upload a fresh file
        self._upload(self.conv1_id, "list_test.txt", b"list me").read()
        resp = self.ctx.get(
            f"/api/conversations/{self.conv1_id}/files",
            headers={"Cookie": f"clintflow_session={self.user1_token}"},
        )
        self.assertEqual(resp.status, 200)
        body = self.ctx.json_body(resp)
        self.assertIn("files", body)
        self.assertIsInstance(body["files"], list)
        # storage_id must never be exposed
        for f in body["files"]:
            self.assertNotIn("storage_id", f)

    # ------------------------------------------------------------------ delete
    def test_delete_file_removes_record_and_disk_file(self):
        resp = self._upload(self.conv1_id, "delete_me.txt", b"bye")
        self.assertEqual(resp.status, 201)
        file_id = self.ctx.json_body(resp)["file"]["id"]

        # Get storage_id directly from DB for verification
        with sqlite3.connect(self.ctx.db_path) as conn:
            row = conn.execute(
                "SELECT storage_id FROM conversation_files WHERE id=?", (file_id,)
            ).fetchone()
        self.assertIsNotNone(row)
        storage_id = row[0]
        disk_path = file_storage.get_storage_path(storage_id, self.ctx.upload_dir)
        self.assertTrue(os.path.exists(disk_path), "Disk file should exist before delete")

        del_resp = self.ctx.delete(
            f"/api/conversations/{self.conv1_id}/files/{file_id}",
            cookie=self.user1_token,
        )
        self.assertEqual(del_resp.status, 200)
        del_resp.read()

        # DB record gone
        with sqlite3.connect(self.ctx.db_path) as conn:
            row2 = conn.execute(
                "SELECT id FROM conversation_files WHERE id=?", (file_id,)
            ).fetchone()
        self.assertIsNone(row2)

        # Disk file gone
        self.assertFalse(os.path.exists(disk_path), "Disk file should be removed after delete")

    def test_delete_nonexistent_file_returns_404(self):
        resp = self.ctx.delete(
            f"/api/conversations/{self.conv1_id}/files/999999",
            cookie=self.user1_token,
        )
        self.assertEqual(resp.status, 404)
        resp.read()

    def test_delete_file_cross_user_returns_404(self):
        # Upload as user1
        up = self._upload(self.conv1_id, "secret.txt", b"secret")
        self.assertEqual(up.status, 201)
        file_id = self.ctx.json_body(up)["file"]["id"]

        # Delete attempt as user2 — should 404 (conv not owned by user2)
        del_resp = self.ctx.delete(
            f"/api/conversations/{self.conv1_id}/files/{file_id}",
            cookie=self.user2_token,
        )
        self.assertEqual(del_resp.status, 404)
        del_resp.read()

    # ------------------------------------------------------------------ cascade
    def test_conversation_delete_cascades_to_disk_files(self):
        # Create a fresh conversation for this test so we can delete it safely
        cascade_conv_id = self.ctx.create_conversation(self.user1_id, "Cascade Test")
        resp = self._upload(cascade_conv_id, "cascade.txt", b"will be cleaned up")
        self.assertEqual(resp.status, 201)
        file_id = self.ctx.json_body(resp)["file"]["id"]

        with sqlite3.connect(self.ctx.db_path) as conn:
            row = conn.execute(
                "SELECT storage_id FROM conversation_files WHERE id=?", (file_id,)
            ).fetchone()
        storage_id = row[0]
        disk_path = file_storage.get_storage_path(storage_id, self.ctx.upload_dir)
        self.assertTrue(os.path.exists(disk_path))

        # Delete the conversation
        del_resp = self.ctx.delete(
            f"/api/conversations/{cascade_conv_id}",
            cookie=self.user1_token,
        )
        self.assertEqual(del_resp.status, 200)
        del_resp.read()

        # Disk file should be gone
        self.assertFalse(os.path.exists(disk_path), "Disk file must be cleaned up on conversation delete")

    # ------------------------------------------------------------------ /data/ blocking
    def test_data_directory_access_forbidden(self):
        resp = self.ctx.get("/data/uploads/somefile.dat")
        self.assertEqual(resp.status, 403)
        resp.read()

    def test_data_root_forbidden(self):
        resp = self.ctx.get("/data/")
        self.assertEqual(resp.status, 403)
        resp.read()

    # ------------------------------------------------------------------ remediation: encoded & case-insensitive static bypass
    def test_static_access_encoded_data_path_forbidden(self):
        # FIX 1: URL-encoded variants of /data/ must be rejected with 403
        for path in ("/%64ata/uploads/test.dat", "/%64%61%74%61/uploads/test.dat"):
            resp = self.ctx.get(path)
            self.assertEqual(resp.status, 403, f"Expected 403 for {path}")
            resp.read()

    def test_static_access_alternate_case_forbidden(self):
        # FIX 1: Alternate-case variants of /data/ on Windows must be rejected with 403
        for path in ("/DATA/uploads/test.dat", "/Data/uploads/test.dat", "/DaTa/"):
            resp = self.ctx.get(path)
            self.assertEqual(resp.status, 403, f"Expected 403 for {path}")
            resp.read()

    def test_static_access_dot_dat_extension_forbidden(self):
        # FIX 1: Internal .dat storage files must be blocked directly
        for path in ("/test.dat", "/uploads/test.dat", "/TEST.DAT"):
            resp = self.ctx.get(path)
            self.assertEqual(resp.status, 403, f"Expected 403 for {path}")
            resp.read()

    # ------------------------------------------------------------------ remediation: JSON validation in server upload
    def test_upload_malformed_json_returns_415(self):
        # FIX 3: Server rejects malformed JSON with 415
        resp = self._upload(self.conv1_id, "broken.json", b"{invalid json syntax", mime="application/json")
        self.assertEqual(resp.status, 415)
        body = self.ctx.json_body(resp)
        self.assertIn("error", body)
        self.assertIn("Malformed JSON", body["error"])

    def test_upload_json_over_8kb_accepted(self):
        # FIX 3: Server accepts valid JSON larger than 8 KB
        large_dict = {"data": [{"index": i, "val": f"val_{i}" * 15} for i in range(250)]}
        large_bytes = json.dumps(large_dict).encode("utf-8")
        self.assertGreater(len(large_bytes), 8192)
        resp = self._upload(self.conv1_id, "large_valid.json", large_bytes, mime="application/json")
        self.assertEqual(resp.status, 201)
        body = self.ctx.json_body(resp)
        self.assertEqual(body["file"]["file_type"], "json")

    # ------------------------------------------------------------------ remediation: truncated/incomplete multipart
    def test_upload_incomplete_body_rejected_with_400(self):
        # FIX 4: Server rejects truncated/prematurely terminated multipart body
        boundary = "IncompleteBoundary" + secrets.token_hex(4)
        short_body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="test.txt"\r\n\r\n'
            f"hello"
        ).encode("utf-8")
        declared_length = len(short_body) + 500

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(5.0)
        s.connect(("127.0.0.1", self.ctx.port))
        req_header = (
            f"POST /api/conversations/{self.conv1_id}/files HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.ctx.port}\r\n"
            f"Content-Type: multipart/form-data; boundary={boundary}\r\n"
            f"Content-Length: {declared_length}\r\n"
            f"Cookie: clintflow_session={self.user1_token}\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("utf-8")
        s.sendall(req_header + short_body)
        # Half-close write stream so server rfile.read() receives EOF for remaining declared bytes
        s.shutdown(socket.SHUT_WR)

        response_bytes = b""
        while True:
            try:
                chunk = s.recv(4096)
                if not chunk:
                    break
                response_bytes += chunk
            except Exception:
                break
        s.close()

        resp_text = response_bytes.decode("utf-8", errors="replace")
        self.assertIn("400 Bad Request", resp_text)
        self.assertIn("Incomplete request body", resp_text)

    # ------------------------------------------------------------------ existing chat unaffected
    def test_ordinary_chat_endpoint_still_accessible(self):
        # POST /api/conversations/<id>/messages without web_search should still be reachable
        # (will fail 422/500 without a real API key, but NOT 404/405)
        data = json.dumps({"message": "hello"}).encode()
        h = {
            "Content-Type": "application/json",
            "Content-Length": str(len(data)),
            "Cookie": f"clintflow_session={self.user1_token}",
        }
        conn = http.client.HTTPConnection("127.0.0.1", self.ctx.port, timeout=5)
        conn.request("POST", f"/api/conversations/{self.conv1_id}/messages", body=data, headers=h)
        resp = conn.getresponse()
        resp.read()
        # Must NOT be 404 (route must exist)
        self.assertNotEqual(resp.status, 404)


# ===========================================================================
# Entry point
# ===========================================================================

if __name__ == "__main__":
    unittest.main(verbosity=2)
