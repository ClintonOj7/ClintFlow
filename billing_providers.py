"""
ClintFlow Provider-Independent Billing Abstraction & Paystack Provider (Phase 6C.2)

Uses Python standard library only (urllib, hmac, hashlib, json, time).
No real payment credentials or commercial prices are embedded.
"""

from abc import ABC, abstractmethod
import hashlib
import hmac
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request


# -------------------------------------------------------------------
# Provider Exceptions (never include secret keys)
# -------------------------------------------------------------------

class BillingProviderError(Exception):
    """Base exception for billing provider failures."""

    def __init__(self, message: str, provider: str = None, status_code: int = None, code: str = None):
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        self.code = code


class BillingConfigurationError(BillingProviderError):
    """Raised when provider credentials or configuration are missing or invalid."""


class BillingValidationError(BillingProviderError):
    """Raised when local request or webhook payload validation fails."""


class BillingAPIError(BillingProviderError):
    """Raised when the provider API returns an error or malformed JSON."""


class BillingTimeoutError(BillingProviderError):
    """Raised when a provider API request times out."""


class WebhookSignatureError(BillingProviderError):
    """Raised when webhook signature verification fails."""


# -------------------------------------------------------------------
# Provider-Independent Interface
# -------------------------------------------------------------------

class BillingProvider(ABC):
    """Abstract base class for payment providers (Paystack, Flutterwave, Stripe)."""

    provider_name = ""

    @abstractmethod
    def initialize_checkout(
        self,
        email: str,
        plan_price: dict,
        callback_url: str,
        reference: str,
        metadata: dict = None,
    ) -> dict:
        """
        Initiates a checkout session from a server-side plan_price record.
        Returns: {"checkout_url": str, "provider_reference": str, ...}
        """

    @abstractmethod
    def verify_transaction(self, provider_reference: str) -> dict:
        """
        Verifies a transaction server-side with the provider.
        Returns normalized dict: {status, amount_minor, currency,
        provider_customer_id, provider_subscription_id, provider_transaction_id, raw_event}.
        """

    @abstractmethod
    def cancel_subscription(self, provider_subscription_id: str, email_token: str = None) -> dict:
        """Disables/cancels a recurring subscription with the provider."""

    @abstractmethod
    def refund_transaction(
        self,
        provider_reference: str,
        amount_minor: int = None,
        reason: str = None,
        original_amount_minor: int = None,
    ) -> dict:
        """Issues a full or partial refund for a verified transaction."""

    @abstractmethod
    def verify_webhook_signature(
        self,
        raw_body: bytes,
        headers: dict,
        tolerance_seconds: int = 300,
        now_ts: int = None,
    ) -> bool:
        """Verifies raw webhook body against provider signature headers."""

    @abstractmethod
    def parse_webhook_event(self, raw_body: bytes) -> dict:
        """Parses and normalizes an untrusted webhook payload without DB writes."""


# -------------------------------------------------------------------
# Paystack Provider Implementation
# -------------------------------------------------------------------

