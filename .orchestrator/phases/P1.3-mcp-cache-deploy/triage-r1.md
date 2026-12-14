# Strata P1.3 审查分诊记录 · 第 1 轮（Triage R1）

- **审查输入**：`.orchestrator/phases/P1.3-mcp-cache-deploy/review-r1.md`（对象：`ded75b4..530e8ec`）
- **原报告统计**：高风险 1 项（`H-01`）、中风险 3 项（`M-01`, `M-02`, `M-03`）、低风险 1 项（`L-01`）
- **分诊结论**：**接受全部 4 项高/中风险修正**（`H-01`, `M-01`, `M-02` 由 Worker 改代码与配置；`M-03` 由 Orchestrator 在宿主机补跑含真实就绪 Milvus 的 G2 网络隔离与模型文件可读实测并归档）；**`L-01` 为低风险非阻塞项**，记入后续注意不扩大本轮修复面。

---

## 逐项裁决

### 1. H-01（高风险）→ **接受修正**
- **核实**：宿主机实测 `~/.cache/huggingface/hub/models--Qwen--Qwen3-Embedding-0.6B/blobs/`（2 项）与 `models--BAAI--bge-reranker-v2-m3/blobs/`（3 项）中全部 5 个大模型/分词器文件均为第二层相对符号链接，指向 `~/.cache/huggingface/hub/blobs/<前两位>/<sha256>`（均 `-r--r--r--` 权限）。容器内未挂载 `/models/hub/blobs/<前两位>/<sha256>` 会导致离线加载失败。
- **最小修复要求**：
  1. 在 `deploy/docker-compose.yml` 中按锁定 revision 的实际符号链接，只读补挂这 5 个精确共享 blob 文件到 `/models/hub/blobs/<前两位>/<sha256>:ro`（`strata-ingest` 只补挂 Qwen 的 2 个共享 blob：`f2/f26bc1cc...` 与 `7f/7f7828f2...`；`strata-mcp` 补挂全部 5 个，再加 BGE 的 `a6/a6f245d5...`、`8b/8b03b9e0...`、`9e/9ed473ea...`），**绝不挂载整个 `~/.cache/huggingface` 目录**。
  2. 在 `tests/test_cache_and_mcp.py` 补一项静态/路径一致性校验（核对 `deploy/docker-compose.yml` 渲染后挂载覆盖所需 2+3 共享目标且未挂 `raw/` 或整目录缓存），并由 Orchestrator 在宿主机用容器实际挂载视图以非 root 用户逐一 `open(..., "rb")` 实证全部 Qwen/BGE 文件可读（无需 GPU）。

### 2. M-01（中风险）→ **接受修正**
- **核实**：`src/strata/cache.py:402` 唯一一处使用了 `await asyncio.wait_for(store.get_write_fence(), timeout=timeout_sec)`；在 Python 3.11 中当外层取消与子任务返回竞争时 `wait_for` 会丢失取消并继续返回 fence，导致已取消 HTTP 请求仍可发头送出正文。
- **最小修复要求**：
  1. 将 `src/strata/cache.py:402` 改为在同一任务内直接使用 `async with asyncio.timeout(timeout_sec): fence = await store.get_write_fence()`，保持既有 `_normalize_redis_io()` 异常分类及真实超时语义不变。
  2. 在 `tests/test_cache_and_mcp.py` 新增可控时序回归测试：安排 `store.get_write_fence()` 返回前唤醒等待者并在外层恢复前取消请求，分别覆盖最终交付门（真实 SDK + ASGI 入口，断言取消传播、零发头、栈退出）与写门（断言取消传播、不继续 CAS、single-flight 槽清空）。

### 3. M-02（中风险）→ **接受修正**
- **核实**：`deploy/Dockerfile.dockerignore:6,8,10,11` 写了宽泛的 `!data/`、`!data/snapshots/`、`!vendor/`、`!vendor/AtlasRAG/`，导致 `vendor/AtlasRAG/docs/stages/.../evaluation_panel_20_gold.json`、`production_captures.jsonl` 与 `benchmarks/evaluation/capture.py` 未被构建上下文排除。
- **最小修复要求**：
  1. 去掉 `deploy/Dockerfile.dockerignore` 中宽泛的 `!data/`、`!data/snapshots/`、`!vendor/`、`!vendor/AtlasRAG/`，仅精确保留运行构建所需的具体文件与源码/迁移目录例外（`!README.md`、`!pyproject.toml`、`!src/**`、`!data/probe_map.yaml`、`!data/snapshots/manifest.json`、`!vendor/AtlasRAG/README.md`、`!vendor/AtlasRAG/pyproject.toml`、`!vendor/AtlasRAG/alembic.ini`、`!vendor/AtlasRAG/migrations/**`、`!vendor/AtlasRAG/src/**`）。
  2. 在 `tests/test_cache_and_mcp.py` 补正反例测试验证：上述 3 个评测/采集文件均被排除，且构建所需源码、迁移、清单与 `probe_map.yaml` 全部放行。

### 4. M-03（中风险）→ **接受修正（宿主机 G2 补跑归档）**
- **核实**：`g2-docker-isolation.log` 上轮未启动 `milvus`（及 `etcd`/`minio`），缺少对 Milvus `19530` 端口的正反隔离实证；且 `worker-report.md:58` 的 `STRATA_RERANKER_DEVICE=cpu` 与锁定版 `BgeRerankerProvider` 强要求 CUDA 冲突。
- **最小修复要求**：
  1. **不修改 BGE CUDA 契约**。
  2. Worker 修复 `H-01`/`M-01`/`M-02` 并提交后，Orchestrator 在宿主机补跑带**真实已就绪 `postgres` + `redis` + `etcd` + `minio` + `milvus`** 的 G2 实测（使用明确标注的轻量网络验证 override），同时在同一容器视图内实证 `strata-mcp` 与 `strata-ingest` 非 root 用户可逐一打开全部 Qwen3/BGE 权重与分词器文件（闭合 `H-01`），并完整归档实际 override 配置、命令与 `milvus:19530` 正反阻断日志到 `g2-docker-isolation-r2.log`；随后在宿主机全量复跑 11 项 `tests/test_e2e_revocation.py`（闭合 `M-01` 改动后的真机回归）。

### 5. L-01（低风险）→ **非阻塞记录**
- 超大字符串 `request_id`（>1KB）在人为收紧 `mcp_max_response_bytes=1024` 时的 500 错误包尺寸边界属低风险边缘配置（默认 `max_request_bytes=65536 << max_response_bytes=1048576` 不触发），记录为后续注意，不作为本阶段阻塞修复。
