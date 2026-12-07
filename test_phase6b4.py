import http.client
import http.server
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

import db
import file_storage
import server as srv
from server import ClintFlowHandler


def _build_multipart_body(field_name: str, filename: str, content: bytes, content_type: str = "text/plain"):
    boundary = "----ClintFlowTestBoundary6B4"
    lines = [
        f"--{boundary}".encode("utf-8"),
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"'.encode("utf-8"),
        f"Content-Type: {content_type}".encode("utf-8"),
        b"",
        content,
        f"--{boundary}--".encode("utf-8"),
        b"",
    ]
    body = b"\r\n".join(lines)
    return body, f"multipart/form-data; boundary={boundary}"


class TestPhase6B4EndpointIntegration(unittest.TestCase):
    """End-to-end HTTP tests for Phase 6B.4 quota, entitlement, and /api/plans integration."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_6b4.db")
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
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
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
        return data["user"], set_cookie.split(";")[0]

    def _create_conv(self, cookie, title="Test Chat"):
        status, data, _ = self._request("POST", "/api/conversations", {"title": title}, cookie=cookie)
        self.assertEqual(status, 201)
        return data["conversation"]["id"]

    # 1. GET /api/plans
    def test_get_plans_public_and_excludes_private_fields(self):
        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE plans SET is_active = 0 WHERE id = 'business';")

        status, data, _ = self._request("GET", "/api/plans")
        self.assertEqual(status, 200)
        plans = data["plans"]
        self.assertEqual([p["id"] for p in plans], ["free", "pro"])
        for p in plans:
            for key in ("name", "description", "monthly_word_limit", "monthly_web_search_limit",
                        "storage_limit_bytes", "max_file_size_bytes", "entitlements"):
                self.assertIn(key, p)
            for priv in ("provider_customer_id", "provider_subscription_id", "provider", "user_id"):
                self.assertNotIn(priv, p)

    # 2. Chat message word quota success, exhaustion, and no double-counting
    def test_chat_word_quota_success_exhaustion_and_no_double_counting(self):
        user, cookie = self._signup("chatword@example.com")
        conv_id = self._create_conv(cookie)

        # Pre-seed 4995 words used on Free (limit 5000) -> 5 words left
        res = db.reserve_quota(user["id"], "words", 4995, db_path=self.db_path)
        db.finalize_quota_reservation(user["id"], res["reservation_id"], db_path=self.db_path)

        with patch.object(srv, "query_groq_chat", return_value=(True, "Four short test words.", 200)):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "Hi"}, cookie=cookie
            )
            self.assertEqual(status, 200)

        # Now 4999 used (1 remaining). Next call succeeds if <= 1 remaining, then 0 remaining -> 429
        with patch.object(srv, "query_groq_chat", return_value=(True, "One", 200)):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "One more"}, cookie=cookie
            )
            self.assertEqual(status, 200)

        # Exhausted -> 429
        status, err, _ = self._request(
            "POST", f"/api/conversations/{conv_id}/messages",
            {"content": "Blocked"}, cookie=cookie
        )
        self.assertEqual(status, 429)
        self.assertEqual(err["error"], "quota_exceeded")
        self.assertEqual(err["usage_type"], "words")
        self.assertEqual(err["limit"], 5000)
        self.assertEqual(err["remaining"], 0)

        # Verify user_period_usage has exactly 5000 (not double-counted with usage_records)
        start_sql, _, _, _ = db.get_utc_month_boundaries()
        with db.get_db(self.db_path) as conn:
            used = conn.execute(
                "SELECT words_used FROM user_period_usage WHERE user_id = ? AND period_start = ?;",
                (user["id"], start_sql)
            ).fetchone()["words_used"]
        self.assertEqual(used, 5000)

    # 3. Failed generation releases word reservation
    def test_chat_failed_groq_releases_word_reservation(self):
        user, cookie = self._signup("chatfail@example.com")
        conv_id = self._create_conv(cookie)

        with patch.object(srv, "query_groq_chat", return_value=(False, "Groq outage", 502)):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "Hello"}, cookie=cookie
            )
            self.assertEqual(status, 502)

        start_sql, _, _, _ = db.get_utc_month_boundaries()
        with db.get_db(self.db_path) as conn:
            used = conn.execute(
                "SELECT words_used FROM user_period_usage WHERE user_id = ? AND period_start = ?;",
                (user["id"], start_sql)
            ).fetchone()["words_used"]
            res_statuses = [r["status"] for r in conn.execute(
                "SELECT status FROM quota_reservations WHERE user_id = ?;", (user["id"],)
            ).fetchall()]
        self.assertEqual(used, 0)
        self.assertEqual(res_statuses, ["released"])

    # 4. Web search entitlement (403), exhaustion (429), no search reservation when disabled, and partial success
    def test_web_search_entitlement_exhaustion_and_partial_success(self):
        user, cookie = self._signup("search6b4@example.com")
        conv_id = self._create_conv(cookie)

        # Normal message without web_search must NOT consume web_search quota
        with patch.object(srv, "query_groq_chat", return_value=(True, "Normal reply.", 200)):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "No search", "web_search": False}, cookie=cookie
            )
            self.assertEqual(status, 200)

        _, usage, _ = self._request("GET", "/api/usage", cookie=cookie)
        self.assertEqual(usage["web_searches_used"], 0)

        # Partial success: Tavily succeeds, Groq fails -> web_search finalized (1), words released (0)
        with patch.object(srv._web_search, "search_web", return_value={
            "success": True, "results": [{"title": "T", "url": "https://example.com", "snippet": "S"}]
        }), patch.object(srv, "query_groq_chat", return_value=(False, "Groq failed", 502)):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "Search then fail", "web_search": True}, cookie=cookie
            )
            self.assertEqual(status, 502)

        start_sql, _, _, _ = db.get_utc_month_boundaries()
        with db.get_db(self.db_path) as conn:
            row = conn.execute(
                "SELECT words_used, web_searches_used FROM user_period_usage WHERE user_id = ? AND period_start = ?;",
                (user["id"], start_sql)
            ).fetchone()
        self.assertEqual(row["web_searches_used"], 1)
        self.assertEqual(row["words_used"], 2)  # Only from the earlier "Normal reply."

        # Exhaust remaining 19 web searches -> 429 and word reservation released
        s_res = db.reserve_quota(user["id"], "web_search", 19, db_path=self.db_path)
        db.finalize_quota_reservation(user["id"], s_res["reservation_id"], db_path=self.db_path)

        status, err, _ = self._request(
            "POST", f"/api/conversations/{conv_id}/messages",
            {"content": "Over search limit", "web_search": True}, cookie=cookie
        )
        self.assertEqual(status, 429)
        self.assertEqual(err["usage_type"], "web_search")

        # Feature disabled on plan -> 403
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "UPDATE plans SET entitlements_json = ? WHERE id = 'free';",
                (json.dumps({"web_search": False, "doc_upload": True}),)
            )
        status, err403, _ = self._request(
            "POST", f"/api/conversations/{conv_id}/messages",
            {"content": "Disabled feature", "web_search": True}, cookie=cookie
        )
        self.assertEqual(status, 403)
        self.assertEqual(err403["error"], "feature_not_entitled")

    # 5. Assistant persistence failure releases word reservation safely
    def test_chat_persistence_failure_releases_reservation(self):
        user, cookie = self._signup("persistfail@example.com")
        conv_id = self._create_conv(cookie)

        orig_add = db.add_message
        call_count = {"n": 0}

        def fail_on_assistant(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("simulated DB write failure")
            return orig_add(*args, **kwargs)

        with patch.object(srv, "query_groq_chat", return_value=(True, "Ten words here.", 200)), \
             patch.object(db, "add_message", side_effect=fail_on_assistant):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "Trigger persistence error"}, cookie=cookie
            )
            self.assertEqual(status, 500)

        start_sql, _, _, _ = db.get_utc_month_boundaries()
        with db.get_db(self.db_path) as conn:
            used = conn.execute(
                "SELECT words_used FROM user_period_usage WHERE user_id = ? AND period_start = ?;",
                (user["id"], start_sql)
            ).fetchone()["words_used"]
        self.assertEqual(used, 0)

    # 6. /api/generate guest compatibility + authenticated quota enforcement
    def test_generate_guest_preserved_and_authenticated_enforced(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}), \
             patch.object(srv, "query_groq_chat", return_value=(True, "Guest generated blog words.", 200)):
            status, data, _ = self._request("POST", "/api/generate", {"prompt": "AI SaaS"})
            self.assertEqual(status, 200)
            self.assertEqual(data["content"], "Guest generated blog words.")

        # Authenticated user with exhausted quota gets 429
        user, cookie = self._signup("genuser@example.com")
        res = db.reserve_quota(user["id"], "words", 5000, db_path=self.db_path)
        db.finalize_quota_reservation(user["id"], res["reservation_id"], db_path=self.db_path)

        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}):
            status, err, _ = self._request("POST", "/api/generate", {"prompt": "Blocked"}, cookie=cookie)
            self.assertEqual(status, 429)
            self.assertEqual(err["usage_type"], "words")

        # Pro user can generate up to Pro limit
        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE subscriptions SET plan_id = 'pro' WHERE user_id = ?;", (user["id"],))
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}), \
             patch.object(srv, "query_groq_chat", return_value=(True, "Pro words ok.", 200)):
            status, data, _ = self._request("POST", "/api/generate", {"prompt": "Pro doc"}, cookie=cookie)
            self.assertEqual(status, 200)

    # 7. File upload entitlement (403), plan file-size limit (413), storage limit (429), and concurrency
    def test_file_upload_entitlement_size_storage_and_concurrency(self):
        user, cookie = self._signup("files6b4@example.com")
        conv_id = self._create_conv(cookie)

        # Narrow Free plan limits for fast testing: max_file_size = 100 bytes, storage_limit = 150 bytes
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "UPDATE plans SET max_file_size_bytes = 100, storage_limit_bytes = 150 WHERE id = 'free';"
            )

        # 1. File > 100 bytes -> 413
        body_big, ct_big = _build_multipart_body("file", "big.txt", b"x" * 101)
        status, err413, _ = self._request(
            "POST", f"/api/conversations/{conv_id}/files",
            body=body_big, cookie=cookie, headers={"Content-Type": ct_big}
        )
        self.assertEqual(status, 413)
        self.assertEqual(err413["error"], "file_size_exceeded")

        # 2. Concurrent uploads of 90 bytes each (limit 150 bytes -> only 1 can succeed, other gets 429)
        results = []
        barrier = threading.Barrier(2)
        lock = threading.Lock()

        def upload_worker(idx):
            b, ct = _build_multipart_body("file", f"f{idx}.txt", b"a" * 90)
            barrier.wait()
            st, payload, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/files",
                body=b, cookie=cookie, headers={"Content-Type": ct}
            )
            with lock:
                results.append((st, payload))

        t1 = threading.Thread(target=upload_worker, args=(1,))
        t2 = threading.Thread(target=upload_worker, args=(2,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        statuses = sorted([r[0] for r in results])
        self.assertEqual(statuses, [201, 429])
        self.assertEqual(db.get_user_storage_bytes(user["id"], db_path=self.db_path), 90)

        # 3. doc_upload disabled -> 403
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "UPDATE plans SET entitlements_json = ? WHERE id = 'free';",
                (json.dumps({"web_search": True, "doc_upload": False}),)
            )
        b_ok, ct_ok = _build_multipart_body("file", "small.txt", b"hi")
        status, err403, _ = self._request(
            "POST", f"/api/conversations/{conv_id}/files",
            body=b_ok, cookie=cookie, headers={"Content-Type": ct_ok}
        )
        self.assertEqual(status, 403)
        self.assertEqual(err403["error"], "feature_not_entitled")

    # 8. Generated output exceeding initial reservation (within limit vs over limit)
    def test_generated_output_exceeding_initial_reservation(self):
        user, cookie = self._signup("overres@example.com")
        conv_id = self._create_conv(cookie)

        # Consume 4990 words -> 10 remaining (initial reservation will be min(300, 10) = 10)
        seed = db.reserve_quota(user["id"], "words", 4990, db_path=self.db_path)
        db.finalize_quota_reservation(user["id"], seed["reservation_id"], db_path=self.db_path)

        # Groq generates 25 words (> 10 reserved AND > 5000 limit) -> rejected 429, reservation released
        big_reply = " ".join(["word"] * 25)
        with patch.object(srv, "query_groq_chat", return_value=(True, big_reply, 200)):
            status, err, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "Too long"}, cookie=cookie
            )
            self.assertEqual(status, 429)
            self.assertEqual(err["error"], "quota_exceeded")

        # Usage must still be 4990 (never > 5000) and reservation released
        summary = db.get_user_quota_summary(user["id"], db_path=self.db_path)
        self.assertEqual(summary["words_used"], 4990)
        self.assertEqual(summary["words_remaining"], 10)

        # Exact-limit finalization: 10 words -> succeeds and hits exact 5000
        exact_reply = " ".join(["ok"] * 10)
        with patch.object(srv, "query_groq_chat", return_value=(True, exact_reply, 200)):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/messages",
                {"content": "Exact fit"}, cookie=cookie
            )
            self.assertEqual(status, 200)

        summary_after = db.get_user_quota_summary(user["id"], db_path=self.db_path)
        self.assertEqual(summary_after["words_used"], 5000)
        self.assertEqual(summary_after["words_remaining"], 0)

    # 9. Concurrent finalization competing for remaining quota
    def test_concurrent_finalization_competing_for_remaining_quota(self):
        user, _ = self._signup("concfin@example.com")
        # 4600 used -> 400 remaining
        seed = db.reserve_quota(user["id"], "words", 4600, db_path=self.db_path)
        db.finalize_quota_reservation(user["id"], seed["reservation_id"], db_path=self.db_path)

        # Two concurrent requests each reserve 150 (total reserved = 4900, 100 buffer left)
        r1 = db.reserve_quota(user["id"], "words", 150, db_path=self.db_path)
        r2 = db.reserve_quota(user["id"], "words", 150, db_path=self.db_path)
        self.assertTrue(r1["success"] and r2["success"])

        # Both try to finalize for 250 words (+100 delta each -> only 1 can fit in 5000 limit!)
        results = []
        barrier = threading.Barrier(2)
        lock = threading.Lock()

        def fin_worker(rid):
            barrier.wait()
            res = db.finalize_quota_reservation(user["id"], rid, actual_amount=250, usage_type="words", db_path=self.db_path)
            with lock:
                results.append(res)

        t1 = threading.Thread(target=fin_worker, args=(r1["reservation_id"],))
        t2 = threading.Thread(target=fin_worker, args=(r2["reservation_id"],))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        successes = [r for r in results if r["success"]]
        failures = [r for r in results if not r["success"]]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["reason"], "quota_exceeded")
        self.assertEqual(failures[0]["status"], "reserved")

        # Total words_used must never exceed 5000 (4600 + 250 + 150 = 5000)
        summary = db.get_user_quota_summary(user["id"], db_path=self.db_path)
        self.assertEqual(summary["words_used"], 5000)

    # 10. Finalization after month rollover
    def test_finalization_after_month_rollover(self):
        from datetime import datetime, timezone
        user, _ = self._signup("rollover@example.com")
        nov = datetime(2026, 11, 30, 23, 59, 50, tzinfo=timezone.utc)
        dec = datetime(2026, 12, 1, 0, 0, 10, tzinfo=timezone.utc)

        r_nov = db.reserve_quota(user["id"], "words", 500, reference_time=nov, db_path=self.db_path)
        self.assertTrue(r_nov["success"])

        # Finalize after rollover -> updates November period, leaves December untouched at 0
        fin = db.finalize_quota_reservation(user["id"], r_nov["reservation_id"], actual_amount=320, usage_type="words", db_path=self.db_path)
        self.assertTrue(fin["success"])

        nov_summary = db.get_user_quota_summary(user["id"], reference_time=nov, db_path=self.db_path)
        dec_summary = db.get_user_quota_summary(user["id"], reference_time=dec, db_path=self.db_path)
        self.assertEqual(nov_summary["words_used"], 320)
        self.assertEqual(dec_summary["words_used"], 0)

    # 11. Failed file persistence cleans up disk file and storage reservation; success does not double-count
    def test_storage_failure_cleanup_and_no_double_counting(self):
        user, cookie = self._signup("storeclean@example.com")
        conv_id = self._create_conv(cookie)

        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE plans SET max_file_size_bytes = 200, storage_limit_bytes = 120 WHERE id = 'free';")

        # Simulate DB failure in create_conversation_file
        b1, ct1 = _build_multipart_body("file", "fail.txt", b"x" * 100)
        with patch.object(db, "create_conversation_file", side_effect=RuntimeError("DB insert failed")):
            status, _, _ = self._request(
                "POST", f"/api/conversations/{conv_id}/files",
                body=b1, cookie=cookie, headers={"Content-Type": ct1}
            )
            self.assertEqual(status, 500)

        # No orphaned files on disk, no active 'reserved' storage_reservations
        self.assertEqual(os.listdir(self.upload_dir), [])
        with db.get_db(self.db_path) as conn:
            active_res = conn.execute(
                "SELECT COUNT(*) FROM storage_reservations WHERE user_id = ? AND status = 'reserved';",
                (user["id"],),
            ).fetchone()[0]
        self.assertEqual(active_res, 0)

        # Subsequent 100-byte upload succeeds (confirming reservation was released)
        b2, ct2 = _build_multipart_body("file", "ok.txt", b"y" * 100)
        status, _, _ = self._request(
            "POST", f"/api/conversations/{conv_id}/files",
            body=b2, cookie=cookie, headers={"Content-Type": ct2}
        )
        self.assertEqual(status, 201)

        # Remaining storage must be 20 bytes (not double-counted as 200)
        check_20 = db.reserve_storage_bytes(user["id"], 20, db_path=self.db_path)
        self.assertTrue(check_20["success"])
        self.assertEqual(check_20["used"], 120)
        db.release_storage_reservation(user["id"], check_20["reservation_id"], db_path=self.db_path)


if __name__ == "__main__":
    unittest.main()
