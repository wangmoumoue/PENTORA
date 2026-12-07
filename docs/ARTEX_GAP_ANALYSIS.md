# ARTEX 源码与 PENTORA 原型差距分析

> 对比基线：
>
> - ARTEX：`BaaRai/ARTEX`，commit `16d3a3f59d3912e49e3f1a08498ea0c6895d5e03`
> - PENTORA：当前工作区，迁移版本 `29`，测试 `42 passed`
>
> 本文只比较“能力与实现程度”，不比较代码质量或安全审计结论。ARTEX 是成熟的自托管平台，PENTORA 是 Python 版的可运行原型；两者目标相近，但工程阶段不同。

> 聚焦“自主渗透测试 Agent 核心执行链（不含会话与任务管理）”的版本见 [CORE_AGENT_CHAIN_GAP_ANALYSIS.md](CORE_AGENT_CHAIN_GAP_ANALYSIS.md)。

---

## 1. 结论摘要

PENTORA 已经完成“执行顺序 1–10”定义的**本地授权实验原型闭环**：

```text
任务/环境
→ 授权范围
→ Asset Graph
→ Exploration Graph
→ 统一工具执行
→ Planner / Worker / Engine
→ Finding / 证据 / 复测
→ 报告 / 归档
→ Vue 2 Web UI
```

但如果目标是 **ARTEX feature parity**，当前差距仍然很大，主要集中在：

1. **真实工具链**：ARTEX 镜像内置 nmap、nuclei、httpx、katana、ffuf、dalfox、sqlmap、ripgrep、curl、Ghidra 等；PENTORA 有 14 个内置工具，但仍是基础工具，没有真实扫描器。
2. **证据链**：ARTEX 有记录型 MITM 代理、浏览器扩展、流量重放、POE 验证和加密证据；PENTORA 只有证据快照 API 与 Finding 绑定。
3. **Agent 平台**：ARTEX 有事件驱动 Engine、持久 todolist、Worker trace 检索、Agent 配置/提示词/可见性、预算与噪声治理；PENTORA 已用 LangGraph 编排 Planner/Worker 循环，但仍是请求内调度。
4. **LLM 平台**：ARTEX 支持多 Provider、Profile 健康检查、任务级 profile chain、Worker 轮换和 token/cost 记账；PENTORA 目前实际是单 DeepSeek Provider。
5. **Skills/MCP**：ARTEX 有 12 个 `SKILL.md` 技能包和完整 MCP 工具接入；PENTORA 的 Skills 是提示词知识，MCP 已有通用 `tools/call` 代理，但没有按工具动态注册和 Schema 展开。
6. **平台化**：ARTEX 有登录/Setup Token、CSRF、CORS、Agent 隔离、egress guard、通知渠道、RSI 等；PENTORA 没有认证与多租户。

更准确的定位是：

> **PENTORA 是一个可运行、可演示的自主渗透测试垂直切片；ARTEX 是覆盖工具、证据、Agent 平台和运维安全的产品级系统。**

---

## 2. 规模与架构对比

| 维度 | ARTEX | PENTORA |
| --- | --- | --- |
| 后端语言 | Go | Python 3.12 |
| Web 框架 | 标准库 HTTP + 自研 server | FastAPI |
| 前端 | Next.js / React | Vue 2.7 + Vite |
| 数据库 | PostgreSQL | PostgreSQL |
| 部署 | 单 Go 二进制 + 内嵌 Next.js UI + Docker | Python 进程 + Vue 构建产物 + Docker PostgreSQL |
| 应用表数量 | **68**（`db/schema.sql` + `db/migrations/`） | **45**（不含 `schema_migrations`） |
| 与 ARTEX 同名/同义表 | — | **28** |
| ARTEX 有、PENTORA 无的表 | **40** | — |
| PENTORA 额外表 | — | **17** |
| Agent 相关 Go/Python 文件 | 约 180 个 Go 文件 | 约 31 个 Python 文件 |
| 工具实现 | 33 个 tool 相关 Go 文件 + 外部扫描器 | 14 个工具适配器，无外部扫描器 |
| 前端页面 | 约 20 个功能页 | 8 个任务内标签页 |
| 认证 | Setup Token、JWT、密码、CSRF/CORS | 无 |
| 测试 | 大量 Go 单元/集成测试 | 42 个 pytest |

