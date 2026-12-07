import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

import db


class TestPhase6B2EntitlementHelpers(unittest.TestCase):
    """Tests for Phase 6B.2 reusable entitlement, quota, and storage helpers."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_6b2.db")
        db.init_db(self.db_path)
        self.free_user = db.create_user("free@example.com", db.hash_password("Password123!"), db_path=self.db_path)
        self.pro_user = db.create_user("pro@example.com", db.hash_password("Password123!"), db_path=self.db_path)
        self.biz_user = db.create_user("biz@example.com", db.hash_password("Password123!"), db_path=self.db_path)

        # Assign Pro and Business subscriptions to pro_user and biz_user
        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE subscriptions SET plan_id = 'pro' WHERE user_id = ?;", (self.pro_user,))
            conn.execute("UPDATE subscriptions SET plan_id = 'business' WHERE user_id = ?;", (self.biz_user,))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_free_pro_business_plan_resolution(self):
        free_p = db.resolve_user_plan(self.free_user, db_path=self.db_path)
        pro_p = db.resolve_user_plan(self.pro_user, db_path=self.db_path)
        biz_p = db.resolve_user_plan(self.biz_user, db_path=self.db_path)

        self.assertTrue(free_p["valid"])
        self.assertEqual(free_p["plan_id"], "free")
        self.assertEqual(free_p["monthly_word_limit"], 5000)

        self.assertTrue(pro_p["valid"])
        self.assertEqual(pro_p["plan_id"], "pro")
        self.assertEqual(pro_p["monthly_word_limit"], 50000)

        self.assertTrue(biz_p["valid"])
        self.assertEqual(biz_p["plan_id"], "business")
        self.assertEqual(biz_p["monthly_word_limit"], 250000)

        # Trialing status is allowed under conservative policy
        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE subscriptions SET status = 'trialing' WHERE user_id = ?;", (self.pro_user,))
        trial_p = db.resolve_user_plan(self.pro_user, db_path=self.db_path)
        self.assertTrue(trial_p["valid"])
        self.assertEqual(trial_p["subscription_status"], "trialing")

        # past_due, canceled, expired fail closed
        for bad_status in ("past_due", "canceled", "expired"):
            with db.get_db(self.db_path) as conn:
                conn.execute("UPDATE subscriptions SET status = ? WHERE user_id = ?;", (bad_status, self.pro_user))
            res = db.resolve_user_plan(self.pro_user, db_path=self.db_path)
            self.assertFalse(res["valid"])
            self.assertEqual(res["reason"], "inactive_subscription")
            self.assertEqual(res["entitlements"], {})

    def test_missing_subscription_and_invalid_user_handling(self):
        # Guest / invalid user IDs
        for bad_uid in (None, True, False, 0, -5, "1", 999999):
            res = db.resolve_user_plan(bad_uid, db_path=self.db_path)
            self.assertFalse(res["valid"])
            self.assertEqual(res["entitlements"], {})
            feat = db.check_feature_entitlement(bad_uid, "web_search", db_path=self.db_path)
            self.assertFalse(feat["allowed"])

        # Registered user whose subscription row is missing
        with db.get_db(self.db_path) as conn:
            conn.execute("DELETE FROM subscriptions WHERE user_id = ?;", (self.free_user,))
        res = db.resolve_user_plan(self.free_user, db_path=self.db_path)
        self.assertFalse(res["valid"])
        self.assertEqual(res["reason"], "no_subscription")

    def test_disabled_or_missing_plan_handling(self):
        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE plans SET is_active = 0 WHERE id = 'pro';")
        res = db.resolve_user_plan(self.pro_user, db_path=self.db_path)
        self.assertFalse(res["valid"])
        self.assertEqual(res["reason"], "plan_disabled")
        self.assertEqual(res["entitlements"], {})

        # Missing plan (simulate with FK temporarily disabled)
        with db.get_db(self.db_path) as conn:
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.execute("UPDATE subscriptions SET plan_id = 'ghost_plan' WHERE user_id = ?;", (self.biz_user,))
            conn.execute("PRAGMA foreign_keys = ON;")
        res_missing = db.resolve_user_plan(self.biz_user, db_path=self.db_path)
        self.assertFalse(res_missing["valid"])
        self.assertEqual(res_missing["reason"], "plan_not_found")

    def test_all_seeded_entitlement_flags(self):
        # Free
        self.assertTrue(db.check_feature_entitlement(self.free_user, "web_search", db_path=self.db_path)["allowed"])
        self.assertTrue(db.check_feature_entitlement(self.free_user, "doc_upload", db_path=self.db_path)["allowed"])
        self.assertTrue(db.check_feature_entitlement(self.free_user, "export_markdown", db_path=self.db_path)["allowed"])
        self.assertFalse(db.check_feature_entitlement(self.free_user, "seo_boost", db_path=self.db_path)["allowed"])
        self.assertFalse(db.check_feature_entitlement(self.free_user, "export_json", db_path=self.db_path)["allowed"])
        self.assertFalse(db.check_feature_entitlement(self.free_user, "priority_support", db_path=self.db_path)["allowed"])

        # Pro & Business
        for uid in (self.pro_user, self.biz_user):
            for feat in ("web_search", "doc_upload", "seo_boost", "export_markdown", "export_json", "priority_support"):
                res = db.check_feature_entitlement(uid, feat, db_path=self.db_path)
                self.assertTrue(res["allowed"], f"Expected {feat} allowed for user {uid}")
                self.assertEqual(res["reason"], "ok")

    def test_unknown_features_and_malformed_entitlement_json(self):
        # Unknown/empty features fail closed
        for bad_feat in ("unknown_flag", "", None, 123):
            res = db.check_feature_entitlement(self.pro_user, bad_feat, db_path=self.db_path)
            self.assertFalse(res["allowed"])

        # Malformed JSON, non-dict JSON, non-boolean values fail closed
        for bad_json in ("{not-json", "[]", json.dumps({"web_search": "true", "seo_boost": 1})):
            with db.get_db(self.db_path) as conn:
                conn.execute("UPDATE plans SET entitlements_json = ? WHERE id = 'pro';", (bad_json,))
            self.assertFalse(db.check_feature_entitlement(self.pro_user, "web_search", db_path=self.db_path)["allowed"])
            self.assertFalse(db.check_feature_entitlement(self.pro_user, "seo_boost", db_path=self.db_path)["allowed"])

    def test_monthly_word_and_web_search_usage_and_remaining(self):
        db.create_usage_record("chat_message", 1200, user_id=self.free_user, db_path=self.db_path)
        db.create_usage_record("generate_blog", 800, user_id=self.free_user, db_path=self.db_path)
        db.create_usage_record("web_search", 1, user_id=self.free_user, db_path=self.db_path)
        db.create_usage_record("web_search", 1, user_id=self.free_user, db_path=self.db_path)

        # Other user's usage must not affect free_user
        db.create_usage_record("chat_message", 40000, user_id=self.pro_user, db_path=self.db_path)

        summary = db.get_user_quota_summary(self.free_user, db_path=self.db_path)
        self.assertTrue(summary["valid"])
        self.assertEqual(summary["plan_id"], "free")
        self.assertEqual(summary["words_used"], 2000)
        self.assertEqual(summary["monthly_word_limit"], 5000)
        self.assertEqual(summary["words_remaining"], 3000)
        self.assertEqual(summary["web_searches_used"], 2)
        self.assertEqual(summary["monthly_web_search_limit"], 20)
        self.assertEqual(summary["web_searches_remaining"], 18)

        # Confirm read-only: user_period_usage has 0 rows written
        with db.get_db(self.db_path) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM user_period_usage;").fetchone()[0]
        self.assertEqual(cnt, 0)

        # Guest summary fails closed
        guest_summary = db.get_user_quota_summary(None, db_path=self.db_path)
        self.assertFalse(guest_summary["valid"])
        self.assertEqual(guest_summary["words_remaining"], 0)

    def test_file_size_and_storage_checks(self):
        conv_free = db.create_conversation(self.free_user, "Free Chat", db_path=self.db_path)
        conv_pro = db.create_conversation(self.pro_user, "Pro Chat", db_path=self.db_path)

        # 20 MiB uploaded for free_user (limit 25 MiB)
        db.create_conversation_file(
            conv_free, self.free_user, "a" * 32, "big.pdf", "pdf", "application/pdf",
            20 * 1024 * 1024, status="ready", extracted_text="x", text_length=1, db_path=self.db_path
        )
        # 100 MiB uploaded for pro_user (isolated)
        db.create_conversation_file(
            conv_pro, self.pro_user, "b" * 32, "pro.pdf", "pdf", "application/pdf",
            100 * 1024 * 1024, status="ready", extracted_text="y", text_length=1, db_path=self.db_path
        )

        # File-size limit checks (10 MiB max per file)
        self.assertTrue(db.check_file_size_allowance(self.free_user, 10 * 1024 * 1024, db_path=self.db_path)["allowed"])
        self.assertFalse(db.check_file_size_allowance(self.free_user, 10 * 1024 * 1024 + 1, db_path=self.db_path)["allowed"])

        # Storage capacity checks (free_user has 5 MiB left)
        ok_storage = db.check_storage_allowance(self.free_user, 5 * 1024 * 1024, db_path=self.db_path)
        self.assertTrue(ok_storage["allowed"])
        self.assertEqual(ok_storage["storage_bytes_remaining"], 5 * 1024 * 1024)

        over_storage = db.check_storage_allowance(self.free_user, 5 * 1024 * 1024 + 1, db_path=self.db_path)
        self.assertFalse(over_storage["allowed"])
        self.assertEqual(over_storage["reason"], "storage_limit_exceeded")

        # Negative, invalid, missing sizes fail closed
        for bad_size in (-1, None, True, "1024", 1.5):
            self.assertFalse(db.check_file_size_allowance(self.free_user, bad_size, db_path=self.db_path)["allowed"])
            self.assertFalse(db.check_storage_allowance(self.free_user, bad_size, db_path=self.db_path)["allowed"])

        # Guest fails closed
        self.assertFalse(db.check_file_size_allowance(None, 100, db_path=self.db_path)["allowed"])
        self.assertFalse(db.check_storage_allowance(None, 100, db_path=self.db_path)["allowed"])

    def test_list_available_plans_safe_public_fields(self):
        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE plans SET is_active = 0 WHERE id = 'business';")
        plans = db.list_available_plans(db_path=self.db_path)
        self.assertEqual([p["id"] for p in plans], ["free", "pro"])
        for p in plans:
            self.assertNotIn("provider_customer_id", p)
            self.assertNotIn("provider_subscription_id", p)
            self.assertIsInstance(p["entitlements"], dict)


if __name__ == "__main__":
    unittest.main()
