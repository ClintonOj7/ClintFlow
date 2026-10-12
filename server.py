import http.cookies
import http.server
import json
import os
import re
import secrets
import sqlite3
import ssl
import sys
import urllib.error
import urllib.request

import db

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
                # Strip matching surrounding quotes if present
                if len(val) >= 2 and (
                    (val[0] == '"' and val[-1] == '"')
                    or (val[0] == "'" and val[-1] == "'")
                ):
                    val = val[1:-1]
                if key and (override or key not in os.environ):
                    os.environ[key] = val
    except Exception as e:
        print(f"[WARN] Error reading .env file: {e}", file=sys.stderr)


# Load environment variables on startup
load_env()

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"

def get_candidate_models():
    primary = os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b").strip()
    fallbacks = ["openai/gpt-oss-20b", "qwen/qwen3.8-27b", "groq/compound-mini", "openai/gpt-oss-120b", "llama-3.1-8b-instant"]
    models = [primary]
    for m in fallbacks:
        if m not in models:
            models.append(m)
    return models

LENGTH_MAP = {
    "short": "approximately 100 words",
    "medium": "approximately 300 words",
    "long": "approximately 600 words",
}

def create_ssl_context():
    """
    Creates an SSL context. Disables VERIFY_X509_STRICT on Windows to prevent
    'Basic Constraints of CA cert not marked critical' errors on corporate/OS root certs.
    """
    ctx = ssl.create_default_context()
    if hasattr(ssl, "VERIFY_X509_STRICT"):
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


def derive_conversation_title(content: str, max_length: int = 40) -> str:
    """
    Derives a clean, readable conversation title from an initial user message.
    Normalizes whitespace and truncates at word boundaries cleanly without extra AI requests.
    """
    if not content:
        return "New Chat"
    cleaned = " ".join(content.strip().split())
    if not cleaned:
        return "New Chat"
    if len(cleaned) <= max_length:
        return cleaned
    truncated = cleaned[:max_length].rsplit(" ", 1)[0]
    if len(truncated) < 10:
        truncated = cleaned[:max_length]
    return truncated.rstrip(".,;:-_ ") + "..."


def query_groq_chat(messages, max_tokens=1000):
    """
    Calls Groq Chat Completions API with candidate model failover.
    Returns (success: bool, result_or_error: str, status_code: int).
    """
    load_env(override=True)
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        return False, "Server configuration error: GROQ_API_KEY environment variable is not set.", 500

    candidate_models = get_candidate_models()
    ssl_ctx = create_ssl_context()

    last_error_code = 502
    last_error_msg = "None of the configured AI models are available on this Groq account."

    for model_name in candidate_models:
        groq_payload = json.dumps({
            "model": model_name,
            "max_tokens": max_tokens,
            "messages": messages
        }).encode("utf-8")

        req = urllib.request.Request(
            GROQ_API_URL,
            data=groq_payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 ClintFlow/1.0"
            },
            method="POST"
        )

        try:
            with urllib.request.urlopen(req, context=ssl_ctx, timeout=30) as resp:
                resp_data = resp.read().decode("utf-8")
                groq_json = json.loads(resp_data)

                choices = groq_json.get("choices", [])
                if choices and "message" in choices[0] and "content" in choices[0]["message"]:
                    return True, choices[0]["message"]["content"], 200
                else:
                    last_error_code = 502
                    last_error_msg = "Invalid response received from AI service."
                    continue

        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", errors="replace")
            print(f"[ERROR] Groq API ({model_name}) HTTP {e.code}: {error_body}", file=sys.stderr)

            if e.code == 404:
                continue

            err_msg = f"AI service error (HTTP {e.code}). Please try again later."
            if e.code == 401:
                err_msg = "Invalid Groq API Key. Please provide a valid GROQ_API_KEY in your .env file."
            elif e.code == 429:
                err_msg = "Rate limit reached on Groq API. Please wait a moment and try again."
            else:
                try:
                    err_json = json.loads(error_body)
                    if "error" in err_json and "message" in err_json["error"]:
                        err_msg = err_json["error"]["message"]
                except Exception:
                    pass

            return False, err_msg, e.code

        except urllib.error.URLError as e:
            print(f"[ERROR] Failed to reach Groq API: {e.reason}", file=sys.stderr)
            return False, "Network timeout or unable to reach AI service.", 504
        except Exception as e:
            print(f"[ERROR] Unexpected server exception: {e}", file=sys.stderr)
            return False, "An unexpected server error occurred.", 500

    return False, last_error_msg, last_error_code


