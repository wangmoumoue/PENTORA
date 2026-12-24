# PENTORA Agent：Python 版 ARTEX 多 Agent 复刻设计

2026-12-24 · v0.2 评审修订版（尚未实施）

> v0.2 修订：核对 PENTORA `schema.sql`、探索图服务状态机、TaskService.recover、SessionScope 与 ARTEX 实际 Engine/claim 调用关系后修订。接受评审关于 `unclaim_token`、`content_version`、状态兼容、恢复语义、Engine 唯一生命周期、GoalProof 事务、SessionScope 和范围过大的意见；保留持久化节点身份与域验证器的必要性，但不新增通用 RequirementRegistry/AgentCore 类。

## 评审意见回应（v0.2）

### 接受并已修正

- 当前 schema 已有 `exploration_nodes.owner/unclaim_token/last_heartbeat_at/content_version`；认领改用 `unclaim_token`，`content_version` 保持内容计数语义，不冒充锁。
- `exploration_edges.rel='proves'` 已存在，不新增关系类型；直接使用现有 proves 边。
- 状态只用现有约束：Goal `open/met/abandoned`，Intent `open/running/paused/done/blocked/exhausted/stopped/deleted`；不新增 Goal.blocked/needs_review，不自动 running→open。
- 不引入应用重启自动恢复。保留 TaskService.recover() 把未完成任务标记 interrupted；跨进程/跨重启恢复延期。
- 完成条件补上空 Goal、abandoned Goal、资源退出、事务失败等边界，明确 `all([])` 不能完成。
- `prove_goal` 改为单事务：证明边、Goal state、activity、完成结算一起提交，失败整体回滚，不复制 ARTEX 忽略 Link/SetNodeState 错误的问题。
- 不新增 AgentCore/Manager；复用现有 AgentSession/ContextBuilder/TranscriptStore/PromptTemplate/UsageTracker/Provider。Session 身份保留 SessionScope 全部字段。
- ARTEX 本地没有 `agent/core`、`agent/transcript` 目录；相关实现来自外部 Norma `agentcore`，文档已更正。
- 认领归 Engine；WorkerAgent 只是槽位配置，WorkerExecution 才是单次执行对象，Worker 接收已认领 Intent + token。
- 实施阶段收窄为 Phase A–E，Phase B/C 改动 EngineRuntime 核心循环必须重新验收，不再声称“保留 Engine 即无风险”。

### 保留但限定

- **Goal/Intent 使用数据库稳定节点 ID、GoalProof 证明目标**仍是本设计的核心，不因兼容性修正而回到 ordinal/Planner finish。
- **材料验收适配器**仍需要，但 v0.2 不引入通用 RequirementRegistry；`requirement_id` 不用内容摘要冒充稳定身份，材料域验证器只是可选域实现。
- 运行中仍需要 Planner/Worker 逻辑，但不新增独立 AgentCore 类；若现有组件出现不可复用重复，再以最小 helper 抽取并单独评审。
- 单任务内的 Goal/Intent/证据/状态语义与 ARTEX 对齐；多任务、跨进程 claim、自动恢复、MainAgent 和外部安全能力明确延期。

## 0. 结论先行

当前 PENTORA 材料 Agent 的核心不是 ARTEX 多 Agent 的 Python 版，而是：

```text
模型输出 goals 数组
  → goal_ordinal（模型数组位置）
  → Planner WorkSpec.goal_id
  → 结果引用
  → finish + required_results 补丁验收
```

这套对象模型应停止作为正式 Agent 基础。新的 Agent 部分以 ARTEX 的真实模型为准：

```text
持久化 Goal 节点（数据库 ID）
  → Planner 读图、判断目标状态
  → Planner 创建持久化 Intent 节点
  → Worker 原子认领一个 Intent
  → Worker 通过现有 AgentSession/Core 层执行并写回 Fact/Finding/证据
  → Planner 用 prove_goal(goal_id, evidence_id, reason) 证明目标
  → 所有 Goal met 后任务由宿主结算完成
```

本设计不复用任何 `goal_ordinal`，不再把 `MaterialCase.required_results` 当作正式 Agent 验收对象，不再由 Planner `finish(result_refs)` 宣告完成。

ARTEX 参考实现文件：

