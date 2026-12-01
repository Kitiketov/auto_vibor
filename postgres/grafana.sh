#!/bin/sh
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -v reader_password="$GRAFANA_DB_PASSWORD" <<'SQL'
CREATE ROLE x5_grafana LOGIN PASSWORD :'reader_password';
GRANT SELECT ON purchase_items, purchase_totals, category_plans TO x5_grafana;
SQL
