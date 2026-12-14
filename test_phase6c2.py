import hashlib
import hmac
import http.server
import json
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import billing_providers as bp
import db


class TestPhase6C2DatabaseFoundation(unittest.TestCase):
    """Tests for Phase 6C.2 billing schema migrations, constraints, and FK preservation."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_6c2.db")
        db.init_db(self.db_path)
        self.user_id = db.create_user("billing6c2@example.com", db.hash_password("Password123!"), db_path=self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_migrations_idempotent_and_preserve_existing_data(self):
        db.create_usage_record("chat_message", 250, user_id=self.user_id, db_path=self.db_path)
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider, provider_plan_code) "
                "VALUES ('pro', 'NGN', 'monthly', 1500000, 'paystack', 'PLN_test');"
            )

        # Running init_db and migrate_phase6c2_billing_foundation twice must succeed
        db.init_db(self.db_path)
        db.migrate_phase6c2_billing_foundation(self.db_path)

        with db.get_db(self.db_path) as conn:
            tables = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('payment_transactions', 'billing_events');"
                ).fetchall()
            }
            price_row = conn.execute("SELECT is_active FROM plan_prices WHERE provider_plan_code = 'PLN_test';").fetchone()
            sub_row = conn.execute("SELECT plan_id, status, plan_price_id FROM subscriptions WHERE user_id = ?;", (self.user_id,)).fetchone()
            usage_total = db.get_user_usage_total(user_id=self.user_id, db_path=self.db_path)

        self.assertEqual(tables, {"payment_transactions", "billing_events"})
        self.assertEqual(price_row["is_active"], 1)
        self.assertEqual(sub_row["plan_id"], "free")
        self.assertEqual(sub_row["status"], "active")
        self.assertIsNone(sub_row["plan_price_id"])
        self.assertEqual(usage_total, 250)

    def test_inactive_plan_prices_identifiable(self):
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider, is_active) "
                "VALUES ('pro', 'NGN', 'monthly', 1000000, 'paystack', 0);"
            )
            active_rows = conn.execute("SELECT * FROM plan_prices WHERE is_active = 1;").fetchall()
            inactive_rows = conn.execute("SELECT * FROM plan_prices WHERE is_active = 0;").fetchall()
        self.assertEqual(len(active_rows), 0)
        self.assertEqual(len(inactive_rows), 1)

    def test_transaction_history_survives_user_and_subscription_deletion(self):
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider) "
                "VALUES ('pro', 'NGN', 'monthly', 1500000, 'paystack');"
            )
            price_id = conn.execute("SELECT last_insert_rowid();").fetchone()[0]
            sub_id = conn.execute("SELECT id FROM subscriptions WHERE user_id = ?;", (self.user_id,)).fetchone()[0]
            conn.execute("UPDATE subscriptions SET plan_price_id = ? WHERE id = ?;", (price_id, sub_id))

            conn.execute(
                """
                INSERT INTO payment_transactions (
                    user_id, subscription_id, plan_id, plan_price_id, interval,
                    currency, amount_minor, provider, provider_reference, status
                ) VALUES (?, ?, 'pro', ?, 'monthly', 'NGN', 1500000, 'paystack', 'ref_survive_1', 'succeeded');
                """,
                (self.user_id, sub_id, price_id),
            )

            # Delete subscription -> transaction preserved with subscription_id = NULL
            conn.execute("DELETE FROM subscriptions WHERE id = ?;", (sub_id,))
            tx1 = conn.execute("SELECT user_id, subscription_id, amount_minor, currency FROM payment_transactions WHERE provider_reference = 'ref_survive_1';").fetchone()
            self.assertIsNotNone(tx1)
            self.assertIsNone(tx1["subscription_id"])
            self.assertEqual(tx1["user_id"], self.user_id)

            # Delete user -> transaction preserved with user_id = NULL
            conn.execute("DELETE FROM users WHERE id = ?;", (self.user_id,))
            tx2 = conn.execute("SELECT user_id, plan_id, amount_minor, currency FROM payment_transactions WHERE provider_reference = 'ref_survive_1';").fetchone()
            self.assertIsNotNone(tx2)
            self.assertIsNone(tx2["user_id"])
            self.assertEqual(tx2["plan_id"], "pro")
            self.assertEqual(tx2["amount_minor"], 1500000)

    def test_payment_transactions_and_billing_events_constraints(self):
        with db.get_db(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO payment_transactions (
                    user_id, plan_id, interval, currency, amount_minor,
                    provider, provider_reference, status, refunded_amount_minor
                ) VALUES (?, 'pro', 'monthly', 'NGN', 100000, 'paystack', 'ref_unique_1', 'succeeded', 0);
                """,
                (self.user_id,),
            )
            # Duplicate provider_reference rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO payment_transactions (
                        user_id, plan_id, interval, currency, amount_minor,
                        provider, provider_reference, status
                    ) VALUES (?, 'pro', 'monthly', 'NGN', 100000, 'paystack', 'ref_unique_1', 'pending');
                    """,
                    (self.user_id,),
                )
            # Refund exceeding amount_minor rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO payment_transactions (
                        user_id, plan_id, interval, currency, amount_minor,
                        provider, provider_reference, status, refunded_amount_minor
                    ) VALUES (?, 'pro', 'monthly', 'NGN', 100000, 'paystack', 'ref_bad_refund', 'refunded', 100001);
                    """,
                    (self.user_id,),
                )
            # Negative refund rejected
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO payment_transactions (
                        user_id, plan_id, interval, currency, amount_minor,
                        provider, provider_reference, status, refunded_amount_minor
                    ) VALUES (?, 'pro', 'monthly', 'NGN', 100000, 'paystack', 'ref_neg_refund', 'refunded', -1);
                    """,
                    (self.user_id,),
                )
            # Duplicate (provider, provider_event_id) in billing_events rejected
            conn.execute(
                """
                INSERT INTO billing_events (provider, provider_event_id, event_type, payload_json, processing_status)
                VALUES ('paystack', 'evt_123', 'charge.success', '{}', 'pending');
                """
            )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO billing_events (provider, provider_event_id, event_type, payload_json, processing_status)
                    VALUES ('paystack', 'evt_123', 'charge.success', '{}', 'pending');
                    """
                )


