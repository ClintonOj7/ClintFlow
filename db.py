"""
ClintFlow Database Layer (Phase 2A, 2B, 2C, 3A, 4B & Phase 5B)

Provides a clean, modular SQLite database interface using Python's built-in sqlite3,
hashlib, and secrets modules.
Handles connection management, foreign key enforcement, schema initialization,
secure PBKDF2 password hashing, server-side session management,
parameterized queries for users, sessions, documents, usage tracking,
persistent conversations & messages (Phase 3A), optional web-search
source metadata attached to assistant messages (Phase 4B), and
secure conversation file attachment metadata (Phase 5B).
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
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


@contextmanager
def get_immediate_db(db_path=None):
    """
    Context manager for atomic SQLite write transactions using BEGIN IMMEDIATE.
    Acquires a write lock before any reads so concurrent quota checks and
    reservations are strictly serialized.
    """
    path = get_db_path(db_path)
    db_dir = os.path.dirname(path)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)

    conn = sqlite3.connect(path, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
        conn.execute("COMMIT;")
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass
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

    # Run additive Phase 4B, Phase 5B, Stage 5E, Phase 6A, Phase 6B.1, 6B.3, 6B.4, and 6C.2 migrations (idempotent — safe on existing databases)
    migrate_messages_add_sources(db_path)
    migrate_phase5b_files(db_path)
    migrate_messages_add_document_sources(db_path)
    migrate_phase6a_usage_indexes(db_path)
    migrate_phase6b_foundation(db_path)
    migrate_phase6b3_reservations(db_path)
    migrate_phase6b4_storage_reservations(db_path)
    migrate_phase6c2_billing_foundation(db_path)

    return True


# -------------------------------------------------------------------
# Phase 4B Migration: Optional sources column on messages
# -------------------------------------------------------------------

def migrate_messages_add_sources(db_path=None):
    """
    Phase 4B: Adds an optional 'sources' column (TEXT, nullable) to the messages
    table to store JSON-serialised web-search source metadata.

    Idempotent — safe to run on databases that already have the column.
    SQLite does not support ALTER TABLE … ADD COLUMN IF NOT EXISTS, so we catch
    the 'duplicate column name' OperationalError and treat it as a no-op.
    All existing rows will receive NULL for the new column automatically.
    """
    with get_db(db_path) as conn:
        try:
            conn.execute("ALTER TABLE messages ADD COLUMN sources TEXT DEFAULT NULL;")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise


def migrate_messages_add_document_sources(db_path=None):
    """
    Stage 5E: Adds an optional 'document_sources' column (TEXT, nullable) to the
    messages table to persist JSON-serialised retrieved document source attribution.

    Idempotent — safe to run on databases that already have the column.
    All existing rows receive NULL for the new column without data loss.
    """
    with get_db(db_path) as conn:
        try:
            conn.execute("ALTER TABLE messages ADD COLUMN document_sources TEXT DEFAULT NULL;")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise


def migrate_phase5b_files(db_path=None):
    """
    Phase 5B: Adds conversation_files table with foreign key cascades and indexes,
    and adds an optional 'file_ids' column (TEXT, nullable) to messages table.

    Idempotent — safe to run on existing databases repeatedly.
    """
    schema_sql = """
    CREATE TABLE IF NOT EXISTS conversation_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        storage_id TEXT UNIQUE NOT NULL,
        original_filename TEXT NOT NULL,
        file_type TEXT NOT NULL,
        mime_type TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        extracted_text TEXT DEFAULT NULL,
        text_length INTEGER DEFAULT 0,
        status TEXT NOT NULL CHECK(status IN ('uploaded', 'ready', 'failed')),
        error_message TEXT DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE INDEX IF NOT EXISTS idx_files_conversation_id ON conversation_files(conversation_id);
    CREATE INDEX IF NOT EXISTS idx_files_user_id ON conversation_files(user_id);
    """
    with get_db(db_path) as conn:
        conn.executescript(schema_sql)
        try:
            conn.execute("ALTER TABLE messages ADD COLUMN file_ids TEXT DEFAULT NULL;")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise


def migrate_phase6a_usage_indexes(db_path=None):
    """
    Phase 6A: Adds composite index on usage_records(user_id, created_at) for
    efficient monthly usage aggregation. Idempotent and preserves existing records.
    """
    with get_db(db_path) as conn:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_usage_records_user_created "
            "ON usage_records(user_id, created_at);"
        )


def migrate_phase6b_foundation(db_path=None):
    """
    Phase 6B.1: Creates plans, plan_prices, subscriptions, and user_period_usage tables,
    seeds Free/Pro/Business plans idempotently, and assigns a Free subscription to any
    existing user without a subscription. Safe to run repeatedly.
    """
    schema_sql = """
    CREATE TABLE IF NOT EXISTS plans (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT,
        monthly_word_limit INTEGER,
        monthly_web_search_limit INTEGER,
        storage_limit_bytes INTEGER NOT NULL,
        max_file_size_bytes INTEGER NOT NULL,
        entitlements_json TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1))
    );

    CREATE TABLE IF NOT EXISTS plan_prices (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        plan_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        interval TEXT NOT NULL CHECK(interval IN ('monthly', 'annual')),
        amount_minor INTEGER NOT NULL CHECK(amount_minor >= 0),
        provider TEXT NOT NULL CHECK(provider IN ('paystack', 'flutterwave', 'stripe', 'system')),
        provider_plan_code TEXT,
        UNIQUE(plan_id, currency, interval, provider),
        FOREIGN KEY (plan_id) REFERENCES plans(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS subscriptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        plan_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('active', 'past_due', 'canceled', 'expired', 'trialing')),
        provider TEXT DEFAULT 'system',
        provider_customer_id TEXT,
        provider_subscription_id TEXT,
        currency TEXT NOT NULL DEFAULT 'NGN',
        current_period_start TIMESTAMP NOT NULL,
        current_period_end TIMESTAMP,
        cancel_at_period_end INTEGER NOT NULL DEFAULT 0 CHECK(cancel_at_period_end IN (0, 1)),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY (plan_id) REFERENCES plans(id)
    );

    CREATE TABLE IF NOT EXISTS user_period_usage (
        user_id INTEGER NOT NULL,
        period_start TEXT NOT NULL,
        words_used INTEGER NOT NULL DEFAULT 0 CHECK(words_used >= 0),
        web_searches_used INTEGER NOT NULL DEFAULT 0 CHECK(web_searches_used >= 0),
        PRIMARY KEY (user_id, period_start),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE INDEX IF NOT EXISTS idx_plan_prices_plan_id ON plan_prices(plan_id);
    CREATE INDEX IF NOT EXISTS idx_subscriptions_user_id ON subscriptions(user_id);
    CREATE INDEX IF NOT EXISTS idx_subscriptions_status ON subscriptions(status);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_subscriptions_one_active_per_user
        ON subscriptions(user_id) WHERE status IN ('active', 'trialing', 'past_due');

    CREATE TRIGGER IF NOT EXISTS trg_subscriptions_updated_at
    AFTER UPDATE ON subscriptions
    FOR EACH ROW
    WHEN OLD.updated_at = NEW.updated_at
    BEGIN
        UPDATE subscriptions SET updated_at = CURRENT_TIMESTAMP WHERE id = OLD.id;
    END;
    """

    seed_plans = [
        (
            "free",
            "Free",
            "Starter plan with core AI writing and document chat.",
            5000,
            20,
            25 * 1024 * 1024,
            10 * 1024 * 1024,
            json.dumps({
                "web_search": True,
                "doc_upload": True,
                "seo_boost": False,
                "export_markdown": True,
                "export_json": False,
                "priority_support": False,
            }),
            1,
        ),
        (
            "pro",
            "Pro",
            "For professionals needing higher word, search, and storage allowances.",
            50000,
            200,
            250 * 1024 * 1024,
            10 * 1024 * 1024,
            json.dumps({
                "web_search": True,
                "doc_upload": True,
                "seo_boost": True,
                "export_markdown": True,
                "export_json": True,
                "priority_support": True,
            }),
            1,
        ),
        (
            "business",
            "Business",
            "High-capacity plan for teams and heavy document workflows.",
            250000,
            1000,
            1024 * 1024 * 1024,
            10 * 1024 * 1024,
            json.dumps({
                "web_search": True,
                "doc_upload": True,
                "seo_boost": True,
                "export_markdown": True,
                "export_json": True,
                "priority_support": True,
            }),
            1,
        ),
    ]

    start_sql, end_sql, _, _ = get_utc_month_boundaries()

    with get_db(db_path) as conn:
        conn.executescript(schema_sql)
        conn.executemany(
            """
            INSERT OR IGNORE INTO plans (
                id, name, description, monthly_word_limit, monthly_web_search_limit,
                storage_limit_bytes, max_file_size_bytes, entitlements_json, is_active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            seed_plans,
        )
        conn.execute(
            """
            INSERT INTO subscriptions (
                user_id, plan_id, status, provider, currency,
                current_period_start, current_period_end, cancel_at_period_end
            )
            SELECT u.id, 'free', 'active', 'system', 'NGN', ?, ?, 0
            FROM users u
            WHERE NOT EXISTS (
                SELECT 1 FROM subscriptions s WHERE s.user_id = u.id
            );
            """,
            (start_sql, end_sql),
        )


def migrate_phase6b3_reservations(db_path=None):
    """
    Phase 6B.3: Creates quota_reservations table to track atomic word and web_search
    reservations across their lifecycle (reserved -> finalized | released).
    Idempotent and preserves all existing data.
    """
    schema_sql = """
    CREATE TABLE IF NOT EXISTS quota_reservations (
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        period_start TEXT NOT NULL,
        usage_type TEXT NOT NULL CHECK(usage_type IN ('words', 'web_search')),
        reserved_amount INTEGER NOT NULL CHECK(reserved_amount > 0),
        finalized_amount INTEGER DEFAULT NULL CHECK(finalized_amount IS NULL OR finalized_amount >= 0),
        status TEXT NOT NULL CHECK(status IN ('reserved', 'finalized', 'released')),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE INDEX IF NOT EXISTS idx_quota_reservations_user_period
        ON quota_reservations(user_id, period_start, status);

    CREATE TRIGGER IF NOT EXISTS trg_quota_reservations_updated_at
    AFTER UPDATE ON quota_reservations
    FOR EACH ROW
    WHEN OLD.updated_at = NEW.updated_at
    BEGIN
        UPDATE quota_reservations SET updated_at = CURRENT_TIMESTAMP WHERE id = OLD.id;
    END;
    """
    with get_db(db_path) as conn:
        conn.executescript(schema_sql)


def migrate_phase6b4_storage_reservations(db_path=None):
    """
    Phase 6B.4: Creates storage_reservations table for atomic concurrent file
    upload storage enforcement. Idempotent and preserves existing data.
    """
    schema_sql = """
    CREATE TABLE IF NOT EXISTS storage_reservations (
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes > 0),
        status TEXT NOT NULL CHECK(status IN ('reserved', 'finalized', 'released')),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE INDEX IF NOT EXISTS idx_storage_reservations_user_status
        ON storage_reservations(user_id, status);
    """
    with get_db(db_path) as conn:
        conn.executescript(schema_sql)


def migrate_phase6c2_billing_foundation(db_path=None):
    """
    Phase 6C.2: Enhances plan_prices (is_active) and subscriptions (plan_price_id),
    and creates payment_transactions and billing_events tables with strict constraints
    and audit-preserving foreign keys. Idempotent and safe on existing databases.
    """
    schema_sql = """
    CREATE TABLE IF NOT EXISTS payment_transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER DEFAULT NULL,
        subscription_id INTEGER DEFAULT NULL,
        plan_id TEXT DEFAULT NULL,
        plan_price_id INTEGER DEFAULT NULL,
        interval TEXT NOT NULL CHECK(interval IN ('monthly', 'annual')),
        currency TEXT NOT NULL CHECK(length(trim(currency)) > 0),
        amount_minor INTEGER NOT NULL CHECK(amount_minor >= 0),
        provider TEXT NOT NULL CHECK(length(trim(provider)) > 0),
        provider_reference TEXT UNIQUE NOT NULL CHECK(length(trim(provider_reference)) > 0),
        provider_transaction_id TEXT DEFAULT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending', 'succeeded', 'failed', 'refunded', 'partially_refunded')),
        refunded_amount_minor INTEGER NOT NULL DEFAULT 0 CHECK(refunded_amount_minor >= 0 AND refunded_amount_minor <= amount_minor),
        verified_at TIMESTAMP DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL,
        FOREIGN KEY (subscription_id) REFERENCES subscriptions(id) ON DELETE SET NULL,
        FOREIGN KEY (plan_id) REFERENCES plans(id) ON DELETE SET NULL,
        FOREIGN KEY (plan_price_id) REFERENCES plan_prices(id) ON DELETE SET NULL
    );

    CREATE INDEX IF NOT EXISTS idx_payment_tx_user_id ON payment_transactions(user_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_payment_tx_subscription_id ON payment_transactions(subscription_id);
    CREATE INDEX IF NOT EXISTS idx_payment_tx_provider_ref ON payment_transactions(provider, provider_reference);

    CREATE TRIGGER IF NOT EXISTS trg_payment_transactions_updated_at
    AFTER UPDATE ON payment_transactions
    FOR EACH ROW
    WHEN OLD.updated_at = NEW.updated_at
    BEGIN
        UPDATE payment_transactions SET updated_at = CURRENT_TIMESTAMP WHERE id = OLD.id;
    END;

    CREATE TABLE IF NOT EXISTS billing_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT NOT NULL CHECK(length(trim(provider)) > 0),
        provider_event_id TEXT NOT NULL CHECK(length(trim(provider_event_id)) > 0),
        event_type TEXT NOT NULL CHECK(length(trim(event_type)) > 0),
        payload_json TEXT NOT NULL,
        processing_status TEXT NOT NULL CHECK(processing_status IN ('pending', 'processing', 'processed', 'failed')),
        received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
        processing_started_at TIMESTAMP DEFAULT NULL,
        processed_at TIMESTAMP DEFAULT NULL,
        last_error TEXT DEFAULT NULL,
        UNIQUE(provider, provider_event_id)
    );

    CREATE INDEX IF NOT EXISTS idx_billing_events_status ON billing_events(processing_status);
    CREATE INDEX IF NOT EXISTS idx_billing_events_received_at ON billing_events(received_at);
    """

    with get_db(db_path) as conn:
        for alter_sql in (
            "ALTER TABLE plan_prices ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1));",
            "ALTER TABLE subscriptions ADD COLUMN plan_price_id INTEGER DEFAULT NULL REFERENCES plan_prices(id) ON DELETE SET NULL;",
        ):
            try:
                conn.execute(alter_sql)
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        conn.executescript(schema_sql)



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
    Creates a new user record and assigns an initial Free subscription.
    NOTE: password_hash must always be a securely computed hash, never plaintext.
    Returns the newly created user's ID.
    Raises sqlite3.IntegrityError if email already exists.
    """
    query = """
    INSERT INTO users (email, password_hash)
    VALUES (?, ?);
    """
    start_sql, end_sql, _, _ = get_utc_month_boundaries()
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (email.strip().lower(), password_hash))
        user_id = cursor.lastrowid
        conn.execute(
            """
            INSERT INTO subscriptions (
                user_id, plan_id, status, provider, currency,
                current_period_start, current_period_end, cancel_at_period_end
            )
            SELECT ?, 'free', 'active', 'system', 'NGN', ?, ?, 0
            WHERE EXISTS (SELECT 1 FROM plans WHERE id = 'free');
            """,
            (user_id, start_sql, end_sql),
        )
        return user_id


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


def get_utc_month_boundaries(reference_time: datetime = None) -> tuple:
    """
    Returns UTC calendar month boundaries for the given reference_time (or now in UTC).
    Returns: (start_sql, end_sql, start_iso, end_iso)
    """
    if reference_time is None:
        dt = datetime.now(timezone.utc)
    elif reference_time.tzinfo is None:
        dt = reference_time.replace(tzinfo=timezone.utc)
    else:
        dt = reference_time.astimezone(timezone.utc)

    period_start = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if period_start.month == 12:
        period_end = period_start.replace(year=period_start.year + 1, month=1)
    else:
        period_end = period_start.replace(month=period_start.month + 1)

    return (
        period_start.strftime("%Y-%m-%d %H:%M:%S"),
        period_end.strftime("%Y-%m-%d %H:%M:%S"),
        period_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        period_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def get_user_monthly_usage(user_id: int, reference_time: datetime = None, db_path=None) -> dict:
    """
    Aggregates an authenticated user's usage for the current UTC calendar month.
    Returns total_words_used, words_by_action, web_searches_used, period_start, and period_end.
    """
    if user_id is None:
        raise ValueError("user_id is required for monthly usage aggregation.")

    start_sql, end_sql, start_iso, end_iso = get_utc_month_boundaries(reference_time)
    query = """
    SELECT action, COALESCE(SUM(amount), 0) AS total
    FROM usage_records
    WHERE user_id = ? AND created_at >= ? AND created_at < ?
    GROUP BY action;
    """
    words_by_action = {}
    total_words_used = 0
    web_searches_used = 0

    with get_db(db_path) as conn:
        cursor = conn.execute(query, (user_id, start_sql, end_sql))
        for row in cursor.fetchall():
            action = row["action"]
            total = int(row["total"] or 0)
            if action == "web_search":
                web_searches_used += total
            else:
                words_by_action[action] = total
                total_words_used += total

    return {
        "period_start": start_iso,
        "period_end": end_iso,
        "total_words_used": total_words_used,
        "words_by_action": words_by_action,
        "web_searches_used": web_searches_used,
    }


def get_user_storage_bytes(user_id: int, db_path=None) -> int:
    """
    Calculates total uploaded conversation file storage in bytes for a specific user
    by summing conversation_files.file_size.
    """
    if user_id is None:
        raise ValueError("user_id is required for storage calculation.")

    query = "SELECT COALESCE(SUM(file_size), 0) AS total_bytes FROM conversation_files WHERE user_id = ?;"
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (user_id,))
        row = cursor.fetchone()
        return int(row["total_bytes"]) if row and row["total_bytes"] is not None else 0


# -------------------------------------------------------------------
# Phase 6B.2: Entitlement & Quota Read-Only Helpers
# -------------------------------------------------------------------

_ENTITLED_SUBSCRIPTION_STATUSES = ("active", "trialing")


def _is_valid_user_id(user_id) -> bool:
    return not isinstance(user_id, bool) and isinstance(user_id, int) and user_id > 0


def parse_plan_entitlements(entitlements_json) -> dict:
    """
    Safely parses a plan's entitlements_json string.
    Malformed JSON, non-dict values, or non-boolean flags fail closed.
    """
    if not isinstance(entitlements_json, str) or not entitlements_json.strip():
        return {}
    try:
        parsed = json.loads(entitlements_json)
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(k): True
        for k, v in parsed.items()
        if isinstance(k, str) and isinstance(v, bool) and v is True
    }


def list_available_plans(db_path=None) -> list:
    """
    Returns active public plans and their limits/entitlements.
    Never exposes internal subscription IDs, customer IDs, or provider credentials.
    """
    query = """
    SELECT id, name, description, monthly_word_limit, monthly_web_search_limit,
           storage_limit_bytes, max_file_size_bytes, entitlements_json
    FROM plans
    WHERE is_active = 1
    ORDER BY COALESCE(monthly_word_limit, 999999999) ASC, id ASC;
    """
    plans = []
    with get_db(db_path) as conn:
        for row in conn.execute(query).fetchall():
            plans.append({
                "id": row["id"],
                "name": row["name"],
                "description": row["description"],
                "monthly_word_limit": row["monthly_word_limit"],
                "monthly_web_search_limit": row["monthly_web_search_limit"],
                "storage_limit_bytes": int(row["storage_limit_bytes"]),
                "max_file_size_bytes": int(row["max_file_size_bytes"]),
                "entitlements": parse_plan_entitlements(row["entitlements_json"]),
            })
    return plans


def resolve_user_plan(user_id, db_path=None) -> dict:
    """
    Resolves a registered user's effective subscription plan using a conservative
    interim policy: only 'active' and 'trialing' subscriptions with an active plan
    grant entitlements. Invalid/guest users, missing subscriptions, past_due/canceled/
    expired subscriptions, and missing/disabled plans fail closed.
    """
    fail_base = {
        "valid": False,
        "user_id": user_id if _is_valid_user_id(user_id) else None,
        "subscription_status": None,
        "plan_id": None,
        "plan_name": None,
        "monthly_word_limit": 0,
        "monthly_web_search_limit": 0,
        "storage_limit_bytes": 0,
        "max_file_size_bytes": 0,
        "entitlements": {},
        "cancel_at_period_end": False,
        "current_period_start": None,
        "current_period_end": None,
    }

    if not _is_valid_user_id(user_id):
        return {**fail_base, "reason": "invalid_or_guest_user"}

    sub_query = """
    SELECT s.plan_id, s.status, s.cancel_at_period_end,
           s.current_period_start, s.current_period_end,
           p.name AS plan_name, p.monthly_word_limit, p.monthly_web_search_limit,
           p.storage_limit_bytes, p.max_file_size_bytes, p.entitlements_json,
           p.is_active AS plan_is_active
    FROM subscriptions s
    LEFT JOIN plans p ON p.id = s.plan_id
    WHERE s.user_id = ?
    ORDER BY CASE WHEN s.status IN ('active', 'trialing') THEN 0 ELSE 1 END, s.id DESC
    LIMIT 1;
    """
    with get_db(db_path) as conn:
        row = conn.execute(sub_query, (user_id,)).fetchone()

    if row is None:
        return {**fail_base, "reason": "no_subscription"}

    sub_status = row["status"]
    base_with_sub = {
        **fail_base,
        "subscription_status": sub_status,
        "plan_id": row["plan_id"],
        "cancel_at_period_end": bool(row["cancel_at_period_end"]),
        "current_period_start": row["current_period_start"],
        "current_period_end": row["current_period_end"],
    }

    if sub_status not in _ENTITLED_SUBSCRIPTION_STATUSES:
        return {**base_with_sub, "reason": "inactive_subscription"}

    if row["plan_name"] is None:
        return {**base_with_sub, "reason": "plan_not_found"}

    if int(row["plan_is_active"] or 0) != 1:
        return {**base_with_sub, "plan_name": row["plan_name"], "reason": "plan_disabled"}

    return {
        "valid": True,
        "user_id": user_id,
        "subscription_status": sub_status,
        "plan_id": row["plan_id"],
        "plan_name": row["plan_name"],
        "monthly_word_limit": row["monthly_word_limit"],
        "monthly_web_search_limit": row["monthly_web_search_limit"],
        "storage_limit_bytes": int(row["storage_limit_bytes"]),
        "max_file_size_bytes": int(row["max_file_size_bytes"]),
        "entitlements": parse_plan_entitlements(row["entitlements_json"]),
        "cancel_at_period_end": bool(row["cancel_at_period_end"]),
        "current_period_start": row["current_period_start"],
        "current_period_end": row["current_period_end"],
        "reason": "ok",
    }


def check_feature_entitlement(user_id, feature: str, db_path=None) -> dict:
    """
    Checks whether a user is entitled to a specific feature flag.
    Unknown features, malformed JSON, guests, and inactive plans fail closed.
    """
    if not isinstance(feature, str) or not feature.strip():
        return {
            "allowed": False,
            "feature": feature,
            "plan_id": None,
            "subscription_status": None,
            "reason": "invalid_feature",
        }

    plan_info = resolve_user_plan(user_id, db_path=db_path)
    if not plan_info["valid"]:
        return {
            "allowed": False,
            "feature": feature,
            "plan_id": plan_info["plan_id"],
            "subscription_status": plan_info["subscription_status"],
            "reason": plan_info["reason"],
        }

    allowed = plan_info["entitlements"].get(feature) is True
    return {
        "allowed": allowed,
        "feature": feature,
        "plan_id": plan_info["plan_id"],
        "subscription_status": plan_info["subscription_status"],
        "reason": "ok" if allowed else "feature_not_entitled",
    }


def get_user_quota_summary(user_id, reference_time: datetime = None, db_path=None) -> dict:
    """
    Read-only calculation of a user's current UTC monthly usage and remaining allowances
    against their effective plan. Reuses Phase 6A usage and storage helpers.
    Does not write usage counters or create reservations.
    """
    plan_info = resolve_user_plan(user_id, db_path=db_path)
    if not plan_info["valid"]:
        return {
            "valid": False,
            "reason": plan_info["reason"],
            "plan_id": plan_info["plan_id"],
            "subscription_status": plan_info["subscription_status"],
            "period_start": None,
            "period_end": None,
            "words_used": 0,
            "monthly_word_limit": 0,
            "words_remaining": 0,
            "web_searches_used": 0,
            "monthly_web_search_limit": 0,
            "web_searches_remaining": 0,
            "storage_bytes_used": 0,
            "storage_limit_bytes": 0,
            "storage_bytes_remaining": 0,
        }

    start_sql, _, start_iso, end_iso = get_utc_month_boundaries(reference_time)
    with get_db(db_path) as conn:
        period_row = conn.execute(
            "SELECT words_used, web_searches_used FROM user_period_usage WHERE user_id = ? AND period_start = ?;",
            (user_id, start_sql),
        ).fetchone()

    if period_row is not None:
        words_used = int(period_row["words_used"])
        searches_used = int(period_row["web_searches_used"])
    else:
        usage = get_user_monthly_usage(user_id, reference_time=reference_time, db_path=db_path)
        words_used = usage["total_words_used"]
        searches_used = usage["web_searches_used"]
        start_iso = usage["period_start"]
        end_iso = usage["period_end"]

    storage_used = get_user_storage_bytes(user_id, db_path=db_path)

    word_limit = plan_info["monthly_word_limit"]
    search_limit = plan_info["monthly_web_search_limit"]
    storage_limit = plan_info["storage_limit_bytes"]

    return {
        "valid": True,
        "reason": "ok",
        "plan_id": plan_info["plan_id"],
        "subscription_status": plan_info["subscription_status"],
        "period_start": start_iso,
        "period_end": end_iso,
        "words_used": words_used,
        "monthly_word_limit": word_limit,
        "words_remaining": max(0, word_limit - words_used) if word_limit is not None else None,
        "web_searches_used": searches_used,
        "monthly_web_search_limit": search_limit,
        "web_searches_remaining": max(0, search_limit - searches_used) if search_limit is not None else None,
        "storage_bytes_used": storage_used,
        "storage_limit_bytes": storage_limit,
        "storage_bytes_remaining": max(0, storage_limit - storage_used),
    }


def check_file_size_allowance(user_id, file_size_bytes, db_path=None) -> dict:
    """
    Checks whether file_size_bytes fits within the user's effective plan max_file_size_bytes.
    Negative, non-integer, or missing sizes fail closed.
    """
    if isinstance(file_size_bytes, bool) or not isinstance(file_size_bytes, int) or file_size_bytes < 0:
        return {
            "allowed": False,
            "file_size_bytes": file_size_bytes,
            "max_file_size_bytes": 0,
            "reason": "invalid_file_size",
        }

    plan_info = resolve_user_plan(user_id, db_path=db_path)
    if not plan_info["valid"]:
        return {
            "allowed": False,
            "file_size_bytes": file_size_bytes,
            "max_file_size_bytes": 0,
            "reason": plan_info["reason"],
        }

    max_size = plan_info["max_file_size_bytes"]
    allowed = file_size_bytes <= max_size
    return {
        "allowed": allowed,
        "file_size_bytes": file_size_bytes,
        "max_file_size_bytes": max_size,
        "reason": "ok" if allowed else "file_size_exceeded",
    }


def check_storage_allowance(user_id, additional_bytes, db_path=None) -> dict:
    """
    Checks whether the user has sufficient remaining storage capacity for additional_bytes.
    Reuses Phase 6A's get_user_storage_bytes(). Negative/invalid sizes fail closed.
    """
    if isinstance(additional_bytes, bool) or not isinstance(additional_bytes, int) or additional_bytes < 0:
        return {
            "allowed": False,
            "requested_bytes": additional_bytes,
            "storage_bytes_used": 0,
            "storage_limit_bytes": 0,
            "storage_bytes_remaining": 0,
            "reason": "invalid_file_size",
        }

    plan_info = resolve_user_plan(user_id, db_path=db_path)
    if not plan_info["valid"]:
        return {
            "allowed": False,
            "requested_bytes": additional_bytes,
            "storage_bytes_used": 0,
            "storage_limit_bytes": 0,
            "storage_bytes_remaining": 0,
            "reason": plan_info["reason"],
        }

    used = get_user_storage_bytes(user_id, db_path=db_path)
    limit = plan_info["storage_limit_bytes"]
    remaining = max(0, limit - used)
    allowed = (used + additional_bytes) <= limit
    return {
        "allowed": allowed,
        "requested_bytes": additional_bytes,
        "storage_bytes_used": used,
        "storage_limit_bytes": limit,
        "storage_bytes_remaining": remaining,
        "reason": "ok" if allowed else "storage_limit_exceeded",
    }


# -------------------------------------------------------------------
# Phase 6B.3: Atomic Quota Reservations
# -------------------------------------------------------------------

_VALID_RESERVATION_TYPES = ("words", "web_search")


def _ensure_period_usage_row(conn, user_id: int, start_sql: str, end_sql: str):
    """
    Ensures user_period_usage has a row for (user_id, start_sql) within an active
    BEGIN IMMEDIATE transaction. If missing, seeds it once from historical
    usage_records for that UTC month to prevent double-counting.
    Returns (words_used, web_searches_used).
    """
    row = conn.execute(
        "SELECT words_used, web_searches_used FROM user_period_usage WHERE user_id = ? AND period_start = ?;",
        (user_id, start_sql),
    ).fetchone()
    if row is not None:
        return int(row["words_used"]), int(row["web_searches_used"])

    hist_rows = conn.execute(
        """
        SELECT action, COALESCE(SUM(amount), 0) AS total
        FROM usage_records
        WHERE user_id = ? AND created_at >= ? AND created_at < ?
        GROUP BY action;
        """,
        (user_id, start_sql, end_sql),
    ).fetchall()

    hist_words = 0
    hist_searches = 0
    for hr in hist_rows:
        amt = int(hr["total"] or 0)
        if hr["action"] == "web_search":
            hist_searches += amt
        else:
            hist_words += amt

    conn.execute(
        """
        INSERT INTO user_period_usage (user_id, period_start, words_used, web_searches_used)
        VALUES (?, ?, ?, ?);
        """,
        (user_id, start_sql, hist_words, hist_searches),
    )
    return hist_words, hist_searches


def reserve_quota(user_id, usage_type: str, amount, reference_time: datetime = None, db_path=None) -> dict:
    """
    Atomically checks and reserves monthly quota ('words' or 'web_search') for a
    registered user inside a BEGIN IMMEDIATE SQLite transaction.
    """
    fail_res = {
        "success": False,
        "reservation_id": None,
        "usage_type": usage_type,
        "amount": amount,
        "remaining": 0,
        "limit": 0,
        "status": None,
    }

    if not _is_valid_user_id(user_id):
        return {**fail_res, "reason": "invalid_or_guest_user"}

    if usage_type not in _VALID_RESERVATION_TYPES:
        return {**fail_res, "reason": "invalid_usage_type"}

    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return {**fail_res, "reason": "invalid_amount"}

    plan_info = resolve_user_plan(user_id, db_path=db_path)
    if not plan_info["valid"]:
        return {**fail_res, "reason": plan_info["reason"]}

    limit = (
        plan_info["monthly_word_limit"]
        if usage_type == "words"
        else plan_info["monthly_web_search_limit"]
    )
    start_sql, end_sql, start_iso, _ = get_utc_month_boundaries(reference_time)
    reservation_id = secrets.token_hex(16)

    try:
        with get_immediate_db(db_path) as conn:
            words_used, searches_used = _ensure_period_usage_row(conn, user_id, start_sql, end_sql)
            current_used = words_used if usage_type == "words" else searches_used

            if limit is not None and (current_used + amount) > limit:
                return {
                    **fail_res,
                    "remaining": max(0, limit - current_used),
                    "limit": limit,
                    "reason": "quota_exceeded",
                }

            col = "words_used" if usage_type == "words" else "web_searches_used"
            conn.execute(
                f"UPDATE user_period_usage SET {col} = {col} + ? WHERE user_id = ? AND period_start = ?;",
                (amount, user_id, start_sql),
            )
            conn.execute(
                """
                INSERT INTO quota_reservations (id, user_id, period_start, usage_type, reserved_amount, status)
                VALUES (?, ?, ?, ?, ?, 'reserved');
                """,
                (reservation_id, user_id, start_sql, usage_type, amount),
            )

        new_used = current_used + amount
        return {
            "success": True,
            "reservation_id": reservation_id,
            "usage_type": usage_type,
            "amount": amount,
            "remaining": max(0, limit - new_used) if limit is not None else None,
            "limit": limit,
            "status": "reserved",
            "period_start": start_iso,
            "reason": "ok",
        }
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during reserve_quota: {exc}", file=sys.stderr)
        return {**fail_res, "reason": "database_error"}


def finalize_quota_reservation(
    user_id, reservation_id: str, actual_amount=None, usage_type: str = None, db_path=None
) -> dict:
    """
    Finalizes a quota reservation after an operation succeeds.
    Idempotent on repeated finalization. Optionally adjusts usage to actual_amount.
    """
    fail_res = {
        "success": False,
        "reservation_id": reservation_id,
        "usage_type": usage_type,
        "amount": 0,
        "remaining": None,
        "status": None,
    }

    if not _is_valid_user_id(user_id):
        return {**fail_res, "reason": "invalid_or_guest_user"}
    if not isinstance(reservation_id, str) or not reservation_id.strip():
        return {**fail_res, "reason": "invalid_reservation_id"}
    if actual_amount is not None:
        if isinstance(actual_amount, bool) or not isinstance(actual_amount, int) or actual_amount < 0:
            return {**fail_res, "reason": "invalid_amount"}

    try:
        with get_immediate_db(db_path) as conn:
            row = conn.execute(
                "SELECT * FROM quota_reservations WHERE id = ?;",
                (reservation_id,),
            ).fetchone()
            if row is None:
                return {**fail_res, "reason": "reservation_not_found"}
            if int(row["user_id"]) != user_id:
                return {**fail_res, "reason": "unauthorized_reservation"}
            if usage_type is not None and row["usage_type"] != usage_type:
                return {**fail_res, "usage_type": row["usage_type"], "reason": "usage_type_mismatch"}

            res_type = row["usage_type"]
            if row["status"] == "released":
                return {
                    **fail_res,
                    "usage_type": res_type,
                    "status": "released",
                    "reason": "already_released",
                }
            if row["status"] == "finalized":
                final_amt = int(row["finalized_amount"] if row["finalized_amount"] is not None else row["reserved_amount"])
                return {
                    "success": True,
                    "reservation_id": reservation_id,
                    "usage_type": res_type,
                    "amount": final_amt,
                    "remaining": None,
                    "status": "finalized",
                    "reason": "already_finalized",
                }

            reserved_amt = int(row["reserved_amount"])
            final_amt = reserved_amt if actual_amount is None else actual_amount
            delta = final_amt - reserved_amt
            col = "words_used" if res_type == "words" else "web_searches_used"

            limit = None
            current_used = None
            if delta > 0:
                sub_row = conn.execute(
                    """
                    SELECT s.status, p.monthly_word_limit, p.monthly_web_search_limit, p.is_active
                    FROM subscriptions s
                    LEFT JOIN plans p ON p.id = s.plan_id
                    WHERE s.user_id = ?
                    ORDER BY CASE WHEN s.status IN ('active', 'trialing') THEN 0 ELSE 1 END, s.id DESC
                    LIMIT 1;
                    """,
                    (user_id,),
                ).fetchone()

                if sub_row is None or sub_row["status"] not in _ENTITLED_SUBSCRIPTION_STATUSES or int(sub_row["is_active"] or 0) != 1:
                    return {
                        **fail_res,
                        "usage_type": res_type,
                        "status": "reserved",
                        "reason": "inactive_subscription",
                    }

                limit = sub_row["monthly_word_limit"] if res_type == "words" else sub_row["monthly_web_search_limit"]
                period_row = conn.execute(
                    f"SELECT {col} AS used FROM user_period_usage WHERE user_id = ? AND period_start = ?;",
                    (user_id, row["period_start"]),
                ).fetchone()
                current_used = int(period_row["used"]) if period_row is not None else 0

                if limit is not None and (current_used + delta) > limit:
                    return {
                        **fail_res,
                        "usage_type": res_type,
                        "amount": final_amt,
                        "remaining": max(0, limit - current_used),
                        "limit": limit,
                        "status": "reserved",
                        "reason": "quota_exceeded",
                    }

            if delta != 0:
                conn.execute(
                    f"UPDATE user_period_usage SET {col} = MAX(0, {col} + ?) WHERE user_id = ? AND period_start = ?;",
                    (delta, user_id, row["period_start"]),
                )

            conn.execute(
                "UPDATE quota_reservations SET status = 'finalized', finalized_amount = ? WHERE id = ?;",
                (final_amt, reservation_id),
            )

        remaining_after = None
        if limit is not None and current_used is not None:
            remaining_after = max(0, limit - (current_used + delta))

        return {
            "success": True,
            "reservation_id": reservation_id,
            "usage_type": res_type,
            "amount": final_amt,
            "remaining": remaining_after,
            "status": "finalized",
            "reason": "ok",
        }
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during finalize_quota_reservation: {exc}", file=sys.stderr)
        return {**fail_res, "reason": "database_error"}


def release_quota_reservation(
    user_id, reservation_id: str, usage_type: str = None, db_path=None
) -> dict:
    """
    Releases a quota reservation after an operation fails, returning the reserved
    allowance to user_period_usage. Idempotent on repeated release calls.
    """
    fail_res = {
        "success": False,
        "reservation_id": reservation_id,
        "usage_type": usage_type,
        "amount": 0,
        "remaining": None,
        "status": None,
    }

    if not _is_valid_user_id(user_id):
        return {**fail_res, "reason": "invalid_or_guest_user"}
    if not isinstance(reservation_id, str) or not reservation_id.strip():
        return {**fail_res, "reason": "invalid_reservation_id"}

    try:
        with get_immediate_db(db_path) as conn:
            row = conn.execute(
                "SELECT * FROM quota_reservations WHERE id = ?;",
                (reservation_id,),
            ).fetchone()
            if row is None:
                return {**fail_res, "reason": "reservation_not_found"}
            if int(row["user_id"]) != user_id:
                return {**fail_res, "reason": "unauthorized_reservation"}
            if usage_type is not None and row["usage_type"] != usage_type:
                return {**fail_res, "usage_type": row["usage_type"], "reason": "usage_type_mismatch"}

            res_type = row["usage_type"]
            reserved_amt = int(row["reserved_amount"])

            if row["status"] == "finalized":
                return {
                    **fail_res,
                    "usage_type": res_type,
                    "status": "finalized",
                    "reason": "already_finalized",
                }
            if row["status"] == "released":
                return {
                    "success": True,
                    "reservation_id": reservation_id,
                    "usage_type": res_type,
                    "amount": reserved_amt,
                    "remaining": None,
                    "status": "released",
                    "reason": "already_released",
                }

            col = "words_used" if res_type == "words" else "web_searches_used"
            conn.execute(
                f"UPDATE user_period_usage SET {col} = MAX(0, {col} - ?) WHERE user_id = ? AND period_start = ?;",
                (reserved_amt, user_id, row["period_start"]),
            )
            conn.execute(
                "UPDATE quota_reservations SET status = 'released' WHERE id = ?;",
                (reservation_id,),
            )

        return {
            "success": True,
            "reservation_id": reservation_id,
            "usage_type": res_type,
            "amount": reserved_amt,
            "remaining": None,
            "status": "released",
            "reason": "ok",
        }
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during release_quota_reservation: {exc}", file=sys.stderr)
        return {**fail_res, "reason": "database_error"}


def get_quota_reservation(user_id, reservation_id: str, db_path=None):
    """
    Inspects a reservation record owned by user_id. Returns None if not found or unauthorized.
    """
    if not _is_valid_user_id(user_id) or not isinstance(reservation_id, str) or not reservation_id.strip():
        return None
    with get_db(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, user_id, period_start, usage_type, reserved_amount,
                   finalized_amount, status, created_at, updated_at
            FROM quota_reservations
            WHERE id = ? AND user_id = ?;
            """,
            (reservation_id, user_id),
        ).fetchone()
    if row is None:
        return None
    return dict(row)


