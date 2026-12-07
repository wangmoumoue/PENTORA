# Agent 模块

Agent 运行时只有一条路径：`engine/` 的常驻事件驱动引擎。

| 入口 | 实现 |
| --- | --- |
| `POST /agents/run` | `TaskSupervisor` + `TaskRunner`（planner/sweep/worker threads） |
| `POST /agents/round` | 同步调用 `PlannerAgent.plan()` + worker 池 |
| `POST /agents/plan` | 同步调用 `PlannerAgent.plan()` |
| `POST /agents/worker` | 同步调用 `Worker.run_agent()` |

Planner 和 Worker 都需要 chat-capable Provider；没有 `chat` 时直接失败，不回退旧实现。

## 目录

```text
pentora/agents/
├── contracts.py          # IntentDraft、PlanResult、WorkerResult
├── context.py            # 任务、探索、资产、范围快照
├── store.py              # Goal/Intent 创建、claim/settle、心跳、事件、运行记录
├── goals/
│   ├── agent.py          # Goals：目标拆解和约束提取
│   └── prompts.py        # 中文 Goals 提示词
├── planner/
│   ├── agent.py          # PlannerAgent：多轮工具规划
│   └── prompts.py        # 上下文渲染
├── worker/
│   ├── worker.py         # claim/心跳/settle + WorkerAgent
│   ├── agent.py          # WorkerAgent：多轮工具执行
│   ├── tools.py          # TOOLS -> OpenAI function schema
│   └── prompts.py        # 中文 WorkerAgent 提示词
├── main_agent.py         # Main Agent 操作者交互
├── engine/
│   ├── supervisor.py     # TaskSupervisor / Engine，task_id -> TaskRunner
│   ├── runner.py         # planner_loop + claim_sweep_loop + worker_loop
│   └── inbox.py          # TaskInbox / debounce
├── providers/            # LLM Provider / Pool / Recorder（chat）
├── service.py            # 应用服务
├── routes.py             # /api/tasks/{id}/agents/*
└── schema.py             # agent_runs / agent_events / tool_usage 状态
```

## 运行结构

```text
TaskRunner
  ├─ planner_loop
  │    ├─ TaskInbox.wait(debounce=0.8)
  │    ├─ PlannerAgent.plan(events)
  │    └─ checkpoint / heartbeat
  ├─ claim_sweep_loop
  │    └─ 回收过期 Intent claim
  └─ worker_loop × max_workers
       ├─ Worker.run_agent()         # claim 一个 Intent，多轮工具循环
       └─ worker.result / finding.created / asset.discovered
```

要点：

- Planner 和 Worker 是**不同线程**；Worker 完成后通过 inbox 唤醒 Planner。
- Worker 用 `FOR UPDATE SKIP LOCKED` 原子领取 Intent；心跳和 claim token 防止重复执行。
- 一个任务一个 planner loop；不同任务由 `TaskSupervisor` 隔离。
- 并发上限：`PENTORA_MAX_RUNNING_TASKS`（任务数）、`max_workers`（每任务 Worker 数）、`ToolPolicy`（工具并发/速率）。
- Planner/Worker 都是多轮工具 Agent；结束由 Goal 驱动，`prove_goal` 关闭 Goal。
- 尚未做 transcript 续跑、steer/kill、预算/compaction。

## 运行流程

1. Goals 从任务 goal 生成 goal 和 allow/deny 约束。
2. PlannerAgent 读取 goal、fact、intent、资产、范围和触发事件，通过工具创建 Intent 或证明 Goal。
3. Worker 池并发领取 Intent。
4. WorkerAgent 在一个 Intent 内多轮调用工具，读取观察后再决策。
5. 工具通过 `ToolExecutor` 执行；范围、限流、并发、审批和超时由 `ToolPolicy` 统一检查。
6. 工具流水线把资产、Fact、Activity 和原始结果写回双图。
7. Worker 用 claim token settle 为 `done`/`blocked`/`exhausted`，并发布事件。

LLM 配置在 `config.json` 的 `llm` 段或 `PENTORA_LLM_*` 环境变量中。没有 chat-capable Provider 时 Agent 运行会失败，不回退旧策略。

详细 API 与阶段说明见项目根目录 [README.md](../../README.md)；事件驱动见 [M1_EVENT_DRIVEN.md](../../docs/M1_EVENT_DRIVEN.md)，链路对齐见 [M1_6_LOOP_PARITY.md](../../docs/M1_6_LOOP_PARITY.md)。
