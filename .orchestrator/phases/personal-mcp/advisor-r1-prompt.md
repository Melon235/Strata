# [TASK_ID: personal-advisor-r1] 评审 Strata Personal（`personal` 分支）简化无权限个人 MCP 设计方案 v1

你正在离线沙箱（`network_access=false`）担任 Strata 项目的架构顾问（Advisor）。我们已在 `main` 分支完成 M1 并切出了独立分支 `personal`，目标是设计并实现一个**去掉设计文档权限/ACL/JWT/Redis 撤权缓存的简化版个人开发 MCP 工具**（复用 `vendor/AtlasRAG` 零改动，支持通用个人项目 Markdown/ADR/RFC/KEP 设计文档目录，同时提供免鉴权本机 Streamable HTTP 与 `stdio` 双传输模式）。

**不要修改任何业务源码或提交 git**，仅在阅读代码与设计稿后将评审建议写入指定报告路径。

## 必读材料
1. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/design-v1.md`（本次设计方案 v1，含 §8 重点问题）
2. 必要时实证查阅本地源码以核实约束：
   - `vendor/AtlasRAG/src/atlasrag/application/document_build.py`、`services/indexing/build.py`、`services/sync/deletion.py`、`services/sync/current_repair.py`、`providers/index/milvus.py`（核实同一 `document_id` 覆盖更新、旧 revision 清理、以及 collection 名配置机制）
   - `vendor/AtlasRAG/src/atlasrag/providers/embedding/qwen.py`、`providers/reranker/bge.py`（核实模型加载时的 stdout/stderr/进度条行为）
   - `src/strata/adapters/atlasrag_adapter.py`、`src/strata/mcp_server.py`、`src/strata/ingestion/kep_parser.py`

## 评审要求
1. 重点回答 `design-v1.md` §8 提出的 5 个具体架构/实现问题，给出基于本地源码实证的明确结论，不猜测。
2. 按 **P0（必须修正，不修会直接出错或破坏契约）** / **P1（强烈建议优化，显著提升个人开发体验或消除边界隐患）** / **反过度设计裁减建议（指出设计稿中哪些部分还可以再砍简）** 分类输出。
3. 给出本轮结论（`通过，可定稿为 design-final.md` 或 `需修订后进入下一轮`）。

## 输出要求
- 将评审报告写入：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/advisor-r1.md`
- 完成后仅简要汇报报告路径、P0/P1 数量与结论。
