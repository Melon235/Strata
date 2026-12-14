# [TASK_ID: P1.2-worker] 实现 Strata P1.2：确定性检索管线与 T1–T5

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。请严格按照定稿设计文档完成 P1.2 的全部业务代码、配置与测试实现。

## 必读文档
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/design-final.md`（权威定稿规格，**逐条落实，包括 §5 终审备忘**）
2. `/home/melon/projects/Strata/docs/strata_design_v0_3.md`（§3.4, §4, §5, §7.1 T1–T5）
3. 现有代码与测试规范参考：
   - `/home/melon/projects/Strata/src/strata/models.py`
   - `/home/melon/projects/Strata/src/strata/adapters/atlasrag_adapter.py`
   - `/home/melon/projects/Strata/src/strata/ingestion/ingest_snapshot.py`
   - `/home/melon/projects/Strata/tests/test_ingest_integration.py`（参考 G3 的独立 PG schema + 独立 Milvus collection + 本地 socket 探测 skip 约定，注意使用 `urlencode(..., quote_via=quote)` 编码 `options=-c search_path=...`！）
   - `vendor/AtlasRAG/src/atlasrag/` 中被调用的真实模块（`mcp/{auth,config,revalidation}.py`, `domain/{mcp,requests,retrieval,evidence}.py`, `services/local_evidence/{scope,retrieval,fusion,reranking,parent_context,profile}.py`, `providers/{embedding/qwen,reranker/bge}.py`）

## 核心约束
1. **禁止修改 `vendor/AtlasRAG`**：P1.2 预期零改动 vendor，完成后确保 `git -C vendor/AtlasRAG status` 完全干净。
2. **绝不越界到 P1.3 / Stage 3**：不实现 FastMCP HTTP 服务、不实现 Redis 缓存或 T6、不编写远端 LLM 网络客户端；保持 `router` 与 `verifier` 为干净的可注入 Protocol 接口，M1 默认 `enable_llm_router=False`、`enable_llm_verifier=False`。
3. **关键硬约束逐条核对**：
   - 固定本地 Qwen3 tokenizer 计数：必须使用 `QWEN_MODEL_ID` + `QWEN_REVISION`、`local_files_only=True` 与显式 `allow_patterns=["tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt", "special_tokens_map.json", "added_tokens.json"]`，且只对 `parent.item.content` 计数（`add_special_tokens=False`），确保 `KEP-3329` `JobSpec API` 为 1762 tokens ≤ 1800。
   - 读侧所有安全门固定锁序：先 `domain_security_state FOR SHARE`（按 `domain_id` 排序），再 `strata_corpus_state id=1 FOR SHARE`；拿锁后才读时钟校验 `now < exp`、严格 `iat > min_token_iat`、`epochs`、`corpus_generation` 与依赖三元组。
   - `hold_verifier_gate` 作为 `@asynccontextmanager` 持锁覆盖外置 `llm_verifier.verify(...)` 限时派发，超时/取消安全释放锁。
   - 所有业务早退路径（`OK`/`INSUFFICIENT_EVIDENCE`/`EXPIRED_OR_DRAFT_ONLY`/`CONFLICT_DETECTED`）统一通过同一 `publication: AsyncExitStack | None` 调用 `revalidate_before_publication` 并返回携带 `ReadContextStamp` 的回执；`AUTH_OR_SERVICE_ERROR` 强制全空字段、`stamp=None`、`dependencies=()`。
   - Q1 方案 B：对含未授权关联 KEP 引用的子段（送 BGE 前）与完整父段（进预算/复核/交付前，含 `history`）整段排除，绝不改写原文；将使源文链接得以放行的**已授权目标观察**计入回执 `dependencies`，绝不写入未授权目标 ID。
   - Q2 取代语义：以原始 `superseded_by` 非空判定 `is_superseded`，使已取代原件退出探针、直接与一跳现行集；`EvidenceItem.is_current_at_target` 在 `history` 下准确反映适用状态且不泄露替代 ID。
   - 冲突严格绑定 2 个不同已选现行 `parent_id`（可同 KEP），摘录与模型摘录均受服务端有界长度上限约束，摘要 KEP 引用仅限该两段所属 `doc_id`，最终 `conflict_summary` 由服务端构造。
   - M1 固定 `jwt_clock_skew_sec: Literal[0] = 0`，严格拒绝未来 `iat`。

## 交付清单
1. `data/probe_map.yaml`（严格匹配 `v0.3` §3.4）
2. `src/strata/config.py`
3. `src/strata/auth.py`
4. `src/strata/models.py`（向后兼容 P1.1 扩展）
5. `src/strata/adapters/atlasrag_adapter.py`（向后兼容 P1.1 读侧扩展）
6. `src/strata/pipeline/probe.py`
7. `src/strata/pipeline/router.py`
8. `src/strata/pipeline/budget.py`
9. `src/strata/pipeline/verifier.py`
10. `src/strata/pipeline/service.py`
11. `tests/test_probe_and_acl.py` & `tests/test_router_and_verifier.py`（全离线 G1 单测，不依赖 DB/GPU/网络/HF 缓存）
12. `tests/test_retrieval_integration.py`（`@pytest.mark.integration`，完整覆盖 T1–T5、替代链、`STRATA_INCLUDE_ALTERNATIVES`、双连接发布门与 verifier 门撤权并发屏障及取消释放锁、以及 `min_token_iat` 撤权/续签；沙箱内如无本地 socket/CUDA 应优雅 skip，由 Orchestrator 在宿主机运行实测）

## 验证与提交流程
1. 在沙箱内使用 `/home/melon/projects/Strata/.venv/bin/python` 运行全部离线门禁并确保 0 失败 0 告警：
   - `.venv/bin/python -m pytest`（包含全部 P1.1 + P1.2 离线单测）
   - `.venv/bin/python -m ruff check src tests`
   - `.venv/bin/python -m mypy src`
   - 校验 `git -C vendor/AtlasRAG status -sb` clean。
   - 检查 `tests/test_retrieval_integration.py` 可被 pytest 正常收集且语法/lint 无误（`.venv/bin/python -m pytest --collect-only -m integration tests/test_retrieval_integration.py`）。
2. 在 Strata 主仓库 `main` 分支提交干净的 git commit（不要提交 `.orchestrator/` 下任何文件或 ignored 的原始语料文件）。
3. 将详细实现报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/worker-report.md`，包含：
   - 修改/新增文件清单与 commit SHA
   - 关键设计与安全边界落地点（带精确文件:行号）
   - 离线测试/ruff/mypy 真实命令输出与通过统计
   - 供 Orchestrator 在宿主机运行 G3 的确切命令与环境说明
4. 完成后仅简要汇报报告路径、commit SHA 与测试统计。
