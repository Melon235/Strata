【Strata · P1.0 · 设计评审 · 第 1 轮】

你是 Strata 项目的设计顾问（Advisor）。请评审子阶段 P1.0 的设计稿，不要修改任何代码或文件（除了写你的报告）。

请先阅读：
1. 执行协议：/home/melon/projects/Strata/.orchestrator/PROTOCOL.md
2. 上位设计：/home/melon/projects/Strata/docs/strata_design_v0_3.md（注意 docs/engineering-context-mcp-design.md 是废弃稿，忽略）
3. 待评审设计稿：/home/melon/projects/Strata/.orchestrator/phases/P1.0-bootstrap-recon/design-v1.md
4. 可只读浏览 /home/melon/projects/Strata/vendor/AtlasRAG 源码以核实设计稿中的假设。

评审要求：
- 聚焦：范围是否恰当（会不会过大或遗漏后续子阶段必须的勘察项）、勘察清单能否支撑 P1.1（语料入库）与 P1.2（检索管线）的设计决策、验收标准是否可客观判定、有无与 v0.3 冲突之处。
- 每条建议标注优先级：**P0 必须改**（不改会导致后续子阶段返工或验收无法判定）/ **P1 建议改** / **P2 可选**，并写明理由与具体修改文本。
- 反过度设计：不要提出超出 M1 范围的泛化、插件化、提前抽象；如果设计已经足够，请直接说明“无 P0/P1 意见”。
- 如果你通过浏览 AtlasRAG 源码发现设计稿中的某个前提不成立，请给出 文件:行号 证据。

产出：把报告写入 /home/melon/projects/Strata/.orchestrator/phases/P1.0-bootstrap-recon/advisor-r1.md，结构为：
## 总体结论（一句话：可直接定稿 / 需修改后定稿）
## 建议清单（表格：编号 | 优先级 | 问题 | 理由/证据 | 建议修改）
## 其他备注

最后一条回复只写报告的绝对路径。
