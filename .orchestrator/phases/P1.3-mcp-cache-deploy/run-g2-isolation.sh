#!/usr/bin/env bash
set -euo pipefail

# Reproducible G2 host network-isolation & H-01 non-root model mount verification script.
# Uses temporary Compose override ONLY to substitute a lightweight /healthz HTTP listener
# (because this host lacks nvidia-ctk GPU runtime for BGE CUDA); ALL production networks,
# volumes, depends_on, and non-root UID 10001 from deploy/docker-compose.yml remain intact.

tmp_override=$(mktemp /tmp/strata-g2-r3-override.XXXXXX.yml)
cleanup() {
  STRATA_JWT_SECRET=0123456789abcdef0123456789abcdef \
  POSTGRES_PASSWORD=g2_pg_pass \
  MINIO_ROOT_USER=g2minio \
  MINIO_ROOT_PASSWORD=g2_minio_pass \
  STRATA_MCP_PORT=18089 \
  STRATA_AGENT_IMAGE=python:3.12 \
  docker compose -p strata-g2-r3 -f deploy/docker-compose.yml -f "$tmp_override" --profile ingest --profile eval-sandbox down -v --remove-orphans >/dev/null 2>&1 || true
  rm -f "$tmp_override"
}
trap cleanup EXIT

cat > "$tmp_override" <<'YAML'
services:
  strata-mcp:
    image: python:3.12
    build: !reset null
    user: "10001:10001"
    entrypoint: [python, -c]
    command:
      - |
        import http.server, json
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"status": "ok", "service": "strata-mcp"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args): pass
        http.server.HTTPServer(("0.0.0.0", 8080), H).serve_forever()
    healthcheck:
      test: [CMD, python, -c, "import urllib.request; urllib.request.urlopen(\"http://127.0.0.1:8080/healthz\", timeout=2).close()"]
      interval: 2s
      timeout: 2s
      start_period: 2s
      retries: 15
  strata-ingest:
    image: python:3.12
    build: !reset null
    user: "10001:10001"
    entrypoint: [python]
  strata-ingress:
    image: python:3.12
    entrypoint: [python, -c]
    command:
      - |
        import asyncio
        async def pipe(r, w):
            try:
                while chunk := await r.read(65536):
                    w.write(chunk); await w.drain()
            finally:
                w.close()
        async def handle(cr, cw):
            ur, uw = await asyncio.open_connection("strata-mcp", 8080)
            await asyncio.gather(pipe(cr, uw), pipe(ur, cw), return_exceptions=True)
        async def main():
            srv = await asyncio.start_server(handle, "0.0.0.0", 8080)
            async with srv: await srv.serve_forever()
        asyncio.run(main())
YAML

export STRATA_JWT_SECRET=0123456789abcdef0123456789abcdef
export POSTGRES_PASSWORD=g2_pg_pass
export MINIO_ROOT_USER=g2minio
export MINIO_ROOT_PASSWORD=g2_minio_pass
export STRATA_MCP_PORT=18089
export STRATA_AGENT_IMAGE=python:3.12

compose=(docker compose -p strata-g2-r3 -f deploy/docker-compose.yml -f "$tmp_override" --profile eval-sandbox)

echo "=== 0. Compose static config check (base & GPU overlay) ==="
docker compose --env-file /dev/null -f deploy/docker-compose.yml --profile ingest --profile eval-sandbox config -q
docker compose --env-file /dev/null -f deploy/docker-compose.yml -f deploy/docker-compose.gpu.yml --profile ingest --profile eval-sandbox config -q
echo "Compose config OK (base + GPU overlay)"

echo "=== 1. Start full backend (postgres, redis, etcd, minio, milvus) + strata-mcp + strata-ingress + agent-sandbox ==="
"${compose[@]}" up -d --wait strata-ingress agent-sandbox

echo "=== 2. Network internal flags ==="
docker network inspect strata-g2-r3_strata-backend strata-g2-r3_strata-mcp-net strata-g2-r3_strata-host-edge --format '{{.Name}} internal={{.Internal}}'

echo "=== 3. Host loopback ingress port binding & /healthz ==="
"${compose[@]}" port strata-ingress 8080
curl --fail --silent --show-error "http://127.0.0.1:18089/healthz"
echo ""

echo "=== 4. H-01 Non-root (UID 10001) exact mount view readability check inside strata-mcp ==="
"${compose[@]}" exec -T strata-mcp python - <<'PY'
import os
from pathlib import Path
assert os.getuid() == 10001, os.getuid()
assert not Path("/app/data/snapshots/raw").exists(), "raw/ must not be mounted in strata-mcp"
assert Path("/app/data/snapshots/manifest.json").is_file()
assert Path("/app/data/probe_map.yaml").is_file()
qwen = Path("/models/hub/models--Qwen--Qwen3-Embedding-0.6B/snapshots/97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3")
bge = Path("/models/hub/models--BAAI--bge-reranker-v2-m3/snapshots/953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e")
qwen_files = ("config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt")
bge_files = ("config.json", "model.safetensors", "sentencepiece.bpe.model", "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json")
for label, root, files in (("Qwen3", qwen, qwen_files), ("BGE", bge, bge_files)):
    for name in files:
        p = root / name
        resolved = p.resolve(strict=True)
        with p.open("rb") as fh:
            head = fh.read(16)
        assert len(head) > 0, f"empty {p}"
        print(f"strata-mcp READ OK [{label}] {name} -> {resolved} ({p.stat().st_size} bytes)")
