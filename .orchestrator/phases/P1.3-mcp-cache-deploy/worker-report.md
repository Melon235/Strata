# Strata P1.3 实现与验证报告

主仓 `main` 提交 `8378495825f8fa7082ed3d5300cc5c26781d741c`（`P1.3: add Streamable HTTP, fenced evidence cache, and isolated deployment`）。提交包含下表 16 个文件。AtlasRAG 保持 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`，`git status --porcelain --untracked-files=all` 无输出。本阶段报告和 Orchestrator 输入留在工作区。全程离线，未执行 push。

## 交付与安全边界

| 文件 | 实现位置和行为 |
|---|---|
| `pyproject.toml` | `:13` 将 MCP SDK 约束为 `>=2.3.0,<3.0.0`，以预装的 2.3.0 实测。 |
| `src/strata/config.py` | `:37` 扩展缓存开关、TTL、恢复节流、Redis 超时和 MCP 绑定、路径、allowlist、请求与响应上限、发送超时。`:80` 校验挂载路径，`:87` 解析逗号分隔 allowlist。 |
| `src/strata/models.py` | `:589`、`:609` 为内部回执增加 `cache_status`，错误回执只允许 `BYPASSED`、空依赖与空 stamp。公开工具响应沿用现有模型。 |
| `src/strata/cache.py` | `:63` 校验命名空间及五个 SHA-256 摘要，`:76`、`:113` 绑定域和密级、主体和 ACL、epoch/代次/切面、真实 runtime fingerprint/reranker/profile、实际路由重写/一跳开关/模式/展示策略。`:147` 起分型封装，`:208` 在解析前验证 fence 摘要和完整键及原始载荷的 HMAC，`:315` 的 Lua CAS 只接受整数 0/1。`:279` 明确排除 Redis 认证和授权异常，`:362` 将同类异常及 Redis 命令错误带出 vendor freshness 的宽异常映射。`:468` 先校验独立可信 fence，恢复后重新读取 Redis 并要求三方一致，漂移当次旁路，显式强制轮换成功才更新独立可信值。`:495` 合并同键同 fence 的未命中，结算共享回执和 CAS 写入结果。 |
| `src/strata/adapters/atlasrag_adapter.py` | `:614` 暴露只读 `evidence_profile`。读侧最终门复用 `:982`、`:1137` 的安全状态、语料代次及依赖复核和共享锁。 |
| `src/strata/pipeline/probe.py` | `:63` 保留原路径映射与元数据过滤，抽为接收已验权上下文的回执计算，供直调和 HTTP 共用。 |
| `src/strata/pipeline/service.py` | `:237`、`:301` 分别准备 probe/query 交付，query 的实际路由先于缓存查找。`:96` 核验命中回执的切面、依赖与现行适用性。`:423` 在局部 PG 写门内检查 fence 并 CAS，退出写门后才标记 Redis 旁路。命中和 follower 按各自调用填写指标，未执行 verifier 时记 0 tokens。`:72` 的 `finalize_delivery` 依次持锁复核 PG、限时确认非空 fence、检查 JWT 过期。 |
| `src/strata/mcp_server.py` | `:90` 在 SDK 参数转换前验证原始 `arguments`，非法参数返回 `-32602`。`:142` 单次透传 lifespan，先校验 Bearer 再进入 SDK，健康检测与响应头在外层处理。`:110` 有界缓冲，`:199` 至 `:242` 在当前 ASGI 任务的独占发布栈中完成复核并持锁送达末个响应体，失败替换为安全响应。`:266` 限制发送时长并释放锁，已开始发送时结束该响应。`:324` 一次性组装 Redis freshness owner，`:349` 注册两个结构化只读工具并配置 stateless JSON Streamable HTTP，`:429` 提供模块入口。 |
| `deploy/Dockerfile.dockerignore` | `:1` 以内置允许列表限制根构建上下文，并显式排除原文、生成语料、密钥、HF 凭据、评测及测试材料。 |
| `deploy/Dockerfile` | `:1` 以 Python 3.11 slim 构建，`:16` 精确复制运行所需文件，`:28` 使用非 root 用户运行。 |
| `deploy/docker-compose.yml` | `:131` 服务态只挂只读清单、probe map 与冻结模型文件，接入两个 internal 网络。`:143` ingress 仅回环端口转发，`:158` 的 ingest profile 单独挂冻结快照目录并完成迁移、入库与初始 ACL。`:211` 的 eval-sandbox 仅接 MCP 内网并关闭 Web Search。`:239` 定义隔离拓扑。 |
| `deploy/docker-compose.gpu.yml` | `:7`、`:12` 将单块 NVIDIA GPU 分配给服务与一次性入库任务。 |
| `AGENTS.md` | `:7` 四行路径编排，`:12` 只在显式历史问题使用 `mode="history"`，`:14` 起覆盖五种状态。 |
| `tests/test_cache_and_mcp.py` | `:221` 起覆盖键隔离、先验签、损坏及跨键换包、依赖封装、后路由缓存。`:470` 起覆盖恢复间旧 fence 回滚、PG 标记、CAS、JWT 和 Redis 错误分类、单连接并发、各调用指标及取消。`:790` 起通过真实 SDK 实测参数预检、双工具序列化、HTTP 鉴权、限流体积、交付拒绝、发头后中断及锁清理。 |
| `tests/test_e2e_revocation.py` | `:67` 起隔离 Redis DB，复用 P1.2 的独立 PG schema 与 Milvus collection，以及 libpq `%20` DSN 编码。`:280` 起 6 项 T6，覆盖真 HTTP 缓存和撤权、篡改、即时轮换、两个持锁顺序及断连、两种 PG 失效路径。`:532` 起 5 项真实 Streamable HTTP T1–T5。 |
| `tests/test_probe_and_acl.py` | `:1049` 将原有正常空召回场景的发布断言更新为局部 `AsyncExitStack`。保留空回执及依赖检查。 |

### 终审规则核对

- P1-01 的两处比对位于 `src/strata/cache.py:468`。先对照独立 `_trusted_fence`，再调用 `recover_if_due()`。恢复后的 barrier 状态必须可信，active fence、Redis 再读和独立值必须全等才交给本次请求。G1 在第一次读到 F1 后、vendor ensure 执行时注入 F0，断言旁路且独立值仍为 F1，随后只能经新的 enforce 重建。见 `tests/test_cache_and_mcp.py:470`。
- P1-02 的 Redis 连接及超时分支只在持 PG 写门时标记局部状态，归还 PG 连接才等待 freshness owner。G1 让 owner 持互斥锁等唯一的 PG 连接，确保 CAS 故障后 leader 与 follower 都能完成，后者仍需独立检查 JWT。见 `src/strata/pipeline/service.py:436`、`tests/test_cache_and_mcp.py:595`。
- 最终提交环节的 PG/Redis/时钟顺序由直调和 HTTP 共用。HTTP 工具体只向请求专属容器交回回执与 grant。撤权先完成时丢弃已缓冲业务正文，发送先持锁时锁持续到最后一次 `send`。见 `src/strata/pipeline/service.py:72`、`src/strata/mcp_server.py:79`、`:210` 及 `tests/test_e2e_revocation.py:377`、`:412`。
- 使用的底座接口包括 `canonical_sha256(payload: object) -> str`（`vendor/AtlasRAG/src/atlasrag/_canonical.py:38`）、`pipeline_fingerprint(config: RuntimeConfig) -> str`（`vendor/AtlasRAG/src/atlasrag/config/fingerprint.py:7`）、fence 常量及校验（`vendor/AtlasRAG/src/atlasrag/providers/cache/keys.py:8`、`:11`、`:34`）、`RedisCacheProvider(client, *, scan_batch_size=100)`（`vendor/AtlasRAG/src/atlasrag/providers/cache/redis.py:166`）与 `CacheFreshnessBarrier.enforce()`、`recover_if_due()`（`vendor/AtlasRAG/src/atlasrag/runtime/cache_freshness.py:55`、`:119`）。SDK 原始参数中间件及 Streamable HTTP 生命周期以本地 `.venv/lib/python3.11/site-packages/mcp/server/context.py:146`、`mcpserver/server.py:1288`、`streamable_http_manager.py:131` 为准。

## 本地实测

| 命令 | 结果 |
|---|---|
| `/home/melon/projects/Strata/.venv/bin/python -m pytest` | `collected 177 items / 36 deselected / 141 selected`，`141 passed, 36 deselected in 5.04s`。包含 40 项 P1.3 离线用例和 101 项既有用例，0 失败、0 错误、0 告警。 |
| `/home/melon/projects/Strata/.venv/bin/python -m ruff check src tests` | `All checks passed!` |
| `/home/melon/projects/Strata/.venv/bin/python -m mypy src` | `Success: no issues found in 18 source files` |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest --collect-only -m integration tests/test_e2e_revocation.py` | `11 tests collected in 1.92s` |
| `HF_HUB_OFFLINE=1 /home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_e2e_revocation.py -vv -rs` | `11 skipped in 2.64s`。PG `127.0.0.1:15432` 与 Milvus `127.0.0.1:29530` 的 socket 探测均遇 `PermissionError`。 |
| `git diff --cached --check`，`git -C vendor/AtlasRAG status --porcelain --untracked-files=all` | 均无输出。 |
| Docker Compose v5.2.0 配置校验 | base 和 GPU 叠加的 `config -q` 均退出 0。渲染后校验网络、唯一回环映射、卷只读属性、构建上下文和两个 bootstrap Python 片段的语法。逐一删除四个必填凭据时配置均按预期拒绝。 |
| `docker info --format '{{json .Runtimes}}'` | Docker daemon socket 返回 `permission denied`。当前环境也未找到 `nvidia-ctk`。 |

