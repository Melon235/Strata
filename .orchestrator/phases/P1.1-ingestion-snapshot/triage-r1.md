# Strata P1.1 · 审查意见甄别记录（Triage R1）

审查输入：`.orchestrator/phases/P1.1-ingestion-snapshot/review-r1.md`（1 高风险 + 6 中风险 + 2 低风险）。

## 逐项判定

| 编号 | 原分级 | 判定 | 反过度设计 / 范围边界说明 |
|---|---|---|---|
| **H-01** | 高风险 | **采纳（必须修）** | 真实并发一致性漏洞：同一逻辑 KEP 的两个物理版本 `D0`/`D1` 拿不同锁，败方可先写 vendor `current` 再被 Strata 拒发，导致全库 `verify()` 持续 `UNSAFE_TO_SERVE`。**最简修法**：将写锁粒度从物理 `D` 提升为**逻辑 `doc_id`**（`strata_kep_write:{doc_id}`），让同 KEP 的导入、收紧与修复天然串行（也不存在跨 `D` 死锁），在进入构建前即拦下重叠冲突；在 G3 补 2 个不同 `D` + 屏障并发回归测试。 |
| **M-01** | 中风险 | **忽略（判定为过度设计）** | M1/M3 入库均为**本机单进程离线批量脚本**（`127.0.0.1` Postgres/Milvus，无空闲会话超时与跨机网络分区），现有实现已在 `_publish` 前通过 `await lease.execute("SELECT 1")` 检测持锁连接活性。针对“仅持锁 TCP 单独断连而业务池和 Milvus 仍持续并发分批写”的分布式脑裂隔离与待核验状态机属于显著过度设计，忽略。 |
| **M-02** | 中风险 | **采纳（必须修）** | 真实核验漏报：`AtlasRagAdapter.verify()` 只委托 vendor 枚举现有 `current`，若整份已发布 KEP 文档与向量被误删会误报 `SAFE_TO_SERVE`。仅需在 `verify()` 中用十几行比对 `strata_observations(published=TRUE)` 的去重 `(D,R)` 与 vendor `documents.current_revision_id`，缺失或不符即报告 `UNSAFE_TO_SERVE`，并补回归测试。 |
| **M-03** | 中风险 | **采纳（必须修）** | 真实溯源完整性缺口：程序化入口 `ingest_snapshot` 未复核传入 `ParsedKepDocument` 的双文件 `git_blob_sha` 与解析结果是否与 `manifest` 一致。让 `ParsedKepDocument` 携带 `kep_yaml_bytes` 并在共享入口物化/写库前强制校验双 blob 及解析一致性（约 10 行），补离线负例。 |
| **M-04** | 中风险 | **采纳（必须修）** | 明确的分支缩进 Bug（`atlasrag_adapter.py:467–479`）：非空主体守卫误嵌套在 `current_revision_id not in (None, r)` 分支内，漏掉 `current_revision_id is None` 的未发布物理行。外提 3 行即可闭合，补恢复拒绝用例。 |
| **M-05** | 中风险 | **采纳（必须修）** | 真实行号偏移 Bug：`str.splitlines()` 会将 `U+2028` 等 Unicode 字符切成新行并改写为 LF，与 Git 物理行号及 AtlasRAG 规范化不一致。改用仅认 `\r\n`/`\r`/`\n` 的 3 行切行函数并补 `CRLF` + `U+2028` 离线单测。 |
| **M-06** | 中风险 | **采纳（必须修）** | 真实测试盲区：G3.7 仅断言候选为空，无法区分 Milvus 正常零命中（`EMPTY`）与查询报错降级（`UNAVAILABLE`），且角色正例未核对返回 child 的实际 `section_role`。在 G3.7 显式断言双分支状态码（正例 `OK`、正常负例 `EMPTY`）并用 `strata_chunk_provenance` 逐 child 核对 `section_role` 与目标 child。 |
| **L-01 / L-02** | 低风险 | **备忘不阻塞** | 记录留存，不作为本轮阻断项。 |

## 汇总
- **采纳修复**：6 项（`H-01`, `M-02`, `M-03`, `M-04`, `M-05`, `M-06`），全部在 Strata 主仓内闭合，无需改动 `vendor/AtlasRAG`。
- **忽略**：1 项中风险（`M-01`，过度设计）；2 项低风险备忘（`L-01`, `L-02`）。