> 表数量不是能力评分，只用于说明当前 PENTORA 仍是简化数据模型。

---

## 3. 执行顺序 1–10 阶段对照

| 阶段 | ARTEX 对应实现 | PENTORA 当前状态 | 差距判断 |
| --- | --- | --- | --- |
| 1. 任务与环境 | 任务、分类、模板、关系、归档、公司、凭据 | 任务、环境、范围、分类、模板、关系、归档 | 🟡 基本覆盖，缺凭据/公司级权限 |
| 2. Asset Graph | 全局资产图、公司范围、覆盖账本、资产拦截规则 | 资产图、公司范围、任务资产关联、资产补充 | 🟡 缺 coverage ledger、资产拦截、ScopeSentry |
| 3. Exploration Graph | goal/intent/fact/finding/hint/digest、锚点、血缘 | goal/intent/fact/finding、锚点、边、依赖 | 🟡 缺 hint/digest、goal proof、coverage 联动 |
| 4. 信息收集与工具 | 真实扫描器 + Bash/HTTP/浏览器/文件工具 | DNS、HTTP、TCP、安全头、目录/调试检查、清单归一化 | 🔴 工具覆盖面差距最大 |
| 5. 执行安全 | argv 审批、拦截队列、预算、噪声治理、隔离、egress guard | allowlist、范围、target gate、限流、并发、超时、审计 | 🟡 有基础，缺审批队列/预算/隔离 |
| 6. Agent Engine | 事件驱动、debounce、持久 todolist、worker traces、scheduler | LangGraph StateGraph、请求内多轮循环、依赖、心跳、重试、事件 | 🟡 能跑通，缺常驻/分布式/预算 |
| 7. 核心 Agent | planner/worker/mainagent/retester/pentest/auto、可配置 prompts | goals/planner/worker/main/retester | 🟡 角色少，prompts 固定 |
| 8. 安全检测与验证 | POE、证据、traffic replay、retest loop、批量状态 | 候选 Finding、confidence、trigger、验证、lab retest | 🟡 有闭环，检测面窄 |
| 9. 协作与交付 | LLM pool、skills、MCP、报告、加密归档、通知、RSI | LLM recorder、提示词 Skills、MCP 发现与通用 call、报告、快照归档、通知 | 🟡 多数为轻量版 |
| 10. 前端与平台 | 多页 Next.js UI、认证、聊天、流量、LLM 管理 | Vue 2 单页任务控制台、8 个标签页 | 🟡 可用，非平台级 |

图例：✅ 覆盖；🟡 部分覆盖/简化版；🔴 明显缺失。

---

## 4. 关键差距详解

### 4.1 Engine 与 Agent 运行时

**ARTEX**

- 事件驱动：图变更触发 debounce，再唤醒 Planner。
- 持久 todolist：攻击链跨轮次保留，前置条件满足才派发下一步。
- Worker 可以搜索其他 Worker 的 execution trace，复用未正式成为 Fact 的观察。
- 任务预算：token/turn 级预算、wrap-up reserve、重启后恢复 spend。
- Scheduler、target pins、lease/heartbeat、取消原因、超时策略。
- 多 Worker 并发，Planner 在无新方向时可以 0 派发并收敛。
- Agent 隔离、非 root 执行、文件系统隔离、egress guard。

**PENTORA**

- `AgentEngine` 使用 LangGraph `StateGraph` 编排 `prepare → goals → plan → execute → evaluate`，但仍在 HTTP 请求内运行；支持 `depends_on`、心跳、过期回收和有限重试。
- 有 `agent_runs`、`agent_events`，但没有常驻 daemon、任务队列和独立调度器。
- 没有 token/turn 预算，没有 todolist 持久化，没有 Worker trace 检索，没有目标 pin/豁免日志。
- 工具超时是线程超时 + 写回状态检查，无法真正 kill 正在运行的工具进程。

