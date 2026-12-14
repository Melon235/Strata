# 总结论：通过

**M-03 已闭合。** `review-r2.md:11-16` 要求补齐的宿主命令、后端 IP 来源和正反例对应关系，现可由 `run-g2-isolation.sh` 与 `g2-docker-isolation-r3.log` 逐项复核。H-01、M-01、M-02 沿用 R2 的闭合结论。本轮没有业务代码变更，未发现新增高、中风险。

## 高风险必须修正

无。

## 中风险建议修正

无。

## 低风险后续注意

**L-01 维持非阻塞。** 按 `triage-r1.md:35-36` 保留。若收紧响应字节上限，超长请求 ID 仍可能使替代错误包超限。后续可在 `src/strata/mcp_server.py:184-198,244-265` 发头前检查编码长度，必要时使用空 ID 的固定小包。

## M-03 终审依据

**实际命令与生产接线。** `run-g2-isolation.sh:22-89,122` 固定项目名 `strata-g2-r3`，先加载 `deploy/docker-compose.yml`，再叠加临时 YAML。主流程启用 `eval-sandbox`，通过 `up -d --wait strata-ingress agent-sandbox` 启动依赖，入库检查用 `--profile ingest run --rm --no-deps -T`。日志第 44–53、72–79 行确认 etcd、MinIO、Postgres、Redis、Milvus 均已健康。

我用 Compose v5.2.0 分别渲染生产配置和脚本中的覆盖配置，核对两个 profile 单独及同时启用的结果。网络、卷、只读属性、依赖、端口、降权和安全选项一致。五个后端配置未变。MCP 仅接两个内网，Agent 仅接 `strata-mcp-net`，只有 ingress 接 `strata-host-edge` 并发布 `127.0.0.1:18089`。MCP 和入库检查进程均为 `10001:10001`，与 `deploy/Dockerfile:12-13,28` 一致。见 `deploy/docker-compose.yml:32-52,112-166,209-251` 和日志第 80–86 行。

**同一地址的正反对照。** 脚本第 139–156 行通过同项目的 `ps -q` 和 `docker inspect` 获取三个单网后端的 IP。MCP 侧逐项断言服务名解析结果等于该 IP，随后按服务名连接。第 164–181 行将同一组 IP 按相同顺序传给 Agent，直接连接对应端口。日志第 119–132 行三组地址逐项相等。

| 后端 | inspect 与 MCP 解析一致的地址 | MCP 正例 | Agent 同地址负例 |
|---|---|---|---|
| Postgres | `172.23.0.3:5432` | 连通，第 122 行 | 受阻，第 129 行 |
| Redis | `172.23.0.5:6379` | 连通，第 123 行 | 受阻，第 130 行 |
| Milvus | `172.23.0.6:19530` | 连通，第 124 行 | 受阻，第 131 行 |

在本次探测的目标中，Agent 仅成功访问 `http://strata-mcp:8080/healthz`，返回 200。Agent 的 Web Search 已关闭，MCP URL 正确。两侧对 `1.1.1.1:443` 的连接均受阻。脚本第 157–161、175–181 行只捕获 `OSError`，意外连通触发的 `AssertionError` 会向外传播。离线以模拟套接字检查原探测逻辑，两个预期场景通过，DNS 错配、Milvus 正例失败、任一负例意外连通共 7 个反例全部被拒绝。

**H-01 挂载复核。** 脚本第 99–136 行先断言 UID 10001，再严格解析链接、以二进制打开文件并读取非空文件头。日志第 87–99、111–118 行记录 MCP 读取 Qwen 和 BGE 共 **12/12**，入库读取 Qwen **6/6**。本地逐项比对文件名、最终路径和大小，18 条均一致。MCP 无 raw，入库有冻结原文且无 BGE。

## 验证范围与交接

- `bash -n` 通过。离线提取脚本 YAML，以 `docker compose config --format json` 比对配置，解析 4 段检查代码和 2 段容器启动代码。未执行宿主脚本，也未重跑 G3。脚本第 9–20 行注册退出清理，清理输出被重定向，退出码 0 和容器归零依据 Orchestrator 的宿主确认。
- `git rev-parse HEAD main` 均为 `a090e1aff5e27c001fb6c59074ff02124939130f`。主仓 `git diff HEAD --stat` 为空，未跟踪内容仅在本阶段归档目录。`git -C vendor/AtlasRAG rev-parse HEAD strata/m1` 均为 `ddaddf0eed61d936b47e82b62f40b1addef3fbb3`，含未跟踪文件的状态检查干净。本轮仅新增 `.orchestrator/phases/P1.3-mcp-cache-deploy/review-r3.md`，未提交 Git。
- **宿主已验通。** `g3-e2e-r2.log:8-23` 记录 T1–T6 共 11 项通过。`g3-codex-live.log:19-22,37-42` 记录甲乙均真实调用双工具，权限差异和冻结锚点符合预期。
- **容器化验收仍待补齐。** G2 使用轻量 HTTP 服务与 TCP 转发进程，验证生产网络接线和挂载可读性。本机缺少 `nvidia-ctk`。Docker 容器化 GPU T6 与隔离容器内 Codex 真调用仍需 Orchestrator 在具备 NVIDIA Container Toolkit 的宿主补验，完整容器化 M1 尚未闭合。