# -------------------------------------------------------------------
# Phase 6B.4: Atomic Storage Reservations
# -------------------------------------------------------------------

def reserve_storage_bytes(user_id, file_size_bytes, db_path=None) -> dict:
    """
    Atomically checks and reserves storage bytes for a file upload inside a
    BEGIN IMMEDIATE transaction, accounting for both committed conversation_files
    and in-flight 'reserved' storage_reservations.
    """
    fail_res = {
        "success": False,
        "reservation_id": None,
        "used": 0,
        "limit": 0,
        "remaining": 0,
    }
    if not _is_valid_user_id(user_id):
        return {**fail_res, "reason": "invalid_or_guest_user"}
    if isinstance(file_size_bytes, bool) or not isinstance(file_size_bytes, int) or file_size_bytes <= 0:
        return {**fail_res, "reason": "invalid_file_size"}

    plan_info = resolve_user_plan(user_id, db_path=db_path)
    if not plan_info["valid"]:
        return {**fail_res, "reason": plan_info["reason"]}

    limit = int(plan_info["storage_limit_bytes"])
    reservation_id = secrets.token_hex(16)

    try:
        with get_immediate_db(db_path) as conn:
            committed = conn.execute(
                "SELECT COALESCE(SUM(file_size), 0) AS total FROM conversation_files WHERE user_id = ?;",
                (user_id,),
            ).fetchone()["total"]
            pending = conn.execute(
                "SELECT COALESCE(SUM(reserved_bytes), 0) AS total FROM storage_reservations WHERE user_id = ? AND status = 'reserved';",
                (user_id,),
            ).fetchone()["total"]
            used = int(committed or 0) + int(pending or 0)

            if (used + file_size_bytes) > limit:
                return {
                    **fail_res,
                    "used": used,
                    "limit": limit,
                    "remaining": max(0, limit - used),
                    "reason": "storage_limit_exceeded",
                }

            conn.execute(
                "INSERT INTO storage_reservations (id, user_id, reserved_bytes, status) VALUES (?, ?, ?, 'reserved');",
                (reservation_id, user_id, file_size_bytes),
            )

        return {
            "success": True,
            "reservation_id": reservation_id,
            "used": used + file_size_bytes,
            "limit": limit,
            "remaining": max(0, limit - (used + file_size_bytes)),
            "reason": "ok",
        }
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during reserve_storage_bytes: {exc}", file=sys.stderr)
        return {**fail_res, "reason": "database_error"}


