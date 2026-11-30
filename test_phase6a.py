import http.client
import http.server
import json
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import db
import file_storage
import server as srv
from server import ClintFlowHandler


class TestPhase6AUnitDB(unittest.TestCase):
    """Unit tests for Phase 6A database helpers and migration."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_phase6a.db")
        db.init_db(self.db_path)
        self.user_a = db.create_user("alice@example.com", db.hash_password("Password123!"), db_path=self.db_path)
        self.user_b = db.create_user("bob@example.com", db.hash_password("Password123!"), db_path=self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_empty_usage_and_storage(self):
        ref = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)
        usage = db.get_user_monthly_usage(self.user_a, reference_time=ref, db_path=self.db_path)
        self.assertEqual(usage["total_words_used"], 0)
        self.assertEqual(usage["words_by_action"], {})
        self.assertEqual(usage["web_searches_used"], 0)
        self.assertEqual(usage["period_start"], "2026-11-01T00:00:00Z")
        self.assertEqual(usage["period_end"], "2026-12-01T00:00:00Z")
        self.assertEqual(db.get_user_storage_bytes(self.user_a, db_path=self.db_path), 0)

    def test_december_year_rollover_boundaries(self):
        ref = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        start_sql, end_sql, start_iso, end_iso = db.get_utc_month_boundaries(ref)
        self.assertEqual(start_sql, "2026-12-01 00:00:00")
        self.assertEqual(end_sql, "2027-01-01 00:00:00")
        self.assertEqual(start_iso, "2026-12-01T00:00:00Z")
        self.assertEqual(end_iso, "2027-01-01T00:00:00Z")

    def test_word_usage_aggregation_and_multiple_actions(self):
        db.create_usage_record("chat_message", 120, user_id=self.user_a, db_path=self.db_path)
        db.create_usage_record("chat_message", 80, user_id=self.user_a, db_path=self.db_path)
        db.create_usage_record("generate_blog", 350, user_id=self.user_a, db_path=self.db_path)
        db.create_usage_record("generate_email", 150, user_id=self.user_a, db_path=self.db_path)
        db.create_usage_record("web_search", 1, user_id=self.user_a, db_path=self.db_path)
        db.create_usage_record("web_search", 1, user_id=self.user_a, db_path=self.db_path)

        # Another user's usage must not leak
        db.create_usage_record("chat_message", 999, user_id=self.user_b, db_path=self.db_path)
        db.create_usage_record("web_search", 5, user_id=self.user_b, db_path=self.db_path)

        usage = db.get_user_monthly_usage(self.user_a, db_path=self.db_path)
        self.assertEqual(usage["total_words_used"], 700)
        self.assertEqual(usage["words_by_action"], {
            "chat_message": 200,
            "generate_blog": 350,
            "generate_email": 150,
        })
        self.assertEqual(usage["web_searches_used"], 2)

        # Existing regression helper still works
        self.assertEqual(db.get_user_usage_total(user_id=self.user_a, action="chat_message", db_path=self.db_path), 200)

    def test_monthly_period_boundaries_exclude_other_months(self):
        with db.get_db(self.db_path) as conn:
            # Inside November 2026
            conn.execute(
                "INSERT INTO usage_records (user_id, action, amount, created_at) VALUES (?, ?, ?, ?);",
                (self.user_a, "chat_message", 100, "2026-11-01 00:00:00"),
            )
            conn.execute(
                "INSERT INTO usage_records (user_id, action, amount, created_at) VALUES (?, ?, ?, ?);",
                (self.user_a, "generate_blog", 250, "2026-11-30 23:59:59"),
            )
            conn.execute(
                "INSERT INTO usage_records (user_id, action, amount, created_at) VALUES (?, ?, ?, ?);",
                (self.user_a, "web_search", 1, "2026-11-15 10:00:00"),
            )
            # Outside November 2026 (October & December)
            conn.execute(
                "INSERT INTO usage_records (user_id, action, amount, created_at) VALUES (?, ?, ?, ?);",
                (self.user_a, "chat_message", 500, "2026-10-31 23:59:59"),
            )
            conn.execute(
                "INSERT INTO usage_records (user_id, action, amount, created_at) VALUES (?, ?, ?, ?);",
                (self.user_a, "chat_message", 600, "2026-12-01 00:00:00"),
            )
            conn.execute(
                "INSERT INTO usage_records (user_id, action, amount, created_at) VALUES (?, ?, ?, ?);",
                (self.user_a, "web_search", 3, "2026-12-01 00:00:00"),
            )

        ref = datetime(2026, 11, 20, 8, 30, 0, tzinfo=timezone.utc)
        usage = db.get_user_monthly_usage(self.user_a, reference_time=ref, db_path=self.db_path)
        self.assertEqual(usage["total_words_used"], 350)
        self.assertEqual(usage["words_by_action"], {"chat_message": 100, "generate_blog": 250})
        self.assertEqual(usage["web_searches_used"], 1)

    def test_storage_calculation_user_scoped_and_ignores_documents(self):
        conv_a = db.create_conversation(self.user_a, "Alice Chat", db_path=self.db_path)
        conv_b = db.create_conversation(self.user_b, "Bob Chat", db_path=self.db_path)

        # Saved document text must NOT be counted in storage_bytes
        db.create_document("Large Doc", "x" * 10000, user_id=self.user_a, db_path=self.db_path)

        f1 = db.create_conversation_file(
            conv_a, self.user_a, "a" * 32, "a1.pdf", "pdf", "application/pdf", 2048,
            status="ready", extracted_text="hello", text_length=5, db_path=self.db_path
        )
        db.create_conversation_file(
            conv_a, self.user_a, "b" * 32, "a2.txt", "txt", "text/plain", 512,
            status="ready", extracted_text="world", text_length=5, db_path=self.db_path
        )
        db.create_conversation_file(
            conv_b, self.user_b, "c" * 32, "b1.pdf", "pdf", "application/pdf", 99999,
            status="ready", extracted_text="bob", text_length=3, db_path=self.db_path
        )

        self.assertEqual(db.get_user_storage_bytes(self.user_a, db_path=self.db_path), 2560)
        self.assertEqual(db.get_user_storage_bytes(self.user_b, db_path=self.db_path), 99999)

        # Deleting a file reduces storage
        db.delete_conversation_file(f1, conv_a, self.user_a, db_path=self.db_path)
        self.assertEqual(db.get_user_storage_bytes(self.user_a, db_path=self.db_path), 512)

    def test_migration_idempotent_preserves_existing_usage_records(self):
        db.create_usage_record("chat_message", 42, user_id=self.user_a, db_path=self.db_path)
        db.init_db(self.db_path)
        db.migrate_phase6a_usage_indexes(self.db_path)
        self.assertEqual(db.get_user_usage_total(user_id=self.user_a, db_path=self.db_path), 42)


class TestPhase6AHTTP(unittest.TestCase):
    """Integration tests for GET /api/usage and web_search usage tracking."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_http_6a.db")
        self.upload_dir = os.path.join(self.tmpdir, "uploads")
        os.makedirs(self.upload_dir, exist_ok=True)

        self._orig_db_path = db.DEFAULT_DB_PATH
        self._orig_upload_dir = file_storage.DEFAULT_UPLOAD_DIR
        db.DEFAULT_DB_PATH = self.db_path
        file_storage.DEFAULT_UPLOAD_DIR = self.upload_dir
        db.init_db(self.db_path)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ClintFlowHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        db.DEFAULT_DB_PATH = self._orig_db_path
        file_storage.DEFAULT_UPLOAD_DIR = self._orig_upload_dir
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _request(self, method, path, body=None, cookie=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        req_headers = headers.copy() if headers else {}
        if cookie:
            req_headers["Cookie"] = cookie
        if isinstance(body, dict):
            payload = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif isinstance(body, bytes):
            payload = body
        else:
            payload = None
        if payload is not None:
            req_headers["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        set_cookie = resp.getheader("Set-Cookie")
        conn.close()
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = {"raw": raw}
        return resp.status, data, set_cookie

    def _signup(self, email):
        status, data, set_cookie = self._request("POST", "/api/auth/signup", {
            "email": email,
            "password": "Password123!"
        })
        self.assertEqual(status, 201)
        cookie = set_cookie.split(";")[0]
        return data["user"], cookie

    def test_unauthenticated_usage_returns_401(self):
        status, data, _ = self._request("GET", "/api/usage")
        self.assertEqual(status, 401)
        self.assertIn("error", data)

    def test_usage_endpoint_returns_user_scoped_data(self):
        alice, alice_cookie = self._signup("alice6a@example.com")
        bob, bob_cookie = self._signup("bob6a@example.com")

        # Empty initial usage for Alice
        status, data, _ = self._request("GET", "/api/usage", cookie=alice_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["user_id"], alice["id"])
        self.assertEqual(data["total_words_used"], 0)
        self.assertEqual(data["words_by_action"], {})
        self.assertEqual(data["web_searches_used"], 0)
        self.assertEqual(data["storage_bytes"], 0)
        self.assertTrue(data["period_start"].endswith("Z"))
        self.assertTrue(data["period_end"].endswith("Z"))

        # Record usage for both users
        db.create_usage_record("chat_message", 50, user_id=alice["id"], db_path=self.db_path)
        db.create_usage_record("generate_blog", 200, user_id=alice["id"], db_path=self.db_path)
        db.create_usage_record("chat_message", 9999, user_id=bob["id"], db_path=self.db_path)

        status, conv_data, _ = self._request("POST", "/api/conversations", {"title": "Files"}, cookie=alice_cookie)
        conv_id = conv_data["conversation"]["id"]
        db.create_conversation_file(
            conv_id, alice["id"], "d" * 32, "doc.txt", "txt", "text/plain", 4096,
            status="ready", extracted_text="abc", text_length=3, db_path=self.db_path
        )

        status, alice_usage, _ = self._request("GET", "/api/usage", cookie=alice_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(alice_usage["total_words_used"], 250)
        self.assertEqual(alice_usage["words_by_action"], {"chat_message": 50, "generate_blog": 200})
        self.assertEqual(alice_usage["storage_bytes"], 4096)

        status, bob_usage, _ = self._request("GET", "/api/usage", cookie=bob_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(bob_usage["total_words_used"], 9999)
        self.assertEqual(bob_usage["storage_bytes"], 0)

    def test_web_search_tracking_success_and_failure(self):
        user, cookie = self._signup("search6a@example.com")
        _, conv_data, _ = self._request("POST", "/api/conversations", {"title": "Search"}, cookie=cookie)
        conv_id = conv_data["conversation"]["id"]

        # 1. Failed web search must NOT increment web_search usage
        with patch.object(srv._web_search, "search_web", return_value={
            "success": False,
            "error": "Tavily timeout",
            "status_code": 502,
        }):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "Latest news?", "web_search": True},
                cookie=cookie,
            )
            self.assertEqual(status, 502)

        _, usage_after_fail, _ = self._request("GET", "/api/usage", cookie=cookie)
        self.assertEqual(usage_after_fail["web_searches_used"], 0)

        # 2. Successful web search increments web_search by 1 and chat_message by word count
        with patch.object(srv._web_search, "search_web", return_value={
            "success": True,
            "results": [{"title": "T", "url": "https://example.com", "snippet": "S"}],
        }), patch.object(srv, "query_groq_chat", return_value=(True, "Here are five concise words.", 200)):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "Latest news?", "web_search": True},
                cookie=cookie,
            )
            self.assertEqual(status, 200)

        _, usage_after_ok, _ = self._request("GET", "/api/usage", cookie=cookie)
        self.assertEqual(usage_after_ok["web_searches_used"], 1)
        self.assertEqual(usage_after_ok["words_by_action"].get("chat_message"), 5)

    def test_usage_endpoint_handles_db_error_safely(self):
        _, cookie = self._signup("dberr6a@example.com")
        with patch.object(db, "get_user_monthly_usage", side_effect=RuntimeError("simulated sqlite failure")):
            status, data, _ = self._request("GET", "/api/usage", cookie=cookie)
        self.assertEqual(status, 500)
        self.assertEqual(data.get("error"), "Failed to retrieve usage data.")
        self.assertNotIn("simulated sqlite failure", json.dumps(data))


if __name__ == "__main__":
    unittest.main()
