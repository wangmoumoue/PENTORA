# PENTORA → ARTEX 等价实现路线图

> 目标：在保留 PENTORA 现有 Python 技术栈和已有原型资产的前提下，把当前“可运行垂直切片”逐步推进到与 ARTEX 功能等价的自主渗透测试平台。
>
> 等价指**核心工作流、能力边界和平台行为等价**，不要求逐行复刻 Go/Next.js 源码。
>
> 参考基线：ARTEX `16d3a3f59d3912e49e3f1a08498ea0c6895d5e03`。

---

## 0. 先确认：ARTEX 没有用户管理

核对 ARTEX 源码后的结论：

- ARTEX **没有** `users`、`roles`、`user_sessions` 之类的多用户表。
- ARTEX 是**单管理员实例**：
  - 首次启动打印一次性 Setup Token；
  - `/setup` 设置管理员密码；
  - 密码哈希存在 `settings` 的 `auth.password_hash`；
  - 登录后签发 JWT，subject 固定为 `ARTEX`；
  - 支持修改密码、登出、密码版本失效；
  - 前端 `AccountSwitcher users={[currentUser]}` 只是单用户展示，不是账号切换系统。
- ARTEX 有 `companies`，但它是**资产范围/租户维度**，不是登录用户或 RBAC。

因此本路线图明确：

> **不做用户管理、角色权限、团队协作账号、多租户登录。**
>
> **要做单管理员认证**：Setup Token、管理员密码、JWT、修改密码、CSRF/CORS。
>
> **保留 companies 作为资产范围维度**，不把它升级成用户体系。

这样可以与 ARTEX 对齐，同时避免引入 ARTEX 本身没有的复杂度。

---

## 1. 目标分层

把“ARTEX 等价”拆成三层，避免一次性追求全部功能：

### L1：核心工作流等价

```text
单管理员登录
→ 创建授权任务
→ 配置范围/环境
→ 真实工具执行
→ 双图写回
→ 证据绑定
→ Finding 验证/复测
→ 报告/归档
```

### L2：Agent 平台等价

```text
事件驱动 Engine
→ 持久 todolist
→ Worker traces
→ 多 LLM Profile
→ 审批/预算/噪声治理
→ Agent 配置与 Skills/MCP
```

### L3：平台运维等价

```text
多页 UI
→ 登录/Setup
→ Traffic/Approval/Chat 页面
→ 通知渠道
→ 加密归档
→ Docker/CI/升级/备份
```

优先级：**L1 → L2 → L3**。L1 不做完，不进入复杂的 RSI、Ghidra、Browser 等差异化能力。

---

## 2. 当前基线

已经具备、应尽量复用：

| 资产 | 位置 | 复用方式 |
| --- | --- | --- |
| 任务/环境/范围 | `pentora/tasks/`, `pentora/governance/` | 保留，补认证与预算 |
| Asset Graph | `pentora/graphs/asset/` | 保留，补 coverage ledger |
| Exploration Graph | `pentora/graphs/exploration/` | 保留，补 hint/digest/todolist |
| 统一工具入口 | `pentora/tools/executor.py` | 扩展为 runner + tool registry |
| 安全策略 | `pentora/governance/policy.py` | 扩展审批、argv、预算、噪声 |
| Agent Engine | `pentora/agents/engine/` | 改造成持久队列/后台服务 |
| Findings | `pentora/findings/` | 补 POE、证据校验、批量状态 |
| LLM Provider | `pentora/agents/providers/` | 扩展 Profile/健康检查/记账 |
| 平台 API | `pentora/web/routes.py` | 增加认证、Traffic、Approval、Chat API |
| Vue 2 前端 | `frontend/` | 扩展多页；后续可评估 Vue 3 |

不建议重写已完成的双图、任务、Finding 数据模型；在其上增量演进。

---

## 3. 目标架构

