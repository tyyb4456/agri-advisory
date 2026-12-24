#!/usr/bin/env bash
# Builds the image and runs the whole stack for real, then stops parts of it.
#
#   bash scripts/check_stack.sh
#
# It works on a copy, with its own project name, passwords, volumes and port. It
# never touches the agri-advisor-ai containers, volumes or .env. Gemini and
# WhatsApp are not called.
set -euo pipefail
export MSYS_NO_PATHCONV=1      # Git Bash on Windows must not change container paths

project=agri-stack-check
url=http://127.0.0.1:18000
folder=$(mktemp -d)
cd "$(dirname "$0")/.."
cp -r Dockerfile .dockerignore docker-compose.yml pyproject.toml uv.lock alembic.ini alembic app "$folder"
cd "$folder"

password=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
cat > .env <<ENV
POSTGRES_PASSWORD=$password
REDIS_PASSWORD=$password
SECRET_KEY=$password$password
DATABASE_URL=replaced-by-compose
GOOGLE_API_KEY=not-a-key
WHATSAPP_VERIFY_TOKEN=verify-$password
ENV
echo "private" > create_admin.py
cat > check.yml <<'YML'
x-image: &image
  image: agri-advisor:stack-check
services:
  migrate: *image
  api:
    <<: *image
    ports: !override ["127.0.0.1:18000:8000"]
  celery-worker: *image
  celery-beat: *image
YML
# Without --env-file, a variable of the calling shell could replace a password.
dc() { env -u POSTGRES_PASSWORD -u REDIS_PASSWORD docker compose -p "$project" -f docker-compose.yml -f check.yml "$@"; }

finish() {
  code=$?
  if [ $code -ne 0 ]; then echo "── FAILED. Last logs:"; dc ps -a; dc logs --tail 40; fi
  dc down --volumes --timeout 5 >/dev/null 2>&1 || echo "could not clean up $project"
  cd / && rm -rf "$folder"
  exit $code
}
trap finish EXIT

# curl for Windows cannot open /dev/null itself, so the shell does it.
status() { curl -s -m 10 -w '\n%{http_code}' "$url$1" | tail -n 1 || true; }
expect() {   # path, wanted status; tries for 40 seconds
  for _ in $(seq 40); do
    got=$(status "$1"); [ "$got" = "$2" ] && { echo "ok   $1 answers $2 ($3)"; return; }
    sleep 1
  done
  echo "BAD  $1 answers $got, not $2 ($3)"; return 1
}
ok() { echo "ok   $1"; }

dc build --quiet
dc up -d --wait --wait-timeout 180
expect /health 200 "running"
expect /ready 200 "Postgres and Redis are up"

revision=$(dc exec -T api alembic current 2>/dev/null)
[[ $revision == *"(head)"* ]]; ok "the migration step ran: $revision"

for service in api celery-worker celery-beat; do
  user=$(dc exec -T $service id -u); [ "$user" != 0 ]
  dc exec -T $service sh -c '! ls -a /app | grep -E "^\.env|create_admin|\.weather_cache|^tests$|^\.git"'
done
ok "no container runs as root, and no private file is in the image"

dc exec -T api python -c "from app.tasks.advisory_tasks import cleanup_stuck_advisories as t; t.delay()"
for _ in $(seq 30); do
  dc logs celery-worker | grep -q "cleanup_stuck_advisories.*succeeded" && done=1 && break; sleep 1
done
[ "${done:-}" = 1 ]; ok "the worker ran a job from the queue"

dc exec -T celery-worker python -c "from app.services.agent import runner"
ok "the agent and its weather cache load without root"

# The unit tests only have a fake of this Redis script.
dc exec -T api python - <<'PY'
import asyncio
import redis
from app.core.config import settings
from app.core.dependencies import get_redis_pool
from app.services import login

phone = "+923001234567"
worker = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)

async def check():
    api = get_redis_pool()
    code = login.new_code(worker, phone)
    answers = await asyncio.gather(*(login.use_code(api, phone, code) for _ in range(10)))
    assert sum(answers) == 1, "a code must work exactly once"
    code = login.new_code(worker, phone)
    for _ in range(login.MAX_TRIES):
        assert not await login.use_code(api, phone, "x")
        left = worker.ttl(login.code_key(phone))
        assert left == -2 or 0 < left <= login.CODE_SECONDS, "a code must expire"
    assert not await login.use_code(api, phone, code), "too many tries must end a code"

asyncio.run(check())
PY
ok "a login code works once and ends after too many tries"

curl -s "$url/api/v1/farmers/+923001234567" >/dev/null
curl -s "$url/api/v1/webhooks/webhook?hub.verify_token=verify-$password" >/dev/null
sleep 1
dc logs api | grep -q "/api/v1/farmers/"
if dc logs | grep -E "3001234567|$password"; then echo "BAD  a phone or secret is in the logs"; exit 1; fi
ok "no phone number, password or token in the logs"

dc exec -T redis redis-cli set stack-check kept >/dev/null
dc restart --timeout 5 celery-beat >/dev/null
dc exec -T celery-beat sh -c 'ls /var/lib/celerybeat/schedule*' >/dev/null
ok "beat keeps its schedule on the volume"

dc stop --timeout 5 redis 2>/dev/null
expect /ready 503 "Redis is stopped"
expect /health 200 "Redis is stopped"
[ "$(curl -s "$url/ready")" = '{"status":"not ready"}' ]; ok "/ready gives no details"
dc up -d --no-deps --force-recreate --wait redis 2>/dev/null
expect /ready 200 "Redis is back"
[ "$(dc exec -T redis redis-cli get stack-check | tr -d '\r')" = kept ]; ok "a new Redis container has the old data"

dc stop --timeout 5 postgres 2>/dev/null
expect /ready 503 "Postgres is stopped"
dc start postgres 2>/dev/null
expect /ready 200 "Postgres is back"
echo "The stack works."
