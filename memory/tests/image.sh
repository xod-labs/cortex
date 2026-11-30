#!/usr/bin/env bash
# The image's access (ADR-016 §3.8, phase 4), run by CI from the repository's root: built without
# its model, run with the test embedder, its two tokens checked; and without both tokens, it refuses
# to listen beyond the loopback.
set -euo pipefail

image=cortex-memory:test
read_token=read-token-for-the-image-test
index_token=index-token-for-the-image-test
docker build -f memory/Dockerfile --build-arg BAKE_MODEL=0 -t "$image" .

if docker run --rm -e CORTEX_MEMORY_TOKEN="$read_token" "$image" > refused.log 2>&1; then
  echo "the image served with one token"; cat refused.log; exit 1
fi
grep -q "both tokens" refused.log

docker run -d --name cortex-memory-test -p 127.0.0.1:6390:6390 \
  -e CORTEX_MEMORY_TOKEN="$read_token" -e CORTEX_MEMORY_INDEX_TOKEN="$index_token" \
  -e CORTEX_MEMORY_TESTING=1 -e CORTEX_MEMORY_EMBEDDER=testing "$image" > /dev/null
trap 'docker logs cortex-memory-test; docker rm -f cortex-memory-test > /dev/null' EXIT
for _ in $(seq 1 60); do
  curl -fs -H "Authorization: Bearer $index_token" http://127.0.0.1:6390/v1/status > /dev/null && break
  sleep 1
done

code() {   # code EXPECTED METHOD PATH TOKEN [extra curl arguments]
  local expected=$1 method=$2 path=$3 token=$4; shift 4
  local got
  got=$(curl -s -o /dev/null -w '%{http_code}' -X "$method" -H 'Content-Type: application/json' \
        -H 'Accept: application/json, text/event-stream' ${token:+-H "Authorization: Bearer $token"} "$@" \
        "http://127.0.0.1:6390$path")
  if [ "$got" != "$expected" ]; then echo "$method $path: $got, not $expected"; exit 1; fi
  echo "$method $path ${token:+(${token%%-*} token)}: $got"
}
tools='{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
code 401 GET /v1/status ""
code 401 POST /mcp "" -d "$tools"
code 200 GET /v1/status "$read_token"
code 200 POST /mcp "$read_token" -d "$tools"
code 403 POST /v1/push "$read_token" -d '{}'
code 403 GET "/v1/sections?source=x" "$read_token"
code 200 GET "/v1/sections?source=x" "$index_token"
code 403 GET /v1/status "$index_token" -H 'Origin: http://example.test'
docker exec cortex-memory-test test -w /data
echo "the image's access holds"
