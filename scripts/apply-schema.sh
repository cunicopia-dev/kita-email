#!/usr/bin/env bash
# Apply the kita-email schema. Reads DATABASE_URL and KITA_DB_SCHEMA from env.
set -euo pipefail

: "${DATABASE_URL:?DATABASE_URL must be set}"
SCHEMA="${KITA_DB_SCHEMA:-app}"
if [[ ! "$SCHEMA" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
  echo "KITA_DB_SCHEMA must be a bare identifier, got: $SCHEMA" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sed "s/__KITA_SCHEMA__/${SCHEMA}/g" "${SCRIPT_DIR}/../schema.sql" \
  | psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -q

echo "kita-email schema applied to \"${SCHEMA}\""
