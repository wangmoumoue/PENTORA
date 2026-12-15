# PENTORA

PENTORA 是一个面向授权实验环境的安全测试与证据审计平台。项目参考 ARTEX 的核心架构，以 Python 实现任务管理、资产与探索图、受控检查调度和证据追溯。MVP 开发周期为两个月，优先保证核心流程完整、可靠且可测试。

## MVP 范围

以下是 [PENTORA.md](PENTORA.md) 定义的交付目标。当前代码提供手工 HTTP API、资产图和探索图，包含启动和持久化所需的基础设施。

| 模块 | MVP 目标 |
| --- | --- |
| Task Manager | 创建和查询任务，通过 `TaskRuntime` 装配运行时依赖，支持暂停、恢复、取消及状态持久化。 |
| AssetGraph | 管理资产节点和关系，支持去重、来源记录和查询，并将授权资产清单或实验数据关联到任务。 |
| ExplorationGraph | 持久化并查询 `Begin`、`Goal`、`Intent`、`Fact`、`Finding`、`Hint` 节点及其关系，通过 `Anchor` 关联资产图。 |
| Agent System | Goals Agent 整理需求、目标和约束，Planner 制定受控检查计划，Worker 处理预定义检查和实验数据，MainAgent 提供对话、状态查询和任务控制。支持基础会话管理。 |
| Agent Engine | 协调 Planner 与 Worker，管理检查状态、并发和事件通知，支持心跳、异常恢复及暂停恢复，并在模拟环境中验证调度行为。 |
| Tool System | 通过 Tool Registry 和 Tool Schema 统一调用，校验参数与授权范围，记录执行审计并限制执行时间。 |
| Evidence System | 关联 `Activity`、`Fact`、`Finding` 和 `Evidence`，支持追溯证据来源并验证发现项。 |
| 交互与报告 | 提供 FastAPI 接口、简易 MainAgent 聊天窗口、任务管理及资产和发现项查询界面，支持 Markdown 和 JSON 基础报告。 |

工具默认拒绝未授权操作，执行范围限于预定义的只读检查和模拟工具。发现项只有在证据充分时才能标记为已验证。

## 本地运行

需要 Python 3（含 `venv`）和 Docker Compose。在仓库根目录初始化本地配置。

```bash
cp -n .env.example .env
cp -n config.example.json config.json
```

将 `.env` 中的 `PENTORA_POSTGRES_PASSWORD` 与 `config.json` 中 `database.dsn` 的密码设为一致。DSN 中的 URL 保留字符需要进行百分号编码。应用也可以通过 `PENTORA_PG_DSN` 读取连接地址，该变量优先于配置文件。

```bash
./scripts/dev-up.sh
```

脚本会启动 PostgreSQL、安装 Python 运行依赖并启动服务。默认地址为 `http://127.0.0.1:8787`。

- `GET /health` 查看服务健康状态。
- `/docs` 查看并试用 API。
- `/openapi.json` 获取 OpenAPI 定义。

使用 Ctrl+C 停止 API 服务，运行 `./scripts/dev-down.sh` 停止本地 PostgreSQL。

## 运行测试

保持 PostgreSQL 运行，然后执行以下命令。

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

数据库集成测试优先读取 `PENTORA_TEST_PG_DSN`，未设置时使用应用的数据库配置。测试会创建并清理独立的临时数据库，连接账号需要具备创建数据库的权限。
