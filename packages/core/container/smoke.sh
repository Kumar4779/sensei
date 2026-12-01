#!/usr/bin/env bash
# Smoke check for the Sensei core image (#46). Run from the repository root:
#
#   bash packages/core/container/smoke.sh            # build, then check
#   SKIP_BUILD=1 IMAGE=sensei-core:dev bash ...      # check an image already built
#
# It needs Docker, curl and python3 on the host, and no model, no key and no network beyond the base-image pull.
# The checks, in order:
#   1. the image builds from the checkout (a canary secret planted beside it must not end up inside);
#   2. no key material in the image: the canary is absent from the exported filesystem, and no key, token or
#      secret is set in the image's environment;
#   3. the container runs as a non-root user;
#   4. it starts, /health answers, and one /run on the fake backend completes end to end;
#   5. a memory fact written before the container is removed is recalled by a new container on the same volume;
#   6. inside the container, a call to an unlisted destination is refused by egress enforcement, and logged;
#   7. a SENSEI_OLLAMA_URL that egress.toml doesn't recognise stops the gateway from starting.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
IMAGE=${IMAGE:-sensei-core:smoke}
PORT=${PORT:-18765}
NAME=sensei-core-smoke
VOLUME=sensei-core-smoke-data
TOKEN=$(python3 -c 'import secrets; print(secrets.token_hex(24))')  # this run only; never in the image
CANARY="SENSEI-CANARY-$(python3 -c 'import secrets; print(secrets.token_hex(12))')"
FACT="The smoke-test user's favourite tea is genmaicha"
WORK=$(mktemp -d)

pass() { printf 'PASS  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*" >&2; docker logs "$NAME" 2>&1 | tail -20 >&2 || true; exit 1; }
cleanup() {
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker volume rm -f "$VOLUME" >/dev/null 2>&1 || true
  rm -f "$ROOT/packages/core/.env.canary"
  rm -rf "$WORK"
}
trap cleanup EXIT
cleanup_container() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }

start() {  # a fresh container on the shared volume, fake backends, this run's token
  docker run -d --name "$NAME" -p "127.0.0.1:$PORT:8765" -v "$VOLUME:/data" \
    -e SENSEI_GATEWAY_TOKEN="$TOKEN" -e SENSEI_BACKENDS=fake "$IMAGE" >/dev/null
  for _ in $(seq 1 60); do
    if curl -fsS "http://127.0.0.1:$PORT/health" >"$WORK/health.json" 2>/dev/null; then return 0; fi
    sleep 1
  done
  fail "the gateway did not answer /health within 60 s"
}

