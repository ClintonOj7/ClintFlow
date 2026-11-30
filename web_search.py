"""
ClintFlow Web Intelligence Module (Phase 4 / Stage 4A)

Provides a clean, isolated search provider integration using Python's standard library.
Connects to Tavily Search API (https://api.tavily.com/search) to retrieve grounded,
LLM-optimized web results without external dependencies.
"""

import json
import os
import re
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RESULTS = 5
MAX_ALLOWED_RESULTS = 20
MAX_QUERY_LENGTH = 400


# -------------------------------------------------------------------
# Environment Loader (Python Standard Library Only)
# -------------------------------------------------------------------
def load_env(filepath=None, override=False):
    """
    Load key-value pairs from a .env file into os.environ.
    Uses Python standard library only.
    """
    if filepath is None:
        filepath = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

    if not os.path.isfile(filepath):
        return

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and (
                    (val[0] == '"' and val[-1] == '"')
                    or (val[0] == "'" and val[-1] == "'")
                ):
                    val = val[1:-1]
                if key and (override or key not in os.environ):
                    os.environ[key] = val
    except Exception:
        pass


# Load environment variables on startup
load_env()


def create_ssl_context():
    """
    Creates an SSL context. Disables VERIFY_X509_STRICT on Windows to prevent
    certificate authority issues on enterprise/OS root certs.
    """
    ctx = ssl.create_default_context()
    if hasattr(ssl, "VERIFY_X509_STRICT"):
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


def sanitize_text(text: str, secret_to_redact: str = None) -> str:
    """
    Sanitizes string outputs to ensure no secrets or API keys are leaked in logs or error messages.
    """
    if not text:
        return ""
    cleaned = str(text)
    if secret_to_redact and len(secret_to_redact) >= 4:
        cleaned = cleaned.replace(secret_to_redact, "[REDACTED]")
    # Redact common key patterns like tvly-...
    cleaned = re.sub(r"tvly-[a-zA-Z0-9_-]+", "[REDACTED_API_KEY]", cleaned)
    return cleaned


def is_valid_http_url(url: str) -> bool:
    """
    Validates that a URL strictly uses http or https scheme and has a valid netloc.
    Rejects dangerous or unexpected schemes (javascript:, data:, file:, etc.).
    """
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def validate_query(query) -> tuple[bool, str]:
    """
    Validates query type, content, and length.
    Returns (is_valid: bool, error_message_or_cleaned_query: str).
    """
    if query is None or not isinstance(query, str):
        return False, "Search query must be a string."

    cleaned = " ".join(query.strip().split())
    if not cleaned:
        return False, "Search query cannot be empty."

    if len(cleaned) > MAX_QUERY_LENGTH:
        return False, f"Search query exceeds maximum allowed length of {MAX_QUERY_LENGTH} characters."

    return True, cleaned


