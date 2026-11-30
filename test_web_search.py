"""
Automated Test Suite for ClintFlow Web Intelligence Module (Phase 4 / Stage 4A)

Covers:
  - Successful responses & data normalization
  - Empty search results
  - Query validation (type, empty, whitespace, length limits)
  - Missing API key detection
  - HTTP 401 / 403 invalid API key handling
  - HTTP 429 rate-limit handling
  - Network timeouts (socket.timeout & URLError)
  - Malformed JSON responses
  - Unexpected response structures
  - Unsafe URL scheme rejection (javascript:, data:, file:, etc.)
  - Result-count limits (clamping & truncation)
  - API key redaction in error messages and exceptions

NOTE: Uses unittest.mock to mock all HTTP interactions.
Zero external network calls or search credits consumed.
"""

import io
import json
import os
import socket
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

import web_search


class MockHTTPResponse:
    def __init__(self, body_bytes: bytes, status: int = 200):
        self._body_bytes = body_bytes
        self.status = status

    def read(self):
        return self._body_bytes

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass


class TestWebSearch(unittest.TestCase):
    def setUp(self):
        self.fake_api_key = "tvly-TEST-KEY-1234567890abcdef"

    # -----------------------------------------------------------------
    # 1. Successful Responses
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_successful_search_response(self, mock_urlopen):
        raw_response = {
            "query": "artificial intelligence",
            "results": [
                {
                    "title": "AI Overview",
                    "url": "https://example.com/ai-overview",
                    "content": "A comprehensive overview of artificial intelligence.",
                    "score": 0.95,
                },
                {
                    "title": "Machine Learning News",
                    "url": "https://tech.example.org/ml-news",
                    "content": "Recent updates in machine learning models and training.",
                    "score": 0.88,
                },
            ],
            "response_time": 0.82,
        }
        mock_urlopen.return_value = MockHTTPResponse(json.dumps(raw_response).encode("utf-8"), 200)

        res = web_search.search_web("artificial intelligence", max_results=5, api_key=self.fake_api_key)

        self.assertTrue(res["success"])
        self.assertEqual(res["status_code"], 200)
        self.assertIsNone(res["error"])
        self.assertEqual(len(res["results"]), 2)

        first = res["results"][0]
        self.assertEqual(first["title"], "AI Overview")
        self.assertEqual(first["url"], "https://example.com/ai-overview")
        self.assertEqual(first["snippet"], "A comprehensive overview of artificial intelligence.")

    # -----------------------------------------------------------------
    # 2. Empty Results
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_empty_results(self, mock_urlopen):
        raw_response = {"query": "xyznonexistentquery999", "results": []}
        mock_urlopen.return_value = MockHTTPResponse(json.dumps(raw_response).encode("utf-8"), 200)

        res = web_search.search_web("xyznonexistentquery999", api_key=self.fake_api_key)

        self.assertTrue(res["success"])
        self.assertEqual(res["status_code"], 200)
        self.assertEqual(res["results"], [])
        self.assertIsNone(res["error"])

    # -----------------------------------------------------------------
    # 3. Invalid Queries
    # -----------------------------------------------------------------
    def test_query_none(self):
        res = web_search.search_web(None, api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 400)
        self.assertIn("string", res["error"].lower())

    def test_query_non_string_types(self):
        for bad_query in [123, 45.67, ["test"], {"query": "test"}, True]:
            res = web_search.search_web(bad_query, api_key=self.fake_api_key)
            self.assertFalse(res["success"])
            self.assertEqual(res["status_code"], 400)
            self.assertIn("string", res["error"].lower())

    def test_query_empty_string(self):
        res = web_search.search_web("", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 400)
        self.assertIn("cannot be empty", res["error"].lower())

    def test_query_whitespace_only(self):
        res = web_search.search_web("   \t\n   ", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 400)
        self.assertIn("cannot be empty", res["error"].lower())

    def test_query_exceeds_maximum_length(self):
        long_query = "word " * 100  # 500 characters
        res = web_search.search_web(long_query, api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 400)
        self.assertIn("exceeds maximum allowed length", res["error"].lower())

    # -----------------------------------------------------------------
    # 4. Missing API Key
    # -----------------------------------------------------------------
    def test_missing_api_key(self):
        with patch.dict(os.environ, {}, clear=True):
            # Ensure TAVILY_API_KEY is not in env and not passed
            res = web_search.search_web("test query", api_key=None)
            self.assertFalse(res["success"])
            self.assertEqual(res["status_code"], 500)
            self.assertIn("TAVILY_API_KEY", res["error"])
            self.assertIn("not set", res["error"].lower())

    # -----------------------------------------------------------------
    # 5. Invalid API Key Responses (HTTP 401 & 403)
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_invalid_api_key_401(self, mock_urlopen):
        error_body = json.dumps({"detail": "Invalid API key"}).encode("utf-8")
        err = urllib.error.HTTPError(
            url=web_search.TAVILY_SEARCH_URL,
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=io.BytesIO(error_body),
        )
        mock_urlopen.side_effect = err

        res = web_search.search_web("valid query", api_key="invalid-key")
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 401)
        self.assertIn("unauthorized", res["error"].lower())
        self.assertNotIn("invalid-key", res["error"])

    @patch("urllib.request.urlopen")
    def test_forbidden_api_key_403(self, mock_urlopen):
        error_body = b'{"detail": "Forbidden"}'
        err = urllib.error.HTTPError(
            url=web_search.TAVILY_SEARCH_URL,
            code=403,
            msg="Forbidden",
            hdrs={},
            fp=io.BytesIO(error_body),
        )
        mock_urlopen.side_effect = err

        res = web_search.search_web("valid query", api_key="forbidden-key")
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 403)
        self.assertIn("unauthorized", res["error"].lower())

    # -----------------------------------------------------------------
    # 6. Rate-Limit Responses (HTTP 429)
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_rate_limit_429(self, mock_urlopen):
        error_body = json.dumps({"detail": "Too Many Requests. Rate limit exceeded."}).encode("utf-8")
        err = urllib.error.HTTPError(
            url=web_search.TAVILY_SEARCH_URL,
            code=429,
            msg="Too Many Requests",
            hdrs={"Retry-After": "10"},
            fp=io.BytesIO(error_body),
        )
        mock_urlopen.side_effect = err

        res = web_search.search_web("valid query", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 429)
        self.assertIn("rate limit reached", res["error"].lower())

    # -----------------------------------------------------------------
    # 7. Network Timeouts
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_timeout_via_socket_timeout(self, mock_urlopen):
        mock_urlopen.side_effect = socket.timeout("The read operation timed out")

        res = web_search.search_web("query", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 504)
        self.assertIn("timed out", res["error"].lower())

    @patch("urllib.request.urlopen")
    def test_timeout_via_urlerror(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.URLError(socket.timeout("connection timed out"))

        res = web_search.search_web("query", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 504)
        self.assertIn("timed out", res["error"].lower())

    @patch("urllib.request.urlopen")
    def test_network_connection_failure(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.URLError("[Errno 11001] getaddrinfo failed")

        res = web_search.search_web("query", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 504)
        self.assertIn("unable to reach", res["error"].lower())

    # -----------------------------------------------------------------
    # 8. Malformed JSON
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_malformed_json_response(self, mock_urlopen):
        bad_bytes = b"<html><head><title>502 Bad Gateway</title></head><body>Bad Gateway</body></html>"
        mock_urlopen.return_value = MockHTTPResponse(bad_bytes, 200)

        res = web_search.search_web("valid query", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 502)
        self.assertIn("malformed json", res["error"].lower())

    # -----------------------------------------------------------------
    # 9. Unexpected Response Structures
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_unexpected_response_not_a_dict(self, mock_urlopen):
        mock_urlopen.return_value = MockHTTPResponse(b'["unexpected", "list", "response"]', 200)

        res = web_search.search_web("valid query", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 502)
        self.assertIn("unexpected response structure", res["error"].lower())

    @patch("urllib.request.urlopen")
    def test_unexpected_response_missing_results_key(self, mock_urlopen):
        mock_urlopen.return_value = MockHTTPResponse(b'{"query": "test", "status": "ok"}', 200)

        res = web_search.search_web("valid query", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 502)
        self.assertIn("unexpected response structure", res["error"].lower())

    @patch("urllib.request.urlopen")
    def test_unexpected_response_results_not_a_list(self, mock_urlopen):
        mock_urlopen.return_value = MockHTTPResponse(b'{"query": "test", "results": "not-a-list"}', 200)

        res = web_search.search_web("valid query", api_key=self.fake_api_key)
        self.assertFalse(res["success"])
        self.assertEqual(res["status_code"], 502)
        self.assertIn("unexpected response structure", res["error"].lower())

    # -----------------------------------------------------------------
    # 10. Rejection of Unsafe URL Schemes
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_rejection_of_unsafe_url_schemes(self, mock_urlopen):
        raw_response = {
            "query": "security test",
            "results": [
                {
                    "title": "Malicious Javascript URL",
                    "url": "javascript:alert(document.cookie)",
                    "content": "Malicious payload snippet",
                },
                {
                    "title": "Data URI Scheme",
                    "url": "data:text/html,<script>alert(1)</script>",
                    "content": "Data URI snippet",
                },
                {
                    "title": "File URI Scheme",
                    "url": "file:///C:/Windows/system32/cmd.exe",
                    "content": "File protocol snippet",
                },
                {
                    "title": "FTP URI Scheme",
                    "url": "ftp://ftp.example.com/file.zip",
                    "content": "FTP protocol snippet",
                },
                {
                    "title": "Empty URL",
                    "url": "",
                    "content": "Missing URL snippet",
                },
                {
                    "title": "Valid HTTPS Source",
                    "url": "https://secure.example.com/valid-article",
                    "content": "Legitimate secure article snippet.",
                },
                {
                    "title": "Valid HTTP Source",
                    "url": "http://info.example.org/doc",
                    "content": "Legitimate http article snippet.",
                },
            ],
        }
        mock_urlopen.return_value = MockHTTPResponse(json.dumps(raw_response).encode("utf-8"), 200)

        res = web_search.search_web("security test", max_results=10, api_key=self.fake_api_key)

        self.assertTrue(res["success"])
        # All 5 dangerous/invalid URLs must be filtered out; only 2 legitimate http/https URLs preserved
        self.assertEqual(len(res["results"]), 2)
        urls = [r["url"] for r in res["results"]]
        self.assertIn("https://secure.example.com/valid-article", urls)
        self.assertIn("http://info.example.org/doc", urls)
        for bad_scheme in ["javascript:", "data:", "file:", "ftp:"]:
            self.assertFalse(any(bad_scheme in u for u in urls))

    # -----------------------------------------------------------------
    # 11. Result-Count Limits
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_result_count_limiting(self, mock_urlopen):
        raw_results = [
            {"title": f"Result {i}", "url": f"https://example.com/page{i}", "content": f"Snippet {i}"}
            for i in range(10)
        ]
        mock_urlopen.return_value = MockHTTPResponse(json.dumps({"results": raw_results}).encode("utf-8"), 200)

        res = web_search.search_web("test query", max_results=3, api_key=self.fake_api_key)

        self.assertTrue(res["success"])
        self.assertEqual(len(res["results"]), 3)
        self.assertEqual(res["results"][0]["title"], "Result 0")
        self.assertEqual(res["results"][2]["title"], "Result 2")

    # -----------------------------------------------------------------
    # 12. Security: Never Expose API Key in Returned Errors
    # -----------------------------------------------------------------
    @patch("urllib.request.urlopen")
    def test_api_key_redaction_in_error_message(self, mock_urlopen):
        secret_key = "tvly-SUPER-SECRET-TOKEN-DO-NOT-LEAK-XYZ"
        # Simulate a server error body that echoes back the token
        error_body = f'{{"detail": "Authentication failed for token {secret_key}"}}'.encode("utf-8")
        err = urllib.error.HTTPError(
            url=web_search.TAVILY_SEARCH_URL,
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=io.BytesIO(error_body),
        )
        mock_urlopen.side_effect = err

        res = web_search.search_web("query", api_key=secret_key)
        self.assertFalse(res["success"])
        self.assertNotIn(secret_key, res["error"])
        self.assertNotIn("SUPER-SECRET-TOKEN", res["error"])

    @patch("urllib.request.urlopen")
    def test_api_key_redaction_in_unexpected_exception(self, mock_urlopen):
        secret_key = "tvly-SECRET-KEY-FOR-EXCEPTION-CHECK"
        mock_urlopen.side_effect = RuntimeError(f"Connection failed with token {secret_key}")

        res = web_search.search_web("query", api_key=secret_key)
        self.assertFalse(res["success"])
        self.assertNotIn(secret_key, res["error"])


if __name__ == "__main__":
    unittest.main()
