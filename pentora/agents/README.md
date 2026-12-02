# Agent 模块

Agent 循环由 **LangGraph** 编排，角色实现仍保持独立模块：

```
pentora/agents/
├── contracts.py          # Planner/Worker/Engine 共享数据结构和协议
├── context.py            # 任务、探索、资产、范围快照
├── store.py              # Goal/Intent 创建、claim/settle、心跳、事件、运行记录
├── goals/
│   ├── agent.py          # Goals：目标拆解和约束提取
│   └── prompts.py        # 中文 Goals 提示词
├── planner/
│   ├── planner.py        # Planner 主流程
│   ├── rules.py          # 确定性规划策略（fallback）
│   ├── llm.py            # DeepSeek/LLM 规划策略
│   └── prompts.py        # 中文 Planner 提示词
├── worker/
│   ├── worker.py         # claim、心跳、重试、执行、settle
│   ├── rules.py          # 确定性工具选择
│   ├── llm.py            # DeepSeek/LLM 工具选择
│   └── prompts.py        # 中文 Worker 提示词
├── main_agent.py         # Main Agent 操作者交互
├── graph/
│   ├── state.py          # LangGraph AgentGraphState
│   └── graph.py          # prepare → goals → plan → execute → evaluate
├── engine/
│   ├── engine.py         # 调用 LangGraph，维护 agent_runs 生命周期
│   └── events.py         # 进程内事件总线
├── providers/
│   ├── base.py           # LLMProvider 协议
│   ├── deepseek.py       # DeepSeek OpenAI-compatible Provider
│   ├── pool.py           # Provider 池/失败切换
│   └── recording.py      # LLM 调用记录
├── service.py            # 应用服务
├── routes.py             # /api/tasks/{id}/agents/*
└── schema.py             # agent_runs / agent_events / tool_usage 状态
```

## LangGraph 编排

`AgentEngine` 构造两个编译后的图：

- `round_graph`：`prepare → goals → plan → execute`
- `run_graph`：`prepare → goals → plan → execute → evaluate → (plan | END)`

节点职责：

1. `prepare`：加载任务上下文，回收过期 claim。
2. `goals`：没有 goal 时运行 GoalAgent。
3. `plan`：调用装配了 LLM/规则策略的 Planner。
4. `execute`：并发启动 Worker，领取并执行 Intent。
5. `evaluate`（仅 `run`）：根据计划完成度、Worker 状态、轮次预算和任务状态决定继续或结束。

HTTP API 和既有 `RoundResult`/`RunResult` 契约不变。LangGraph 只负责控制流；资产、Fact、Finding、Activity 的写回仍在工具流水线和 `AgentStore` 中完成。

## 运行流程

1. Goals 从任务 goal 生成 goal 和 allow/deny 约束（LLM 或 fallback）。
2. Planner 读取 goal、fact、intent、资产和范围，生成结构化 Intent。
3. LangGraph `execute` 节点并发启动 Worker。
4. Worker 用 `FOR UPDATE SKIP LOCKED` 原子领取 Intent，发送心跳。
5. Worker 通过 `ToolExecutor` 执行工具；范围、限流、并发、审批和超时由 `ToolPolicy` 统一检查。
6. 工具流水线把资产、Fact、Activity 和原始结果写回双图。
7. Worker 用 claim token settle 为 `done`/`blocked`；Engine 写入 `agent_events` 和 `agent_runs`。

LLM 配置在 `config.json` 的 `llm` 段或 `PENTORA_LLM_*` 环境变量中。未配置密钥时自动使用规则策略。API 密钥不会写入代码或日志。

详细 API 与阶段 5–7 说明见项目根目录 [README.md](../../README.md)。
