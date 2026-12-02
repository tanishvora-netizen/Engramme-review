#!/usr/bin/env bash
# Start a throwaway Postgres 16 for the tests on localhost:5433 (password "test").
# It uses the same collation as docker-compose.yml. Byte-order comparison keeps lookups fast for
# IDs in any writing system.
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
    collation=$(docker exec "$name" psql -U postgres -Atc "SELECT datcollate FROM pg_database WHERE datname = 'postgres'")
    if [ "$collation" != C ]; then
      echo "test-db.sh: warning: $name collates text as $collation, not C." \
        "Recreate it with: docker rm -f $name && scripts/test-db.sh" >&2
    fi
    echo "$name ready on localhost:5433"
    exit 0
  fi
  sleep 0.5
done
echo "$name did not become ready" >&2
exit 1
