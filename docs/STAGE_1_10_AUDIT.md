# PENTORA 阶段 1–10 实现审计

> 审计时间：2026-12-02
>
> 审计基准：`执行顺序.md` 的 1–10 阶段实现内容与阶段验收
>
> 当前迁移版本：`29`
>
> 当前测试：`45 passed`

## 结论

PENTORA 的原型闭环已经完整：任务、双图、统一工具、LangGraph Agent Engine、Goals/Planner/Worker/Main Agent、Finding/证据/复测、报告/归档、Vue UI 都能实际运行。

本轮审计发现并修复了 5 个明确遗漏：

1. 缺少 Agent 可用的内部图谱工具（资产查询、资产写入、Fact 查询/写入）。
2. Finding 没有按 `vulnclass + name + asset_ids` 去重。
3. MCP 只有 `tools/list` 缓存，不能执行 `tools/call`。
4. 任务状态变化没有通知。
5. Vue UI 发现项不能查看证据和复测记录。

仍属于“部分实现”的主要是：

- 任务停止是协作式停止，不能强制 kill 已运行的工具进程。
- LangGraph 仍是请求内执行，没有常驻队列/重启恢复。
- Worker 之间共享依靠双图上下文，没有独立 Worker trace 检索。
- LLM Pool 仍是单 Provider 配置，没有多 Profile 健康检查/轮换。
- Stage 10 的模型配置是只读展示，不能在线修改 Provider。
- 真实扫描工具链仍未接入。

---

## 1. 阶段 1：项目基础与任务管理

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| Python 项目结构/依赖/配置 | ✅ | `pentora/`, `requirements.txt`, `config.json` |
| 数据库连接/迁移/初始化 | ✅ | 迁移 1–29 |
| 服务端基础接口 | ✅ | FastAPI，`/api/*`、`/docs` |
| Task 创建/启动/暂停/恢复/停止 | ✅ | `tasks.routes` + `TaskService` |
| 任务范围与环境配置 | ✅ | `task_scope`, `task_environments` |
| 结构化日志/异常/测试 | ✅ | logging、FastAPI handlers、pytest |
| 阶段验收 | ✅ | 通过测试和 API smoke |

---

## 2. 阶段 2：Asset Graph

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| Asset 实体与类型 | ✅ | root_domain/subdomain/ip/cidr/service/url/endpoint/app |
| 公共字段/类型字段 | ✅ | `assets`, `asset_api_fields` |
| 资产关系 | ✅ | `asset_relations`、上下游 API |
| 新增/查询/更新/去重/归属 | ✅ | `AssetStore` |
| 来源/发现时间/任务关联 | ✅ | `task_asset_links`, `source_node_id` |
| 公司与任务范围 | ✅ | `company_scope`, `task_scope` |
| 阶段验收 | ✅ | 通过测试 |

---

## 3. 阶段 3：Exploration Graph

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| Exploration 生命周期 | ✅ | `explorations` |
| Nodes/Edges/Anchors | ✅ | 三张表与 API |
| Goal/Intent/Activity/Fact/Finding | ✅ | 节点类型和状态 |
| 与 Task 关联 | ✅ | `tasks.exploration_id` |
| 与 Asset 关联 | ✅ | `exploration_anchors` |
| 节点状态/执行结果/证据引用 | ✅ | state、payload、`exploration_evidence_refs` |
| 查询与状态更新 | ✅ | graph/node/edge API |
| 阶段验收 | ✅ | 通过测试 |

---

## 4. 阶段 4：信息收集与统一工具

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| Tool 定义/注册/发现/生命周期 | ✅ | `TOOLS`、`tools` 表、启停 API |
| 输入输出 Schema/校验 | ✅ | Pydantic + `output_schema` |
| 适配器和统一格式 | ✅ | `ToolAdapter`、`ToolExecutor` |
| 系统内部数据查询/资产写入/探索记录工具 | ✅ **本轮补齐** | `list_assets`, `insert_assets`, `list_facts`, `record_fact` |
| 授权目标导入/范围匹配 | ✅ | `targets/import`, `governance/access` |
| 基础信息收集接口 | ✅ | DNS/HTTP/TCP/安全头/目录检查 |
| DNS/HTTP/靶场清单 | ✅ | `dns_lookup`, `http_probe`, `lab_inventory` |
| 资产去重/补充/关系 | ✅ | `AssetStore` |
| Activity/Fact/原始结果引用 | ✅ | `tool_usage`, activity, fact |
| 阶段验收 | ✅ | 通过测试；新增内部工具测试 |

**本轮新增**

- `pentora/tools/internal.py`：
  - `list_assets`
  - `insert_assets`
  - `list_facts`
  - `record_fact`
