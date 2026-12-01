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
