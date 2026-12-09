# Strata：面向 Coding Agent 的工程上下文 MCP 服务 — 整体设计与 M1 实施规格（v0.3）

**版本**：v0.3 · 2026-12-08  
**定位**：产品架构设计 + M1 最小垂直闭环实施规格书 + M2/M3 评测与四阶段实施路线（可直接指导工程落地与 Antigravity 实现）

## 1. 目标、边界与核心决策

当一次代码修改取决于历史设计决策时，Strata 帮助 Coding Agent 在动手前取得**当前用户有权阅读、适用于目标代码版本**的正式设计文档片段。项目通过真实历史补丁与隐藏行为测试检验上下文能否减少契约回归，同时统计为此增加的工具调用、Token（含服务端路由与复核开销）和端到端时延。

交付形态为**只读 MCP 服务**（Streamable HTTP）。首个目标客户端为 Codex CLI，Claude Code 与 DeepSeek Harness 可复用同一业务工具与端点。MCP 客户端负责发起调用，`AGENTS.md`（Tier 1 路径编排表）与工具描述负责触发时机，服务端独立执行身份验证与权限裁决。[MCP 工具调用规范](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)

### 1.1 已确认的四项核心设计决策

| 决策 | 行为约定 | 验收观察 |
|---|---|---|
| **1A · 触发** | Agent 依据 Tier 1 路径编排表自主调用，配套极轻量探针工具兜底“自信漏查”。跨模块修改前先探针确认契约清单，按需再查正文 | 跨模块契约修改及时查询，局部日志/文案修改零主查询。按任务记录漏触发、误触发及调用相对修改的时间 |
| **2A · 身份** | 两名测试用户各持服务端可验证的独立凭证（JWT），由宿主独立注入。Agent 提供的路径与符号仅用于缩小范围 | 同题双身份查询，收紧一名用户权限后重复查询，检查正文、标题、探针清单、关联元数据与缓存结果 |
| **3A · 语料** | 仅索引冻结快照中的正式设计文档、ADR 和模块契约。Git 用于定位来源、blob 与有效区间。公开 PR、Issue、代码及测试不入设计语料 | 逐条回查命中片段原文、blob 与入库依据。代码和测试仅在原生开发工具或评测侧独立使用 |
| **4A · 过期材料** | 修复任务仅命中草案或已失效条款时，确定性硬闸门拦截并提示缺少现行依据，不自动注入正文；用户明确追问历史时返回并标注状态 | 检查过期/草案条款未被自动注入修复上下文（含 LLM 路由场景）；历史查询完整返回出处、状态与适用范围 |

### 1.2 竞品对标与 Strata 差异化卡位

