"""
ClintFlow Database Layer (Phase 2A, Phase 2B, Phase 2C & Phase 3A)

Provides a clean, modular SQLite database interface using Python's built-in sqlite3,
hashlib, and secrets modules.
Handles connection management, foreign key enforcement, schema initialization,
secure PBKDF2 password hashing, server-side session management,
parameterized queries for users, sessions, documents, usage tracking,
and persistent conversations & messages (Phase 3A).
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import os
import secrets
import sqlite3
import sys

# Default database file path (in the same directory as this module, gitignored)
DEFAULT_DB_PATH = os.environ.get(
    "DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "clintflow.db")
)


def get_db_path(db_path=None):
    """Returns the effective database path."""
    return db_path or DEFAULT_DB_PATH


@contextmanager
def get_db(db_path=None):
    """
    Context manager for SQLite database connections.
    - Enables foreign key constraint enforcement (PRAGMA foreign_keys = ON).
    - Sets sqlite3.Row row_factory for dict-like column access.
    - Automatically commits on clean exit, rolls back on exception, and closes connection.
    """
    path = get_db_path(db_path)
    # Ensure directory exists if path contains directories
    db_dir = os.path.dirname(path)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)

    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    # Foreign key enforcement is disabled by default in SQLite and must be enabled per connection
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path=None):
    """
    Initializes the SQLite database schema if tables do not already exist.
    Creates:
      1. users: id, email, password_hash (strictly hashed, no plaintext), created_at
      2. sessions: id (secure token), user_id (FK to users), created_at, expires_at
      3. documents: id, user_id (FK to users), title, content, created_at, updated_at
      4. usage_records: id, user_id (FK to users), action, amount, created_at
      5. conversations: id, user_id (FK to users), title, created_at, updated_at
      6. messages: id, conversation_id (FK to conversations), role, content, created_at
      Plus appropriate indexes and updated_at triggers for documents and conversations.
    """
    schema_sql = """
    -- Users table (stores credentials, strictly password hashes)
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT UNIQUE NOT NULL COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
    );

    -- Sessions table (server-side authenticated sessions)
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        expires_at TIMESTAMP NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    -- Documents / generations table
    CREATE TABLE IF NOT EXISTS documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    -- Usage records table (tokens/words/actions tracking)
    CREATE TABLE IF NOT EXISTS usage_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        action TEXT NOT NULL,
        amount INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    -- Conversations table (Phase 3A: persistent conversational threads)
    CREATE TABLE IF NOT EXISTS conversations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    -- Messages table (Phase 3A: ordered messages within conversations)
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id INTEGER NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'system')),
        content TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );

    -- Indexes for efficient queries
    CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
    CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
    CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at);
    CREATE INDEX IF NOT EXISTS idx_documents_user_id ON documents(user_id);
    CREATE INDEX IF NOT EXISTS idx_documents_created_at ON documents(created_at);
    CREATE INDEX IF NOT EXISTS idx_usage_records_user_id ON usage_records(user_id);
    CREATE INDEX IF NOT EXISTS idx_usage_records_created_at ON usage_records(created_at);
    CREATE INDEX IF NOT EXISTS idx_conversations_user_id ON conversations(user_id);
    CREATE INDEX IF NOT EXISTS idx_conversations_updated_at ON conversations(updated_at);
    CREATE INDEX IF NOT EXISTS idx_messages_conversation_id ON messages(conversation_id);

    -- Trigger to automatically update updated_at on document edit
    CREATE TRIGGER IF NOT EXISTS trg_documents_updated_at
    AFTER UPDATE ON documents
    FOR EACH ROW
    BEGIN
        UPDATE documents SET updated_at = CURRENT_TIMESTAMP WHERE id = OLD.id;
    END;

    -- Trigger to automatically update updated_at on conversation edit
    CREATE TRIGGER IF NOT EXISTS trg_conversations_updated_at
    AFTER UPDATE ON conversations
    FOR EACH ROW
    WHEN OLD.updated_at = NEW.updated_at
    BEGIN
        UPDATE conversations SET updated_at = CURRENT_TIMESTAMP WHERE id = OLD.id;
    END;

    -- Trigger to automatically update conversation updated_at when a new message is inserted
    CREATE TRIGGER IF NOT EXISTS trg_messages_update_conversation_timestamp
    AFTER INSERT ON messages
    FOR EACH ROW
    BEGIN
        UPDATE conversations SET updated_at = CURRENT_TIMESTAMP WHERE id = NEW.conversation_id;
    END;
    """
    with get_db(db_path) as conn:
        conn.executescript(schema_sql)
    return True



# -------------------------------------------------------------------
# Password Security (Standard Library Only: hashlib & secrets)
# -------------------------------------------------------------------

def hash_password(password: str) -> str:
    """
    Hashes a password using PBKDF2-HMAC-SHA256 with 600,000 iterations
    and a cryptographically random 16-byte salt.
    Format: pbkdf2_sha256$<iterations>$<salt_hex>$<key_hex>
    """
    salt = secrets.token_hex(16)
    iterations = 600000
    key = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt),
        iterations
    )
    return f"pbkdf2_sha256${iterations}${salt}${key.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """
    Verifies a password against a stored PBKDF2-HMAC-SHA256 hash.
    Uses secrets.compare_digest for constant-time comparison to prevent timing attacks.
    """
    try:
        parts = stored_hash.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        key_hex = parts[3]
        calculated_key = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            iterations
        )
        return secrets.compare_digest(calculated_key.hex(), key_hex)
    except Exception:
        return False


# -------------------------------------------------------------------
# User Query Helpers
# -------------------------------------------------------------------

def create_user(email: str, password_hash: str, db_path=None) -> int:
    """
    Creates a new user record.
    NOTE: password_hash must always be a securely computed hash, never plaintext.
    Returns the newly created user's ID.
    Raises sqlite3.IntegrityError if email already exists.
    """
    query = """
    INSERT INTO users (email, password_hash)
    VALUES (?, ?);
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (email.strip().lower(), password_hash))
        return cursor.lastrowid