- `pentora/tools/runtime.py`：工具运行时上下文（DB、task、exploration、company、intent、actor）
- `ToolExecutor` 在工具线程中注入运行时上下文。

这些工具让 Worker 能共享当前任务的资产和 Fact，而不是各自只能看到自己的局部状态。

---

## 5. 阶段 5：执行安全控制与审计

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| 任务授权范围校验 | ✅ | `evaluate_targets` |
| 工具级权限/allowlist | ✅ | `PENTORA_TOOL_ALLOWLIST` |
| 参数与目标校验 | ✅ | Pydantic + targets |
| 执行前策略检查 | ✅ | `ToolPolicy` |
| 人工确认接口 | 🟡 | `task_target_approvals` / target gate；没有通用工具审批队列 |
| 并发/速率/时长 | ✅ | 并发、rate、timeout |
| 任务取消/工具中止/超时 | 🟡 | 任务状态停止 + 写回检查；工具线程不能强制 kill |
| 工具调用审计 | ✅ | `tool_usage` 全状态 |
| 流量记录/证据保存 | ✅ | 快照 API + Finding 绑定 |
| 本地实验环境隔离配置 | ✅ | `task_environments`, lab 检查 |
| 阶段验收 | ✅/🟡 | 范围/策略/审计通过；强制中止仍为协作式 |

---

## 6. 阶段 6：Agent Engine

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| Engine 生命周期 | ✅ | `agent_runs` |
| Planner 调度循环 | ✅ | LangGraph `run_graph` |
| Intent 创建/领取/状态/回写 | ✅ | `AgentStore` + Worker |
| 多 Worker 注册/并发/收集 | ✅ | ThreadPool + `Worker` |
| 事件发布/订阅/监听 | ✅ | `AgentEventBus` + `agent_events` |
| 状态变化触发重新规划 | 🟡 | 每轮 `execute → evaluate → plan`；不是独立事件驱动 daemon |
| Intent 依赖 | ✅ | `depends_on` |
| 超时/异常/取消/重试 | ✅ | Worker retry + timeout |
| 暂停/恢复/停止/收敛 | ✅ | LangGraph evaluate + task status |
| 日志/可观测性 | ✅ | runs、events、status |
| 阶段验收 | ✅ | 通过测试和实际 `/agents/run` smoke |

**本轮相关变化**

- Agent Engine 已切换为 LangGraph `StateGraph`：
  - `round_graph`: `prepare → goals → plan → execute`
  - `run_graph`: `prepare → goals → plan → execute → evaluate → plan|END`
- 测试：`tests/test_langgraph_engine.py`

---

## 7. 阶段 7：核心 Agent

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| Goals 结构化目标 | ✅ | GoalAgent + 约束 |
| Planner 生成 Intent | ✅ | 规则/LLM 策略 |
| Worker 执行并写回 | ✅ | `ToolExecutor` + pipeline |
| 每次工具调用经过安全控制 | ✅ | 统一入口 |
| Planner 读取 Worker 结果继续规划 | ✅ | LangGraph evaluate/round |
| Main Agent | ✅ | `POST /agents/message` |
| Context | ✅ | task/goal/fact/intent/assets/scope/skills |
| 阶段验收 | ✅ | 通过测试 |

---

## 8. 阶段 8：安全检测与受控验证

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| 安全检查类型/结果 Schema | ✅ | `web_security_headers`, `service_baseline`, `lab_vulnerability_case` |
| 服务配置/基线检查 | ✅ | TCP baseline |
| Web 基础检查 | ✅ | 安全头/目录/调试检查 |
| 本地靶场漏洞用例 | ✅ | 三类受控用例 |
| 候选证据/结构化表达 | ✅ | evidence/trigger/confidence |
| 隔离环境受控验证 | ✅ | lab 环境检查 |
| 检查结果去重 | ✅ **本轮补齐** | `vulnclass + name + asset_ids` 去重合并 |
| 置信度/状态管理 | ✅ | status/verification_status/confidence |
| 与 Asset/Intent/Activity/Fact 关联 | ✅ | anchors/edges/activity/tool_usage |
| 不把单一提示当确认漏洞 | ✅ | 默认 `unconfirmed` |
| 不确定状态保留 | ✅ | `inconclusive`/`unconfirmed` |
| 阶段验收 | ✅ | 通过测试；新增重复扫描去重测试 |

---