**缺什么**

- 后台 Engine 服务与任务队列。
- 持久 todolist / attack chain 前置条件模型。
- Worker trace 存储与跨 Worker 检索。
- 预算、wrap-up、取消原因和调度状态表。
- 进程级隔离与强制终止。

### 4.2 工具链

**ARTEX**

- 镜像内置：`nmap`、`nuclei`、`httpx`、`katana`、`ffuf`、`dalfox`、`sqlmap`、`ripgrep`、`curl`、`npm` 等。
- 提供 Bash、HTTP、浏览器、文件读写、Ghidra、BBOT、ScopeSentry、知识检索等工具。
- 工具有参数 Schema、默认值、按 Agent 绑定、DB 覆盖描述/Schema。
- 工具调用经过 argv 规则、审批队列、噪声治理、scope/target gate、隔离和审计。

**PENTORA**

当前 14 个工具：

```text
sha256_text, sha256_text_process
dns_lookup, http_probe, lab_inventory
web_security_headers, service_baseline, lab_vulnerability_case
list_assets, insert_assets, list_facts, record_fact
mcp_list_tools, mcp_call
```

其中：

- `dns_lookup` / `http_probe` / `web_security_headers` / `service_baseline` 是真实网络调用。
- `lab_vulnerability_case` 是真实 HTTP 检查，但只覆盖三类只读用例。
- `lab_inventory` 只是对调用方传入的清单做归一化，不是实时采集器。
- 没有 nmap/nuclei/httpx/katana/ffuf/sqlmap 等真实扫描工具。
- 没有容器化执行、资源配额、工具级网络隔离。

**缺什么**

- 真实扫描器适配器与输出解析 Schema。
- 容器/沙箱执行与资源限制。
- 工具级权限、审批、argv 规则。
- 完整 HTTP 请求/响应捕获。
- 外部工具版本与健康检查。

### 4.3 Skills

**ARTEX**

- `skills/` 下有 12 个实际技能目录，例如 `api-recon`、`api-security`、`bbot-recon`、`codeaudit`、`ghidra`、`patch-diff`、`playwright-cli`、`rea` 等。
- 每个技能有 `SKILL.md`，部分有 `reference.md`。
- Skills 有使用记录、Agent 可见性、工具绑定、Workspace 概念。

**PENTORA**

- `skills` 表 + CRUD API。
- 启用中的 Skills 只进入 Planner/Main Agent 的提示词上下文。
- 没有技能包目录、版本、Manifest、工具绑定、权限、可见性或执行步骤。
- 更接近“可复用提示词片段”，不是可执行技能系统。

**缺什么**

- `skills/<key>/SKILL.md` 文件布局与加载器。
- 技能与工具、权限、输出 Schema 的绑定。
- 技能选择/检索/排序。
- 技能级测试与使用效果记录。

### 4.4 MCP

**ARTEX**

- MCP servers 表与工具缓存。
- 支持 Streamable HTTP / legacy SSE，远程 MCP 认证。
- 实际把 MCP 工具接入 Agent 工具集合并执行。
- 有 MCP 工具 Schema、权限与调用审计。

**PENTORA**

- `mcp_servers`、`mcp_tools_cache`。
- 支持本地 `127.0.0.1/localhost` 的 `tools/list` 发现、缓存和通用 `mcp_call`（`tools/call`）。
- 没有 `initialize` 生命周期、按工具动态注册到 `ToolExecutor`、独立工具 Schema 和细粒度权限。
- 当前是“可发现、可通过通用代理执行”，不是完整的动态 MCP 工具集。

**缺什么**

- MCP `initialize` 生命周期与按工具动态注册。
- 动态工具描述符与 Schema 适配。
- MCP 调用的 scope/审批/超时/审计。
- 远程 MCP 与认证。

### 4.5 LLM Pool 与模型治理

**ARTEX**

- Anthropic、OpenAI、OpenAI-compatible relay、Ollama、Bedrock。
- `llm_profiles`、`llm_profile_health`、`task_llm_profiles`。
- 任务级 profile chain、失败切换、Worker 多 Profile 轮换。
- `llm_usage` 记录 token/cache/cost。
- 模型调用记录页面。
- 预算与上下文压缩。