def get_user_by_email(email: str, db_path=None):
    """Retrieves a user row by email, or None if not found."""
    query = "SELECT id, email, password_hash, created_at FROM users WHERE email = ?;"
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (email.strip().lower(),))
        return cursor.fetchone()


def get_user_by_id(user_id: int, db_path=None):
    """Retrieves a user row by ID, or None if not found."""
    query = "SELECT id, email, password_hash, created_at FROM users WHERE id = ?;"
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (user_id,))
        return cursor.fetchone()


# -------------------------------------------------------------------
# Session Query Helpers
# -------------------------------------------------------------------

def create_session(token: str, user_id: int, expires_in_seconds: int = 604800, db_path=None):
    """
    Stores an authenticated session in the database.
    Default expiry is 7 days (604,800 seconds).
    """
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds)).strftime("%Y-%m-%d %H:%M:%S")
    query = """
    INSERT INTO sessions (id, user_id, expires_at)
    VALUES (?, ?, ?);
    """
    with get_db(db_path) as conn:
        conn.execute(query, (token, user_id, expires_at))


def get_user_from_session(token: str, db_path=None):
    """
    Retrieves safe user information from an active, non-expired session.
    Never returns password_hash.
    Returns a dict with {"id": ..., "email": ..., "created_at": ...} or None.
    """
    if not token or not isinstance(token, str):
        return None
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    query = """
    SELECT u.id, u.email, u.created_at
    FROM sessions s
    JOIN users u ON s.user_id = u.id
    WHERE s.id = ? AND s.expires_at > ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (token, now_str))
        row = cursor.fetchone()
        if row:
            return {
                "id": row["id"],
                "email": row["email"],
                "created_at": row["created_at"]
            }
        return None


def delete_session(token: str, db_path=None):
    """Deletes a session record on logout."""
    if not token:
        return
    query = "DELETE FROM sessions WHERE id = ?;"
    with get_db(db_path) as conn:
        conn.execute(query, (token,))


def cleanup_expired_sessions(db_path=None) -> int:
    """Removes all expired sessions from the database. Returns count of deleted rows."""
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    query = "DELETE FROM sessions WHERE expires_at <= ?;"
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (now_str,))
        return cursor.rowcount


# -------------------------------------------------------------------
# Document / Generation Query Helpers
# -------------------------------------------------------------------

def create_document(title: str, content: str, user_id: int = None, db_path=None) -> int:
    """
    Creates a new generated document record.
    user_id can be None for anonymous/guest generations.
    Returns the document ID.
    """
    query = """
    INSERT INTO documents (title, content, user_id)
    VALUES (?, ?, ?);
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (title, content, user_id))
        return cursor.lastrowid


