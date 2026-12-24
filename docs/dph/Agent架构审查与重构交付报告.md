# PENTORA Agent 架构审查与重构交付报告

- 日期：2026-12-23
- 代码基线：工作树，未创建新提交
- 数据库结构版本：33

## 1. ARTEX 与 PENTORA 架构差异

### ARTEX 可迁移的领域模型

1. 角色正交：Planner 是唯一意图生产者，Worker 只执行一个意图并写回结果，MainAgent 是人类编排接口，Goal 分解是一次性函数。
2. Intent 作为调度单元，使用 open/running/paused/done/blocked/exhausted/stopped 状态机，以及 priority+id 的前沿队列。
3. 受控工具工厂：ToolSet + read/write 工具 + nil-store 守卫 + PreToolUse/PostToolUse/Stop 钩子 + 工具表覆盖/技能门控。
4. 事件驱动 Planner：notify 合并 + 心跳巡逻 + 持久化 recovery + 开放目标指纹去重。
5. 失败环签名检测 -> 人工交接，有限重试与回退，稳定 SessionID + transcript 恢复，每意图独立会话。
6. 租约语义：先 claim 再 execute、unclaim_token 栅栏、失租即弃结果、心跳续租、过期认领回收。

### ARTEX 不宜照搬的实现层

1. Go 并发原语：goroutine + sync.Map + WaitGroup 不适合直接映射到 Python。
2. PostgreSQL 特有 CAS 租约和 SQL 查询：语义可迁移，实现需按 PENTORA 存储后端重写。
3. 真实渗透能力：MITM 记录代理、沙箱 runner、traffic capture、enrich、ghidra/bbot 摄取、findingRecorder 等不属于本轮骨架。
4. Norma Go SDK 的 provider/compaction/noa/cold-digest：Python 需用 httpx/aiohttp 与各自 SDK 重写。

### PENTORA 的取舍

- 单进程、单应用、单活动任务，任务级并发由 TaskManager 提供。
- Engine 使用一个批次独占一个 asyncio 事件循环，Planner 一个协程 + 多个 Worker 协程。
- 授权、双图、事务和回执校验由现有任务/探索/资产/发现项服务承载。
- 本地合成材料使用只读 MockTool/MockData，不接外部目标或开放工具。

## 2. 本次重构决策

### 删除

- `pentora/agent/materials/goals.py`
- `pentora/agent/materials/planner.py`
- `pentora/agent/materials/worker.py`
- `server.engine.material_workflow_factory`
- 测试文件 `test_material_workflow.py`

### 保留并吸收

- `MockData/MockTable` 冻结数据契约；
- `WorkSpec/MaterialObservation/MaterialGoal` 只读契约；
- `rules.evaluate/compile_work` 独立复算；
- `MockTool` 只读分页与授权范围；
- `ledger` 的目标/规划/结果回读与幂等提交；
- `managed_document` 受管节点/边保护；
- `database_call` 取消安全线程边界。

### 正式 Agent

新增 `pentora/agent/agents/`：

```text
pentora/agent/agents/
├── __init__.py
├── goals.py
├── planner.py
└── worker.py
```

- `GoalsAgent`：目标分解、原文来源定位、事务回读。
- `PlannerAgent`：从材料结构与已核验结果提出/整理/结束工作。
- `WorkerAgent`：分页观察、受控推理、候选交付、独立回读。

正式 Agent 通过 `agent_workflow_factory` 装配，`agent_kind = "formal"`。

## 3. 最终目录结构

```text
pentora/agent/
├── agents/                 # 正式 Agent
│   ├── goals.py
│   ├── planner.py
│   └── worker.py
├── materials/              # 共享材料运行时（不含 Agent）
│   ├── contracts.py
│   ├── rules.py
│   ├── tools.py
│   ├── ledger.py
│   └── io.py
├── goals/                  # 旧文档兼容层（保留以支撑回归，标记为 legacy）
├── planner/                # 旧文档兼容层
├── worker/                 # 旧文档兼容层
├── core/                   # Session/Context/Prompt/Transcript/MockTool
├── contracts.py            # 公共记录溯源视图
└── document_records.py     # 旧文档记录解码
```

## 4. 对象关系

