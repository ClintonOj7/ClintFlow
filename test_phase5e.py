import os
import unittest
import json
import http.client
import tempfile
import threading
import http.server
from unittest.mock import patch
import server as srv
from server import ClintFlowHandler
import db
import file_storage

HTML_PATH = os.path.join(os.path.dirname(__file__), "TechStartup.html")
CSS_PATH = os.path.join(os.path.dirname(__file__), "TechStartup.css")
JS_PATH = os.path.join(os.path.dirname(__file__), "script.js")


class TestStage5EFrontendMarkup(unittest.TestCase):
    """Test HTML and CSS static structure for Stage 5E."""

    def setUp(self):
        with open(HTML_PATH, "r", encoding="utf-8") as f:
            self.html = f.read()
        with open(CSS_PATH, "r", encoding="utf-8") as f:
            self.css = f.read()
        with open(JS_PATH, "r", encoding="utf-8") as f:
            self.js = f.read()

    def test_html_paperclip_button_present(self):
        self.assertIn('id="attach-file-btn"', self.html)
        self.assertIn('Attach document', self.html)
        self.assertIn('id="file-upload-input"', self.html)
        self.assertIn('accept=".pdf,.txt,.md,.markdown,.csv,.json"', self.html)

    def test_html_attachment_tray_present(self):
        self.assertIn('id="attachment-tray"', self.html)
        self.assertIn('id="attachment-chips-wrap"', self.html)

    def test_html_drag_and_drop_overlay_present(self):
        self.assertIn('id="chat-drop-overlay"', self.html)
        self.assertIn('Drop documents here', self.html)

    def test_html_files_drawer_present(self):
        self.assertIn('id="files-drawer"', self.html)
        self.assertIn('id="drawer-files-list"', self.html)
        self.assertIn('id="header-files-btn"', self.html)
        self.assertIn('id="conv-files-badge"', self.html)

    def test_css_attachment_chip_styles(self):
        self.assertIn('.attachment-tray', self.css)
        self.assertIn('.attachment-chip', self.css)
        self.assertIn('.chip-remove-btn', self.css)
        self.assertIn('.attachment-chip.uploading', self.css)
        self.assertIn('.attachment-chip.failed', self.css)

    def test_css_document_source_cards_styles(self):
        self.assertIn('.chat-doc-sources-section', self.css)
        self.assertIn('.chat-doc-sources-grid', self.css)
        self.assertIn('.doc-source-card', self.css)
        self.assertIn('.doc-page-badge', self.css)
        self.assertIn('.doc-source-excerpt', self.css)

    def test_css_drag_drop_overlay_styles(self):
        self.assertIn('.chat-drop-overlay', self.css)
        self.assertIn('.drop-overlay-content', self.css)

    def test_css_light_mode_support(self):
        self.assertIn('body.light-mode .attachment-chip', self.css)
        self.assertIn('body.light-mode .doc-source-card', self.css)
        self.assertIn('body.light-mode .files-drawer', self.css)

    def test_js_core_functions_present(self):
        self.assertIn('function uploadFileToCurrentConversation(', self.js)
        self.assertIn('function renderAttachmentTray(', self.js)
        self.assertIn('function renderDocumentSourceCards(', self.js)
        self.assertIn('function setupDragAndDrop(', self.js)
        self.assertIn('function toggleFilesDrawer(', self.js)
        self.assertIn('function renderDrawerFilesList(', self.js)
        self.assertIn('function deleteConversationFile(', self.js)
        self.assertIn('function detachFileFromTurn(', self.js)

    def test_js_file_ids_in_message_payload(self):
        self.assertIn('requestPayload.file_ids = readyFileIds;', self.js)
        self.assertIn('activeAttachedFiles = [];', self.js)

    def test_js_remediation_fixes_present(self):
        # Fix 2: Clear stale conversationFiles and await fetchConversationFiles before renderMessages
        self.assertIn('await fetchConversationFiles(id);', self.js)
        # Fix 3: Remove optimistic user bubble and restore input on failure
        self.assertIn('optimisticUserTurn.remove();', self.js)
        # Fix 4: Close and clear files drawer on logout
        self.assertIn('toggleFilesDrawer(false);', self.js)
        # Fix 5: Deleted historical attachment fallback
        self.assertIn('Removed file #', self.js)


