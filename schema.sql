CREATE TABLE IF NOT EXISTS receipts (
    id text PRIMARY KEY,
    created timestamptz NOT NULL,
    store text,
    event text,
    state text,
    paid numeric(14, 2)
);

CREATE INDEX IF NOT EXISTS receipts_created_idx ON receipts (created);

CREATE TABLE IF NOT EXISTS receipt_items (
    receipt_id text NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
    line integer NOT NULL,
    sku text,
    name text,
    category_code text,
    spend_group text,
    uom text,
    quantity numeric(16, 4),
    paid numeric(14, 2),
    PRIMARY KEY (receipt_id, line)
);

CREATE TABLE IF NOT EXISTS category_plans (
    month date NOT NULL,
    store text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    history_from date NOT NULL,
    history_until date NOT NULL,
    matched_pct numeric(5, 2) NOT NULL,
    recommendations jsonb NOT NULL,
    saved_categories jsonb NOT NULL,
    PRIMARY KEY (month, store)
);

CREATE OR REPLACE VIEW purchase_items AS
SELECT r.created, r.store, i.sku, i.name, i.category_code, i.uom,
       i.quantity, CASE WHEN r.event = 'RETURN' THEN -abs(i.paid) ELSE i.paid END AS paid,
       i.spend_group, i.receipt_id
FROM receipts r JOIN receipt_items i ON i.receipt_id = r.id
WHERE r.state = 'CONFIRMED' AND r.event IN ('PURCHASE', 'RETURN');

CREATE OR REPLACE VIEW purchase_totals AS
SELECT created, store, CASE WHEN event = 'RETURN' THEN -abs(paid) ELSE paid END AS paid
FROM receipts
WHERE state = 'CONFIRMED' AND event IN ('PURCHASE', 'RETURN');