## 需要 Orchestrator 协助

### G2 宿主机启动与网络隔离实证

在有权访问 Docker daemon 的宿主机，准备冻结语料及 Qwen/BGE 的本地 HF 缓存。下面的 CPU 组合用于网络门禁。若与其他服务争用 8080，设置 `STRATA_MCP_PORT` 后按同一映射检查。

```bash
cd /home/melon/projects/Strata
: "${STRATA_JWT_SECRET:?export STRATA_JWT_SECRET}"
: "${POSTGRES_PASSWORD:?export POSTGRES_PASSWORD}"
: "${MINIO_ROOT_USER:?export MINIO_ROOT_USER}"
: "${MINIO_ROOT_PASSWORD:?export MINIO_ROOT_PASSWORD}"
export STRATA_EMBEDDING_DEVICE=cpu STRATA_RERANKER_DEVICE=cpu
strata_compose=(docker compose -f deploy/docker-compose.yml)
"${strata_compose[@]}" --profile ingest --profile eval-sandbox config -q
"${strata_compose[@]}" -f deploy/docker-compose.gpu.yml --profile ingest --profile eval-sandbox config -q
"${strata_compose[@]}" --profile ingest build strata-ingest
"${strata_compose[@]}" --profile ingest run --rm strata-ingest
"${strata_compose[@]}" --profile eval-sandbox up -d --wait strata-ingress agent-sandbox
curl --fail --silent --show-error "http://127.0.0.1:${STRATA_MCP_PORT:-8080}/healthz"

strata_pg_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$("${strata_compose[@]}" ps -q postgres)")
strata_redis_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$("${strata_compose[@]}" ps -q redis)")
strata_milvus_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$("${strata_compose[@]}" ps -q milvus)")
"${strata_compose[@]}" --profile eval-sandbox exec -T agent-sandbox python - "$strata_pg_ip" "$strata_redis_ip" "$strata_milvus_ip" <<'PY'
import socket
import sys
import urllib.request

with urllib.request.urlopen("http://strata-mcp:8080/healthz", timeout=5) as response:
    assert response.status == 200
for host, port in zip([*sys.argv[1:], "1.1.1.1"], [5432, 6379, 19530, 443], strict=True):
    assert host
    try:
        with socket.create_connection((host, port), timeout=2):
            raise AssertionError(f"unexpected reachability to {host}:{port}")
    except OSError:
        pass
print("agent-sandbox isolation verified")
PY
"${strata_compose[@]}" exec -T strata-mcp python - <<'PY'
import socket
try:
    with socket.create_connection(("1.1.1.1", 443), timeout=2):
        raise AssertionError("strata-mcp has public egress")
except OSError:
    print("strata-mcp public egress blocked")
PY
docker network inspect strata-m1_strata-backend strata-m1_strata-mcp-net --format '{{.Name}} internal={{.Internal}}'
"${strata_compose[@]}" port strata-ingress 8080
```