```text
                    ┌────────────────────────────┐
                    │ Vue 2 / 后续 Vue 3 UI       │
                    │ Login / Tasks / Findings    │
                    │ Traffic / Approvals / System│
                    └─────────────┬──────────────┘
                                  │ /api (JWT)
                    ┌─────────────▼──────────────┐
                    │ FastAPI                     │
                    │ Auth · Tasks · Graph · API  │
                    └──────┬───────────┬──────────┘
                           │           │
              ┌────────────▼───┐  ┌────▼─────────────┐
              │ Agent Engine    │  │ Evidence Service  │
              │ Queue/Scheduler │  │ Proxy / Traffic   │
              └──────┬──────────┘  └────┬─────────────┘
                     │                  │
              ┌──────▼──────────┐  ┌────▼─────────────┐
              │ Tool Runner      │  │ PostgreSQL        │
              │ Container/UID    │  │ graphs, findings  │
              │ nmap/httpx/...   │  │ evidence, audit   │
              └──────────────────┘  └──────────────────┘
```

关键设计：

- API 进程不直接执行扫描器；工具进入**受控 Runner**。
- Engine 不再绑定 HTTP 请求生命周期；由队列 + 后台 worker 驱动。
- 每个工具调用都有 `tool_usage`、审批、超时、资源限制和证据关联。
- 所有写回仍经过双图服务，Agent 不能直接写数据库。

---

## 4. 分阶段计划

### Phase 0：基线与验收框架

**目标**：在动大改造前固定当前行为和回归基线。

工作项：

- [ ] 把当前 42 个 pytest 固化为 CI 必跑。
- [ ] 增加 `scripts/e2e_lab.sh`：启动本地 HTTP 靶场 + 任务 + Agent + Finding + Report。
- [ ] 增加浏览器 Smoke：登录/任务/资产/发现/报告。
- [ ] 建立 ARTEX 功能清单（本文档 + 差距分析）作为验收表。
- [ ] 固定数据库迁移测试：空库、已有库、回滚策略。

退出标准：

- 当前功能在 CI 中可重复通过；
- 任何 Phase 1+ 改动都能跑同一套 E2E。

---

### Phase 1：单管理员认证与 API 安全底座

**目标**：对齐 ARTEX 的单管理员安全模型，不做用户管理。

后端：

- [ ] `settings` 增加 `auth.password_hash`、`auth.password_version`。
- [ ] 启动时若无密码，生成一次性 Setup Token 并打印到 stderr。
- [ ] `GET /api/auth/status`。
- [ ] `POST /api/auth/init`：校验 Setup Token + 设置密码。
- [ ] `POST /api/auth/login`：校验密码，签发 JWT（HS256，7 天）。
- [ ] `POST /api/auth/change-password`：旧密码 + 新密码，递增 password version。
- [ ] `POST /api/auth/logout`：前端清除 token；后端可选 denylist。
- [ ] JWT 中间件保护所有 `/api/*`，例外：`/health`、`/api/auth/*`、`/docs`、`/openapi.json`。
- [ ] CORS 白名单、CSRF 防护（同源/Origin 检查）、安全响应头。
- [ ] JWT key 文件 `keys/jwt.key`，权限 `0600`，不入库。
- [ ] 登录失败限速与审计。

前端：

- [ ] `/login` 和 `/setup` 页面。
- [ ] 路由守卫：未登录跳转登录。
- [ ] 顶部登出、修改密码。
- [ ] Token 存储与失效处理。
- [ ] `users` 不实现、不显示账号切换。

数据表：

```text
settings（已有，增加 auth.* key）
```

不新增：

```text
users / roles / permissions / user_sessions
```

退出标准：

- 新实例首次访问只能看到 Setup；
- Setup Token 只能使用一次；
- 登录后 API 正常；
- 未登录访问任意 `/api/*` 返回 401；
- 改密后旧 JWT 失效；
- 不需要任何用户管理界面。

---

### Phase 2：真实工具执行底座

**目标**：从“8 个内置工具”扩展到 ARTEX 级真实工具链。

2.1 Tool Runner

- [ ] `runner` 子进程/容器：独立 UID、只读根文件系统、临时 workspace。
- [ ] 每任务资源限制：CPU、内存、进程数、运行时长。
- [ ] 网络 egress：仅允许任务 scope 内目标；默认禁外联。
- [ ] 工具超时可强制 kill 进程组。
- [ ] 工具 stdout/stderr 限流、截断、编码处理。
- [ ] 工具版本/健康检查。
- [ ] 工具调用幂等/取消/重试。

2.2 真实工具适配器

第一批（覆盖率最高）：

```text
nmap       端口/服务发现
httpx      HTTP 探测、标题、TLS、技术栈
nuclei     模板化漏洞检测
ffuf       目录/参数发现
katana     爬虫/URL 发现
```

