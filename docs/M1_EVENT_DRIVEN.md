# M1：事件驱动运行时

> 对应差距分析中的 G1/G2 的执行层部分。M1 把 M0 的“连续轮次循环”升级为 ARTEX 风格的 per-task notify 循环：Planner 与 Worker 分离，Worker 完成后发事件，Planner 被事件唤醒并去抖后规划。
>
> Worker 多轮工具循环见 [M1_5_WORKER_AGENT.md](M1_5_WORKER_AGENT.md)；Planner 多轮与 Goal 驱动收敛见 [M1_6_LOOP_PARITY.md](M1_6_LOOP_PARITY.md)；仍未做：真实扫描器、证据与证明。

## 1. 结构

```text
TaskRunner
  ├─ planner thread
  │    ├─ 等 task inbox（debounce 0.8s）
  │    ├─ Planner.plan()            # 只规划，不执行
  │    └─ 写 checkpoint
  ├─ worker thread × max_workers
  │    ├─ Worker.run_agent()        # claim 一个 Intent，多轮工具循环
  │    └─ 发 worker.result / finding.created / asset.discovered
  └─ TaskInbox
       ├─ task.start
       ├─ worker.result
       ├─ finding.created
       ├─ asset.discovered
       ├─ task.wake
       └─ heartbeat
```

代码：

```text
pentora/agents/engine/
  inbox.py       TaskInbox / TaskEvent
  runner.py      planner_loop + claim_sweep_loop + worker_loop + debounce
  supervisor.py  TaskSupervisor / Engine，task_id -> TaskRunner，启动恢复
```

## 2. 事件流

```text
start
  → task.start
  → planner 规划出 Intent
  → worker claim / execute
  → worker.result（含 fact_node_id / finding_ids / asset_ids）
  → finding.created / asset.discovered（可选）
  → planner 被唤醒
  → debounce 合并突发事件
  → 下一轮 plan
```

实测事件顺序（task 6，rule planner）：

```text
plan.completed  round 1  created [67]
worker.result   dns_lookup, assets [1,2]
asset.discovered
plan.completed  round 2  completed true
```

## 3. Debounce 与心跳

- `PENTORA_PLANNER_DEBOUNCE_SECONDS` 默认 `0.8`：第一个事件到达后，再等 0.8s 收集同一批 Worker 完成/Finding/资产事件，只规划一次。
- `PENTORA_PLANNER_HEARTBEAT_SECONDS` 默认 `300`：没有事件时也定期唤醒 Planner 做巡检。
- quiet mode：任务 `plan_quiet_mode=true` 且仍有活跃 Intent 时，纯心跳唤醒不规划，避免空转。
- `PENTORA_AGENT_HEARTBEAT_SECONDS` 默认 `30`：runner 等待期间更新 `agent_runs.heartbeat_at`。

## 4. 收敛

Planner 每轮写 checkpoint：

```json
{
  "events": ["worker.result", "asset.discovered"],
  "rounds": 2,
  "decision": "done",
  "active_intents": 0,
  "active_workers": 0,
  "plan_completed": true
}
```

判定顺序：

1. `plan.completed && active_intents==0 && active_workers==0` → `done`；
2. 没有新 Intent、也没有活跃工作，但 plan 是在旧快照上算的（worker 刚结束）→ `replan`，立即再规划一次；
3. 连续 2 轮没有新增 Fact/资产/完成 Intent → `paused`（无进展保护）；
4. 达到 `max_rounds` → `paused`（安全阀）。

## 5. 与 ARTEX 的对应

| ARTEX | PENTORA M1 |
| --- | --- |
| `t.NotifyDone(intent.ID)` 唤醒 planner | `TaskInbox.publish("worker.result")` |
| `t.notify` + 800ms timer debounce | `TaskInbox.wait(debounce=0.8)` |
| planner loop + worker goroutines | planner thread + worker threads |
| heartbeat 巡检 | `PENTORA_PLANNER_HEARTBEAT_SECONDS` |
| quiet mode | `plan_quiet_mode` + 活跃 Intent 跳过 |
| `drainTriggers` 合并 done/finding | inbox 批量事件 |

差异：

- ARTEX 的 Worker 是多轮工具 Agent；PENTORA M1.5 已实现同样的“一个 Intent 多轮工具”循环。
- ARTEX 有 `steer_work`/`kill_work`；PENTORA 只有任务级 pause/stop。
- ARTEX 有 transcript 断点续跑；PENTORA 仍是 Intent 级恢复。

## 6. 验证

- `tests/test_runtime_supervisor.py`
  - 202 异步启动；
  - 事件顺序 `plan.completed → worker.result → plan.completed`；
  - inbox debounce 合并突发事件；
  - 崩溃后 `recover()`。
- 全量：`50 passed`。

## 7. 配置汇总

| 环境变量 | 默认 | 用途 |
| --- | --- | --- |
| `PENTORA_MAX_RUNNING_TASKS` | 4 | 并发任务上限 |
| `PENTORA_AGENT_HEARTBEAT_SECONDS` | 30 | runner 心跳 |
| `PENTORA_PLANNER_HEARTBEAT_SECONDS` | 300 | Planner 巡检 |
| `PENTORA_PLANNER_DEBOUNCE_SECONDS` | 0.8 | 事件合并窗口 |
| `PENTORA_INTENT_TTL_SECONDS` | 300 | Intent claim 租约 |
| `PENTORA_INTENT_SWEEP_SECONDS` | 30 | 过期 claim 回收间隔 |
