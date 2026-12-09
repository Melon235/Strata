# Strata P1.0 · 第 1 轮审查修复报告

六项采纳发现均已在勘察文档中修订，提交位于本地 `main`，SHA 为 `5343427fe399bfd27ee46a51a682c47291db1284`。父提交为 `305836da5c876fa9d05305bb6d9dc90dcf9b2af5`。提交说明为 `P1.0: address review-r1 findings in AtlasRAG recon`。

## 逐项闭合

位置均相对 Strata 主仓，行号对应上述提交的 `docs/atlasrag-recon.md`。

| 发现 | 修订位置 | 关键变更及复审观察 |
|---|---|---|
| H-01 | §5 第 98 行，§9 第 157、160 行，§10 第 168、182–190 行 | 服务端保留显式 mode，只有显式 history 可返回已授权草案/失效正文。样例 B 的 auto 修复即使预测 history 仍得 EXPIRED_OR_DRAFT_ONLY 和空 evidences，并与显式 history 正例并列；请求模式和展示策略均参与缓存分键。 |
| H-02 | §6 第 109–111 行，§9 第 151 行，§10 第 172、192–194 行 | PG 以逻辑 KEP 的单行 ACL/acl_version 为权威。撤权和发布在各自 UoW 中锁同一行。撤权同步已有发布行及域 epoch，未发布行空 ACL。发布重读当前授权并处理陈旧派生投影。C 补入在途发布与反向提交次序，要求持同一合法 JWT 在新旧切面均无法读到 3939 的标题、正文、边或缓存结果。 |
| M-01 | §2 第 46–57 行，§3 第 63 行，§4 第 77–80 行，§9 第 148–152 行，§10 第 172–176 行 | 每 child 一条向量，Milvus 存所有观察的外包区间，PG 精确区间返回带 observation_id 的授权物理对。双路召回求交，冻结出处/里程碑/关系从观察取，blob 与行号从不可变段取。先扩大并回读核验投影，再发布新观察；七个边界点明确区分 O₁、空档、O₂ 和右端点。 |
| M-02 | §6 第 107、113–117 行，§9 第 154 行，§10 第 178 行 | 明确独立类型化 StrataEvidenceCacheStore、专用键与封装；签名覆盖键及完整 payload，在当前 fence 上原子写入。freshness owner 负责建立/轮换/恢复；冷 Redis 旁路、签名不符丢弃重算、可信命中仍经 PG 全依赖复核。企业接口维持原有键前缀、分量数和模型契约。 |
| M-03 | §2 第 57 行，§4 第 79 行，§9 第 152、162–164 行及附录新增声明 | 选择共享 atlas_chunks v2 的类型化 JSON 路径 A，规定两类行的序列化、独立期望投影与全库核验/修复。路径 B 列出物理列所需实证、启动白名单、固定 collection 名称、schema 一致性检查及 provider 从构建到双路检索的所有接线点。 |
| M-04 | §3 第 67–69 行，§4 第 79 行，§9 第 150 行，§10 第 174–175 行 | kep_parser 在持久化前将准入含表小节建为规范文本；构建 TEXT_PARENT/TEXT_CHILD 并仅召回 TEXT_CHILD。例中表格第 14 行命中，回取冻结正文第 10–16 行，核对管道表、分隔行、空行和表后 Note。原生 TABLE 路径另行保留。 |

## 改动文件与提交范围

本次修订文件为 `docs/atlasrag-recon.md`。提交另纳入该阶段的 `worker-impl-r1.md`、`prompt-review-r1.md`、`review-r1.md`、`triage-r1.md`、`prompt-worker-fix-r1.md` 五份既有材料。共六个文件，561 行新增、31 行删除。当前 `worker-fix-r1.md` 在提交后生成，按指定暂存清单单独交接。

## 校验命令与结果

工作目录为 `/home/melon/projects/Strata`。重跑上轮 G3 脚本的命令如下。

