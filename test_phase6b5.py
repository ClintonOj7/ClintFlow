import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import db


class TestPhase6B5StaleReservationRecovery(unittest.TestCase):
    """Tests for Phase 6B.5 stale reservation cleanup, idempotency, and isolation."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_6b5.db")
        db.init_db(self.db_path)
        self.alice = db.create_user("alice6b5@example.com", db.hash_password("Password123!"), db_path=self.db_path)
        self.bob = db.create_user("bob6b5@example.com", db.hash_password("Password123!"), db_path=self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_stale_word_search_and_storage_reservations_released(self):
        now = datetime.now(timezone.utc)
        old_ts = (now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        fresh_ts = (now - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")

        # Stale reservations (30 min old)
        w_stale = db.reserve_quota(self.alice, "words", 1000, db_path=self.db_path)
        s_stale = db.reserve_quota(self.alice, "web_search", 3, db_path=self.db_path)
        st_stale = db.reserve_storage_bytes(self.alice, 1024, db_path=self.db_path)

        # Active (recent, 2 min old) reservations
        w_active = db.reserve_quota(self.alice, "words", 200, db_path=self.db_path)
        st_active = db.reserve_storage_bytes(self.alice, 512, db_path=self.db_path)

        # Finalized and already-released reservations (even if old, must stay preserved)
        w_fin = db.reserve_quota(self.alice, "words", 400, db_path=self.db_path)
        db.finalize_quota_reservation(self.alice, w_fin["reservation_id"], db_path=self.db_path)
        w_rel = db.reserve_quota(self.alice, "words", 100, db_path=self.db_path)
        db.release_quota_reservation(self.alice, w_rel["reservation_id"], db_path=self.db_path)

        with db.get_db(self.db_path) as conn:
            for rid in (w_stale["reservation_id"], s_stale["reservation_id"], w_fin["reservation_id"], w_rel["reservation_id"]):
                conn.execute("UPDATE quota_reservations SET created_at = ? WHERE id = ?;", (old_ts, rid))
            conn.execute("UPDATE quota_reservations SET created_at = ? WHERE id = ?;", (fresh_ts, w_active["reservation_id"]))
            conn.execute("UPDATE storage_reservations SET created_at = ? WHERE id = ?;", (old_ts, st_stale["reservation_id"]))
            conn.execute("UPDATE storage_reservations SET created_at = ? WHERE id = ?;", (fresh_ts, st_active["reservation_id"]))

        # Cleanup with 15-minute (900s) expiration
        res = db.cleanup_stale_reservations(max_age_seconds=900, reference_time=now, db_path=self.db_path)
        self.assertTrue(res["success"])
        self.assertEqual(res["released_word_reservations"], 1)
        self.assertEqual(res["released_web_search_reservations"], 1)
        self.assertEqual(res["released_storage_reservations"], 1)

        # Verify active, finalized, and already-released states are preserved
        self.assertEqual(db.get_quota_reservation(self.alice, w_stale["reservation_id"], db_path=self.db_path)["status"], "released")
        self.assertEqual(db.get_quota_reservation(self.alice, s_stale["reservation_id"], db_path=self.db_path)["status"], "released")
        self.assertEqual(db.get_quota_reservation(self.alice, w_active["reservation_id"], db_path=self.db_path)["status"], "reserved")
        self.assertEqual(db.get_quota_reservation(self.alice, w_fin["reservation_id"], db_path=self.db_path)["status"], "finalized")
        self.assertEqual(db.get_quota_reservation(self.alice, w_rel["reservation_id"], db_path=self.db_path)["status"], "released")

        # Only active (200) + finalized (400) = 600 words remain used; 0 searches remain used
        summary = db.get_user_quota_summary(self.alice, db_path=self.db_path)
        self.assertEqual(summary["words_used"], 600)
        self.assertEqual(summary["web_searches_used"], 0)

        # Storage: only st_active (512 bytes) remains reserved
        st_check = db.reserve_storage_bytes(self.alice, 100, db_path=self.db_path)
        self.assertTrue(st_check["success"])
        self.assertEqual(st_check["used"], 612)
        db.release_storage_reservation(self.alice, st_check["reservation_id"], db_path=self.db_path)

        # Repeated cleanup is idempotent and does not double-subtract
        res2 = db.cleanup_stale_reservations(max_age_seconds=900, reference_time=now, db_path=self.db_path)
        self.assertTrue(res2["success"])
        self.assertEqual(res2["released_word_reservations"], 0)
        self.assertEqual(res2["released_web_search_reservations"], 0)
        self.assertEqual(res2["released_storage_reservations"], 0)
        self.assertEqual(db.get_user_quota_summary(self.alice, db_path=self.db_path)["words_used"], 600)

    def test_user_scoped_cleanup_isolation(self):
        now = datetime.now(timezone.utc)
        old_ts = (now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")

        alice_res = db.reserve_quota(self.alice, "words", 500, db_path=self.db_path)
        bob_res = db.reserve_quota(self.bob, "words", 700, db_path=self.db_path)

        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE quota_reservations SET created_at = ?;", (old_ts,))

        # Clean up Alice only -> Bob's reservation must remain untouched
        res = db.cleanup_stale_reservations(max_age_seconds=900, user_id=self.alice, reference_time=now, db_path=self.db_path)
        self.assertTrue(res["success"])
        self.assertEqual(res["released_word_reservations"], 1)
        self.assertEqual(db.get_quota_reservation(self.alice, alice_res["reservation_id"], db_path=self.db_path)["status"], "released")
        self.assertEqual(db.get_quota_reservation(self.bob, bob_res["reservation_id"], db_path=self.db_path)["status"], "reserved")

    def test_cleanup_validation_and_db_error_handling(self):
        self.assertEqual(db.cleanup_stale_reservations(max_age_seconds=0, db_path=self.db_path)["reason"], "invalid_max_age")
        self.assertEqual(db.cleanup_stale_reservations(max_age_seconds=True, db_path=self.db_path)["reason"], "invalid_max_age")
        self.assertEqual(db.cleanup_stale_reservations(user_id=-1, db_path=self.db_path)["reason"], "invalid_user_id")

        with patch.object(db, "get_immediate_db", side_effect=sqlite3.OperationalError("db locked")):
            err = db.cleanup_stale_reservations(db_path=self.db_path)
        self.assertFalse(err["success"])
        self.assertEqual(err["reason"], "database_error")


if __name__ == "__main__":
    unittest.main()
