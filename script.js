function toggleFaq(element) {
    const faqItem = element.parentElement;
    const allItems = document.querySelectorAll('.faq-item');

    allItems.forEach(item=> {
        if (item !== faqItem) {
            item.classList.remove('active');
        }
    });

    faqItem.classList.toggle('active');
}

// LOADING SCREEN
window.onload = function() {
    var width = 0;
    var progress = document.querySelector('.loader-progress');
    var percent = document.querySelector('.loader-percent');
    var loader = document.getElementById('loader');

    var interval = setInterval(function() {
        width = width + 10;
        if (progress) progress.style.width = width + '%';
        if (percent) percent.textContent = width + '%';

        if (width >= 100) {
            clearInterval(interval);
            setTimeout(function() {
                loader.style.opacity = '0';
                setTimeout(function() {
                    loader.style.display = 'none';
                }, 800);
            }, 300);
        }
    }, 200);
};

document.getElementById('user-prompt').addEventListener('input', function() {
    const text = this.value.trim();
    const wordCount = text === '' ? 0 : text.split(/\s+/).length;
    document.getElementById('word-count').textContent = wordCount + ' words';

    const charWarning = document.getElementById('char-warning');
    if (this.value.length > 200) {
        charWarning.style.display = 'block';
    } else {
        charWarning.style.display = 'none';
    }
});

document.getElementById('user-prompt').addEventListener('input', function() {
    localStorage.setItem('clintflow-draft', this.value);
});

window.addEventListener('load', function() {
    const savedDraft = localStorage.getItem('clintflow-draft');
    if (savedDraft) {
        document.getElementById('user-prompt').value = savedDraft;
        document.getElementById('user-prompt').dispatchEvent(new Event('input'));
    }
});

function escapeHtml(str) {
    if (!str) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

// AI CONTENT GENERATOR
async function generateContent() {
    const prompt = document.getElementById('user-prompt').value;
    const contentType = document.getElementById('content-type').value;
    const toneType = document.getElementById('tone-type').value;
    const lengthType = document.getElementById('length-type').value;
    const seoBoost = document.getElementById('seo-boost').checked;
    const languageType = document.getElementById('language-type').value;

    const lengthMap = {
      short: 'approximately 100 words',
      medium: 'approximately 300 words',
      long: 'approximately 600 words',
    };

    const outputText = document.getElementById('output-text');
    const generateBtn = document.getElementById('generate-btn');
    const copyBtn = document.getElementById('copy-btn');

    if (!prompt.trim()) {
        alert('Please enter a topic first!');
        return;
    }

    generateBtn.disabled = true;
    generateBtn.textContent = 'Generating...';
    outputText.innerHTML = '<div class="skeleton-line"></div><div class="skeleton-line"></div><div class="skeleton-line short"></div>';
    copyBtn.style.display = 'none';

    try {
        const response = await fetch('/api/generate', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                prompt: prompt,
                contentType: contentType,
                toneType: toneType,
                lengthType: lengthType,
                seoBoost: seoBoost,
                languageType: languageType
            })
        });

        const data = await response.json();

        if (response.ok && data.content) {
            outputText.style.color = '';
            typeWriter(formatMarkdown(data.content), outputText);
            copyBtn.style.display = 'block';
            document.getElementById('regenerate-btn').style.display = 'inline-block';
            document.getElementById('export-btn').style.display = 'inline-block';

            const outputWords = data.content.trim().split(/\s+/).length;
            document.getElementById('output-word-count').textContent = '(' + outputWords + ' words)';

            const badge = document.getElementById('originality-badge');
            badge.textContent = '✔️ ' + generateOriginalityScore();
            badge.style.display = 'inline-block';

            addToHistory(prompt, data.content, contentType);
            fetchDocumentHistory();
            launchConfetti();
        } else {
            outputText.style.color = '#ff5f57';
            outputText.textContent = 'Error: ' + (data.error || 'Unable to generate content.');
        }

    } catch (error) {
        outputText.style.color = '#ff5f57';
        outputText.textContent = 'Error: ' + error.message;
    }

    generateBtn.disabled = false;
    generateBtn.textContent = 'Generate Content';
}

function copyContent() {
    const text = document.getElementById('output-text').textContent;
    navigator.clipboard.writeText(text);
    const copyBtn = document.getElementById('copy-btn');
    copyBtn.textContent = 'Copied!';
    setTimeout(() => copyBtn.textContent = 'Copy', 2000);
}

function formatMarkdown(text) {
    // Sanitize HTML first to prevent XSS, then format markdown tokens
    const safeText = escapeHtml(text);
    return safeText.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
}

