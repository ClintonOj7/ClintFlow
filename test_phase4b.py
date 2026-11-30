"""
Stage 4B Integration & Unit Tests: Database and Backend Orchestration
ClintFlow Phase 4: Web Intelligence

Tests:
Part 1: Database Layer Unit Tests
  1. Migration adds 'sources' column to messages table.
  2. Migration is idempotent (safe to run repeatedly).
  3. add_message with sources serializes to JSON in DB.
  4. add_message without sources stores NULL.
  5. get_conversation_messages parses valid JSON sources into list of dicts.
  6. get_conversation_messages handles malformed JSON gracefully.

Part 2: Server API Integration Tests (using in-process test server)
  7. POST /api/conversations/<id>/messages without auth returns 401.
  8. Ordinary chat (web_search omitted) proceeds normally without search.
  9. Ordinary chat (web_search: false) does not trigger search.
 10. Non-boolean web_search is treated as false.
 11. Web search enabled (web_search: true) with search success:
     - Calls search_web with prompt
     - Formats XML-delimited grounding prompt for Groq
     - Returns sources in HTTP response
     - Persists sources in DB
 12. GET /api/conversations/<id> returns persisted sources for web-searched messages.
 13. Web search failure (e.g. 503): returns explicit error, Groq NOT called, no assistant msg saved.
 14. Web search rate limit (429): returns explicit error, Groq NOT called.
 15. Groq failure after successful search: returns error, no assistant message saved.
 16. Cross-user isolation: User B cannot read or post to User A's conversation.
 17. Empty content rejected (400) before search or Groq are invoked.
"""

import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import db
import server