def finalize_storage_reservation(user_id, reservation_id: str, db_path=None) -> bool:
    """Marks a storage reservation as finalized after the file record is committed."""
    if not _is_valid_user_id(user_id) or not isinstance(reservation_id, str) or not reservation_id.strip():
        return False
    try:
        with get_immediate_db(db_path) as conn:
            conn.execute(
                "UPDATE storage_reservations SET status = 'finalized' WHERE id = ? AND user_id = ? AND status = 'reserved';",
                (reservation_id, user_id),
            )
        return True
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during finalize_storage_reservation: {exc}", file=sys.stderr)
        return False


def release_storage_reservation(user_id, reservation_id: str, db_path=None) -> bool:
    """Releases a storage reservation if the upload failed before DB commit."""
    if not _is_valid_user_id(user_id) or not isinstance(reservation_id, str) or not reservation_id.strip():
        return False
    try:
        with get_immediate_db(db_path) as conn:
            conn.execute(
                "UPDATE storage_reservations SET status = 'released' WHERE id = ? AND user_id = ? AND status = 'reserved';",
                (reservation_id, user_id),
            )
        return True
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during release_storage_reservation: {exc}", file=sys.stderr)
        return False


def cleanup_stale_reservations(
    max_age_seconds: int = 900,
    user_id=None,
    reference_time: datetime = None,
    db_path=None,
) -> dict:
    """
    Safely and idempotently releases abandoned 'reserved' quota and storage
    reservations older than max_age_seconds (default 900s / 15 minutes).
    Never touches active (non-expired), finalized, or already-released rows.
    If user_id is provided, cleanup is strictly scoped to that user.
    """
    fail_res = {
        "success": False,
        "cutoff": None,
        "released_word_reservations": 0,
        "released_web_search_reservations": 0,
        "released_storage_reservations": 0,
    }
    if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, int) or max_age_seconds <= 0:
        return {**fail_res, "reason": "invalid_max_age"}

    if user_id is not None and not _is_valid_user_id(user_id):
        return {**fail_res, "reason": "invalid_user_id"}

    if reference_time is None:
        now_utc = datetime.now(timezone.utc)
    elif reference_time.tzinfo is None:
        now_utc = reference_time.replace(tzinfo=timezone.utc)
    else:
        now_utc = reference_time.astimezone(timezone.utc)

    cutoff_dt = now_utc - timedelta(seconds=max_age_seconds)
    cutoff_sql = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")
    cutoff_iso = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    word_released = 0
    search_released = 0
    storage_released = 0

    try:
        with get_immediate_db(db_path) as conn:
            if user_id is not None:
                stale_quota = conn.execute(
                    """
                    SELECT id, user_id, period_start, usage_type, reserved_amount
                    FROM quota_reservations
                    WHERE status = 'reserved' AND created_at <= ? AND user_id = ?;
                    """,
                    (cutoff_sql, user_id),
                ).fetchall()
            else:
                stale_quota = conn.execute(
                    """
                    SELECT id, user_id, period_start, usage_type, reserved_amount
                    FROM quota_reservations
                    WHERE status = 'reserved' AND created_at <= ?;
                    """,
                    (cutoff_sql,),
                ).fetchall()

            for row in stale_quota:
                col = "words_used" if row["usage_type"] == "words" else "web_searches_used"
                conn.execute(
                    f"UPDATE user_period_usage SET {col} = MAX(0, {col} - ?) WHERE user_id = ? AND period_start = ?;",
                    (int(row["reserved_amount"]), int(row["user_id"]), row["period_start"]),
                )
                cur = conn.execute(
                    "UPDATE quota_reservations SET status = 'released' WHERE id = ? AND status = 'reserved';",
                    (row["id"],),
                )
                if cur.rowcount:
                    if row["usage_type"] == "words":
                        word_released += 1
                    else:
                        search_released += 1

            if user_id is not None:
                s_cur = conn.execute(
                    "UPDATE storage_reservations SET status = 'released' WHERE status = 'reserved' AND created_at <= ? AND user_id = ?;",
                    (cutoff_sql, user_id),
                )
            else:
                s_cur = conn.execute(
                    "UPDATE storage_reservations SET status = 'released' WHERE status = 'reserved' AND created_at <= ?;",
                    (cutoff_sql,),
                )
            storage_released = int(s_cur.rowcount or 0)

        return {
            "success": True,
            "cutoff": cutoff_iso,
            "released_word_reservations": word_released,
            "released_web_search_reservations": search_released,
            "released_storage_reservations": storage_released,
            "reason": "ok",
        }
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during cleanup_stale_reservations: {exc}", file=sys.stderr)
        return {**fail_res, "reason": "database_error"}