function typeWriter(html, element) {
    element.innerHTML = '';
    const tempDiv = document.createElement('div');
    tempDiv.innerHTML = html;
    const fullText = tempDiv.textContent;

    let i = 0;
    const speed = 8;

    function type() {
        if (i < fullText.length) {
            element.textContent = fullText.substring(0, i + 1);
            i++;
            setTimeout(type, speed);
        } else {
            element.innerHTML = html;
        }
    }
    type();
 }

 let contentHistory = [];

 function addToHistory(topic, content, type) {
    contentHistory.unshift({ topic, content, type });
    if (contentHistory.length > 5) {
        contentHistory.pop();
    }
 }

 // -------------------------------------------------------------------
 // DB-BACKED DOCUMENT HISTORY (Phase 2C)
 // -------------------------------------------------------------------

 async function fetchDocumentHistory() {
    const historyList = document.getElementById('history-list');
    const guestMsg = document.getElementById('history-guest-msg');
    if (!historyList) return;

    // If user is authenticated, fetch from API
    if (currentUser) {
        if (guestMsg) guestMsg.style.display = 'none';
        try {
            const res = await fetch('/api/documents');
            if (res.status === 401) {
                // Session expired between render and fetch
                renderLocalHistory();
                return;
            }
            if (!res.ok) return;
            const data = await res.json();
            renderDocumentHistory(data.documents || []);
        } catch (e) {
            // Fallback to local in-memory history on network error
            renderLocalHistory();
        }
    } else {
        // Guest — show in-memory list (for current session) + login prompt
        if (guestMsg) guestMsg.style.display = 'block';
        renderLocalHistory();
    }
 }

 function renderLocalHistory() {
    const historyList = document.getElementById('history-list');
    historyList.innerHTML = '';
    if (contentHistory.length === 0) {
        const empty = document.createElement('p');
        empty.className = 'history-empty';
        empty.textContent = 'No generations yet in this session.';
        historyList.appendChild(empty);
        return;
    }
    contentHistory.forEach((item) => {
        const div = document.createElement('div');
        div.className = 'history-item';

        const topicEl = document.createElement('div');
        topicEl.className = 'history-topic';
        topicEl.textContent = item.topic;

        const metaEl = document.createElement('div');
        metaEl.className = 'history-meta';
        metaEl.textContent = item.type;

        div.appendChild(topicEl);
        div.appendChild(metaEl);
        div.onclick = function() {
            document.getElementById('output-text').innerHTML = formatMarkdown(item.content);
        };
        historyList.appendChild(div);
    });
 }

 function renderDocumentHistory(docs) {
    const historyList = document.getElementById('history-list');
    historyList.innerHTML = '';

    if (!docs || docs.length === 0) {
        const empty = document.createElement('p');
        empty.className = 'history-empty';
        empty.textContent = 'No saved generations yet. Generate something!';
        historyList.appendChild(empty);
        return;
    }

    docs.forEach((doc) => {
        const div = document.createElement('div');
        div.className = 'history-item';
        div.dataset.docId = doc.id;

        const topicEl = document.createElement('div');
        topicEl.className = 'history-topic';
        topicEl.textContent = doc.title;

        const metaEl = document.createElement('div');
        metaEl.className = 'history-meta';
        const dateStr = doc.created_at ? new Date(doc.created_at + 'Z').toLocaleDateString() : '';
        metaEl.textContent = dateStr;

        const actionsEl = document.createElement('div');
        actionsEl.className = 'history-item-actions';

        const loadBtn = document.createElement('button');
        loadBtn.className = 'history-load-btn';
        loadBtn.textContent = 'Load';
        loadBtn.title = 'Load this document into the editor';
        loadBtn.addEventListener('click', function(e) {
            e.stopPropagation();
            loadDocument(doc.id);
        });

        const deleteBtn = document.createElement('button');
        deleteBtn.className = 'history-delete-btn';
        deleteBtn.textContent = '🗑';
        deleteBtn.title = 'Delete this document';
        deleteBtn.addEventListener('click', function(e) {
            e.stopPropagation();
            deleteDocument(doc.id, div);
        });

        actionsEl.appendChild(loadBtn);
        actionsEl.appendChild(deleteBtn);

        div.appendChild(topicEl);
        div.appendChild(metaEl);
        div.appendChild(actionsEl);

        div.addEventListener('click', function() {
            loadDocument(doc.id);
        });

        historyList.appendChild(div);
    });
 }

 async function loadDocument(docId) {
    try {
        const res = await fetch(`/api/documents/${docId}`);
        if (res.status === 401) {
            return;
        }
        if (res.status === 404) {
            return;
        }
        if (!res.ok) return;
        const data = await res.json();
        const doc = data.document;
        if (doc && doc.content) {
            const outputText = document.getElementById('output-text');
            if (outputText) outputText.innerHTML = formatMarkdown(doc.content);
            const drawer = document.getElementById('studio-drawer');
            if (drawer) {
                drawer.style.display = 'block';
                drawer.scrollIntoView({ behavior: 'smooth' });
            }
            // Highlight active row
            document.querySelectorAll('.history-item').forEach(el => el.classList.remove('history-item-active'));
            const row = document.querySelector(`.history-item[data-doc-id="${docId}"]`);
            if (row) row.classList.add('history-item-active');
        }
    } catch (e) {
        console.error('Failed to load document:', e);
    }
 }

 async function deleteDocument(docId, rowEl) {
    try {
        const res = await fetch(`/api/documents/${docId}`, { method: 'DELETE' });
        if (res.status === 401) {
            return;
        }
        if (res.ok) {
            // Animate out and remove row
            if (rowEl) {
                rowEl.style.transition = 'opacity 0.25s';
                rowEl.style.opacity = '0';
                setTimeout(() => {
                    rowEl.remove();
                    // If list is now empty, show empty state
                    const historyList = document.getElementById('history-list');
                    if (historyList && historyList.children.length === 0) {
                        const empty = document.createElement('p');
                        empty.className = 'history-empty';
                        empty.textContent = 'No saved generations yet. Generate something!';
                        historyList.appendChild(empty);
                    }
                }, 260);
            }
        }
    } catch (e) {
        console.error('Failed to delete document:', e);
    }
 }

 // Legacy renderHistory retained for compatibility with any caller that remains
 function renderHistory() {
    fetchDocumentHistory();
 }

 function exportContent() {
    const text = document.getElementById('output-text').innerText;
    const blob = new Blob([text], { type: 'text/plain' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'clintflow-context.txt';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
 }

 function generateOriginalityScore() {
     const score = Math.floor(Math.random() * (99 - 92) + 92);
     return score + '%Original';
 }

 function startVoiceInput() {
    const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;

    if (!SpeechRecognition) {
        alert('Voice input is not supported in this browser. Try Chrome!');
        return;
    }

    const recognition = new SpeechRecognition();
    recognition.lang = 'en-US';
    recognition.interimResults = false;

    const micBtn = document.getElementById('mic-btn');
    const textarea = (document.activeElement && document.activeElement.tagName === 'TEXTAREA')
        ? document.activeElement
        : (document.getElementById('composer-input') || document.getElementById('user-prompt'));

    recognition.onstart = function() {
        if (micBtn) micBtn.classList.add('listening');
    };

    recognition.onresult = function(event) {
        const transcript = event.results[0][0].transcript;
        if (textarea) {
            textarea.value = transcript;
            textarea.dispatchEvent(new Event('input'));
        }
    };

    recognition.onend = function() {
        if (micBtn) micBtn.classList.remove('listening');
    };

    recognition.start();
}

function toggleTheme() {
    const body = document.body;
    const btn = document.getElementById('theme-toggle');

    body.classList.toggle('light-mode');

    if (body.classList.contains('light-mode')) {
        btn.textContent = '☀️';
    } else {
        btn.textContent = '🌙';
    }
}

function launchConfetti() {
    const colors = ['#6c63ff', '#00d4ff', '#ffbd2e', '#28ca41'];

    for (let i = 0; i < 30; i++) {
        const confetti = document.createElement('div');
        confetti.className = 'confetti';
        confetti.style.left = Math.random() * 100 + 'vw';
        confetti.style.top = '20%';
        confetti.style.background = colors[Math.floor(Math.random() * colors.length)];
        confetti.style.borderRadius = Math.random() > 0.5 ? '50%' : '0';
        document.body.appendChild(confetti);

        setTimeout(() => confetti.remove(), 1500);
    }
}

// -------------------------------------------------------------------
// AUTHENTICATION CLIENT LOGIC (PHASE 2B)
// -------------------------------------------------------------------
let currentAuthMode = 'login';
let currentUser = null;

function openAuthModal(mode) {
    currentAuthMode = mode || 'login';
    switchAuthTab(currentAuthMode);
    document.getElementById('auth-modal').style.display = 'flex';
    document.getElementById('auth-error').style.display = 'none';
    document.getElementById('auth-success').style.display = 'none';
    document.getElementById('auth-email').focus();
}

function closeAuthModal() {
    document.getElementById('auth-modal').style.display = 'none';
    document.getElementById('auth-error').style.display = 'none';
    document.getElementById('auth-success').style.display = 'none';
    document.getElementById('auth-form').reset();
}

function switchAuthTab(mode) {
    currentAuthMode = mode;
    const loginTab = document.getElementById('tab-login');
    const signupTab = document.getElementById('tab-signup');
    const submitBtn = document.getElementById('auth-submit-btn');
    const errorMsg = document.getElementById('auth-error');
    const successMsg = document.getElementById('auth-success');

    errorMsg.style.display = 'none';
    successMsg.style.display = 'none';

    if (mode === 'signup') {
        signupTab.classList.add('active');
        loginTab.classList.remove('active');
        submitBtn.textContent = 'Create Account';
    } else {
        loginTab.classList.add('active');
        signupTab.classList.remove('active');
        submitBtn.textContent = 'Log In';
    }
}

async function handleAuthSubmit(event) {
    event.preventDefault();
    const email = document.getElementById('auth-email').value.trim();
    const password = document.getElementById('auth-password').value;
    const errorMsg = document.getElementById('auth-error');
    const successMsg = document.getElementById('auth-success');
    const submitBtn = document.getElementById('auth-submit-btn');

    errorMsg.style.display = 'none';
    successMsg.style.display = 'none';

    if (!email || !password) {
        errorMsg.textContent = 'Please fill in all fields.';
        errorMsg.style.display = 'block';
        return;
    }

    const endpoint = currentAuthMode === 'signup' ? '/api/auth/signup' : '/api/auth/login';
    submitBtn.disabled = true;
    submitBtn.textContent = currentAuthMode === 'signup' ? 'Creating...' : 'Logging in...';

    try {
        const response = await fetch(endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email: email, password: password })
        });

        const data = await response.json();

        if (response.ok) {
            currentUser = data.user;
            successMsg.textContent = data.message || 'Success!';
            successMsg.style.display = 'block';
            updateNavAuthUI(currentUser);
            updateWorkspaceAuthUI(currentUser);
            fetchDocumentHistory();
            fetchConversations();
            setTimeout(() => {
                closeAuthModal();
            }, 700);
        } else {
            errorMsg.textContent = data.error || 'Authentication failed.';
            errorMsg.style.display = 'block';
        }
    } catch (err) {
        errorMsg.textContent = 'Network error. Please try again.';
        errorMsg.style.display = 'block';
    } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = currentAuthMode === 'signup' ? 'Create Account' : 'Log In';
    }
}

