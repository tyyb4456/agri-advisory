#!/usr/bin/env bash
# Restores a backup into a throwaway database and counts the rows.
#
#   bash scripts/check_backup.sh /d/agri-advisor-backups/agri-2026-01-31-120000.dump
#
# It has no network, and never touches the real database or its volume.
set -euo pipefail
export MSYS_NO_PATHCONV=1

[ $# -eq 1 ] && [ -s "$1" ] || { echo "Give one backup file that is not empty."; exit 2; }
name=agri-backup-check-$$
trap 'docker rm --force --volumes "$name" >/dev/null 2>&1 || true' EXIT
docker run --detach --name "$name" --network none --env POSTGRES_HOST_AUTH_METHOD=trust \
  postgres:17-alpine >/dev/null

# Over TCP: while the image sets itself up, Postgres listens only on its socket.
for _ in $(seq 60); do
  docker exec "$name" pg_isready -q -h 127.0.0.1 -U postgres && ready=1 && break
  sleep 1
done
[ "${ready:-}" = 1 ] || { echo "The throwaway database did not start."; exit 1; }

docker exec "$name" createdb -U postgres restored
docker exec -i "$name" pg_restore -U postgres -d restored --exit-on-error < "$1"
sql() { docker exec "$name" psql -U postgres -d restored -v ON_ERROR_STOP=1 -At -F ' ' -c "$1"; }

revision=$(sql "SELECT version_num FROM alembic_version")
[ -n "$revision" ] || { echo "The backup has no migration number."; exit 1; }
echo "The backup can be restored. Migration $revision, rows per table:"
for table in $(sql "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"); do
  echo "  $table $(sql "SELECT count(*) FROM \"$table\"")"
done