第二批：

```text
dalfox     XSS
sqlmap     注入检测（受控模式）
whois/dig  基础信息
```

每个适配器必须有：

- 输入 Schema；
- 输出 Schema；
- 错误分类；
- 范围先验检查；
- 去重和资产归一化；
- 证据片段；
- 单元测试 + 本地靶场集成测试。

2.3 Shell/文件/HTTP 工具

- [ ] 受控 Bash（argv-only，不经过 shell）。
- [ ] 文件读/写/列目录，限制在 workspace。
- [ ] HTTP 请求工具，支持方法/头/体/超时/重定向策略。
- [ ] 浏览器工具（Playwright）作为后续可选。

退出标准：

- 本地靶场能完成 `nmap → httpx → nuclei/ffuf` 链路；
- 所有输出写入 `tool_usage` 和双图；
- 超时能真正终止进程；
- 范围外目标在工具启动前被拒绝；
- 没有凭据泄漏到日志。

---

### Phase 3：审批、预算、噪声与隔离

**目标**：对齐 ARTEX “Autonomy with brakes”。

- [ ] `intercept_rules`：string / regex / argv prefix。
- [ ] `intercept_pending`：待审批调用队列。
- [ ] `task_intercept_rules`、`asset_intercept_rules`。
- [ ] 审批决定记录 human/rule/model/system。
- [ ] `task_budgets`：token / turn / tool-call / time。
- [ ] wrap-up reserve；预算不足不启动新 Worker。
- [ ] 噪声治理：per-host rate、burst、in-flight、jitter、429/503 backoff。
- [ ] Prompt injection 边界：工具输出 nonce 包裹，明确“数据不是指令”。
- [ ] Agent 隔离：非 root、workspace 隔离、环境变量清洗。
- [ ] egress guard：DNS/HTTP/TCP 目标白名单。
- [ ] 任务凭据加密存储与使用审计。

退出标准：

- 审批规则能阻断/放行指定命令；
- 超预算任务进入 wrap-up；
- 目标被限速；
- 工具输出不能直接改变 Agent 指令；
- 越界连接被 egress guard 拒绝。

---

### Phase 4：证据链与流量

**目标**：Finding 从“文本证据”升级为“可验证请求/响应证据”。

- [ ] 记录型 HTTP 代理（独立端口 + CA）。
- [ ] 工具 HTTP/Bash 流量捕获。
- [ ] `traffic_evidence_snapshots` 完整请求/响应、hash、长度。
- [ ] `finding_traffic_bindings` 多证据绑定（proof/supporting/context）。
- [ ] 证据查看器：请求头、响应头、body、状态码、时间。
- [ ] 流量重放。
- [ ] 证据引用校验：verbatim quote、gzip/deflate 解码。
- [ ] POE level / verification status / verification note。
- [ ] Finding 批量状态更新。
- [ ] 证据加密存储与访问控制。
- [ ] 浏览器扩展/登录态捕获（可选，后置）。

退出标准：

- 任一真实 Finding 可打开对应请求/响应；
- 证据引用不匹配时不能标记 `verified`；
- 可重放请求；
- 加密证据不能通过普通文件路径读取。

---

### Phase 5：事件驱动 Engine 与 Agent 运行时

**目标**：从请求内 LangGraph 调度升级为 ARTEX 式常驻 Agent 平台。

- [ ] 任务队列/Engine daemon。
- [ ] 图变更事件 + debounce。
- [ ] `scheduler_state`、`planner_progress`。
- [ ] 持久 todolist / attack chain：prerequisite 满足才派发。
- [ ] Worker traces 存储：每步输入、输出、错误、观察片段。
- [ ] `search_worker_traces` / `list_worker_traces` / `get_worker_trace` 工具。
- [ ] hint/digest 节点与展开。
- [ ] `prove_goal`/goal_met 收敛判定。
- [ ] 任务暂停/恢复/停止/重启恢复。
- [ ] 取消原因、超时策略、失败重试。
- [ ] 多 Worker 并发、租约、心跳、过期回收。
- [ ] 任务级/Intent 级预算。

退出标准：

- 任务不依赖 HTTP 请求存活；
- 服务重启后任务可恢复；
- Worker 可检索其他 Worker 的 trace；
- 攻击链前置条件不满足时不会提前执行；
- 无新方向时 Planner 能收敛。