PY

echo "=== 5. H-01 Non-root (UID 10001) exact mount view readability check inside strata-ingest ==="
docker compose -p strata-g2-r3 -f deploy/docker-compose.yml -f "$tmp_override" --profile ingest run --rm --no-deps -T strata-ingest - <<'PY'
import os
from pathlib import Path
assert os.getuid() == 10001, os.getuid()
assert Path("/app/data/snapshots/manifest.json").is_file()
assert Path("/app/data/snapshots/raw/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/keps/sig-apps/3329-retriable-and-non-retriable-failures/README.md").is_file()
qwen = Path("/models/hub/models--Qwen--Qwen3-Embedding-0.6B/snapshots/97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3")
for name in ("config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt"):
    p = qwen / name
    resolved = p.resolve(strict=True)
    with p.open("rb") as fh:
        head = fh.read(16)
    assert len(head) > 0, f"empty {p}"
    print(f"strata-ingest READ OK [Qwen3] {name} -> {resolved} ({p.stat().st_size} bytes)")
assert not Path("/models/hub/models--BAAI--bge-reranker-v2-m3").exists(), "BGE should not be mounted in strata-ingest"
PY

echo "=== 6. Extract backend container IPs via docker inspect ==="
pg_cid=$("${compose[@]}" ps -q postgres)
redis_cid=$("${compose[@]}" ps -q redis)
milvus_cid=$("${compose[@]}" ps -q milvus)
pg_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$pg_cid")
redis_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$redis_cid")
milvus_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$milvus_cid")
echo "Resolved backend IPs: postgres=$pg_ip:5432 redis=$redis_ip:6379 milvus=$milvus_ip:19530"

echo "=== 7. M-03 strata-mcp positive backend reachability (with DNS-to-IP cross-check) & public internet block ==="
"${compose[@]}" exec -T strata-mcp python - "$pg_ip" "$redis_ip" "$milvus_ip" <<'PY'
import socket, sys
expected = {"postgres": (sys.argv[1], 5432), "redis": (sys.argv[2], 6379), "milvus": (sys.argv[3], 19530)}
for svc, (exp_ip, port) in expected.items():
    resolved_ip = socket.gethostbyname(svc)
    assert resolved_ip == exp_ip, f"{svc} DNS {resolved_ip} != docker inspect {exp_ip}"
    with socket.create_connection((svc, port), timeout=3):
        print(f"strata-mcp -> {svc} (resolved={resolved_ip}:{port}) OK")
try:
    with socket.create_connection(("1.1.1.1", 443), timeout=2):
        raise AssertionError("UNEXPECTED public internet egress from strata-mcp")
except OSError as exc:
    print(f"strata-mcp -> public-internet (1.1.1.1:443) BLOCKED ({type(exc).__name__})")
PY

echo "=== 8. M-03 agent-sandbox negative backend block (exact same IPs) & strata-mcp positive reachability ==="
"${compose[@]}" exec -T agent-sandbox python - "$pg_ip" "$redis_ip" "$milvus_ip" <<'PY'
import socket, sys, urllib.request
with urllib.request.urlopen("http://strata-mcp:8080/healthz", timeout=5) as resp:
    assert resp.status == 200, resp.status
print("agent-sandbox -> http://strata-mcp:8080/healthz OK (200)")
with open("/tmp/strata-codex/config.toml") as fh:
    cfg = fh.read()
assert 'web_search = "disabled"' in cfg
assert 'url = "http://strata-mcp:8080/mcp"' in cfg
print("agent-sandbox Codex config web_search=disabled & MCP URL verified")
for label, host, port in (("postgres", sys.argv[1], 5432), ("redis", sys.argv[2], 6379), ("milvus", sys.argv[3], 19530), ("public-internet", "1.1.1.1", 443)):
    assert host, f"missing IP for {label}"
    try:
        with socket.create_connection((host, port), timeout=2):
            raise AssertionError(f"UNEXPECTED reachability from agent-sandbox to {label} ({host}:{port})")
    except OSError as exc:
        print(f"agent-sandbox -> {label} ({host}:{port}) BLOCKED ({type(exc).__name__})")
PY

echo "=== G2 R3 REPRODUCIBLE MILVUS ISOLATION + H-01 MODEL READABILITY PASSED ==="