class TestStage5EEndToEndFlow(unittest.TestCase):
    """Integration test verifying Stage 5E frontend-backend integration flows."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test.db")
        self.uploads_dir = os.path.join(self.temp_dir, "uploads")
        os.makedirs(self.uploads_dir, exist_ok=True)

        self._orig_db_path = db.DEFAULT_DB_PATH
        self._orig_upload_dir = file_storage.DEFAULT_UPLOAD_DIR
        self._orig_srv_upload_dir = srv._file_storage.DEFAULT_UPLOAD_DIR
        db.DEFAULT_DB_PATH = self.db_path
        file_storage.DEFAULT_UPLOAD_DIR = self.uploads_dir
        srv._file_storage.DEFAULT_UPLOAD_DIR = self.uploads_dir
        db.init_db(self.db_path)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ClintFlowHandler)
        self.port = self.server.server_address[1]
        self.server_thread = threading.Thread(target=self.server.serve_forever)
        self.server_thread.daemon = True
        self.server_thread.start()

        # Signup test user
        status, data, set_cookie = self._request("POST", "/api/auth/signup", {
            "email": "user5e@example.com",
            "password": "Password123!",
            "name": "User 5E"
        })
        self.assertEqual(status, 201)
        self.assertIsNotNone(set_cookie)
        self.cookie = set_cookie.split(";")[0]
        self.user_id = data["user"]["id"]

        # Create conversation
        status, data, _ = self._request("POST", "/api/conversations", {"title": "Doc Chat"}, cookie=self.cookie)
        self.assertEqual(status, 201)
        self.conv_id = data["conversation"]["id"]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        db.DEFAULT_DB_PATH = self._orig_db_path
        file_storage.DEFAULT_UPLOAD_DIR = self._orig_upload_dir
        srv._file_storage.DEFAULT_UPLOAD_DIR = self._orig_srv_upload_dir

    def _request(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        headers = {}
        payload = None
        if cookie:
            headers["Cookie"] = cookie
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body)
        conn.request(method, path, payload, headers)
        res = conn.getresponse()
        set_cookie = res.getheader("Set-Cookie")
        data = res.read().decode("utf-8")
        conn.close()
        try:
            parsed = json.loads(data)
        except Exception:
            parsed = data
        return res.status, parsed, set_cookie

    def _upload_file(self, filename, content_bytes, content_type="text/plain"):
        boundary = "----WebKitFormBoundaryStage5ETest"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8") + content_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Cookie": self.cookie
        }
        conn.request("POST", f"/api/conversations/{self.conv_id}/files", body, headers)
        res = conn.getresponse()
        data = json.loads(res.read().decode("utf-8"))
        conn.close()
        return res.status, data

    def test_upload_and_extraction_ready(self):
        status, data = self._upload_file("spec.txt", b"Stage 5E integration test specification content.")
        self.assertEqual(status, 201)
        self.assertEqual(data["file"]["status"], "ready")
        self.assertEqual(data["file"]["original_filename"], "spec.txt")
        file_id = data["file"]["id"]

        # Verify file is in conversation files list
        status, data, _ = self._request("GET", f"/api/conversations/{self.conv_id}/files", cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertTrue(any(f["id"] == file_id for f in data["files"]))

    @patch("server.query_groq_chat")
    def test_send_message_with_attached_file(self, mock_groq):
        mock_groq.return_value = (True, "The secret launch code is DELTA-99-ALPHA.", 200)
        # Upload a file first
        _, data = self._upload_file("notes.txt", b"The secret launch code is DELTA-99-ALPHA.")
        file_id = data["file"]["id"]

        # Send message attaching file_id
        status, res_data, _ = self._request(
            "POST",
            f"/api/conversations/{self.conv_id}/messages",
            {"content": "What is the secret launch code?", "file_ids": [file_id]},
            cookie=self.cookie
        )
        self.assertEqual(status, 200)
        # Assistant message must include document_sources
        msg = res_data["message"]
        self.assertIn("document_sources", msg)
        self.assertGreater(len(msg["document_sources"]), 0)
        self.assertEqual(msg["document_sources"][0]["filename"], "notes.txt")
        self.assertIn("DELTA-99-ALPHA", msg["document_sources"][0]["excerpt"])

    @patch("server.query_groq_chat")
    def test_conversation_persistence_returns_document_sources(self, mock_groq):
        mock_groq.return_value = (True, "Step 1 is to initialize the cluster.", 200)
        # Upload and send message
        _, data = self._upload_file("guide.txt", b"Deployment procedure step 1: initialize cluster.")
        file_id = data["file"]["id"]

        self._request(
            "POST",
            f"/api/conversations/{self.conv_id}/messages",
            {"content": "Tell me step 1", "file_ids": [file_id]},
            cookie=self.cookie
        )

        # Retrieve conversation history
        status, conv_data, _ = self._request("GET", f"/api/conversations/{self.conv_id}", cookie=self.cookie)
        self.assertEqual(status, 200)
        messages = conv_data["messages"]
        self.assertGreaterEqual(len(messages), 2)
        user_msg = next(m for m in messages if m["role"] == "user")
        self.assertEqual(user_msg["document_sources"], [])
        assistant_msg = next(m for m in messages if m["role"] == "assistant")
        self.assertEqual(assistant_msg["file_ids"], [file_id])
        self.assertIn("document_sources", assistant_msg)
        self.assertGreater(len(assistant_msg["document_sources"]), 0)
        self.assertEqual(assistant_msg["document_sources"][0]["filename"], "guide.txt")
        self.assertIn("initialize cluster", assistant_msg["document_sources"][0]["excerpt"])

    @patch("server.query_groq_chat")
    def test_ordinary_message_without_attachments_has_empty_document_sources(self, mock_groq):
        mock_groq.return_value = (True, "Hello! How can I help?", 200)
        status, res_data, _ = self._request(
            "POST",
            f"/api/conversations/{self.conv_id}/messages",
            {"content": "Hi there"},
            cookie=self.cookie
        )
        self.assertEqual(status, 200)
        self.assertEqual(res_data["message"]["document_sources"], [])

        status, conv_data, _ = self._request("GET", f"/api/conversations/{self.conv_id}", cookie=self.cookie)
        self.assertEqual(status, 200)
        for m in conv_data["messages"]:
            self.assertEqual(m["document_sources"], [])

    def test_migration_preserves_existing_messages_and_is_idempotent(self):
        import sqlite3
        legacy_db = os.path.join(self.temp_dir, "legacy.db")
        conn = sqlite3.connect(legacy_db)
        conn.executescript("""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
            );
            CREATE TABLE conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
            );
            INSERT INTO users (id, email, password_hash) VALUES (1, 'old@example.com', 'hash');
            INSERT INTO conversations (id, user_id, title) VALUES (1, 1, 'Legacy Chat');
            INSERT INTO messages (id, conversation_id, role, content) VALUES (1, 1, 'user', 'Legacy question');
            INSERT INTO messages (id, conversation_id, role, content) VALUES (2, 1, 'assistant', 'Legacy answer');
        """)
        conn.commit()
        conn.close()

        # Run init_db twice to verify idempotency and non-destructive migration
        db.init_db(legacy_db)
        db.init_db(legacy_db)

        msgs = db.get_conversation_messages(1, 1, db_path=legacy_db)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["content"], "Legacy question")
        self.assertEqual(msgs[0]["document_sources"], [])
        self.assertEqual(msgs[1]["content"], "Legacy answer")
        self.assertEqual(msgs[1]["document_sources"], [])

    def test_file_deletion_removes_from_conversation(self):
        _, data = self._upload_file("temp.txt", b"Temporary file to delete.")
        file_id = data["file"]["id"]

        # Delete file
        status, del_data, _ = self._request("DELETE", f"/api/conversations/{self.conv_id}/files/{file_id}", cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertIn("deleted", del_data["message"].lower())

        # Verify file is no longer in conversation files
        status, files_data, _ = self._request("GET", f"/api/conversations/{self.conv_id}/files", cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertFalse(any(f["id"] == file_id for f in files_data["files"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
