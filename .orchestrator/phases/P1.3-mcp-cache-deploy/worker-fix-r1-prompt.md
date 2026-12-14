# [TASK_ID: P1.3-worker-fix-r1] 修复 Strata P1.3 审查 R1 接受的 3 项代码/配置问题（H-01, M-01, M-02）

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。请基于分诊结论，精准修复 `review-r1.md` 中接受的 3 项代码/配置问题（`M-03` 宿主机 Milvus 网络隔离与模型可读实测由 Orchestrator 随后在宿主机执行；`L-01` 非阻塞不改），**严禁修改 `vendor/AtlasRAG` 与 BGE CUDA 契约**。

## 必读文档
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/triage-r1.md`（权威分诊清单）
2. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/review-r1.md`（详细根因与行号）

## 需要落实的 3 项修复

### 1. H-01（`deploy/docker-compose.yml` + 静态测试）
- 宿主机默认 HF 缓存中，Qwen3-Embedding-0.6B（2 个）与 BAAI/bge-reranker-v2-m3（3 个）的大文件经第二层相对符号链接指向 `${STRATA_HF_HUB_CACHE:-${HOME}/.cache/huggingface/hub}/blobs/<前两位>/<sha256>`：
  - Qwen3（`strata-ingest` 与 `strata-mcp` 均需）：
    - `blobs/f2/f26bc1cc8f0165387549ed9f0c32730b050c188d06acd72375c2bb7c2ab1381d`（`model.safetensors`）
    - `blobs/7f/7f7828f2f177a8fecc364286be9c2c09ea5c1890f3c6f6b4c0ef6aa5f57d44c5`（`tokenizer.json`）
  - BGE（仅 `strata-mcp` 需）：
    - `blobs/a6/a6f245d5141ef77b3b89d7b7b9abc5ffcc095aad2908a46268b077c87d7319b6`（`tokenizer.json`）
    - `blobs/8b/8b03b9e079abc849bdd27d0942fa6a77f9e7836db188512be97e4b3d52f415a8`（`sentencepiece.bpe.model`）
    - `blobs/9e/9ed473ea2f42f1bab57bc585c3a90e9eb52ad04c8c15607e59006635dd305847`（`model.safetensors`）
- 在 `deploy/docker-compose.yml` 中按上述精确路径只读补挂至 `/models/hub/blobs/<前两位>/<sha256>:ro`（`strata-ingest` 只补挂 Qwen 2 项，`strata-mcp` 补挂全部 5 项），**绝不挂载整个 `~/.cache/huggingface` 或 `~/.cache/huggingface/hub` 目录**！
- 在 `tests/test_cache_and_mcp.py` 补配置核验（检验 `deploy/docker-compose.yml` 对 `strata-mcp` 与 `strata-ingest` 挂载集合覆盖这两组共享 blob 路径且不挂 `raw/` 到服务态、不挂整目录 HF 缓存）。

### 2. M-01（`src/strata/cache.py` + 离线时序回归）
- 将 `src/strata/cache.py:402` 的 `await asyncio.wait_for(store.get_write_fence(), timeout=timeout_sec)` 替换为同一任务内的：
  ```python
  async with asyncio.timeout(timeout_sec):
      fence = await store.get_write_fence()
  ```
  保持 `_normalize_redis_io()` 异常分类及真实超时旁路/拒发语义不变。
- 在 `tests/test_cache_and_mcp.py` 补可控时序回归测试（精准复现 `review-r1.md` M-01 的竞争时序：在 `get_write_fence()` 返回前唤醒等待者并取消正在等待的请求任务）：
  1. 覆盖真实 SDK + ASGI 最终交付门（HIT 路径）：断言外部取消传播、零发头、发布栈退出无残留；
  2. 覆盖写门（MISS 路径）：断言外部取消传播、不继续执行 `put_*` CAS、写栈退出且 `StrataSingleFlight` 槽清空；
  3. 保留原有真实超时测试不回归。

### 3. M-02（`deploy/Dockerfile.dockerignore` + 正反匹配测试）
- 清理 `deploy/Dockerfile.dockerignore` 中宽泛的 `!data/`、`!data/snapshots/`、`!vendor/`、`!vendor/AtlasRAG/` 目录放行规则，仅精确放行构建所需的文件与源码/迁移目录（确保 `vendor/AtlasRAG/docs/stages/stage-09-diagnostic-50/evaluation_panel_20_gold.json`、`vendor/AtlasRAG/docs/stages/stage-09-deepeval-run/production_captures.jsonl`、`vendor/AtlasRAG/benchmarks/evaluation/capture.py` 与 `data/snapshots/raw/**` 均被排除，同时 `README.md`、`pyproject.toml`、`src/**`、`data/probe_map.yaml`、`data/snapshots/manifest.json`、`vendor/AtlasRAG/{README.md,pyproject.toml,alembic.ini,migrations/**,src/**}` 全部放行）。
- 在 `tests/test_cache_and_mcp.py` 补正反例校验测试（使用与 Docker `.dockerignore` 一致的匹配逻辑，或在环境已装 `docker` SDK 时用 `docker.utils.build.exclude_paths` / `PatternMatcher` 直接验证！）。

## 验证与提交
1. 在沙箱运行全部离线门禁并确保 0 失败 0 告警：
   - `/home/melon/projects/Strata/.venv/bin/python -m pytest`
   - `/home/melon/projects/Strata/.venv/bin/python -m ruff check src tests`
   - `/home/melon/projects/Strata/.venv/bin/python -m mypy src`
   - 用占位凭据运行 `docker compose -f deploy/docker-compose.yml --profile ingest --profile eval-sandbox config -q` 与叠加 `deploy/docker-compose.gpu.yml` 校验。
   - 确认 `git -C vendor/AtlasRAG status --porcelain --untracked-files=all` 为空。
2. 在 Strata 主仓 `main` 分支提交干净的 git commit（不要提交 `.orchestrator/` 下文件）。
3. 将修复报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/worker-fix-r1.md`，列出 commit SHA、逐项改动文件:行号与离线验证输出（并在报告中纠正 G2 网络复现说明，不再写无效的 `STRATA_RERANKER_DEVICE=cpu` 启动真实 BGE）。
4. 完成后仅简要汇报报告路径、commit SHA 与测试统计。