| 参考项目 | 核心机制 | 对 Strata 的借鉴与差异 |
|---|---|---|
| [Context7](https://github.com/upstash/context7) | 两步工具（`resolveLibraryId` → 单一概念 `queryDocs`） | 印证“先探针/定位，再带单一决策问题拉取”的两段式契约 |
| [Codified Context](https://jonesrussell.github.io/blog/codified-context-cold-memory/) | Tier 1 路径编排表 + Tier 2 领域指引 + Tier 3 MCP 冷记忆 | 复用其极简 Tier 1 路径编排表作为 `AGENTS.md` 触发骨架 |
| [higebu/rfc-mcp](https://github.com/higebu/rfc-mcp) | 章节级解析、SQLite FTS5、`obsoletes/updates` 关系链、勘误表与冻结子集镜像 | 吸收其取代链（`supersedes`/`superseded_by`）、完整小节保留与冻结子集容器构建 |
| [Glean MCP](https://docs.glean.com/administration/platform/mcp/about) / [Sourcegraph MCP](https://sourcegraph.com/docs/api/mcp) | 检索层强制用户级 ACL 过滤；快路径精确检索与慢路径智能检索分层 | Strata 填补“Git Commit 时间切面 + 4A 生效状态 + 父段例外防截断 + 细粒度撤权评测”的空白 |
| [Augment Context Engine MCP](https://www.augmentcode.com/product/context-engine-mcp) | 真实开源项目 PR 基准对比上下文架构对正确率、轮次与 Token 的影响 | 评测方法论同频，进一步检验“中档/低成本模型 + Strata”对标“顶配强模型无 MCP”的性价比增益 |

## 2. 系统架构与仓库布局

### 2.1 分层分工与复用边界
- **底层检索与权限底座（`vendor/AtlasRAG`）**：保持纯确定性能力——文档解析、父子段存储、ACL 与时间区间前置过滤、混合召回（语义 + BM25）、交叉编码器 Rerank、缓存与权限撤权失效。
- **业务编排层（`src/strata`）**：负责 JWT 身份与目标快照解析、确定性探针映射、检索前 LLM 路由、1-hop 关联与取代链展开、父段原子预算组装、检索后相关性否决、现行冲突检测及 4A 硬拦截。

### 2.2 独立仓库目录结构
Strata 采用独立仓库，将最新 [AtlasRAG](https://github.com/Melon235/AtlasRAG) clone 至 `vendor/AtlasRAG` 并以可编辑模式（`pip install -e vendor/AtlasRAG`）安装，便于直连并做最小化改造。

```text
strata/
├── vendor/
│   └── AtlasRAG/                  # git clone https://github.com/Melon235/AtlasRAG（editable 安装）
├── src/strata/
│   ├── config.py                  # 环境变量与运行配置
│   ├── auth.py                    # JWT 校验、用户身份与目标快照上下文提取
│   ├── models.py                  # MCP 入参/出参、状态码、证据与元数据 Pydantic 模型
│   ├── adapters/
│   │   └── atlasrag_adapter.py    # 对接 vendor/AtlasRAG 的唯一薄适配层
│   ├── ingestion/
│   │   ├── kep_parser.py          # kep.yaml + Markdown 章节分级过滤、行号/blob 记录、父子切分
│   │   └── ingest_snapshot.py     # 单库 blob 去重 + 时间区间写入入口
│   ├── pipeline/
│   │   ├── probe.py               # 确定性探针（YAML 映射 + ACL + 版本状态过滤）
│   │   ├── router.py              # 检索前 LLM 路由（OpenAI 兼容接口 + 规则短路）
│   │   ├── budget.py              # 1-hop/取代链展开 + 父段原子预算组装器（绝不截断）
│   │   └── verifier.py            # 4A 硬拦截 + 检索后相关性否决与现行冲突检测
│   └── mcp_server.py              # FastMCP Streamable HTTP 入口（暴露 2 个只读工具）
├── data/
│   ├── snapshots/                 # 冻结的 KEP 原始文件与 manifest.json
│   └── probe_map.yaml             # 显式维护的包路径 -> KEP 映射清单（带出处注释）
├── deploy/
│   └── docker-compose.yml         # 容器隔离部署（按子集挂载容器只读卷，阻断外网）
├── tests/
│   ├── test_kep_parser.py
│   ├── test_probe_and_acl.py
│   ├── test_router_and_verifier.py
│   └── test_e2e_revocation.py
├── AGENTS.md                      # 供 Codex / DeepSeek Harness 共用的 Tier 1 路径编排规则
└── pyproject.toml
```

### 2.3 编码前强制 Step 0（直连 AtlasRAG 约束）
实现 `atlasrag_adapter.py` 前，必须先阅读本地 `vendor/AtlasRAG` 的真实源码（检索服务入口、ACL 过滤、父子文档结构、Rerank 与缓存撤权机制），严禁猜测未核实的函数签名。若 `vendor/AtlasRAG` 缺少时间区间前置过滤字段（`valid_from_ts` / `valid_to_ts`）或权限版本戳，直接在 `vendor/AtlasRAG` 中做最小化扩展并确保原有测试全部通过。[此前审查的 AtlasRAG 源码快照](https://github.com/Melon235/AtlasRAG/blob/911380c5d349db2e4c52c8393f0a0e6a05fadb8e/src/atlasrag/mcp/service.py#L364-L412)

## 3. 实验对象、语料快照与数据模型

### 3.1 实验对象与基准样例
选用 **Kubernetes SIG Apps / Job 子系统**（官方发行页记录 1.36.7 于 2026-11-25 发布），首次实验聚焦 `pkg/controller/job` 与 `pkg/apis/batch/v1` 两个 Go 包，后续按留出题量需要横向扩充至 SIG Apps 其他控制器包与校验包（如 `pkg/apis/batch/validation`）。在真实企业场景中，`kubernetes/enhancements` 的 `keps/` 对应团队仓库里的 `docs/adr/`、`docs/rfc/` 或冻结归档的架构评审文档。[官方维护与发布记录](https://kubernetes.io/releases/1.36/) · [Kubernetes 设计提案流程](https://github.com/kubernetes/enhancements/blob/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/keps/README.md)

| 对象 | 基准固定值 | 用途 |
|---|---|---|
| 目标代码 | `kubernetes/kubernetes`，标签 `v1.36.0`，提交 `ecf6decece6a6de25a57aad9ba90b6ce580f6f78` | 来源链可复现基线。每道历史修复题另选各自的修复前提交。[代码提交](https://github.com/kubernetes/kubernetes/commit/ecf6decece6a6de25a57aad9ba90b6ce580f6f78) |
| 设计文档 | `kubernetes/enhancements`，提交 `3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994` | 双仓库独立记录 SHA，按目标提交时间与里程碑判定生效状态。[文档提交](https://github.com/kubernetes/enhancements/commit/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994) |
| 首批语料（M1） | KEP-3329（Job Pod 失败策略）、KEP-3939（替代 Pod 创建策略） | 均已实施且稳定（稳定里程碑 v1.31 / v1.34），互列为相关提案。另备一份实验用草案/失效测试副本用于验收 4A。[3329 元数据](https://github.com/kubernetes/enhancements/blob/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/keps/sig-apps/3329-retriable-and-non-retriable-failures/kep.yaml#L9-L36) · [3939 元数据](https://github.com/kubernetes/enhancements/blob/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/keps/sig-apps/3939-allow-replacement-when-fully-terminated/kep.yaml#L9-L34) |

公开开发样例（不参与留出集打分）：
- **样例一（排除成功容器）**：KEP-3329 *Design Details → JobSpec API* 第 1392–1393 行（blob `03043b6dc8b2baa2d1a0464c769c73c013fbb82e`）规定退出码 0 不参与规则比较，对应控制器实现与公开测试。[原文及上下文](https://github.com/kubernetes/enhancements/blob/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/keps/sig-apps/3329-retriable-and-non-retriable-failures/README.md#L1388-L1393) · [控制器实现](https://github.com/kubernetes/kubernetes/blob/ecf6decece6a6de25a57aad9ba90b6ce580f6f78/pkg/controller/job/pod_failure_policy.go#L104-L130) · [公开测试](https://github.com/kubernetes/kubernetes/blob/ecf6decece6a6de25a57aad9ba90b6ce580f6f78/pkg/controller/job/pod_failure_policy_test.go#L283-L331)
- **样例二（跨模块显式关联）**：由 KEP-3329 `see-also` 引向 KEP-3939，规定启用 `podFailurePolicy` 时未指定的 `podReplacementPolicy` 默认为 `Failed`，否则为 `TerminatingOrFailed`。[关联出处](https://github.com/kubernetes/enhancements/blob/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/keps/sig-apps/3329-retriable-and-non-retriable-failures/kep.yaml#L21-L22) · [KEP-3939 条款](https://github.com/kubernetes/enhancements/blob/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/keps/sig-apps/3939-allow-replacement-when-fully-terminated/README.md#L402-L405) · [API 实现](https://github.com/kubernetes/kubernetes/blob/ecf6decece6a6de25a57aad9ba90b6ce580f6f78/pkg/apis/batch/v1/defaults.go#L62-L69) · [默认值测试](https://github.com/kubernetes/kubernetes/blob/ecf6decece6a6de25a57aad9ba90b6ce580f6f78/pkg/apis/batch/v1/defaults_test.go#L144-L208)

### 3.2 单库 Blob 去重与时间切面元数据模型
为支持多道跨时期历史修复题且控制本地内存占用，不按题建物理分库：同一 `(file_path, blob_sha, kep_status)` 在向量库中仅存一份，元数据记录生效时间区间 `[valid_from_ts, valid_to_ts)`；查询时在检索前置过滤器强制执行 `valid_from_ts <= target_commit_ts < valid_to_ts`。

```python
class ChunkMetadata(BaseModel):
    doc_id: str                                               # 如 "KEP-3329"
    kep_id: str                                               # "3329"
    repo: str                                                 # "kubernetes/enhancements"
    doc_commit_sha: str                                       # 固定文档提交 SHA
    file_path: str                                            # 仓库内相对路径
    blob_sha: str                                             # Git blob SHA（去重与原文复核）
    section_path: str                                         # 如 "Design Details > JobSpec API"
    section_role: Literal["normative", "rejected_alternatives"]
    line_start: int | None                                    # 1-based 原文起始行
    line_end: int | None                                      # 1-based 原文结束行
    parent_id: str                                            # 所属完整约束父段 ID
    chunk_type: Literal["child", "parent"]
    kep_status: str                                           # implemented / provisional / replaced / withdrawn
    stage: str                                                # alpha / beta / stable
    latest_milestone: str                                     # 如 "v1.31"
    see_also: list[str] = []                                  # 显式关联 KEP（来自 kep.yaml）
    supersedes: list[str] = []                                # 当前 KEP 取代的旧 KEP
    superseded_by: list[str] = []                             # 取代当前 KEP 的新 KEP
    valid_from_ts: int                                        # 生效起算时间戳（Unix 秒）
    valid_to_ts: int                                          # 生效截止时间戳（未失效取极大值）
    acl_principals: list[str]                                 # 授权主体列表（对齐 AtlasRAG ACL）
```

### 3.3 章节分级过滤与父子切分规则
- **必选规范章节（`section_role="normative"`）**：`Summary`、`Proposal`、`Design Details` 及其子节。
- **可选否决理由章节（`section_role="rejected_alternatives"`）**：`Alternatives`（记录当初否决直觉方案的原因）。入库默认保留并打标，查询阶段由 `STRATA_INCLUDE_ALTERNATIVES` 控制是否参与召回。
- **严格排除黑名单（绝不入库）**：`Test Plan`、`Graduation Criteria`、`Implementation History`、`Infrastructure Needed`（防题解与测试预期泄漏）。
- **父子绑定**：父段按 H3/H4 完整语义小节构建，把条款主体、适用范围与例外/Note 锁死在同一个 `parent_id` 下；子段按自然段切分用于高召回。

### 3.4 探针映射表（`data/probe_map.yaml`）
```yaml
mappings:
  - path_prefixes:
      - "pkg/controller/job/"
    kep_ids: ["KEP-3329", "KEP-3939"]
    rationale: "Job controller implements podFailurePolicy and podReplacementPolicy"
  - path_prefixes:
      - "pkg/apis/batch/v1/"
    kep_ids: ["KEP-3329", "KEP-3939"]
    rationale: "batch/v1 defaults and validation enforce KEP-3329/3939 interaction"
```

## 4. MCP 双只读工具契约与状态码

两个工具均标记 `readOnlyHint=True`。用户身份（`user_id`）和目标代码快照（`target_commit`、`target_commit_ts`、`target_version`）由服务端从可信请求头/宿主配置绑定。

### 4.1 `probe_design_constraints`（极轻量探针）
- **路径**：确定性查询 `probe_map.yaml` → 叠加当前用户 ACL 与目标版本状态过滤（不走向量检索、不走 LLM 路由）。无权访问的 KEP 必须静默剔除。
- **入参**：`{"file_paths": ["pkg/controller/job/pod_failure_policy.go"]}`
- **出参**：
  ```json
  {
    "status": "OK",
    "target_commit": "ecf6decece6a6de25a57aad9ba90b6ce580f6f78",
    "constraints": [
      {
        "kep_id": "KEP-3329",
        "title": "Retriable and non-retriable Pod failures for Jobs",
        "stage": "stable",
        "latest_milestone": "v1.31",
        "matched_paths": ["pkg/controller/job/pod_failure_policy.go"]
      }
    ]
  }
  ```

### 4.2 `query_design_context`（主查询工具）
- **入参**（强结构化分离，避免整段代码或冗长摘要稀释检索）：
  ```json
  {
    "decision_question": "当 Pod 同时包含失败容器和退出码 0 的成功容器时，podFailurePolicy 的 NotIn 规则是否将退出码 0 纳入匹配？",
    "symbols": ["podFailurePolicy", "onExitCodes", "NotIn"],
    "file_paths": ["pkg/controller/job/pod_failure_policy.go"],
    "mode": "auto"
  }
  ```
  `mode` 枚举：`"auto"` | `"active"` | `"history"`。
- **出参**：
  ```json
  {
    "status": "OK",
    "target_commit": "ecf6decece6a6de25a57aad9ba90b6ce580f6f78",
    "evidences": [
      {
        "doc_id": "KEP-3329",
        "repo": "kubernetes/enhancements",
        "doc_commit_sha": "3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994",
        "file_path": "keps/sig-apps/3329-retriable-and-non-retriable-failures/README.md",
        "blob_sha": "03043b6dc8b2baa2d1a0464c769c73c013fbb82e",
        "section_path": "Design Details > JobSpec API",
        "section_role": "normative",
        "line_start": 1388,
        "line_end": 1393,
        "kep_status": "implemented",
        "stage": "stable",
        "latest_milestone": "v1.31",
        "recall_reason": "direct_match",
        "content": "..."
      }
    ],
    "conflict_summary": null,
    "missing_decision": null,
    "metrics": {
      "router_used": true,
      "router_tokens": 210,
      "verifier_tokens": 340,
      "latency_ms": 860
    }
  }
  ```

### 4.3 五类确定性状态码与评测降级约定

| 状态码 | 交互模式行为 | 无人值守评测降级策略 |
|---|---|---|
| `OK` | 返回 1–3 个完整授权父段、溯源信息与章节角色标签 | 直接进入 Agent 修复上下文 |
| `INSUFFICIENT_EVIDENCE` | 无命中、全低于 Rerank 门槛、复核判不相关或首段超预算；说明缺失决定，请用户选择推演或补充背景（空结果不可反推文档存在性） | Agent 依据现有代码与测试继续推进，在补丁说明中标注假设 |
| `CONFLICT_DETECTED` | 返回两份现行授权材料的短摘录与冲突点，交用户裁决（检索分数不决定优先级） | 记录冲突事件；Agent 结合局部代码/测试择优并标注冲突假设 |
| `EXPIRED_OR_DRAFT_ONLY` | 修复任务仅命中草案或失效条款，**`evidences=[]`**，提示缺少现行依据，由用户决定是否主动查历史 | 严禁注入正文；视同缺少现行设计依据继续执行 |
| `AUTH_OR_SERVICE_ERROR` | 提示恢复认证或重试，明确本次查询未完成 | 标记为基础设施失败，不计入模型能力分母 |

## 5. Strata 服务端编排管线

### 5.1 环境变量配置
```bash
STRATA_LLM_BASE_URL=https://api.deepseek.com/v1
STRATA_LLM_API_KEY=...
STRATA_LLM_MODEL=deepseek-chat
STRATA_ENABLE_LLM_ROUTER=true
STRATA_LLM_TIMEOUT_SEC=4.0
STRATA_TOKEN_BUDGET=1800
STRATA_RERANK_MIN_SCORE=0.35
STRATA_INCLUDE_ALTERNATIVES=true
STRATA_SNAPSHOT_MANIFEST=data/snapshots/manifest.json
STRATA_KEP_SUBSET=3329,3939
STRATA_JWT_SECRET=...
```

### 5.2 四阶段执行流水线
1. **检索前 LLM 路由（`pipeline/router.py`）**：
   - `STRATA_ENABLE_LLM_ROUTER=false` 或 `mode != "auto"` 时走确定性短路。
   - 开启时仅传入 `decision_question`、`symbols`、`file_paths`（**绝不传入未授权文档信息**），通过 OpenAI 兼容接口强制输出 JSON：`{"intent": "active"|"history", "rewritten_queries": [...], "expand_1hop": true}`。超时或解析失败自动回退确定性路径。
2. **授权检索、1-hop 关联与取代链展开（`pipeline/budget.py`）**：
   - 调用 `atlasrag_adapter` 执行前置过滤（ACL + `[valid_from_ts, valid_to_ts)` + 可选 `section_role`）→ 混合召回（保留 `symbols` BM25 精确匹配）→ Rerank。
   - 丢弃分数 `< STRATA_RERANK_MIN_SCORE` 的子段，按 `parent_id` 去重拉取完整父段。
   - 若 `intent == "active"` 且命中父段的 `superseded_by` 非空，强制沿 `superseded_by` 在同一用户 ACL 与时间切面内追查现行替代 KEP；若 `expand_1hop=true`，沿 `see_also` 同权限展开。**无权访问的关联/替代 KEP 必须从返回元数据中彻底剥离**。
3. **父段原子预算组装（`pipeline/budget.py`）**：
   - 按父段最高分降序遍历，以完整父段为不可拆分最小单元累加 Token（上限 3 段）。放不下下一完整父段则整段跳过；第 1 段即超过 `STRATA_TOKEN_BUDGET` 时直接返回 `INSUFFICIENT_EVIDENCE`，严禁截断。
4. **4A 硬闸门与检索后 LLM 复核（`pipeline/verifier.py`）**：
   - **确定性 4A 硬拦截优先**：`intent == "active"` 时，若现行有效父段（`kep_status == "implemented"` 且里程碑 <= 目标版本）为空而草案/失效集合非空，直接返回 `EXPIRED_OR_DRAFT_ONLY`（`evidences=[]`）。
   - **LLM 后置复核（仅喂已过 ACL 的现行父段）**：输出结构化 JSON `{"answers_question": bool, "conflict_detected": bool, "conflict_summary": str|null, "kept_parent_ids": [...]}`。`answers_question=false` 时一票否决并返回 `INSUFFICIENT_EVIDENCE`；`conflict_detected=true` 时返回 `CONFLICT_DETECTED`。

## 6. 权限隔离部署与客户端接入

### 6.1 Docker 隔离部署与防联网泄题
- Strata MCP Server 与 AtlasRAG 运行在独立 Docker 容器中，仅暴露本机 Streamable HTTP 端口；仅按 `STRATA_KEP_SUBSET` 与 `manifest.json` 打包并挂载容器内只读语料卷，宿主机工作区绝不存放受限原文。
- **评测防联网双保险**：关闭客户端内置 Web Search 工具，并在测试容器中禁用公网出口（仅放行模型 API 网关与本地 Strata MCP 端口 `127.0.0.1:8080`），防止 Agent 通过 `curl` / `git fetch` 访问 GitHub 上游 PR 或公开 KEP 镜像。
- 测试用户甲、乙使用各自独立的客户端配置与签名 JWT，权限收紧后通过权限状态版本戳使旧缓存立即失效。

### 6.2 Codex CLI 配置（`~/.codex/config.toml` 或 `.codex/config.toml`）
```toml
[mcp_servers.strata]
url = "http://127.0.0.1:8080/mcp"
bearer_token_env_var = "STRATA_MCP_TOKEN"
default_tools_approval_mode = "writes"
```
配置完成后通过 `codex mcp list` 或会话内 `/mcp` 核对挂载状态。

### 6.3 项目根目录 `AGENTS.md`（Tier 1 路径编排表，Codex 与 DeepSeek Harness 共用）
```markdown
# Engineering Design Context Rules (Strata · Tier 1 Constitution)

You have read-only access to the `strata` MCP server for authoritative historical design contracts (KEPs/ADRs). Keep queries minimal and decision-focused.

## Path Orchestration Table
| Target Path / Change Scope | Required Action Before Editing |
|---|---|
| `pkg/controller/job/**` | Call `probe_design_constraints` first; if constraints exist and behavior is not uniquely fixed by local code/tests, call `query_design_context` |
| `pkg/apis/batch/v1/**` | Call `probe_design_constraints` first; check cross-field defaults and validation contracts via `query_design_context` before changing defaults |
| Any cross-module state transition or API compatibility fix | Call `probe_design_constraints` with target `file_paths`, then `query_design_context` if ambiguous |
| Purely local comments, log wording, formatting, or single-file helper refactor | Skip Strata MCP (0 calls) |

## Query Discipline
1. Always formulate `decision_question` as a single concrete behavior or edge-case question (1–2 sentences), never a full code summary.
2. Put exact API field names, enum values, and struct/function identifiers in `symbols`, and touched paths in `file_paths`.
3. Use `mode="history"` only when explicitly asked about historical rationale; otherwise keep `mode="auto"`.

## Status Handling
- `OK`: Verify your patch and tests satisfy the returned normative clauses and exceptions; treat `rejected_alternatives` as rationale against reverted designs.
- `INSUFFICIENT_EVIDENCE` / `EXPIRED_OR_DRAFT_ONLY`: Do not invent undocumented contracts; either ask the user or proceed from local code/tests while explicitly stating assumptions.
- `CONFLICT_DETECTED`: Surface the conflicting excerpts to the user for resolution (in unattended runs, note the conflict assumption in your patch summary).
```

## 7. M1 验收清单与评测方案

### 7.1 M1 硬验收标准（自动化测试全部通过方为完工）
- **T1 · 探针与权限隔离**：用户甲（授权 3329 & 3939）调用 `probe_design_constraints(["pkg/controller/job/pod_failure_policy.go"])` 返回两项；用户乙（仅授权 3329）仅返回 3329，响应中零 3939 字符串。
- **T2 · 样例一精准命中与溯源**：查询退出码 0 排除规则，返回 `OK`，命中 KEP-3329 完整父段，且 `blob_sha`、`line_start`、`line_end` 与冻结原文一致。
- **T3 · 样例二 1-hop 与取代链防侧信道**：用户甲查询 `podFailurePolicy` 与 `podReplacementPolicy` 交互时通过 1-hop 命中 KEP-3939；用户乙查询同题时不返回 3939 且不泄露任何关联/取代元数据。
- **T4 · 4A 硬拦截与历史模式**：`mode="active"` 仅命中草案/失效文档时返回 `EXPIRED_OR_DRAFT_ONLY` 且 `evidences=[]`；`mode="history"` 时返回原文及状态标注。
- **T5 · 原子预算与相关性否决**：将 `STRATA_TOKEN_BUDGET` 调小至低于首段长度时返回 `INSUFFICIENT_EVIDENCE`（无截断）；无关工程问题经 Rerank 阈值或后置复核拦截返回 `INSUFFICIENT_EVIDENCE`。
- **T6 · 撤权缓存失效与 Codex 实测**：用户甲命中写入缓存 → 撤销其对 KEP-3939 的权限 → 重复同题查询不再返回 3939；Docker 隔离环境下 `codex mcp list` 确认 `strata` 在线并完成真实调用。

### 7.2 评测语料分级、留出题库构造与防预训练污染

**语料规模分级（防止库太小导致普通 Top-K 无区分度）：**
- **M1 联调期**：仅灌入 KEP-3329 与 KEP-3939（外加 1 份草案/失效样例），加快开发与 T1–T6 调试。
- **M2/M3 正式对照期**：将 `kubernetes/enhancements` 冻结提交下 `keps/sig-apps/` 目录的**全部几十篇 KEP** 一起灌入 AtlasRAG（天然包含已实施、草案、已替换等多种真实状态，必要时混入少量相邻 SIG 语料作背景噪音），在真实语料噪音下检验各组检索差距。

**留出题库构造的三类来源（目标规模：12–15 道高质量题，每组跑 2 次看稳定性）：**
1. **路径 A · 反向挖掘真实 Bugfix PR**：围绕 4–5 篇已稳定 SIG Apps KEP（KEP-3329 `podFailurePolicy`、KEP-3939 `podReplacementPolicy`、KEP-3850 `backoffLimitPerIndex`、KEP-3998 `successPolicy`、KEP-2214 `Indexed Job`），在 `pkg/controller/job/`、`pkg/apis/batch/v1/` 与 `pkg/apis/batch/validation/` 中筛选改动文件 ≤ 3 个、同时修改实现和 `*_test.go` 的真实修复提交。代码停在修复前 commit，将 PR 新补的边界单元测试抽离为**隐藏契约测试**。
2. **路径 B · 公开测试降级为隐藏契约测试**：挑选与 KEP 关键契约强耦合的跨模块逻辑，构造合理的重构或功能改动任务；将仓库中直接测该 KEP 边界条件的官方单元测试从公开 `*_test.go` 移入隐藏测试集，保留基础功能测试公开。
3. **路径 C · 私有改写契约题（防预训练记忆污染，2–3 道）**：基于真实 K8s 代码，但在受控实验文档库中将某条边界规则改写为**与公网 K8s 不同或新增的企业内部约束**，并同步修改隐藏测试断言。该类题目彻底排除大模型“背出公网 K8s 答案”的可能，唯一答对途径是调用 Strata MCP 并遵守返回契约。

**推荐题型配比（12–15 题）**：约 6 道真实跨模块/边界题 + 2–3 道私有改写契约题 + 3 道局部修改应零主查询的负例题 + 2–3 道过期/冲突/权限边界题。

**工程提速约束**：评测脚本统一复用本地 `GOCACHE` / `GOMODCACHE`，并通过 `git worktree` 切换不同历史修复前提交，避免反复全量重编 Kubernetes Go 包。

### 7.3 多档位模型对照、DeepSeek Harness 泛化与消融设计

主四组对照固定使用**主力中档模型 + `medium` 推理强度**（既能稳定遵守工具契约，又避免靠暴力长思考硬猜边界），并增设**顶配强模型参照组**与 **DeepSeek Harness 跨模型/低成本消融组**。所有检索组共享同一 AtlasRAG 底座、同一权限范围与**同一附加证据 Token 预算**：

| 实验组 | 模型 / 推理档位 | 配置差异 | 检验目标 |
|---|---|---|---|
| 1. 原生（Baseline） | 主力中档 + `medium` | 不接 Strata，仅本地代码与测试工具 | 衡量无设计文档时的契约回归基线 |
| 2. 固定短文档 | 主力中档 + `medium` | 注入固定精简项目说明，不动态检索 | 检验静态提示能否替代按需检索 |
| 3. 普通 Top-K | 主力中档 + `medium` | 同 AtlasRAG 底座，仅基础混合召回 + Rerank 填满预算（无探针、无版本硬过滤、无父段原子保护、无 1-hop、无路由/复核） | 剥离底层搜索引擎红利，作为强检索基线 |
| 4. Strata 增强检索 | 主力中档 + `medium` | 完整管线：探针 + 检索前路由 + 版本/状态硬过滤 + `symbols` 精确匹配 + 父段原子预算 + `see_also`/`superseded_by` 展开 + 后置冲突与 4A 复核 | 验证 Strata 业务层端到端净增益 |
| 5. 顶配无 MCP 参照组 | 旗舰顶配 + `high` | 不接 Strata，靠更强模型与高推理强度独立解题 | 验证“中档 `medium` + Strata”能否在通过率上追平或超过“顶配 `high` 无 MCP”且显著降本提速 |
| 6. DeepSeek Harness 跨模型与消融组 | DeepSeek + Harness | 挂载同一 Strata MCP 端点，配齐与 Codex 等价的本地读/改/`go test` 工具与同一 `AGENTS.md`；低成本跑全量消融（关闭 `STRATA_ENABLE_LLM_ROUTER` / `STRATA_INCLUDE_ALTERNATIVES`） | 验证 Strata 的模型无关性与跨客户端可靠性，同时以极低成本量化各组件消融收益与性价比 |

主指标为**功能测试与隐藏契约测试同时通过的任务比例**；辅助指标记录漏触发率、误触发率、有效约束覆盖率、过期条款误注入率、总 Token（含服务端路由与复核）、API 费用及端到端时延。严格冻结修复前 Git 对象与语料，隔离未来 PR、提交、隐藏测试及跨会话记忆。

## 8. 四阶段实施路线与过关标准

| 阶段 | 核心任务 | 预估耗时（全职） | 过关标准（Gate） |
|---|---|---|---|
| **阶段 1 · 底座与 M1 最小闭环** | 建独立仓并直连 `vendor/AtlasRAG`、补时间区间过滤与撤权缓存、KEP-3329/3939 入库、FastMCP 双工具（先设 `STRATA_ENABLE_LLM_ROUTER=false`）、Docker 隔离、Codex 连通 | 2–3 天 | Codex `/mcp` 在线并命中 KEP-3329 正确行号/blob；双用户权限与撤权缓存测试全绿 |
| **阶段 2 · Oracle 止损校验** | 挑 3–5 道 K8s SIG Apps 隐藏契约题（含 1 道私有改写题），只跑“原生 Codex vs 人工贴正确 KEP 原文” | 1–2 天 | 稳定复现“原生改错契约、给对 KEP 片段就全绿”；若不成立，立刻调题库而不盲目往下写 |
| **阶段 3 · 全量语料与智能增强** | 灌入 `keps/sig-apps/` 全量几十篇 KEP 制造真实噪音；开启并调优服务端 LLM 路由、后置相关性否决与冲突复核；把留出集扩充至 12–15 题 | 2–3 天 | 全量噪音库下 T1–T6 全绿，且开发题上有效约束覆盖率明显高于普通 Top-K、过期误注入率为 0 |
| **阶段 4 · 多档位对照、DeepSeek 消融与交付** | 借助 `git worktree` 与 Go 缓存跑完四组主对照 + 顶配无 MCP 参照 + DeepSeek Harness 跨模型与组件消融；产出实验报告与五路径 Demo | 2–3 天 | 产出可复现的对比数据表、成本/时延性价比曲线、Badcase 分析与完整演示材料 |
