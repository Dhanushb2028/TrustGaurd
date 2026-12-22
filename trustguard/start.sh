#!/usr/bin/env sh

set -eu

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
PROJECT="$ROOT/trustguard"

if ! command -v docker >/dev/null 2>&1; then
  echo "Error: Docker is not installed or is not on PATH." >&2
  exit 1
fi

if ! docker info >/dev/null 2>&1; then
  echo "Error: Docker is not running or the current user cannot access it." >&2
  exit 1
fi

cd "$PROJECT"

if [ ! -f .env ]; then
  cp .env.example .env
fi

if grep -Eq '^TG_KMS_MASTER_KEY_B64=$' .env; then
  KEY="$(python3 -c 'import base64, os; print(base64.b64encode(os.urandom(32)).decode())')"
  sed -i "s|^TG_KMS_MASTER_KEY_B64=.*|TG_KMS_MASTER_KEY_B64=$KEY|" .env
  echo "Created .env with a fresh local KMS key."
fi

echo "Starting TrustGuard..."
docker compose up --build -d

echo "Waiting for TrustGuard to become ready..."
for port_url in \
  "http://127.0.0.1:8000/readyz" \
  "http://127.0.0.1:8080"; do
  attempts=0
  while [ "$attempts" -lt 60 ]; do
    if curl --fail --silent --show-error --max-time 2 "$port_url" >/dev/null 2>&1; then
      break
    fi
    attempts=$((attempts + 1))
    sleep 2
  done

  if [ "$attempts" -ge 60 ]; then
    echo "Error: TrustGuard did not become ready at $port_url" >&2
    docker compose ps
    docker compose logs --tail 40
    exit 1
  fi
done

echo "TrustGuard is running."
echo "Console: http://localhost:8080"
echo "API docs: http://localhost:8000/docs"