- `agent/goals.go`：`GoalSpec`、`DecomposeGoals`
- `agent/tools.go`：`set_goals`、`add_intent`、`addOneIntent`、`prove_goal`
- `agent/planner.go` / `agent/planner_progress.go`：Planner 轮次、等待、无进展检测
- `agent/worker.go`：Worker 单 Intent 执行
- `agent/mainagent.go`：Human/MainAgent 交互
- `server/engine.go`：任务内 Planner/Worker 调度、claim、heartbeat、恢复
- `agent/budget.go`、`agent/failloop.go`：预算与失败环
- `agent/session.go` + 外部 Norma `agentcore`：Session/Transcript/模型调用职责参考（不是 ARTEX 本地目录）

---

## 1. 目标与非目标

### 目标

1. 在 PENTORA 现有 Python 技术栈中复刻 ARTEX 的**多 Agent 协作语义**。
2. 使用真实持久化 Goal / Intent / Fact / Finding 节点作为业务对象，数据库节点 ID 作为稳定身份。
3. Planner 是唯一目标判断者和 Intent 生产者；Worker 只执行单个 Intent；MainAgent 负责人类编排。
4. 目标完成由宿主验证证据并用 `prove_goal` 记录证明关系，不由模型 `finish` 决定。
5. 支持 Intent 认领、运行状态、暂停、取消、等待、有限重试、无进展检测、失败环、预算和恢复。
6. 保留 PENTORA 已验证可用的任务状态机、PostgreSQL、Engine 生命周期、AgentSession/Transcript、LLM Provider 抽象和授权复核底座。
7. 先做 Python 单进程、单任务运行版；不照搬多任务调度器。

### 非目标

- 不迁移 ARTEX 的外部渗透工具、真实网络目标、流量捕获、finding traffic binding、sandbox。
- 不复制 Go goroutine/sync.Map 实现。
- 不新增任务状态；不新增 Manager/独立调度器。
- 不把当前 material mock 场景的特殊性写进正式 Agent 接口。
- 不要求一次性删除所有材料测试；测试夹具可以保留，但不能反向决定 Agent 对象定义。

---

## 2. 总体角色和对象

```text
TaskRuntime (每任务运行)
├── GoalDecomposer / GoalsAgent(一次性)
│     └── set_goals → Goal 节点
├── PlannerAgent (长期循环)
│     ├── graph_overview / goal IDs / intents / facts
│     ├── add_intent → Intent 节点
│     ├── prove_goal(goal_id, evidence_id, reason)
│     └── report_planning_wait(prerequisite_ids, reason)
├── WorkerPool (N 个 Worker 槽位)
│     └── WorkerExecution(intent_id, claim_token)
│           ├── 现有 AgentSession(intent_id)
│           ├── tool calls / evidence
│           └── Fact / Finding 写回
├── MainAgent (后续)
│     └── 人类目标增删改、steer/kill/pause/resume
└── Engine / Scheduler
      ├── event queue + heartbeat
      ├── claim / heartbeat / settle
      ├── budget / timeout / cancel
      └── goal-state-driven completion
```

### 关键对象定义

| 对象 | 归属 | 核心字段 | 说明 |
|---|---|---|---|
| `Goal` | `exploration_nodes(kind='goal')` | `id`、`text`、`vulnclass`、`state(open/met)` | 数据库 ID 是唯一业务身份；不再有 `goal_ordinal` |
| `Intent` | `exploration_nodes(kind='intent')` | `id`、`summary`、`priority`、`asset_ids`、`parent_ids`、`not_before`、`gains/consumes`、`state`、`owner`、`content_version` | 不保存 `goal_id`/`goal_ordinal`；目标由证据证明，非静态 Work 归属 |
| `Fact` | `exploration_nodes(kind='fact')` | `id`、`summary`、`payload`、`provenance`、`confidence`、`source` | Worker 的证据/结论；本地材料阶段也统一为 Fact |
| `Finding` | `exploration_nodes(kind='finding')` | `id`、`intent_id`、`asset_ids`、`summary`、`evidence` | 后续真实安全阶段使用；材料阶段可以没有 |
| `Observation` | Evidence / Activity / Payload | `call_id`、`work/intent_id`、`table/page/...` 或证据引用 | 证据记录，不再是独立公共业务 Goal/Intent |
| `WorkExecution` | 运行期对象 | `intent_id`、`claim_version`、`task`、`session`、`tool_state`、`deadline` | 不是数据库 WorkSpec；只描述一次 Worker 执行 |
| `GoalProof` | `exploration_edges` + activity | `goal_id`、`evidence_id`、`reason` | `prove_goal` 产生的显式证明关系，不新增表 |