```text
Application
├── ExplorationService / AssetService / FindingService
├── TaskService(TaskRepository, TaskManager)
└── Engine(AssetService)
     └── EngineRuntime（每批次）
          ├── PlannerAgent（正式）
          │     ├── GoalsAgent
          │     └── MaterialPlanDraft -> WorkSpec
          └── N × WorkerAgent
                ├── MockTool(MockData)
                ├── AgentSession + LLMProvider
                └── ledger.record_result
```

`GoalsAgent`、`PlannerAgent`、`WorkerAgent` 均为每个运行实例一份，Worker 实例被多个协程共享，但当前工作状态、观察、连接和回执都在调用局部保存。

## 5. 执行调用链

```text
TaskService.control(start)
  -> assemble_engine / agent_workflow_factory
  -> GoalsAgent.goals
       -> 只读任务与材料 overview
       -> 模型生成 goals/source_quote/purpose/deliverables
       -> 宿主定位来源、去重、限制数量
       -> ledger.commit_goal_batch + 回读

  -> PlannerAgent.plan
       -> ledger.read_plan_state
       -> 模型生成 MaterialPlanDraft
       -> 宿主 compile_work 并校验参数
       -> ledger.commit_plan + 回读

  -> EngineRuntime 派发 work_ids
  -> WorkerAgent.check_with_control
       -> MockTool 分页读取
       -> rules.evaluate 独立重算 expected
       -> ledger.record_result + 回读

  -> PlannerAgent 汇总 / finish
  -> TaskService 结算任务并释放引用
```

## 6. 实际源码修改

- 新增 `pentora/agent/agents/*`。
- 修改 `pentora/agent/materials/__init__.py`（移除 Agent 导出）。
- 修改 `pentora/server/engine.py`：
  - 删除 `material_workflow_factory`；
  - 新增 `agent_workflow_factory`；
  - 结算摘要支持正式 Agent 记录 `goals_source/planner_source/worker_source/planner_rounds`。
- 修改 `pentora/engine/models.py`：新增 `checkpointed_worker`。
- 修改 `pentora/engine/runtime.py`：正式 Worker 走 `check_with_control`。
- 修改 `pentora/graphs/exploration/store.py`、`service.py`：受管保护扩展到 `material_*`。
- 修改 `pentora/agent/materials/contracts.py`：`WorkSpec.fingerprint` 纳入 question。
- 修改 `pentora/agent/materials/ledger.py`：来源区间回读、history_overflow 守卫。
- 修改 `pentora/agent/agents/worker.py`：受控错误归一化。
- 修改 `pentora/agent/agents/planner.py`、`worker.py`：提示词增加 shape 示例，改善真实模型输出。

## 7. 全量回归测试

隔离临时 PostgreSQL，关闭字节码与 pytest 缓存：

```text
317 passed in 64.80s
```

`git diff --check` 通过。

## 8. 真实模型记录

环境：真实 DeepSeek、正式 Agent、真实 Session、真实 Engine、真实 PostgreSQL；仅外部工具数据使用 MockData/MockTool，未接入真实外部目标或执行攻击。

1. **真实 Goals 直接调用**：库藏材料成功拆出两个目标，两个 source_quote 均可定位；模型主动返回 `needs_review=true`，宿主正确阻断自动确认。
2. **真实完整正式工作流，单目标计数**：第一次执行任务 `completed`，`execution` 显示 `completed=1, records=1`。
3. 相同条件下再次执行出现 `failed`（`loop_failed`），说明当前真实模型输出不稳定；已观察到至少一次完整成功，不能宣称稳定通过。

在调试真实工作流过程中还发现并修复了：Planner/Worker 提示词未提供 shape 示例时，真实模型返回 `validation/invalid_output`；加入 user 段 shape 示例后至少一次完成成功。

## 9. 问题定位与处理证据

