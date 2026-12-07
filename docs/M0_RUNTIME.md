# M0：常驻执行内核

> 注：M1 已把本文的连续轮次循环升级为事件驱动，最新语义见 [M1_EVENT_DRIVEN.md](M1_EVENT_DRIVEN.md)。

> 对应差距分析中的 G1（持久运行与恢复）。本文记录 M0 的落地范围、运行语义和边界；不涉及 M1 的多轮 Agent 循环、M2 的真实工具、M3 的证据与证明。

## 1. 目标

把 `POST /run` 从“在 HTTP 请求内同步跑有限轮次”改成：

```text
HTTP 只负责启动/唤醒/暂停/停止
后台 runner 负责持续推进
状态写入 agent_runs.checkpoint
进程崩溃后启动时恢复
```

## 2. 组件

```text
pentora/agents/engine/
  supervisor.py   进程级 supervisor，维护 task_id -> TaskRunner
  runner.py       每个任务一组 planner/sweep/worker 线程，推进并写 checkpoint
  inbox.py        每任务 TaskInbox / debounce
```

挂载点：

```text
pentora/server.py       lifespan 启动 supervisor.recover()，关闭时 shutdown()
pentora/agents/routes.py       POST /run -> 202
pentora/tasks/routes.py        control -> supervisor.pause/stop/wake
pentora/agents/store.py        start_run/checkpoint/heartbeat/finish
pentora/agents/schema.py       迁移 30
```

## 3. 运行语义

### 3.1 启动

```text
POST /api/tasks/{id}/agents/run
  → supervisor.ensure()
  → 创建 agent_runs(state=running, heartbeat_at=now(), checkpoint={})
  → 启动 planner / claim-sweep / worker 线程组
  → 立即返回 202 {"accepted": true, "run": {...}}
```

同一个任务重复调用 `ensure()` 时，如果 runner 还活着，只 `wake()`，不会创建第二个 run。

### 3.2 推进

M1 起，TaskRunner 的 planner 与 worker 分开：

```text
planner_loop:
  等 task inbox（debounce）
  → Planner.plan()
  → 决策 done / paused / replan / continue
  → save_checkpoint()

worker_loop × max_workers:
  → Worker.run_agent()  # claim 一个 Intent，多轮工具循环
  → publish worker.result / finding.created / asset.discovered

claim_sweep_loop:
  → 定时回收过期 Intent claim
```

`checkpoint` 字段（M1）：

```json
{
  "round_no": 3,
  "created_intent_ids": [12, 13],
  "considered": 2,
  "plan_completed": false,
  "plan_reason": "创建 2 个 Intent",
  "events": ["worker.result", "asset.discovered"],
  "active_intents": 1,
  "active_workers": 1,
  "decision": "continue",
  "waiting_reason": "",
  "rounds": 3
}
```

### 3.3 暂停/恢复/停止

```text
POST /control {"action":"pause"}
  → tasks.status = paused
  → supervisor.wake()
  → runner 在计划/事件边界进入等待

POST /control {"action":"resume"}
  → tasks.status = running
  → supervisor.wake()
  → runner 从等待处继续

POST /control {"action":"stop"}
  → tasks.status = stopped
  → supervisor.stop()
  → runner 在计划/事件边界结束，run.state = stopped
```

M0 不能在工具执行中途 kill；只能在轮次边界停。

### 3.4 重启恢复

服务启动时：

```text
supervisor.recover()
  → 把遗留的 running/queued run 标记为 interrupted
  → 对仍为 running 的任务创建新 run
  → 新 runner 从当前双图状态继续
```

崩溃（kill -9、进程被杀）留下的 `running` run 会被恢复；正常关闭会把 run 置为 `paused`，下次需要 `POST /run` 继续。

### 3.5 心跳

runner 在等待时更新 `agent_runs.heartbeat_at`，默认 30 秒；`PENTORA_AGENT_HEARTBEAT_SECONDS` 可调。

## 4. 数据

迁移 30：

```sql
ALTER TABLE agent_runs
    ADD COLUMN lease_owner TEXT,
    ADD COLUMN heartbeat_at TIMESTAMPTZ,
    ADD COLUMN checkpoint JSONB NOT NULL DEFAULT '{}',
    ADD COLUMN cancel_reason TEXT;

-- state 增加 queued / interrupted
-- max_rounds 上限 10 -> 1000，默认 3 -> 100
```

`GET /api/tasks/{id}/agents/runs` 现在会返回 `checkpoint`、`heartbeat_at`、`lease_owner`、`cancel_reason`。

## 5. 配置

| 环境变量 | 默认 | 用途 |
| --- | --- | --- |
| `PENTORA_MAX_RUNNING_TASKS` | 4 | 同时运行的 runner 上限 |
| `PENTORA_AGENT_HEARTBEAT_SECONDS` | 30 | 等待期间的心跳间隔 |

`max_rounds` 是安全阀，不是任务寿命；真正的终止条件是任务状态、`plan.completed` 或人工停止。

runner 还有一个轻量无进展保护：连续 2 轮没有新增 Fact/资产、也没有新增完成 Intent 时，run 置为 `paused`，避免 Planner 重复生成 Intent 导致空转。

## 6. 验收

```bash
PENTORA_TEST_PG_DSN='postgresql://user:pass@127.0.0.1:5432/postgres' \
  .venv/bin/python -m pytest -q
```

M0 新增：

- `POST /run` 返回 202，后台继续执行；
- `checkpoint` 有轮次、Intent、Worker 状态和决策；
- kill 进程后启动，`recover()` 把旧 run 标记 `interrupted` 并启动新 run；
- 非 running 任务返回 409。

## 7. 已知边界

- Intent 级恢复，不是工具执行到一半的精确续跑；崩溃时在跑的工具可能重试一次。
- 单进程 supervisor；多进程部署时不做跨进程租约。
- 正常关闭会 pause，不自动 resume。
- `max_rounds` 耗尽后 run 为 paused，需要再次 `/run`。
- 多轮 Agent、真实扫描器、证据与证明分别属于 M1–M3。
