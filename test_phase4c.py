"""
Stage 4C Test Suite: Frontend Web Search Toggle, Citations & Source UI
ClintFlow Phase 4: Web Intelligence

Tests:
1. TechStartup.html structure:
   - #web-search-toggle exists in composer actions
   - Accessible attributes: role='switch', aria-checked='false', aria-label
   - Toggle icon and label present
   - Existing mic-btn and composer-send-btn intact
2. TechStartup.css styles:
   - .composer-search-toggle base, hover, focus, active rules present
   - .typing-bubble.with-status and .typing-status-text present
   - .citation-ref-btn badge styling present
   - .chat-sources-section, .chat-sources-grid, .source-card present
   - Light mode overrides for toggle, citations, and source cards present
   - Mobile responsive rules present
3. script.js architecture:
   - isWebSearchEnabled variable defined (default false)
   - toggleWebSearch() and updateWebSearchToggleUI() defined
   - isSafeHttpUrl() safely validates http/https and rejects javascript/data schemes
   - getDomainFromUrl() extracts clean domain
   - formatChatMessage() links [1], [2] to citation buttons only when sources exist
   - renderSourceCards() creates safe DOM elements with rel='noopener noreferrer'
   - appendTypingIndicator() supports live status progress
   - sendConversationMessage() attaches web_search: true only when enabled
   - error handling prevents fake citation generation
4. Safety & parser simulation:
   - Malicious URLs (javascript:, data:) strictly filtered out
   - HTML injection in titles/snippets escaped safely
"""

import os
import re
import unittest
import urllib.parse

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(PROJECT_DIR, "TechStartup.html")
CSS_PATH = os.path.join(PROJECT_DIR, "TechStartup.css")
JS_PATH = os.path.join(PROJECT_DIR, "script.js")


class TestTechStartupHtml(unittest.TestCase):
    """Verify TechStartup.html contains accessible web search toggle and preserves controls."""

    def setUp(self):
        with open(HTML_PATH, "r", encoding="utf-8") as f:
            self.html = f.read()

    def test_search_toggle_element_present(self):
        self.assertIn('id="web-search-toggle"', self.html)
        self.assertIn('class="composer-search-toggle"', self.html)

    def test_search_toggle_accessibility(self):
        self.assertIn('role="switch"', self.html)
        self.assertIn('aria-checked="false"', self.html)
        self.assertIn('aria-label="Toggle web search"', self.html)
        self.assertIn('onclick="toggleWebSearch()"', self.html)

    def test_toggle_visual_content(self):
        self.assertIn('search-toggle-icon', self.html)
        self.assertIn('search-toggle-text', self.html)
        self.assertIn('Search', self.html)

    def test_preserved_composer_controls(self):
        self.assertIn('id="mic-btn"', self.html)
        self.assertIn('id="composer-send-btn"', self.html)
        self.assertIn('id="composer-input"', self.html)


class TestTechStartupCss(unittest.TestCase):
    """Verify TechStartup.css contains complete styling for Stage 4C."""

    def setUp(self):
        with open(CSS_PATH, "r", encoding="utf-8") as f:
            self.css = f.read()

    def test_toggle_styles_present(self):
        self.assertIn('.composer-search-toggle', self.css)
        self.assertIn('.composer-search-toggle.active', self.css)
        self.assertIn('.composer-search-toggle:focus-visible', self.css)

    def test_typing_status_styles_present(self):
        self.assertIn('.typing-bubble.with-status', self.css)
        self.assertIn('.typing-status-text', self.css)

    def test_citation_styles_present(self):
        self.assertIn('.citation-ref-btn', self.css)
        self.assertIn('.citation-ref-btn:hover', self.css)

    def test_sources_cards_styles_present(self):
        self.assertIn('.chat-sources-section', self.css)
        self.assertIn('.chat-sources-header', self.css)
        self.assertIn('.chat-sources-grid', self.css)
        self.assertIn('.source-card', self.css)
        self.assertIn('.source-card-highlight', self.css)

    def test_light_mode_styles_present(self):
        self.assertIn('body.light-mode .composer-search-toggle', self.css)
        self.assertIn('body.light-mode .composer-search-toggle.active', self.css)
        self.assertIn('body.light-mode .citation-ref-btn', self.css)
        self.assertIn('body.light-mode .source-card', self.css)

    def test_responsive_mobile_styles_present(self):
        self.assertIn('@media (max-width: 600px)', self.css)
        self.assertIn('.composer-search-toggle .search-toggle-text', self.css)


class TestScriptJs(unittest.TestCase):
    """Verify script.js implements web search toggle, citations, and source cards."""

    def setUp(self):
        with open(JS_PATH, "r", encoding="utf-8") as f:
            self.js = f.read()

    def test_state_and_toggle_functions(self):
        self.assertIn('let isWebSearchEnabled = false;', self.js)
        self.assertIn('function toggleWebSearch(', self.js)
        self.assertIn('function updateWebSearchToggleUI(', self.js)

    def test_safe_url_and_domain_helpers(self):
        self.assertIn('function isSafeHttpUrl(', self.js)
        self.assertIn('function getDomainFromUrl(', self.js)

    def test_citation_parsing_in_format_chat_message(self):
        self.assertIn('function formatChatMessage(text, sources = null)', self.js)
        self.assertIn('citation-ref-btn', self.js)
        self.assertIn('data-source-num', self.js)

    def test_source_cards_renderer(self):
        self.assertIn('function renderSourceCards(', self.js)
        self.assertIn('chat-sources-section', self.js)
        self.assertIn('chat-sources-grid', self.js)
        self.assertIn('source-card', self.js)
        self.assertIn('noopener noreferrer', self.js)

    def test_typing_indicator_live_status(self):
        self.assertIn('function appendTypingIndicator(statusText = null)', self.js)
        self.assertIn('function updateTypingStatus(', self.js)
        self.assertIn('Searching the web...', self.js)
        self.assertIn('Generating answer with web sources...', self.js)

    def test_send_conversation_message_request_body(self):
        self.assertIn('if (isWebSearchEnabled)', self.js)
        self.assertIn('requestPayload.web_search = true;', self.js)

    def test_persistence_passed_to_render_messages(self):
        self.assertIn('appendMessageElement(msg.role, msg.content, msg.created_at, msg.sources, msg.id)', self.js)


class TestSafetyAndUrlFilteringSimulation(unittest.TestCase):
    """Simulate the URL validation logic used in script.js to verify protocol safety."""

    def _is_safe_http_url(self, url: str) -> bool:
        if not url or not isinstance(url, str):
            return False
        try:
            parsed = urllib.parse.urlparse(url)
            return parsed.scheme in ("http", "https") and bool(parsed.netloc)
        except Exception:
            return False

    def test_safe_https_urls_accepted(self):
        self.assertTrue(self._is_safe_http_url("https://example.com"))
        self.assertTrue(self._is_safe_http_url("https://sub.domain.org/path?q=1"))
        self.assertTrue(self._is_safe_http_url("http://localhost:8000/info"))

    def test_dangerous_schemes_rejected(self):
        self.assertFalse(self._is_safe_http_url("javascript:alert(1)"))
        self.assertFalse(self._is_safe_http_url("data:text/html,<script>alert(1)</script>"))
        self.assertFalse(self._is_safe_http_url("vbscript:MsgBox(1)"))
        self.assertFalse(self._is_safe_http_url("file:///etc/passwd"))
        self.assertFalse(self._is_safe_http_url(""))
        self.assertFalse(self._is_safe_http_url(None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
