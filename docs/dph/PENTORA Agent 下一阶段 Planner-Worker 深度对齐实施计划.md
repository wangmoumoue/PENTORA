# PENTORA Agent 下一阶段实施计划：Planner / Worker 深度对齐 ARTEX

2026-12-24 · 计划文档 v0.1（尚未实施）

## 1. 当前基线

当前已完成：

- 唯一 Agent 实现：`pentora/agent/artex/`
- 独立 Planner / Worker 循环
- Goal/Intent/Fact 使用数据库节点 ID
- `prove_goal`、GoalProof、provisional/observed Fact、claim/unclaim_token
- Planner 多模型 turn、动作后 snapshot、planning progress activity
- Worker 多轮 observe/answer/review、observation 持久化、TranscriptStore 可选恢复
- 中文 ARTEX 语义的 Planner/Worker 提示词
- 当前全量测试：305 passed

当前明确未完成、也是本阶段要解决的：

1. Planner 跨轮 Todo 和规划记忆缺失，`planning_progress` 基本只是审计记录。
2. 规划后的实际进展判断仍不完整，模型没有强制依据“目标/可执行工作/运行中工作/本轮完成数/有效等待”作答。
3. Planner 业务错误反馈只在当前 round 内可见，planning retry/wait 状态没有成为持久化恢复输入。
4. Worker 只有 `observation_tool` 抽象回调，没有统一 ToolSet、工具调用审计和工具错误分类。
5. Worker 一次成功执行基本只产出一个最终 Fact；中间观察虽写入 activity，尚未形成可检索的业务中间产出。
6. Worker 结果模型没有明确的 `TerminalReason` / `WriteCounts` 分类，预算耗尽没有 wrap-up 收尾。
7. TranscriptStore 在非 mock source 上受 AgentSession 当前能力限制；OpenAI 模式无法直接使用现有 transcript 恢复路径。
8. GoalsAgent/set_goals 和默认服务装配仍未完成（作为本阶段后置项）。
9. 未见真实模型端到端验证。

## 2. 阶段目标

用最小侵入方式，把 PENTORA 的 Planner/Worker 从“能跑多轮”推进到“具备 ARTEX 式持续态势理解和受控执行结果模型”：

```text
Planner: 态势 → 目标判断 → 动作 → 验证真实结果 → 记忆/恢复
Worker:  Intent → 工具观察 → 证据/中间产出 → 验证 → 终止原因与成果统计
```

阶段完成后应能回答：

- Planner 上一轮有没有真实进展，依据是什么？
- 未完成的 Goal 需要哪个工作或前置条件？
- Worker 有哪些工具可用、每次调用的输入输出和错误是什么？
- Worker 在第 N 轮预算耗尽前已经留下了什么成果？
- 同一 Intent 再次进入时，如何恢复未完成会话和已有观察？
- 证据摘要、payload、observations 是否经过同一个验证器？

## 3. 范围与非目标

### 范围内

- 只修改 `pentora/agent/artex/` 相关实现及 `pentora/agent/core/` 中必要的 transcript/tool 支持。
- 必要的 `EngineRuntime` 小接口对接（例如读取/消费 planner 进度、wake、tool 事件）可以改，但不重写调度架构。
- 复用现有数据库表、activity JSONB、exploration_nodes/edges。
- 保留 Pydantic 严格输出、GoalProof 事务、token fencing、证据验证和现有测试。

### 非目标

- 不新增数据库表或迁移数据库版本。
- 不新增 Manager/独立调度器。
- 不引入 ARTEX 的外部渗透工具、流量捕获、Finding traffic binding、沙箱 runner。
- 不自动恢复跨任务/跨运行业务执行；不改变 TaskService.recover 的 interrupted 语义。
- 本轮不扩展真实目标、外部网络、系统命令。
- 不删除已经实现的 Planner/Worker 基础能力。

## 4. 工作计划

### WP1：Planner 规划记忆（Todo + 状态）

**目标：** 让 Planner 的跨轮连续性不只依赖数据库投影，而是拥有可读取、可修改、可持久化的规划 Todo。

**文件：**