### 明确删除/降级的当前概念

- `WorkSpec.goal_id = goal_ordinal`：删除该语义。
- `MaterialCase.required_results` 按 `goal_ordinal` 验收：不再进入 Agent 核心契约。
- `MaterialPlanDraft` / `Planner.finish(result_refs)`：不再是完成依据。
- `MaterialWorkDraft.goal_ordinal`：模型只能通过 Graph Overview 读取真实 Goal ID；不得在正式计划输出中持久化 ordinal。
- `MaterialGoal.ordinal`：只允许作为“本次 prompt 中目标列表的展示序号”，不作为业务持久化身份；模型调用工具必须用 Goal 节点 ID。

---

## 3. Goal 与目标分解

### 3.1 `GoalsAgent` 的定位

ARTEX 没有长期运行的 GoalsAgent，`DecomposeGoals` 是一次性调用。PENTORA 可以保留 `GoalsAgent` 名称作为外部角色名，但内部实现必须是：

```text
现有 AgentSession/Context/Prompt 一次性 run（不新增 AgentCore 类）
  → 读取 task.goal/description + 批准范围/约束
  → 模型调用 set_goals 工具
  → set_goals 直接创建 Goal 节点
  → 返回 goal_ids
```

它不是“持有 Goal 的 Model Object”，也没有 `goals` 数组作为业务对象。

### 3.2 Goal 节点

创建时由数据库生成 ID：

```text
goal.id = BIGSERIAL ID
goal.payload = {text, vulnclass?}
goal.state = open
```

`set_goals` 返回 `ids`，Planner 后续 prompt 中展示：

```text
goal#101 [open]: 获取管理员权限
goal#102 [met]: 导出用户表
```

模型使用 `goal_id=101/102`，不再使用 `1/2`。

### 3.3 人工审核要求

v0.2 不引入通用 `RequirementRegistry`，也不把 `requirement_id = digest(规范化要求)` 当作稳定身份。摘要只能判断内容变化，不能稳定代表业务对象。

- 通用 Agent 的验收权威是 Goal 节点及其证据证明。
- 本地合成材料阶段的验收由可选 `MaterialEvidenceVerifier` 承担，属于材料域适配器，不进入通用 Goal/Intent 协议。
- 需要显式 requirement 时，由宿主分配不可变 ID，并在创建 Goal 时把它绑定到该 Goal 节点；禁止按模型数组 ordinal 绑定。
- 验收依据无法绑定到稳定节点或无法证明时，返回人工复核，不允许完成。
- 不在 v0.2 引入更复杂的 Registry；后续如确有需要，单独设计并评审。


## 4. Planner 执行模型

### 4.1 运行形态（EngineRuntime 是唯一生命周期所有者）

`EngineRuntime._planner()` 继续拥有 Planner 事件循环、等待、暂停、取消和生命周期。`PlannerAgent` 不启动自己的循环，只暴露：

```text
PlannerAgent.plan_round(triggers) -> PlannerRoundOutcome
```

`PlannerRoundOutcome` 只描述本轮结果；实际循环由 EngineRuntime 驱动：

```text
EngineRuntime:
  event = await next_trigger_or_heartbeat()
  outcome = await planner.plan_round(triggers)
  await apply_outcome(outcome)   # 事务写 Intent/Proof/Wait
```

ARTEX 的 `planner.planOnce` 也是被 Engine 的 planner goroutine 调用的单轮函数；不另建 Planner 自己的循环。


### 4.2 Planner prompt 的输入

每轮从数据库读取：

- task.goal/description/constraints；
- 当前 goal 节点 `{id,text,state}`；
- open/running/paused/recent-done intents（含真实 intent_id）；
- facts / findings / recent facts；
- asset counts（只读统计，后续可扩展资产证据）；
- closed hypotheses、capability gaps 等 ARTEX 安全语义（后续阶段可选）；
- 触发事件：done/finding/cancelled/goal_added/edited/deleted/heartbeat/planning_recovery。

**核心约束：Goal 列表中只有真实 node ID。`goal_ordinal` 不出现在正式 Planner 输出协议中。**

### 4.3 Planner 可用写工具

从 ARTEX 直接映射：

