# ARTEX GoalsAgent 源码剖析

[协作总览](../architecture/ARTEX_Agent协作架构总览.md) · [下一篇 Planner](../planner/ARTEX_PlannerAgent源码剖析.md)

**核心结论**　GoalsAgent 是方便讨论的角色名。ARTEX 的任务初始化使用函数、任务级 provider 和一次性 Session。没有需要单独启动、暂停或销毁的 GoalsAgent 对象。目标写进探索图后，Planner 读取图状态。Server 不把一组目标对象直接传给 Planner。

## 一、对象、输入和输出

| 所在位置 | 实际契约 | 设计含义（推断） |
|---|---|---|
| [server/task_llm.go:25-33](../../../../../../ARTEX/server/task_llm.go#L25-L33)、[server/task_llm.go:53-57](../../../../../../ARTEX/server/task_llm.go#L53-L57)、[server/task_llm.go:868-880](../../../../../../ARTEX/server/task_llm.go#L868-L880) | taskAgentBundle.runtime 指向 taskLLMRuntime，持有 s、taskID、agentKey。初始化角色键为 goals。另三个角色有独立 runtime 字段 | 同一任务可共用装配入口，各角色单独选择运行配置。此处的 runtime 不管理引擎循环 |
| [agent/goals.go:77-80](../../../../../../ARTEX/agent/goals.go#L77-L80) | GoalSpec 只有 Text、可选 VulnClass，没有节点 ID、完成状态或归属 | 适合给调用者展示本次目标，不能充当图中唯一身份 |
| [agent/goals.go:139-158](../../../../../../ARTEX/agent/goals.go#L139-L158) | DecomposeGoals 是简化入口，转调 DecomposeGoalsWithProvider。后者接收 ctx、provider、数据目录、任务目标与描述、资产库、探索库、数字任务号、流式配置、输出上限、活动回调，返回 GoalSpec 列表和 error | 目标属于具体探索。资产库补充上下文，取消信号和报告渠道由调用方传入 |
| [server/goals.go:466-486](../../../../../../ARTEX/server/goals.go#L466-L486)、[server/goals.go:508-517](../../../../../../ARTEX/server/goals.go#L508-L517) | Server.createGoals 检查任务与目标，将字符串任务号转换为 int64，取得 bundle.runtime，标记调用开始与结束，过滤空文本，转成服务端 goalSpec | Server 处理任务对象与函数参数的适配，函数本身不持有任务管理器 |

## 二、何时运行

1. 创建路径由 [server/server.go:2255](../../../../../../ARTEX/server/server.go#L2255) 调用 Server.launchTask。[server/goals.go:34-46](../../../../../../ARTEX/server/goals.go#L34-L46) 先进行任务预处理，可以预置首条 Intent，再申请 bootstrap 准入。因此第一条工作可能早于目标分解存在。
2. [server/goals.go:291-312](../../../../../../ARTEX/server/goals.go#L291-L312) 的 startAdmittedTask 在 bootstrap 分支登记在途操作，必要时解除引擎暂停，启动 goroutine，退出时递减计数。普通 resume 分支直接 Run 和 Resume。准入排队时，实际启动推迟到 [server/goals.go:389-419](../../../../../../ARTEX/server/goals.go#L389-L419)。
3. [server/goals.go:49-61](../../../../../../ARTEX/server/goals.go#L49-L61) 的 startTaskEngine 从服务器上下文取得任务执行上下文。取消或删除时提前退出。它记录第 0 轮活动，调用 createGoals。这里还没有进入常规 plannerLoop。
4. 成功后逐条发送目标摘要，再查一次取消和删除状态，才调用 Engine.Run。返回值用于展示。后续 planner.Plan 收到的是任务原始 Goal、探索库和触发事件，见 [server/goals.go:78-88](../../../../../../ARTEX/server/goals.go#L78-L88)、[server/engine.go:1355-1365](../../../../../../ARTEX/server/engine.go#L1355-L1365)。

**恢复边界。** [server/task_control.go:76-90](../../../../../../ARTEX/server/task_control.go#L76-L90) 的 resumeAdmissionMode 对已有 bootstrap 排队标记优先处理。首次运行时间为零且查询成功并确认没有目标时，也选择 bootstrap。其他情况返回 resume。进程重载还有直接遍历非排队、非终态任务并调用 Run 的路径，见 [server/server.go:476-480](../../../../../../ARTEX/server/server.go#L476-L480)。不能承诺每次恢复都重做初始化，也不能据此声称每个任务严格只调用一次。

## 三、一次调用怎样确认成功

| 阶段 | 可观察行为与源码 |
|---|---|
| 输入与快照 | [agent/goals.go:149-176](../../../../../../ARTEX/agent/goals.go#L149-L176) 拒绝空 provider、缺失探索库、空目标。existingGoalIDs 在调用前保存既有 Goal 编号集合，读取失败立即返回 |
| 构造与释放 | [agent/goals.go:183-205](../../../../../../ARTEX/agent/goals.go#L183-L205)、[agent/goals.go:213-235](../../../../../../ARTEX/agent/goals.go#L213-L235) 建立本次 ToolSet 和 Session。工具集角色为 goals，活动转发时 Worker 写为 planner。禁用背景任务，MaxTurns 为 8，退出时 Close。未在此入口注入长期 transcript |
| 业务写入 | [agent/tools.go:2538-2558](../../../../../../ARTEX/agent/tools.go#L2538-L2558)、[agent/tools.go:2593-2639](../../../../../../ARTEX/agent/tools.go#L2593-L2639) 逐项校验并新增 open 目标，尝试从起始事实建立 spawns 边。单项失败可与其他成功项共存。约束可另行写入，见 [agent/tools.go:2654-2666](../../../../../../ARTEX/agent/tools.go#L2654-L2666) |
| 核对返回 | [agent/goals.go:235-271](../../../../../../ARTEX/agent/goals.go#L235-L271)、[agent/goals.go:274-305](../../../../../../ARTEX/agent/goals.go#L274-L305) 在运行正常返回后重读 Goal，仅保留旧集合之外且文本有效的记录。没有新增有效目标时复用同一 Session 再尝试一次。仍无有效记录返回契约错误。纯文本、仅更新旧目标或仅写约束均不能满足该条件 |
| 失败与降级 | [server/goals.go:486-506](../../../../../../ARTEX/server/goals.go#L486-L506) 只对可匹配 ErrGoalDecompositionNoProvider 的错误回退到原始文本单目标，节点来源 system。非空路由对象也可能报告缺少 provider，见 [server/task_llm.go:233-273](../../../../../../ARTEX/server/task_llm.go#L233-L273)。其他错误在上下文仍有效时由 startTaskEngine 发错误活动并尝试受保护的 failed 状态写入，见 [server/goals.go:59-76](../../../../../../ARTEX/server/goals.go#L59-L76) |

## 四、等待、暂停、超时和并发

- **等待和暂停。** 此角色不消费通知。任务暂停时 Engine.Pause 标记暂停并取消执行上下文。execContextFor 在暂停竞态下返回已经取消的上下文。初始化在调用前后检查 ctx，取消优先于普通失败处理。恢复由 Server 再判断入口。依据为 [server/engine.go:284-291](../../../../../../ARTEX/server/engine.go#L284-L291)、[server/engine.go:543-559](../../../../../../ARTEX/server/engine.go#L543-L559)、[agent/goals.go:235-240](../../../../../../ARTEX/agent/goals.go#L235-L240)、[server/goals.go:49-76](../../../../../../ARTEX/server/goals.go#L49-L76)。
- **超时。** [agent/goals.go:219-235](../../../../../../ARTEX/agent/goals.go#L219-L235) 有轮数上限，未见给分解函数单独设置墙钟时限。[server/engine_timeout.go:151-168](../../../../../../ARTEX/server/engine_timeout.go#L151-L168) 的 stampFirstRun 仅为正时限任务登记首次运行。调用点在 [server/engine.go:1339](../../../../../../ARTEX/server/engine.go#L1339) 和 [server/engine.go:1620](../../../../../../ARTEX/server/engine.go#L1620)，分别对应规划轮和单项执行。正常引导路径在分解成功后才进入 Engine.Run 的协调器启动点，见 [server/engine.go:1126-1133](../../../../../../ARTEX/server/engine.go#L1126-L1133)。不能直接把 Worker 的时间上限套给第 0 轮。上层取消及 provider 自身超时仍可结束该调用。
- **并发与原子性。** [server/task_llm.go:868-874](../../../../../../ARTEX/server/task_llm.go#L868-L874) 的锁只保护任务组件缓存。两次 ListByKind 各最多读 10000 条，差集按 ID 计算，没有写入者过滤。[db/exploration.go:260-287](../../../../../../ARTEX/db/exploration.go#L260-L287) 的 AddNode 自行提交，[db/exploration.go:375-379](../../../../../../ARTEX/db/exploration.go#L375-L379) 的 Link 独立执行，addOneGoal 忽略连边失败。**推断**，并发人工新增可能混入本次结果，取消或后续错误也可能留下已提交目标。未实测竞态，未确认所有外部入口都互斥。
- **资源边界。** 每次函数调用释放本地 Session，bootstrap goroutine 释放在途计数。任务级 provider 随组件缓存保留。失效缓存只替换映射，见 [server/task_llm.go:862-866](../../../../../../ARTEX/server/task_llm.go#L862-L866)，不能据此断言旧调用已结束。

## 五、给 PENTORA 的接口提示

把固定目标文本与已提交节点 ID 成对保存。Mock 通过真实探索服务返回本次创建的编号，避免用全图差集识别所有者。用暂停后恢复、目标提交前取消、提交后回执丢失三个独立用例检查重复创建。当前实现与建议的区别见[适配建议](../architecture/PENTORA_Agent架构适配建议.md)。