api() {  # api METHOD PATH [JSON]
  local args=(-fsS -X "$1" "http://127.0.0.1:$PORT$2" -H "X-Sensei-Token: $TOKEN" -H 'Content-Type: application/json')
  if [ $# -ge 3 ]; then args+=(--data "$3"); fi
  curl "${args[@]}"
}

# ---- 1. build ---------------------------------------------------------------------------------------------
if [ -z "${SKIP_BUILD:-}" ]; then
  # A planted secret next to the build inputs, and in the build's environment: neither may reach the image.
  printf 'KIMI_API_KEY=%s\n' "$CANARY" >"$ROOT/packages/core/.env.canary"
  KIMI_API_KEY="$CANARY" docker build --quiet -t "$IMAGE" "$ROOT/packages/core" >/dev/null
  rm -f "$ROOT/packages/core/.env.canary"
fi
SIZE=$(docker image inspect "$IMAGE" --format '{{.Size}}')
pass "image $IMAGE built: $(python3 -c "print(f'{$SIZE / 1e6:.1f} MB')") ($SIZE bytes)"

# ---- 2. no key material in the image ------------------------------------------------------------------------
cid=$(docker create "$IMAGE")
docker export "$cid" | tar -x -C "$WORK" --exclude='proc' --exclude='sys' --exclude='dev' -f - 2>/dev/null || true
docker rm "$cid" >/dev/null
if grep -rIl --exclude-dir=proc "$CANARY" "$WORK" 2>/dev/null | grep -q .; then fail "the canary secret is inside the image"; fi
docker image inspect "$IMAGE" --format '{{range .Config.Env}}{{println .}}{{end}}' >"$WORK/env.txt"
if grep -Ei '^[A-Z_]*(API_KEY|_TOKEN|SECRET|PASSWORD)=' "$WORK/env.txt" | grep -q .; then
  fail "the image's environment sets a key or token: $(grep -Ei '(API_KEY|_TOKEN|SECRET|PASSWORD)=' "$WORK/env.txt" | cut -d= -f1)"
fi
docker history --no-trunc "$IMAGE" --format '{{.CreatedBy}}' | grep -q "$CANARY" && fail "the canary is in the image history"
rm -rf "${WORK:?}"/*
pass "no key material: canary absent from the filesystem and history; no key, token or secret in the image env"

# ---- 3-4. start, health, one fake-backend run -----------------------------------------------------------------
docker volume create "$VOLUME" >/dev/null
start
uid=$(docker exec "$NAME" id -u)
[ "$uid" != "0" ] || fail "the container runs as root"
pass "runs as uid $uid (non-root); /health: $(cat "$WORK/health.json")"

BODY=$(python3 -c 'import json, sys; print(json.dumps({"prompt": "Please note my tea preference.",
  "sensitivity_class": "LOCAL_ONLY", "difficulty": "simple", "remember": [sys.argv[1]]}))' "$FACT")
api POST /run "$BODY" >"$WORK/run1.json" || fail "the first /run did not complete"
python3 - "$WORK/run1.json" <<'EOF' || fail "the first /run returned an unexpected result"
import json, sys
r = json.load(open(sys.argv[1]))
assert r["route"] == "local_private" and r["response"] == "fake local_private response", r
EOF
pass "/run completed end to end on the fake backend: $(cat "$WORK/run1.json")"

ENTRY=$(api GET /memory/beliefs | python3 -c "import json,sys; [e]=[e for e in json.load(sys.stdin) if e['fact']==sys.argv[1]]; print(e['id'])" "$FACT") \
  || fail "the fact was not written to memory"
pass "memory written before the restart: entry $ENTRY"

# ---- 5. persistence across a new container on the same volume --------------------------------------------------
cleanup_container
start
api GET /memory/beliefs | python3 -c "import json,sys; assert any(e['id']==sys.argv[1] for e in json.load(sys.stdin))" "$ENTRY" \
  || fail "the memory entry did not survive the restart"
api POST /run '{"prompt": "What is my favourite tea?", "sensitivity_class": "LOCAL_ONLY", "difficulty": "simple"}' >/dev/null \
  || fail "the /run after the restart did not complete"
docker exec "$NAME" cat /data/traces/gateway.jsonl | python3 -c "
import json, sys
recalls = [json.loads(l)['payload'] for l in sys.stdin if '\"memory_recall\"' in l]
last = recalls[-1]
assert last['recalled'] >= 1 and sys.argv[1] in [e['id'] for e in last['entries']], last
print(json.dumps(last))" "$ENTRY" >"$WORK/recall.json" || fail "the fact was not recalled after the restart"
pass "after a new container on the same volume, the fact was recalled: $(cat "$WORK/recall.json")"

# ---- 6. egress enforcement inside the container ----------------------------------------------------------------
docker exec "$NAME" python -c "
from sensei_core.egress import EgressBlocked, EgressGuard
try:
    EgressGuard('kimi')('https://example.com/', timeout=5)
except EgressBlocked as e:
    print(e)
else:
    raise SystemExit('an unlisted destination was NOT refused')" >"$WORK/blocked.txt" || fail "egress enforcement did not refuse"
docker exec "$NAME" sh -c 'grep "\"decision\": \"blocked\"" /data/egress.jsonl | tail -1' >"$WORK/blocked.json"
grep -q '"destination": "https://example.com"' "$WORK/blocked.json" || fail "the refusal was not in the egress log"
grep -q '"egress_mode": "enforce"' "$WORK/blocked.json" || fail "the egress log does not say enforce"
pass "inside the container: $(cat "$WORK/blocked.txt"); logged: $(cat "$WORK/blocked.json")"

# ---- 7. an unrecognised local model host refuses to start --------------------------------------------------------
cleanup_container
if docker run --rm -e SENSEI_GATEWAY_TOKEN="$TOKEN" -e SENSEI_BACKENDS=fake \
     -e SENSEI_OLLAMA_URL=http://models.example.net:11434 "$IMAGE" >"$WORK/refused.txt" 2>&1; then
  fail "the gateway started with an unrecognised SENSEI_OLLAMA_URL"
fi
grep -q "not widened" "$WORK/refused.txt" || fail "unexpected refusal: $(cat "$WORK/refused.txt")"
pass "an unrecognised SENSEI_OLLAMA_URL stops startup: $(tail -1 "$WORK/refused.txt")"

echo "all container checks passed"