# -------------------------------------------------------------------
# Phase 6C.3: Checkout & Payment Verification Helpers
# -------------------------------------------------------------------

def get_active_plan_price(
    plan_id: str,
    interval: str,
    currency: str,
    provider: str = "paystack",
    db_path=None,
):
    """
    Retrieves an active server-side plan_prices record joined with an active plan.
    Never returns inactive prices or prices for inactive plans.
    """
    if not isinstance(plan_id, str) or not isinstance(interval, str) or not isinstance(currency, str):
        return None
    query = """
    SELECT pp.id, pp.plan_id, pp.currency, pp.interval, pp.amount_minor,
           pp.provider, pp.provider_plan_code, pp.is_active
    FROM plan_prices pp
    JOIN plans p ON p.id = pp.plan_id
    WHERE pp.plan_id = ?
      AND pp.interval = ?
      AND UPPER(pp.currency) = UPPER(?)
      AND pp.provider = ?
      AND pp.is_active = 1
      AND p.is_active = 1
    LIMIT 1;
    """
    with get_db(db_path) as conn:
        row = conn.execute(
            query,
            (plan_id.strip(), interval.strip(), currency.strip(), provider.strip()),
        ).fetchone()
    return dict(row) if row is not None else None


def create_pending_payment_transaction(
    user_id: int,
    plan_price: dict,
    provider_reference: str,
    db_path=None,
) -> dict:
    """
    Atomically validates user eligibility and records a 'pending' payment_transactions row
    using authoritative server-side plan_price fields.
    """
    if not _is_valid_user_id(user_id):
        return {"success": False, "reason": "invalid_user"}
    if not isinstance(plan_price, dict) or not isinstance(provider_reference, str) or not provider_reference.strip():
        return {"success": False, "reason": "invalid_arguments"}

    try:
        with get_immediate_db(db_path) as conn:
            user_row = conn.execute("SELECT id FROM users WHERE id = ?;", (user_id,)).fetchone()
            if user_row is None:
                return {"success": False, "reason": "user_not_found"}

            existing_sub = conn.execute(
                """
                SELECT id, plan_id, status FROM subscriptions
                WHERE user_id = ? AND status IN ('active', 'trialing', 'past_due')
                ORDER BY id DESC LIMIT 1;
                """,
                (user_id,),
            ).fetchone()
            if existing_sub is not None and existing_sub["plan_id"] == plan_price["plan_id"] and existing_sub["status"] == "active":
                return {"success": False, "reason": "already_on_plan"}

            cur = conn.execute(
                """
                INSERT INTO payment_transactions (
                    user_id, subscription_id, plan_id, plan_price_id, interval,
                    currency, amount_minor, provider, provider_reference, status, refunded_amount_minor
                ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, 'pending', 0);
                """,
                (
                    user_id,
                    plan_price["plan_id"],
                    plan_price["id"],
                    plan_price["interval"],
                    str(plan_price["currency"]).upper(),
                    int(plan_price["amount_minor"]),
                    plan_price["provider"],
                    provider_reference.strip(),
                ),
            )
            tx_row = conn.execute(
                "SELECT * FROM payment_transactions WHERE id = ?;",
                (cur.lastrowid,),
            ).fetchone()
        return {"success": True, "transaction": dict(tx_row), "reason": "ok"}
    except sqlite3.IntegrityError:
        return {"success": False, "reason": "duplicate_reference"}
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during create_pending_payment_transaction: {exc}", file=sys.stderr)
        return {"success": False, "reason": "database_error"}