### G3 宿主机 PG/Milvus/Redis/CUDA 集成

用 P1.2 真机栈的回环端口，保证 Redis DB 15 为空并专用于这次测试，PG 账号可建/删 schema，Milvus 可建/删 collection。测试 fixture 启动实际 uvicorn，Redis teardown 删除本轮证据键和 fence。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_REDIS_URL='redis://127.0.0.1:16379/15' \
STRATA_TEST_EMBEDDING_DEVICE=cuda STRATA_TEST_RERANKER_DEVICE=cuda \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_e2e_revocation.py -vv -rs
```

### G3 宿主进程的甲乙隔离 Codex 调用

使用同一真实栈的持久化验收库。准备已经初始化甲乙 ACL 的冻结语料。若该库尚未初始化，先执行以下迁移和入库，首次向 3329 授权甲乙，向 3939 和 9901 授权甲。宿主 MCP 绑定 18080，便于和 Compose ingress 并行核验。

```bash
cd /home/melon/projects/Strata
strata_python=/home/melon/projects/Strata/.venv/bin/python
export HF_HUB_OFFLINE=1 STRATA_MCP_PORT=18080
export STRATA_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata'
export STRATA_MILVUS_URI='http://127.0.0.1:29530' STRATA_REDIS_URL='redis://127.0.0.1:16379/0'
export STRATA_EMBEDDING_DEVICE=cuda STRATA_RERANKER_DEVICE=cuda
: "${STRATA_JWT_SECRET:?export the host JWT signing secret}"
(
  cd vendor/AtlasRAG
  ATLASRAG_POSTGRES_DSN="$STRATA_POSTGRES_DSN" "$strata_python" -m alembic upgrade head
)
"$strata_python" - <<'PY'
import asyncio
from pathlib import Path
from strata.config import load_strata_config
from strata.ingestion.ingest_snapshot import ingest_snapshot, load_snapshot
from strata.mcp_server import open_runtime_adapter