| 工具 | 作用 | 校验 |
|---|---|---|
| `add_intent` | 创建 1..N 个 Intent | 目标是本任务；summary 非空；parent_ids 只能为 fact/finding；资产在范围内；priority；not_before；依赖/能力 |
| `prove_goal` | 用 evidence 证明 goal met | goal 必须是本任务 goal 节点；evidence 必须是本任务 fact/finding；证据 provenance/置信度/绑定通过；重复证明幂等；目标状态必须 open |
| `report_planning_wait` | 明确等待前置条件 | prerequisite_ids 必须指向本任务 delayed/paused/blocked intent 或有证据的 blocked fact；reason 非空；仅记录 wait，不代表完成 |
| `kill_work`/`steer_work` | 人工或 Planner 控制 | claim token/状态检查 |
| `set_goals`/`set_constraints` | MainAgent 使用 | 仅 MainAgent/Goals 一键完成时开放 |

正式 Planner **不提供 `finish`/`complete_task` 工具**。完成只能由 `prove_goal` 触发宿主结算。

### 4.4 计划轮次退出条件（ARTEX 风格）

每轮必须有可验证进展：

1. 产生至少一个合法 Intent；或
2. 产生至少一个有效 `GoalProof`；或
3. 登记一个通过验证的 `planning_wait`；或
4. 任务因所有 Goal met 自动完成。

否则：

- 第一次：可立即重试一次，带 `planning_recovery` trigger；
- 仍无进展：记录 `needs_attention`/blocked，转人工，不得沉默地结束。

不能通过“模型说已完成”通过验收。

### 4.5 目标状态与完成守卫

v0.2 不改数据库状态约束，只使用现有 Goal 状态：

```text
open → met
open → abandoned
```

不新增 `Goal.blocked`、`Goal.needs_review`、`met → open`。人工复核通过现有 activity/受控终态原因表达，不创造新任务状态。

完成条件必须同时满足：

1. 存在至少一个未被 abandoned/删除的有效 Goal；
2. 存在至少一个 open 或 met Goal；
3. 所有有效 Goal 都是 met；
4. 不存在 open Goal、被中止 Goal 或未决人工复核；
5. 没有未退出的运行资源/活动 Intent。

`all([])` 必须视为“没有可验收目标”，不能完成，应进入 `needs_attention`/人工复核。

Goal met 后不允许自动改回 open。若人工修改 Goal 文本，必须创建新 Goal 或由人工明确废弃原 Goal；不能静默复用旧证明。所有 Goal 都是 abandoned 时任务不得自动完成。任务最终状态只由现有 TaskService/Repository 写入，不能由 Agent 直接改 DB。


## 5. Worker 执行模型

### 5.1 槽位、Agent 实例与单次执行的归属

必须区分四个对象：

| 对象 | 归属/职责 |
|---|---|
| Worker 槽位 | Engine 管理的运行槽位 |
| WorkerAgent | 无状态配置/模板持有者，可被槽位复用 |
| WorkerExecution | 单次已认领 Intent 的执行对象 |
| Intent 节点 | 数据库持久化工作对象 |

**认领由 Engine 负责，不是 WorkerAgent 自己抢工作**：ARTEX `server/engine.go` 的 `runWorkerStep`/`claimNext` 先 claim，再把已认领 Intent + token 传给 Worker。Worker 接收 `WorkerInput(intent_id, unclaim_token, ...)`，不调用 claim。

每个 WorkerExecution 独占：ClaimedIntent、SessionScope/AgentSession、transcript、tool state、deadline、budget、cancellation；不存在“N 个 WorkerAgent 共享当前工作”。

### 5.2 Intent 认领、状态和 fencing（兼容现有 schema）

PENTORA `exploration_nodes` 已有：

```text
owner text
content_version integer
last_heartbeat_at timestamptz
unclaim_token text
```

因此 v0.2 **使用已有 `unclaim_token` 作为 claim fencing token**，不把 `content_version` 改作并发锁。`content_version` 继续只表示内容变更计数。

- Engine 从 ready frontier（state=open、not_before 到期、前置满足、授权通过、预算允许）选 Intent。
- 原子认领：写入 `state=running`、`owner=worker`、`unclaim_token=随机 token`、`last_heartbeat_at=now()`；更新条件必须包含 `state='open'`，冲突则放弃该 Intent。
- heartbeat：`WHERE id=? AND state='running' AND unclaim_token=?` 更新时间；失败视为失租，取消 Worker。
- settle：所有写回必须在 `WHERE state='running' AND unclaim_token=?` 下执行；失租 Worker 不能覆盖新 claim。
- 状态只使用现有约束允许的转换：
  - `open → running / blocked / stopped / deleted`
  - `running → paused / done / blocked / stopped / exhausted`
  - `paused → running / stopped`
  - `blocked → open / running / stopped / exhausted`