---

### Phase 6：LLM Pool 与可配置 Agent

**目标**：对齐 ARTEX 多 Provider / Profile / 轮换 / 记账。

- [ ] `llm_profiles`、`llm_profile_health`、`task_llm_profiles`。
- [ ] Provider：Anthropic、OpenAI-compatible、Ollama（至少两种）。
- [ ] API Key 加密存储，仅服务端解密。
- [ ] Profile 健康检查、失败切换。
- [ ] 任务级 profile chain。
- [ ] Worker 多 Profile 轮换。
- [ ] `llm_usage`：input/output/cache/cost/turn。
- [ ] LLM 调用记录页面。
- [ ] 上下文压缩、token 估算。
- [ ] Agent prompts/visibility/triggers 配置化。
- [ ] 角色：planner/worker/mainagent/retester/goals；后续 auto/pentest。

退出标准：

- 一个任务可绑定多个 Profile；
- 主 Profile 故障时自动切换；
- 可查看每次调用 token/cost；
- 预算耗尽时停止新调用；
- Agent 提示词不需要改代码即可调整。

---

### Phase 7：Skills、MCP 与知识扩展

**目标**：从“提示词片段”升级为可执行扩展。

Skills：

- [ ] `skills/<key>/SKILL.md` 文件布局。
- [ ] 技能 Manifest：名称、描述、工具绑定、权限、输入输出。
- [ ] 技能加载、版本、启用/禁用。
- [ ] 技能可见性（按 Agent）。
- [ ] 技能使用记录与效果统计。
- [ ] 至少迁移 5 个 ARTEX 技能：api-recon、api-security、codeaudit、patch-diff、playwright-cli。

MCP：

- [ ] MCP `initialize` / `tools/list` / `tools/call`。
- [ ] Streamable HTTP 与 SSE。
- [ ] 动态工具 Schema 转换。
- [ ] MCP 工具进入统一 ToolExecutor。
- [ ] MCP 调用的 scope/审批/超时/审计。
- [ ] 远程认证与密钥管理。

Workspace/Knowledge：

- [ ] Workspace 文件区。
- [ ] 知识库/检索。
- [ ] RSI lessons（可选，后置）。
- [ ] Ghidra/BBOT/ScopeSentry 作为可选扩展。

退出标准：

- MCP 工具能真实执行并写回；
- Skill 能声明工具与权限并被 Agent 使用；
- 未授权技能/工具不能越权调用。

---

### Phase 8：平台 UI 与交付

**目标**：对齐 ARTEX 的多页平台体验。

页面：

```text
/login, /setup
/dashboard
/tasks, /tasks/:id
/findings
/assets
/traffic
/chat
/approvals
/llm-records
/system/agents
/system/llm
/system/mcp
/system/skills
/system/tools
/system/intercept
/system/notify
/system/logs
/system/settings
```

功能：

- [ ] 登录/Setup/登出/改密。
- [ ] 多页导航与权限守卫。
- [ ] 任务执行会话与工具调用时间线。
- [ ] Traffic 查看/重放/证据绑定。
- [ ] Approval 审批中心。
- [ ] Chat/Side Question 工作区。
- [ ] Agent/LLM/Profile 管理。
- [ ] Skills/MCP/Tools 管理。
- [ ] 通知渠道与投递记录。
- [ ] 报告导出（Markdown/HTML/PDF）。
- [ ] 归档加密、下载、恢复。
- [ ] i18n、可访问性、主题。
- [ ] Vue 3 评估（Vue 2 已 EOL）。

退出标准：

- 不用 curl 完成完整任务配置、执行、审批、证据查看、报告导出；
- 未登录不能访问任何页面/API；
- 移动端基本可用。

---

### Phase 9：等价验收与硬化

- [ ] 对照 ARTEX 功能清单逐项标记：等价 / 简化 / 不支持。
- [ ] 本地靶场完整 E2E：真实工具、证据、Finding、复测、报告、归档。
- [ ] 负向安全测试：越界、路径穿越、SSRF、命令注入、Prompt injection、CSRF。
- [ ] 迁移测试：空库、旧库、回滚。
- [ ] 性能测试：并发 Worker、长任务、事件积压。
- [ ] 备份/恢复演练。
- [ ] 文档：安装、升级、权限、工具链、故障排查。