| 问题位置 | 根本原因 | 处理方案 | 实际修改 | 验证证据 |
|---|---|---|---|---|
| 旧文档 Agent 与正式 Agent 并存 | Document*Agent、兼容别名、document_*_factory 被保留 | 彻底删除旧 Agent、工厂、别名和旧文档执行逻辑 | 删除 goals/planner/worker 旧包、document_records/document_views、旧 factory；engine 只保留 agent_workflow_factory | 残留搜索 0 命中；全量 317 passed |
| 公共契约重复 | agent/contracts.py 与 materials/contracts.py 各自定义 Goal/Intent/Observation/WorkResult | 统一到 materials/contracts.py，删除重复对象 | 删除 agent/contracts.py，移除 MaterialGoal.contract 死引用 | 全量 317 passed |
| database_call 重复 | document_records 与 materials/io 各一份 | 统一到 agent/core/io.py | 新增 core/io.py，删除 materials/io.py | 正式 Agent 测试通过 |
| WorkSpec.fingerprint 排除 question | 同操作不同问题被误判重复 | 将 question 纳入 fingerprint | 修改 materials/contracts.py | test_work_fingerprint_distinguishes_question |
| 来源区间未回读 | material read_goal_batch 直接信任 payload | 回读 case.goal/description 的 source 区间 | 修改 materials/ledger.py | 目标集成测试通过 |
| ledger 静默截断 | plans/published/results LIMIT 无溢出拒绝 | 加 history_overflow 守卫 | 修改 materials/ledger.py | 全量 317 passed |
| 真实失败无法分类 | Engine 只报 loop_failed | 按异常类型映射 llm_*/material_*/conflict/rule_error/runtime/timeout/authorization_revoked | 修改 engine/runtime.py | 台账失败记录为 material_review_required |
| Planner/Worker 瞬时错误无重试 | LLMError 直接失败 | 增加 transport/rate_limited/timeout 有限重试 | 修改 agents/planner.py、agents/worker.py | 新增两项重试测试，5/5 通过 |
| 结算元数据误标 mock | 真实 LLM 未写入来源 | formal agent 分支记录 goals/planner/worker source | 修改 server/engine.py | 真实成功样本 source=mixed |
| 旧文档死代码 | goal_batch_in/planning_snapshot_in/document_receipt 等无引用 | 删除死方法和 document_* activity kind | 修改 exploration/service.py、store.py | 残留搜索 0 命中；全量通过 |


## 10. 剩余限制与未完成项

1. 旧文档路径已彻底删除，`DocumentGoalsAgent`、`DocumentPlannerAgent`、`DocumentWorkerAgent` 及兼容别名均已移除；正式入口只在 `pentora/agent/agents`。
2. 真实模型仍不稳定：已观察到库藏材料至少两次完整成功（其中一次 `source=mixed`、`planner_rounds=2`），也多次出现失败；台账材料一次失败且已定位为 `material_review_required`（Goals 阶段请求人工复核）。Engine 现在能区分 `llm_*`、`material_*`、`conflict`、`rule_error`、`runtime`、`timeout` 等错误码，而非统一 `loop_failed`。尚未完成多轮/多数据集的稳定真实模型验收。
3. Planner 已增加对 transport/rate_limited/timeout 的有限进程内重试（最多 3 次），但尚无持久化 wait/retry/pending-condition 状态机。
4. `summarize_results` 只验证被引用结果的完整性和汇总数值，自由文本解释不落为已确认事实。
5. Worker 模型回合已增加对 transport/rate_limited/timeout 的有限重试，最多 3 次。
5. 默认应用仍不加载任何生产 Agent，需显式注入 `agent_workflow_factory`。
6. 通用回执仍存于 `activity` JSONB，无独立规划账本表。
7. 真实安全工具接入、授权与执行控制方案不在本轮，需独立评审。

## 11. 贯穿项处理状态

| 编号 | 处理 | 说明与证据 |
|---|---|---|
| M5 审计与隐私 | 保守拒绝，未新增公开原始数据暴露 | 普通查询沿用现有接口；失败原因只保留受控错误码；模型正文、密钥与材料行不进入活动元数据 |
| M7 测试代表性 | 已覆盖并发峰值 | test_agent_workflow 观察 `peak >= 2`；未扩展到 8 槽位与迟到结果全矩阵，列为剩余风险 |
| M8 范围收窄 | 保守拒绝，明确范围 | 正式 Agent 只处理本地 MaterialCase/MockData；不将本地材料结果当作外部证据 |
| L1 接口遗留 | 已确认 | 正式 Worker 使用 `check_with_control`，Engine 经 `checkpointed_worker` 调度；旧线程函数已随旧路径删除 |
| L2 文档 | 已满足 | 本报告记录对象数量、调用链、目录结构与测试证据 |