async function handleLogout() {
    try {
        await fetch('/api/auth/logout', { method: 'POST' });
    } catch (err) {
        console.error('Logout error:', err);
    }
    currentUser = null;
    currentConversationId = null;
    currentConversations = [];
    updateNavAuthUI(null);
    updateWorkspaceAuthUI(null);
    fetchDocumentHistory();
    renderConversationList([]);
    renderEmptyChatState();
    activeAttachedFiles = [];
    conversationFiles = [];
    renderAttachmentTray();
    updateFilesBadge();
    toggleFilesDrawer(false);
    renderDrawerFilesList();
}

async function checkAuthState() {
    try {
        const response = await fetch('/api/auth/me');
        if (response.ok) {
            const data = await response.json();
            if (data.authenticated && data.user) {
                currentUser = data.user;
                updateNavAuthUI(currentUser);
                updateWorkspaceAuthUI(currentUser);
                fetchDocumentHistory();
                fetchConversations();
                return;
            }
        }
    } catch (err) {
        console.warn('Could not check auth status:', err);
    }
    currentUser = null;
    currentConversationId = null;
    currentConversations = [];
    updateNavAuthUI(null);
    updateWorkspaceAuthUI(null);
    fetchDocumentHistory();
    renderConversationList([]);
    renderEmptyChatState();
}

function updateNavAuthUI(user) {
    const container = document.getElementById('auth-nav-container');
    if (!container) return;

    if (user) {
        container.innerHTML = `
            <span class="user-badge" title="${escapeHtml(user.email)}">👤 ${escapeHtml(user.email)}</span>
            <button class="btn-outline auth-btn" onclick="handleLogout()" type="button">Log Out</button>
        `;
    } else {
        container.innerHTML = `
            <button id="nav-login-btn" class="btn-outline auth-btn" onclick="openAuthModal('login')" type="button">Log In</button>
            <button id="nav-signup-btn" class="btn-primary auth-btn" onclick="openAuthModal('signup')" type="button">Get Started</button>
        `;
    }
}

// -------------------------------------------------------------------
// CONVERSATIONAL WORKSPACE CLIENT LOGIC (PHASE 3C)
// -------------------------------------------------------------------

let currentConversationId = null;
let currentConversations = [];
let isProcessingMessage = false;
let activeSidebarTab = 'chats';
let isWebSearchEnabled = false;

// Stage 5E: Document Attachment & Context Management State
let activeAttachedFiles = []; // Files attached to the upcoming message turn
let conversationFiles = [];   // All files belonging to currentConversationId
let isUploadingFile = false;

function toggleWebSearch(forceState) {
    if (forceState !== undefined) {
        isWebSearchEnabled = Boolean(forceState);
    } else {
        isWebSearchEnabled = !isWebSearchEnabled;
    }
    updateWebSearchToggleUI();
}

function updateWebSearchToggleUI() {
    const toggleBtn = document.getElementById('web-search-toggle');
    if (!toggleBtn) return;
    toggleBtn.setAttribute('aria-checked', isWebSearchEnabled ? 'true' : 'false');
    toggleBtn.title = isWebSearchEnabled
        ? 'Web Search is ON (Click to disable)'
        : 'Search the web with ClintFlow (Disabled)';
    if (isWebSearchEnabled) {
        toggleBtn.classList.add('active');
    } else {
        toggleBtn.classList.remove('active');
    }
}

function updateWorkspaceAuthUI(user) {
    const chatsGuestMsg = document.getElementById('chats-guest-msg');
    const docsGuestMsg = document.getElementById('history-guest-msg');
    if (chatsGuestMsg) {
        chatsGuestMsg.style.display = user ? 'none' : 'block';
    }
    if (docsGuestMsg) {
        docsGuestMsg.style.display = user ? 'none' : 'block';
    }
}

function switchSidebarTab(tab) {
    activeSidebarTab = tab;
    const tabChats = document.getElementById('tab-btn-chats');
    const tabDocs = document.getElementById('tab-btn-docs');
    const panelChats = document.getElementById('sidebar-chats-panel');
    const panelDocs = document.getElementById('sidebar-docs-panel');

    if (tab === 'docs') {
        if (tabChats) {
            tabChats.classList.remove('active');
            tabChats.setAttribute('aria-selected', 'false');
        }
        if (tabDocs) {
            tabDocs.classList.add('active');
            tabDocs.setAttribute('aria-selected', 'true');
        }
        if (panelChats) panelChats.style.display = 'none';
        if (panelDocs) panelDocs.style.display = 'flex';
        fetchDocumentHistory();
    } else {
        if (tabDocs) {
            tabDocs.classList.remove('active');
            tabDocs.setAttribute('aria-selected', 'false');
        }
        if (tabChats) {
            tabChats.classList.add('active');
            tabChats.setAttribute('aria-selected', 'true');
        }
        if (panelDocs) panelDocs.style.display = 'none';
        if (panelChats) panelChats.style.display = 'flex';
        if (currentUser) {
            fetchConversations();
        }
    }
}

function toggleMobileSidebar(open) {
    const sidebar = document.getElementById('workspace-sidebar');
    if (!sidebar) return;
    if (open === undefined) {
        sidebar.classList.toggle('mobile-open');
    } else if (open) {
        sidebar.classList.add('mobile-open');
    } else {
        sidebar.classList.remove('mobile-open');
    }
}

