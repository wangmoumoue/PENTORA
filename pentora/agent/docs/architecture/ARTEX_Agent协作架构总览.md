# ARTEX Agent 协作架构总览

分析基准为 /home/wang/ARTEX 本地工作树，HEAD 为 b84e669。工作树存在未提交差异，引用以本次读取的源码行号为准。Python 对照目录为 /home/wang/code/PENTORA，HEAD 为 585543e，同样包含工作树文件。本组文档只做静态源码追踪，未运行模型、外部工具、测试或并发实验。

**阅读约定**　带源码定位的行为陈述表示在相应分支看到的实现。设计目的、可能出现的竞争标为推断。未确认表示当前调用链不能证明。文末建议和独立的适配文档均未实现。Go 路径相对 ARTEX，Python 路径相对 PENTORA。Markdown 中的源码链接按本机两个仓库的相对位置生成。

| 角色 | 实际入口 | 外部观察点 |
|---|---|---|
| [Goals](../goals/ARTEX_GoalsAgent源码剖析.md) | [agent/goals.go:139-158](../../../../../../ARTEX/agent/goals.go#L139-L158) 的 DecomposeGoalsWithProvider | 第 0 轮返回新目标摘要，持久化 Goal 决定结构化输出是否有效 |
| [Planner](../planner/ARTEX_PlannerAgent源码剖析.md) | [agent/planner_progress.go:101-115](../../../../../../ARTEX/agent/planner_progress.go#L101-L115) 的 Planner.Plan | 目标判断、原因、错误，以及图上的工作和规划进度 |
| [Worker](../worker/ARTEX_WorkerAgent源码剖析.md) | [agent/worker.go:687-701](../../../../../../ARTEX/agent/worker.go#L687-L701) 的 Worker.Execute 与 ExecuteWithMessage | 单次终止原因、写入计数和错误，领取状态由 Engine 另行结算 |
| [Main](../main/ARTEX_MainAgent源码剖析.md) | [agent/mainagent.go:131-151](../../../../../../ARTEX/agent/mainagent.go#L131-L151) 的 MainAgent.Chat | 一轮回复、错误与分段活动，用户请求可先返回受理结果 |
| [Python 适配与 Mock 验证](PENTORA_Agent架构适配建议.md) | [pentora/engine/models.py:22-65](../../../engine/models.py#L22-L65) | 保留现有单批次协议，独立验证对话与控制边界 |

## 一、对象由谁持有

~~~text
Server
├── Manager → Task → 任务生命周期、探索存储、Guard、通知与触发原因
│           └── 应用级资产存储经 Manager 提供
├── taskAgents[任务号] → taskAgentBundle
│   ├── runtime → goals 的任务级 provider
│   ├── plannerRuntime → Planner
│   ├── workerRuntime → Worker
│   └── mainRuntime → MainAgent
├── Engine → 每任务的循环上下文、执行上下文、在途计数和时间协调
│   └── work[Intent 编号] → 单项取消函数、操作和完成反馈
└── chatBusy / chatCancel → 任务会话的占用及取消
~~~

图中的角色与 runtime 配对表示装配关系。具体指针方向是 bundle 同时保存 provider 和组件，组件通过 prov 引用 provider。Server 通过闭包给 Engine 提供 Planner 和 Worker，Main 由聊天入口取得，Goals 只取 provider。

- [server/server.go:256-266](../../../../../../ARTEX/server/server.go#L256-L266)、[server/server.go:294-300](../../../../../../ARTEX/server/server.go#L294-L300) 创建 Engine 并安装解析器。[server/manager.go:39-102](../../../../../../ARTEX/server/manager.go#L39-L102) 的 Task 区分字符串 ID、数字 ExpID、Goal、Status、Paused、Store、Guard、TargetGuard、notify 和触发原因。生命周期快照与触发列表使用不同锁，见 [server/manager.go:135-168](../../../../../../ARTEX/server/manager.go#L135-L168)、[server/manager.go:2625-2630](../../../../../../ARTEX/server/manager.go#L2625-L2630)。
- [server/task_llm.go:25-57](../../../../../../ARTEX/server/task_llm.go#L25-L57)、[server/task_llm.go:868-932](../../../../../../ARTEX/server/task_llm.go#L868-L932) 在 taskAgentMu 下按任务懒创建。四个 provider 通过 taskID 和 agentKey 识别角色，三个长期对象共用一个 transcript.Store。调用时注入具体存储、上下文和活动回调。缓存可在配置变化时整体替换，删除也会移除任务键，见 [server/server.go:743](../../../../../../ARTEX/server/server.go#L743)、[server/task_llm.go:862-866](../../../../../../ARTEX/server/task_llm.go#L862-L866)、[server/server_mgmt.go:310-330](../../../../../../ARTEX/server/server_mgmt.go#L310-L330)。
- [server/engine.go:113-190](../../../../../../ARTEX/server/engine.go#L113-L190) 的 started、paused、deleting、settling、deadline 等按任务记录运行事实。runtimeMu、execMu、workMu、steerMu 分别保护任务循环、任务执行上下文、单项工作与消息。它们并不组成一个跨对象事务。ARTEX 是一个 Engine 可登记多任务运行的结构，不能从单任务示例推断进程级唯一运行。

## 二、可观察的调用链

~~~text
创建或准入 → launchTask → admitTaskWhen → startAdmittedTask
  bootstrap → startTaskEngine → createGoals → 新增目标 → Engine.Run
  resume    → Engine.Run → Resume → Notify

Engine.Run
  plannerLoop ← 合并唤醒、心跳、恢复时钟
      → Planner.Plan → 图中新增工作或登记进度
  workerLoop × N → 领取 Intent → runIntent → Worker.Execute
      → 独立业务写入 → 按领取权结算 → NotifyDone
  claimSweepLoop → 检查过期领取
  有限时任务 → deadlineCoordinator → settleTask → 可选最终 Plan

用户消息 → startTaskChat → MainAgent.Chat → 活动、回复、可选业务回调
  请求恢复 → Server.reviveTask → 重新准入
  通知变化 → Task.NotifyGoal / NotifyHint → 唤醒规划循环
~~~

1. **准入与启动。** [server/goals.go:34-88](../../../../../../ARTEX/server/goals.go#L34-L88)、[server/goals.go:139-184](../../../../../../ARTEX/server/goals.go#L139-L184)、[server/goals.go:230-278](../../../../../../ARTEX/server/goals.go#L230-L278)、[server/goals.go:291-318](../../../../../../ARTEX/server/goals.go#L291-L318) 分开处理预置数据、排队、恢复与初始化。[server/engine.go:1092-1145](../../../../../../ARTEX/server/engine.go#L1092-L1145) 的 Run 用 started.LoadOrStore 去重，已启动时只通知。注册两个固定循环加 N 个工作循环。[server/engine_timeout.go:191-210](../../../../../../ARTEX/server/engine_timeout.go#L191-L210) 仅对配置正时限的任务按键去重启动协调器。
2. **协作。** [agent/tools.go:1624-1644](../../../../../../ARTEX/agent/tools.go#L1624-L1644)、[db/exploration.go:326-335](../../../../../../ARTEX/db/exploration.go#L326-L335) 表明 Planner 可留下 open Intent。[server/engine.go:1989-1997](../../../../../../ARTEX/server/engine.go#L1989-L1997) 的 Worker 从探索库选取候选。两方未通过 Plan 返回值直接交换工作队列。[server/manager.go:2502-2533](../../../../../../ARTEX/server/manager.go#L2502-L2533) 的 NotifyDone 等把变化反馈给 Planner，最终还需读库确认。
3. **交互。** [server/server.go:5148-5265](../../../../../../ARTEX/server/server.go#L5148-L5265) 单独占用聊天名额和异步运行。Main 可以与规划和工作重叠。[server/goals.go:433-454](../../../../../../ARTEX/server/goals.go#L433-L454) 区分人工恢复与限制更严格的自动恢复。用户回调不能代替准入判断。

## 三、上下文、等待和回收

| 控制域 | 创建、取消和等待责任 |
|---|---|
| 循环 | [server/engine.go:206-210](../../../../../../ARTEX/server/engine.go#L206-L210)、[server/engine.go:344-365](../../../../../../ARTEX/server/engine.go#L344-L365) 创建 taskRuntime.ctx、cancel、wg。每条 runTaskRoutine 启动 Go goroutine 并在返回时 Done。源码没有要求为每个 Agent 独占一个操作系统线程 |
| 任务执行 | [server/engine.go:483-488](../../../../../../ARTEX/server/engine.go#L483-L488)、[server/engine.go:543-559](../../../../../../ARTEX/server/engine.go#L543-L559) 按任务复用尚有效的 execCtx。初始化可能先以 s.ctx 创建，之后循环请求相同键可直接得到缓存值。不能把它画成永远是某个 loopCtx 的新子节点 |
| 单项工作 | [server/engine.go:1583-1599](../../../../../../ARTEX/server/engine.go#L1583-L1599)、[server/engine.go:1623-1631](../../../../../../ARTEX/server/engine.go#L1623-L1631) 从执行上下文派生 workCtx，注册取消与心跳。取消单项不必取消整个任务 |
| 用户聊天 | [server/server.go:5167-5171](../../../../../../ARTEX/server/server.go#L5167-L5171)、[server/server.go:5268-5284](../../../../../../ARTEX/server/server.go#L5268-L5284) 从服务器上下文独立派生，取消和清除占用是两个动作。任务暂停时由 [server/task_control.go:126-151](../../../../../../ARTEX/server/task_control.go#L126-L151) 额外协调 |
| 在途操作 | [server/engine_timeout.go:49-75](../../../../../../ARTEX/server/engine_timeout.go#L49-L75) 检查删除和全局退出标记并原子增减计数。它覆盖登记的操作，范围不同于循环 wg 和 chatBusy。[server/server_mgmt.go:340-354](../../../../../../ARTEX/server/server_mgmt.go#L340-L354) 删除前同时检查在途与聊天 |
| 背景维护 | [agent/compaction.go:79-99](../../../../../../ARTEX/agent/compaction.go#L79-L99) 的可选维护使用独立超时和 WithoutCancel。未确认服务退出会等待此分支，不能用 Plan 返回证明全部背景工作完成 |

**暂停与恢复。** [server/engine.go:284-291](../../../../../../ARTEX/server/engine.go#L284-L291) 先标记暂停并取消当前执行。循环检查暂停后等待。Resume 清标志并通知，ResumePlanning 还会重置规划进度，见 [server/engine.go:498-559](../../../../../../ARTEX/server/engine.go#L498-L559)。任务暂停取消执行与单项暂停保存 paused 是两种状态迁移，见 [server/engine.go:1740-1764](../../../../../../ARTEX/server/engine.go#L1740-L1764)、[server/engine.go:1819-1824](../../../../../../ARTEX/server/engine.go#L1819-L1824)。

**自然结束与超时。** 无开放目标且无活动工作时可直接请求完成。普通轮判断达成后写任务终态并取消执行。任务状态变终态后，常规工作循环仍可能休眠。见 [server/engine.go:1292-1307](../../../../../../ARTEX/server/engine.go#L1292-L1307)、[server/engine.go:1378-1395](../../../../../../ARTEX/server/engine.go#L1378-L1395)、[server/engine.go:1544-1549](../../../../../../ARTEX/server/engine.go#L1544-L1549)。截止协调器暂停时等待，期限变化后重新核对，达到时限才进入收尾。排空有上限，最终轮可跳过，见 [server/engine_timeout.go:219-258](../../../../../../ARTEX/server/engine_timeout.go#L219-L258)、[server/engine_timeout.go:268-351](../../../../../../ARTEX/server/engine_timeout.go#L268-L351)。

**删除和进程关闭。** [server/server_mgmt.go:284-329](../../../../../../ARTEX/server/server_mgmt.go#L284-L329) 删除前先取消聊天并等待静默。Engine.StopTask 标记删除、取消执行与循环、等待 wg 后清映射，见 [server/engine.go:430-472](../../../../../../ARTEX/server/engine.go#L430-L472)。Engine.Wait 切换 draining，取消各 taskRuntime，按调用者期限等循环和在途计数，见 [server/engine.go:377-408](../../../../../../ARTEX/server/engine.go#L377-L408)。Server.Wait 另等会话及归档组，见 [server/server.go:487-507](../../../../../../ARTEX/server/server.go#L487-L507)。未证实任务 Chat 被 conversationWG 覆盖。设置终态、发送取消、完成持久化与实际退出需要分别观测。

## 四、哪些信息能用来判断成功

| 信息 | 证据和可信边界 |
|---|---|
| 任务持久状态 | [server/manager.go:1968-1990](../../../../../../ARTEX/server/manager.go#L1968-L1990) 的 SetTaskStatusGuarded 先条件写库，获胜后才更新内存。普通 SetTaskStatus 另有实现，见 [server/manager.go:1996-2005](../../../../../../ARTEX/server/manager.go#L1996-L2005)。不能把两个入口都称为同一种条件写 |
| 业务记录 | [db/exploration.go:260-287](../../../../../../ARTEX/db/exploration.go#L260-L287) 使节点和锚点同事务。Link 在 [db/exploration.go:375-379](../../../../../../ARTEX/db/exploration.go#L375-L379) 单独执行。领取与结算各有条件更新。产生事实、关联成功和工作结束是三个可分别失败的步骤 |
| 运行状态 | [server/engine.go:124-190](../../../../../../ARTEX/server/engine.go#L124-L190) 的 map、计数、截止时间及取消函数用于当前进程内协调。缓存对象存在、循环存在、计划可运行和正在调用组件含义不同 |
| 事件信号 | [server/manager.go:1328](../../../../../../ARTEX/server/manager.go#L1328)、[server/manager.go:2502-2533](../../../../../../ARTEX/server/manager.go#L2502-L2533)、[server/manager.go:2625-2630](../../../../../../ARTEX/server/manager.go#L2625-L2630) 中有容量为一的唤醒通道，另有受锁保护的触发列表。唤醒可以合并，列表取出即清空，不是持久投递确认 |
| 会话记录 | [server/task_llm.go:878](../../../../../../ARTEX/server/task_llm.go#L878)、[agent/planner.go:807-811](../../../../../../ARTEX/agent/planner.go#L807-L811)、[agent/worker.go:911-960](../../../../../../ARTEX/agent/worker.go#L911-L960)、[agent/mainagent.go:205-235](../../../../../../ARTEX/agent/mainagent.go#L205-L235) 中的 transcript 用于上下文历史。main_sessions 的分段索引见 [db/exploration.go:2589-2602](../../../../../../ARTEX/db/exploration.go#L2589-L2602)。活动和分段索引都不能替代完整会话内容 |
| 活动和广播 | [db/exploration.go:1675-1690](../../../../../../ARTEX/db/exploration.go#L1675-L1690) 以探索、可选节点、角色、类型、分段等保存 activity。[server/engine.go:918-974](../../../../../../ARTEX/server/engine.go#L918-L974)、[server/engine.go:984-999](../../../../../../ARTEX/server/engine.go#L984-L999) 先尝试持久化，成功后广播。失败可尝试进入 outbox 并发送提示，outbox 本身也可能失败。广播不是业务事务凭证 |
| Guard 审计 | [server/server.go:5395-5401](../../../../../../ARTEX/server/server.go#L5395-L5401) 读取 t.Guard 的 Audit 和 Attributions。[guard/guard.go:470-499](../../../../../../ARTEX/guard/guard.go#L470-L499) 在锁内复制，内存审计最多保留最近 2000 条。Task 同时持有 TargetGuard，不能假定此接口包含每种活动或每个目标钩子的全部记录 |

## 五、建议的阅读顺序

先沿 Goals 的第 0 轮确认启动边界，再把 Planner 的返回值与 Worker 的领取条件对照，最后单独检查 Main 的用户回合。若目的是开发下一阶段本地 Mock，可直接使用[适配建议中的验收矩阵](PENTORA_Agent架构适配建议.md)。以上结论不涉及具体推理内容、外部操作方法或真实测试能力。
