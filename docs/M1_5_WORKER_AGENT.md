# M1.5：WorkerAgent 多轮工具循环

> 对应差距分析中的 G2 的 Worker 部分。M1 解决“谁唤醒 Planner”，M1.5 解决“Worker 在一个 Intent 内如何连续行动”。

## 1. 目标

把 Worker 从“一个 Intent 一次工具调用”升级为：

```text
模型选择工具
  → ToolExecutor 执行
  → 观察回到模型
  → 模型再选择
  → 直到完成 / 失败 / 轮次耗尽
```

## 2. 结构

```text
engine/runner.py
  worker_loop
    → Worker.run_agent()
        → WorkerAgent.run()
            ├─ provider.chat(messages, tools)
            ├─ tool_calls → ToolExecutor.run()
            ├─ observations → messages
            └─ final text / max_turns / blocked
```

新增文件：

```text
pentora/agents/worker/agent.py     WorkerAgent / AgentOutcome
pentora/agents/worker/tools.py     TOOLS → OpenAI function schemas
```

Prompt：

```text
WORKER_AGENT_SYSTEM_PROMPT        多轮工具 Agent 规则
build_worker_agent_prompt()       goal / intent / anchors / scope / constraints
```

## 3. 消息循环

```text
system: WorkerAgent 规则
user:   当前 Intent、锚定资产、范围、约束

repeat:
  assistant: tool_calls[K]
  tool:      每个工具调用的 observation
  assistant: 下一轮决策
until:
  没有 tool_calls → 最终文本 → done
  达到 max_turns → exhausted
  范围/策略拒绝 → blocked
  任务停止 → stopped
```

## 4. 工具与写回

- 工具列表来自 `TOOLS` 的 Pydantic 输入 Schema，自动转成 OpenAI function schema。
- 每次工具调用都经过统一 `ToolExecutor`：范围、allowlist、限流、并发、超时、target gate、审计。
- 采集/安全工具的资产、Fact、Finding 写回仍由 `pipeline` 完成。
- WorkerAgent 汇总所有调用的 `usage_id`、`fact_node_id`、`finding_ids`、`asset_ids`，供事件发布使用。

## 5. 终止状态

| 状态 | 条件 |
| --- | --- |
| `done` | 模型不再调用工具，给出最终文本 |
| `blocked` | 范围/策略拒绝、模型异常、所有路径不可用 |
| `exhausted` | 达到 `max_turns` 或时间预算 |
| `stopped` | 任务被暂停/停止，或 claim 失效 |

## 6. 配置

| 环境变量 | 默认 | 用途 |
| --- | --- | --- |
| `PENTORA_WORKER_MAX_TURNS` | 8 | 单个 Intent 的最大模型轮次 |
| `PENTORA_WORKER_MAX_SECONDS` | 120 | 单个 Intent 的最大执行时长 |
| `PENTORA_INTENT_TTL_SECONDS` | 300 | claim 租约 |

## 7. 兼容

- `Worker.run_agent()` 在 provider 支持 `chat` 时启用多轮。
- 没有 chat provider（规则模式/窄测试）时回退到旧的 `_execute()` 单次工具调用。
- `/agents/worker` 仍使用 `run_once()`，保持旧接口语义。

## 8. 已知边界

- 没有 transcript 持久化，进程重启后不能从对话中间续跑。
- 没有 Planner 对 Worker 的 `steer_work` / `kill_work`。
- 没有 token 预算、compaction、wrap-up。
- 工具输出只做长度截断，还没有 nonce 包裹的 untrusted-output boundary。
- 没有并行执行同一轮内的多个 tool calls（顺序执行）。
- 最终文本不一定证明 Finding；证据/证明仍是 M3。