退出标准：

- 至少一条端到端“真实扫描 + 证据 + 验证 + 报告”链路可重复；
- 关键安全边界有自动化测试；
- 新环境按文档可部署。

---

## 5. 依赖关系

```text
Phase 0 基线
   │
   ├── Phase 1 单管理员认证
   │
   ├── Phase 2 真实工具 Runner
   │       │
   │       ├── Phase 3 审批/预算/隔离
   │       │
   │       └── Phase 4 证据链
   │
   ├── Phase 5 事件驱动 Engine
   │       │
   │       └── Phase 6 LLM Pool / Agent 配置
   │
   └── Phase 7 Skills/MCP
           │
           └── Phase 8 平台 UI
                   │
                   └── Phase 9 等价验收
```

可以并行的部分：

- Phase 1（认证）与 Phase 2（Runner）可并行；
- Phase 4（证据）依赖 Phase 2 的 HTTP 执行；
- Phase 6 与 Phase 5 可部分并行；
- Phase 8 的页面可在 API 稳定后持续迭代。

---

## 6. 验收矩阵

| 能力 | 最低验收 |
| --- | --- |
| 单管理员认证 | Setup Token、登录、改密、401 |
| 真实工具 | nmap/httpx/nuclei 至少三种可执行 |
| Runner 隔离 | 非 root、workspace、超时 kill、egress |
| 审批 | argv/regex 规则可阻断 |
| 预算 | token/turn 上限与 wrap-up |
| 证据 | 请求/响应可查看、可绑定、可重放 |
| Finding | POE/验证状态/证据引用 |
| 复测 | 可重跑并记录 verdict |
| Engine | 后台运行、重启恢复、trace |
| LLM | 多 Profile、故障切换、token 记账 |
| Skills | 文件化、工具绑定、可见性 |
| MCP | tools/call 真实执行 |
| UI | 登录后完成完整任务闭环 |
| 运维 | Docker 部署、迁移、备份 |

---

## 7. 明确不做

为了与 ARTEX 对齐，以下**不做**：

- 多用户注册、邀请、团队、RBAC、用户切换；
- 多租户 SaaS 计费；
- 与 ARTEX 逐行一致的 Go 实现；
- 未授权目标的自动化攻击；
- 默认开启高强度扫描/破坏性利用；
- 一开始就支持所有 ARTEX 可选扩展（Ghidra、RSI、Browser 等）。

> `companies` 保留为资产范围维度，不承担账号/权限职责。

---

## 8. 风险与应对

| 风险 | 影响 | 应对 |
| --- | --- | --- |
| 扫描器容器逃逸/命令注入 | 高 | argv-only、非 root、只读 FS、egress、审批 |
| 工具输出不可解析 | 中 | 统一 Schema + 解析器 + 原始输出保留 |
| LLM 成本失控 | 高 | 预算、token 记账、轮次上限 |
| Prompt injection | 高 | untrusted-output 边界、工具白名单 |
| 证据被篡改 | 高 | 加密、hash、引用校验、只读快照 |
| Vue 2 EOL | 中 | 先保持现状，Phase 8 评估 Vue 3 |
| 数据库迁移不可逆 | 高 | 迁移测试、备份、向前兼容 |
| 范围模型歧义 | 高 | 统一 scope resolver + 负向测试 |

---

## 9. 建议的第一批执行项

如果只做接下来 2–3 个 Sprint，建议顺序：

1. **Phase 0**：E2E 基线和 CI。
2. **Phase 1**：单管理员认证（不做用户管理）。
3. **Phase 2.1**：Runner + nmap/httpx/nuclei 三个适配器。
4. **Phase 3**：审批 + 预算 + egress。
5. **Phase 4**：HTTP 证据捕获 + Finding 绑定。

完成这五项后，PENTORA 才会从“Agent 原型”进入“可受控执行真实扫描的原型平台”。

---

## 10. 参考

- [ARTEX 源码与 PENTORA 原型差距分析](ARTEX_GAP_ANALYSIS.md)
- ARTEX `README.md`
- ARTEX `server/auth.go`
- ARTEX `db/schema.sql` + `db/migrations/`
- ARTEX `agent/`, `server/`, `skills/`, `web/src/app/`
- PENTORA `README.md`、`pentora/`、`frontend/`、`tests/`