async def main():
    cfg = load_strata_config()
    snapshot = load_snapshot(cfg.snapshot_manifest, workspace=Path.cwd())
    async with open_runtime_adapter(cfg, retrieval=False) as adapter:
        await ingest_snapshot(adapter, *snapshot)
        await adapter.set_kep_acl("KEP-3329", ["alice", "bob"])
        for kep in ("KEP-3939", "KEP-9901"):
            await adapter.set_kep_acl(kep, ["alice"])

asyncio.run(main())
PY
"$strata_python" -m strata.mcp_server &
strata_mcp_pid=$!
```

在健康检查通过后，为签发凭据的宿主 shell 关闭 xtrace，并在干净临时目录运行两套 Codex。需要为 Codex 提供宿主机已授权的模型访问。下列命令只把用户自己的短期 Bearer 传给对应客户端。

```bash
set +x
umask 077
strata_eval=$(mktemp -d /tmp/strata-codex.XXXXXX)
mkdir -p "$strata_eval/work" "$strata_eval/alice" "$strata_eval/bob"
strata_issue_tokens() {
  mapfile -t strata_tokens < <("$strata_python" - <<'PY'
import os
import time
import jwt
from strata.models import KEP_DOMAIN

now = int(time.time())
for principal in ("alice", "bob"):
    claims = {
        "iss": "strata-local", "aud": "strata-mcp", "sub": principal,
        "iat": now, "exp": now + 600, "nbf": now,
        "atlasrag_domains": [KEP_DOMAIN], "security_clearance": "PUBLIC_INTERNAL",
    }
    print(jwt.encode(claims, os.environ["STRATA_JWT_SECRET"], algorithm="HS256"))
PY
)
}
strata_issue_tokens
strata_prompt='Use Strata probe_design_constraints for pkg/controller/job/pod_failure_policy.go. Then call query_design_context in auto mode: Does JobSpec podFailurePolicy onExitCodes NotIn include containers completed with success (exit code 0) in the requirement check? Use symbols PodFailurePolicyOnExitCodesRequirement, NotIn, onExitCodes. Report the visible KEP IDs and the JobSpec API blob_sha and line range exactly as returned.'
for idx in 0 1; do
  strata_user=alice
  if [ "$idx" -eq 1 ]; then strata_user=bob; fi
  strata_profile="$strata_eval/$strata_user"
  cat > "$strata_profile/config.toml" <<'TOML'