def mark_payment_transaction_failed(
    user_id: int,
    provider_reference: str,
    provider_transaction_id: str = None,
    db_path=None,
) -> bool:
    """Marks a pending payment transaction as failed; never alters succeeded transactions."""
    if not _is_valid_user_id(user_id) or not isinstance(provider_reference, str) or not provider_reference.strip():
        return False
    try:
        with get_immediate_db(db_path) as conn:
            conn.execute(
                """
                UPDATE payment_transactions
                SET status = 'failed',
                    provider_transaction_id = COALESCE(?, provider_transaction_id)
                WHERE provider_reference = ? AND user_id = ? AND status = 'pending';
                """,
                (provider_transaction_id, provider_reference.strip(), user_id),
            )
        return True
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during mark_payment_transaction_failed: {exc}", file=sys.stderr)
        return False


def get_payment_transaction_by_reference(provider_reference: str, user_id: int = None, db_path=None):
    """Retrieves a payment transaction by provider_reference, optionally scoped to user_id."""
    if not isinstance(provider_reference, str) or not provider_reference.strip():
        return None
    with get_db(db_path) as conn:
        if user_id is not None:
            if not _is_valid_user_id(user_id):
                return None
            row = conn.execute(
                "SELECT * FROM payment_transactions WHERE provider_reference = ? AND user_id = ?;",
                (provider_reference.strip(), user_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM payment_transactions WHERE provider_reference = ?;",
                (provider_reference.strip(),),
            ).fetchone()
    return dict(row) if row is not None else None


def verify_and_activate_subscription(
    user_id: int,
    provider_reference: str,
    verified_data: dict,
    db_path=None,
) -> dict:
    """
    Atomically validates provider verification results against the pending payment_transactions
    row (exact amount_minor and currency equality), transitions any existing active/free
    subscription to expired, activates the paid subscription, and updates the transaction.
    Idempotent on repeated verification of an already-succeeded transaction.
    """
    if not _is_valid_user_id(user_id) or not isinstance(provider_reference, str) or not provider_reference.strip():
        return {"success": False, "reason": "invalid_arguments", "http_status": 400}

    ref = provider_reference.strip()
    try:
        with get_immediate_db(db_path) as conn:
            tx = conn.execute(
                "SELECT * FROM payment_transactions WHERE provider_reference = ?;",
                (ref,),
            ).fetchone()

            if tx is None or tx["user_id"] != user_id:
                return {"success": False, "reason": "transaction_not_found", "http_status": 404}

            if tx["status"] == "succeeded":
                sub = None
                if tx["subscription_id"] is not None:
                    sub_row = conn.execute("SELECT * FROM subscriptions WHERE id = ?;", (tx["subscription_id"],)).fetchone()
                    if sub_row is not None:
                        sub = dict(sub_row)
                return {
                    "success": True,
                    "idempotent": True,
                    "recurring_active": bool(sub and sub.get("provider_subscription_id")),
                    "transaction": dict(tx),
                    "subscription": sub,
                    "reason": "already_verified",
                    "http_status": 200,
                }

            if tx["status"] != "pending":
                return {
                    "success": False,
                    "reason": "transaction_not_pending",
                    "status": tx["status"],
                    "http_status": 409,
                }

            v_status = str(verified_data.get("status") or "").strip().lower()
            v_amount = verified_data.get("amount_minor")
            v_currency = str(verified_data.get("currency") or "").strip().upper()
            v_tx_id = verified_data.get("provider_transaction_id")

            if v_status == "failed":
                conn.execute(
                    """
                    UPDATE payment_transactions
                    SET status = 'failed',
                        provider_transaction_id = COALESCE(?, provider_transaction_id)
                    WHERE id = ? AND status = 'pending';
                    """,
                    (v_tx_id, tx["id"]),
                )
                return {"success": False, "reason": "payment_failed", "http_status": 402}

            if v_status != "succeeded":
                return {"success": False, "reason": "payment_pending", "http_status": 409}

            if isinstance(v_amount, bool) or not isinstance(v_amount, int) or v_amount != int(tx["amount_minor"]):
                return {"success": False, "reason": "amount_mismatch", "http_status": 400}

            if v_currency != str(tx["currency"]).strip().upper():
                return {"success": False, "reason": "currency_mismatch", "http_status": 400}

            now_utc = datetime.now(timezone.utc)
            period_start_sql = now_utc.strftime("%Y-%m-%d %H:%M:%S")
            days = 365 if tx["interval"] == "annual" else 30
            period_end_sql = (now_utc + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

            # Transition any existing active/trialing/past_due subscription (e.g. Free) to expired
            conn.execute(
                """
                UPDATE subscriptions
                SET status = 'expired'
                WHERE user_id = ? AND status IN ('active', 'trialing', 'past_due');
                """,
                (user_id,),
            )

            sub_cur = conn.execute(
                """
                INSERT INTO subscriptions (
                    user_id, plan_id, plan_price_id, status, provider,
                    provider_customer_id, provider_subscription_id, currency,
                    current_period_start, current_period_end, cancel_at_period_end
                ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, 0);
                """,
                (
                    user_id,
                    tx["plan_id"],
                    tx["plan_price_id"],
                    tx["provider"],
                    verified_data.get("provider_customer_id"),
                    verified_data.get("provider_subscription_id"),
                    tx["currency"],
                    period_start_sql,
                    period_end_sql,
                ),
            )
            new_sub_id = sub_cur.lastrowid

            conn.execute(
                """
                UPDATE payment_transactions
                SET status = 'succeeded',
                    subscription_id = ?,
                    provider_transaction_id = COALESCE(?, provider_transaction_id),
                    verified_at = ?
                WHERE id = ? AND status = 'pending';
                """,
                (new_sub_id, v_tx_id, period_start_sql, tx["id"]),
            )

            updated_tx = dict(conn.execute("SELECT * FROM payment_transactions WHERE id = ?;", (tx["id"],)).fetchone())
            updated_sub = dict(conn.execute("SELECT * FROM subscriptions WHERE id = ?;", (new_sub_id,)).fetchone())

        return {
            "success": True,
            "idempotent": False,
            "recurring_active": bool(updated_sub.get("provider_subscription_id")),
            "transaction": updated_tx,
            "subscription": updated_sub,
            "reason": "ok",
            "http_status": 200,
        }
    except sqlite3.Error as exc:
        print(f"[ERROR] Database failure during verify_and_activate_subscription: {exc}", file=sys.stderr)
        return {"success": False, "reason": "database_error", "http_status": 500}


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


def add_message(conversation_id: int, role: str, content: str,
                sources=None, file_ids=None, document_sources=None, db_path=None) -> int:
    """
    Appends a message to a conversation.
    Role must be one of 'user', 'assistant', 'system'.
    sources — optional list of web-search result dicts (Phase 4B).
    file_ids — optional list of file IDs attached to this turn (Phase 5B).
    document_sources — optional list of retrieved document source dicts (Stage 5E).
    Returns the newly created message ID.
    Automatically updates the parent conversation's updated_at timestamp via trigger.
    Raises sqlite3.IntegrityError if conversation_id does not exist or role is invalid.
    """
    if role not in ("user", "assistant", "system"):
        raise ValueError(f"Invalid message role '{role}'. Must be 'user', 'assistant', or 'system'.")

    sources_json = None
    if sources is not None:
        try:
            sources_json = json.dumps(sources, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            import sys as _sys
            print(f"[WARN] Could not serialise sources to JSON: {exc}", file=_sys.stderr)
            sources_json = None

    file_ids_json = None
    if file_ids is not None:
        try:
            file_ids_json = json.dumps(file_ids, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            import sys as _sys
            print(f"[WARN] Could not serialise file_ids to JSON: {exc}", file=_sys.stderr)
            file_ids_json = None

    document_sources_json = None
    if document_sources is not None:
        try:
            document_sources_json = json.dumps(document_sources, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            import sys as _sys
            print(f"[WARN] Could not serialise document_sources to JSON: {exc}", file=_sys.stderr)
            document_sources_json = None

    query = """
    INSERT INTO messages (conversation_id, role, content, sources, file_ids, document_sources)
    VALUES (?, ?, ?, ?, ?, ?);
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (conversation_id, role, str(content), sources_json, file_ids_json, document_sources_json))
        return cursor.lastrowid


def get_conversation_messages(conversation_id: int, user_id: int, db_path=None):
    """
    Retrieves all messages for a conversation in chronological order,
    ONLY if the conversation belongs to user_id.
    Returns None if conversation does not exist or belongs to another user.
    Returns a list of message dicts (may be empty) if authorized.

    Each dict includes a 'sources' key (Phase 4B): a list of web-search source
    dicts if the message was produced with web search, otherwise None.
    """
    # Verify ownership through conversations table first
    conv = get_user_conversation(conversation_id, user_id, db_path=db_path)
    if conv is None:
        return None

    query = """
    SELECT id, conversation_id, role, content, created_at, sources, file_ids, document_sources
    FROM messages
    WHERE conversation_id = ?
    ORDER BY created_at ASC, id ASC;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (conversation_id,))
        rows = cursor.fetchall()
        result = []
        for row in rows:
            sources_raw = row["sources"]
            if sources_raw:
                try:
                    parsed_sources = json.loads(sources_raw)
                except (json.JSONDecodeError, ValueError):
                    parsed_sources = None
            else:
                parsed_sources = None

            file_ids_raw = row["file_ids"] if "file_ids" in row.keys() else None
            if file_ids_raw:
                try:
                    parsed_file_ids = json.loads(file_ids_raw)
                except (json.JSONDecodeError, ValueError):
                    parsed_file_ids = None
            else:
                parsed_file_ids = None

            doc_sources_raw = row["document_sources"] if "document_sources" in row.keys() else None
            if doc_sources_raw:
                try:
                    parsed_doc_sources = json.loads(doc_sources_raw)
                    if not isinstance(parsed_doc_sources, list):
                        parsed_doc_sources = []
                except (json.JSONDecodeError, ValueError):
                    parsed_doc_sources = []
            else:
                parsed_doc_sources = []

            result.append({
                "id": row["id"],
                "conversation_id": row["conversation_id"],
                "role": row["role"],
                "content": row["content"],
                "created_at": row["created_at"],
                "sources": parsed_sources,
                "file_ids": parsed_file_ids,
                "document_sources": parsed_doc_sources,
            })
        return result


# -------------------------------------------------------------------
# Conversation Files Helpers (Phase 5B)
# -------------------------------------------------------------------

def create_conversation_file(conversation_id: int, user_id: int, storage_id: str,
                             original_filename: str, file_type: str, mime_type: str,
                             file_size: int, status: str = "uploaded",
                             extracted_text: str = None, text_length: int = 0,
                             error_message: str = None, db_path=None) -> int:
    """
    Creates a new file record for an uploaded conversation attachment.
    All inputs are parameterized to prevent injection.
    Returns newly created file ID.
    """
    query = """
    INSERT INTO conversation_files
      (conversation_id, user_id, storage_id, original_filename, file_type, mime_type, file_size,
       status, extracted_text, text_length, error_message)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (
            conversation_id, user_id, storage_id, original_filename,
            file_type, mime_type, file_size, status,
            extracted_text, text_length, error_message
        ))
        return cursor.lastrowid


def update_conversation_file_extraction(file_id: int, conversation_id: int, user_id: int,
                                        status: str, extracted_text: str = None,
                                        text_length: int = 0, error_message: str = None,
                                        db_path=None) -> bool:
    """
    Updates extraction results (status, extracted_text, text_length, error_message)
    for a file scoped strictly to conversation_id and user_id.
    Returns True if a row was updated, False otherwise.
    """
    query = """
    UPDATE conversation_files
    SET status = ?,
        extracted_text = ?,
        text_length = ?,
        error_message = ?
    WHERE id = ? AND conversation_id = ? AND user_id = ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (
            status, extracted_text, text_length, error_message,
            file_id, conversation_id, user_id
        ))
        return cursor.rowcount > 0


def get_conversation_file(file_id: int, conversation_id: int, user_id: int, db_path=None):
    """
    Retrieves a single file record ONLY if it belongs to user_id and conversation_id.
    Returns None if unauthorized or nonexistent.
    """
    query = """
    SELECT id, conversation_id, user_id, storage_id, original_filename,
           file_type, mime_type, file_size, extracted_text, text_length,
           status, error_message, created_at
    FROM conversation_files
    WHERE id = ? AND conversation_id = ? AND user_id = ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (file_id, conversation_id, user_id))
        row = cursor.fetchone()
        if row:
            return dict(row)
        return None


def list_conversation_files(conversation_id: int, user_id: int, db_path=None) -> list:
    """
    Returns list of file metadata records for a conversation owned by user_id.
    Excludes large extracted_text content from list responses.
    """
    conv = get_user_conversation(conversation_id, user_id, db_path=db_path)
    if conv is None:
        return []

    query = """
    SELECT id, conversation_id, user_id, storage_id, original_filename,
           file_type, mime_type, file_size, text_length, status, error_message, created_at
    FROM conversation_files
    WHERE conversation_id = ? AND user_id = ?
    ORDER BY created_at ASC, id ASC;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (conversation_id, user_id))
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def get_conversation_files_by_conversation(conversation_id: int, user_id: int, db_path=None) -> list:
    """
    Returns all file records (including storage_id) for conversation cleanup.
    Strictly verifies ownership by user_id.
    """
    conv = get_user_conversation(conversation_id, user_id, db_path=db_path)
    if conv is None:
        return []

    query = """
    SELECT id, conversation_id, user_id, storage_id
    FROM conversation_files
    WHERE conversation_id = ? AND user_id = ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (conversation_id, user_id))
        return [dict(r) for r in cursor.fetchall()]


def delete_conversation_file(file_id: int, conversation_id: int, user_id: int, db_path=None) -> bool:
    """
    Deletes a conversation file record ONLY if it belongs to user_id and conversation_id.
    Returns True if a row was deleted, False otherwise.
    """
    query = """
    DELETE FROM conversation_files
    WHERE id = ? AND conversation_id = ? AND user_id = ?;
    """
    with get_db(db_path) as conn:
        cursor = conn.execute(query, (file_id, conversation_id, user_id))
        return cursor.rowcount > 0


if __name__ == "__main__":
    print("[INFO] Initializing ClintFlow database...")
    init_db()
    print(f"[SUCCESS] ClintFlow database initialized successfully at: {get_db_path()}")
