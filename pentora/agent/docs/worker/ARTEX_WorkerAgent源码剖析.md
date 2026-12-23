# ARTEX WorkerAgent 源码剖析

[协作总览](../architecture/ARTEX_Agent协作架构总览.md) · [上一篇 Planner](../planner/ARTEX_PlannerAgent源码剖析.md) · [下一篇 Main](../main/ARTEX_MainAgent源码剖析.md)

**先辨认五种身份。** 同一任务有一个缓存的 Worker 指针，常规运行有多个领取循环。一次领取可以有多次 Execute，每次调用创建自己的 Session。节点、运行句柄、会话历史也分别有自己的生命周期。

## 一、对象与并发边界

| 身份 | 生命周期与重要字段 | 源码 |
|---|---|---|
| agent.Worker | 任务组件缓存中的 wk。prov、model、workDir、tx、window、windowFn、maxTurns、runTimeout 是共享配置。findingRecorder、triage、gateTraffic 及选项回调为共享依赖 | [agent/worker.go:73-127](../../../../../../ARTEX/agent/worker.go#L73-L127)、[agent/worker.go:206-226](../../../../../../ARTEX/agent/worker.go#L206-L226)、[server/task_llm.go:874-894](../../../../../../ARTEX/server/task_llm.go#L874-L894) |
| workerLoop | Engine.Run 读 Manager.Workers 的设置，按数量启动 goroutine，名字为 work#N。每个循环独立取组件快照，正常路径串行处理自己领取的工作 | [server/manager.go:450-459](../../../../../../ARTEX/server/manager.go#L450-L459)、[server/engine.go:1092-1107](../../../../../../ARTEX/server/engine.go#L1092-L1107)、[server/engine.go:1127-1132](../../../../../../ARTEX/server/engine.go#L1127-L1132)、[server/engine.go:1509-1557](../../../../../../ARTEX/server/engine.go#L1509-L1557) |
| Intent 与领取 token | Intent 是持久化业务记录。token 在成功领取时产生，标识本次 running 所有权。重新领取后旧 token 不再有权结算 | [db/exploration.go:1538-1555](../../../../../../ARTEX/db/exploration.go#L1538-L1555)、[db/exploration.go:1580-1614](../../../../../../ARTEX/db/exploration.go#L1580-L1614) |
| Engine.workExecution | 以 Intent ID 为键的进程内控制对象。cancel 取消单次工作，action 记录进行中的控制，done 反馈结算错误。workMu 保护注册、控制和移除 | [server/engine.go:212-216](../../../../../../ARTEX/server/engine.go#L212-L216)、[server/engine.go:624-650](../../../../../../ARTEX/server/engine.go#L624-L650)、[server/engine.go:665-705](../../../../../../ARTEX/server/engine.go#L665-L705) |
| ToolSet 与 Session | 每次 execute 新建，含当前节点归属、写入计数与上下文。会话键 expN-worker-iM 以探索和 Intent 为准，与 work#N 无关 | [agent/worker.go:136-138](../../../../../../ARTEX/agent/worker.go#L136-L138)、[agent/worker.go:701-717](../../../../../../ARTEX/agent/worker.go#L701-L717)、[agent/worker.go:911-920](../../../../../../ARTEX/agent/worker.go#L911-L920)、[agent/worker.go:941-960](../../../../../../ARTEX/agent/worker.go#L941-L960) |

**并发判断。** [server/server.go:294-300](../../../../../../ARTEX/server/server.go#L294-L300)、[server/task_llm.go:868-874](../../../../../../ARTEX/server/task_llm.go#L868-L874)、[server/task_llm.go:927-932](../../../../../../ARTEX/server/task_llm.go#L927-L932) 证明多个循环可拿到同一 wk。调用本身没有整对象互斥。NewWorker 的 extraTools 是切片，setter 直接赋值，见 [agent/worker.go:161-212](../../../../../../ARTEX/agent/worker.go#L161-L212)、[agent/worker.go:225-226](../../../../../../ARTEX/agent/worker.go#L225-L226)。应在发布前完成装配。不能从局部 Session 推导任意外部 provider、扩展或动态修改配置都线程安全。未进行 Go 竞态测试。

## 二、常规领取和独立入口

1. workerLoop 缺少组件、任务暂停、结算中、预算受限或已终态时分别等待。删除或循环上下文结束时退出。正常进入前增加在途计数，返回后递减。没有领取时可取消地休眠。见 [server/engine.go:1509-1557](../../../../../../ARTEX/server/engine.go#L1509-L1557)。
2. runWorkerStep 调用 claimNext。读取最多 20 个候选，逐个尝试条件更新，非空 token 决定谁取得工作。此处忽略读取和领取返回的错误，因此单次没有领取不证明队列为空。见 [server/engine.go:1566-1573](../../../../../../ARTEX/server/engine.go#L1566-L1573)、[server/engine.go:1989-1997](../../../../../../ARTEX/server/engine.go#L1989-L1997)、[db/intent_schedule.go:50-65](../../../../../../ARTEX/db/intent_schedule.go#L50-L65)、[db/exploration.go:1538-1555](../../../../../../ARTEX/db/exploration.go#L1538-L1555)。
3. intentWorkContext 从任务执行上下文派生 workCtx 和带原因的取消函数。如果领取后任务已取消或删除，runIntent 尝试按原 token 放回 open。通过后登记 workExecution，启动领取心跳。见 [server/engine.go:1583-1599](../../../../../../ARTEX/server/engine.go#L1583-L1599)、[server/engine.go:1623-1631](../../../../../../ARTEX/server/engine.go#L1623-L1631)。
4. **另一条路径** 来自 Server.sendWorkerMessage 的 [server/intent_intervention.go:139](../../../../../../ARTEX/server/intent_intervention.go#L139)。runDetachedIntent 验证节点并尝试领取 paused 工作，登记用户活动，以 chat 名称另起 goroutine 调用同一 runIntent，异步返回。见 [server/engine.go:1921-1963](../../../../../../ARTEX/server/engine.go#L1921-L1963)。故常规循环数量只能直接说明常规入口的并发容量，不能单凭该数字证明所有入口共享同一个硬上限。

## 三、一次执行的外部契约

**入参。** [agent/worker.go:687-701](../../../../../../ARTEX/agent/worker.go#L687-L701) 的 Execute 与 ExecuteWithMessage 共用 execute。调用方传 workCtx、循环名称、任务号、资产库、探索库、Intent 节点、权限钩子、活动回调、附加业务回调和发现通知。带消息入口另传 requestID 与消息。领取 token 由 Engine 保管。工作身份来自节点，不能仅靠循环名识别。

**局部处理。** [agent/worker.go:702-717](../../../../../../ARTEX/agent/worker.go#L702-L717) 绑定任务、owner 节点和业务依赖。[agent/worker.go:830-839](../../../../../../ARTEX/agent/worker.go#L830-L839) 根据单次限时、可选首项上限与任务时钟计算有效时间。[agent/worker.go:911-960](../../../../../../ARTEX/agent/worker.go#L911-L960) 为活动补充 NodeID 与 Worker，创建 Session。有 transcript 时显式恢复，恢复失败立即返回错误及当时计数。已有请求标记用于识别重复消息，见 [agent/worker.go:960-975](../../../../../../ARTEX/agent/worker.go#L960-L975)。此检查不能保证所有业务操作幂等。

**出参。** [agent/worker.go:990-991](../../../../../../ARTEX/agent/worker.go#L990-L991) 返回 TerminalReason、WriteCounts 和 error。[agent/tools.go:297-322](../../../../../../ARTEX/agent/tools.go#L297-L322) 的计数分 Facts、Assets、Findings，Total 为三者之和。终止原因描述调用因何结束，数量描述本次 ToolSet 的写入观察，错误描述执行问题。三者都不能单独证明持久化工作终态或目标达成。Engine 在 [server/engine.go:1681-1707](../../../../../../ARTEX/server/engine.go#L1681-L1707) 对特定可重试错误受限重调，覆盖上一轮返回变量。故最后一份 wrote 也不代表多次尝试的累计写入。

**事务边界。** [agent/tools.go:2347-2399](../../../../../../ARTEX/agent/tools.go#L2347-L2399) 先确认关联工作，再保存事实并尝试建立 yields 边。[db/exploration.go:260-287](../../../../../../ARTEX/db/exploration.go#L260-L287) 内节点及锚点共用事务，[db/exploration.go:375-379](../../../../../../ARTEX/db/exploration.go#L375-L379) 的边单独提交，调用处忽略连边错误。领取结算又是独立更新。因此即使工作失败，也可能已有可查询事实。领取 token 的保护范围不能外推到所有历史写入。

## 四、谁负责结算

以下按 runIntent 的主要分支理解，先匹配的控制原因会改变后续判断。

| 条件 | 结果和源码 |
|---|---|
| 单项暂停、取消 | [server/engine.go:1722-1764](../../../../../../ARTEX/server/engine.go#L1722-L1764) 先保存取消原因，再摘除控制句柄。暂停写 paused。取消也先写 paused 形成停止屏障，后续由 [server/task_control.go:266-305](../../../../../../ARTEX/server/task_control.go#L266-L305) 按请求执行软删除或清理，再通知 |
| 单项恢复 | [server/task_control.go:253-265](../../../../../../ARTEX/server/task_control.go#L253-L265) 条件更新 paused → open，再通知。会重新领取，不保证由同一循环继续 |
| 失去领取权、需要人工接管 | [server/engine.go:1770-1814](../../../../../../ARTEX/server/engine.go#L1770-L1814) 失权直接退出，几类需人工接手的错误尝试落 paused |
| 整体暂停、结算或任务完成 | [server/engine.go:1819-1847](../../../../../../ARTEX/server/engine.go#L1819-L1847) 按取消原因和任务状态分别尝试 open、exhausted、stopped。整体暂停和单项暂停的持久结果不同 |
| 服务关闭、单项被终止 | [server/engine.go:1854-1867](../../../../../../ARTEX/server/engine.go#L1854-L1867) 关闭分支保留 running 供之后恢复，独立终止尝试 stopped。过期领取清理由 [server/engine.go:1452-1469](../../../../../../ARTEX/server/engine.go#L1452-L1469) 的独立循环承担 |
| 普通返回 | [server/engine.go:1876-1902](../../../../../../ARTEX/server/engine.go#L1876-L1902) 默认 done，错误 blocked，达到轮数或时间上限 exhausted。结算失权时提前返回。其他持久化错误记录后仍可能 NotifyDone，因此通知不能替代数据库复核 |

## 五、取消确认和资源回收

- ControlWorkWithCause 在 workMu 下拒绝不存在或已有控制的工作，记录动作并取消，释放锁后等待 done、调用方取消或计时器。等待超时释放本次控制标记，已经发出的取消不能撤销。见 [server/engine.go:665-724](../../../../../../ARTEX/server/engine.go#L665-L724)。控制调用返回超时只表明没有及时确认。
- 心跳 goroutine 在失权时取消单项，普通心跳错误记录后重试。停止函数关闭退出通道并等待 done。正常返回链先停心跳、结束计量，再读取取消原因和摘除句柄。见 [server/engine.go:1483-1506](../../../../../../ARTEX/server/engine.go#L1483-L1506)、[server/engine.go:1710-1739](../../../../../../ARTEX/server/engine.go#L1710-L1739)。detachWork 还会取消子上下文、清除消息并返回完成回调。读原因必须在摘除前，避免把正常清理当作主动终止。
- 单次会话及扩展资源通过 defer 清理，见 [agent/worker.go:747](../../../../../../ARTEX/agent/worker.go#L747)、[agent/worker.go:941-942](../../../../../../ARTEX/agent/worker.go#L941-L942)。心跳停止和摘除在正常控制流显式执行，未确认非预期 panic 也能通过这些语句。对象缓存不承担回收本次执行的职责。

**给 PENTORA 的结论**　保留共享组件和独立调用上下文的区分。当前只需用合成工作验证并发计数、取消确认、迟到结果和独立事务。暂缓多入口领取、过期派发和心跳，见[适配建议](../architecture/PENTORA_Agent架构适配建议.md)。