**PENTORA**

- 实际配置单个 DeepSeek OpenAI-compatible Provider。
- `LLMPool` 类支持列表和失败切换，但配置层只有一个 profile。
- `llm_calls` 只记录用途、模型、状态、延迟、错误；没有 token/cost。
- 没有 Profile 健康检查、任务级 profile 绑定、Worker 轮换、预算。
- Goals/Planner/Worker/Main Agent 都有真实 LLM 调用；失败时回退规则策略。

**缺什么**

- 多 Provider/Profile 配置与加密密钥管理。
- 健康检查、失败切换、任务级链和轮换。
- token/cost 记账与预算。
- 上下文压缩、模型能力路由。
- 完整调用审计（不泄露密钥）。

### 4.6 证据、Finding 与复测

**ARTEX**

- 记录型 MITM 代理（`:8788`）和生成的 CA，Bash/HTTP 工具调用全程留痕。
- 浏览器扩展捕获登录后的真实请求/响应。
- `traffic_evidence_snapshots` + `finding_traffic_bindings`。
- Finding 有 POE level、verification status、verification note、report state、counterevidence、confidence rationale。
- 证据引用做 verbatim quote 校验；gzip/deflate 解码。
- Traffic replay；Finding 批量状态更新。
- `retester` 可重跑并自动置为 Fixed，保留原证据/报告。
- 证据加密存储。

**PENTORA**

- `traffic_evidence_snapshots`、`task_evidence_snapshots`、`finding_traffic_bindings`。
- Finding 有 status、confidence、trigger、verification_status、verification_note。
- `lab_vulnerability_case` 生成候选 Finding；默认 `unconfirmed`，不会自动确认。
- Retester 仅针对 URL 资产/证据 URL 重跑三类 lab case。
- 没有 MITM 代理、浏览器扩展、流量重放、POE、verbatim quote 校验、加密证据。
- 证据绑定靠人工输入 snapshot ID，UI 没有选择器。

**缺什么**

- HTTP 代理/流量采集或可插拔 capture。
- 请求/响应原文与 Finding 的强绑定。
- POE 与证据引用校验。
- 流量重放。
- 复测条件/版本对比与自动状态迁移。
- 证据加密与访问控制。

### 4.7 安全治理

**ARTEX**

- Setup Token、JWT、密码、CSRF、CORS、认证 epoch。
- 每次工具调用可配置人工审批，支持 string/regex/argv prefix 规则。
- Approval records 标记 human/rule/model/system。
- 任务/Intent 预算，噪声治理 profile，untrusted-output boundary。
- Agent 非 root、文件权限隔离、egress guard、Docker Desktop 隔离自检。
- Target pins、豁免日志、Asset intercept rules。
- 任务凭据存储。

**PENTORA**

- ToolPolicy：allowlist、rate limit、max concurrency、timeout、require running。
- Scope 校验、target_gate + `task_target_approvals`。
- `tool_usage` 审计：running/success/error/rejected/rate_limited/blocked/timeout。
- 无认证、无 RBAC、无 CSRF/CORS 配置、无审批队列、无预算、无噪声治理、无 untrusted boundary、无 Agent 隔离、无 egress guard。
- 工具在 Python 进程内执行，HTTP/DNS 工具没有独立沙箱。

**缺什么**

- 登录/Setup Token/JWT/RBAC/多租户。
- 工具审批队列与 argv/regex 规则。
- 预算和 wrap-up。
- 噪声治理。
- Prompt injection 边界。
- Agent 进程隔离与 egress guard。
- 凭据加密存储。

### 4.8 Web UI 与平台功能

**ARTEX**

约 20 个页面：

```text
dashboard, tasks, findings, assets, traffic, chat, workspace,
function/llm-records, function/sync, function/browser, function/commands,
system/agents, system/llm, system/mcp, system/skills, system/tools,
system/intercept, system/notify, system/logs, system/settings,
login, setup
```

