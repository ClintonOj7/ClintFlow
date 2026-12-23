import http.client
import http.server
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

import billing_providers as bp
import db
import file_storage
from server import ClintFlowHandler


class _MockPaystack:
    def __init__(self, checkout_fn=None, verify_fn=None):
        self.checkout_fn = checkout_fn
        self.verify_fn = verify_fn
        self.last_checkout_kwargs = None

    def initialize_checkout(self, **kwargs):
        self.last_checkout_kwargs = kwargs
        if self.checkout_fn:
            return self.checkout_fn(**kwargs)
        return {
            "checkout_url": f"https://checkout.paystack.com/{kwargs['reference']}",
            "provider_reference": kwargs["reference"],
            "access_code": "acc_test",
        }

    def verify_transaction(self, provider_reference):
        if self.verify_fn:
            return self.verify_fn(provider_reference)
        return {
            "status": "succeeded",
            "amount_minor": 1500000,
            "currency": "NGN",
            "provider_customer_id": "CUS_test",
            "provider_subscription_id": None,
            "provider_transaction_id": "999001",
            "raw_event": {"id": 999001, "status": "success"},
        }


class TestPhase6C3CheckoutAndVerification(unittest.TestCase):
    """End-to-end HTTP tests for Phase 6C.3 checkout and payment verification."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_6c3.db")
        self.upload_dir = os.path.join(self.tmpdir, "uploads")
        os.makedirs(self.upload_dir, exist_ok=True)

        self._orig_db_path = db.DEFAULT_DB_PATH
        self._orig_upload_dir = file_storage.DEFAULT_UPLOAD_DIR
        db.DEFAULT_DB_PATH = self.db_path
        file_storage.DEFAULT_UPLOAD_DIR = self.upload_dir
        db.init_db(self.db_path)

        # Seed isolated test-only Paystack prices
        with db.get_db(self.db_path) as conn:
            conn.execute(
                "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider, provider_plan_code, is_active) "
                "VALUES ('pro', 'NGN', 'monthly', 1500000, 'paystack', 'PLN_pro_test', 1);"
            )
            conn.execute(
                "INSERT INTO plan_prices (plan_id, currency, interval, amount_minor, provider, provider_plan_code, is_active) "
                "VALUES ('business', 'NGN', 'annual', 5000000, 'paystack', NULL, 0);"
            )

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

    def _request(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        set_cookie = resp.getheader("Set-Cookie")
        conn.close()
        return resp.status, (json.loads(raw) if raw else {}), set_cookie

    def _signup(self, email):
        st, data, set_cookie = self._request("POST", "/api/auth/signup", {
            "email": email, "password": "Password123!"
        })
        self.assertEqual(st, 201)
        return data["user"], set_cookie.split(";")[0]

    def test_unauthenticated_checkout_and_verify_rejected(self):
        st1, _, _ = self._request("POST", "/api/billing/checkout", {"plan_id": "pro", "interval": "monthly", "currency": "NGN"})
        st2, _, _ = self._request("POST", "/api/billing/verify", {"reference": "cf_1_abc"})
        self.assertEqual(st1, 401)
        self.assertEqual(st2, 401)

    def test_invalid_and_inactive_prices_rejected(self):
        _, cookie = self._signup("prices6c3@example.com")

        # Free or unknown plan rejected
        st_free, _, _ = self._request("POST", "/api/billing/checkout", {"plan_id": "free", "interval": "monthly", "currency": "NGN"}, cookie=cookie)
        st_bad, _, _ = self._request("POST", "/api/billing/checkout", {"plan_id": "ultra", "interval": "monthly", "currency": "NGN"}, cookie=cookie)
        self.assertEqual(st_free, 400)
        self.assertEqual(st_bad, 400)

        # Inactive Business price rejected (404)
        st_inact, _, _ = self._request("POST", "/api/billing/checkout", {"plan_id": "business", "interval": "annual", "currency": "NGN"}, cookie=cookie)
        self.assertEqual(st_inact, 404)

        # Missing currency price rejected (404)
        st_usd, _, _ = self._request("POST", "/api/billing/checkout", {"plan_id": "pro", "interval": "monthly", "currency": "USD"}, cookie=cookie)
        self.assertEqual(st_usd, 404)

    def test_checkout_ignores_client_amount_and_handles_provider_failure(self):
        user, cookie = self._signup("tamper6c3@example.com")
        mock = _MockPaystack()

        # Client attempts to send amount_minor=1 and price=1 -> ignored
        with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=mock):
            st, data, _ = self._request("POST", "/api/billing/checkout", {
                "plan_id": "pro",
                "interval": "monthly",
                "currency": "NGN",
                "amount_minor": 1,
                "amount": 1,
            }, cookie=cookie)

        self.assertEqual(st, 200)
        self.assertEqual(data["amount_minor"], 1500000)
        self.assertEqual(mock.last_checkout_kwargs["plan_price"]["amount_minor"], 1500000)

        # Provider initialization failure marks pending transaction failed
        def fail_init(**kwargs):
            raise bp.BillingAPIError("Paystack down", provider="paystack")

        with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=_MockPaystack(checkout_fn=fail_init)):
            st_fail, _, _ = self._request("POST", "/api/billing/checkout", {
                "plan_id": "pro", "interval": "monthly", "currency": "NGN"
            }, cookie=cookie)
        self.assertEqual(st_fail, 502)

        with db.get_db(self.db_path) as conn:
            statuses = [r["status"] for r in conn.execute(
                "SELECT status FROM payment_transactions WHERE user_id = ? ORDER BY id;", (user["id"],)
            ).fetchall()]
        self.assertEqual(statuses, ["pending", "failed"])
        self.assertEqual(db.resolve_user_plan(user["id"], db_path=self.db_path)["plan_id"], "free")

    def test_verify_ownership_amount_currency_failed_pending_and_malformed(self):
        alice, alice_cookie = self._signup("alice6c3@example.com")
        _, bob_cookie = self._signup("bob6c3@example.com")

        with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=_MockPaystack()):
            st, ck, _ = self._request("POST", "/api/billing/checkout", {
                "plan_id": "pro", "interval": "monthly", "currency": "NGN"
            }, cookie=alice_cookie)
        self.assertEqual(st, 200)
        ref = ck["provider_reference"]

        # Bob cannot verify Alice's reference
        st_bob, _, _ = self._request("POST", "/api/billing/verify", {"reference": ref}, cookie=bob_cookie)
        self.assertEqual(st_bob, 404)

        # Underpayment & overpayment both rejected (exact equality)
        for bad_amt in (1499999, 1500001):
            mock_amt = _MockPaystack(verify_fn=lambda r, a=bad_amt: {
                "status": "succeeded", "amount_minor": a, "currency": "NGN", "provider_transaction_id": "t1"
            })
            with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=mock_amt):
                st_amt, err, _ = self._request("POST", "/api/billing/verify", {"reference": ref}, cookie=alice_cookie)
            self.assertEqual(st_amt, 400)
            self.assertEqual(err["error"], "amount_mismatch")

        # Currency mismatch rejected
        mock_cur = _MockPaystack(verify_fn=lambda r: {
            "status": "succeeded", "amount_minor": 1500000, "currency": "USD", "provider_transaction_id": "t2"
        })
        with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=mock_cur):
            st_cur, err, _ = self._request("POST", "/api/billing/verify", {"reference": ref}, cookie=alice_cookie)
        self.assertEqual(st_cur, 400)
        self.assertEqual(err["error"], "currency_mismatch")

        # Pending payment rejected (409), transaction stays pending
        mock_pend = _MockPaystack(verify_fn=lambda r: {
            "status": "pending", "amount_minor": 1500000, "currency": "NGN", "provider_transaction_id": None
        })
        with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=mock_pend):
            st_pend, _, _ = self._request("POST", "/api/billing/verify", {"reference": ref}, cookie=alice_cookie)
        self.assertEqual(st_pend, 409)

        # Malformed provider response -> 502, stays on Free
        def raise_malformed(r):
            raise bp.BillingAPIError("Paystack returned malformed JSON.", provider="paystack")

        with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=_MockPaystack(verify_fn=raise_malformed)):
            st_mal, _, _ = self._request("POST", "/api/billing/verify", {"reference": ref}, cookie=alice_cookie)
        self.assertEqual(st_mal, 502)

        # Failed provider payment -> 402, transaction marked failed
        mock_fail = _MockPaystack(verify_fn=lambda r: {
            "status": "failed", "amount_minor": 1500000, "currency": "NGN", "provider_transaction_id": "t_fail"
        })
        with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=mock_fail):
            st_fail, _, _ = self._request("POST", "/api/billing/verify", {"reference": ref}, cookie=alice_cookie)
        self.assertEqual(st_fail, 402)
        self.assertEqual(db.get_payment_transaction_by_reference(ref, db_path=self.db_path)["status"], "failed")
        self.assertEqual(db.resolve_user_plan(alice["id"], db_path=self.db_path)["plan_id"], "free")

    def test_successful_verification_activation_idempotency_concurrency_and_quota_preserved(self):
        user, cookie = self._signup("activate6c3@example.com")

        # Consume 1200 words on Free before upgrading -> must NOT be reset on upgrade
        r = db.reserve_quota(user["id"], "words", 1200, db_path=self.db_path)
        db.finalize_quota_reservation(user["id"], r["reservation_id"], db_path=self.db_path)

        with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=_MockPaystack()):
            st, ck, _ = self._request("POST", "/api/billing/checkout", {
                "plan_id": "pro", "interval": "monthly", "currency": "NGN"
            }, cookie=cookie)
        self.assertEqual(st, 200)
        ref = ck["provider_reference"]

        # Concurrent verification from 2 threads
        results = []
        barrier = threading.Barrier(2)
        lock = threading.Lock()

        def verify_worker():
            barrier.wait()
            with patch.object(ClintFlowHandler, "_get_paystack_provider", return_value=_MockPaystack()):
                s, d, _ = self._request("POST", "/api/billing/verify", {"reference": ref}, cookie=cookie)
            with lock:
                results.append((s, d))

        t1 = threading.Thread(target=verify_worker)
        t2 = threading.Thread(target=verify_worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual([r[0] for r in results], [200, 200])
        self.assertTrue(all(r[1]["verified"] is True for r in results))
        self.assertEqual(sorted([r[1]["idempotent"] for r in results]), [False, True])
        # One-time payment without provider_subscription_id must not falsely report recurring_active=True
        self.assertFalse(results[0][1]["recurring_active"])

        # Duplicate sequential verification is also idempotent
        st_dup, dup_data, _ = self._request("POST", "/api/billing/verify", {"reference": ref}, cookie=cookie)
        self.assertEqual(st_dup, 200)
        self.assertTrue(dup_data["idempotent"])

        # Verify subscription state: Free is expired, exactly 1 active Pro subscription
        with db.get_db(self.db_path) as conn:
            subs = conn.execute(
                "SELECT plan_id, status, plan_price_id FROM subscriptions WHERE user_id = ? ORDER BY id;",
                (user["id"],),
            ).fetchall()
        self.assertEqual([(s["plan_id"], s["status"]) for s in subs], [("free", "expired"), ("pro", "active")])
        self.assertIsNotNone(subs[1]["plan_price_id"])

        # Plan resolved to Pro, and existing 1200 words_used counter is preserved (48800 remaining)
        summary = db.get_user_quota_summary(user["id"], db_path=self.db_path)
        self.assertEqual(summary["plan_id"], "pro")
        self.assertEqual(summary["words_used"], 1200)
        self.assertEqual(summary["words_remaining"], 48800)


if __name__ == "__main__":
    unittest.main()