```bash
sed -n '/^## G3 /,/^## G4 /p' .orchestrator/phases/P1.0-bootstrap-recon/worker-impl-r1.md | sed -n "/^import ast$/,/^PY$/{ /^PY$/!p; }" | /home/melon/projects/Strata/.venv/bin/python -
```

退出 0，结果为 `10 sections; 5 drafts; A/B/C; 213 source locations; 105 declarations`。补充核验逐处检查源码行非空，并从 AST 定位声明、按 Python 词法边界截取声明头，逐字比较附录中的签名和模型字段。以下最终命令退出 0，结果为 `271 references / 213 distinct locations, 105 exact AST declarations, 0 invalid`。补充脚本首版将声明与函数体之间的注释计入签名，已修正截取边界并重新完整比对。

```bash
/home/melon/projects/Strata/.venv/bin/python - <<'PY'
import ast
import io
import tokenize
import re
from pathlib import Path
from itertools import chain
doc = Path("docs/atlasrag-recon.md").read_text()
vendor = Path("vendor/AtlasRAG")
src = vendor / "src/atlasrag"
refs = re.findall(r"([\w./-]+\.[\w-]+):(\d+)\b", doc)
for rel, line in set(refs):
    file = next(p for p in (src / rel, vendor / rel) if p.is_file())
    assert file.read_text().splitlines()[int(line)-1].strip(), (rel, line)
blocks = re.findall(r"^# ([\w/]+\.py):(\d+)  ([\w.]+)\n(.*?)\n\n", doc, re.M | re.S)
for rel, line, name, printed in blocks:
    source = (src / rel).read_text()
    node = ast.parse(source)
    for part in name.split("."):
        node = next(n for n in node.body if getattr(n, "name", None) == part)
    assert node.lineno == int(line)
    rows = source.splitlines()
    fragment = "\n".join(rows[node.lineno-1:node.end_lineno])
    depth = 0
    for token in tokenize.generate_tokens(io.StringIO(fragment).readline):
        if token.type != tokenize.OP:
            continue
        if token.string == ":" and depth == 0:
            end, col = token.end
            lines = fragment.splitlines()
            head = [*lines[:end-1], lines[end-1][:col]]
            break
        depth += (token.string in ("[", "(", "{")) - (token.string in ("]", ")", "}"))
    else:
        raise AssertionError(name)
    fields = []
    if isinstance(node, ast.ClassDef):
        fields = [rows[n.lineno-1:n.end_lineno] for n in node.body if isinstance(n, ast.AnnAssign)]
    expected = "\n".join(chain(head, *fields))
    assert printed == expected, (rel, line, name, printed, expected)
assert len(blocks) == doc.count("\n# ") 
print(f"{len(refs)} references / {len(set(refs))} distinct locations, {len(blocks)} exact AST declarations, 0 invalid")
PY
```

```bash
/home/melon/projects/Strata/.venv/bin/python -m pytest
git -C vendor/AtlasRAG branch --show-current
git -C vendor/AtlasRAG rev-parse HEAD
git -C vendor/AtlasRAG status --short --untracked-files=all
git -C vendor/AtlasRAG diff --exit-code HEAD
git diff --cached --check
git diff --cached --name-only
git log -1 --format='%H %P %s'
git show --format= --name-only HEAD
```

根目录 pytest 收集 1 项，`tests/test_smoke.py` 通过，`1 passed in 0.01s`，退出 0。vendor 为 `strata/m1@911380c5d349db2e4c52c8393f0a0e6a05fadb8e`，status 和 diff 输出均为空。提交前暂存检查通过，提交后文件名单与上节六项一致。未执行 git push。

## 假设、遗留与协助事项

- 路径 A 的选择基于本地锁定源码。M1 单进程签名密钥与共享 freshness owner 是缓存装配草案。
- 边界查询、撤权并发、缓存篡改与含表回取均为后续实现的验收推演；本轮实际验证范围为文档证据、冒烟测试及 Git 状态。上轮 vendor 完整默认基线沿用原报告，本轮未重跑。
- 无需 Orchestrator 准备额外环境。文档已可提交本轮复审。
