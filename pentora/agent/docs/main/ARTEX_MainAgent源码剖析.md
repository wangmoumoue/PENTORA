# ARTEX MainAgent 源码剖析

[协作总览](../architecture/ARTEX_Agent协作架构总览.md) · [上一篇 Worker](../worker/ARTEX_WorkerAgent源码剖析.md) · [PENTORA 适配](../architecture/PENTORA_Agent架构适配建议.md)

**核心结论**　MainAgent 负责一次面向用户的任务会话。Server 决定能否接收、使用哪段历史、何时报告忙碌及怎样取消。Engine 的常驻循环列表只有规划、领取清理和工作循环，另有条件启动的截止时间协调器。用户发言不需要等待 Planner 被唤醒。依据为 [server/server.go:5148-5219](../../../../../../ARTEX/server/server.go#L5148-L5219)、[server/engine.go:1126-1133](../../../../../../ARTEX/server/engine.go#L1126-L1133)、[server/engine_timeout.go:191-210](../../../../../../ARTEX/server/engine_timeout.go#L191-L210)。

## 一、一个缓存对象，多个相互独立的回合

| 对象 | 保存什么 | 为什么分开 |
|---|---|---|
| MainAgent | [agent/mainagent.go:23-39](../../../../../../ARTEX/agent/mainagent.go#L23-L39) 的 prov、model、tx、window、windowFn、maxTurns、workDir、findingRecorder、steerWork 和配置函数 | 可被同一任务后续对话复用。没有在结构体中保存当前用户、当前消息、忙碌标志或活动 Session |
| taskAgentBundle.main | [server/task_llm.go:25-33](../../../../../../ARTEX/server/task_llm.go#L25-L33)、[server/task_llm.go:874-880](../../../../../../ARTEX/server/task_llm.go#L874-L880)、[server/task_llm.go:918-932](../../../../../../ARTEX/server/task_llm.go#L918-L932) 创建 mainRuntime 和 NewMainAgent，注入会话存储、动态配置、记录器和 Engine.SteerWork | 任务级依赖共享。构造时不启动聊天。[agent/mainagent.go:68-97](../../../../../../ARTEX/agent/mainagent.go#L68-L97) 定义构造与 setter |
| Server.chatBusy、chatCancel | [server/server.go:136-152](../../../../../../ARTEX/server/server.go#L136-L152)、[server/server.go:5158-5171](../../../../../../ARTEX/server/server.go#L5158-L5171) 在 chatMu 下按任务登记占用状态和带原因取消函数 | 控制同一任务的消息竞争。不同分段也竞争同一个任务名额 |
| taskChatTurn | [server/server.go:5121-5133](../../../../../../ARTEX/server/server.go#L5121-L5133) 的 Message、AgentMessage、Attachments、Seg 和可选 Done | 显示文本、实际传入文本、附件、分段选择和回合结束通知各有独立用途 |
| 局部 Session | [agent/mainagent.go:205-235](../../../../../../ARTEX/agent/mainagent.go#L205-L235) 按探索与分段生成会话键，配置 transcript，每轮新建、恢复并关闭 | 稳定历史身份允许短生命周期的 Session 跨回合延续上下文 |

## 二、从用户请求到回复

1. [server/server.go:1131-1135](../../../../../../ARTEX/server/server.go#L1131-L1135) 注册 POST /api/chat、任务级 chat/status 和 chat/stop。chat 在 [server/server.go:5079-5106](../../../../../../ARTEX/server/server.go#L5079-L5106) 解析 task 查询参数、消息、附件和可选分段，处理缺失任务、删除中任务及格式错误。另一调用方是 [server/chatbridge_commands.go:248](../../../../../../ARTEX/server/chatbridge_commands.go#L248)。普通独立 Conversation 使用另一对象 ChatAgent，见 [server/conversations.go:660](../../../../../../ARTEX/server/conversations.go#L660)、[agent/chat.go:204](../../../../../../ARTEX/agent/chat.go#L204)。
2. startTaskChat 的返回值为 mode、reply、err。[server/server.go:5158-5171](../../../../../../ARTEX/server/server.go#L5158-L5171) 在锁内复查删除与忙碌状态，从 s.ctx 派生可取消上下文，然后释放互斥锁。锁只保护登记，实际 Chat 不占着锁。任务忙碌时 HTTP 返回 409，没有在此路径排队。
3. [server/server.go:5179-5201](../../../../../../ARTEX/server/server.go#L5179-L5201) 优先使用明确的非负分段，否则读取当前最大分段。[db/exploration.go:2589-2593](../../../../../../ARTEX/db/exploration.go#L2589-L2593) 按探索查 main_sessions，空集合默认 0。调用处忽略读取错误，故不能将 0 一概解释为从未发生过对话。选择后先记录用户活动，再判断是否有可用 MainAgent。
4. 有可用组件时启动独立 goroutine。[server/server.go:5211-5246](../../../../../../ARTEX/server/server.go#L5211-L5246) 构造活动回调、恢复请求、任务与范围上下文，登记进行中的调用并执行 Chat。HTTP 立即返回 202 和 accepted。没有组件时同步调用 fallbackChat，记录回复并释放占用，HTTP 返回 200 和 rule 回复。见 [server/server.go:5106-5115](../../../../../../ARTEX/server/server.go#L5106-L5115)、[server/server.go:5259-5265](../../../../../../ARTEX/server/server.go#L5259-L5265)。
5. 实际调用完成后，[server/server.go:5247-5258](../../../../../../ARTEX/server/server.go#L5247-L5258) 保留回复和错误。未取消的错误追加错误活动，已取消时优先向回调传 context.Cause。defer 先 finishTaskChat 再调用可选 Done。规则回复直接返回，未走异步 Done。见 [server/server.go:5211-5219](../../../../../../ARTEX/server/server.go#L5211-L5219)、[server/server.go:5278-5284](../../../../../../ARTEX/server/server.go#L5278-L5284)。

## 三、Chat 一次调用的边界

**输入。** [agent/mainagent.go:131-151](../../../../../../ARTEX/agent/mainagent.go#L131-L151) 接收 ctx、数字任务号、mainSeg、两类存储、任务目标、用户消息、权限钩子、活动回调、普通通知、恢复请求、目标通知与提示通知。每次创建独立 ToolSet，业务操作来源为 human，活动转发标签为 mainagent。两者分别表示交互来源和输出角色，见 [agent/mainagent.go:241-247](../../../../../../ARTEX/agent/mainagent.go#L241-L247)。

**会话和输出。** [agent/mainagent.go:157-197](../../../../../../ARTEX/agent/mainagent.go#L157-L197) 配置轮数上限和钩子。默认会话键为 expN-main，正分段为 expN-main-sK。恢复失败立即返回空文本和错误。captureRunSession 的终止原因在 Chat 被丢弃，只返回文本和 error。session.Close 与扩展清理由 defer 承担。见 [agent/mainagent.go:150-151](../../../../../../ARTEX/agent/mainagent.go#L150-L151)、[agent/mainagent.go:205-247](../../../../../../ARTEX/agent/mainagent.go#L205-L247)、[agent/session.go:57-61](../../../../../../ARTEX/agent/session.go#L57-L61)、[agent/capture.go:109-118](../../../../../../ARTEX/agent/capture.go#L109-L118)。最终答案、逐条活动和 HTTP 受理响应对应三个时刻。

**控制能力。** MainAgent 通过回调表达用户操作。[agent/tools.go:2593-2627](../../../../../../ARTEX/agent/tools.go#L2593-L2627) 成功新增目标后可通知并请求恢复。[server/server.go:5230](../../../../../../ARTEX/server/server.go#L5230) 的闭包进入 [server/goals.go:433-439](../../../../../../ARTEX/server/goals.go#L433-L439) 的 reviveTask，再走准入判断。回调本身没有成功返回值。新增目标已提交不证明恢复成功。工作消息经 [server/engine.go:727-755](../../../../../../ARTEX/server/engine.go#L727-L755) 的 SteerWork 进入内存队列，接收成功也不能证明执行方已经读到。以上路径没有把任务状态写权限交给 Chat。

## 四、生命周期和异常判断

| 阶段 | 实际行为及依据 |
|---|---|
| 任务创建或运行 | 缓存可提前构造 main，只有消息入口真正调用 Chat。startTaskChat 的忙碌条件与普通 Worker 的暂停、终态门槛不同。见 [server/task_llm.go:918-932](../../../../../../ARTEX/server/task_llm.go#L918-L932)、[server/server.go:5158-5202](../../../../../../ARTEX/server/server.go#L5158-L5202) |
| 等待与并发 | 空闲时没有常驻聊天协程。GET 状态读取 chatBusy。不同任务键可分别占用，同任务不同分段不能同时接收。直接调用 MainAgent.Chat 没有同等互斥保证，见 [server/server.go:5291-5300](../../../../../../ARTEX/server/server.go#L5291-L5300)、[agent/mainagent.go:131-151](../../../../../../ARTEX/agent/mainagent.go#L131-L151) |
| 页面离开、手动停止 | 使用 s.ctx，HTTP 断开不直接撤销该轮。stopChat 调用 cancelTaskChat，返回 idle 或 stopping。直到 finish 清理映射才真正释放。见 [server/server.go:5167-5171](../../../../../../ARTEX/server/server.go#L5167-L5171)、[server/server.go:5268-5284](../../../../../../ARTEX/server/server.go#L5268-L5284)、[server/server.go:5308-5319](../../../../../../ARTEX/server/server.go#L5308-L5319) |
| 任务暂停和恢复 | [server/task_control.go:126-167](../../../../../../ARTEX/server/task_control.go#L126-L167) 先暂停引擎，再持久化，成功后另行取消聊天。失败时可补偿恢复，特殊原因另有处理。恢复走任务准入和规划恢复，没有重放用户消息。不能假设单独调用 Engine.Pause 就等于暂停了聊天 |
| 时间耗尽或正常终态 | Chat 配置了 MaxTurns，所查入口没有为本轮附加与 Worker 相同的任务时钟。[server/engine_timeout.go:268-351](../../../../../../ARTEX/server/engine_timeout.go#L268-L351) 的 settleTask 未直接调用 cancelTaskChat。**未确认**所有终态路径都会取消聊天，也不能推断上下文下游完全没有超时 |
| 删除、退出 | [server/server_mgmt.go:284-294](../../../../../../ARTEX/server/server_mgmt.go#L284-L294)、[server/server_mgmt.go:340-354](../../../../../../ARTEX/server/server_mgmt.go#L340-L354) 先取消再限时等待 chatBusy 清零和在途数归零。超时拒绝删除。[server/server.go:487-507](../../../../../../ARTEX/server/server.go#L487-L507) 等待 Engine、conversationWG 和 archiveWG，任务聊天启动处未见加入该等待组。[server/conversations.go:530-553](../../../../../../ARTEX/server/conversations.go#L530-L553) 的登记属于另一条会话路径 |

**推断及未确认事项。** 忙碌键是任务号，Session 键是探索号加分段。不能把它解释成按登录用户隔离的会话。缓存失效也不等于会话历史删除。未确认在所有关闭次序下，任务聊天都能先于公共资源释放完成收尾。建议未来 Mock 通过可控阻塞验证停止已受理、回调结束、忙碌清零和真正退出的次序。