# -------------------------------------------------------------------
# Request Handler
# -------------------------------------------------------------------
class ClintFlowHandler(http.server.SimpleHTTPRequestHandler):
    """
    HTTP Request Handler serving ClintFlow static frontend and
    handling secure server-side AI generation proxying.
    """

    def end_headers(self):
        # Basic security headers
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        super().end_headers()

    def do_GET(self):
        # Disallow access to database, environment, configuration, and source files
        clean_path = self.path.split("?")[0].split("#")[0]
        blocked_extensions = (
            ".db", ".db-journal", ".db-wal", ".db-shm",
            ".sqlite", ".sqlite3",
            ".env", ".py", ".gitignore", ".example", ".log"
        )
        if any(clean_path.lower().endswith(ext) for ext in blocked_extensions) or "/." in clean_path or clean_path.startswith("/__"):
            self.send_json_response(403, {"error": "Forbidden"})
            return

        # Authentication status endpoint
        if clean_path == "/api/auth/me":
            self.handle_auth_me()
            return

        # Document history list
        if clean_path == "/api/documents":
            self.handle_list_documents()
            return

        # Single document fetch: /api/documents/<id>
        if clean_path.startswith("/api/documents/"):
            self.handle_get_document(clean_path)
            return

        # Conversation history list (Phase 3B)
        if clean_path == "/api/conversations":
            self.handle_list_conversations()
            return

        # Single conversation fetch: /api/conversations/<id> (Phase 3B)
        if clean_path.startswith("/api/conversations/"):
            self.handle_get_conversation(clean_path)
            return

        # Serve TechStartup.html as root
        if self.path == "/" or self.path == "":
            self.path = "/TechStartup.html"
        return super().do_GET()

    def do_DELETE(self):
        clean_path = self.path.split("?")[0].split("#")[0]
        if clean_path.startswith("/api/documents/"):
            self.handle_delete_document(clean_path)
        elif clean_path.startswith("/api/conversations/"):
            self.handle_delete_conversation(clean_path)
        else:
            self.send_json_response(404, {"error": "Not Found"})


    def do_POST(self):
        clean_path = self.path.split("?")[0].split("#")[0]
        if clean_path == "/api/generate":
            self.handle_generate()
        elif clean_path == "/api/auth/signup":
            self.handle_signup()
        elif clean_path == "/api/auth/login":
            self.handle_login()
        elif clean_path == "/api/auth/logout":
            self.handle_logout()
        elif clean_path == "/api/conversations":
            self.handle_create_conversation()
        elif clean_path.startswith("/api/conversations/") and clean_path.rstrip("/").endswith("/messages"):
            self.handle_send_message(clean_path)
        else:
            self.send_json_response(404, {"error": "Not Found"})

    def send_json_response(self, status_code, payload, extra_headers=None):
        response_data = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(response_data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(response_data)

    def read_json_body(self):
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length <= 0:
                self.send_json_response(400, {"error": "Empty request body."})
                return None
            if content_length > 65536:  # 64KB max payload safety limit
                self.send_json_response(413, {"error": "Request body too large."})
                return None
            body = self.rfile.read(content_length).decode("utf-8")
            return json.loads(body)
        except (ValueError, json.JSONDecodeError):
            self.send_json_response(400, {"error": "Invalid JSON format."})
            return None

    def build_cookie_header(self, token, max_age=604800):
        secure_flag = "; Secure" if os.environ.get("COOKIE_SECURE", "false").lower() == "true" else ""
        return f"clintflow_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure_flag}"

    def get_session_token(self):
        cookie_header = self.headers.get("Cookie", "")
        if not cookie_header:
            return None
        try:
            cookie = http.cookies.SimpleCookie()
            cookie.load(cookie_header)
            if "clintflow_session" in cookie:
                return cookie["clintflow_session"].value
        except Exception:
            return None
        return None

    def get_authenticated_user(self):
        """
        Resolves authenticated user from validated server-side session.
        Never trusts client-supplied user_id.
        """
        token = self.get_session_token()
        if not token:
            return None
        return db.get_user_from_session(token)

    def handle_auth_me(self):
        auth_user = self.get_authenticated_user()
        if auth_user:
            self.send_json_response(200, {"authenticated": True, "user": auth_user})
        else:
            self.send_json_response(200, {"authenticated": False})

    def handle_signup(self):
        data = self.read_json_body()
        if data is None:
            return
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))

        email_regex = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$"
        if not email or len(email) > 254 or not re.match(email_regex, email):
            self.send_json_response(400, {"error": "A valid email address is required."})
            return

        if not password or len(password) < 8:
            self.send_json_response(400, {"error": "Password must be at least 8 characters long."})
            return
        if len(password) > 128:
            self.send_json_response(400, {"error": "Password cannot exceed 128 characters."})
            return

        pwd_hash = db.hash_password(password)
        try:
            user_id = db.create_user(email, pwd_hash)
        except sqlite3.IntegrityError:
            self.send_json_response(409, {"error": "An account with this email already exists."})
            return
        except Exception as e:
            print(f"[ERROR] Failed to create user: {e}", file=sys.stderr)
            self.send_json_response(500, {"error": "Failed to create account."})
            return

        token = secrets.token_urlsafe(32)
        db.create_session(token, user_id)
        cookie_str = self.build_cookie_header(token)

        self.send_json_response(201, {
            "message": "Account created successfully.",
            "user": {"id": user_id, "email": email}
        }, extra_headers={"Set-Cookie": cookie_str})

    def handle_login(self):
        data = self.read_json_body()
        if data is None:
            return
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))

        if not email or not password:
            self.send_json_response(400, {"error": "Both email and password are required."})
            return

        user = db.get_user_by_email(email)
        # Use constant-time hash verification and return generic error message
        # to prevent account enumeration / timing leakage
        if not user or not db.verify_password(password, user["password_hash"]):
            self.send_json_response(401, {"error": "Invalid email or password."})
            return

        token = secrets.token_urlsafe(32)
        db.create_session(token, user["id"])
        cookie_str = self.build_cookie_header(token)

        self.send_json_response(200, {
            "message": "Logged in successfully.",
            "user": {"id": user["id"], "email": user["email"]}
        }, extra_headers={"Set-Cookie": cookie_str})

    def handle_logout(self):
        token = self.get_session_token()
        if token:
            db.delete_session(token)

        clear_cookie = "clintflow_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
        self.send_json_response(200, {
            "message": "Logged out successfully."
        }, extra_headers={"Set-Cookie": clear_cookie})

    def _parse_document_id(self, path):
        """Extracts and validates the integer document ID from /api/documents/<id>."""
        try:
            raw = path.split("/api/documents/", 1)[1].split("/")[0]
            doc_id = int(raw)
            if doc_id <= 0:
                return None
            return doc_id
        except (IndexError, ValueError):
            return None

    def handle_list_documents(self):
        """GET /api/documents — returns metadata list for the authenticated user."""
        user = self.get_authenticated_user()
        if not user:
            self.send_json_response(401, {"error": "Authentication required."})
            return
        docs = db.list_user_documents_metadata(user["id"])
        self.send_json_response(200, {"documents": docs})

    def handle_get_document(self, path):
        """GET /api/documents/<id> — returns full document only if owned by the session user."""
        user = self.get_authenticated_user()
        if not user:
            self.send_json_response(401, {"error": "Authentication required."})
            return
        doc_id = self._parse_document_id(path)
        if doc_id is None:
            self.send_json_response(400, {"error": "Invalid document ID."})
            return
        doc = db.get_user_document(doc_id, user["id"])
        if doc is None:
            # Return 404 rather than 403 so we don't reveal whether the document exists
            self.send_json_response(404, {"error": "Document not found."})
            return
        self.send_json_response(200, {"document": doc})

    def handle_delete_document(self, path):
        """DELETE /api/documents/<id> — deletes document only if owned by the session user."""
        user = self.get_authenticated_user()
        if not user:
            self.send_json_response(401, {"error": "Authentication required."})
            return
        doc_id = self._parse_document_id(path)
        if doc_id is None:
            self.send_json_response(400, {"error": "Invalid document ID."})
            return
        deleted = db.delete_user_document(doc_id, user["id"])
        if not deleted:
            self.send_json_response(404, {"error": "Document not found."})
            return
        self.send_json_response(200, {"message": "Document deleted successfully."})

    def _parse_conversation_id(self, path, expected_suffix=""):
        """
        Extracts and validates the integer conversation ID from
        /api/conversations/<id> or /api/conversations/<id>/<expected_suffix>.
        """
        try:
            parts = [p for p in path.split("/api/conversations/", 1)[1].split("/") if p]
            if expected_suffix:
                if len(parts) != 2 or parts[1] != expected_suffix:
                    return None
            else:
                if len(parts) != 1:
                    return None
            conv_id = int(parts[0])
            if conv_id <= 0:
                return None
            return conv_id
        except (IndexError, ValueError):
            return None

    def handle_list_conversations(self):
        """GET /api/conversations — returns conversation metadata list for authenticated user."""
        user = self.get_authenticated_user()
        if not user:
            self.send_json_response(401, {"error": "Authentication required."})
            return
        convs = db.list_user_conversations(user["id"])
        self.send_json_response(200, {"conversations": convs})

    def handle_create_conversation(self):
        """POST /api/conversations — creates a new conversation for authenticated user."""
        user = self.get_authenticated_user()
        if not user:
            self.send_json_response(401, {"error": "Authentication required."})
            return
        content_length = int(self.headers.get("Content-Length", 0))
        title = "New Chat"
        if content_length > 0:
            data = self.read_json_body()
            if data is None:
                return
            custom_title = str(data.get("title", "")).strip()
            if custom_title:
                title = custom_title[:80]
        conv_id = db.create_conversation(user["id"], title=title)
        conv = db.get_user_conversation(conv_id, user["id"])
        self.send_json_response(201, {"conversation": conv})

    def handle_get_conversation(self, path):
        """GET /api/conversations/<id> — returns conversation metadata and chronological messages."""
        user = self.get_authenticated_user()
        if not user:
            self.send_json_response(401, {"error": "Authentication required."})
            return
        conv_id = self._parse_conversation_id(path, expected_suffix="")
        if conv_id is None:
            self.send_json_response(400, {"error": "Invalid conversation ID."})
            return
        conv = db.get_user_conversation(conv_id, user["id"])
        if conv is None:
            self.send_json_response(404, {"error": "Conversation not found."})
            return
        msgs = db.get_conversation_messages(conv_id, user["id"])
        self.send_json_response(200, {
            "conversation": conv,
            "messages": msgs if msgs is not None else []
        })

    def handle_delete_conversation(self, path):
        """DELETE /api/conversations/<id> — deletes conversation and cascaded messages."""
        user = self.get_authenticated_user()
        if not user:
            self.send_json_response(401, {"error": "Authentication required."})
            return
        conv_id = self._parse_conversation_id(path, expected_suffix="")
        if conv_id is None:
            self.send_json_response(400, {"error": "Invalid conversation ID."})
            return
        deleted = db.delete_user_conversation(conv_id, user["id"])
        if not deleted:
            self.send_json_response(404, {"error": "Conversation not found."})
            return
        self.send_json_response(200, {"message": "Conversation deleted successfully."})

    def handle_send_message(self, path):
        """
        POST /api/conversations/<id>/messages
        Appends user message, calls Groq with multi-turn history, saves and returns assistant message.
        """
        user = self.get_authenticated_user()
        if not user:
            self.send_json_response(401, {"error": "Authentication required."})
            return

        conv_id = self._parse_conversation_id(path, expected_suffix="messages")
        if conv_id is None:
            self.send_json_response(400, {"error": "Invalid conversation ID."})
            return

        conv = db.get_user_conversation(conv_id, user["id"])
        if conv is None:
            self.send_json_response(404, {"error": "Conversation not found."})
            return

        data = self.read_json_body()
        if data is None:
            return

        content = str(data.get("content", "")).strip()
        if not content:
            self.send_json_response(400, {"error": "Message content cannot be empty."})
            return
        if len(content) > 4000:
            self.send_json_response(400, {"error": "Message content exceeds maximum allowed limit of 4000 characters."})
            return

        # 1. Store user message in DB
        user_msg_id = db.add_message(conv_id, "user", content)

        # 2. Update title if it is still the initial "New Chat"
        if conv["title"] == "New Chat":
            new_title = derive_conversation_title(content)
            db.update_conversation_title(conv_id, user["id"], new_title)
            conv["title"] = new_title

        # 3. Retrieve conversation history for context (up to most recent 20 messages)
        all_messages = db.get_conversation_messages(conv_id, user["id"]) or []
        context_messages = all_messages[-20:] if len(all_messages) > 20 else all_messages

        groq_messages = [
            {"role": m["role"], "content": m["content"]}
            for m in context_messages
            if m["role"] in ("user", "assistant", "system")
        ]

        # 4. Call Groq AI pipeline
        success, ai_response, status_code = query_groq_chat(groq_messages, max_tokens=1000)

        if not success:
            # Preserve user's stored message; do not save fake assistant response
            self.send_json_response(status_code, {"error": ai_response})
            return

        # 5. Store assistant response in DB
        assistant_msg_id = db.add_message(conv_id, "assistant", ai_response)

        # 6. Record usage
        try:
            words = len(ai_response.split())
            db.create_usage_record(action="chat_message", amount=words, user_id=user["id"])
        except Exception as db_err:
            print(f"[WARN] Failed to record chat usage: {db_err}", file=sys.stderr)

        # 7. Refresh conversation metadata and respond
        updated_conv = db.get_user_conversation(conv_id, user["id"])
        self.send_json_response(200, {
            "message": {
                "id": assistant_msg_id,
                "conversation_id": conv_id,
                "role": "assistant",
                "content": ai_response,
                "created_at": updated_conv["updated_at"]
            },
            "conversation": updated_conv
        })

    def handle_generate(self):
        # Check environment variable; re-read .env to allow hot reload
        load_env(override=True)
        api_key = os.environ.get("GROQ_API_KEY", "").strip()
        if not api_key:
            self.send_json_response(500, {
                "error": "Server configuration error: GROQ_API_KEY environment variable is not set."
            })
            return

        # Read and parse JSON request body
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length <= 0:
                self.send_json_response(400, {"error": "Empty request body."})
                return
            if content_length > 65536:  # 64KB max payload safety limit
                self.send_json_response(413, {"error": "Request body too large."})
                return

            body = self.rfile.read(content_length).decode("utf-8")
            data = json.loads(body)
        except (ValueError, json.JSONDecodeError):
            self.send_json_response(400, {"error": "Invalid JSON format."})
            return

        prompt = str(data.get("prompt", "")).strip()
        if not prompt:
            self.send_json_response(400, {"error": "Prompt cannot be empty."})
            return

        content_type = str(data.get("contentType", "blog")).strip()
        tone_type = str(data.get("toneType", "professional")).strip()
        length_type = str(data.get("lengthType", "medium")).strip()
        language_type = str(data.get("languageType", "English")).strip()
        seo_boost = bool(data.get("seoBoost", False))

        length_desc = LENGTH_MAP.get(length_type, "approximately 300 words")

        # Correct spacing and punctuation in prompt construction
        user_message = (
            f"Write a {content_type} about: {prompt} in {language_type}. "
            f"Use a {tone_type} writing style. Make it {length_desc}."
        )

        if seo_boost:
            user_message += (
                " Optimize this content for SEO by naturally including "
                "the main keyword multiple times and using SEO best practices."
            )

        groq_messages = [{"role": "user", "content": user_message}]
        success, result_content, status_code = query_groq_chat(groq_messages, max_tokens=1000)

        if success:
            # Safely record document and usage in database linked to authenticated user (if any)
            try:
                auth_user = self.get_authenticated_user()
                user_id = auth_user["id"] if auth_user else None
                doc_title = prompt[:80] + ("..." if len(prompt) > 80 else "")
                db.create_document(title=doc_title, content=result_content, user_id=user_id)
                words = len(result_content.split())
                db.create_usage_record(action=f"generate_{content_type}", amount=words, user_id=user_id)
            except Exception as db_err:
                print(f"[WARN] Failed to record generation in database: {db_err}", file=sys.stderr)

            self.send_json_response(200, {"content": result_content})
        else:
            self.send_json_response(status_code, {"error": result_content})


# -------------------------------------------------------------------
# Server Runner
# -------------------------------------------------------------------
def run():
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "127.0.0.1")
    
    # Change working directory to this script's directory for proper static file serving
    base_dir = os.path.dirname(os.path.abspath(__file__))
    os.chdir(base_dir)

    # Initialize SQLite database automatically
    try:
        db.init_db()
        print(f"[INFO] Database initialized at: {db.get_db_path()}")
    except Exception as e:
        print(f"[ERROR] Failed to initialize database: {e}", file=sys.stderr)

    server_address = (host, port)
    httpd = http.server.ThreadingHTTPServer(server_address, ClintFlowHandler)
    print(f"[INFO] ClintFlow backend server running at http://{host}:{port}/")
    print(f"[INFO] Serving frontend from: {base_dir}")
    print("[INFO] Press Ctrl+C to stop.")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down ClintFlow server.")
        httpd.server_close()


if __name__ == "__main__":
    run()