web_search = "disabled"
[mcp_servers.strata]
url = "http://127.0.0.1:18080/mcp"
bearer_token_env_var = "STRATA_MCP_TOKEN"
default_tools_approval_mode = "writes"
TOML
  strata_agent_env=(env -i "PATH=$PATH" "HOME=$HOME" "CODEX_HOME=$strata_profile"
    "STRATA_MCP_TOKEN=${strata_tokens[idx]}" "OPENAI_API_KEY=${OPENAI_API_KEY:-}")
  if [ -n "${OPENAI_BASE_URL:-}" ]; then
    strata_agent_env+=("OPENAI_BASE_URL=$OPENAI_BASE_URL")
  fi
  "${strata_agent_env[@]}" codex mcp list
  "${strata_agent_env[@]}" codex mcp get strata
  "${strata_agent_env[@]}" codex exec --json --sandbox read-only --skip-git-repo-check \
    -C "$strata_eval/work" "$strata_prompt" \
    > "$strata_eval/$strata_user.jsonl"
done
```

按工具响应核对甲 probe 的 3329 与 3939、乙 probe 仅 3329，甲乙 query 的 3329 `Design Details > JobSpec API` 均为 `03043b6dc8b2baa2d1a0464c769c73c013fbb82e`、`line_start=1354`、`line_end=1535`，并检查乙的工具结果中无 3939 引用。归档前清除 Bearer、服务凭据与超出验收所需的原文。完成后用 `kill "$strata_mcp_pid"` 停掉本轮宿主服务。

### G3 容器 GPU T6 与隔离 Codex

宿主机确认 `nvidia-ctk --version` 与 Docker 的 NVIDIA 运行时可用。将下列启动命令用于单独的干净验收项目，以免重置 G2 数据。沿用 G2 的必填凭据。Agent 真调用需要已预置 Codex 的 `STRATA_AGENT_IMAGE` 和获准的隔离模型网关。验收网络以 G2 的真实阻断测试为准。

```bash
cd /home/melon/projects/Strata
nvidia-ctk --version
docker info --format '{{json .Runtimes}}'
export STRATA_EMBEDDING_DEVICE=cuda STRATA_RERANKER_DEVICE=cuda STRATA_MCP_PORT=18081
strata_gpu=(docker compose -p strata-m1-gpu -f deploy/docker-compose.yml -f deploy/docker-compose.gpu.yml)
"${strata_gpu[@]}" --profile ingest build strata-ingest
"${strata_gpu[@]}" --profile ingest run --rm strata-ingest
"${strata_gpu[@]}" --profile eval-sandbox up -d --wait strata-ingress agent-sandbox
curl --fail --silent --show-error http://127.0.0.1:18081/healthz
```

使用上节同一签发命令生成容器栈的初始甲乙令牌。分别启动两个一次性 agent 进程，令牌过期时重新签发。命令直接复用上节的 `strata_prompt`、`strata_eval` 和 `strata_tokens`。若模型网关需要环境凭据，向一次性客户端注入其授权变量。

```bash
strata_issue_tokens
for idx in 0 1; do
  strata_user=alice
  if [ "$idx" -eq 1 ]; then strata_user=bob; fi
  STRATA_MCP_TOKEN="${strata_tokens[idx]}" "${strata_gpu[@]}" --profile eval-sandbox \
    run --rm --no-deps -T -e STRATA_MCP_TOKEN --entrypoint /bin/sh agent-sandbox -ec '
      export CODEX_HOME=/tmp/strata-codex
      mkdir -p "$CODEX_HOME" /tmp/strata-work
      printf "%s\n" "web_search = \"disabled\"" "[mcp_servers.strata]" \
        "url = \"http://strata-mcp:8080/mcp\"" "bearer_token_env_var = \"STRATA_MCP_TOKEN\"" \
        "default_tools_approval_mode = \"writes\"" > "$CODEX_HOME/config.toml"
      codex mcp list >&2
      codex mcp get strata >&2
      codex exec --json --sandbox read-only --skip-git-repo-check -C /tmp/strata-work "$1"
    ' strata-agent "$strata_prompt" > "$strata_eval/gpu-$strata_user.jsonl"