- 登录/Setup、公司切换、主题、i18n。
- 会话/聊天、Side Question workspace、Traffic 查看、Finding retest 面板、Agent 管理、LLM 管理、MCP 管理、Skills 管理、工具管理、拦截审批、日志。
- 大型图组件、表格分页、Markdown 渲染。

**PENTORA**

Vue 2 单页任务控制台，8 个标签：

```text
概览 / 资产 / 探索图 / 发现项 / 工具与审计 / 报告 / 归档 / 配置
```

- 任务创建与生命周期、Agent 按钮、资产/探索 SVG 图、Finding 验证/复测、报告、归档、Skills/MCP 注册、LLM 调用记录。
- 无登录、无公司切换、无聊天/会话、无 Traffic 页面、无 Approval 页面、无 Agent 管理、无多页导航、无 i18n。

**缺什么**

- 认证与权限、公司/多租户切换。
- 对话/聊天与 Side Question 独立工作区。
- Traffic 查看与重放。
- Agent/Profile/Prompt 管理。
- 审批中心。
- 通知渠道管理。
- 日志与系统配置页面。
- 浏览器级 E2E、可访问性与国际化。

### 4.9 数据模型差距

ARTEX 在 `db/schema.sql` 与 `db/migrations/` 中合计 68 张表，PENTORA 有 45 张应用表；共享 28 张，ARTEX 独有 40 张，PENTORA 额外 17 张。

**ARTEX 独有、PENTORA 缺失的表**

| 领域 | ARTEX 表 | PENTORA 对应/缺失 |
| --- | --- | --- |
| Agent 配置 | `agents`、`agent_prompts`、`agent_prompt_vars`、`agent_visibility`、`agent_skill_visibility`、`agent_triggers` | 无；角色和提示词硬编码 |
| LLM | `llm_profiles`、`llm_profile_health`、`task_llm_profiles`、`llm_usage`、`llm_records`、`llm_context` | 无 Profile；`llm_calls` 仅记录基础调用 |
| 覆盖账本 | `coverage_ledger`、`coverage_ledger_history` | 无；临时统计 |
| 拦截审批 | `intercept_rules`、`intercept_pending`、`asset_intercept_rules`、`task_intercept_rules` | 无；只有 target approvals |
| 会话/聊天 | `conversations`、`conversation_activities` | 无；只有 `main_sessions` |
| Side Question | `side_question_sessions`、`side_question_requests` | 简化 `side_questions` |
| 凭据 | `task_credentials` | 无 |
| 目标 pin/豁免 | `target_pins`、`target_gate_exemption_log` | 无；只有 `task_target_approvals` |
| 通知 | `notification_channels`、`notification_deliveries`、`notification_events` | 简化 `notifications` |
| 流量改写/拦截 | `traffic_rewrite_rules`、`traffic_tamper_hooks`、`traffic_tamper_hook_versions` | 无 |
| Chat Bridge | `chat_bridges`、`chat_bridge_chats`、`chat_bridge_approvals` | 无 |
| RSI | `rsi_lessons`、`rsi_lesson_evidence`、`rsi_lesson_usage` | 无 |
| 调度/进度 | `scheduler_state`、`planner_progress`、`activity_outbox` | 无；请求内调度，无持久 todolist |

**PENTORA 额外表**

```text
agent_events, agent_runs, asset_api_fields, asset_enrichment_jobs,
asset_relations, evidence_reviews, exploration_evidence_refs, llm_calls,
notifications, side_questions, skills, task_activity, task_archive_snapshots,
task_environments, task_evidence_snapshots, task_reports, task_target_approvals
```

这些是 PENTORA 为当前原型增加的简化实现，不代表与 ARTEX 等价。

---

## 5. 当前原型已经具备什么

以下不是接口占位，而是实际实现并跑通过的能力：