class TestPhase4BDatabase(unittest.TestCase):
    """Part 1: Database layer unit tests for sources migration and message persistence."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_clintflow.db")
        db.init_db(self.db_path)
        pwd_hash = db.hash_password("testpass123")
        self.user_id = db.create_user("db_test@test.local", pwd_hash, db_path=self.db_path)
        self.conv_id = db.create_conversation(self.user_id, "Test Conversation", db_path=self.db_path)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_migration_adds_sources_column(self):
        """Verify the 'sources' column exists in messages table after migration."""
        with db.get_db(self.db_path) as conn:
            cursor = conn.execute("PRAGMA table_info(messages);")
            columns = [row["name"] for row in cursor.fetchall()]
        self.assertIn("sources", columns)

    def test_migration_is_idempotent(self):
        """Calling migrate_messages_add_sources repeatedly must not raise errors."""
        try:
            db.migrate_messages_add_sources(self.db_path)
            db.migrate_messages_add_sources(self.db_path)
        except Exception as e:
            self.fail(f"Repeated migration raised an unexpected exception: {e}")

    def test_add_message_with_sources(self):
        """add_message persists sources correctly as JSON in the database."""
        sources = [
            {"title": "Doc A", "url": "https://example.com/a", "snippet": "Text A"},
            {"title": "Doc B", "url": "https://example.com/b", "snippet": "Text B"},
        ]
        msg_id = db.add_message(self.conv_id, "assistant", "Answer citing sources.",
                                sources=sources, db_path=self.db_path)
        self.assertIsInstance(msg_id, int)

        # Inspect raw database record
        with db.get_db(self.db_path) as conn:
            cursor = conn.execute("SELECT sources FROM messages WHERE id = ?;", (msg_id,))
            raw_sources = cursor.fetchone()["sources"]
        self.assertIsNotNone(raw_sources)
        parsed = json.loads(raw_sources)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["url"], "https://example.com/a")

    def test_add_message_without_sources_stores_null(self):
        """add_message without sources stores NULL in the database."""
        msg_id = db.add_message(self.conv_id, "user", "Hello without sources", db_path=self.db_path)
        with db.get_db(self.db_path) as conn:
            cursor = conn.execute("SELECT sources FROM messages WHERE id = ?;", (msg_id,))
            raw_sources = cursor.fetchone()["sources"]
        self.assertIsNone(raw_sources)

    def test_get_conversation_messages_parses_sources_json(self):
        """get_conversation_messages parses JSON sources into list of dicts."""
        sources = [{"title": "Source 1", "url": "https://example.com/1", "snippet": "Info 1"}]
        db.add_message(self.conv_id, "assistant", "Response", sources=sources, db_path=self.db_path)

        msgs = db.get_conversation_messages(self.conv_id, self.user_id, db_path=self.db_path)
        self.assertEqual(len(msgs), 1)
        self.assertIsInstance(msgs[0]["sources"], list)
        self.assertEqual(msgs[0]["sources"][0]["title"], "Source 1")

    def test_get_conversation_messages_handles_malformed_sources_json(self):
        """If raw DB contains corrupt JSON, get_conversation_messages returns None for sources instead of crashing."""
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "INSERT INTO messages (conversation_id, role, content, sources) VALUES (?, ?, ?, ?);",
                (self.conv_id, "assistant", "Corrupt msg", "NOT_VALID_JSON{")
            )
        msgs = db.get_conversation_messages(self.conv_id, self.user_id, db_path=self.db_path)
        self.assertEqual(len(msgs), 1)
        self.assertIsNone(msgs[0]["sources"])


class TestPhase4BServerIntegration(unittest.TestCase):
    """Part 2: HTTP server endpoint integration tests with mocked Groq and Tavily search."""

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.mkdtemp()
        cls.db_path = os.path.join(cls.temp_dir, "test_server.db")
        db.init_db(cls.db_path)

        # Patch default DB path in db module for this server instance
        cls.orig_default_db = db.DEFAULT_DB_PATH
        db.DEFAULT_DB_PATH = cls.db_path

        # Start in-process ThreadingHTTPServer on an ephemeral port
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.ClintFlowHandler)
        cls.port = cls.httpd.server_port
        cls.server_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        db.DEFAULT_DB_PATH = cls.orig_default_db
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.temp_dir, ignore_errors=True)

    def _request(self, method: str, path: str, body=None, cookie: str = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        data = resp.read()
        set_cookie = resp.getheader("Set-Cookie")
        conn.close()
        try:
            parsed = json.loads(data)
        except Exception:
            parsed = None
        return status, parsed, set_cookie

    def _signup(self, email: str, password: str = "SecurePass123!"):
        status, data, set_cookie = self._request("POST", "/api/auth/signup", {"email": email, "password": password})
        self.assertEqual(status, 201, f"Signup failed: {data}")
        token = None
        if set_cookie and "clintflow_session=" in set_cookie:
            token = set_cookie.split("clintflow_session=")[1].split(";")[0]
        self.assertIsNotNone(token, "Session token not found in Set-Cookie header")
        return f"clintflow_session={token}"

    def _create_conv(self, cookie: str, title: str = "New Chat"):
        status, data, _ = self._request("POST", "/api/conversations", {"title": title}, cookie=cookie)
        self.assertEqual(status, 201)
        return data["conversation"]["id"]

    def test_unauthenticated_send_message_returns_401(self):
        """Sending a message without authentication must return 401."""
        status, data, _ = self._request("POST", "/api/conversations/1/messages", {"content": "Hello"})
        self.assertEqual(status, 401)
        self.assertIn("error", data)

    def test_ordinary_chat_when_web_search_omitted(self):
        """When web_search is omitted, behaves as ordinary chat without calling search_web."""
        cookie = self._signup(f"u_ordinary_{int(time.time()*1000)}@test.local")
        conv_id = self._create_conv(cookie)

        mock_groq = MagicMock(return_value=(True, "Plain AI answer.", 200))
        mock_search = MagicMock()

        with patch("server.query_groq_chat", mock_groq), patch("server._web_search.search_web", mock_search):
            status, data, _ = self._request(
                "POST",
                f"/api/conversations/{conv_id}/messages",
                {"content": "Hello ClintFlow"},
                cookie=cookie
            )

        self.assertEqual(status, 200)
        mock_search.assert_not_called()
        self.assertTrue(mock_groq.called)
        msg = data["message"]
        self.assertEqual(msg["content"], "Plain AI answer.")
        self.assertEqual(msg.get("sources"), [])

    def test_ordinary_chat_when_web_search_false(self):
        """When web_search is explicitly false, search_web is not called."""
        cookie = self._signup(f"u_false_{int(time.time()*1000)}@test.local")
        conv_id = self._create_conv(cookie)

        mock_groq = MagicMock(return_value=(True, "No search answer.", 200))
        mock_search = MagicMock()

        with patch("server.query_groq_chat", mock_groq), patch("server._web_search.search_web", mock_search):
            status, data, _ = self._request(
                "POST",
                f"/api/conversations/{conv_id}/messages",
                {"content": "Tell me a joke", "web_search": False},
                cookie=cookie
            )

        self.assertEqual(status, 200)
        mock_search.assert_not_called()
        self.assertEqual(data["message"]["content"], "No search answer.")

    def test_non_boolean_web_search_rejected_with_400(self):
        """web_search with explicit invalid values ("true", 1, null, array) is rejected with 400."""
        cookie = self._signup(f"u_nonbool_{int(time.time()*1000)}@test.local")
        conv_id = self._create_conv(cookie)

        mock_groq = MagicMock()
        mock_search = MagicMock()

        invalid_values = ["true", "false", 1, 0, None, ["item"], {"nested": True}]

        with patch("server.query_groq_chat", mock_groq), patch("server._web_search.search_web", mock_search):
            for invalid_val in invalid_values:
                status, data, _ = self._request(
                    "POST",
                    f"/api/conversations/{conv_id}/messages",
                    {"content": "Hello", "web_search": invalid_val},
                    cookie=cookie
                )
                self.assertEqual(status, 400, f"Expected 400 for web_search={invalid_val!r}, got {status}")
                self.assertIn("error", data)
                self.assertIn("boolean", data["error"].lower())

        mock_search.assert_not_called()
        mock_groq.assert_not_called()

    def test_web_search_success_flow(self):
        """web_search: true searches web, grounds prompt with XML delimiters, persists and returns sources."""
        cookie = self._signup(f"u_wssucc_{int(time.time()*1000)}@test.local")
        conv_id = self._create_conv(cookie)

        sample_sources = [
            {"title": "Latest Breakthroughs", "url": "https://example.org/news", "snippet": "AI agents launched."},
            {"title": "Tech Report", "url": "https://example.org/report", "snippet": "Productivity gains recorded."},
        ]
        mock_search = MagicMock(return_value={
            "success": True,
            "query": "What are the latest breakthroughs?",
            "results": sample_sources,
            "error": None,
            "status_code": 200
        })

        groq_calls = []
        def capture_groq(messages, max_tokens=1000):
            groq_calls.append((messages, max_tokens))
            return True, "According to [1], AI agents have launched.", 200

        with patch("server._web_search.search_web", mock_search), patch("server.query_groq_chat", capture_groq):
            status, data, _ = self._request(
                "POST",
                f"/api/conversations/{conv_id}/messages",
                {"content": "What are the latest breakthroughs?", "web_search": True},
                cookie=cookie
            )

        self.assertEqual(status, 200)
        mock_search.assert_called_once_with("What are the latest breakthroughs?", max_results=5)

        # Check prompt grounding
        self.assertEqual(len(groq_calls), 1)
        groq_msgs, groq_max_tokens = groq_calls[0]
        self.assertEqual(groq_max_tokens, 1200)
        system_msgs = [m for m in groq_msgs if m["role"] == "system"]
        self.assertEqual(len(system_msgs), 1)
        sys_content = system_msgs[0]["content"]
        self.assertIn("<web_search_context>", sys_content)
        self.assertIn("https://example.org/news", sys_content)
        self.assertIn("untrusted external data", sys_content)

        # Check returned response message
        msg = data["message"]
        self.assertEqual(msg["role"], "assistant")
        self.assertIn("[1]", msg["content"])
        self.assertEqual(len(msg["sources"]), 2)
        self.assertEqual(msg["sources"][0]["url"], "https://example.org/news")

        # Check GET /api/conversations/<id> returns the sources
        get_status, get_data, _ = self._request("GET", f"/api/conversations/{conv_id}", cookie=cookie)
        self.assertEqual(get_status, 200)
        asst_msgs = [m for m in get_data["messages"] if m["role"] == "assistant"]
        self.assertEqual(len(asst_msgs), 1)
        self.assertIsInstance(asst_msgs[0]["sources"], list)
        self.assertEqual(len(asst_msgs[0]["sources"]), 2)
        self.assertEqual(asst_msgs[0]["sources"][1]["title"], "Tech Report")

    def test_web_search_failure_explicit_error_and_no_ai_call(self):
        """When web search fails, returns explicit error, does NOT call Groq, and saves NO assistant message."""
        cookie = self._signup(f"u_wsfail_{int(time.time()*1000)}@test.local")
        conv_id = self._create_conv(cookie)

        mock_search = MagicMock(return_value={
            "success": False,
            "query": "Fail query",
            "results": [],
            "error": "Tavily search service temporarily unavailable.",
            "status_code": 503
        })
        mock_groq = MagicMock()

        with patch("server._web_search.search_web", mock_search), patch("server.query_groq_chat", mock_groq):
            status, data, _ = self._request(
                "POST",
                f"/api/conversations/{conv_id}/messages",
                {"content": "Fail query", "web_search": True},
                cookie=cookie
            )

        self.assertEqual(status, 503)
        self.assertIn("error", data)
        self.assertIn("Web search failed", data["error"])
        mock_groq.assert_not_called()

        # Verify no assistant message was saved
        get_status, get_data, _ = self._request("GET", f"/api/conversations/{conv_id}", cookie=cookie)
        self.assertEqual(get_status, 200)
        roles = [m["role"] for m in get_data["messages"]]
        self.assertNotIn("assistant", roles)
        self.assertIn("user", roles)  # user's query is preserved

    def test_web_search_rate_limit_error(self):
        """429 from search provider returns 429 error and never calls Groq."""
        cookie = self._signup(f"u_ratelimit_{int(time.time()*1000)}@test.local")
        conv_id = self._create_conv(cookie)

        mock_search = MagicMock(return_value={
            "success": False,
            "query": "rate limited",
            "results": [],
            "error": "Tavily rate limit exceeded.",
            "status_code": 429
        })
        mock_groq = MagicMock()

        with patch("server._web_search.search_web", mock_search), patch("server.query_groq_chat", mock_groq):
            status, data, _ = self._request(
                "POST",
                f"/api/conversations/{conv_id}/messages",
                {"content": "rate limited", "web_search": True},
                cookie=cookie
            )

        self.assertEqual(status, 429)
        self.assertIn("Web search failed", data.get("error", ""))
        mock_groq.assert_not_called()

    def test_groq_failure_after_successful_search(self):
        """If search succeeds but Groq fails, returns Groq error and saves no assistant message."""
        cookie = self._signup(f"u_groqfail_{int(time.time()*1000)}@test.local")
        conv_id = self._create_conv(cookie)

        mock_search = MagicMock(return_value={
            "success": True,
            "query": "Groq fails",
            "results": [{"title": "T", "url": "https://example.com", "snippet": "S"}],
            "error": None,
            "status_code": 200
        })
        mock_groq = MagicMock(return_value=(False, "AI service error (HTTP 502).", 502))

        with patch("server._web_search.search_web", mock_search), patch("server.query_groq_chat", mock_groq):
            status, data, _ = self._request(
                "POST",
                f"/api/conversations/{conv_id}/messages",
                {"content": "Groq fails", "web_search": True},
                cookie=cookie
            )

        self.assertEqual(status, 502)
        self.assertIn("AI service error", data.get("error", ""))

        # No assistant message persisted
        _, get_data, _ = self._request("GET", f"/api/conversations/{conv_id}", cookie=cookie)
        asst_msgs = [m for m in get_data["messages"] if m["role"] == "assistant"]
        self.assertEqual(len(asst_msgs), 0)

    def test_user_isolation_cannot_access_or_post_to_other_user(self):
        """User B cannot read or post to User A's conversation."""
        cookie_a = self._signup(f"user_a_{int(time.time()*1000)}@test.local")
        cookie_b = self._signup(f"user_b_{int(time.time()*1000)}@test.local")
        conv_id_a = self._create_conv(cookie_a)

        # User B attempts to read User A's conversation
        status, _, _ = self._request("GET", f"/api/conversations/{conv_id_a}", cookie=cookie_b)
        self.assertEqual(status, 404)

        # User B attempts to send message to User A's conversation
        status, _, _ = self._request(
            "POST",
            f"/api/conversations/{conv_id_a}/messages",
            {"content": "Hacking attempt"},
            cookie=cookie_b
        )
        self.assertEqual(status, 404)

    def test_empty_content_rejected_before_search(self):
        """Empty or whitespace-only content is rejected with 400 before search is invoked."""
        cookie = self._signup(f"u_empty_{int(time.time()*1000)}@test.local")
        conv_id = self._create_conv(cookie)

        mock_search = MagicMock()
        mock_groq = MagicMock()

        with patch("server._web_search.search_web", mock_search), patch("server.query_groq_chat", mock_groq):
            status, data, _ = self._request(
                "POST",
                f"/api/conversations/{conv_id}/messages",
                {"content": "   ", "web_search": True},
                cookie=cookie
            )

        self.assertEqual(status, 400)
        self.assertIn("empty", data.get("error", "").lower())
        mock_search.assert_not_called()
        mock_groq.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
