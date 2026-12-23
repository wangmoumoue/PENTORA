# ARTEX PlannerAgent 源码剖析

[协作总览](../architecture/ARTEX_Agent协作架构总览.md) · [上一篇 Goals](../goals/ARTEX_GoalsAgent源码剖析.md) · [下一篇 Worker](../worker/ARTEX_WorkerAgent源码剖析.md)

**关键区分**　agent.Planner 表示可以反复调用的规划组件。Engine.plannerLoop 决定何时调用。Planner.Plan 负责一次规划请求的进度核对，内部可以包含两次 planOnce。它返回目标判断、原因和错误，Worker 依据持久化 Intent 取得工作。

## 一、对象及作用域

| 字段或方法 | 证据 | 用途及设计解释 |
|---|---|---|
| prov、model、tx、workDir、window、windowFn、maxTurns | [agent/planner.go:30-40](../../../../../../ARTEX/agent/planner.go#L30-L40)、[agent/planner.go:67-73](../../../../../../ARTEX/agent/planner.go#L67-L73)、[agent/planner.go:109-119](../../../../../../ARTEX/agent/planner.go#L109-L119) | NewPlanner 接收 provider、模型标识、工作目录、会话存储、窗口和轮数。窗口允许动态查询。tx 是 transcript.Store，不是数据库事务 |
| runTimeout、settlementGrace | [agent/planner.go:31-32](../../../../../../ARTEX/agent/planner.go#L31-L32)、[agent/planner_progress.go:116-124](../../../../../../ARTEX/agent/planner_progress.go#L116-L124) | 可选单次时限及收尾宽限。仅 runTimeout 大于零时增加外层限时，未配置宽限时用两分钟。任务工厂 [server/task_llm.go:895-913](../../../../../../ARTEX/server/task_llm.go#L895-L913) 没有像 Worker 一样调用 SetRunTimeout，不能把宽限当作默认轮时限 |
| findingRecorder、triage、killWork、steerWork、injectConstraints、compactor | [agent/planner.go:33-51](../../../../../../ARTEX/agent/planner.go#L33-L51)、[server/task_llm.go:895-917](../../../../../../ARTEX/server/task_llm.go#L895-L917) | 通过依赖和回调接入业务记录、配置与运行控制。Planner 可请求 Engine 控制工作，不拥有工作取消句柄 |
| todoMu、todos | [agent/planner.go:63-68](../../../../../../ARTEX/agent/planner.go#L63-L68)、[agent/planner.go:150-158](../../../../../../ARTEX/agent/planner.go#L150-L158) | 按 exploration ID 缓存 TodoStore，锁覆盖查找及懒创建。推断用途是跨轮保留同一探索的临时信息。它没有串行化 Plan 整体 |
| TriggerEvent | [agent/planner.go:256-269](../../../../../../ARTEX/agent/planner.go#L256-L269) | Kind 标识原因，IntentID、Detail、Summary 指向工作变化，Goals、OldGoal、NewGoal 表示目标变化，Hints、HintOrigin 表示提示及来源。各字段按事件使用 |

Server.New 安装权威解析函数。两个执行角色的配置都可用时，取任务 bundle 的 pl 和 wk。缓存缺失才构造，解析失败返回空。Engine 在轮次入口重新取快照。配置失效后新轮可取得新对象，已经取得的指针仍由旧调用引用。见 [server/server.go:294-300](../../../../../../ARTEX/server/server.go#L294-L300)、[server/task_llm.go:838-880](../../../../../../ARTEX/server/task_llm.go#L838-L880)、[server/task_llm.go:927-933](../../../../../../ARTEX/server/task_llm.go#L927-L933)、[server/engine.go:1032-1039](../../../../../../ARTEX/server/engine.go#L1032-L1039)、[server/engine.go:1260-1264](../../../../../../ARTEX/server/engine.go#L1260-L1264)。

## 二、谁触发一次 Plan

1. Engine.Run 为任务建立一个 plannerLoop。任务没有可运行或执行中 Intent 时发初始通知。循环监听任务通知、心跳、恢复定时器和 ctx 结束，忽略过期心跳。见 [server/engine.go:1126-1145](../../../../../../ARTEX/server/engine.go#L1126-L1145)、[server/engine.go:1207-1241](../../../../../../ARTEX/server/engine.go#L1207-L1241)、[server/engine.go:1413-1442](../../../../../../ARTEX/server/engine.go#L1413-L1442)。
2. Task.Notify 的信号通道容量为 1，满时直接返回。NotifyDone、NotifyFinding 等另在 trigMu 下追加结构化原因。runRound 在固定时间窗内合并唤醒，真正准备调用时 drainTriggers 取出并清空原因。一次唤醒不等于一条事件，也没有处理确认机制。见 [server/manager.go:1328](../../../../../../ARTEX/server/manager.go#L1328)、[server/manager.go:2502-2533](../../../../../../ARTEX/server/manager.go#L2502-L2533)、[server/manager.go:2545-2630](../../../../../../ARTEX/server/manager.go#L2545-L2630)、[server/engine.go:1245-1259](../../../../../../ARTEX/server/engine.go#L1245-L1259)、[server/engine.go:1355-1365](../../../../../../ARTEX/server/engine.go#L1355-L1365)。
3. [server/engine.go:1260-1338](../../../../../../ARTEX/server/engine.go#L1260-L1338) 检查组件可用性、暂停、删除、终态、结算、预算、规划进度和安静模式。第 1330–1333 行的安静模式分支会在跳过该轮时主动取走触发列表，不能保证这些原因稍后仍会送达。无开放目标且无活动 Intent 时可直接尝试受保护的 done 写入，无需调用 Planner。普通等待期间是 Engine 在等待，Planner 对象没有阻塞在 Plan 中。
4. 通过检查后 Engine 登记在途计数，构造任务执行上下文、时钟、范围与预算上下文，记录轮次活动，再调用 Plan。见 [server/engine.go:1335-1366](../../../../../../ARTEX/server/engine.go#L1335-L1366)。触发原因已经移出队列，异常后未见原批自动回填，恢复依赖后续唤醒和持久化进度。

## 三、单次调用契约

公开方法位于 **[agent/planner_progress.go:101-115](../../../../../../ARTEX/agent/planner_progress.go#L101-L115)**，实际一轮位于 **[agent/planner.go:634-659](../../../../../../ARTEX/agent/planner.go#L634-L659)**。输入依次为上下文、数字任务号、资产库、当前探索库、任务原始目标、触发原因列表、权限钩子和活动回调。缺少探索库，或传入目标、探索根目标与图中非空目标都不可用时拒绝执行。返回的 met 是本轮目标判断，reason 是解释，err 是执行或进度核对问题。

| 可观察结果 | 调用方如何理解 |
|---|---|
| false、无错误 | 本次调用正常返回，可能已有工作、已登记等待或没有开放目标。仅凭 false 无法区分，需读图和进度 |
| true、无错误 | 普通轮尝试持久化任务 done，随后取消执行上下文。[server/engine.go:1378-1395](../../../../../../ARTEX/server/engine.go#L1378-L1395) 中状态写入报错只记日志，仍继续取消，故返回值不能证明已提交 |
| 有错误 | 普通轮在执行上下文未取消时优先记录错误。父上下文取消时 Plan 优先回传父错误。最终轮另有处理。见 [agent/planner_progress.go:137-155](../../../../../../ARTEX/agent/planner_progress.go#L137-L155)、[server/engine.go:1378-1385](../../../../../../ARTEX/server/engine.go#L1378-L1385) |
| reason 非空 | 可解释目标判断或进度变化。工作重新可用时也能带说明返回 false，见 [agent/planner_progress.go:177-183](../../../../../../ARTEX/agent/planner_progress.go#L177-L183)。不能以文本是否非空判断完成 |

**单轮资源与业务副作用。** planOnce 为本次调用建立局部 ToolSet，绑定双图、任务号、记录器及控制回调，退出清理扩展资源。SessionID 使用探索号构造 expN-planner。captureRun 每次新建并关闭 Session。此入口提供 transcript，但没有像 Worker 那样显式调用 resumeSession，未确认底层是否自动恢复全部历史。见 [agent/planner.go:669-696](../../../../../../ARTEX/agent/planner.go#L669-L696)、[agent/planner.go:807-815](../../../../../../ARTEX/agent/planner.go#L807-L815)、[agent/planner.go:850-867](../../../../../../ARTEX/agent/planner.go#L850-L867)、[agent/capture.go:34-37](../../../../../../ARTEX/agent/capture.go#L34-L37)。

工作通过业务写入成为可领取记录。[agent/tools.go:1550-1589](../../../../../../ARTEX/agent/tools.go#L1550-L1589)、[agent/tools.go:1624-1644](../../../../../../ARTEX/agent/tools.go#L1624-L1644) 调用探索库 AddIntent 后单独建立 derived_from 边，边失败未向上返回。[db/exploration.go:326-379](../../../../../../ARTEX/db/exploration.go#L326-L379) 是对应存储入口。Plan 不返回工作编号数组，整轮也没有覆盖全部写入的统一事务。

## 四、进度、错误和生命周期

- **正常轮。** [agent/planner_progress.go:132-160](../../../../../../ARTEX/agent/planner_progress.go#L132-L160) 读取快照。仅可重试的无进展错误允许补一次尝试，附加 planning_recovery 原因。父取消、预算耗尽及其他错误不走同一重试逻辑。planOnce 结束后按条件检查进度，见 [agent/planner.go:864-867](../../../../../../ARTEX/agent/planner.go#L864-L867)。
- **等待。** [agent/planner_progress.go:220-247](../../../../../../ARTEX/agent/planner_progress.go#L220-L247) 根据开放目标、可运行数、运行数和已完成增量判断进展。有明确等待声明还要经存储校验，成功才写 waiting 和下次检查时间。无进展的失败路径复查快照，区分 active、retrying、stalled、needs_attention，保存失败可与原错误合并，见 [agent/planner_progress.go:162-217](../../../../../../ARTEX/agent/planner_progress.go#L162-L217)。
- **暂停和恢复。** [server/engine.go:284-291](../../../../../../ARTEX/server/engine.go#L284-L291)、[server/engine.go:498-559](../../../../../../ARTEX/server/engine.go#L498-L559) 取消当前执行上下文，保留循环，恢复后重新取上下文。ResumePlanning 还会重置持久化进度。跨过重置的旧轮返回时再次检查 planResets，见 [server/engine.go:1372-1377](../../../../../../ARTEX/server/engine.go#L1372-L1377)。恢复不会从上一轮函数的中间继续。
- **超时收尾。** [server/engine_timeout.go:268-351](../../../../../../ARTEX/server/engine_timeout.go#L268-L351) 进入 settling，有限等待在途操作，必要时取消执行。硬预算耗尽可跳过最终轮。runFinalPlannerRound 另取 planner 和上下文，直接再次调用 Plan。最终轮或预算收尾在 [agent/planner_progress.go:108-115](../../../../../../ARTEX/agent/planner_progress.go#L108-L115) 走 planOnce 快路。[server/engine_timeout.go:367-412](../../../../../../ARTEX/server/engine_timeout.go#L367-L412) 等待组件时可因上下文结束、删除或终态退出，记录错误后返回 met。settleTask 据此选择 done 或 timeout，再受保护地写入。
- **并发边界。** 常规循环同步调用，普通轮依次执行。最终轮由独立协调器驱动，排空等待有上限。未见覆盖两个入口的 Plan 互斥锁，无法证明忽略取消的旧轮绝不重叠。另有 Compactor.OnPlannerRound 在满足条件时按探索尝试启动后台操作，使用 WithoutCancel 和自身超时，见 [agent/compaction.go:79-99](../../../../../../ARTEX/agent/compaction.go#L79-L99)。主轮退出不代表这项工作退出。上述重叠属于静态风险，未做运行复现。

**适配判断**　PENTORA 可保留事件与结果分离、显式等待、结构化失败和单调用局部资源。当前批次编号契约继续有效。最终裁决、进度恢复定时器和背景维护暂缓，详见[适配建议](../architecture/PENTORA_Agent架构适配建议.md)。
