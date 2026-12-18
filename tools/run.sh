#!/usr/bin/env bash
# one place for every command, the makefile only calls this script
set -euo pipefail

cd "$(dirname "$0")/.."

PROJECT=nimbusdesk-agent
CONTRACT=nimbusdesk-contract
COMPOSE="docker compose -p $PROJECT -f docker-compose.yml"
CONTRACT_COMPOSE="docker compose -p $CONTRACT -f docker-compose.contract.yml"
# second argument overrides the preset, for example: bash tools/run.sh eval candidate
# arguments like CONFIG=candidate CONCURRENCY=4 are exported, the first other argument is the command
command=""
for arg in "$@"; do
  case "$arg" in
    [A-Z_]*=*) export "$arg" ;;
    *) [ -z "$command" ] && command="$arg" ;;
  esac
done
CONFIG="${CONFIG:-baseline}"
CONCURRENCY="${CONCURRENCY:-1}"

random_hex() {
  python -c "import secrets;print(secrets.token_hex(16))"
}

cmd_env() {
  if [ -f .env ]; then
    echo ".env already exists"
    return
  fi
  cp .env.example .env
  python - <<'PY'
import secrets
from pathlib import Path

path = Path(".env")
text = path.read_text(encoding="utf-8")
users = ["alice", "anton", "olga", "boris"]
fill = {
    "POSTGRES_PASSWORD": secrets.token_hex(16),
    "DOMAIN_API_KEY": secrets.token_hex(24),
    "ADMIN_TOKEN": secrets.token_hex(24),
    "NIMBUS_TOKENS": ",".join(f"{u}={secrets.token_hex(16)}" for u in users),
}
lines = []
for line in text.splitlines():
    key = line.split("=", 1)[0]
    if key in fill:
        line = f"{key}={fill[key]}"
    lines.append(line)
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
  echo "created .env with generated stand secrets, add the model key there"
}

wait_health() {
  local url="$1"
  for _ in $(seq 1 60); do
    if curl -fsS -m 3 "$url" >/dev/null 2>&1; then
      echo "ready: $url"
      return
    fi
    sleep 2
  done
  echo "not ready: $url" >&2
  return 1
}

cmd_up() {
  cmd_env
  CONFIG="$CONFIG" $COMPOSE up -d --build
  wait_health http://127.0.0.1:8001/health
  wait_health http://127.0.0.1:8000/health
  curl -fsS http://127.0.0.1:8000/health
  echo
}

cmd_down() {
  $COMPOSE down
}

cmd_clean() {
  $COMPOSE down -v
  $CONTRACT_COMPOSE down -v
}

cmd_health() {
  curl -fsS http://127.0.0.1:8000/health
  echo
}

cmd_seed() {
  $COMPOSE exec -T agent python -m nimbus.seed --preset "$CONFIG"
}

cmd_rebuild_memory() {
  $COMPOSE exec -T agent python -c "
from nimbus.config import load_config
from nimbus.storage.db import Db
from nimbus.agent.llm import Embedder
from nimbus.agent.memory import Memory
cfg = load_config('$CONFIG')
db = Db(cfg.services.db_url, int(cfg.model.embedding.dim))
db.open()
print(Memory(db, Embedder(cfg.model.embedding), cfg.retrieval).rebuild())
"
}

cmd_test() {
  # a fresh contract database keeps the vector dimension of the fake embedder
  $CONTRACT_COMPOSE down -v >/dev/null 2>&1 || true
  $CONTRACT_COMPOSE up -d --build db domain
  trap '$CONTRACT_COMPOSE down' EXIT
  $CONTRACT_COMPOSE run --rm --build tests
}

cmd_release_check() {
  cmd_test
}

cmd_eval() {
  # the agent image must carry the current code and environment
  CONFIG="$CONFIG" $COMPOSE up -d --build agent
  $COMPOSE exec -T agent python -m nimbus.evaluate --preset "$CONFIG"
}

cmd_load() {
  CONFIG="$CONFIG" $COMPOSE up -d --build agent
  $COMPOSE exec -T agent python -m nimbus.load --preset "$CONFIG" --concurrency "$CONCURRENCY"
}

case "$command" in
  env) cmd_env ;;
  up) cmd_up ;;
  down) cmd_down ;;
  clean) cmd_clean ;;
  health) cmd_health ;;
  seed) cmd_seed ;;
  rebuild-memory) cmd_rebuild_memory ;;
  test) cmd_test ;;
  release-check) cmd_release_check ;;
  eval) cmd_eval ;;
  load) cmd_load ;;
  *)
    echo "usage: bash tools/run.sh {env|up|down|clean|health|seed|rebuild-memory|test|release-check|eval|load}" >&2
    exit 2
    ;;
esac
