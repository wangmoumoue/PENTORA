# Agent 模块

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
├── engine/
│   ├── engine.py         # Planner + Worker 池 + 运行生命周期
│   └── events.py         # 进程内事件总线
├── providers/
│   ├── base.py           # LLMProvider 协议
│   └── deepseek.py       # DeepSeek OpenAI-compatible Provider
├── service.py            # 应用服务
├── routes.py             # /api/tasks/{id}/agents/*
└── schema.py             # agent_runs / agent_events / tool_usage 状态
```

## 运行流程

1. Goals 从任务 goal 生成 goal 和 allow/deny 约束（LLM 或 fallback）。
2. Planner 读取 goal、fact、intent、资产和范围，生成结构化 Intent。
3. Engine 回收过期 claim，运行 Planner，然后并发启动 Worker。
4. Worker 用 `FOR UPDATE SKIP LOCKED` 原子领取 Intent，发送心跳。
5. Worker 通过 `ToolExecutor` 执行工具；范围、限流、并发、审批和超时由 `ToolPolicy` 统一检查。
6. 工具流水线把资产、Fact、Activity 和原始结果写回双图。
7. Worker 用 claim token settle 为 `done`/`blocked`；Engine 写入 `agent_events` 和 `agent_runs`。

LLM 配置在 `config.json` 的 `llm` 段或 `PENTORA_LLM_*` 环境变量中。未配置密钥时自动使用规则策略。API 密钥不会写入代码或日志。

详细 API 与阶段 5–7 说明见项目根目录 [README.md](../../README.md)。
