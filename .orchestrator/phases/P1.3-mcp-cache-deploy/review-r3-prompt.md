# [TASK_ID: P1.3-review-r3] 终审 P1.3 M-03 可复现宿主脚本与 Milvus DNS/IP 正反追溯日志

你正在离线沙箱（`network_access=false`）担任 Strata 项目的代码审查员（Reviewer）。根据你在 `review-r2.md` 中的结论，H-01、M-01、M-02 均已闭合且无新引入高/中风险，仅剩 `M-03` 的宿主执行命令归档与正反例 Milvus DNS-to-IP 追溯链路待补齐。本轮**零业务源码改动**（提交仍为 `main@a090e1aff5e27c001fb6c59074ff02124939130f`，`vendor/AtlasRAG` 仍为 `strata/m1@ddaddf0`），仅由 Orchestrator 归档了完整可复现宿主脚本并在宿主机按该脚本重跑录制了 G2 R3 日志。**不要修改任何业务源码或提交 git**，仅将复审报告写入指定路径。

## 审查对象（纯归档补证，零代码变更）
- Strata 提交未变：`main@a090e1aff5e27c001fb6c59074ff02124939130f`
- `vendor/AtlasRAG` 未变：`strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`

## 必读文件
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/review-r2.md`（R2 唯一剩余项：M-03 宿主命令归档与 Milvus 正反例 DNS/IP 对应追溯）
2. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/run-g2-isolation.sh`（本轮实际运行的脱敏可复现宿主脚本，完整保留：临时 override YAML、Compose 文件顺序、项目名 `strata-g2-r3`、profiles、`--wait` 五大后端启动、网络 internal 标志、回环入口校验、非 root UID 10001 在 `strata-mcp` 与 `strata-ingest` 的逐文件可读校验、`docker inspect` IP 提取、`strata-mcp` 内 `socket.gethostbyname(svc) == exp_ip` DNS-to-IP 交叉断言与正例连通、`agent-sandbox` 内同 IP 负例阻断与 `trap cleanup EXIT` 清理）
3. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/g2-docker-isolation-r3.log`（执行 `bash .orchestrator/phases/P1.3-mcp-cache-deploy/run-g2-isolation.sh 2>&1 | tee .orchestrator/phases/P1.3-mcp-cache-deploy/g2-docker-isolation-r3.log` 的完整输出，已确认退出码 0 且 `strata-g2-r3` 容器已全部清理归零）

## 复审重点
1. 核对 `run-g2-isolation.sh` 中的覆盖配置与命令顺序是否忠实保留 `deploy/docker-compose.yml` 的全部生产网络（`strata-backend`、`strata-mcp-net`、`strata-host-edge`）、卷挂载、`depends_on` 与非 root UID `10001:10001`，未放宽任何隔离或挂载约束。
2. 核对 `run-g2-isolation.sh` 与 `g2-docker-isolation-r3.log` 是否已完整建立可独立追溯链路：
   - 宿主 `docker compose` 实际调用方式（文件顺序、项目与 profile）；
   - `docker inspect` 获取同一组后端容器 IP（`postgres=172.23.0.3:5432`、`redis=172.23.0.5:6379`、`milvus=172.23.0.6:19530`）；
   - `strata-mcp` 侧显式校验 `socket.gethostbyname(svc) == exp_ip` 后连通 `postgres:5432`、`redis:6379`、`milvus:19530` 且公网阻断；
   - `agent-sandbox` 侧对**完全相同 IP:Port**（含 `milvus=172.23.0.6:19530`）及公网均阻断，且仅能访问 `http://strata-mcp:8080/healthz`；
   - H-01 非 root UID 10001 在 `strata-mcp`（12/12，无 `raw/`）和 `strata-ingest`（6/6，无 BGE）的逐文件读取命令与结果一致。
3. 快速核对工作区 `HEAD` 仍为 `a090e1a`、无未提交源码改动、`vendor/AtlasRAG` 仍为干净的 `ddaddf0`。遵循 `review-r2.md` 结论，无需重跑 G3，L-01 保持非阻塞。
4. 在验证边界说明中继续客观单列：本机缺少 `nvidia-ctk` 运行时，Docker 容器化 GPU T6 与隔离容器内 Codex 真调用仍待具备 NVIDIA Container Toolkit 的宿主机补验（宿主进程全套 T1–T6 与宿主 Codex CLI 已验通）。

## 输出要求
- 将终审报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/review-r3.md`
- 报告首行给出 `# 总结论：通过` 或 `# 总结论：需修正`。
- 完成后仅简要汇报报告路径与结论。
