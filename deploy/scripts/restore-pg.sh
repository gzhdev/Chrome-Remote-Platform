#!/usr/bin/env bash
set -euo pipefail

# Restore RBP PostgreSQL database from a custom-format .dump produced by backup-pg.sh.
# Usage: DATABASE_URL=postgresql://rbp:rbp@127.0.0.1:5432/rbp ./restore-pg.sh <dump_file>

DUMP_FILE="${1:?Usage: restore-pg.sh <dump_file>}"
if [[ ! -f "$DUMP_FILE" ]]; then
  echo "Dump file not found: $DUMP_FILE" >&2
  exit 1
fi

if [[ -f "${DUMP_FILE}.sha256" ]]; then
  EXPECTED_SHA="$(awk 'NR==1 {print $1}' "${DUMP_FILE}.sha256")"
  if [[ -z "$EXPECTED_SHA" ]]; then
    echo "Invalid checksum file: ${DUMP_FILE}.sha256" >&2
    exit 1
  fi
  ACTUAL_SHA="$(sha256sum "$DUMP_FILE" | awk '{print $1}')"
  if [[ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]]; then
    echo "SHA-256 checksum mismatch for ${DUMP_FILE}: expected ${EXPECTED_SHA}, got ${ACTUAL_SHA}" >&2
    exit 1
  fi
fi

if [[ -n "${PG_CONTAINER:-}" ]]; then
  cat "$DUMP_FILE" | docker exec -i "$PG_CONTAINER" pg_restore \
    -U "${PGUSER:-rbp}" \
    -d "${PGDATABASE:-rbp}" \
    --clean --if-exists --no-owner --no-acl
else
  : "${DATABASE_URL:?DATABASE_URL or PG_CONTAINER is required}"
  pg_restore --dbname="${DATABASE_URL/postgresql+asyncpg/postgresql}" \
    --clean --if-exists --no-owner --no-acl "$DUMP_FILE"
fi

echo "Restore completed from: $DUMP_FILE"