- 当前 **不允许 `running → open`**。ARTEX 中可重试失败回到 open 的语义在 PENTORA 中映射为：
  - 先 settle 到 `blocked`（记录 controlled reason），Planner/Engine 下次根据事件显式走 `blocked → open` 或 `blocked → running`；
  - 或 settle 到 `paused`，由人工/Planner 显式 resume 到 running；
  - 不允许静默从 running 回 open，也不得自行修改状态约束。
- 新增状态或转换必须先单独评审 schema/service；本版不新增。


### 5.3 Worker 的可见上下文

Worker 只拿一个 Intent：

```text
intent.id, summary, payload
task scope/constraints
graph overview（facts/findings/goals 摘要）
asset context（如有）
工具表
```

不是拿 `WorkSpec`/`goal_ordinal`/固定材料答案。本地材料阶段可以用 `MaterialEvidenceVerifier` 工具，但 Intent 仍是通用 exploration direction。

### 5.4 Worker 的输出

- 产出 Fact 或 Finding 节点；
- Fact 必须带：
  - `intent_id`；
  - `task_id/run_id/exploration_id`；
  - `provenance`、`confidence`、`source`；
  - 观察/证据引用（本地材料的 citations/observations 可作为 Fact payload 的证据格式）；
- **不直接修改 Goal state**；
- 目标完成由 Planner 的 `prove_goal` 完成。

---

## 6. 目标证明与验收

### 6.1 `prove_goal` 对象关系与原子事务

数据库已存在 `exploration_edges.rel='proves'`，因此不新增关系表或关系枚举，直接使用现有边和 activity。

`prove_goal(goal_id, evidence_id, reason)` 必须在 **同一个数据库事务** 中完成：

1. 锁定/读取本任务 Goal 与 Evidence（fact/finding）并校验归属、状态和证据规则；
2. 检查是否已有同一 Goal/Evidence 的证明，重复调用幂等返回已有结果；
3. 写入 `exploration_edges(src=evidence_id, rel='proves', dst=goal_id)`（已存在则跳过）；
4. 更新 Goal state 为 `met`，并触发既有 content_version 变更计数；
5. 写入 `goal_proof` activity（goal_id、evidence_id、reason、planner run/request）；
6. 在同一事务中检查是否满足任务完成条件；若满足，通过既有 TaskService/Repository 的同一事务接口结算。

任何一步失败必须整体回滚，不能像 ARTEX `tools.go` 中那样忽略 `Link`/`SetNodeState` 的错误。失败时 Goal 保持原状态、证据和活动不留下半成品。

证明关系不依赖数组顺序；同一 Goal/Evidence 不可重复产生证明记录；同一 Goal 多条证据必须由业务规则明确允许，否则拒绝。


### 6.2 域验证器

ARTEX 有外部证据/provenance/traffic；PENTORA 本地材料阶段用域验证器：

```text
EvidenceVerifier.verify(goal, evidence, task_context) -> ProofResult
```

材料验证器：

- 对 `Fact` 检查它是否满足 Goal 对应的已批准要求；
- 检查 Result Fact 的 payload/receipt/observations/citations 完整性；
- 使用现有的材料 ledger 完整性校验作为 Fact 验证器的一部分；
- 不把 `required_results`/ordinal 带入正式协议；如材料夹具需要验收，由 `MaterialEvidenceVerifier` 使用已批准本地验收数据并绑定 Goal 节点/稳定需求 ID；
- 无法可靠证明 → 返回 `needs_review`，不允许 met。

安全阶段后续可以注册 SecurityEvidenceVerifier（finding traffic binding 等），这是同一接口的另一实现。

### 6.3 完成判定

```python
active_goals = [g for g in goals if g.state in ("open", "met")]
if len(active_goals) == 0:
    return needs_attention("no_active_goal")
if any(g.state == "abandoned" for g in goals):
    return needs_attention("abandoned_goal_requires_review")
if any(g.state != "met" for g in active_goals):
    return not_completed
if not task_completion_transaction_ok():
    return needs_attention("completion_commit_failed")
```

必须显式处理：

- 空 Goal 集合：不得 `all([]) == True`，拒绝完成；
- 所有 Goal abandoned：不得完成；
- Goal 被编辑：met 后不自动 reopened，人工创建新 Goal/废弃旧 Goal；
- 历史证据撤销/失效：证明不再有效时阻止完成；
- 任务停止、超时、取消与自然完成竞争：按现有 TaskService 状态机的事务裁决；
- 完成提交失败：回滚并保留人工复核记录；
- 完成时存在活动 Worker/Session/连接：先停止/回收，再由 Engine 结算。