done
```

容器 HTTP T6 可从 ingress 做黑盒核验。以下命令用独立验收项目撤销甲对 3939 的授权，先后检查初始、旧令牌与续签情形。宿主 G3 的 11 项用例继续承担真实锁顺序、CAS、命中零模型调用与两类 PG 失效的精确断言。

```bash
strata_python=/home/melon/projects/Strata/.venv/bin/python
strata_t6_read() {
  STRATA_MCP_TOKEN="$1" STRATA_T6_EXPECTED="$2" "$strata_python" - <<'PY'
import json
import os
import httpx

expected = os.environ["STRATA_T6_EXPECTED"]
paths = ["pkg/controller/job/pod_failure_policy.go"]
with httpx.Client(base_url="http://127.0.0.1:18081", timeout=30, trust_env=False) as client:
    for tool, args, field in (
        ("probe_design_constraints", {"file_paths": paths}, "constraints"),
        ("query_design_context", {
            "decision_question": "Does JobSpec podFailurePolicy onExitCodes NotIn include containers completed with success (exit code 0) in the requirement check?",
            "symbols": ["PodFailurePolicyOnExitCodesRequirement", "NotIn", "onExitCodes"],
            "file_paths": paths, "mode": "auto",
        }, "evidences"),
    ):
        response = client.post(
            "/mcp",
            headers={"accept": "application/json, text/event-stream",
                     "authorization": "Bearer " + os.environ["STRATA_MCP_TOKEN"]},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": tool, "arguments": args}},
        )
        response.raise_for_status()
        result = response.json()["result"]
        body = result["structuredContent"]
        assert json.loads(result["content"][0]["text"]) == body
        assert "cache_status" not in body
        if expected == "revoked":
            assert body["status"] == "AUTH_OR_SERVICE_ERROR" and body[field] == []
        else:
            assert body["status"] == "OK"
            if field == "constraints":
                assert {item["kep_id"] for item in body[field]} == set(expected.split(","))
            else:
                item, = [item for item in body[field]
                         if item["doc_id"] == "KEP-3329"
                         and item["section_path"] == "Design Details > JobSpec API"]
                assert item["blob_sha"] == "03043b6dc8b2baa2d1a0464c769c73c013fbb82e"
                assert (item["line_start"], item["line_end"]) == (1354, 1535)
        if "3939" not in expected:
            assert "3939" not in response.text
        print(tool, expected, body["status"])
PY
}
strata_t6_read "${strata_tokens[0]}" 'KEP-3329,KEP-3939'
strata_t6_read "${strata_tokens[0]}" 'KEP-3329,KEP-3939'
"${strata_gpu[@]}" exec -T redis redis-cli --scan --pattern 'strata:mcp:evidence:*'
"${strata_gpu[@]}" --profile ingest run --rm --no-deps -T \
  -e STRATA_EMBEDDING_DEVICE=cpu strata-ingest -c '
import asyncio
from strata.config import load_strata_config
from strata.mcp_server import open_runtime_adapter
async def revoke():
    async with open_runtime_adapter(load_strata_config(), retrieval=False) as adapter:
        await adapter.set_kep_acl("KEP-3939", [])
asyncio.run(revoke())
'
strata_t6_read "${strata_tokens[0]}" revoked
strata_t6_read "${strata_tokens[1]}" revoked
sleep 2
strata_issue_tokens
strata_t6_read "${strata_tokens[0]}" 'KEP-3329'
strata_t6_read "${strata_tokens[1]}" 'KEP-3329'
```

容器 Codex 验证与宿主命令采用同一冻结断言，并分别存档甲乙响应。**Docker 容器化 GPU T6 待验，M1 容器化验收未闭合。** G2 的运行态网络实证、G3 宿主真机 T1–T6、两组 Codex 真调用均等待有相应权限与环境的宿主执行。

## 实现决定

- 每个 MCP 进程自持证据 HMAC 密钥，采用单进程服务配置。启动或恢复经独立 freshness owner 建立新 fence。企业缓存保留原有接口，Strata 的缓存载荷仅走独立类型。
- 通过共享的 `open_runtime_adapter` 装配本地服务与一次性入库，入库跳过 BGE 装载。Compose 以冷启动方式为初始 ACL 版本赋权，常规撤权后的 ACL 版本不会被重复启动脚本重置。冻结目录可由 `STRATA_FROZEN_RAW_DIR` 指向宿主的限定子集目录。
- 用现有检索 fixture 复用 schema、Milvus、CUDA 与源文本断言。在 T6 甲乙主流程中固定首个候选以稳定覆盖引用过滤和一跳分支，一跳仍使用真实模型及 Milvus。T3 单独以未替换的实际检索排序验证一跳归因。