- `pentora/agent/artex/models.py`
- `pentora/agent/artex/repository.py`
- `pentora/agent/artex/planner.py`
- `pentora/agent/tests/test_artex_runtime.py`

**设计：**

- 复用 activity JSONB，新增 kind：
  - `planner_todo`
  - `planning_progress`
  - `planning_wait`
  - `planning_retry`
- Planner 输入增加：
  ```json
  {
    "todos": [
      {"id": "t1", "text": "核对缺失记录", "done": false, "goal_id": 12}
    ],
    "previous_progress": {
      "fingerprint": "...",
      "open_goals": 2,
      "ready_work": 1,
      "running_work": 1,
      "completed_delta": 1,
      "valid_wait": false
    }
  }
  ```
- 允许 Planner 在计划结果中更新 Todo（新增/完成/删除）；Todo 不等于 Goal，不得用它代替 Goal 证明。
- Todo 必须持久化并可重启后读取，必须归属 task/run。

**验收：**

- Todo 可跨 `plan_round` 读取；
- 重复轮次不重复创建相同 Todo；
- Todo 变更写 activity，不在普通 HTTP 查询泄露敏感内容；
- Todo 不影响 GoalProof 权限，不能凭 Todo 完成 Goal；
- 同一任务重启后 Todo 可读；不自动恢复执行。

### WP2：规划前后实际进展判断

**目标：** Planner 每轮返回进展前，基于实际数据库状态比较前后快照，而不是仅看模型 `intents`/`proofs` 数量。

**设计：**

新增 `PlanningSnapshot`：

```text
fingerprint
goal_total/open/met/abandoned
intent_total/open/running/paused/blocked/exhausted/done
fact_confirmed/unverified
proven_count
wait_active
```

流程：

1. `before = snapshot()`；
2. 模型多 turn 产生动作；
3. `after = snapshot()`；
4. 比较：
   - 新增 open/running Intent；
   - Goal 从 open → met；
   - Fact 新 confirmed / proves 新关系；
   - worker 在本轮完成 Intent；
   - wait 是否有效且仍存在；
5. 只有真实状态变化才算 `progress`；
6. 状态没有变化且无有效 wait → `no_progress`；
7. 有 running/open work 时不得判失败；
8. 发生 `planning_retry` 时记录 failure reason、attempt、snapshot。

**验收：**

- 重复证明不计 progress；
- 重复 Intent 不计 progress；
- 模型返回 progress 但数据库无变化 → 不能继续算 progress；
- Worker 正在执行时 Planner 返回 no_progress 不会导致任务失败；
- 每次进度有 before/after fingerprint 和 delta 记录；
- 失败重试和恢复依据来自持久化状态，不是临时计数。

### WP3：Planner 业务错误反馈和恢复

**目标：** 把无效 parent、非法 wait、重复证明、无效 proof、业务约束冲突作为模型下一轮可见反馈，而不是仅抛错。

**设计：**

- 保留 `ArtexError.code`，不把内部异常字符串给模型；
- `apply_plan` 异常：
  - 记录 `planning_action_error` activity；
  - 将 `feedback` 写入下一模型 turn；
  - 允许 Planner 在剩余 turn 修正；
  - 超出 turn 预算后按 no_progress/retry 处理；
- 非业务异常（DB/网络/Provider）继续按技术错误分类。

**验收：**

- 无效 parent 后下一轮能重试合法 parent；
- 无效 wait 不静默接受；
- 重复 proof 返回 false，不制造 progress；
- 业务错误码可被 Planner 读取；
- 技术错误不伪装成业务反馈。

### WP4：Worker 统一 ToolRegistry 和工具审计

**目标：** 把 `observation_tool` 回调升级为受控工具接口，至少有统一 call_id、输入、返回、错误、耗时和执行归属。

**设计：**

- 新增轻量 ToolRegistry（不复制 ARTEX 的完整外部工具系统）：
  ```text
  ToolCall:
    call_id
    intent_id
    tool_name
    request
    status(success|error|denied)
    output_digest
    output_ref/observation_id
    elapsed_ms
  ```
- 首批工具：
  - `observe`：只读观察，返回业务观察；
  - `read_context`：读当前 Intent 关联上下文；
  - 后续再增加 `record_fact`/`record_finding`，本轮不接真实安全工具。
