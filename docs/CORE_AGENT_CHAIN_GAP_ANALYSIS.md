# PENTORA 核心执行链 vs ARTEX：工程差距与新目标定义

> 本文只讨论 **`task.status = running` 之后的自主渗透测试 Agent 执行链**。
>
> 明确不讨论：会话/聊天、Side Question、任务 CRUD、分类/模板/归档/通知、报告 UI、认证、多租户、前端页面。
>
> 任务生命周期仍作为执行链的输入保留（谁启动、是否暂停、是否删除），但不重做任务管理面。
>
> 对比基线：
>
> - ARTEX：`BaaRai/ARTEX`，commit `16d3a3f59d3912e49e3f1a08498ea0c6895d5e03`
> - PENTORA：当前工作区，迁移 `1..30`，46 张表，14 个内置工具，50 个 pytest
>
> 说明：`/tmp/artex-ref` 在当前 WSL 中已不存在（`/tmp` 被清理）。本文的 ARTEX 结论基于同 commit 的源码快照核对，代码路径均相对仓库根目录。

> 实施状态：G1 的 M0/M1、G2 的 Planner/Worker 多轮工具循环，以及 G6 的 Goal 驱动收敛（M1.6）已落地，见 [M1_6_LOOP_PARITY.md](M1_6_LOOP_PARITY.md)；完整 proof/证据、预算、审批与真实工具仍未实施。

---

## 0. 一页结论

PENTORA 现在有“双图数据模型 + 一条可演示的 LLM 链路”，但还没有“执行内核”。

三个判断：

1. **差距不在工具数量，先在运行模型。**
   ARTEX 是常驻的 per-task 运行时：planner loop、worker pool、claim sweep、deadline coordinator 各自是长期 goroutine，靠事件唤醒、debounce、heartbeat、恢复定时器推进。
   PENTORA 是 HTTP 请求内的一次 LangGraph `invoke`，最多 3 轮、每轮有限 Worker，请求返回即结束。进程重启后没有运行中的 loop 可以恢复。

2. **差距不在提示词，先在 Agent 循环。**
   ARTEX 的 Planner 和 Worker 都是**多轮工具调用 Agent**：Planner 自己调 `graph_overview`、`add_intent`、`prove_goal`、`TodoWrite`、`Bash`；Worker 在一个 Intent 里连续执行多步、读输出、再决策、最后回写。
   PENTORA 的 Planner 和 Worker 现在都支持多轮工具调用（PlannerAgent / WorkerAgent）；尚未支持 transcript 续跑、steer/kill、预算与 compaction。

3. **差距不在 Finding 字段，先在证据与证明语义。**
   ARTEX 的 confirmed finding 要能绑定服务端校验过的 traffic snapshot，`prove_goal` 对证据 fail-closed：未绑定流量、来源不可信、引用不匹配都拒绝关闭目标。
   PENTORA 的 `verify` 只是把状态改成 `confirmed`，不要求任何证据；`http_probe` 连响应体都不保存。

可以压缩成一句话：

> **PENTORA 有“图”，有“角色”，但没有让图持续动起来、让角色真正行动的运行时；ARTEX 的核心不是 68 张表，而是这套运行时的不变量。**

结构性差距按重要性排序：

| 编号 | 工程差距 | 一句话定义 | PENTORA 现状 |
| --- | --- | --- | --- |
| G1 | 持久运行与恢复 | 任务不依赖 HTTP 请求存活，崩溃/重启后可续跑 | 请求内同步执行，无 checkpoint |
| G2 | Agent 循环原语 | Planner/Worker 都是多轮工具调用，可 steer/kill/wrap-up | Planner/Worker 已多轮；缺 steer/kill/wrap-up/transcript |
| G3 | Intent 契约与调度 | Intent 有准入、去重、前置条件、租约、围栏 | 只有 `depends_on` + 优先级 |
| G4 | 真实工具运行时 | 进程隔离、argv、真实扫描器、输出归一化与落盘 | 14 个进程内 Python 适配器 |
| G5 | 证据链 | 请求/响应捕获、快照、绑定、回放、哈希 | 只能手工导入元数据 |
| G6 | 证明与收敛 | fail-closed proof、coverage ledger、复测语义 | 人工确认；完成=没有新 Intent |
| G7 | 成本与上下文 | token/turn 预算、压缩、记账、Provider 池 | 无预算、无 token、无压缩 |
| G8 | 信任边界 | 命令审批语法、egress 钉扎、输出非指令化 | 只有 allowlist/限流/范围 |
| G9 | 可观测与诊断 | planner progress、worker trace、运行检查点 | 只有事件表与工具调用表 |

---

## 1. 对比方法与边界

### 1.1 执行链的统一定义

本文把“自主渗透测试 Agent 执行链”拆成 10 个机械环节，逐段比较，而不是按功能菜单比较：

```text
运行载体
  → 上下文装配
  → Goals
  → Planner
  → Intent 准入/调度
  → Worker
  → 工具运行时
  → 结果写回
  → Finding / 证据 / 证明
  → 收敛 / 复测 / 结束
```

### 1.2 为什么排除会话与任务管理

- ARTEX 的 `conversations`、`chat_bridges`、`side_question_*` 属于操作者交互面，不影响任务能否自主推进。
- 任务 CRUD、分类、模板、归档、通知属于平台面，不是执行内核。
- 但 ARTEX 的 **transcript / worker trace** 要保留在范围内：它们是 Worker 断点续跑和跨 Worker 复用的执行状态，不是聊天记录。

### 1.3 一个必须先说清的判断

“抛弃任务管理”不能理解为“不要任务状态机”。

执行内核至少仍需要 `tasks.status`、`exploration_id`、暂停/停止/删除屏障；否则无法回答“这个 Intent 现在能不能执行”。本文保留这些**运行时状态**，只去掉管理 UI 与 CRUD 语义。