**Planner 没有 `finish` 工具；只有宿主完成谓词和 GoalProof 能推动 completed。**


## 7. Event / Scheduler（任务内）

### 7.1 事件

不引入多任务调度器，但任务内有明确事件源：

```text
TriggerEvent:
  kind: done | finding | cancelled | paused | resumed |
        goal_added | goal_edited | goal_deleted |
        heartbeat | planning_recovery | task_resumed
  intent_id | goal_id | detail | goal_text | ...
```

- 事件由 Graph service / Worker settle / MainAgent / heartbeat 产生；
- 进行合并/去抖：短时间多事件合并成一次 Planner wake；
- heartbeat 只用于无事件时重新审视队列/goals，不等同于完成；
- `planning_recovery` 只由 Planner 无进展重试产生。

### 7.2 调度循环（EngineRuntime 唯一循环所有者）

```text
EngineRuntime (唯一生命周期所有者):
  _planner:
    await next_trigger_or_heartbeat()
    outcome = await planner.plan_round(triggers)
    apply outcome atomically
    if task_completion_predicate(): settle completed
    if valid_wait(): wait for prerequisite events
  worker_slots[1..N]:
    intent, token = claim_next_intent()  # Engine claim
    if none: wait_for_event()
    await execute_claimed_intent(intent, token)
    settle claim/state in same controlled transaction
  sweep:
    in-process heartbeat/expired claim recovery
```

`PlannerAgent.start(task_id)`、`PlannerAgent.wait_for_events()`、`PlannerAgent.wait()` 均不存在。PlannerAgent 只计划一轮；WorkerAgent 只执行一个已认领输入。

### 7.3 等待与恢复（与现有任务管理一致）

- `report_planning_wait` 结果写到 activity/规划状态，Engine 等待 prerequisite 事件；等待不代表完成。
- 应用重启后不自动继续业务执行；保留 `TaskService.recover()` 现有语义：未正常结束的运行标记 `interrupted`。
- “查询历史运行状态”与“重新产生运行行为”严格区分；跨重启/跨进程恢复、自动重派工延期，不纳入 v0.2。
- 仅允许同一活动运行内的心跳/失租回收，仍由 EngineRuntime 管理。
- 恢复动作必须重新走授权/范围/约束检查；历史运行归属不可改写。


## 8. Agent / Session 复用边界（不新增 AgentCore 类）

评审指出当前 PENTORA 已有：

- `AgentSession`：模型会话/回合；
- `ConversationMemory`、`TranscriptStore`；
- `ContextBuilder`、`ContextPolicy`、压缩/裁剪；
- `PromptTemplate`；
- `UsageTracker`；
- `LLMProvider`。

因此 v0.2 **不新增平行 AgentCore 类或 Manager**。先用现有 AgentSession 作为统一模型执行边界，补一个角色无关的执行辅助函数/适配器（仅当多个角色出现重复逻辑时才抽取，不称 AgentCore）：

```text
run_role_turn(scope, provider, template, tool_registry?, ...)
```

若必须新增小对象，只作为 AgentRun 参数/结果 DTO，不持有生命周期。

### 8.1 工具调用与审计

- Worker 的 MockTool/未来工具调用必须接入 AgentSession/现有 Core 的工具循环和审计，而不是在 Session 外裸调；
- 每次工具调用记录 call_id、intent_id、request/response 摘要、usage、错误和取消；
- Session 的请求去重与工具幂等、数据库事务边界必须一致；
- 服务器/领域写操作仍由 ledger/service 事务完成，模型不直接写 DB。

### 8.2 SessionScope 保持完整隔离字段

现有 `SessionScope` 已有：namespace、owner_id、conversation_id、task_id、exploration_id、role、run_id、work_id、segment、source、template_id、template_version。

新设计必须保留全部字段：

- Worker session：`work_id = intent_id`、`run_id = 当前 run_id`、`segment`/role/namespace 保持；
- Planner session：`role=planner`、`run_id=当前 run_id`；
- MainAgent session：`role=main`、`segment` 保持；
- Session 身份不能只用 task+intent，必须包含 run_id/exploration/scope，避免历史运行混入新运行；
- 历史 transcript 归属运行；新运行不得自动复用旧运行授权。

