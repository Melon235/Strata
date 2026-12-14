# [TASK_ID: P1.2-advisor-r1] 评审 Strata P1.2 设计稿（v1）：确定性检索管线与 T1–T5

你正在离线沙箱（`network_access=false`）担任 Strata 项目的架构顾问（Advisor）。请严格审阅设计稿并输出一份简洁、可落地的架构建议报告。**不要修改任何业务源码**，只需把报告写入指定路径。

## 必读文件
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/design-v1.md`（本次待评审设计稿）
2. `/home/melon/projects/Strata/docs/strata_design_v0_3.md`（权威需求规格，重点 §3.4, §4, §5, §7.1 T1–T5）
3. `/home/melon/projects/Strata/docs/atlasrag-recon.md`（P1.0 勘察，重点 §1, §4, §5, §7, §9, §10）
4. 按需抽查已落地代码以核验接口与边界：
   - `/home/melon/projects/Strata/src/strata/adapters/atlasrag_adapter.py`
   - `/home/melon/projects/Strata/src/strata/models.py`
   - `/home/melon/projects/Strata/vendor/AtlasRAG/src/atlasrag/services/local_evidence/{scope,retrieval,fusion,reranking,parent_context}.py`
   - `/home/melon/projects/Strata/vendor/AtlasRAG/src/atlasrag/mcp/{auth,config,revalidation,service}.py`

## 评审重点
1. 逐一回答 `design-v1.md` §5 的 5 个重点问题（Q1–Q5），给出明确倾向与取舍依据。
2. 检查安全与一致性边界：
   - JWT / `min_token_iat` / `domain_epoch` / `before_rerank` / `before_parent_expansion` / `before_publication` 是否存在遗漏或竞争窗口；
   - 精确 `symbols` 匹配、多查询融合、`rerank_score` 阈值与未评分尾部处置、`see_also` 1-hop 与 `superseded_by` 链防环/防侧信道；
   - 4A 硬闸门、原子父段预算（1762 vs 1800 Qwen3 tokens）、五类状态码矩阵；
   - P1.2 与 P1.3（FastMCP + `StrataEvidenceCacheStore` + T6）的衔接接口是否干净。
3. **严格控制复杂度（反过度设计）**：标出任何可进一步简化的地方，不引入 Stage 3 或 P1.3 才需要的重量级抽象。

## 输出要求
- 将评审报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/advisor-r1.md`
- 报告结构包含：
  1. 总体评价与结论（通过 / 修订后再审）
  2. Q1–Q5 明确建议
  3. 必须修正的设计缺口（如有）
  4. 建议简化的过度设计点（如有）
  5. 确认的接口与门禁清单
- 完成后仅在回复中简要汇报输出路径与核心结论。