- 工具调用必须持久化 activity：
  - `worker_tool_call` / `worker_tool_result`；
  - metadata 只存脱敏摘要、digest、call_id、intent_id、status，不存未筛选敏感正文。
- 工具调用和 AgentSession/Transcript 关联：
  - Worker 只能通过 ToolRegistry 调工具；
  - 业务写回仍由 Worker/Engine 的 controlled transaction 完成；
  - 工具失败进入模型反馈，由模型决定重试/修改/review。

**验收：**

- 同一 Intent 工具调用可追溯 call_id 和结果摘要；
- 工具失败不会自动伪造成功；
- 模型收到失败反馈后可重试；
- 权限不足/未知工具被拒绝；
- 工具调用不能改变 Goal state；
- 工具输入/输出不会通过普通 HTTP 查询泄露原始敏感内容。

### WP5：Worker 中间产出与结果模型

**目标：** 让 Worker 能保留过程成果，并明确返回终止原因和成果统计。

**设计：**

新增运行结果：

```text
WorkerResult:
  state: done | blocked | exhausted | stopped
  reason_code
  observations
  fact_ids
  write_counts:
    observations
    facts
    findings
    tool_calls
```

- 允许 Worker 在 `observe` 后提交中间 `working_fact`（或 activity fact 记录），但未验证前不能作为 GoalProof evidence；
- 最终 Fact 仍必须经过 `evidence_verifier`；
- 预算耗尽时先转入 wrap-up：
  - 保留已有 observation 和成功写入；
  - 返回 `exhausted`/`budget_exhausted`；
  - 不伪造最终 Fact；
- `write_counts` 由 Engine/activity 记录，不让模型自报。

**验收：**

- Worker 中途 review/预算耗尽仍保留 observations；
- 一次执行可产生多个中间观察和至少一个最终 Fact；
- 未验证 Fact 为 dismissed/unverified，不能被证明；
- 技术异常和业务 review 返回不同 reason_code；
- 执行结果可回查 Fact/Intent 关系。

### WP6：Worker Transcript/上下文连续性

**目标：** 同一 Intent 在相同运行上下文再次进入时恢复会话、观察和历史；不同 run_id 不复用旧会话。

**设计：**

- 保留当前 `TranscriptStore` 可选恢复；
- 需要评估/修改 `AgentSession` 的 `_SESSION_MODES`：
  - 目前 `mock_store` 只对 mock source 开放；
  - 需要为 openai 模式提供显式配置的持久 transcript 能力，或明确将持久恢复限定为 mock/本地模式；
  - 不允许为了恢复跨过 Provider/source 权限边界。
- 恢复后：
  - 从 transcript 恢复模型消息；
  - 从 `worker_observation` activity 恢复观察；
  - 从 repository 恢复 Intent/Goal 状态；
  - 同一 run_id/intent 可继续；新 run_id 创建新会话。
- 上下文裁剪以 `ContextPolicy` 为准，恢复不得绕过配额。

**验收：**

- 同 run 同 Intent 第二次进入能看到上次消息；
- 新 run 不会读取旧 run 会话；
- 恢复后工具审计、观察和 Fact 关系一致；
- 不支持的 source 必须显式报错，不静默降级。

### WP7：预算与 wrap-up

**目标：** 建立角色预算边界，不以无限重试掩盖问题。

**设计：**

- Planner：
  - max_rounds
  - max_model_turns
  - max_input_tokens
  - max_output_tokens
- Worker：
  - max_turns
  - max_tool_calls
  - max_observation_bytes
  - task/remaining time
- `usage` 累积到活动/response，未知计费不冒充 0；
- wrap-up：
  - 预算临近时禁止创建新 Intent/工具调用；
  - 允许模型生成最终 summary；
  - 预算耗尽 settle `exhausted`，保留 observations/write_counts；
  - 不伪造 final Fact/GoalProof。

**验收：**

- token/turn 预算耗尽分别产生明确 reason；
- wrap-up 不重复调用工具；
- 预算耗尽不导致任务自动完成；
- 预算状态可从 activity/usage 复核。