class _MockPaystackHandler(http.server.BaseHTTPRequestHandler):
    routes = {}

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        _ = self.rfile.read(length) if length else b""
        self._dispatch("POST")

    def do_GET(self):
        self._dispatch("GET")

    def _dispatch(self, method):
        key = (method, self.path)
        handler = self.routes.get(key)
        if handler is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"status": false, "message": "Not found"}')
            return
        status, body = handler()
        if status == "timeout":
            time.sleep(0.4)
            return
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))


class TestPhase6C2PaystackProvider(unittest.TestCase):
    """Mocked unit tests for PaystackProvider API methods and webhook verification."""

    SECRET = "sk_test_super_secret_do_not_leak"
    WH_SECRET = "whsec_test_secret_do_not_leak"

    def setUp(self):
        _MockPaystackHandler.routes = {}
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockPaystackHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.provider = bp.PaystackProvider(
            secret_key=self.SECRET,
            webhook_secret=self.WH_SECRET,
            base_url=f"http://127.0.0.1:{self.port}",
            timeout_seconds=0.2,
            allow_insecure_http_for_tests=True,
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_configuration_validation_and_no_secret_leakage(self):
        # Non-HTTPS rejected by default
        with self.assertRaises(bp.BillingConfigurationError):
            bp.PaystackProvider(secret_key=self.SECRET, base_url="http://api.paystack.co")

        # Missing credentials rejected
        no_cred = bp.PaystackProvider(secret_key="", webhook_secret="", base_url="https://api.paystack.co")
        with self.assertRaises(bp.BillingConfigurationError):
            no_cred.verify_transaction("ref_1")

        # Secret echoed by provider error is redacted in exception
        _MockPaystackHandler.routes[("GET", "/transaction/verify/ref_leak")] = lambda: (
            401, {"status": False, "message": f"Invalid key {self.SECRET}"}
        )
        with self.assertRaises(bp.BillingAPIError) as ctx:
            self.provider.verify_transaction("ref_leak")
        self.assertNotIn(self.SECRET, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

    def test_initialize_checkout_success_and_validation(self):
        _MockPaystackHandler.routes[("POST", "/transaction/initialize")] = lambda: (
            200,
            {
                "status": True,
                "data": {
                    "authorization_url": "https://checkout.paystack.com/test123",
                    "access_code": "acc_123",
                    "reference": "cf_ref_001",
                },
            },
        )
        price = {"id": 1, "provider": "paystack", "amount_minor": 1500000, "currency": "NGN", "is_active": 1, "provider_plan_code": "PLN_pro"}
        res = self.provider.initialize_checkout("user@example.com", price, "https://app.example.com/cb", "cf_ref_001")
        self.assertEqual(res["checkout_url"], "https://checkout.paystack.com/test123")
        self.assertEqual(res["provider_reference"], "cf_ref_001")

        # Inactive price rejected locally
        with self.assertRaises(bp.BillingValidationError):
            self.provider.initialize_checkout("user@example.com", {**price, "is_active": 0}, "https://app.example.com/cb", "cf_ref_002")

        # Missing plan_price rejected locally
        with self.assertRaises(bp.BillingValidationError):
            self.provider.initialize_checkout("user@example.com", None, "https://app.example.com/cb", "cf_ref_003")

    def test_api_timeout_and_malformed_json(self):
        _MockPaystackHandler.routes[("GET", "/transaction/verify/ref_slow")] = lambda: ("timeout", b"")
        with self.assertRaises(bp.BillingTimeoutError):
            self.provider.verify_transaction("ref_slow")

        _MockPaystackHandler.routes[("GET", "/transaction/verify/ref_badjson")] = lambda: (200, b"{not-json")
        with self.assertRaises(bp.BillingAPIError):
            self.provider.verify_transaction("ref_badjson")

    def test_verify_transaction_success_and_failed(self):
        _MockPaystackHandler.routes[("GET", "/transaction/verify/ref_ok")] = lambda: (
            200,
            {
                "status": True,
                "data": {
                    "id": 98765,
                    "status": "success",
                    "amount": 1500000,
                    "currency": "ngn",
                    "subscription_code": "SUB_abc",
                    "customer": {"customer_code": "CUS_xyz"},
                    "authorization": {"authorization_code": "AUTH_secret_token"},
                },
            },
        )
        ok = self.provider.verify_transaction("ref_ok")
        self.assertEqual(ok["status"], "succeeded")
        self.assertEqual(ok["amount_minor"], 1500000)
        self.assertEqual(ok["currency"], "NGN")
        self.assertEqual(ok["provider_customer_id"], "CUS_xyz")
        self.assertEqual(ok["provider_subscription_id"], "SUB_abc")
        self.assertEqual(ok["provider_transaction_id"], "98765")
        self.assertNotIn("authorization", ok["raw_event"])

        _MockPaystackHandler.routes[("GET", "/transaction/verify/ref_fail")] = lambda: (
            200,
            {"status": True, "data": {"id": 111, "status": "failed", "amount": 1500000, "currency": "NGN"}},
        )
        failed = self.provider.verify_transaction("ref_fail")
        self.assertEqual(failed["status"], "failed")

    def test_cancel_subscription_and_refund_transaction(self):
        _MockPaystackHandler.routes[("POST", "/subscription/disable")] = lambda: (200, {"status": True, "message": "Disabled"})
        canceled = self.provider.cancel_subscription("SUB_abc", email_token="tok_123")
        self.assertTrue(canceled["canceled"])
        self.assertEqual(canceled["status"], "non_renewing")

        _MockPaystackHandler.routes[("POST", "/refund")] = lambda: (
            200,
            {"status": True, "data": {"id": 555, "status": "processed", "amount": 500000, "currency": "NGN"}},
        )
        refund = self.provider.refund_transaction("ref_ok", amount_minor=500000, original_amount_minor=1500000)
        self.assertEqual(refund["refund_id"], "555")
        self.assertEqual(refund["amount_minor"], 500000)

        with self.assertRaises(bp.BillingValidationError):
            self.provider.refund_transaction("ref_ok", amount_minor=2000000, original_amount_minor=1500000)

    def test_webhook_signature_verification_and_parsing(self):
        raw_body = b'{"id": "evt_001", "event": "charge.success", "data": {"id": 42, "reference": "cf_ref_001", "amount": 1500000, "currency": "NGN", "status": "success"}}'
        now_ts = 1765000000
        signed_msg = f"{now_ts}.".encode("utf-8") + raw_body
        sig_hex = hmac.new(self.WH_SECRET.encode("utf-8"), signed_msg, hashlib.sha512).hexdigest()
        headers = {"Paystack-Signature": f"t={now_ts},v1={sig_hex}"}

        # Valid modern signature
        self.assertTrue(self.provider.verify_webhook_signature(raw_body, headers, tolerance_seconds=300, now_ts=now_ts + 10))

        # Altered raw body rejected
        with self.assertRaises(bp.WebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body + b" ", headers, now_ts=now_ts)

        # Invalid signature rejected
        with self.assertRaises(bp.WebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body, {"Paystack-Signature": f"t={now_ts},v1={'0' * 128}"}, now_ts=now_ts)

        # Missing header rejected
        with self.assertRaises(bp.WebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body, {}, now_ts=now_ts)

        # Malformed signature rejected
        with self.assertRaises(bp.WebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body, {"Paystack-Signature": "bad_header"}, now_ts=now_ts)

        # Stale timestamp rejected
        with self.assertRaises(bp.WebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body, headers, tolerance_seconds=300, now_ts=now_ts + 301)

        # Legacy x-paystack-signature rejected unless explicitly opted in
        legacy_hex = hmac.new(self.WH_SECRET.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
        with self.assertRaises(bp.WebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body, {"x-paystack-signature": legacy_hex})

        # Parse valid event
        parsed = self.provider.parse_webhook_event(raw_body)
        self.assertEqual(parsed["provider_event_id"], "evt_001")
        self.assertEqual(parsed["event_type"], "charge.success")
        self.assertEqual(parsed["provider_reference"], "cf_ref_001")
        self.assertEqual(parsed["amount_minor"], 1500000)

        # Malformed event payload rejected
        with self.assertRaises(bp.BillingValidationError):
            self.provider.parse_webhook_event(b'{"event": "charge.success"}')


if __name__ == "__main__":
    unittest.main()