## 9. 阶段 9：协作增强与结果交付

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| 多 Worker 信息共享 | 🟡 | 共享双图 + 新增 `list_assets`/`list_facts`；没有独立 worker trace 检索 |
| 多轮规划/依赖 | ✅ | LangGraph + `depends_on` |
| MCP 接入/服务端工具扩展 | ✅ **本轮补齐执行** | `mcp_call` 真正调用 `tools/call`；仍是通用代理，不是每工具动态注册 |
| Skills | ✅ | DB + 提示词上下文 |
| Side Question | ✅ | `side_questions` |
| LLM Pool | 🟡 | `LLMPool` 支持列表/失败切换；当前配置仍单 Provider |
| LLM Recorder | ✅ | `llm_calls` |
| Asset Enrichment | ✅ | 异步任务 |
| Finding 生命周期 | ✅ | 状态/验证/复测 |
| Retester | ✅ | `finding_retests` |
| Evidence/报告/归档 | ✅ | 快照、Markdown、archive snapshot |
| 任务/发现项通知 | ✅ **本轮补齐任务通知** | task_status、finding、report、archive、retest |
| 阶段验收 | ✅/🟡 | 闭环通过；MCP/LLM Pool 仍为简化版 |

**本轮新增**

- `mcp_call` / `mcp_list_tools` 工具，经 `ToolExecutor` 调用本地 MCP `tools/call`。
- 任务 control 写 `task_status` 通知。
- Finding 证据/复测在 Vue UI 可查看（“详情”按钮）。

---

## 10. 阶段 10：前端与平台

| 检查项 | 状态 | 说明 |
| --- | --- | --- |
| Web 前端与接口 | ✅ | Vue 2.7 + Vite，`/ui/` |
| 任务创建/范围/控制 | ✅ | 新建、启动/暂停/恢复/停止 |
| Agent 状态/事件时间线 | ✅ | 概览、事件、运行记录 |
| Asset Graph 可视化 | ✅ | SVG 资产图 |
| Exploration Graph 可视化 | ✅ | SVG 探索图 |
| 工具记录/审计展示 | ✅ | 工具目录 + tool_usage |
| 发现项/证据/复核展示 | ✅ **本轮补齐详情** | Finding 详情含 evidence/retests JSON |
| 报告查看/导出 | ✅ | Markdown 查看 + 下载 |
| 模型/工具/系统配置管理 | 🟡 | 工具启停、Skills/MCP；模型只读 |
| 部署脚本/文档 | ✅ | `scripts/dev-up.sh`, README |
| 阶段验收 | ✅ | UI 实际操作路径已存在；模型在线编辑未做 |

---

## 11. 实际运行验证

本轮重启数据库和服务后执行：

```text
health 200
新增内部工具: list_assets / mcp_call / mcp_list_tools / record_fact
创建 task 4
启动任务 200
导入 URL 目标 200
关联 URL 资产 200
POST /agents/run -> 200
run state = done
round 1: 1 个 Intent，worker done / http_probe
status: intents 1 / done 1 / facts 2 / task assets 2
通知: task_status
```

Vue UI 验证：

```text
/ui/?tab=findings
发现项表格显示 3 项，操作列包含：确认/误报/不确定/复测/证据/详情
```

测试：

```text
45 passed
```

---

## 12. 仍存在的遗漏与优先级

### P0

1. **真实扫描工具链**：nmap/httpx/nuclei/ffuf/katana/sqlmap 尚未接入。
2. **强制中止**：工具线程超时/任务停止不能 kill 已启动进程。
3. **后台 Engine**：LangGraph 仍在 HTTP 请求内运行，不是常驻队列。
4. **认证**：没有单管理员登录（ARTEX 也没有用户管理，但单管理员认证仍缺）。

### P1

5. **Worker trace 共享**：目前只有共享 Fact/Asset，没有执行轨迹检索。
6. **LLM Profile 池**：单 Provider 配置，缺健康检查/任务级链/Worker 轮换。
7. **工具审批中心**：只有 target gate，没有通用工具调用审批队列。
8. **模型在线配置**：UI 只读展示 LLM。
9. **完整证据捕获**：没有 MITM/浏览器流量捕获，只有证据 API。
10. **真实安全检查覆盖**：当前仅安全头/目录/调试页面等轻量检查。

### P2

11. Coverage ledger、hint/digest、RSI、Chat、通知渠道、Gophish 等 ARTEX 高级能力。
12. 多页 UI、i18n、可访问性、报告 PDF/HTML 导出。
13. 工具链容器化、egress guard、Agent 隔离。

---

## 13. 结论

- **Stage 1–3、7、8：完整可用。**
- **Stage 4、6：核心闭环完整，真实工具/后台化仍是增强项。**
- **Stage 5、9、10：主要验收通过，但存在明确的“简化版”边界。**
- **对当前“本地授权实验原型”目标：1–10 阶段闭环已具备。**
- **对 ARTEX 等价目标：仍需按 `ARTEX_EQUIVALENCE_ROADMAP.md` 推进真实工具、证据、后台 Engine、LLM Pool 和认证。**
