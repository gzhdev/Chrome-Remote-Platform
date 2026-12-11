#!/usr/bin/env bash
set -euo pipefail

# Backup RBP PostgreSQL database to a custom-format dump (.dump) + SHA-256 sidecar.
# Usage: DATABASE_URL=postgresql://rbp:rbp@127.0.0.1:5432/rbp ./backup-pg.sh [output_dir]

OUT_DIR="${1:-./backups}"
mkdir -p "$OUT_DIR"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
DUMP_FILE="${OUT_DIR}/rbp-pg-${TS}.dump"

if [[ -n "${PG_CONTAINER:-}" ]]; then
  docker exec "$PG_CONTAINER" pg_dump \
    -U "${PGUSER:-rbp}" \
    -d "${PGDATABASE:-rbp}" \
    --format=custom --no-owner --no-acl > "$DUMP_FILE"
else
  : "${DATABASE_URL:?DATABASE_URL or PG_CONTAINER is required}"
  pg_dump "${DATABASE_URL/postgresql+asyncpg/postgresql}" \
    --format=custom --no-owner --no-acl -f "$DUMP_FILE"
fi

(cd "$(dirname "$DUMP_FILE")" && sha256sum "$(basename "$DUMP_FILE")" > "$(basename "$DUMP_FILE").sha256")
echo "Backup created: $DUMP_FILE"
