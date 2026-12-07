# M1.6：探索链路对齐 ARTEX

> 对应对比表中的四个前链路差异：进入探索、规划与执行、事件进入下一轮、结束探索。
>
> 仍然不做：transcript 续跑、完整 fail-closed proof、budget/compaction、steer/kill、真实扫描器。

## 1. 进入探索

### 之前

```text
TaskRunner.start()
  → 总是 publish task.start
  → Planner 先规划一轮
```

### 现在

```text
TaskRunner.start()
  → 读取当前探索
  → 已有 open/running Intent：不投 task.start
       → 回收过期 running claim
       → Worker 直接领取执行
       → worker.result 事件唤醒 Planner
  → 没有 Intent：才投 task.start
```

代码：[engine/runner.py](pentora/agents/engine/runner.py) `start()`。

这对应 ARTEX `Engine.Run` 的：

```text
if HasRunnableOrRunningIntent() { 不 Notify }
else { t.Notify() }
```

避免“已有种子 Intent 时还先跑一轮空规划”。

## 2. Goals 独立

### 之前

常驻 Runner 不调用 Goals Agent；Planner 在缺 Goal 时补一个默认 Goal。

### 现在

```text
planner_loop
  → context.goals 为空
  → GoalAgent.decompose(task_id)
  → 重新加载 context
  → PlannerAgent / Planner
```

对应 ARTEX 的独立 goals 角色。`/agents/round` 也先运行 GoalsAgent，再进入 PlannerAgent。

## 3. Planner 多轮工具循环

### 之前

`Planner.plan()` 一次 LLM completion，输出结构化 Intent。

### 现在

Provider 支持 `chat` 时，使用 `PlannerAgent`：

```text
system: PlannerAgent 规则
user:   当前图状态 + 本轮触发事件

loop:
  graph_overview
  add_intent
  prove_goal
  add_hint
  → observation 回到模型
  → 直到没有 tool_calls / max_turns
```

代码：[planner/agent.py](pentora/agents/planner/agent.py)。

新增工具：

| 工具 | 作用 |
| --- | --- |
| `graph_overview` | 读取 goals/facts/intents/assets/scope/constraints |
| `add_intent` | 创建 Intent，校验工具与参数 |
| `prove_goal` | 用同任务的 Fact/Finding 证明 Goal |
| `add_hint` | 写入 hint 节点 |

事件进入规划：`PlannerAgent.plan(task_id, events)` 把 `worker.result` / `finding.created` / `asset.discovered` 放进本轮 user prompt，对应 ARTEX 把 trigger event 传给 Planner。

没有 chat provider 时仍回退到 `Planner` 单次策略。

## 4. 结束判定

### 之前

“没有生成新 Intent，且没有活跃 Intent”= 完成。

### 现在

```text
PlannerAgent.prove_goal() 把 Goal 置为 met

TaskRunner._decide()
  → 没有 open Goal：
       没有活跃 Intent/Worker → done
       还有活跃 Intent → 等它们结束
  → 还有 open Goal：
       Planner 没有创建新方向且没有活跃工作 → paused（等操作者/心跳）
```

对应 ARTEX 的 Goal 达成判定 + 无 Goal 时等待已投入 Intent 的分支。

`prove_goal` 当前校验：

- Goal 属于当前任务且 open；
- Evidence 必须是同任务的 Fact/Finding；
- Finding 不是 false_positive / duplicate / ignored。

还没有 ARTEX 的 traffic 绑定与 fail-closed 引用校验，这属于 M3。

## 5. 入口统一

`/agents/round` 不再使用 LangGraph，直接：

- `PlannerAgent.plan()`；
- worker 池调用 `Worker.run_agent()`；
- 返回 `RoundResult`。

`/agents/run` 与 `/agents/round` 不再是“一个多轮、一个单次”。

## 6. 验证

新增测试：

- `test_run_lets_existing_intent_execute_before_planning`：已有 Intent 时先执行、后规划；
- `test_planner_agent_adds_intent`：PlannerAgent 工具循环创建 Intent；
- `test_planner_agent_proves_goal_with_fact`：`prove_goal` 关闭 Goal；
- `test_worker_agent_runs_multiple_turns`：Worker 多轮工具。

全量：`53 passed`。

## 7. 仍未对齐 ARTEX

| 差距 | 状态 |
| --- | --- |
| Worker transcript 断点续跑 | 未做 |
| Planner steer/kill、TodoWrite、worker trace | 未做 |
| fail-closed proof / traffic 证据 | 未做（M3） |
| token/turn 预算、compaction、wrap-up | 未做（G7） |
| 真实扫描器与 Bash | 未做（M2） |
| 工具输出 nonce untrusted boundary | 未做（G8） |
