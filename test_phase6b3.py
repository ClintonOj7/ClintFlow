import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import db


class TestPhase6B3AtomicQuotaReservations(unittest.TestCase):
    """Tests for Phase 6B.3 atomic quota reservations, concurrency, and lifecycle."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_6b3.db")
        db.init_db(self.db_path)
        self.free_user = db.create_user("free6b3@example.com", db.hash_password("Password123!"), db_path=self.db_path)
        self.pro_user = db.create_user("pro6b3@example.com", db.hash_password("Password123!"), db_path=self.db_path)
        self.biz_user = db.create_user("biz6b3@example.com", db.hash_password("Password123!"), db_path=self.db_path)

        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE subscriptions SET plan_id = 'pro' WHERE user_id = ?;", (self.pro_user,))
            conn.execute("UPDATE subscriptions SET plan_id = 'business' WHERE user_id = ?;", (self.biz_user,))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_successful_word_and_web_search_reservations(self):
        w = db.reserve_quota(self.free_user, "words", 1000, db_path=self.db_path)
        self.assertTrue(w["success"])
        self.assertIsNotNone(w["reservation_id"])
        self.assertEqual(w["usage_type"], "words")
        self.assertEqual(w["amount"], 1000)
        self.assertEqual(w["remaining"], 4000)
        self.assertEqual(w["limit"], 5000)
        self.assertEqual(w["status"], "reserved")

        s = db.reserve_quota(self.free_user, "web_search", 1, db_path=self.db_path)
        self.assertTrue(s["success"])
        self.assertEqual(s["usage_type"], "web_search")
        self.assertEqual(s["remaining"], 19)
        self.assertEqual(s["limit"], 20)

        inspected = db.get_quota_reservation(self.free_user, w["reservation_id"], db_path=self.db_path)
        self.assertIsNotNone(inspected)
        self.assertEqual(inspected["status"], "reserved")
        self.assertEqual(inspected["reserved_amount"], 1000)

    def test_exact_limit_and_exceeding_remaining_quota(self):
        r1 = db.reserve_quota(self.free_user, "words", 5000, db_path=self.db_path)
        self.assertTrue(r1["success"])
        self.assertEqual(r1["remaining"], 0)

        r2 = db.reserve_quota(self.free_user, "words", 1, db_path=self.db_path)
        self.assertFalse(r2["success"])
        self.assertEqual(r2["reason"], "quota_exceeded")
        self.assertEqual(r2["remaining"], 0)
        self.assertIsNone(r2["reservation_id"])

        # Web search exact limit (20)
        s1 = db.reserve_quota(self.free_user, "web_search", 20, db_path=self.db_path)
        self.assertTrue(s1["success"])
        s2 = db.reserve_quota(self.free_user, "web_search", 1, db_path=self.db_path)
        self.assertFalse(s2["success"])
        self.assertEqual(s2["reason"], "quota_exceeded")

    def test_invalid_amounts_and_usage_types(self):
        for bad_amt in (0, -1, -100, True, False, "10", 1.5, None):
            res = db.reserve_quota(self.free_user, "words", bad_amt, db_path=self.db_path)
            self.assertFalse(res["success"])
            self.assertEqual(res["reason"], "invalid_amount")

        bad_type = db.reserve_quota(self.free_user, "storage", 10, db_path=self.db_path)
        self.assertFalse(bad_type["success"])
        self.assertEqual(bad_type["reason"], "invalid_usage_type")

    def test_guests_and_invalid_users_rejected(self):
        for bad_uid in (None, True, False, 0, -1, "1", 999999):
            res = db.reserve_quota(bad_uid, "words", 10, db_path=self.db_path)
            self.assertFalse(res["success"])
            self.assertIsNone(res["reservation_id"])

    def test_pro_and_business_plan_limits(self):
        pro_over = db.reserve_quota(self.pro_user, "words", 50001, db_path=self.db_path)
        self.assertFalse(pro_over["success"])
        self.assertEqual(pro_over["limit"], 50000)

        pro_ok = db.reserve_quota(self.pro_user, "words", 50000, db_path=self.db_path)
        self.assertTrue(pro_ok["success"])

        biz_over = db.reserve_quota(self.biz_user, "words", 250001, db_path=self.db_path)
        self.assertFalse(biz_over["success"])
        self.assertEqual(biz_over["limit"], 250000)

        biz_ok = db.reserve_quota(self.biz_user, "words", 250000, db_path=self.db_path)
        self.assertTrue(biz_ok["success"])

    def test_concurrent_reservations_competing_for_final_quota(self):
        # Free limit is 5000; pre-consume 4500 so only 500 words remain
        seed = db.reserve_quota(self.free_user, "words", 4500, db_path=self.db_path)
        self.assertTrue(seed["success"])

        # Launch 6 simultaneous threads each requesting 300 words (only 1 can succeed)
        results = []
        barrier = threading.Barrier(6)
        lock = threading.Lock()

        def worker():
            barrier.wait()
            res = db.reserve_quota(self.free_user, "words", 300, db_path=self.db_path)
            with lock:
                results.append(res)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        successes = [r for r in results if r["success"]]
        failures = [r for r in results if not r["success"]]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 5)
        self.assertTrue(all(r["reason"] == "quota_exceeded" for r in failures))

        # Verify total words_used never exceeded 5000
        start_sql, _, _, _ = db.get_utc_month_boundaries()
        with db.get_db(self.db_path) as conn:
            used = conn.execute(
                "SELECT words_used FROM user_period_usage WHERE user_id = ? AND period_start = ?;",
                (self.free_user, start_sql),
            ).fetchone()["words_used"]
        self.assertEqual(used, 4800)

    def test_finalization_and_repeated_finalization_idempotent(self):
        res = db.reserve_quota(self.free_user, "words", 1000, db_path=self.db_path)
        rid = res["reservation_id"]

        # Finalize with smaller actual_amount (refunds 600 words)
        f1 = db.finalize_quota_reservation(self.free_user, rid, actual_amount=400, usage_type="words", db_path=self.db_path)
        self.assertTrue(f1["success"])
        self.assertEqual(f1["status"], "finalized")
        self.assertEqual(f1["amount"], 400)
        self.assertEqual(f1["reason"], "ok")

        # Repeated finalization is idempotent and does not double-count or alter usage
        f2 = db.finalize_quota_reservation(self.free_user, rid, actual_amount=400, usage_type="words", db_path=self.db_path)
        self.assertTrue(f2["success"])
        self.assertEqual(f2["status"], "finalized")
        self.assertEqual(f2["reason"], "already_finalized")

        start_sql, _, _, _ = db.get_utc_month_boundaries()
        with db.get_db(self.db_path) as conn:
            used = conn.execute(
                "SELECT words_used FROM user_period_usage WHERE user_id = ? AND period_start = ?;",
                (self.free_user, start_sql),
            ).fetchone()["words_used"]
        self.assertEqual(used, 400)

        # Cannot release an already finalized reservation
        rel_after = db.release_quota_reservation(self.free_user, rid, db_path=self.db_path)
        self.assertFalse(rel_after["success"])
        self.assertEqual(rel_after["reason"], "already_finalized")

    def test_release_and_repeated_release_idempotent(self):
        res = db.reserve_quota(self.free_user, "words", 2000, db_path=self.db_path)
        rid = res["reservation_id"]

        r1 = db.release_quota_reservation(self.free_user, rid, usage_type="words", db_path=self.db_path)
        self.assertTrue(r1["success"])
        self.assertEqual(r1["status"], "released")
        self.assertEqual(r1["reason"], "ok")

        # Repeated release is idempotent
        r2 = db.release_quota_reservation(self.free_user, rid, usage_type="words", db_path=self.db_path)
        self.assertTrue(r2["success"])
        self.assertEqual(r2["status"], "released")
        self.assertEqual(r2["reason"], "already_released")

        # Full 5000 allowance is available again
        r_new = db.reserve_quota(self.free_user, "words", 5000, db_path=self.db_path)
        self.assertTrue(r_new["success"])

        # Cannot finalize a released reservation
        fin_after = db.finalize_quota_reservation(self.free_user, rid, db_path=self.db_path)
        self.assertFalse(fin_after["success"])
        self.assertEqual(fin_after["reason"], "already_released")

    def test_user_isolation_ownership_and_usage_type_validation(self):
        res = db.reserve_quota(self.free_user, "words", 500, db_path=self.db_path)
        rid = res["reservation_id"]

        # Another user cannot inspect, finalize, or release
        self.assertIsNone(db.get_quota_reservation(self.pro_user, rid, db_path=self.db_path))
        self.assertEqual(
            db.finalize_quota_reservation(self.pro_user, rid, db_path=self.db_path)["reason"],
            "unauthorized_reservation",
        )
        self.assertEqual(
            db.release_quota_reservation(self.pro_user, rid, db_path=self.db_path)["reason"],
            "unauthorized_reservation",
        )

        # Wrong usage_type cannot finalize or release
        self.assertEqual(
            db.finalize_quota_reservation(self.free_user, rid, usage_type="web_search", db_path=self.db_path)["reason"],
            "usage_type_mismatch",
        )
        self.assertEqual(
            db.release_quota_reservation(self.free_user, rid, usage_type="web_search", db_path=self.db_path)["reason"],
            "usage_type_mismatch",
        )

    def test_utc_month_boundaries_and_period_rollover(self):
        nov = datetime(2026, 11, 30, 23, 59, 0, tzinfo=timezone.utc)
        dec = datetime(2026, 12, 1, 0, 0, 1, tzinfo=timezone.utc)

        r_nov = db.reserve_quota(self.free_user, "words", 5000, reference_time=nov, db_path=self.db_path)
        self.assertTrue(r_nov["success"])

        # December has a fresh 5000-word allowance
        r_dec = db.reserve_quota(self.free_user, "words", 5000, reference_time=dec, db_path=self.db_path)
        self.assertTrue(r_dec["success"])

    def test_no_double_counting_between_historical_usage_and_reservations(self):
        # Simulate historical Phase 6A usage already in usage_records for the current month
        db.create_usage_record("chat_message", 3000, user_id=self.free_user, db_path=self.db_path)
        db.create_usage_record("web_search", 15, user_id=self.free_user, db_path=self.db_path)

        # Only 2000 words and 5 web searches remain
        w_over = db.reserve_quota(self.free_user, "words", 2001, db_path=self.db_path)
        self.assertFalse(w_over["success"])
        self.assertEqual(w_over["remaining"], 2000)

        w_ok = db.reserve_quota(self.free_user, "words", 1500, db_path=self.db_path)
        self.assertTrue(w_ok["success"])
        self.assertEqual(w_ok["remaining"], 500)
        db.finalize_quota_reservation(self.free_user, w_ok["reservation_id"], db_path=self.db_path)

        # Subsequent reservation sees 500 remaining (3000 historical + 1500 finalized = 4500, NOT 6000)
        w_last = db.reserve_quota(self.free_user, "words", 500, db_path=self.db_path)
        self.assertTrue(w_last["success"])
        self.assertEqual(w_last["remaining"], 0)

        s_ok = db.reserve_quota(self.free_user, "web_search", 5, db_path=self.db_path)
        self.assertTrue(s_ok["success"])
        self.assertEqual(s_ok["remaining"], 0)

    def test_database_failure_handling(self):
        with patch.object(db, "get_immediate_db", side_effect=sqlite3.OperationalError("disk I/O error")):
            r1 = db.reserve_quota(self.free_user, "words", 100, db_path=self.db_path)
            r2 = db.finalize_quota_reservation(self.free_user, "abc", db_path=self.db_path)
            r3 = db.release_quota_reservation(self.free_user, "abc", db_path=self.db_path)

        for r in (r1, r2, r3):
            self.assertFalse(r["success"])
            self.assertEqual(r["reason"], "database_error")


if __name__ == "__main__":
    unittest.main()
