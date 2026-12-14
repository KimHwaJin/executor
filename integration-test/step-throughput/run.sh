#!/usr/bin/env bash
# Run the working copy or an exported revision without exposing host ports.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
src=$(cd "${BENCH_SOURCE:-$here/../..}" && pwd)
rounds=${1:-5}
[[ $rounds =~ ^[1-9][0-9]*$ ]] || exit 2
executor=${EXECUTOR_IMAGE:-executor-service:local}
jupyter=${JUPYTER_IMAGE:-executor-jupyter:local}
tag="executor-bench-$(openssl rand -hex 6)"
pass=$(openssl rand -hex 16)
cleanup() {
    docker rm -fv "$tag-db" "$tag-r" "$tag-j" "$tag-e" >/dev/null 2>&1 || true
    docker network rm "$tag" >/dev/null
}
docker network create --internal "$tag" >/dev/null
trap cleanup EXIT
docker run --rm --name "$tag-db" --network "$tag" --network-alias pg \
    -d -e POSTGRES_PASSWORD="$pass" postgres:16-alpine >/dev/null
docker run --rm --name "$tag-r" --network "$tag" --network-alias redis \
    -d redis:7-alpine >/dev/null
docker run --rm --name "$tag-j" --network "$tag" --network-alias lab \
    -d --cpus 2 -e PYTHONPATH=/ext -e JUPYTER_TOKEN="$pass" \
    -v "$src/deploy/jupyter/extension/src:/ext:ro" "$jupyter" >/dev/null
ready() {
    docker exec "$tag-db" pg_isready -U postgres >/dev/null &&
        docker exec "$tag-j" sh -c 'curl -fsS -H "Authorization: token $JUPYTER_TOKEN" http://127.0.0.1:8888/executor/resource-status >/dev/null'
}
for i in {1..45}; do
    if ready 2>/dev/null; then break; fi
    sleep 1
done
ready
docker run --rm --name "$tag-e" --network "$tag" --cpus 1 \
    -e TEST_TOKEN="$pass" -e DATABASE_URL="postgresql+psycopg://postgres:$pass@pg/postgres" \
    -e REDIS_URL=redis://redis:6379/0 -e STORAGE_ROOT=/tmp/bench \
    -e PYTHONPATH=/app/src:/bench -v "$src/src:/app/src:ro" \
    -v "$src/tests/runtime_credentials.py:/bench/tests/runtime_credentials.py:ro" \
    -v "$src/scripts/jupyter_multi_smoke.py:/bench/scripts/jupyter_multi_smoke.py:ro" \
    -v "$here/bench.py:/bench/bench.py:ro" --entrypoint python "$executor" \
    /bench/bench.py "$rounds" "${2:-}"