### 8.3 源码依据修正

ARTEX 本地没有 `agent/core`、`agent/transcript` 目录；`agent/session.go` 使用外部 `github.com/Autumn-27/norma/agentcore`。设计只参考其职责边界，不把依赖库路径当作 ARTEX 本地文件。


## 9. Engine / TaskManager 复用与边界（诚实区分）

### 直接复用

- TaskManager 单任务主动运行约束、任务状态机、TaskRepository 授权/约束/预算；
- PostgreSQL、ExplorationService/AssetService/FindingService；
- LLM Provider、AgentSession/Transcript/Context/Prompt/usage；
- TaskService.recover()：重启后未完成任务标记 interrupted，不自动恢复执行；
- 现有材料 ledger 的 checksum/observation/citation/图边/历史保护（作为 MaterialEvidenceVerifier 基础）；
- existing `exploration_nodes` 的 owner/unclaim_token/last_heartbeat_at 与 `exploration_edges.rel='proves'`。

### 明确要改、需要重新验收

- EngineRuntime 的 `_planner`/`_worker` 内部语义将从 WorkSpec/batch 改为 Goal/Intent/claim/prove_goal；
- 因这是核心运行循环变更，必须重新执行 Engine、TaskManager、取消/暂停/恢复、授权、数据库事务专项验收，**不能声称“保留 Engine 即无风险”**；
- 不新增调度器对象，仍由 EngineRuntime 持有运行循环。

### 不复制

- multi-task scheduler、任务队列分发；
- 跨进程 claim TTL/sweep（单进程先用已有 token 做运行内 fencing；跨重启恢复延期）；
- Go goroutine/sync.Map；
- 外部工具、traffic capture、sandbox、finding traffic evidence；
- Norma SDK 实现。


## 10. 数据映射（与现有 schema 对齐）

| ARTEX 概念 | PENTORA 现有承载/修正 |
|---|---|
| Goal | `exploration_nodes(kind='goal')`，state 只允许 open/met/abandoned，ID 为稳定身份 |
| Intent | `exploration_nodes(kind='intent')`，state 允许 open/running/paused/done/blocked/exhausted/stopped/deleted |
| Fact/Finding | 现有 fact/finding 节点 |
| Goal→Intent 归属 | 不新增静态 goal_id；Intent summary/prompt 可提 target，完成靠 GoalProof |
| Fact/Finding→Goal | **schema 已有** `exploration_edges.rel='proves'`，直接使用 |
| Intent→Fact/Finding | derived_from / yields 既有关系 |
| Planner wait | activity JSONB 的 planning_wait（可被重启读取，但不自动执行） |
| Worker claim | **schema 已有** owner、unclaim_token、last_heartbeat_at、state；Engine 使用 unclaim_token 做 fencing |
| content_version | 保持内容变更计数语义，**不当作 claim token/并发锁** |
| Task recovery | 保留 TaskService.recover()：未完成任务 interrupted，不自动恢复执行 |
| Session | 保留 SessionScope 全部隔离字段；不新增表 |

不新增数据库表和状态；如需增加状态/字段或改变 `content_version` 语义，必须单独设计评审。


## 11. 从当前项目保留/废弃清单

### 保留

- `pentora/engine/runtime.py` 的任务生命周期、取消/暂停/超时/授权入口；
- `pentora/engine/engine.py` 全局 Engine 和运行名额；
- `pentora/tasks` 单任务状态机、repository、任务审计；
- `pentora/graphs/exploration` 的 nodes/edges/activity、历史保护；
- `pentora/agent/core` 的 Session/Transcript/Context/Prompt/Provider/usage；
- 材料 ledger 的 checksum/observation/citation/图边完整性机制（改造成 MaterialEvidenceVerifier）；
- 回执后回读、重复提交保护、跨任务隔离、授权复核；
- `server/engine.py` 的显式 Agent factory 思路（但需接入默认 runtime 配置）。

### 废弃/降级

- `MaterialCase`、`MockData/MockTool` 仅作为**测试/合成材料夹具**，不进入 `Agent` 核心抽象；
- `required_results` 只作为材料域验证器输入，不再作为通用 Goal/Intent 契约；
- `goal_ordinal` 只可在一次 prompt 中展示，模型工具/持久化必须用 Goal ID；
- `Planner.finish(result_refs)` 删除；
- `WorkSpec.goal_id`、`WorkSpec.fingerprint` 等材料专用工作模型不再作为核心 Agent 对象。