class PaystackProvider(BillingProvider):
    """Paystack REST API & webhook verification implementation (stdlib only)."""

    provider_name = "paystack"
    DEFAULT_BASE_URL = "https://api.paystack.co"

    def __init__(
        self,
        secret_key: str = None,
        webhook_secret: str = None,
        base_url: str = None,
        timeout_seconds: float = 15.0,
        allow_insecure_http_for_tests: bool = False,
        allow_legacy_signature: bool = False,
    ):
        self._secret_key = (
            secret_key if secret_key is not None else os.environ.get("PAYSTACK_SECRET_KEY", "")
        ).strip()
        raw_wh = (
            webhook_secret if webhook_secret is not None else os.environ.get("PAYSTACK_WEBHOOK_SECRET", "")
        ).strip()
        self._webhook_secret = raw_wh or self._secret_key

        effective_url = (base_url or self.DEFAULT_BASE_URL).strip().rstrip("/")
        parsed = urllib.parse.urlparse(effective_url)
        if parsed.scheme != "https":
            if not (allow_insecure_http_for_tests and parsed.scheme == "http"):
                raise BillingConfigurationError(
                    "Paystack base_url must use HTTPS.",
                    provider=self.provider_name,
                    code="insecure_base_url",
                )

        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
            raise BillingConfigurationError(
                "timeout_seconds must be a positive number.",
                provider=self.provider_name,
                code="invalid_timeout",
            )

        self.base_url = effective_url
        self.timeout_seconds = float(timeout_seconds)
        self.allow_legacy_signature = bool(allow_legacy_signature)

    def _sanitize_text(self, text: str) -> str:
        """Strips any secret key material from error messages."""
        if not isinstance(text, str):
            return ""
        cleaned = text
        for secret in (self._secret_key, self._webhook_secret):
            if secret:
                cleaned = cleaned.replace(secret, "[REDACTED]")
        return cleaned

    def _require_secret_key(self):
        if not self._secret_key:
            raise BillingConfigurationError(
                "Paystack secret key is not configured.",
                provider=self.provider_name,
                code="missing_credentials",
            )

    def _request(self, method: str, path: str, payload: dict = None) -> dict:
        self._require_secret_key()
        url = f"{self.base_url}{path}"
        body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self._secret_key}",
            "Accept": "application/json",
            "User-Agent": "ClintFlow-Billing/1.0",
        }
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                raw_resp = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            err_msg = f"Paystack API HTTP {exc.code}"
            if err_body:
                try:
                    parsed_err = json.loads(err_body)
                    if isinstance(parsed_err, dict) and parsed_err.get("message"):
                        err_msg = f"{err_msg}: {parsed_err['message']}"
                except ValueError:
                    pass
            raise BillingAPIError(
                self._sanitize_text(err_msg),
                provider=self.provider_name,
                status_code=exc.code,
                code="http_error",
            ) from None
        except (TimeoutError, socket.timeout):
            raise BillingTimeoutError(
                "Paystack API request timed out.",
                provider=self.provider_name,
                code="timeout",
            ) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)) or "timed out" in str(exc.reason).lower():
                raise BillingTimeoutError(
                    "Paystack API request timed out.",
                    provider=self.provider_name,
                    code="timeout",
                ) from None
            raise BillingAPIError(
                self._sanitize_text(f"Paystack connection error: {exc.reason}"),
                provider=self.provider_name,
                code="connection_error",
            ) from None

        try:
            parsed = json.loads(raw_resp)
        except ValueError:
            raise BillingAPIError(
                "Paystack returned malformed JSON.",
                provider=self.provider_name,
                code="malformed_json",
            ) from None

        if not isinstance(parsed, dict):
            raise BillingAPIError(
                "Paystack returned unexpected JSON structure.",
                provider=self.provider_name,
                code="invalid_response",
            )

        if parsed.get("status") is not True:
            msg = self._sanitize_text(str(parsed.get("message") or "Paystack request failed."))
            raise BillingAPIError(msg, provider=self.provider_name, code="api_rejected")

        return parsed

    def initialize_checkout(
        self,
        email: str,
        plan_price: dict,
        callback_url: str,
        reference: str,
        metadata: dict = None,
    ) -> dict:
        if not isinstance(email, str) or "@" not in email.strip():
            raise BillingValidationError("Valid customer email is required.", provider=self.provider_name, code="invalid_email")
        if not isinstance(plan_price, dict):
            raise BillingValidationError("Server-side plan_price record is required.", provider=self.provider_name, code="missing_plan_price")
        if plan_price.get("provider") not in (None, self.provider_name):
            raise BillingValidationError("plan_price provider mismatch.", provider=self.provider_name, code="provider_mismatch")
        if "is_active" in plan_price and int(plan_price["is_active"] or 0) != 1:
            raise BillingValidationError("Inactive plan price cannot be used for checkout.", provider=self.provider_name, code="inactive_price")

        amount_minor = plan_price.get("amount_minor")
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor <= 0:
            raise BillingValidationError("plan_price amount_minor must be a positive integer.", provider=self.provider_name, code="invalid_amount")

        currency = str(plan_price.get("currency") or "").strip().upper()
        if not currency:
            raise BillingValidationError("plan_price currency is required.", provider=self.provider_name, code="invalid_currency")

        if not isinstance(reference, str) or not reference.strip():
            raise BillingValidationError("Server-generated reference is required.", provider=self.provider_name, code="invalid_reference")

        payload = {
            "email": email.strip().lower(),
            "amount": amount_minor,
            "currency": currency,
            "reference": reference.strip(),
        }
        if isinstance(callback_url, str) and callback_url.strip():
            payload["callback_url"] = callback_url.strip()
        if plan_price.get("provider_plan_code"):
            payload["plan"] = str(plan_price["provider_plan_code"])
        if isinstance(metadata, dict):
            payload["metadata"] = metadata

        resp = self._request("POST", "/transaction/initialize", payload)
        data = resp.get("data")
        if not isinstance(data, dict) or not data.get("authorization_url"):
            raise BillingAPIError(
                "Paystack initialize response missing authorization_url.",
                provider=self.provider_name,
                code="invalid_response",
            )

        return {
            "checkout_url": str(data["authorization_url"]),
            "provider_reference": str(data.get("reference") or reference.strip()),
            "access_code": str(data.get("access_code") or "") or None,
        }

    def verify_transaction(self, provider_reference: str) -> dict:
        if not isinstance(provider_reference, str) or not provider_reference.strip():
            raise BillingValidationError("provider_reference is required.", provider=self.provider_name, code="invalid_reference")

        encoded_ref = urllib.parse.quote(provider_reference.strip(), safe="")
        resp = self._request("GET", f"/transaction/verify/{encoded_ref}")
        data = resp.get("data")
        if not isinstance(data, dict):
            raise BillingAPIError("Paystack verify response missing data object.", provider=self.provider_name, code="invalid_response")

        raw_status = str(data.get("status") or "").strip().lower()
        if raw_status == "success":
            norm_status = "succeeded"
        elif raw_status in ("failed", "abandoned", "reversed"):
            norm_status = "failed"
        else:
            norm_status = "pending"

        amount = data.get("amount")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise BillingAPIError("Paystack verify response missing valid amount.", provider=self.provider_name, code="invalid_response")

        currency = str(data.get("currency") or "").strip().upper()
        customer = data.get("customer") if isinstance(data.get("customer"), dict) else {}
        customer_id = customer.get("customer_code") or customer.get("id")

        sub_id = data.get("subscription_code")
        if not sub_id and isinstance(data.get("plan_object"), dict):
            sub_id = data["plan_object"].get("subscription_code")

        sanitized_raw = {
            k: v for k, v in data.items()
            if k not in ("authorization",)
        }

        return {
            "status": norm_status,
            "amount_minor": amount,
            "currency": currency,
            "provider_customer_id": str(customer_id) if customer_id is not None else None,
            "provider_subscription_id": str(sub_id) if sub_id else None,
            "provider_transaction_id": str(data["id"]) if data.get("id") is not None else None,
            "raw_event": sanitized_raw,
        }

    def cancel_subscription(self, provider_subscription_id: str, email_token: str = None) -> dict:
        if not isinstance(provider_subscription_id, str) or not provider_subscription_id.strip():
            raise BillingValidationError("provider_subscription_id is required.", provider=self.provider_name, code="invalid_subscription_id")
        if not isinstance(email_token, str) or not email_token.strip():
            raise BillingValidationError("email_token is required to disable a Paystack subscription.", provider=self.provider_name, code="missing_email_token")

        payload = {
            "code": provider_subscription_id.strip(),
            "token": email_token.strip(),
        }
        self._request("POST", "/subscription/disable", payload)
        return {
            "canceled": True,
            "provider_subscription_id": provider_subscription_id.strip(),
            "status": "non_renewing",
        }

    def refund_transaction(
        self,
        provider_reference: str,
        amount_minor: int = None,
        reason: str = None,
        original_amount_minor: int = None,
    ) -> dict:
        if not isinstance(provider_reference, str) or not provider_reference.strip():
            raise BillingValidationError("provider_reference is required.", provider=self.provider_name, code="invalid_reference")

        if amount_minor is not None:
            if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor <= 0:
                raise BillingValidationError("Refund amount_minor must be a positive integer.", provider=self.provider_name, code="invalid_amount")
            if original_amount_minor is not None and amount_minor > original_amount_minor:
                raise BillingValidationError("Refund amount cannot exceed original transaction amount.", provider=self.provider_name, code="refund_exceeds_original")

        payload = {"transaction": provider_reference.strip()}
        if amount_minor is not None:
            payload["amount"] = amount_minor
        if isinstance(reason, str) and reason.strip():
            payload["merchant_note"] = reason.strip()[:200]

        resp = self._request("POST", "/refund", payload)
        data = resp.get("data")
        if not isinstance(data, dict):
            raise BillingAPIError("Paystack refund response missing data object.", provider=self.provider_name, code="invalid_response")

        tx_obj = data.get("transaction") if isinstance(data.get("transaction"), dict) else {}
        return {
            "refund_id": str(data["id"]) if data.get("id") is not None else None,
            "status": str(data.get("status") or "pending").lower(),
            "amount_minor": data.get("amount") if isinstance(data.get("amount"), int) else amount_minor,
            "currency": str(data.get("currency") or tx_obj.get("currency") or "").upper() or None,
        }

    @staticmethod
    def _get_header_ci(headers: dict, name: str):
        if not isinstance(headers, dict):
            return None
        target = name.lower()
        for k, v in headers.items():
            if isinstance(k, str) and k.lower() == target:
                return v
        return None

    def verify_webhook_signature(
        self,
        raw_body: bytes,
        headers: dict,
        tolerance_seconds: int = 300,
        now_ts: int = None,
    ) -> bool:
        """
        Verifies Paystack's modern Paystack-Signature header (t=<unix_ts>,v1=<hex_hmac_sha512>)
        against `f"{t}." + raw_body`. Legacy `x-paystack-signature` is disabled by default
        and only evaluated if allow_legacy_signature=True.
        """
        if not self._webhook_secret:
            raise BillingConfigurationError(
                "Paystack webhook signing secret is not configured.",
                provider=self.provider_name,
                code="missing_webhook_secret",
            )
        if not isinstance(raw_body, (bytes, bytearray)):
            raise WebhookSignatureError("raw_body must be bytes.", provider=self.provider_name, code="invalid_body")
        raw_bytes = bytes(raw_body)

        modern_sig = self._get_header_ci(headers, "Paystack-Signature")
        if modern_sig is not None:
            sig_str = str(modern_sig).strip()
            parts = {}
            for item in sig_str.split(","):
                if "=" not in item:
                    raise WebhookSignatureError("Malformed Paystack-Signature header.", provider=self.provider_name, code="malformed_signature")
                k, v = item.split("=", 1)
                parts[k.strip()] = v.strip()

            t_str = parts.get("t", "")
            v1_sig = parts.get("v1", "")
            if not t_str.isdigit() or not re.match(r"^[0-9a-fA-F]{128}$", v1_sig):
                raise WebhookSignatureError("Malformed Paystack-Signature components.", provider=self.provider_name, code="malformed_signature")

            t_val = int(t_str)
            current_ts = int(time.time()) if now_ts is None else int(now_ts)
            if abs(current_ts - t_val) > tolerance_seconds:
                raise WebhookSignatureError("Paystack webhook timestamp outside tolerance.", provider=self.provider_name, code="stale_timestamp")

            signed_msg = f"{t_str}.".encode("utf-8") + raw_bytes
            expected_sig = hmac.new(
                self._webhook_secret.encode("utf-8"),
                signed_msg,
                hashlib.sha512,
            ).hexdigest()

            if not hmac.compare_digest(expected_sig.lower(), v1_sig.lower()):
                raise WebhookSignatureError("Invalid Paystack webhook signature.", provider=self.provider_name, code="invalid_signature")
            return True

        # Separate explicit legacy path (never silently equated with timestamped Paystack-Signature)
        if self.allow_legacy_signature:
            legacy_sig = self._get_header_ci(headers, "x-paystack-signature")
            if legacy_sig is not None:
                sig_hex = str(legacy_sig).strip()
                if not re.match(r"^[0-9a-fA-F]{128}$", sig_hex):
                    raise WebhookSignatureError("Malformed legacy x-paystack-signature header.", provider=self.provider_name, code="malformed_signature")
                expected_legacy = hmac.new(
                    self._webhook_secret.encode("utf-8"),
                    raw_bytes,
                    hashlib.sha512,
                ).hexdigest()
                if not hmac.compare_digest(expected_legacy.lower(), sig_hex.lower()):
                    raise WebhookSignatureError("Invalid legacy Paystack signature.", provider=self.provider_name, code="invalid_signature")
                return True

        raise WebhookSignatureError("Missing Paystack-Signature header.", provider=self.provider_name, code="missing_signature")

    def parse_webhook_event(self, raw_body: bytes) -> dict:
        if not isinstance(raw_body, (bytes, bytearray)):
            raise BillingValidationError("raw_body must be bytes.", provider=self.provider_name, code="invalid_body")
        try:
            payload = json.loads(bytes(raw_body).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise BillingValidationError("Malformed webhook JSON payload.", provider=self.provider_name, code="malformed_json") from None

        if not isinstance(payload, dict):
            raise BillingValidationError("Webhook payload must be a JSON object.", provider=self.provider_name, code="invalid_payload")

        event_type = payload.get("event")
        data = payload.get("data")
        if not isinstance(event_type, str) or not event_type.strip() or not isinstance(data, dict):
            raise BillingValidationError("Webhook payload missing required event or data fields.", provider=self.provider_name, code="invalid_payload")

        raw_event_id = payload.get("id") or data.get("id")
        if raw_event_id is None or str(raw_event_id).strip() == "":
            raise BillingValidationError("Webhook payload missing event identifier.", provider=self.provider_name, code="missing_event_id")

        sub_code = data.get("subscription_code")
        if not sub_code and isinstance(data.get("subscription"), dict):
            sub_code = data["subscription"].get("subscription_code")

        amount_minor = data.get("amount")
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
            amount_minor = None

        return {
            "provider": self.provider_name,
            "provider_event_id": str(raw_event_id).strip(),
            "event_type": event_type.strip(),
            "provider_reference": str(data["reference"]).strip() if data.get("reference") else None,
            "provider_subscription_id": str(sub_code).strip() if sub_code else None,
            "amount_minor": amount_minor,
            "currency": str(data.get("currency") or "").strip().upper() or None,
            "status": str(data.get("status") or "").strip().lower() or None,
        }