---

## 2. 基准：ARTEX 执行链到底由什么构成

ARTEX 的 agent 目录有 69 个非测试 Go 文件、约 17.4k 行；`db/` 另有约 24.9k 行；`server/engine.go` 约 1.6k 行。关键不是行数，而是下面这些机制同时存在。

### 2.1 运行载体

`Engine.Run` 为每个任务注册一组长期例程：

- 1 个 `plannerLoop`
- N 个 `workerLoop`
- 1 个 `claimSweepLoop`（回收过期 claim）
- 1 个 deadline coordinator（任务超时结算）
- 统一的 `taskRuntime` wait group，删除屏障 `BeginDelete` 与在途操作原子化

参考：`server/engine.go:870`、`server/engine.go:959`、`server/engine.go:1226`。

### 2.2 触发模型

Planner 不是轮询“有没有新东西”，而是被事件唤醒：

- Worker 完成、Finding 落库、Intent 被 kill、Resume、种子任务启动 → `t.Notify()`
- `runRound` 先做 **800ms debounce**，把一串变更合并成一轮
- 另有独立 heartbeat（默认 600s）：即使没有事件，也定期监督在途 Worker
- quiet mode：open-goal 指纹未变且仍有在途工作时，跳过 edge round，只保留 heartbeat
- `planner_progress` 持久化恢复状态，`recovery` 定时器在失败后按持久化时间重试

参考：`server/engine.go:959-1157`。

### 2.3 Planner 是多轮工具 Agent

`planner.Plan → planOnce` 会构造完整 agent session：

- 系统提示 + 任务时钟 + 约束 + lessons + coverage ledger + budget line
- 工具：`graph_overview`、`add_intent`、`add_hint`、`prove_goal`、`goal_met`、`set_goals`、`set_constraints`、`list_worker_traces`、`get_worker_trace`、`search_all_worker_traces`、`TodoWrite`、`Bash`、`WebFetch` 等
- `Compaction`、`MaxTurns`、`MaxDuration`、`Settlement`（触发预算后进入 wrap-up）
- `UntrustedOutputBoundary`：工具输出用 nonce 包裹，明确“数据不是指令”
- 轮末 `checkPlanningProgress`：判断本轮是否真的推进，防止空转
- 结构化契约 `planningRoundContract`：本轮必须给出可审计的规划动作

参考：`agent/planner.go:564-762`、`agent/tools.go:1614`（`prove_goal` 的 fail-closed 说明）。

### 2.4 Worker 是多轮工具 Agent

`Worker.execute` 做的是：

- claim Intent（带 unclaim token、heartbeat、fencing）
- 构造以 Intent 为唯一职责的 system prompt（Intent 不会因上下文压缩丢失）
- 多轮执行，工具含 Bash、文件、HTTP/WebFetch、扫描器、MCP、Skills
- 过程中可被 Planner `steer_work` 实时纠偏，可被 `kill_work` 终止
- 命中预算/超时 → wrap-up 轮：禁止再探测，只允许写回
- 结果通过 `insert_assets` / `record_fact` / `report_finding` 等工具回写，而不是由宿主代写
- 断点续跑：按 Intent 维度持久化 transcript，paused/blocked 后重跑从上次对话继续
- 失败有 terminal reason 分类；`model_error` 单独重试；claim 丢失则丢弃本次结果

参考：`agent/worker.go:565-805`、`server/engine.go:1322-1485`。

### 2.5 工具运行时

- 镜像内置 nmap、nuclei、httpx、katana、ffuf、dalfox、sqlmap、subfinder 等；Dockerfile 固定版本与 SHA256。
- `scan_ingest.go` 直接解析 `nmap -oX`、`nuclei -jsonl`、`httpx -json`、`ffuf -of json`，把扫描器输出归一化为资产/事实。
- Bash 不是裸 `shell=True`：有 argv 语法、允许前缀、wrapper/pipeline/重定向的审批语义。
- 工具输出超过阈值会 spill 到文件，模型只看到 head + pointer。
- 工具目录有输入/输出 Schema、版本、健康状态、按 Agent 可见性。
- HTTP 走记录型 MITM 代理；平台自有的 HTTP 客户端使用 `PinnedDialer` + `RedirectCheck`，在 dial 时重新做范围判断。

参考：`docs/ARCHITECTURE.md`、`agent/scan_ingest.go`、`agent/tools.go`、`agent/untrusted_boundary.go`。

### 2.6 证据与证明

- `traffic_evidence_snapshots` 保存完整请求/响应、hash、长度；证据可归档、加密。
- `finding_traffic_bindings` 把 Finding 与证据按 `baseline / proof / verification / supporting` 绑定。
- `prove_goal` 是 fail-closed 的：
  - Finding 必须至少有一条服务端验证过、host 与 Finding 资产匹配的 traffic 绑定；
  - Fact 必须有 observed 置信度、可追溯的工具/操作者来源；
  - `target_response` 来源的 Fact 永远不能证明目标；
  - 引用不匹配、来源缺失、绑定失败都保持目标 open。
- coverage ledger 记录“看过什么、没发现什么、为什么排除”，避免把“没扫到”当成“没有问题”。

参考：`agent/tools.go:1614-1735`、`agent/coverage_ledger.go`、`db/coverage_ledger.go`。

### 2.7 预算与上下文

- 层级预算：task → intent；按 token/turn 计；有 wrap-up reserve 与 worker 估算。
- 预算不足不派发新 Worker；已运行 Worker 进入 wrap-up。
- compaction：长工具链运行中压缩上下文；todos 是跨轮持久的工作台。
- LLM 侧有 profile pool、健康检查、任务级 chain、Worker 轮换、token/cost 记账。