---

## 12. 实施阶段（v0.2 收窄，先评审后编码）

不在 v0.2 一次性替换整个 Agent/Engine。按以下顺序，每阶段独立验收：

1. **Phase A：契约和依据核对（只文档/测试）**
   - 固化 Goal/Intent/Fact/Finding DTO 以 node ID 为准；
   - 明确 schema 的 unclaim_token/proves/状态约束/任务 recover 语义；
   - 保留现有 330 项测试作为回归基线。
2. **Phase B：最小新语义切片**
   - Goals 一次性 set_goals 写 Goal 节点；
   - Planner 以真实 goal ID 读图，不引入 ordinal；
   - Worker 槽位由 Engine claim，WorkerExecution 独占 Session；
   - `prove_goal` 单事务写入 proves edge + Goal state + activity；
   - 全部 Goal met 的完成守卫（含空/abandoned/资源退出检查）。
3. **Phase C：Planner 轮次与事件**
   - EngineRuntime 内的 plan_round/triggers/planning_progress/wait；
   - 先用 MockLLMProvider 做单任务 2 Goal/2 Worker 集成验收；
   - 暂不引入 MainAgent、跨进程恢复。
4. **Phase D：运行控制**
   - Engine claim/heartbeat/settle/fencing、暂停/取消/失败环/预算；
   - 保留 TaskService.recover() 的 interrupted 语义，不做自动恢复。
5. **Phase E：MainAgent/扩大能力（单独评审）**
   - 人类目标增删改、steer/kill/ask_operator；
   - 外部安全证据与真实工具另行评审。

每阶段必须先复现旧故障、再实现、再跑新增负例和全量回归；Phase B/C 会改 EngineRuntime 核心循环，必须单独验收。


## 13. 验收测试设计

### 单元/契约

- Goal/Intent/Fact 只用 node ID；不存在 `goal_ordinal` 持久化字段；
- `set_goals` 返回真实 ID；
- `add_intent` summary、parent_ids 类型校验；
- `prove_goal` 拒绝跨任务 goal/evidence、重复证明、无证据目标；
- Goal 状态 `open→met` 仅在合法 proof 后改变；
- claim CAS：两个 Worker 只能一个获得 open intent；
- settle/heartbeat 用 unclaim_token fence，失租写入失败；content_version 只做内容变更计数；
- Planner 无进展检测、wait 校验、有限重试；
- failure-loop、预算耗尽、停止/暂停/取消转换。

### 集成（隔离 PostgreSQL + MockLLMProvider）

1. 单任务 2 个 Goal、2 个 Worker、多个 Intent；验证实际并发进入/退出数量、claim 数量唯一；
2. 调整模型输出目标顺序，验证 Node ID 和业务含义不变；
3. Worker 产出 Fact，Planner 用 goal ID + evidence ID 证明，最后一个 Goal met 自动完成；
4. 缺失证据/错误 evidence 无法 met，任务不完成；
5. Planner 等待前置 Intent，事件到达后重建唤醒；
6. 重复 claim、heartbeat 超时、失租、取消、暂停恢复、进程重启后的状态重建；
7. 预算耗尽后不继续调用模型/工具；
8. MainAgent 添加/修改/删除目标后 Planner 正确响应。

### 安全/历史约束

- 不调用真实外部目标；
- 材料夹具必须仍可运行，但只能作为 `MockData/MockTool` 域适配器；
- 保留现有 330 项测试，再逐步替换材料专用 Agent 测试为通用 Agent 语义测试；不得删除有效历史保护/事务/取消回归。

---

## 14. 最终判断

这次重设计的核心不是给当前 material pipeline 再补一个 `goal_id` 字段，而是把下面三件事彻底改回 ARTEX semantics：

1. **身份**：Goal/Intent/Fact/ Finding 以数据库节点 ID 为准，模型不再创造持久化业务身份。
2. **证明**：目标是否达成由 `prove_goal` + EvidenceVerifier 产生持久化证明，Planner 不能 `finish` 自我宣告完成。
3. **生命周期**：Planner/Worker/现有 AgentSession 围绕 Goal/Intent 状态、事件、claim、等待、失败和预算运行，而不是围绕 `WorkSpec/required_results` 运行。

PENTORA 现有的任务生命周期、Postgres、EngineRuntime、AgentSession、授权与回执校验可以作为底座保留；但它们只能是被新语义调用的基础设施，不能再反向决定 Agent 的业务对象和完成规则。