- 任务、环境、范围、分类、模板、关系。
- Asset Graph：域名/IP/CIDR/URL/Service/Endpoint 资产、关系、公司范围归属。
- Exploration Graph：goal/intent/fact/finding、锚点、边、依赖、claim/心跳。
- 统一 ToolExecutor：范围、allowlist、限流、并发、超时、target gate、审计。
- Goals、Planner、Worker、Main Agent、Retester。
- 真实 DeepSeek 调用；规则 fallback。
- 真实 DNS/HTTP/TCP 检查；安全响应头、目录列表、调试页面候选 Finding。
- Finding 确认/误报/不确定/复测、证据绑定。
- 报告、归档、通知、Skills CRUD、LLM 调用记录。
- 独立 Vue 2 + Vite 前端；FastAPI 服务 `frontend/dist`。
- 42 个 pytest；Vue 生产构建与 Headless Chrome 渲染验证。

---

## 6. 还缺什么：按优先级

### P0：让原型更接近“真实可用”

1. **真实工具适配器**
   - nmap / httpx / nuclei / ffuf / katana 等。
   - 统一输出 Schema、错误处理、超时、速率。
2. **容器化/沙箱执行**
   - 工具进程隔离、资源限制、只读文件系统、网络 egress 控制。
3. **MCP 执行层**
   - `initialize`、按工具动态注册与 Schema 展开；通用 `tools/call` 已具备。
4. **认证与最小权限**
   - Setup Token、JWT、用户/公司隔离；至少避免本机任意人访问 `/ui/`。
5. **完整证据捕获**
   - HTTP 请求/响应快照、Finding 绑定、UI 证据选择器。
6. **后台 Engine**
   - 常驻任务队列、取消/暂停、重启恢复。

### P1：让结果更可信

7. LLM Profile 池、健康检查、任务级 profile chain、token/cost 记账。
8. 工具审批队列与 argv/regex 规则。
9. POE/证据引用校验，Finding bulk status。
10. 复测条件、自动 Fixed 状态、流量重放。
11. Coverage ledger 与覆盖可视化的精确分母。
12. Agent prompts/visibility 配置化；Skills 包化。

### P2：平台化与差异化

13. 会话/聊天、Side Question 工作区。
14. 通知渠道（Webhook/邮件等）与投递记录。
15. RSI 教训、知识库、Workspace。
16. ScopeSentry/BBOT 同步、Ghidra、浏览器扩展、共享浏览器。
17. 报告 PDF/HTML 导出、归档加密与恢复。
18. Next.js/React 或 Vue 3 前端、多页导航、i18n、可访问性。

---

## 7. 不建议的表述

当前项目**不建议**对外表述为：

- “ARTEX 的 Python 等价实现”
- “完整自主渗透测试平台”
- “已支持 MCP 工具执行”
- “已支持真实扫描器工具链”
- “生产可用的多租户平台”

更准确的说法是：

> **PENTORA 是一个 Python 版自主渗透测试 Agent 原型，覆盖任务、双图、工具执行、Agent 调度、候选 Finding、受控验证、报告和 Web UI；真实工具链、证据捕获、MCP 执行、认证与生产隔离仍在建设中。**

---

## 8. 建议的下一阶段路线

```text
Sprint A：真实工具 + 沙箱
  nmap/httpx/nuclei 适配器
  容器执行器
  工具输出 Schema
  超时/取消/资源限制

Sprint B：证据链
  HTTP capture
  请求/响应快照
  Finding 绑定 UI
  POE 校验
  流量重放

Sprint C：Agent 平台
  后台 Engine + 队列
  todolist/attack chain
  worker traces
  LLM profiles / budgets

Sprint D：安全与平台
  认证/RBAC
  审批队列
  egress guard
  通知渠道
  归档加密
```

---

## 9. 核对依据

- ARTEX README、`db/schema.sql`、`agent/`、`server/`、`skills/`、`web/src/app/`。
- PENTORA `pentora/`、`frontend/`、`tests/`、`README.md`。
- PENTORA 开发库 `pg_tables` 表清单。
- PENTORA 全量测试：`42 passed`。
- PENTORA 迁移版本：`29`。
- PENTORA 实际运行：`http://127.0.0.1:8787/ui/`。

> 说明：ARTEX 的部分能力可能分布在未逐一展开的 Go 包或前端组件中；本分析以公开源码结构和 README 能力说明为依据，重点在于给出 PENTORA 的工程差距，而不是逐行审计 ARTEX。