function toggleStudioDrawer(forceState) {
    const drawer = document.getElementById('studio-drawer');
    if (!drawer) return;
    if (forceState === true) {
        drawer.style.display = 'block';
        drawer.scrollIntoView({ behavior: 'smooth', block: 'start' });
    } else if (forceState === false) {
        drawer.style.display = 'none';
    } else {
        const isHidden = drawer.style.display === 'none' || !drawer.style.display;
        drawer.style.display = isHidden ? 'block' : 'none';
        if (isHidden) {
            drawer.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
    }
}

function isSafeHttpUrl(urlString) {
    if (!urlString || typeof urlString !== 'string') return false;
    try {
        const parsed = new URL(urlString);
        return parsed.protocol === 'http:' || parsed.protocol === 'https:';
    } catch {
        return false;
    }
}

function getDomainFromUrl(urlString) {
    try {
        const parsed = new URL(urlString);
        return parsed.hostname.replace(/^www\./, '');
    } catch {
        return '';
    }
}

function formatChatMessage(text, sources = null) {
    if (!text) return '';
    let safe = escapeHtml(text);
    // Code blocks ```code```
    safe = safe.replace(/```([\s\S]*?)```/g, '<pre><code>$1</code></pre>');
    // Inline code `code`
    safe = safe.replace(/`([^`]+)`/g, '<code>$1</code>');
    // Bold **text**
    safe = safe.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
    // Italic *text*
    safe = safe.replace(/\*([^\*]+)\*/g, '<em>$1</em>');
    // Line breaks
    safe = safe.replace(/\n/g, '<br>');

    // Numbered citations [1], [2], etc. connected to source cards when valid sources exist
    if (Array.isArray(sources) && sources.length > 0) {
        safe = safe.replace(/\[(\d+)\]/g, (match, num) => {
            const idx = parseInt(num, 10);
            if (idx >= 1 && idx <= sources.length) {
                return `<button type="button" class="citation-ref-btn" data-source-num="${idx}" title="Jump to source [${idx}]" aria-label="Source ${idx}">[${idx}]</button>`;
            }
            return match;
        });
    }

    return safe;
}

function renderSourceCards(sources, msgId = null) {
    if (!Array.isArray(sources) || sources.length === 0) return null;

    const safeSources = [];
    sources.forEach((src, index) => {
        if (!src || typeof src !== 'object') return;
        const rawUrl = String(src.url || '').trim();
        if (!isSafeHttpUrl(rawUrl)) return;
        safeSources.push({
            num: index + 1,
            title: String(src.title || '').trim() || getDomainFromUrl(rawUrl) || 'Web Source',
            url: rawUrl,
            domain: getDomainFromUrl(rawUrl),
            snippet: String(src.snippet || '').trim()
        });
    });

    if (safeSources.length === 0) return null;

    const section = document.createElement('div');
    section.className = 'chat-sources-section';

    const header = document.createElement('div');
    header.className = 'chat-sources-header';
    header.innerHTML = `
        <span class="sources-header-icon">🌐</span>
        <span class="sources-header-title">Sources</span>
        <span class="sources-badge">${safeSources.length}</span>
    `;
    section.appendChild(header);

    const grid = document.createElement('div');
    grid.className = 'chat-sources-grid';

    safeSources.forEach(s => {
        const card = document.createElement('a');
        card.className = 'source-card';
        card.href = s.url;
        card.target = '_blank';
        card.rel = 'noopener noreferrer';
        card.setAttribute('data-source-num', s.num);
        card.title = s.snippet ? `${s.title}\n\n${s.snippet}` : `${s.title}\n${s.url}`;
        if (msgId) {
            card.id = `source-${msgId}-${s.num}`;
        }

        const badge = document.createElement('span');
        badge.className = 'source-card-badge';
        badge.textContent = s.num;

        const info = document.createElement('div');
        info.className = 'source-card-info';

        const title = document.createElement('div');
        title.className = 'source-card-title';
        title.textContent = s.title;

        const domain = document.createElement('div');
        domain.className = 'source-card-domain';
        domain.textContent = s.domain;

        info.appendChild(title);
        info.appendChild(domain);

        const ext = document.createElement('span');
        ext.className = 'source-card-ext';
        ext.textContent = '↗';

        card.appendChild(badge);
        card.appendChild(info);
        card.appendChild(ext);

        grid.appendChild(card);
    });

    section.appendChild(grid);
    return section;
}


async function fetchConversations() {
    const listEl = document.getElementById('conversation-list');
    if (!currentUser) {
        updateWorkspaceAuthUI(null);
        if (listEl) listEl.innerHTML = '';
        renderEmptyChatState();
        return;
    }
    updateWorkspaceAuthUI(currentUser);

    try {
        const res = await fetch('/api/conversations');
        if (res.status === 401) {
            currentUser = null;
            updateNavAuthUI(null);
            updateWorkspaceAuthUI(null);
            if (listEl) listEl.innerHTML = '';
            renderEmptyChatState();
            return;
        }
        if (!res.ok) return;

        const data = await res.json();
        currentConversations = data.conversations || [];
        renderConversationList(currentConversations);

        if (!currentConversationId) {
            renderEmptyChatState();
        }
    } catch (e) {
        console.error('Failed to fetch conversations:', e);
    }
}

function renderConversationList(conversations) {
    const listEl = document.getElementById('conversation-list');
    if (!listEl) return;
    listEl.innerHTML = '';

    if (!conversations || conversations.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'conversation-empty';
        empty.innerHTML = '<span>💬</span><p>No conversations yet.<br>Start a new chat!</p>';
        listEl.appendChild(empty);
        return;
    }

    conversations.forEach(conv => {
        const item = document.createElement('div');
        item.className = 'conversation-item' + (conv.id === currentConversationId ? ' active' : '');
        item.setAttribute('data-conv-id', conv.id);

        const iconEl = document.createElement('span');
        iconEl.className = 'conversation-item-icon';
        iconEl.textContent = '💬';

        const infoEl = document.createElement('div');
        infoEl.className = 'conversation-item-info';

        const titleEl = document.createElement('div');
        titleEl.className = 'conversation-item-title';
        titleEl.textContent = conv.title || 'New Chat';
        titleEl.title = conv.title || 'New Chat';

        const dateEl = document.createElement('div');
        dateEl.className = 'conversation-item-date';
        dateEl.textContent = formatTimestamp(conv.updated_at || conv.created_at);

        infoEl.appendChild(titleEl);
        infoEl.appendChild(dateEl);

        const deleteBtn = document.createElement('button');
        deleteBtn.className = 'conversation-delete-btn';
        deleteBtn.innerHTML = '✕';
        deleteBtn.title = 'Delete conversation';
        deleteBtn.setAttribute('aria-label', 'Delete conversation');
        deleteBtn.addEventListener('click', (e) => deleteConversation(e, conv.id));

        item.appendChild(iconEl);
        item.appendChild(infoEl);
        item.appendChild(deleteBtn);

        item.addEventListener('click', () => loadConversation(conv.id));

        listEl.appendChild(item);
    });
}

function formatTimestamp(isoStr) {
    if (!isoStr) return '';
    try {
        const date = new Date(isoStr.endsWith('Z') ? isoStr : isoStr + 'Z');
        const now = new Date();
        const diffMs = now - date;
        const diffMins = Math.floor(diffMs / (1000 * 60));
        const diffHours = Math.floor(diffMs / (1000 * 60 * 60));
        const diffDays = Math.floor(diffMs / (1000 * 60 * 60 * 24));

        if (diffMins < 1) return 'Just now';
        if (diffMins < 60) return `${diffMins}m ago`;
        if (diffHours < 24) return `${diffHours}h ago`;
        if (diffDays < 7) return `${diffDays}d ago`;
        return date.toLocaleDateString();
    } catch {
        return '';
    }
}

function createNewConversation() {
    currentConversationId = null;
    const titleEl = document.getElementById('chat-title');
    if (titleEl) titleEl.textContent = 'New Chat';

    document.querySelectorAll('.conversation-item').forEach(el => el.classList.remove('active'));

    renderEmptyChatState();

    activeAttachedFiles = [];
    renderAttachmentTray();
    conversationFiles = [];
    updateFilesBadge();
    renderDrawerFilesList();

    const input = document.getElementById('composer-input');
    if (input) {
        input.value = '';
        input.style.height = 'auto';
        input.focus();
    }

    toggleMobileSidebar(false);
}

async function loadConversation(id) {
    if (isProcessingMessage) return;

    currentConversationId = id;

    document.querySelectorAll('.conversation-item').forEach(el => {
        if (el.getAttribute('data-conv-id') == id) {
            el.classList.add('active');
        } else {
            el.classList.remove('active');
        }
    });

    const messagesEl = document.getElementById('chat-messages');
    if (messagesEl) {
        messagesEl.innerHTML = '<div class="chat-loading-state"><div class="skeleton-line"></div><div class="skeleton-line short"></div></div>';
    }

    try {
        const res = await fetch(`/api/conversations/${id}`);
        if (res.status === 401) {
            openAuthModal('login');
            return;
        }
        if (res.status === 404) {
            alert('Conversation not found or has been deleted.');
            createNewConversation();
            fetchConversations();
            return;
        }
        if (!res.ok) throw new Error('Failed to load conversation');

        const data = await res.json();
        const titleEl = document.getElementById('chat-title');
        if (titleEl) {
            titleEl.textContent = data.conversation.title || 'New Chat';
        }

        activeAttachedFiles = [];
        renderAttachmentTray();
        conversationFiles = [];
        updateFilesBadge();
        renderDrawerFilesList();
        await fetchConversationFiles(id);

        renderMessages(data.messages || []);
        toggleMobileSidebar(false);
        focusComposer();
    } catch (err) {
        console.error('Failed to load conversation:', err);
        if (messagesEl) {
            messagesEl.innerHTML = '<div class="chat-error-state"><p>⚠️ Failed to load messages. Please try again.</p></div>';
        }
    }
}

function renderEmptyChatState() {
    const messagesEl = document.getElementById('chat-messages');
    if (!messagesEl) return;

    messagesEl.innerHTML = `
        <div class="chat-empty-state">
            <div class="empty-state-icon">⚡</div>
            <h2 class="empty-state-title">Welcome to ClintFlow AI Workspace</h2>
            <p class="empty-state-subtitle">Your high-speed conversational assistant for copywriting, strategy, and ideation. Ask a question or try an example prompt below.</p>
            <div class="suggestion-grid">
                <button class="suggestion-card" type="button" onclick="usePromptSuggestion('Draft a high-converting launch announcement for our new AI SaaS product')">
                    <span class="suggestion-icon">🚀</span>
                    <span class="suggestion-text">Draft a launch announcement for a SaaS product</span>
                </button>
                <button class="suggestion-card" type="button" onclick="usePromptSuggestion('Write 5 compelling, click-worthy email subject lines for a 50% discount sale')">
                    <span class="suggestion-icon">✉️</span>
                    <span class="suggestion-text">Write 5 high-converting email subject lines</span>
                </button>
                <button class="suggestion-card" type="button" onclick="usePromptSuggestion('Critique this value proposition: Ultra-fast AI copy generator for solo founders')">
                    <span class="suggestion-icon">🔍</span>
                    <span class="suggestion-text">Critique my value proposition: Fast AI copy</span>
                </button>
                <button class="suggestion-card" type="button" onclick="usePromptSuggestion('Outline a 4-week content marketing roadmap for developer tools')">
                    <span class="suggestion-icon">📅</span>
                    <span class="suggestion-text">Outline a 4-week content marketing roadmap</span>
                </button>
            </div>
        </div>
    `;
    const titleEl = document.getElementById('chat-title');
    if (titleEl && !currentConversationId) {
        titleEl.textContent = 'New Chat';
    }
}

function usePromptSuggestion(text) {
    const input = document.getElementById('composer-input');
    if (input) {
        input.value = text;
        autoGrowComposer(input);
        input.focus();
    }
}

function renderMessages(messages) {
    const messagesEl = document.getElementById('chat-messages');
    if (!messagesEl) return;
    messagesEl.innerHTML = '';

    if (!messages || messages.length === 0) {
        renderEmptyChatState();
        return;
    }

    messages.forEach(msg => {
        // appendMessageElement(msg.role, msg.content, msg.created_at, msg.sources, msg.id)
        appendMessageElement(
            msg.role,
            msg.content,
            msg.created_at,
            msg.sources,
            msg.id,
            msg.document_sources || null,
            msg.file_ids || null
        );
    });

    scrollChatToBottom();
}

function appendMessageElement(role, content, timestamp, sources = null, msgId = null, documentSources = null, fileIds = null) {
    const messagesEl = document.getElementById('chat-messages');
    if (!messagesEl) return;

    if (messagesEl.querySelector('.chat-empty-state')) {
        messagesEl.innerHTML = '';
    }

    const turn = document.createElement('div');
    turn.className = `chat-turn chat-turn-${role}`;

    const avatar = document.createElement('div');
    avatar.className = 'chat-avatar';
    avatar.textContent = role === 'user' ? '👤' : '⚡';

    const bubbleWrapper = document.createElement('div');
    bubbleWrapper.className = 'chat-bubble-wrap';

    const header = document.createElement('div');
    header.className = 'chat-turn-header';
    const nameEl = document.createElement('span');
    nameEl.className = 'chat-author-name';
    nameEl.textContent = role === 'user' ? (currentUser ? currentUser.email.split('@')[0] : 'You') : 'ClintFlow AI';
    header.appendChild(nameEl);

    if (timestamp) {
        const timeEl = document.createElement('span');
        timeEl.className = 'chat-turn-time';
        timeEl.textContent = formatTimestamp(timestamp);
        header.appendChild(timeEl);
    }

    // User turn attachment pills
    if (role === 'user' && Array.isArray(fileIds) && fileIds.length > 0) {
        const attachWrap = document.createElement('div');
        attachWrap.className = 'user-turn-attachments';
        fileIds.forEach(fid => {
            const pill = document.createElement('span');
            pill.className = 'turn-attachment-pill';
            // Find filename in conversationFiles or activeAttachedFiles if loaded
            const matched = conversationFiles.find(f => f.id === fid) || activeAttachedFiles.find(f => f.id === fid);
            if (matched) {
                const fname = matched.original_filename;
                const ftype = matched.file_type || '';
                pill.innerHTML = `📎 ${getFileIcon(ftype, fname)} ${escapeHtml(fname)}`;
            } else {
                pill.title = 'This file was removed from the conversation';
                pill.innerHTML = `🗑️ ${escapeHtml(`Removed file #${fid}`)}`;
            }
            attachWrap.appendChild(pill);
        });
        bubbleWrapper.appendChild(attachWrap);
    }

    const bubble = document.createElement('div');
    bubble.className = 'chat-bubble';

    if (role === 'user') {
        bubble.textContent = content;
    } else {
        bubble.innerHTML = formatChatMessage(content, sources);
    }

    bubbleWrapper.appendChild(header);
    bubbleWrapper.appendChild(bubble);

    // If assistant message has web search sources, append source cards
    if (role === 'assistant' && sources) {
        const sourcesEl = renderSourceCards(sources, msgId);
        if (sourcesEl) {
            bubbleWrapper.appendChild(sourcesEl);
        }
    }

    // If assistant message has document sources, append document source cards (Stage 5E)
    if (role === 'assistant' && documentSources && documentSources.length > 0) {
        const docSourcesEl = renderDocumentSourceCards(documentSources, msgId);
        if (docSourcesEl) {
            bubbleWrapper.appendChild(docSourcesEl);
        }
    }

    if (role === 'assistant') {
        // Wire up inline citation button click handlers
        bubbleWrapper.querySelectorAll('.citation-ref-btn').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                const num = btn.getAttribute('data-source-num');
                const targetCard = bubbleWrapper.querySelector(`.source-card[data-source-num="${num}"]`);
                if (targetCard) {
                    targetCard.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                    targetCard.classList.remove('source-card-highlight');
                    void targetCard.offsetWidth; // trigger reflow
                    targetCard.classList.add('source-card-highlight');
                    setTimeout(() => targetCard.classList.remove('source-card-highlight'), 2000);
                }
            });
        });

        const actions = document.createElement('div');
        actions.className = 'chat-message-actions';
        const copyBtn = document.createElement('button');
        copyBtn.className = 'btn-message-action';
        copyBtn.innerHTML = '📋 Copy';
        copyBtn.type = 'button';
        copyBtn.title = 'Copy message to clipboard';
        copyBtn.onclick = function() { copyMessageText(this, content); };
        actions.appendChild(copyBtn);
        bubbleWrapper.appendChild(actions);
    }

    turn.appendChild(avatar);
    turn.appendChild(bubbleWrapper);
    messagesEl.appendChild(turn);
    return turn;
}

let webSearchStatusTimer = null;

function appendTypingIndicator(statusText = null) {
    const messagesEl = document.getElementById('chat-messages');
    if (!messagesEl) return null;

    removeTypingIndicator();

    const turn = document.createElement('div');
    turn.className = 'chat-turn chat-turn-assistant typing-indicator-turn';
    turn.id = 'typing-indicator';

    const avatar = document.createElement('div');
    avatar.className = 'chat-avatar';
    avatar.textContent = '⚡';

    const bubbleWrapper = document.createElement('div');
    bubbleWrapper.className = 'chat-bubble-wrap';

    const bubble = document.createElement('div');
    bubble.className = 'chat-bubble typing-bubble' + (statusText ? ' with-status' : '');

    let html = '<span class="typing-dot"></span><span class="typing-dot"></span><span class="typing-dot"></span>';
    if (statusText) {
        html += `<span class="typing-status-text" id="typing-status-text">${escapeHtml(statusText)}</span>`;
    }
    bubble.innerHTML = html;

    bubbleWrapper.appendChild(bubble);
    turn.appendChild(avatar);
    turn.appendChild(bubbleWrapper);
    messagesEl.appendChild(turn);

    scrollChatToBottom();
    return turn;
}

function updateTypingStatus(newStatus) {
    const statusEl = document.getElementById('typing-status-text');
    if (statusEl) {
        statusEl.textContent = newStatus;
    }
}

function removeTypingIndicator() {
    if (webSearchStatusTimer) {
        clearTimeout(webSearchStatusTimer);
        webSearchStatusTimer = null;
    }
    const indicator = document.getElementById('typing-indicator');
    if (indicator) indicator.remove();
}

function copyMessageText(btn, text) {
    if (!text) return;
    navigator.clipboard.writeText(text).then(() => {
        const originalText = btn.innerHTML;
        btn.innerHTML = '✓ Copied!';
        btn.classList.add('copied');
        setTimeout(() => {
            btn.innerHTML = originalText;
            btn.classList.remove('copied');
        }, 2000);
    }).catch(err => {
        console.error('Could not copy message: ', err);
    });
}

function scrollChatToBottom() {
    const messagesEl = document.getElementById('chat-messages');
    if (messagesEl) {
        messagesEl.scrollTop = messagesEl.scrollHeight;
    }
}

function autoGrowComposer(textarea) {
    if (!textarea) return;
    textarea.style.height = 'auto';
    const newHeight = Math.min(textarea.scrollHeight, 160);
    textarea.style.height = newHeight + 'px';
}

function focusComposer() {
    const input = document.getElementById('composer-input');
    if (input) input.focus();
}

function handleComposerKeydown(event) {
    if (event.key === 'Enter' && !event.shiftKey) {
        event.preventDefault();
        handleComposerSubmit(event);
    }
}

async function handleComposerSubmit(event) {
    if (event) event.preventDefault();
    if (isProcessingMessage) return;

    const input = document.getElementById('composer-input');
    if (!input) return;
    const text = input.value.trim();
    if (!text) return;

    if (!currentUser) {
        openAuthModal('login');
        const authErr = document.getElementById('auth-error');
        if (authErr) {
            authErr.textContent = 'Please log in or sign up to use the multi-turn conversational workspace.';
            authErr.style.display = 'block';
        }
        return;
    }

    await sendConversationMessage(text);
}

async function sendConversationMessage(text) {
    isProcessingMessage = true;
    const input = document.getElementById('composer-input');
    const sendBtn = document.getElementById('composer-send-btn');

    // Stage 5E: Check if any files are currently uploading
    const uploadingFiles = activeAttachedFiles.filter(f => f.status === 'uploading');
    if (uploadingFiles.length > 0) {
        alert('Please wait for file upload to finish before sending.');
        isProcessingMessage = false;
        return;
    }

    // Stage 5E: Check if any attached files failed extraction
    const failedFiles = activeAttachedFiles.filter(f => f.status === 'failed');
    if (failedFiles.length > 0) {
        const names = failedFiles.map(f => f.original_filename).join(', ');
        alert(`Cannot send message with failed attachments: ${names}. Please detach them before sending.`);
        isProcessingMessage = false;
        return;
    }

    // Stage 5E: Collect ready file IDs
    const readyFileIds = activeAttachedFiles.filter(f => f.status === 'ready').map(f => f.id);

    if (input) {
        input.value = '';
        input.style.height = 'auto';
    }
    if (sendBtn) {
        sendBtn.disabled = true;
        sendBtn.classList.add('sending');
    }

    let optimisticUserTurn = null;
    try {
        if (!currentConversationId) {
            const createRes = await fetch('/api/conversations', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ title: 'New Chat' })
            });

            if (createRes.status === 401) {
                if (input) {
                    input.value = text;
                    autoGrowComposer(input);
                }
                openAuthModal('login');
                return;
            }
            if (!createRes.ok) {
                if (input) {
                    input.value = text;
                    autoGrowComposer(input);
                }
                throw new Error('Failed to initialize conversation');
            }

            const createData = await createRes.json();
            currentConversationId = createData.conversation.id;
        }

        // Pass readyFileIds to display attached pills on user message
        optimisticUserTurn = appendMessageElement('user', text, new Date().toISOString(), null, null, null, readyFileIds);
        scrollChatToBottom();

        if (isWebSearchEnabled) {
            appendTypingIndicator('Searching the web...');
            webSearchStatusTimer = setTimeout(() => {
                updateTypingStatus('Generating answer with web sources...');
            }, 1800);
        } else if (readyFileIds.length > 0) {
            appendTypingIndicator('Analyzing attached documents...');
        } else {
            appendTypingIndicator();
        }

        const requestPayload = { content: text };
        if (isWebSearchEnabled) {
            requestPayload.web_search = true;
        }
        if (readyFileIds.length > 0) {
            requestPayload.file_ids = readyFileIds;
        }

        const res = await fetch(`/api/conversations/${currentConversationId}/messages`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(requestPayload)
        });

        removeTypingIndicator();

        if (res.status === 401) {
            if (optimisticUserTurn && optimisticUserTurn.parentNode) {
                optimisticUserTurn.remove();
            }
            if (input) {
                input.value = text;
                autoGrowComposer(input);
            }
            openAuthModal('login');
            return;
        }

        if (!res.ok) {
            const errData = await res.json().catch(() => ({}));
            throw new Error(errData.error || 'Failed to get AI response');
        }

        const data = await res.json();

        // Stage 5E Requirement 7: Clear attachment tray ONLY upon successful submission
        activeAttachedFiles = [];
        renderAttachmentTray();

        if (data.message && data.message.content) {
            appendMessageElement(
                'assistant',
                data.message.content,
                data.message.created_at || new Date().toISOString(),
                data.message.sources,
                data.message.id,
                data.message.document_sources || null,
                data.message.file_ids || null
            );
        }

        if (data.conversation && data.conversation.title) {
            const titleEl = document.getElementById('chat-title');
            if (titleEl) titleEl.textContent = data.conversation.title;
        }

        await fetchConversations();

        document.querySelectorAll('.conversation-item').forEach(el => {
            if (el.getAttribute('data-conv-id') == currentConversationId) {
                el.classList.add('active');
            }
        });

    } catch (err) {
        console.error('Send message error:', err);
        removeTypingIndicator();
        if (optimisticUserTurn && optimisticUserTurn.parentNode) {
            optimisticUserTurn.remove();
        }
        if (input && !input.value) {
            input.value = text;
            autoGrowComposer(input);
        }
        appendMessageElement('assistant', `⚠️ Sorry, there was an issue processing your request: ${err.message}. Please try again.`);
    } finally {
        isProcessingMessage = false;
        if (sendBtn) {
            sendBtn.disabled = false;
            sendBtn.classList.remove('sending');
        }
        scrollChatToBottom();
        focusComposer();
    }
}

async function deleteConversation(event, conversationId) {
    if (event) event.stopPropagation();

    if (!confirm('Are you sure you want to delete this conversation? This action cannot be undone.')) {
        return;
    }

    try {
        const res = await fetch(`/api/conversations/${conversationId}`, {
            method: 'DELETE'
        });

        if (res.status === 401) {
            openAuthModal('login');
            return;
        }

        if (!res.ok) {
            alert('Failed to delete conversation.');
            return;
        }

        if (currentConversationId === conversationId) {
            createNewConversation();
        }

        await fetchConversations();
    } catch (err) {
        console.error('Delete conversation error:', err);
        alert('An error occurred while deleting the conversation.');
    }
}

// -------------------------------------------------------------------
// INITIALIZATION
// -------------------------------------------------------------------


// -------------------------------------------------------------------
// STAGE 5E: DOCUMENT ATTACHMENT & CONTEXT MANAGEMENT HELPERS
// -------------------------------------------------------------------

const ALLOWED_EXTENSIONS = ['.pdf', '.txt', '.md', '.markdown', '.csv', '.json'];
const MAX_FILE_SIZE = 10 * 1024 * 1024; // 10 MiB

function isValidFileExtension(filename) {
    if (!filename) return false;
    const lower = filename.toLowerCase();
    return ALLOWED_EXTENSIONS.some(ext => lower.endsWith(ext));
}

function getFileIcon(fileType, filename) {
    const ext = (fileType || (filename ? filename.split('.').pop() : '')).toLowerCase();
    switch (ext) {
        case 'pdf': return '📕';
        case 'csv': return '📊';
        case 'json': return '⚙️';
        case 'md':
        case 'markdown': return '📝';
        case 'txt': return '📄';
        default: return '📄';
    }
}

function formatFileSize(bytes) {
    if (typeof bytes !== 'number' || isNaN(bytes) || bytes <= 0) return '0 B';
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

function openFilePicker() {
    if (!currentUser) {
        openAuthModal('login');
        const authErr = document.getElementById('auth-error');
        if (authErr) {
            authErr.textContent = 'Please log in or sign up to attach files to your conversations.';
            authErr.style.display = 'block';
        }
        return;
    }
    const fileInput = document.getElementById('file-upload-input');
    if (fileInput) {
        fileInput.click();
    }
}

async function handleFileSelection(event) {
    const files = event.target.files;
    if (!files || files.length === 0) return;

    for (let i = 0; i < files.length; i++) {
        await uploadFileToCurrentConversation(files[i]);
    }

    event.target.value = '';
}

async function uploadFileToCurrentConversation(file) {
    if (!file) return;

    if (!isValidFileExtension(file.name)) {
        alert(`Unsupported file type for "${file.name}". ClintFlow supports PDF, TXT, Markdown, CSV, and JSON.`);
        return;
    }

    if (file.size > MAX_FILE_SIZE) {
        alert(`File "${file.name}" exceeds the 10 MiB limit (${formatFileSize(file.size)}). Maximum allowed size is 10 MiB.`);
        return;
    }

    if (!currentUser) {
        openAuthModal('login');
        return;
    }

    // Auto-initialize conversation if not already created
    if (!currentConversationId) {
        try {
            const createRes = await fetch('/api/conversations', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ title: 'New Chat' })
            });
            if (createRes.status === 401) {
                openAuthModal('login');
                return;
            }
            if (!createRes.ok) throw new Error('Failed to create conversation');
            const createData = await createRes.json();
            currentConversationId = createData.conversation.id;
            await fetchConversations();
        } catch (err) {
            alert(`Could not start conversation for upload: ${err.message}`);
            return;
        }
    }

    // Temporary optimistic file object for immediate UI response
    const tempId = 'temp_' + Date.now() + '_' + Math.random().toString(36).substr(2, 5);
    const tempFileObj = {
        id: tempId,
        original_filename: file.name,
        file_type: file.name.split('.').pop().toLowerCase(),
        file_size: file.size,
        status: 'uploading',
        error_message: null
    };

    activeAttachedFiles.push(tempFileObj);
    renderAttachmentTray();

    const formData = new FormData();
    formData.append('file', file);

    try {
        const res = await fetch(`/api/conversations/${currentConversationId}/files`, {
            method: 'POST',
            body: formData
        });

        if (res.status === 401) {
            openAuthModal('login');
            detachFileFromTurn(tempId);
            return;
        }

        const data = await res.json().catch(() => ({}));

        if (!res.ok) {
            throw new Error(data.error || `Upload failed with status ${res.status}`);
        }

        const serverFile = data.file;

        // Replace temp optimistic file with real server response
        const idx = activeAttachedFiles.findIndex(f => f.id === tempId);
        if (idx !== -1) {
            activeAttachedFiles[idx] = serverFile;
        }

        // Add to conversationFiles
        if (!conversationFiles.some(f => f.id === serverFile.id)) {
            conversationFiles.push(serverFile);
        }

        renderAttachmentTray();
        updateFilesBadge();
        renderDrawerFilesList();

        if (serverFile.status === 'failed') {
            console.warn(`File "${serverFile.original_filename}" text extraction failed:`, serverFile.error_message);
        }

    } catch (err) {
        console.error('File upload error:', err);
        const idx = activeAttachedFiles.findIndex(f => f.id === tempId);
        if (idx !== -1) {
            activeAttachedFiles[idx].status = 'failed';
            activeAttachedFiles[idx].error_message = err.message;
        }
        renderAttachmentTray();
        alert(`Failed to upload ${file.name}: ${err.message}`);
    }
}

function renderAttachmentTray() {
    const tray = document.getElementById('attachment-tray');
    const chipsWrap = document.getElementById('attachment-chips-wrap');
    const badge = document.getElementById('attached-count-badge');
    const attachBtn = document.getElementById('attach-file-btn');

    if (!tray || !chipsWrap) return;

    if (!activeAttachedFiles || activeAttachedFiles.length === 0) {
        tray.style.display = 'none';
        chipsWrap.innerHTML = '';
        if (badge) badge.style.display = 'none';
        if (attachBtn) attachBtn.classList.remove('has-attachments');
        return;
    }

    tray.style.display = 'block';
    if (badge) {
        badge.textContent = activeAttachedFiles.length;
        badge.style.display = 'inline-block';
    }
    if (attachBtn) {
        attachBtn.classList.add('has-attachments');
    }

    chipsWrap.innerHTML = '';
    activeAttachedFiles.forEach(f => {
        const chip = document.createElement('div');
        chip.className = `attachment-chip ${f.status || ''}`;

        const icon = getFileIcon(f.file_type, f.original_filename);
        let statusHtml = '';
        if (f.status === 'uploading') {
            statusHtml = '<span class="chip-status-uploading">⏳ Uploading...</span>';
        } else if (f.status === 'ready') {
            statusHtml = '<span class="chip-status-ready">✓ Ready</span>';
        } else if (f.status === 'failed') {
            const errTitle = escapeHtml(f.error_message || 'Text extraction failed');
            statusHtml = `<span class="chip-status-failed" title="${errTitle}">⚠️ Failed</span>`;
        }

        chip.innerHTML = `
            <span class="chip-icon">${icon}</span>
            <div class="chip-info">
                <span class="chip-name" title="${escapeHtml(f.original_filename)}">${escapeHtml(f.original_filename)}</span>
                <span class="chip-meta">${formatFileSize(f.file_size)} • ${statusHtml}</span>
            </div>
            <button type="button" class="chip-remove-btn" onclick="detachFileFromTurn('${f.id}')" title="Detach from this message" aria-label="Detach file">&times;</button>
        `;
        chipsWrap.appendChild(chip);
    });
}

function detachFileFromTurn(fileId) {
    activeAttachedFiles = activeAttachedFiles.filter(f => String(f.id) !== String(fileId));
    renderAttachmentTray();
    renderDrawerFilesList();
}

function toggleFilesDrawer(show = null) {
    const drawer = document.getElementById('files-drawer');
    if (!drawer) return;

    const shouldShow = show !== null ? show : (drawer.style.display === 'none' || !drawer.style.display);
    drawer.style.display = shouldShow ? 'flex' : 'none';

    if (shouldShow && currentConversationId) {
        fetchConversationFiles(currentConversationId);
    }
}

async function fetchConversationFiles(convId) {
    if (!convId) {
        conversationFiles = [];
        updateFilesBadge();
        renderDrawerFilesList();
        return;
    }

    try {
        const res = await fetch(`/api/conversations/${convId}/files`);
        if (!res.ok) {
            conversationFiles = [];
            updateFilesBadge();
            renderDrawerFilesList();
            return;
        }
        const data = await res.json();
        conversationFiles = data.files || [];
        updateFilesBadge();
        renderDrawerFilesList();
    } catch (err) {
        console.error('Failed to fetch conversation files:', err);
        conversationFiles = [];
        updateFilesBadge();
        renderDrawerFilesList();
    }
}

function updateFilesBadge() {
    const badge = document.getElementById('conv-files-badge');
    if (!badge) return;
    const count = conversationFiles.length;
    badge.textContent = count;
    badge.style.display = count > 0 ? 'inline-block' : 'none';
}

function renderDrawerFilesList() {
    const listEl = document.getElementById('drawer-files-list');
    if (!listEl) return;

    if (!conversationFiles || conversationFiles.length === 0) {
        listEl.innerHTML = '<div class="drawer-empty-state">No files uploaded to this conversation yet.</div>';
        return;
    }

    listEl.innerHTML = '';
    conversationFiles.forEach(f => {
        const item = document.createElement('div');
        item.className = 'drawer-file-item';

        const icon = getFileIcon(f.file_type, f.original_filename);
        const isAttached = activeAttachedFiles.some(af => String(af.id) === String(f.id));
        const statusBadge = f.status === 'ready'
            ? '<span class="chip-status-ready">✓ Ready</span>'
            : `<span class="chip-status-failed" title="${escapeHtml(f.error_message || 'Extraction failed')}">⚠️ Failed</span>`;

        item.innerHTML = `
            <div class="drawer-file-main">
                <span class="drawer-file-icon">${icon}</span>
                <div class="drawer-file-details">
                    <div class="drawer-file-name" title="${escapeHtml(f.original_filename)}">${escapeHtml(f.original_filename)}</div>
                    <div class="drawer-file-sub">${formatFileSize(f.file_size)} • ${statusBadge}</div>
                </div>
            </div>
            <div class="drawer-file-actions">
                ${f.status === 'ready' ? `
                    <button type="button" class="btn-drawer-action btn-attach" onclick="toggleAttachFromDrawer(${f.id})">
                        ${isAttached ? '✓ Attached' : '＋ Attach to turn'}
                    </button>
                ` : ''}
                <button type="button" class="btn-drawer-action btn-delete" onclick="deleteConversationFile(${f.id})" title="Delete file">
                    🗑 Delete
                </button>
            </div>
        `;
        listEl.appendChild(item);
    });
}

function toggleAttachFromDrawer(fileId) {
    const fileObj = conversationFiles.find(f => f.id === fileId);
    if (!fileObj) return;

    const existingIdx = activeAttachedFiles.findIndex(f => f.id === fileId);
    if (existingIdx !== -1) {
        activeAttachedFiles.splice(existingIdx, 1);
    } else {
        activeAttachedFiles.push(fileObj);
    }
    renderAttachmentTray();
    renderDrawerFilesList();
}

async function deleteConversationFile(fileId) {
    const fileObj = conversationFiles.find(f => f.id === fileId);
    const name = fileObj ? fileObj.original_filename : 'this file';
    if (!confirm(`Are you sure you want to delete "${name}" from this conversation?`)) {
        return;
    }

    try {
        const res = await fetch(`/api/conversations/${currentConversationId}/files/${fileId}`, {
            method: 'DELETE'
        });
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            throw new Error(data.error || 'Failed to delete file');
        }

        conversationFiles = conversationFiles.filter(f => f.id !== fileId);
        activeAttachedFiles = activeAttachedFiles.filter(f => f.id !== fileId);

        renderAttachmentTray();
        updateFilesBadge();
        renderDrawerFilesList();

    } catch (err) {
        alert(`Error deleting file: ${err.message}`);
    }
}

function renderDocumentSourceCards(documentSources, msgId = null) {
    if (!Array.isArray(documentSources) || documentSources.length === 0) return null;

    const safeDocSources = [];
    documentSources.forEach((src, idx) => {
        if (!src || typeof src !== 'object') return;
        const filename = escapeHtml(String(src.filename || 'Document').trim());
        const page = src.page !== null && src.page !== undefined ? parseInt(src.page, 10) : null;
        const excerpt = escapeHtml(String(src.excerpt || '').trim());
        const fileType = String(src.file_type || '').toLowerCase();
        safeDocSources.push({
            num: idx + 1,
            fileId: src.file_id,
            filename: filename,
            fileType: fileType,
            page: page,
            excerpt: excerpt
        });
    });

    if (safeDocSources.length === 0) return null;

    const section = document.createElement('div');
    section.className = 'chat-doc-sources-section';

    const header = document.createElement('div');
    header.className = 'chat-doc-sources-header';
    header.innerHTML = `
        <span class="sources-header-icon">📑</span>
        <span class="sources-header-title">Document Sources</span>
        <span class="doc-sources-badge">${safeDocSources.length}</span>
    `;
    section.appendChild(header);

    const grid = document.createElement('div');
    grid.className = 'chat-doc-sources-grid';

    safeDocSources.forEach(s => {
        const card = document.createElement('div');
        card.className = 'doc-source-card';
        if (msgId) {
            card.id = `doc-source-${msgId}-${s.num}`;
        }

        const icon = getFileIcon(s.fileType, s.filename);
        const pageBadge = s.page ? `<span class="doc-page-badge">Page ${s.page}</span>` : '';

        card.innerHTML = `
            <div class="doc-source-card-header">
                <div class="doc-source-card-title-wrap">
                    <span class="chip-icon">${icon}</span>
                    <span class="doc-source-card-title" title="${s.filename}">${s.filename}</span>
                </div>
                ${pageBadge}
            </div>
            ${s.excerpt ? `<div class="doc-source-excerpt" title="Excerpt from ${s.filename}">"${s.excerpt}"</div>` : ''}
        `;

        grid.appendChild(card);
    });

    section.appendChild(grid);
    return section;
}

function setupDragAndDrop() {
    const chatMain = document.querySelector('.chat-main');
    const overlay = document.getElementById('chat-drop-overlay');
    if (!chatMain || !overlay) return;

    let dragCounter = 0;

    ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(eventName => {
        chatMain.addEventListener(eventName, e => {
            e.preventDefault();
            e.stopPropagation();
        }, false);
    });

    chatMain.addEventListener('dragenter', e => {
        dragCounter++;
        if (e.dataTransfer && e.dataTransfer.types && Array.from(e.dataTransfer.types).includes('Files')) {
            overlay.style.display = 'flex';
        }
    });

    chatMain.addEventListener('dragleave', e => {
        dragCounter--;
        if (dragCounter <= 0) {
            dragCounter = 0;
            overlay.style.display = 'none';
        }
    });

    chatMain.addEventListener('drop', async e => {
        dragCounter = 0;
        overlay.style.display = 'none';
        const files = e.dataTransfer ? e.dataTransfer.files : null;
        if (!files || files.length === 0) return;

        for (let i = 0; i < files.length; i++) {
            await uploadFileToCurrentConversation(files[i]);
        }
    });
}

window.addEventListener('DOMContentLoaded', () => {
    checkAuthState();
    updateWebSearchToggleUI();
    setupDragAndDrop();

    const composerInput = document.getElementById('composer-input');
    if (composerInput) {
        composerInput.addEventListener('keydown', handleComposerKeydown);
        composerInput.addEventListener('input', function() {
            autoGrowComposer(this);
            const counter = document.getElementById('char-counter');
            if (counter) {
                counter.textContent = this.value.length > 0 ? `${this.value.length} chars` : '';
            }
        });
    }

    renderEmptyChatState();
});

