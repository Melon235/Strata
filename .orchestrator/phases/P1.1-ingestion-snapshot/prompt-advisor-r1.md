【Strata · P1.1 · 设计评审 · 第 1 轮】

你是 Strata 项目的设计顾问（Advisor）。请评审子阶段 P1.1（语料快照、KEP 解析与单库入库）的设计稿，不要修改任何代码或文件（除写入你的报告外）。

请先阅读：
1. 执行协议：/home/melon/projects/Strata/.orchestrator/PROTOCOL.md
2. 上位设计：/home/melon/projects/Strata/docs/strata_design_v0_3.md
3. P1.0 勘察定稿：/home/melon/projects/Strata/docs/atlasrag-recon.md
4. 已生成的冻结快照清单：/home/melon/projects/Strata/data/snapshots/manifest.json（及对应 `data/snapshots/raw/...` 中的 3 篇 KEP 原文，可只读核查）
5. 待评审设计稿：/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/design-v1.md
6. 可只读核查 `/home/melon/projects/Strata/vendor/AtlasRAG` 源码以验证所有假设。

评审重点：
- 结合 `vendor/AtlasRAG` 真实源码，重点检查 P1.1 的四个核心风险点：
  1. `vendor/AtlasRAG` 路径 A 扩展（`build.py` 回调、`ChunkStructuredMetadata.strata`、期望投影/核验、`scope.py` JSON 路径编译、`pipeline_fingerprint` 影响、区间扩展重投影）是否存在隐藏不变量冲突或遗漏点；
  2. `kep_parser.py` 切分规则（含代码块按空行切子段、父文本完整覆盖 `validate_chunk_set`、Markdown 表格+Note 保真、行号准确性）能否在真实 KEP-3329/3939/9901 上全部通过 AtlasRAG 校验；
  3. Strata PG 侧表（4 张表）与发布事务（含 H-02 逻辑 ACL、M-01 不连续区间、幂等重放）是否最简、无漏洞且平滑衔接 P1.2/P1.3；
  4. G1–G4 验收标准是否无死角、客观可测。
- 严格区分优先级：**P0 必须改** / **P1 建议改** / **P2 可选**，给出 `文件:行号` 证据与可直接并入的具体修改建议。
- 反过度设计：不要提超出 P1.1 范围的未来抽象；若已可定稿直接说明。

报告产出：写入 `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/advisor-r1.md`，结构为：
## 总体结论
## 建议清单（表格：编号 | 优先级 | 问题 | 理由/证据 | 建议修改）
## 其他备注

最后一条回复只写报告的绝对路径。
