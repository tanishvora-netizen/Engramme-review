#!/usr/bin/env bash
# Start a throwaway Postgres 16 for the tests on localhost:5433 (password "test").
# Tests read TEST_DATABASE_URL (default postgres://postgres:test@localhost:5433/postgres).
# It uses the same collation as docker-compose.yml. Byte-order comparison keeps ID lookups fast
# for every script.
set -euo pipefail
name=engramme-test-db
if ! docker info >/dev/null 2>&1; then
  echo "test-db.sh: cannot reach the Docker daemon" >&2
  exit 1
fi
if ! docker ps --format '{{.Names}}' | grep -qx "$name"; then
  docker run -d --rm --name "$name" -p 5433:5432 -e POSTGRES_PASSWORD=test \
    -e POSTGRES_INITDB_ARGS="--encoding=UTF8 --lc-collate=C --lc-ctype=C.UTF-8" postgres:16 >/dev/null
fi
for _ in $(seq 1 120); do
  if docker exec "$name" pg_isready -U postgres -h localhost >/dev/null 2>&1; then
    echo "$name ready on localhost:5433"
    exit 0
  fi
  sleep 0.5
done
echo "$name did not become ready" >&2
exit 1
