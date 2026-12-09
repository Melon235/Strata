## 总体结论

需修改后定稿。P1.0 的工程骨架、离线基线和只读勘察范围合适，定稿前需补齐快照身份与溯源、P1.2 的授权读取路径，以及可安装性验收。

## 建议清单

下表的源码位置均相对锁定版 `vendor/AtlasRAG/src/atlasrag/`。建议修改列可直接并入对应条目。

| 编号 | 优先级 | 问题 | 理由/证据 | 建议修改 |
|---|---|---|---|---|
| 01 | **P0 必须改** | D3.2–3 缺少从冻结 KEP 到可回查父段的实例。仅列 schema 和切分入口，仍无法判断重复入库、状态变化和旧切面读取能否同时成立。 | v0.3 §3.2 按 `(file_path, blob_sha, kep_status)` 去重。底座用文档 ID、内容哈希和管线指纹构造 revision，授权读取只考虑每个文档的 `current_revision_id`。同一 README 的状态在 kep.yaml 中变更，若复用同一物理文档，新发布可能使旧切面不可见。现有 `SourceAnchor` 也没有 Markdown 起止行。见 `services/ingestion/identity.py:84–96`、`mcp/revalidation.py:131–152`、`domain/evidence.py:45–51`。 | **在 D3.2–3 增补**“以 KEP-3329 为例，给出逻辑 KEP、去重键、物理 document/revision、parent/child 的对应关系。说明同一快照导入两次、同一 README blob 的 KEP 状态改变时，哪些记录复用或新增、时间边界两侧分别读到哪一份。标明冻结 manifest 或 kep.yaml 提供的字段、黑名单章节剔除点，以及父段如何回到原始 README 的 blob 和 1-based 行区间。现有接口承载不了的字段进入 D3.9。” |
| 02 | **P0 必须改** | D3.1、5 容易把四个模块当作一条必经调用链，也容易将“响应有 rerank 分数”判作满足 Strata 的逐子段阈值。 | MCP 服务直接调用授权检索、融合、重排、选择和父段展开。它按首候选分数判空，默认充分阈值为 0.5；若最高分为 0.40，Strata 默认阈值 0.35 会保留该子段，MCP 入口却已返回空。另一个 `RetrievalRunner` 才显式构建并执行 retrieval graph。见 `mcp/service.py:90–92`、`mcp/service.py:371–406`、`services/local_evidence/profile.py:21–25`、`application/retrieval.py:30–49`；对照 v0.3 §5.2。 | **将 D3.1、5 的入口判据改为**“分别列出候选入口的真实调用路径，选出 P1.2 能在固定判空、数量限制和父段选择之前取得已授权、逐子段重排分数的接入点。跟踪最高分 0.40、阈值 0.35 的一例，指出应用阈值、按父段去重、取完整正文的位置，以及选用该入口后应保留的授权复核。” |
| 03 | **P0 必须改** | D3.4、6 聚焦主检索，D3.10 只要求 P1.1 接口。即使十项都写齐，也可能遗漏探针、关联与取代读取的授权入口。 | T1 的探针必须在向量召回之外读取授权标题；T3 要求连关联 ID 都对无权用户隐藏；T4 需要区分同一切面内获准查看的草案和授权空集。底座的发布快照同时检查域、密级、主体和 revision，MCP 还会在返回前复核；只给按 ID 读父段的接口无法说明这些约束。见 `mcp/revalidation.py:127–153`、`mcp/service.py:261–265`。 | **将 D3.10 扩至 P1.1/P1.2，并用作 G3 判据**“在同一张表中列出入库、探针元数据、子段召回、父段及关联/替代 KEP 回取的最小调用方式，可共用入口。对每种读取注明可信主体、目标切面及授权检查点。用甲可读两篇、乙仅可读 3329 的样例说明标题和关系 ID 如何剔除；用一份切面内可见的草案说明 active 返回空正文、history 返回授权原文；标明撤权后缓存命中依据何处重新裁决。只给签名草案和预期观察。” |
| 04 | **P0 必须改** | G1 只验根目录 import，无法判定 D1 的“可安装”是否交付。 | pytest 加入 `src` 即可令 import 通过，即使构建配置漏收子包。评审环境中隔离解释器能找到 editable AtlasRAG 和 setuptools，尚无 Strata。执行协议 §1 禁止 `pip install` 和 `uv sync`。 | **将 G1 改为**“用预装构建后端在临时目录离线构建 Strata wheel，核对发行元数据含 D1 的运行依赖。用协议指定解释器在仓库外从该 wheel 导入 strata 及三个子包，核对来源为该 wheel，atlasrag 来源为锁定 vendor/src。随后在 Strata 根目录运行冒烟测试，pytest 配置限定 `testpaths = [\"tests\"]`。记录命令、退出码和测试数。” |
| 05 | **P1 建议改** | D2 的相对解释器路径在指定工作目录不存在；G2 也没有区分用例失败和收集阶段中断。 | 实测根目录 `.venv/bin/python` 存在，`vendor/AtlasRAG/.venv/bin/python` 不存在。vendor 的 `pyproject.toml:67–78` 已指定默认 marker 和测试目录。G4 仅看干净状态，同样无法识别 vendor HEAD 被切换。 | **补 D2/G2/G4**“在 vendor 根目录执行 `/home/melon/projects/Strata/.venv/bin/python -m pytest`，记录 HEAD、退出码、passed/failed/skipped/deselected/error 和首个失败或收集错误。完整运行且已有失败可作为带失败的基线；收集或执行中断标为基线未完成，列出阻塞及复跑命令。G4 同时核对 vendor 分支为 strata/m1、HEAD 等于 §2 的完整 SHA、工作区干净。” |
| 06 | **P1 建议改** | D3/G3 对全部十项要求“真实签名”；缺失能力、拟议适配器、以及 D3.8 的资源估计没有同一种验收证据。 | 对缺失接口无法摘录签名，Compose 配置也无法单独证明运行时显存峰值。按原文执行会同时惩罚如实报告缺口的人、放过没有测量依据的资源数字。 | **将 G3 的证据规则改为**“已存在且拟调用的接口附文件、行号和原签名；缺失项列出查阅入口、限制它的模型或调用点；拟议签名单列为草案。运行依赖按 M1 实际路径区分必需与可选。资源用量给出已有配置或测量出处，无实测则记‘未测’；本阶段不增加部署或性能测试。” |

## 其他备注

- **完成项与改动文件**　已对照执行协议、v0.3 §2–5、§7–8 与设计稿 D1–D3/G1–G4，抽查 vendor 发布、检索及授权实现。本轮唯一新增文件为 `.orchestrator/phases/P1.0-bootstrap-recon/advisor-r1.md`。
- **验证命令及结果**　`git -C vendor/AtlasRAG rev-parse HEAD` 返回 `911380c5d349db2e4c52c8393f0a0e6a05fadb8e`，`git -C vendor/AtlasRAG status --short --branch` 仅显示 `## strata/m1`。用 `nl -ba` 和 `rg -n` 核对表中源码位置；在根目录用 `.venv/bin/python -I` 和 `importlib.util.find_spec` 核对解释器版本为 3.11.16 及模块来源。冒烟测试与 vendor 基线属于 P1.0 实施验收，本轮未执行。
- **假设与遗留问题**　T4 的草案样例按 v0.3 §3.2 设置为目标时间切面内可见，4A 再按状态裁决。物理文档身份、检索接入点和元数据存放位置留给 Step 0 依据锁定源码选定，当前无需预定新表或新框架。
- **需要 Orchestrator 协助**　无。本轮各项均可在设计稿与离线勘察报告内处理。