def search_tavily(
    query: str,
    max_results: int = DEFAULT_MAX_RESULTS,
    api_key: str = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    search_depth: str = "basic",
) -> dict:
    """
    Executes a web search via the Tavily Search API.

    Args:
        query: Search query string (1-400 chars).
        max_results: Maximum number of results to return (clamped between 1 and 20).
        api_key: Optional API key override. If not provided, reads TAVILY_API_KEY from environment.
        timeout: Request timeout in seconds.
        search_depth: "basic" (1 credit) or "advanced" (2 credits). Default is "basic".

    Returns:
        Structured dictionary:
        {
            "success": bool,
            "query": str,
            "results": list[dict(title, url, snippet)],
            "error": str or None,
            "status_code": int
        }
    """
    # 1. Validate query
    is_valid, query_or_error = validate_query(query)
    if not is_valid:
        return {
            "success": False,
            "query": str(query) if query is not None else "",
            "results": [],
            "error": query_or_error,
            "status_code": 400,
        }
    cleaned_query = query_or_error

    # 2. Validate / clamp max_results
    if not isinstance(max_results, int) or max_results < 1:
        clamped_max_results = DEFAULT_MAX_RESULTS
    else:
        clamped_max_results = min(max_results, MAX_ALLOWED_RESULTS)

    # 3. Resolve API key securely
    effective_api_key = (api_key or "").strip()
    if not effective_api_key:
        effective_api_key = os.environ.get("TAVILY_API_KEY", "").strip()

    if not effective_api_key:
        return {
            "success": False,
            "query": cleaned_query,
            "results": [],
            "error": "Search service configuration error: TAVILY_API_KEY environment variable is not set.",
            "status_code": 500,
        }

    # 4. Construct payload and headers
    payload = {
        "query": cleaned_query,
        "search_depth": "advanced" if search_depth == "advanced" else "basic",
        "max_results": clamped_max_results,
        "include_answer": False,
        "include_raw_content": False,
    }
    payload_bytes = json.dumps(payload).encode("utf-8")

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {effective_api_key}",
        "User-Agent": "ClintFlow-WebIntelligence/1.0",
    }

    req = urllib.request.Request(
        TAVILY_SEARCH_URL,
        data=payload_bytes,
        headers=headers,
        method="POST",
    )

    ssl_ctx = create_ssl_context()

    # 5. Dispatch request with comprehensive error handling
    try:
        with urllib.request.urlopen(req, context=ssl_ctx, timeout=timeout) as resp:
            resp_bytes = resp.read()
            resp_text = resp_bytes.decode("utf-8", errors="replace")

            try:
                data = json.loads(resp_text)
            except (ValueError, json.JSONDecodeError):
                return {
                    "success": False,
                    "query": cleaned_query,
                    "results": [],
                    "error": "Invalid response received from web search service (malformed JSON).",
                    "status_code": 502,
                }

            if not isinstance(data, dict) or "results" not in data or not isinstance(data["results"], list):
                return {
                    "success": False,
                    "query": cleaned_query,
                    "results": [],
                    "error": "Unexpected response structure from web search service.",
                    "status_code": 502,
                }

            normalized_results = []
            for item in data["results"]:
                if not isinstance(item, dict):
                    continue

                raw_url = str(item.get("url", "")).strip()
                if not is_valid_http_url(raw_url):
                    # Reject javascript:, data:, or malformed schemes
                    continue

                title = str(item.get("title", "")).strip() or "Untitled Source"
                snippet = str(item.get("content", "")).strip()

                normalized_results.append({
                    "title": title,
                    "url": raw_url,
                    "snippet": snippet,
                })

                if len(normalized_results) >= clamped_max_results:
                    break

            return {
                "success": True,
                "query": cleaned_query,
                "results": normalized_results,
                "error": None,
                "status_code": 200,
            }

    except urllib.error.HTTPError as e:
        error_body = ""
        try:
            error_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        finally:
            try:
                e.close()
            except Exception:
                pass

        sanitized_body = sanitize_text(error_body, effective_api_key)

        if e.code in (401, 403):
            err_msg = "Invalid or unauthorized Tavily API key."
        elif e.code == 429:
            err_msg = "Tavily search rate limit reached. Please wait a moment and try again."
        elif e.code >= 500:
            err_msg = f"Tavily search service error (HTTP {e.code}). Please try again later."
        else:
            # Attempt to extract error description from JSON if available
            err_msg = f"Web search request failed (HTTP {e.code})."
            try:
                err_json = json.loads(sanitized_body)
                if isinstance(err_json, dict):
                    if "error" in err_json:
                        err_msg = str(err_json["error"])
                    elif "message" in err_json:
                        err_msg = str(err_json["message"])
                    elif "detail" in err_json:
                        err_msg = str(err_json["detail"])
            except Exception:
                pass

        return {
            "success": False,
            "query": cleaned_query,
            "results": [],
            "error": sanitize_text(err_msg, effective_api_key),
            "status_code": e.code,
        }

    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        is_timeout = False
        if isinstance(e, (socket.timeout, TimeoutError)):
            is_timeout = True
        elif isinstance(e, urllib.error.URLError):
            reason_str = str(getattr(e, "reason", "")).lower()
            if "timed out" in reason_str or "timeout" in reason_str or isinstance(e.reason, socket.timeout):
                is_timeout = True

        if is_timeout:
            msg = "Web search request timed out."
        else:
            msg = "Unable to reach web search service. Please check network connection."

        return {
            "success": False,
            "query": cleaned_query,
            "results": [],
            "error": msg,
            "status_code": 504,
        }

    except Exception as e:
        err_text = sanitize_text(str(e), effective_api_key)
        return {
            "success": False,
            "query": cleaned_query,
            "results": [],
            "error": f"An unexpected error occurred during web search: {err_text}",
            "status_code": 500,
        }


def search_web(query: str, max_results: int = DEFAULT_MAX_RESULTS, api_key: str = None) -> dict:
    """
    High-level entry point for web search.
    Delegates to the configured search provider (Tavily).
    """
    return search_tavily(query=query, max_results=max_results, api_key=api_key)


if __name__ == "__main__":
    # Safe CLI smoke test (only if API key is in environment)
    test_query = sys.argv[1] if len(sys.argv) > 1 else "latest AI developments"
    print(f"[INFO] Running search for: {test_query}")
    res = search_web(test_query, max_results=3)
    print(json.dumps(res, indent=2))