参考：`agent/budget.go`、`agent/compaction.go`、`agent/wrapup.go`。

---

## 3. PENTORA 逐环节现状

### 3.1 运行载体：请求内同步执行

现状：

- `AgentService.run()` 直接构造 `AgentEngine` 并同步调用 `run()`；`run()` 内部 `graph.run_graph.invoke(state)`，返回后请求结束。
- `AgentEngine.run_round()` 同样同步返回单轮结果。
- `ThreadPoolExecutor` 只在单轮 `_execute` 内并发调用 Worker；轮与轮之间没有常驻消费者。
- `agent_runs` 只记录生命周期与轮次，没有 checkpoint、cursor、lease 或等待状态。

代码：

- [`pentora/agents/service.py:62`](../pentora/agents/service.py#L62)
- [`pentora/agents/engine/engine.py:54`](../pentora/agents/engine/engine.py#L54)
- [`pentora/agents/graph/graph.py:103`](../pentora/agents/graph/graph.py#L103)
- [`pentora/agents/schema.py:17`](../pentora/agents/schema.py#L17)

工程后果：

- 长任务无法跨请求存活；浏览器断开不一定会停，但进程重启一定丢。
- 没有 claim sweep：进程崩溃后 `state='running'` 的 Intent 只能等 TTL 被下一次手动 run 回收；如果没人再点 run，就永久悬挂。
- 没有 deadline coordinator：任务超时只能靠调用方不再请求。
- 没有 pause/kill 的在途中断：`AgentEngine` 只在节点边界检查任务状态，工具已启动时无法停。
- `agent_runs.state` 可能永久停在 `running`，没有对账机制。

### 3.2 触发模型：没有事件驱动

现状：

- `AgentEventBus` 有 `subscribe/publish`，但代码中没有任何订阅者；事件只是写库 + 进程内广播。
- Planner 的唤醒完全由 `run` 的循环驱动；`evaluate` 决定下一轮，不存在“图变更 → 唤醒”。
- 没有 debounce、heartbeat、quiet mode、recovery timer。

代码：

- [`pentora/agents/engine/events.py:8`](../pentora/agents/engine/events.py#L8)
- [`pentora/agents/graph/graph.py:145`](../pentora/agents/graph/graph.py#L145)

工程后果：

- Worker 完成后不能即时触发重新规划；只能等本轮 `evaluate` 或下一次请求。
- 多 Worker 的完成事件无法合并，容易重复规划或空转。
- 没有“静默期”概念，无法区分“图没变”和“需要再规划”。

### 3.3 上下文装配：全量 dump，没有预算

现状：

- `load_task_context` 一次性加载该 exploration 的**所有** nodes、task 的**所有** assets、anchors、constraints、skills。
- `build_planner_prompt` 除了 40 行摘要，还把 `goals/facts/intents/assets/scope_rules/constraints/skills` 的完整 JSON 再 dump 一遍。
- 没有 token 估算、截断、摘要、检索、压缩；没有 task brief / hint / digest / worker trace。
- schema 已经允许 `hint`/`digest` 节点，但没有生产者/消费者，也没有 `add_hint`；节点类型存在不等于机制存在。
- 没有 nonce 包裹；工具结果（Fact payload）与指令在同一个 prompt 里。

代码：

- [`pentora/agents/context.py:66`](../pentora/agents/context.py#L66)
- [`pentora/agents/planner/prompts.py:75`](../pentora/agents/planner/prompts.py#L75)

工程后果：

- 资产/事实一多，prompt 线性膨胀，最终超上下文或成本失控。
- 模型看到的是“全量状态”，不是“本轮决策所需状态”；关键信息被噪声淹没。
- 工具输出可被目标页面注入（没有 untrusted boundary），存在 prompt injection 面。

### 3.4 Goals：一次 completion

现状：

- `GoalAgent.decompose` 一次 LLM 调用，解析 `goals/constraints`；最多 8 个 goal、20 条约束；失败回退为单 goal。
- 没有工具循环，不能查资产后再拆目标，不能与操作者澄清，不能重开已关闭目标。

代码：

- [`pentora/agents/goals/agent.py:55`](../pentora/agents/goals/agent.py#L55)

工程后果：

- 目标拆解质量取决于第一次 prompt；错误目标会污染整条链。
- 没有“goal 被证据证明/推翻后重开”的语义。

### 3.5 Planner：单次 JSON generator

现状：

- `LLMPlannerStrategy.plan` 只调用一次 `provider.complete`，解析 `intents` 数组；最多 5 条。
- 校验 `tool_key` 在 `TOOLS` 中、参数通过 input schema、`anchor_asset_ids` 属于当前任务、`depends_on` 指向现有 Intent。
- LLM 路径**不做去重**：不检查已存在/正在执行的 Intent；规则路径才做 `(tool_key, canonical(arguments))` 去重。
- 没有 `prove_goal`、`add_hint`、`TodoWrite`、`graph_overview`、trace 检索、Bash/WebFetch。
- 没有 planning progress / stall 检测；没有 wrap-up；没有 planning contract。
- 提示词只列 4 个工具（`dns_lookup/http_probe/lab_inventory/sha256_text`），与注册表 14 个工具不一致。

代码：

- [`pentora/agents/planner/llm.py:67`](../pentora/agents/planner/llm.py#L67)
- [`pentora/agents/planner/planner.py:15`](../pentora/agents/planner/planner.py#L15)
- [`pentora/agents/planner/prompts.py:20`](../pentora/agents/planner/prompts.py#L20)

工程后果：

- Planner 不能“先看再规划”，只能凭现有上下文一次生成。
- 同一方向会被反复生成，或者在无新方向时直接判定完成。
- 没有“目标是否真的达成”的判定，只有“没有新 Intent 且没有活跃 Intent”。

### 3.6 Intent：一个工具调用信封

现状：

- payload 只有 `summary/detail/tool_key/arguments/depends_on`。
- claim 支持 `depends_on` 完成校验、优先级排序、`FOR UPDATE SKIP LOCKED`、TTL 回收、heartbeat、unclaim token。
- 没有准入/去重、`not_before`、成功判据、期望产物、资源预估、取消/纠偏。

代码：

- [`pentora/agents/store.py:53`](../pentora/agents/store.py#L53)
- [`pentora/agents/store.py:91`](../pentora/agents/store.py#L91)
- [`pentora/agents/contracts.py`](../pentora/agents/contracts.py)

工程后果：

- “Intent 完成”只等于“工具返回 success”，不等于“这个方向被验证”。
- 无法表达“等 5 分钟再打”“这条 Intent 失败后改用另一条路径”“同一个目标已被别的工作覆盖”。

### 3.7 Worker：一次工具调用（M1.5 前基线）

> 实施状态：M1.5 已把 Worker 改为一个 Intent 内的多轮工具循环（`WorkerAgent`）；本节保留改造前基线，最新语义见 [M1_5_WORKER_AGENT.md](M1_5_WORKER_AGENT.md)。

现状：

- `Worker._execute` 让策略选**一个** `ToolCall`，然后 `ToolExecutor.run` 一次；成功即 settle `done`，失败最多重试 `ToolExecutionFailed`，其余 settle `blocked`。
- 工具结果不会回到 Worker；Worker 没有下一步。
- 没有 transcript、没有断点续跑、没有 wrap-up、没有 per-intent 预算、没有 steer/kill。
- Worker 提示词只列 5 个工具；`web_security_headers`、`service_baseline`、`lab_vulnerability_case` 只能由 Planner 预先指定，Worker 自己不会选。
- 超时是 `ThreadPoolExecutor.future.result(timeout)`：超时后线程仍在跑，不能 kill。

代码：

- [`pentora/agents/worker/worker.py:81`](../pentora/agents/worker/worker.py#L81)
- [`pentora/agents/worker/prompts.py:16`](../pentora/agents/worker/prompts.py#L16)
- [`pentora/tools/executor.py:168`](../pentora/tools/executor.py#L168)

工程后果：

- 任何需要“看结果再决定下一步”的动作都做不了；只能由 Planner 预先拆成多个 Intent，并且参数必须写死。
- 工具失败/返回空/返回异常页面时，没有反思与改写路径的机会。
- 工具超时不能释放资源，扫描器进程可能继续运行。

### 3.8 工具运行时：进程内、无隔离、无真实扫描器

现状（14 个内置工具）：

```text
sha256_text, sha256_text_process
dns_lookup, http_probe, lab_inventory
web_security_headers, service_baseline, lab_vulnerability_case
list_assets, insert_assets, list_facts, record_fact
mcp_list_tools, mcp_call
```

- 全部在 FastAPI 进程内执行；`http_probe` 用 `urllib`，不跟随重定向，不保存响应体。
- 没有 shell、文件、浏览器、nmap/nuclei/httpx/katana/ffuf/sqlmap。
- 没有工具进程隔离、资源配额、只读文件系统、网络 egress。
- 没有工具版本/健康检查。
- 输出只保存归一化 JSON；没有 stdout/stderr、没有落盘、没有分页读取。
- MCP 只有 `tools/list` 缓存 + 通用 `tools/call`，没有 `initialize` 生命周期与动态工具注册。

代码：

- [`pentora/tools/registry.py`](../pentora/tools/registry.py)
- [`pentora/tools/collection.py:140`](../pentora/tools/collection.py#L140)
- [`pentora/tools/base.py:21`](../pentora/tools/base.py#L21)

工程后果：

- 真实渗透测试 80% 以上的动作做不了，Finding 只能来自 3 个 lab 检查。
- 没有原始输出就无法做证据、复现、二次分析。
- 进程内执行意味着一个恶意目标/畸形响应可以影响服务进程。

### 3.9 结果写回与证据

现状：

- `ingest_collection` 只处理 6 个工具 key：dns、http、lab_inventory、security_headers、service_baseline、lab_case。
- `http_probe` 的响应体被丢弃，只留下状态码/标题/少量头；没有请求头原文、没有响应头全量、没有 body。
- 证据只能通过 `POST /evidence` 手工导入元数据；`req_head/resp_head` 是调用方提供的脱敏文本。
- Finding 绑定证据要手工传 snapshot ID；没有采集器自动绑定。
- Finding 去重键是 `(task_id, vulnclass, name, asset_ids)`，不是内容指纹。

代码：

- [`pentora/tools/pipeline.py:473`](../pentora/tools/pipeline.py#L473)
- [`pentora/evidence/routes.py`](../pentora/evidence/routes.py)
- [`pentora/tools/pipeline.py:87`](../pentora/tools/pipeline.py#L87)

工程后果：

- Finding 无法复现；报告无法自证。
- 同一漏洞换一个标题就会重复；同一漏洞在不同路径又可能被误合并。
- 证据与 Finding 的绑定没有服务端校验，无法作为“证明”。

### 3.10 验证、复测与收敛

现状：

- `FindingService.verify` 只改 `status/verification_status/verification_note`，不检查证据、不检查引用、不检查来源。
- Retester 只支持 3 个 lab case；`detected=False` 直接判 `fixed`，没有“无法判定”的保守分支。
- 收敛：`Planner.completed = 没有新建 Intent 且没有活跃 Intent`；`evaluate` 在无新 Intent 时可能 `paused` 而不是 `done`。
- 没有 coverage ledger；`covered_asset_ids` 只是“有 Fact 锚定过的资产”。
- 没有 `prove_goal`/`goal_met` 的等价物。

代码：

- [`pentora/findings/service.py:184`](../pentora/findings/service.py#L184)
- [`pentora/findings/retester.py:45`](../pentora/findings/retester.py#L45)
- [`pentora/agents/graph/graph.py:145`](../pentora/agents/graph/graph.py#L145)

工程后果：

- 可以把一个没有证据的候选直接标成 confirmed。
- 复测把“这次没检测到”当成“已修复”，会产生假阴性。
- 任务可能在“还有目标没证明”的情况下 paused/done，也可能在“没有新方向”时永远 paused。

### 3.11 预算、上下文与模型治理

现状：

- 没有 task/intent 预算；没有 token/turn 计量；`llm_calls` 不记录 token/cost。
- 没有 compaction；上下文全量装配。
- 实际只有一个 DeepSeek OpenAI-compatible Provider；`LLMPool` 支持列表但没有多 profile 配置、健康检查、任务级 chain、Worker 轮换。
- 没有模型调用失败后的分级重试策略（只有整体 fallback 到规则）。

代码：

- [`pentora/agents/providers/recording.py:20`](../pentora/agents/providers/recording.py#L20)
- [`pentora/config.py`](../pentora/config.py)
- [`pentora/agents/providers/pool.py`](../pentora/agents/providers/pool.py)

工程后果：

- 长任务成本不可控；上下文超限时直接失败或静默降级。
- Provider 故障时整条链退化为规则策略，而不是切换/降级/排队。
- 无法回答“这个任务花了多少 token、哪个角色最贵”。

### 3.12 信任边界与审批

现状：

- 有 allowlist、每分钟调用上限、并发上限、单次超时、任务必须 running、范围校验、target gate（资产级审批）。
- 没有命令级审批：没有 argv 语法、没有 regex/prefix 规则、没有待审批队列、没有 human/rule/model/system 的决策记录。
- Scope 校验在调用前做域名/IP 匹配；没有 dial-time 的 DNS 重解析与 IP 钉扎，重定向也不重新校验（`http_probe` 不跟随重定向，但其他工具/未来工具会）。
- 工具输出没有 nonce 边界；没有“数据不是指令”的隔离。
- 没有密钥/凭据加密存储；`config.json` 明文。

代码：

- [`pentora/governance/policy.py:48`](../pentora/governance/policy.py#L48)
- [`pentora/tools/executor.py:219`](../pentora/tools/executor.py#L219)
- [`pentora/agents/planner/prompts.py:88`](../pentora/agents/planner/prompts.py#L88)

工程后果：

- 不能安全地指向真实授权范围：一个被篡改的页面就能通过工具输出影响 Planner。
- DNS rebinding / redirect 可以绕过“调用前”的范围判断。
- 没有审批链，出事无法追责到“谁批准了这条命令”。

### 3.13 可观测与诊断

现状：

- 有 `tool_usage`（状态/结果/错误/耗时/node/intent/agent_key）、`agent_events`、`activity`、`agent_runs`、`llm_calls`。
- 没有 planner progress、没有 run checkpoint、没有 Worker trace（每步 LLM 输入/输出/工具观察）、没有 trace 检索工具。
- `agent_runs` 没有“当前在哪一轮、下一个可执行 Intent、等待什么”的持久状态。

代码：

- [`pentora/agents/schema.py:17`](../pentora/agents/schema.py#L17)
- [`pentora/agents/store.py:225`](../pentora/agents/store.py#L225)

工程后果：

- 长任务失败后只能看事件表猜原因，不能重放某个 Worker 的决策链。
- 无法做“跨 Worker 复用未成为 Fact 的观察”。

---

## 4. 九个工程性差距（G1–G9）

这一节不按功能列，而按“必须补齐的工程机制”列。每条给出：定义、现状证据、为什么是工程问题、验收标准。

### G1 持久运行与恢复（Durable Execution）

**定义**：任务运行不绑定 HTTP 请求；进程重启、Worker 崩溃、claim 过期后，系统能继续推进且不重复执行。

**现状证据**：

- `AgentEngine.run` 同步执行，状态只在 LangGraph 内存里。
- 没有常驻队列、没有 checkpoint、没有 claim sweep、没有 deadline coordinator。
- `agent_runs` 只有生命周期字段。

**为什么是工程问题**：

这不是“加个后台线程”就能解决。需要定义：

- 运行状态机：`queued/running/paused/settling/done/failed` 与合法迁移；
- 幂等边界：Intent 可能被执行两次时，写回必须幂等（资产去重、Fact 去重、Finding 指纹）；
- fencing：旧 Worker 的写回不能覆盖新 claim；
- 恢复语义：从哪个检查点继续、是否重放工具、是否复用 transcript；
- 取消语义：pause/kill/delete 的在途工具如何终止。

**验收标准**：

- `POST /run` 返回 202 + run_id，不阻塞请求。
- 运行中 kill -9 服务，重启后任务自动继续；已完成 Intent 不重复执行。
- 运行中 pause，工具在下一次可中断点停止；resume 从断点继续。
- claim 过期由 sweep 自动回收，不依赖下一次手动 run。

### G2 Agent 循环原语（Agent Loop）

**定义**：Planner 与 Worker 都是“模型 → 工具 → 观察 → 再决策”的多轮循环，而不是一次 completion。

**现状证据**：

- Planner 一次 `provider.complete`，只输出 JSON。
- Worker 一次 `ToolExecutor.run`，没有观察回注。
- 没有 TodoWrite、steer、kill、wrap-up、planning progress。

**为什么是工程问题**：

需要统一 Agent 运行时协议：

- 工具调用消息格式、并行调用、错误结果、截断/落盘；
- 轮次上限、时长上限、预算、wrap-up；
- 工具白名单按角色/技能动态装配；
- 运行中的 steer/kill 注入点；
- 每次工具调用都经过统一 guard，而不是模型直接执行。

**验收标准**：

- 单个 Intent 内可完成 ≥3 步链路（例：`httpx` 发现 → `nuclei` 命中 → 取证），且每步结果进入下一轮上下文。
- Planner 可在一轮内先 `graph_overview`、再 `add_intent`、再 `prove_goal`。
- 命中轮次/预算时进入 wrap-up，不再发起新探测。
- steer 消息在下一次工具调用前生效；kill 能终止在途工具。

### G3 Intent 契约与调度（Intent Contract）

**定义**：Intent 是可调度、可去重、可证明完成的工作单元，而不是“工具名 + 参数”的信封。

**现状证据**：

- payload 只有 tool_key/arguments/depends_on。
- 没有准入、去重、not_before、成功判据、资源预估。
- LLM Planner 路径不去重。

**为什么是工程问题**：

需要补：

- Intent 准入：同一 `(tool, target, params)` 是否已存在/已运行/已覆盖；
- 调度：依赖、延迟、优先级、并发预算、租约、fencing；
- 完成语义：`done` 需要满足 outcome（observed / no_issue / ruled_out / blocked）；
- 生命周期：open → running → done/blocked/exhausted/stopped/paused，合法迁移与原因；
- 与 coverage 的联动：完成一个 Intent 是否推进了某个 risk area 的覆盖。

**验收标准**：

- 同一目标同一参数不会在一轮内重复派发。
- 依赖未完成时不会被 claim；依赖失败时有明确的 blocked 传播。
- Intent 完成时能区分“有发现”“确认无问题”“无法判定”。

### G4 真实工具运行时（Tool Runtime）

**定义**：工具是受控进程/容器，有 argv、Schema、版本、健康、资源限制、输出归一化与落盘。

**现状证据**：

- 14 个进程内 Python 适配器；无 shell/扫描器/浏览器/文件工具。
- 无隔离、无资源限制、无版本/健康检查、无输出落盘。

**为什么是工程问题**：

真实扫描器不是“加一个函数”：

- 进程生命周期与取消（超时要能 kill 进程组）；
- stdout/stderr 分流、限流、截断、编码；
- 输出解析器（nmap XML、nuclei JSONL、httpx JSON、ffuf JSON）；
- 目标先验检查与 dial-time 复检；
- 速率/并发/噪声治理；
- 工具版本与镜像构建可复现；
- 原始输出留档，供证据与复现。

**验收标准**：

- nmap/httpx/nuclei 至少三种可执行，输出经 Schema 归一化。
- 超时能终止进程组，不留僵尸扫描器。
- 每次调用保留原始输出引用（文件/对象存储）与归一化结果。
- 工具版本可查询，镜像构建有固定版本与校验。

### G5 证据链（Evidence）

**定义**：任何 Finding 都能指向可复现的请求/响应；证据由系统捕获，不靠人手填。

**现状证据**：

- `http_probe` 丢弃 body；证据只能手工导入元数据。
- 没有记录型代理、没有流量归档、没有回放。
- 绑定不校验来源与内容。

**为什么是工程问题**：

需要：

- 采集面：HTTP 代理或工具级 capture hook；
- 存储：完整请求/响应、hash、长度、编码、归档；
- 绑定：Finding ↔ snapshot 的角色与顺序；
- 校验：引用 verbatim、host 匹配、时间/来源一致；
- 回放：可重发，支持重定向策略与鉴权头脱敏；
- 访问控制：证据不能被普通文件路径读取。

**验收标准**：

- 任一 confirmed Finding 至少绑定 1 条服务端校验通过的 snapshot。
- 绑定失败/引用不匹配时，`verify` 返回 409，Finding 保持 unconfirmed。
- 可从报告跳转到请求/响应原文并重放。

### G6 证明与收敛（Proof & Convergence）

**定义**：目标关闭必须有证据；任务结束必须证明“该做的都做了”，而不是“没有新 Intent”。

**现状证据**：

- `verify` 无证据要求；无 `prove_goal`；无 coverage ledger。
- 完成判定是启发式；复测把“未检测到”当“已修复”。

**为什么是工程问题**：

需要定义 fail-closed 语义：

- 哪些证据可以证明哪种目标（HTTP 流量 / 工具输出 Fact / 操作者输入）；
- 来源不可信（target_response）时拒绝；
- 未验证/旧版本/跨任务证据拒绝；
- 目标未证明时任务不能 done；
- 覆盖缺口在 wrap-up 时显式列出；
- 复测三态：reproduced / fixed / inconclusive，不能二值化。

**验收标准**：

- 没有证据的 Finding 无法关闭 goal。
- 任务 done 时，所有 goal 都有 proof，或显式标记为 not_applicable 并有理由。
- 复测在无法判定时返回 inconclusive，不自动 fixed。

### G7 成本与上下文（Budget & Context）

**定义**：每次运行有 token/turn/时长预算；上下文可压缩；成本可记账。

**现状证据**：

- 无预算、无 token 记账、无 compaction；上下文全量 dump。
- 单 Provider，无健康检查/轮换。

**为什么是工程问题**：

- 预算是调度的一部分：预算不足不能派发新 Worker；
- wrap-up 是 Agent 循环的一部分：命中预算后要能写回；
- compaction 要保留 Intent/约束/证据引用，压缩掉可再生的观察；
- token 记账要能归因到 task/role/intent，才能做成本控制。

**验收标准**：

- 任务/Intent 可设 token/turn 上限；耗尽后进入 wrap-up，不再派发。
- 每轮记录 input/output/cache token 与估算成本。
- 长上下文运行不因超窗失败；压缩后仍保留 Intent 与证据引用。
- Provider 故障自动切换/降级，并记录原因。

### G8 信任边界（Trust Boundary）

**定义**：模型、工具输出、目标响应、命令、网络目的地之间的边界由代码保证，不由提示词保证。

**现状证据**：

- 有 allowlist/限流/范围/target gate；没有命令审批、没有 egress 钉扎、没有 nonce 边界、没有密钥加密。

**为什么是工程问题**：

- 工具输出是不可信数据，必须与指令分离；
- 命令审批需要 argv 语法，不能只匹配字符串；
- 网络目的地要在 dial 时复检，防 DNS rebinding / redirect；
- 凭据要加密存储，日志要脱敏；
- 每个决策要记录 approver/source。

**验收标准**：

- 危险 argv（管道、重定向、wrapper、`-c`）不能继承 allow；命中规则时进入审批队列。
- 越界 redirect / DNS rebinding 在连接时被拒绝。
- 工具输出被 nonce 包裹，模型不能把其中内容当指令执行。
- 审批历史可查询到人/规则/模型/系统来源。

### G9 可观测与诊断（Observability）

**定义**：长任务的每个决策、每次工具调用、每个 Intent 的失败原因都能被回放和归因。

**现状证据**：

- 有 `tool_usage`、`agent_events`、`activity`、`agent_runs`、`llm_calls`。
- 没有 planner progress、run checkpoint、Worker trace（每步 LLM 输入/输出/观察）、trace 检索工具。

**为什么是工程问题**：

- 没有 trace，就无法区分“模型判断错”“工具失败”“范围拒绝”“预算耗尽”；
- 没有 checkpoint，就无法做恢复、对账和“卡住检测”；
- 没有跨 Worker 检索，就无法复用未成为 Fact 的观察，导致重复探测。

**验收标准**：

- 每个 Intent 可导出完整决策链：模型输入摘要、工具调用、观察、写回、终态原因。
- Planner 每轮有可查询的 progress：本轮判断、创建/关闭的 Intent、阻塞原因。
- 运行卡住时能自动识别并进入 recovery，而不是等人发现。

---

## 5. 量化差距

| 维度 | ARTEX | PENTORA | 说明 |
| --- | --- | --- | --- |
| Agent 代码 | 69 个非测试 Go 文件，约 17.4k 行 | 34 个 Python 文件，约 1.7k 行 | 不是等价比较，仅说明体量 |
| 运行时 | `server/engine.go` 约 1.6k 行，常驻多例程 | 无独立运行时 | 核心差距 |
| Planner/Worker | 各约 700–800 行，多轮工具 Agent | Planner 单次；Worker M1.5 多轮 | 核心差距 |
| 工具 | 真实扫描器 + Bash/文件/HTTP/浏览器/MCP/Skills | 14 个进程内适配器 | 覆盖面差距 |
| 工具输出 | 原始输出落盘 + 归一化 + Schema | 仅归一化 JSON | 证据/复现差距 |
| 数据表 | `schema.sql` 57 张 + 21 个迁移 | 46 张，29 个迁移 | 结构差距 |
| 证据 | MITM 捕获 + 快照 + 绑定 + 回放 | 手工导入元数据 | 证明差距 |
| 收敛 | `prove_goal` + coverage ledger | 无新 Intent 即完成 | 语义差距 |
| 预算 | task/intent token/turn + wrap-up | 无 | 成本差距 |
| 测试 | 大量 Go 单元/集成/对抗测试 | 45 个 pytest | 验证深度差距 |

> 行数只用于说明“这不是差一个函数”，不作为质量评分。

---

## 6. 新目标定义

### 6.1 目标陈述

> **在 PENTORA 内实现“执行内核 V1”：一个常驻、可恢复、可证明、可收敛的自主渗透测试 Agent 运行时。**
>
> 以本地隔离靶场的一条真实链路为唯一验收标准：
>
> **资产/服务发现 → HTTP 识别 → 模板化检测 → 请求/响应捕获 → Finding 证据绑定 → fail-closed 证明 → 复测/收敛。**
>
> 不新增会话/聊天、Side Question、任务管理 UI、多租户与认证；这些不进入本目标。

### 6.2 范围内 / 范围外

**范围内**：

- 常驻 Engine：planner loop、worker pool、claim sweep、deadline coordinator、事件/去抖/心跳/恢复。
- Planner/Worker 的多轮工具调用循环，以及 `add_intent`、`prove_goal`、`add_hint`、`TodoWrite`、`graph_overview` 等编排工具。
- Intent 的准入、去重、依赖、延迟、租约、fencing、终态语义。
- 工具运行时：受控进程、nmap/httpx/nuclei 适配器、Bash argv、输出解析与落盘。
- 证据：HTTP 捕获、快照、绑定、校验、回放。
- 证明与收敛：coverage ledger、fail-closed proof、复测三态。
- 预算、compaction、token 记账、Provider 健康与切换。
- 审批队列、egress 钉扎、untrusted output boundary。
- Worker trace / planner progress / run checkpoint。

**范围外**：

- 会话、聊天、Chat Bridge、Side Question 工作区。
- 任务 CRUD、分类、模板、归档、通知、报告 UI。
- 登录、RBAC、多租户、公司切换。
- 前端改版、i18n、可访问性。
- Ghidra、BBOT、ScopeSentry、浏览器扩展等差异化扩展（可作为后续可选项）。

### 6.3 五条硬不变量

这五条是“执行内核”与“演示脚本”的分界线，必须由代码保证：

1. **任何外部动作都经过统一 Runner**；scope、审批、egress 在启动前与连接时双重校验。
2. **任何 confirmed Finding 必须有服务端校验过的证据绑定**；否则不能 confirmed，也不能关闭 goal。
3. **任何 Intent 的执行都是可恢复、可取消、幂等的**；重复执行不会产生重复资产/事实/Finding。
4. **任何运行都有预算与 wrap-up**；预算耗尽不会静默继续烧 token。
5. **任何目标关闭都有 fail-closed proof**；证据缺失、来源不可信、引用不匹配都保持 open。

### 6.4 验收场景

| 编号 | 场景 | 通过标准 |
| --- | --- | --- |
| E2E-1 | 本地靶场真实链路 | 一条任务内完成 `nmap/httpx → nuclei → 证据绑定 → prove_goal → done`，报告可复现 |
| E2E-2 | 重启恢复 | 运行中 kill 进程，重启后自动续跑；已完成 Intent 不重复，未完成 Intent 继续 |
| E2E-3 | 暂停/终止 | pause 后在可中断点停止；resume 继续；kill 能终止在途扫描器 |
| E2E-4 | 证据门禁 | 无证据绑定调用 verify 返回 409；绑定不匹配 host 的流量不能关闭 goal |
| E2E-5 | 预算与审批 | 超预算进入 wrap-up 且不再派发；危险 argv 进入审批队列并记录 approver |
| E2E-6 | 范围绕过 | redirect / DNS rebinding 在 dial 时被拒绝，审计可见 |

### 6.5 里程碑

> 工期是建议值，按 1–2 人全职估算。

**M0 运行内核（约 1 周）**

- `POST /run` 返回 202；后台 asyncio task 驱动 planner/worker。
- `agent_runs` 增加 checkpoint（round、cursor、waiting_reason、lease）。
- claim sweep + heartbeat + deadline coordinator。
- pause/resume/stop 的在途取消。
- 退出：E2E-2 通过。

**M1 Agent 循环（约 1.5 周）**

- 统一的 tool-calling loop（Planner/Worker 共用）。
- Planner 工具：`graph_overview`、`add_intent`、`prove_goal`、`add_hint`、`TodoWrite`。
- Worker：多轮、观察回注、wrap-up、steer/kill。
- Intent：准入/去重/终态/依赖。
- 退出：E2E-1 的前半段（多步链路）通过。

**M2 工具运行时（约 1.5 周）**

- Runner：子进程、进程组超时 kill、stdout/stderr 限流、工作目录、资源限制。
- 适配器：nmap（XML）、httpx（JSON）、nuclei（JSONL）。
- Bash：argv-only、禁止 shell 元字符、审批钩子。
- 输出落盘与引用。
- 退出：三种扫描器在靶场可执行，输出可归一并可追溯。

**M3 证据与证明（约 1 周）**

- 记录型 HTTP 代理或工具级 capture。
- 快照/绑定/校验/回放。
- `verify` 证据门禁。
- coverage ledger + `prove_goal` fail-closed。
- 复测三态。
- 退出：E2E-1、E2E-4 通过。

**M4 治理与可观测（约 1 周）**

- 预算/compaction/token 记账。
- 审批队列 + argv 规则。
- egress 钉扎 + untrusted boundary。
- Worker trace / planner progress。
- 退出：E2E-3、E2E-5、E2E-6 通过。

### 6.6 优先级

| 优先级 | 内容 | 理由 |
| --- | --- | --- |
| P0 | G1 运行内核、G2 Agent 循环、G4 工具运行时、G5/G6 最小证据与证明 | 没有这些，链路不成立 |
| P1 | G3 Intent 契约、G7 预算/上下文、G8 审批/egress | 决定“能不能长时间安全地跑” |
| P2 | G9 trace/诊断、Skills 包化、MCP 动态注册、浏览器 | 决定“好不好用、可扩展” |

> 不建议先做 P2 再回头补 P0。PENTORA 当前的问题不是“能力不够多”，而是“执行不成立”。

---

## 7. 与 ARTEX 的“等价”怎么定义

本文的等价指：

- **行为等价**：同样的输入，执行链产生同样类型的活动、Intent、Fact、Finding、证据与终态。
- **不变量等价**：scope、审批、证明、预算、恢复这些边界一致。
- **数据语义等价**：表的字段与状态机语义一致，允许列名/类型适配。

不要求：

- 逐行复刻 Go 代码；
- 复刻 ARTEX 的 68 张表；
- 复刻会话/聊天/多用户；
- 一开始就支持 Ghidra/BBOT/RSI 等可选扩展。

---

## 8. 核对依据

- ARTEX：commit `16d3a3f` 的 `agent/`、`db/`、`server/engine.go`、`docs/ARCHITECTURE.md`、`Dockerfile`。
- PENTORA：`pentora/agents/`、`pentora/tools/`、`pentora/findings/`、`pentora/governance/`、`pentora/evidence/`、`tests/`。
- PENTORA 迁移：`1..30`；应用表 46 张；内置工具 14 个；pytest 50 个。
- 说明：ARTEX 的 `server/`、`skills/`、`web/` 目录未完整拉取，但执行链核心（agent、db、engine）已核对；`server/engine.go` 为单独拉取的该 commit 文件。

---

## 9. 一句话回答“还缺哪些工程性差距”

> 缺的不是更多工具或更多页面，而是**把单次 LLM 调用变成可长期运行、可恢复、可证明的 Agent 运行时**：
>
> **常驻调度（G1）→ 多轮工具循环（G2）→ Intent 契约（G3）→ 受控工具运行时（G4）→ 证据链（G5）→ fail-closed 收敛（G6）→ 预算与上下文（G7）→ 信任边界（G8）→ 可观测（G9）。**
>
> 这九项里，G1、G2、G4 是阻断项；G5、G6 决定结果是否可信；G3、G7、G8 决定能否安全地跑真实任务；G9 决定长任务是否可诊断。