### WP8：GoalsAgent / set_goals

**目标：** 正常创建任务后可以形成 Planner 所需 Goal 节点。

**设计：**

- `GoalsAgent` 是单次 DecomposeGoals，不是长期循环；
- 输入 task.goal/description/constraints；
- 通过结构化 tool 提交 Goal 文本；
- Goal 节点写入由 repository 事务完成，返回真实 goal IDs；
- 不做模型 ordinal 绑定；
- 当前没有完整人工审核 requirement 的情况下，允许 Goal 只作为业务目标文本，不把目标模型输出当验收事实；
- 默认设置可由配置控制是否启用真实模型；未配置 provider 时显式失败，不静默启动。

**验收：**

- 任务创建后可自动建立 Goal 节点；
- Goals 失败/空结果显式失败；
- Goal 节点 ID 可被 Planner 读取；
- 不能创建其他任务的 Goal；
- 不允许通过 Goal 文本扩大 scope/constraints。

### WP9：MainAgent（后置）

**目标：** 人工/主代理提供目标管理、pause/steer/kill/ask_operator，不直接执行 Worker 工作。

**设计：**

- 复用现有 AgentSession/Provider；
- 工具：add/edit/delete goal、steer_work、kill_work、pause/resume、ask_operator；
- MainAgent 的变更写 activity 和 Goal 节点，触发 Planner 事件；
- 人工决策不改写历史事实，不绕过授权。

**验收：**

- MainAgent 可添加/编辑/删除 Goal；
- Planner 收到 goal 事件；
- kill_work 使用 claim token；
- MainAgent 不能直接伪造 GoalProof；
- 人工停止/恢复保持 TaskService 状态机。

### WP10：默认服务装配与真实端到端

**目标：** 新 ARTEX 路径不只在测试工厂里可用。

**设计：**

- `server/engine.py` 增加 `artex_workflow_factory`；
- 从 `llm_profiles`/Provider 配置解析实际可用 provider；
- 默认 `server.__main__` 不无条件读取密钥/接入外部模型；
- 若启用 provider，必须显式配置并在启动/任务创建阶段校验；
- 形成 Goals → Planner → Worker → prove_goal → completed 的默认链路；
- 真实模型验证需显式授权，默认测试仍用 MockLLMProvider。

## 5. 实施顺序

1. **阶段 1**：WP1 Todo + WP2 规划快照/真实进展；
2. **阶段 2**：WP3 业务反馈 + WP7 预算基础；
3. **阶段 3**：WP4 工具审计 + WP5 Worker 中间产出/终止结果；
4. **阶段 4**：WP6 Transcript 连续性；
5. **阶段 5**：WP8 Goals + WP9 MainAgent；
6. **阶段 6**：WP10 默认装配与真实模型验收。

每一步先写复现/负例，再修改，再跑对应模块回归和全量测试。

## 6. 测试与验收

每个 WP 必须同时有：

- 单元/契约测试；
- 真实临时 PostgreSQL + AgentSession + MockLLMProvider 集成测试；
- 负例：
  - 无效 Todo/Goal/Intent；
  - 重复证明/重复 Intent；
  - 工具失败/权限不足；
  - 未验证 Fact；
  - 运行中 Work 被 no_progress 误杀；
  - 预算耗尽 wrap-up；
  - 同 Intent 恢复与新 run 隔离；
  - 跨任务引用；
- 既有 305 项测试继续全部通过；
- `git diff --check` 干净。

最终阶段交付物：

- 代码修改清单；
- 每个 WP 的复现、修复、验收记录；
- 数据完整性、权限、事务、Session/资源释放验证；
- 原始负例和正常对照；
- 仍未解决的差距清单；
- 是否可冻结的本阶段判断。

## 7. 本阶段不承诺完成的内容

- 真实渗透工具、外部目标、Finding traffic evidence；
- 多任务调度器/跨进程 claim TTL；
- 跨重启自动执行恢复；
- 真实模型稳定性和成本验收（除非单独获批并记录）。

本计划只针对 Planner/Worker 内部实现与必要的 Agent/Engine 最小接口，不以重写 Engine/TaskManager 为前提。
