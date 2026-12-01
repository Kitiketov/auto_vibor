import hashlib
import secrets
from urllib.parse import urlsplit


def reauth_origin(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.path not in ("", "/") or url.query or url.fragment):
        raise ValueError("X5_REAUTH_URL должен быть HTTPS-адресом без пути.")
    return value.rstrip("/")


def reauth_link(db, origin):
    token = secrets.token_urlsafe(32)
    db.execute("""
        INSERT INTO phone_login (id, token_hash, expires_at) VALUES (1, %s, now() + interval '10 minutes')
        ON CONFLICT (id) DO UPDATE SET token_hash=excluded.token_hash, expires_at=excluded.expires_at
    """, (hashlib.sha256(token.encode()).digest(),))
    return f"{origin}/#login={token}"


def claim_reauth_link(db, token):
    return db.execute("""
        DELETE FROM phone_login WHERE id=1 AND token_hash=%s AND expires_at > now() RETURNING id
    """, (hashlib.sha256(token.encode()).digest(),)).fetchone() is not None


def grafana_link(db, origin):
    token = secrets.token_urlsafe(32)
    db.execute("""
        INSERT INTO grafana_login (id, token_hash, expires_at) VALUES (1, %s, now() + interval '10 minutes')
        ON CONFLICT (id) DO UPDATE SET token_hash=excluded.token_hash, expires_at=excluded.expires_at
    """, (hashlib.sha256(token.encode()).digest(),))
    return f"{origin}/grafana-entry#login={token}"


def open_grafana_session(db, token):
    with db.transaction():
        if not db.execute("""
            DELETE FROM grafana_login WHERE id=1 AND token_hash=%s AND expires_at > now() RETURNING id
        """, (hashlib.sha256(token.encode()).digest(),)).fetchone():
            return None
        session = secrets.token_urlsafe(32)
        db.execute("DELETE FROM grafana_browser_session WHERE expires_at <= now()")
        db.execute("""
            INSERT INTO grafana_browser_session (token_hash, expires_at) VALUES (%s, now() + interval '8 hours')
        """, (hashlib.sha256(session.encode()).digest(),))
        return session


def has_grafana_session(db, session):
    return db.execute("""
        SELECT 1 FROM grafana_browser_session WHERE token_hash=%s AND expires_at > now()
    """, (hashlib.sha256(session.encode()).digest(),)).fetchone() is not None


def init_operations(db):
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(12305, 2)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS worker_status (
                id integer PRIMARY KEY CHECK (id = 1),
                state text NOT NULL DEFAULT 'pending',
                heartbeat timestamptz NOT NULL DEFAULT now(),
                last_success timestamptz,
                detail text,
                sync_requested boolean NOT NULL DEFAULT false
            );
            INSERT INTO worker_status (id) VALUES (1) ON CONFLICT DO NOTHING;
            CREATE TABLE IF NOT EXISTS telegram_delivery (
                key text PRIMARY KEY, sent_at timestamptz NOT NULL DEFAULT now()
            );
            CREATE TABLE IF NOT EXISTS telegram_cursor (
                id integer PRIMARY KEY CHECK (id = 1), next_update bigint NOT NULL
            );
            CREATE TABLE IF NOT EXISTS phone_login (
                id integer PRIMARY KEY CHECK (id = 1),
                token_hash bytea NOT NULL,
                expires_at timestamptz NOT NULL
            );
            CREATE TABLE IF NOT EXISTS grafana_login (
                id integer PRIMARY KEY CHECK (id = 1),
                token_hash bytea NOT NULL,
                expires_at timestamptz NOT NULL
            );
            CREATE TABLE IF NOT EXISTS grafana_browser_session (
                token_hash bytea PRIMARY KEY,
                expires_at timestamptz NOT NULL
            );
        """)


def request_sync(db):
    db.execute("UPDATE worker_status SET sync_requested=true WHERE id=1")


def update_status(db, state, detail=None):
    db.execute("""
        UPDATE worker_status SET state=%s, detail=%s, heartbeat=now(),
          last_success=CASE WHEN %s='ok' THEN now() ELSE last_success END,
          sync_requested=CASE WHEN %s='running' THEN FALSE ELSE sync_requested END
        WHERE id=1
    """, (state, detail, state, state))


def heartbeat(db):
    return db.execute(
        "UPDATE worker_status SET heartbeat=now() WHERE id=1 RETURNING sync_requested"
    ).fetchone()[0]
