import json
import os
import shutil
import sqlite3
import tempfile
import unittest

import db


class TestPhase6B1DatabaseFoundation(unittest.TestCase):
    """Tests for Phase 6B.1 database schema, plan seeding, and Free subscription initialization."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_6b1.db")
        db.init_db(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_four_tables_exist(self):
        with db.get_db(self.db_path) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('plans', 'plan_prices', 'subscriptions', 'user_period_usage');"
            ).fetchall()
            names = {r["name"] for r in rows}
        self.assertEqual(names, {"plans", "plan_prices", "subscriptions", "user_period_usage"})

    def test_idempotent_plan_seeding_and_limits(self):
        with db.get_db(self.db_path) as conn:
            plans = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM plans;").fetchall()}

        self.assertEqual(set(plans.keys()), {"free", "pro", "business"})
        self.assertEqual(plans["free"]["monthly_word_limit"], 5000)
        self.assertEqual(plans["pro"]["monthly_word_limit"], 50000)
        # Business must not be unlimited by default
        self.assertIsNotNone(plans["business"]["monthly_word_limit"])
        self.assertGreater(plans["business"]["monthly_word_limit"], plans["pro"]["monthly_word_limit"])

        for pid, row in plans.items():
            ent = json.loads(row["entitlements_json"])
            self.assertIsInstance(ent, dict)
            self.assertIn("web_search", ent)

        # Repeated init_db must be idempotent and not overwrite customized values
        with db.get_db(self.db_path) as conn:
            conn.execute("UPDATE plans SET description = 'Custom Free' WHERE id = 'free';")
        db.init_db(self.db_path)
        with db.get_db(self.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM plans;").fetchone()["c"]
            desc = conn.execute("SELECT description FROM plans WHERE id = 'free';").fetchone()["description"]
        self.assertEqual(count, 3)
        self.assertEqual(desc, "Custom Free")

    def test_plan_prices_constraints_and_uniqueness(self):
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider, provider_plan_code) "
                "VALUES ('pro', 'NGN', 'monthly', 1500000, 'paystack', 'PLN_test');"
            )
            # Duplicate (plan_id, currency, interval, provider) rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider, provider_plan_code) "
                    "VALUES ('pro', 'NGN', 'monthly', 2000000, 'paystack', 'PLN_dup');"
                )
            # Invalid interval rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider) "
                    "VALUES ('pro', 'USD', 'weekly', 1000, 'stripe');"
                )
            # Negative amount_minor rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider) "
                    "VALUES ('pro', 'USD', 'monthly', -100, 'stripe');"
                )
            # Invalid plan_id FK rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider) "
                    "VALUES ('nonexistent', 'NGN', 'monthly', 1000, 'paystack');"
                )

    def test_new_user_automatically_receives_free_subscription(self):
        uid = db.create_user("newuser@example.com", db.hash_password("Password123!"), db_path=self.db_path)
        with db.get_db(self.db_path) as conn:
            subs = conn.execute("SELECT * FROM subscriptions WHERE user_id = ?;", (uid,)).fetchall()
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["plan_id"], "free")
        self.assertEqual(subs[0]["status"], "active")
        self.assertEqual(subs[0]["cancel_at_period_end"], 0)

        # Repeated init_db never creates duplicate subscriptions
        db.init_db(self.db_path)
        db.migrate_phase6b_foundation(self.db_path)
        with db.get_db(self.db_path) as conn:
            subs_after = conn.execute("SELECT * FROM subscriptions WHERE user_id = ?;", (uid,)).fetchall()
        self.assertEqual(len(subs_after), 1)

    def test_existing_users_backfilled_on_migration_and_data_preserved(self):
        legacy_db = os.path.join(self.tmpdir, "legacy.db")
        with db.get_db(legacy_db) as conn:
            conn.executescript("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT UNIQUE NOT NULL COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
                );
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    expires_at TIMESTAMP NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE usage_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    action TEXT NOT NULL,
                    amount INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id INTEGER NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'system')),
                    content TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
            """)
            conn.execute("INSERT INTO users (email, password_hash) VALUES ('legacy1@example.com', 'h1');")
            conn.execute("INSERT INTO users (email, password_hash) VALUES ('legacy2@example.com', 'h2');")
            conn.execute("INSERT INTO usage_records (user_id, action, amount) VALUES (1, 'chat_message', 123);")

        # Run init_db twice
        db.init_db(legacy_db)
        db.init_db(legacy_db)

        with db.get_db(legacy_db) as conn:
            subs = conn.execute("SELECT user_id, plan_id, status FROM subscriptions ORDER BY user_id;").fetchall()
            usage = conn.execute("SELECT amount FROM usage_records WHERE user_id = 1;").fetchone()["amount"]

        self.assertEqual(len(subs), 2)
        self.assertEqual([(s["user_id"], s["plan_id"], s["status"]) for s in subs], [
            (1, "free", "active"),
            (2, "free", "active"),
        ])
        self.assertEqual(usage, 123)

    def test_user_period_usage_composite_pk_and_constraints(self):
        uid = db.create_user("usage6b1@example.com", db.hash_password("Password123!"), db_path=self.db_path)
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "INSERT INTO user_period_usage (user_id, period_start, words_used, web_searches_used) "
                "VALUES (?, '2026-12-01 00:00:00', 100, 2);",
                (uid,),
            )
            # Duplicate composite PK rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO user_period_usage (user_id, period_start, words_used, web_searches_used) "
                    "VALUES (?, '2026-12-01 00:00:00', 50, 1);",
                    (uid,),
                )
            # Negative words_used rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO user_period_usage (user_id, period_start, words_used, web_searches_used) "
                    "VALUES (?, '2027-01-01 00:00:00', -1, 0);",
                    (uid,),
                )

    def test_foreign_key_integrity_and_cascades(self):
        uid = db.create_user("fk@example.com", db.hash_password("Password123!"), db_path=self.db_path)
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "INSERT INTO user_period_usage (user_id, period_start, words_used, web_searches_used) "
                "VALUES (?, '2026-12-01 00:00:00', 50, 1);",
                (uid,),
            )
            # Duplicate active subscription for same user rejected by partial unique index
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO subscriptions (user_id, plan_id, status, current_period_start) "
                    "VALUES (?, 'pro', 'active', '2026-12-01 00:00:00');",
                    (uid,),
                )
            # Invalid plan_id rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO subscriptions (user_id, plan_id, status, current_period_start) "
                    "VALUES (?, 'invalid_plan', 'canceled', '2026-12-01 00:00:00');",
                    (uid,),
                )
            # Deleting user cascades subscriptions and user_period_usage
            conn.execute("DELETE FROM users WHERE id = ?;", (uid,))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM subscriptions WHERE user_id = ?;", (uid,)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM user_period_usage WHERE user_id = ?;", (uid,)).fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