def get_document_by_id(document_id: int, db_path=None):
    """Retrieves a document row by ID, or None if not found."""
    query = """
    SELECT id, user_id, title, content, created_at, updated_at
    FROM documents
    WHERE id = ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (document_id,))
        return cursor.fetchone()


def list_documents(user_id: int = None, limit: int = 20, db_path=None) -> list:
    """Lists recent documents, optionally filtered by user_id."""
    if user_id is not None:
        query = """
        SELECT id, user_id, title, content, created_at, updated_at
        FROM documents
        WHERE user_id = ?
        ORDER BY created_at DESC
        LIMIT ?;
        """
        params = (user_id, limit)
    else:
        query = """
        SELECT id, user_id, title, content, created_at, updated_at
        FROM documents
        ORDER BY created_at DESC
        LIMIT ?;
        """
        params = (limit,)

    with get_db(db_path) as conn:
        cursor = conn.execute(query, params)
        return cursor.fetchall()


def list_user_documents_metadata(user_id: int, limit: int = 50, db_path=None) -> list:
    """
    Returns metadata-only list of documents belonging to user_id.
    Omits content to avoid large payload transfers for history lists.
    Strictly bounded by user_id — never returns other users' documents.
    """
    query = """
    SELECT id, title, created_at, updated_at
    FROM documents
    WHERE user_id = ?
    ORDER BY created_at DESC
    LIMIT ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (user_id, limit))
        rows = cursor.fetchall()
        return [
            {
                "id": row["id"],
                "title": row["title"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]


def get_user_document(document_id: int, user_id: int, db_path=None):
    """
    Retrieves a single document's full content ONLY if it belongs to user_id.
    Returns None if not found or owned by a different user.
    Never exposes other users' data.
    """
    query = """
    SELECT id, user_id, title, content, created_at, updated_at
    FROM documents
    WHERE id = ? AND user_id = ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (document_id, user_id))
        row = cursor.fetchone()
        if row:
            return {
                "id": row["id"],
                "title": row["title"],
                "content": row["content"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        return None


def delete_user_document(document_id: int, user_id: int, db_path=None) -> bool:
    """
    Deletes a document ONLY if it belongs to user_id.
    Returns True if a row was deleted, False if not found or not owned by user_id.
    Never deletes another user's document.
    """
    query = "DELETE FROM documents WHERE id = ? AND user_id = ?;"
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (document_id, user_id))
        return cursor.rowcount > 0



# -------------------------------------------------------------------
# Usage Records Helpers
# -------------------------------------------------------------------

def create_usage_record(action: str, amount: int = 1, user_id: int = None, db_path=None) -> int:
    """
    Logs an action / count in the usage records table.
    user_id can be None for guest usage.
    Returns the record ID.
    """
    query = """
    INSERT INTO usage_records (action, amount, user_id)
    VALUES (?, ?, ?);
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (action, amount, user_id))
        return cursor.lastrowid


def get_user_usage_total(user_id: int = None, action: str = None, db_path=None) -> int:
    """Calculates total usage amount, optionally filtered by user_id and/or action."""
    conditions = []
    params = []
    if user_id is not None:
        conditions.append("user_id = ?")
        params.append(user_id)
    if action is not None:
        conditions.append("action = ?")
        params.append(action)

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    query = f"SELECT COALESCE(SUM(amount), 0) AS total FROM usage_records {where_clause};"

    with get_db(db_path) as conn:
        cursor = conn.execute(query, tuple(params))
        row = cursor.fetchone()
        return row["total"] if row else 0


# -------------------------------------------------------------------
# Conversations & Messages Helpers (Phase 3A)
# -------------------------------------------------------------------

def create_conversation(user_id: int, title: str = "New Chat", db_path=None) -> int:
    """
    Creates a new conversation thread belonging to user_id.
    Returns the newly created conversation ID.
    Raises sqlite3.IntegrityError if user_id does not exist.
    """
    safe_title = (title or "").strip() or "New Chat"
    query = """
    INSERT INTO conversations (user_id, title)
    VALUES (?, ?);
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (user_id, safe_title))
        return cursor.lastrowid


def list_user_conversations(user_id: int, limit: int = 50, db_path=None) -> list:
    """
    Returns a list of conversation metadata dicts for the specified user,
    ordered by updated_at DESC (most recently active first).
    Strictly filtered by user_id to enforce data isolation.
    """
    query = """
    SELECT id, user_id, title, created_at, updated_at
    FROM conversations
    WHERE user_id = ?
    ORDER BY updated_at DESC, id DESC
    LIMIT ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (user_id, limit))
        rows = cursor.fetchall()
        return [
            {
                "id": row["id"],
                "user_id": row["user_id"],
                "title": row["title"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]


def get_user_conversation(conversation_id: int, user_id: int, db_path=None):
    """
    Retrieves a single conversation record ONLY if it belongs to user_id.
    Returns None if not found or if owned by another user, keeping unauthorized
    and nonexistent conversation IDs indistinguishable.
    """
    query = """
    SELECT id, user_id, title, created_at, updated_at
    FROM conversations
    WHERE id = ? AND user_id = ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (conversation_id, user_id))
        row = cursor.fetchone()
        if row:
            return {
                "id": row["id"],
                "user_id": row["user_id"],
                "title": row["title"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        return None


def delete_user_conversation(conversation_id: int, user_id: int, db_path=None) -> bool:
    """
    Deletes a conversation ONLY if it belongs to user_id.
    With foreign keys enabled, this cascades to delete all messages belonging to this conversation.
    Returns True if deleted, False if not found or not owned by user_id.
    """
    query = "DELETE FROM conversations WHERE id = ? AND user_id = ?;"
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (conversation_id, user_id))
        return cursor.rowcount > 0


def update_conversation_title(conversation_id: int, user_id: int, title: str, db_path=None) -> bool:
    """
    Updates the title of a conversation owned by user_id.
    Returns True if updated, False if not found or unauthorized.
    """
    safe_title = (title or "").strip() or "New Chat"
    query = """
    UPDATE conversations
    SET title = ?
    WHERE id = ? AND user_id = ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (safe_title, conversation_id, user_id))
        return cursor.rowcount > 0


def add_message(conversation_id: int, role: str, content: str, db_path=None) -> int:
    """
    Appends a message to a conversation.
    Role must be one of 'user', 'assistant', 'system'.
    Returns the newly created message ID.
    Automatically updates the parent conversation's updated_at timestamp via trigger.
    Raises sqlite3.IntegrityError if conversation_id does not exist or role is invalid.
    """
    if role not in ("user", "assistant", "system"):
        raise ValueError(f"Invalid message role '{role}'. Must be 'user', 'assistant', or 'system'.")
    query = """
    INSERT INTO messages (conversation_id, role, content)
    VALUES (?, ?, ?);
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (conversation_id, role, str(content)))
        return cursor.lastrowid


def get_conversation_messages(conversation_id: int, user_id: int, db_path=None):
    """
    Retrieves all messages for a conversation in chronological order,
    ONLY if the conversation belongs to user_id.
    Returns None if conversation does not exist or belongs to another user.
    Returns a list of message dicts (may be empty) if authorized.
    """
    # Verify ownership through conversations table first
    conv = get_user_conversation(conversation_id, user_id, db_path=db_path)
    if conv is None:
        return None

    query = """
    SELECT id, conversation_id, role, content, created_at
    FROM messages
    WHERE conversation_id = ?
    ORDER BY created_at ASC, id ASC;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (conversation_id,))
        rows = cursor.fetchall()
        return [
            {
                "id": row["id"],
                "conversation_id": row["conversation_id"],
                "role": row["role"],
                "content": row["content"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]


if __name__ == "__main__":
    print("[INFO] Initializing ClintFlow database...")
    init_db()
    print(f"[SUCCESS] ClintFlow database initialized successfully at: {get_db_path()}")
