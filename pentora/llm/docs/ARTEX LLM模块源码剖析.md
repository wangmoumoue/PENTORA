# ARTEX LLM 模块源码剖析

2026-12-21 · 本地工作树静态阅读 · [配套的 PENTORA 设计](PENTORA%20LLM模块架构设计.md)

**核心结论**　四个任务角色拿到的是按任务和角色区分的 Provider 入口。每次实际请求时，入口再选择可复用的模型客户端。对话历史、轮次和本轮累计用量属于 Session 与查询循环。一次 Agent 调用可能产生多次模型请求，一次请求又可能有多次尝试。理解这几个单位，才能解释实例数量、超时和用量的差异。

## 1. 源码范围和阅读地图

以下默认从 /home/wang/ARTEX 起算，基线 HEAD b84e669，行号按当前工作树。[go.mod:6-6](../../../../../ARTEX/go.mod#L6)、[go.mod:83-83](../../../../../ARTEX/go.mod#L83) 声明的 Norma v0.4.11 被替换为 github.com/BaaRai/Norma v0.4.13。以 Norma/ 开头的定位来自本机 Go 模块缓存 github.com/!baa!rai/!norma@v0.4.13。下文描述可从源码直接读出的行为，推断及未验证项单独注明。没有启动服务、读取实际凭据或请求模型。

| 目录与定位 | 关键对象 | 分工 |
|---|---|---|
| [db/config.go:18-105](../../../../../ARTEX/db/config.go#L18-L105)、[db/config.go:153-224](../../../../../ARTEX/db/config.go#L153-L224) | LLMProfile、ActiveProfile、ProfileByID、SaveProfile | 持久配置、默认选择、按 ID 读取与管理 |
| [agent/provider.go:43-180](../../../../../ARTEX/agent/provider.go#L43-L180)、[agent/provider.go:504-601](../../../../../ARTEX/agent/provider.go#L504-L601) | Config、RetryConfig、NewProvider | 将业务配置翻译为 SDK 配置，构造传输层 |
| [Norma/llm/provider.go:16-128](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L16-L128)、[Norma/llm/provider.go:180-213](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L180-L213) | Provider、Config、StreamEvent | 统一模型边界与协议实现选择 |
| [server/server.go:673-743](../../../../../ARTEX/server/server.go#L673-L743)、[server/server.go:839-878](../../../../../ARTEX/server/server.go#L839-L878) | Server.applyLLM、providerForProfile | 全局入口及按配置复用的客户端 |
| [server/task_llm.go:25-72](../../../../../ARTEX/server/task_llm.go#L25-L72)、[server/task_llm.go:147-188](../../../../../ARTEX/server/task_llm.go#L147-L188) | taskAgentBundle、taskLLMRuntime、taskLLMSelection、taskLLMError | 任务级装配、动态选型、单次选择和错误归属 |
| [server/llmretry.go:26-81](../../../../../ARTEX/server/llmretry.go#L26-L81)、[server/llmpool.go:262-370](../../../../../ARTEX/server/llmpool.go#L262-L370)、[llmpool/pool.go:23-103](../../../../../ARTEX/llmpool/pool.go#L23-L103) | 重试策略、成员与 Pool | 策略覆盖、可选候选池、健康状态共享 |
| [agent/session.go:27-61](../../../../../ARTEX/agent/session.go#L27-L61)、[Norma/agentcore/agentcore.go:268-304](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L268-L304)、[Norma/harness/query.go:197-202](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L197-L202) | newSession、Session、QueryDeps | 组织对话并将调用委派给 Provider |
| [llmrec/llmrec.go:79-150](../../../../../ARTEX/llmrec/llmrec.go#L79-L150)、[db/llm_usage.go:19-36](../../../../../ARTEX/db/llm_usage.go#L19-L36)、[agent/capture.go:175-220](../../../../../ARTEX/agent/capture.go#L175-L220) | Recorder、LLMUsage、captureRunSession | 分别观察模型调用、用量明细及上层活动 |

## 2. 配置与实例从哪里来

### 2.1 三份配置分别解决什么问题

| 对象和字段 | 含义与使用原因 |
|---|---|
| db.LLMProfile 的 ID、Name、IsDefault、Priority、PoolExclude | 身份、显示、默认选择及可选池策略。配置 ID 与供应商的 Model 字符串用途不同 |
| Format、BaseURL、Model、APIKey、Proxy、CustomHeaders | 协议、地址、模型、凭据和连接参数。APIKey、CustomHeaders 排除在普通 JSON 序列化之外，APIKeyHint 另列，不能据此推断所有日志均安全 |
| RatePerSecond、RatePerMinute、ContextWindowK、Streaming、MaxTokens、MaxTokensField | 共享请求速率、上下文容量、调用方式、单次输出上限和对应协议字段名。上下文窗口与输出上限不能互换 |
| ThinkingType、ReasoningEffort、SessionHeaderKey、UserAgent、Options、Retry | 供应商选项、会话标识传递和策略覆盖。传递会话标识不意味着客户端保存聊天历史 |
| agent.Config 的 HTTPTransport、RedirectPolicy、Retry | 运行时附加的传输约束和实际生效的重试策略。RetryConfig 分连接、空响应及流中断三组次数与间隔 |
| Norma llm.Config 的 HTTPClient、RateLimit、MaxRetries、EmptyResponseRetries、MaxTokensField | 构造具体客户端所需的部分。输出上限的值随每轮请求传入，客户端负责字段映射 |

字段依据为 [db/config.go:18-130](../../../../../ARTEX/db/config.go#L18-L130)、[agent/provider.go:43-180](../../../../../ARTEX/agent/provider.go#L43-L180)、[server/server.go:541-566](../../../../../ARTEX/server/server.go#L541-L566)、[Norma/llm/provider.go:76-128](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L76-L128)。Server 在 [server/llmretry.go:26-70](../../../../../ARTEX/server/llmretry.go#L26-L70) 合并策略，[agent/provider.go:570-590](../../../../../ARTEX/agent/provider.go#L570-L590) 将连接和空响应策略交给 SDK，流中断由任务层另行判断。

### 2.2 启动、配置变更和释放

1. **启动选择。** [server/server.go:397-410](../../../../../ARTEX/server/server.go#L397-L410) 先调 loadLLMConfig。ActiveProfile 不可用或该协议需要密钥却缺失时，才尝试 agent.FromEnv（[agent/provider.go:314-396](../../../../../ARTEX/agent/provider.go#L314-L396)）。已读到配置但 applyLLM 构造失败走记录错误的分支，当前分支不会再自动尝试环境配置。无可用配置可以空闲启动。
2. **构造。** loadProfileConfig 按 ID 转换配置（[server/server.go:758-778](../../../../../ARTEX/server/server.go#L758-L778)）。guardModelConfig 和 Config.NewProvider 处理传输与重定向策略。Ollama 使用 OpenAI 兼容格式并补齐本地默认值，Bedrock Gateway 有单独的校验分支。工厂创建带配额识别的 HTTP 客户端，必要时附加亲和包装，再由 SDK 按格式创建协议对象，初始化共享限流器。见 [server/server_mgmt.go:2995-3009](../../../../../ARTEX/server/server_mgmt.go#L2995-L3009)、[agent/provider.go:504-601](../../../../../ARTEX/agent/provider.go#L504-L601)、[agent/provider.go:748-775](../../../../../ARTEX/agent/provider.go#L748-L775)、[Norma/llm/provider.go:187-213](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L187-L213)。此处创建客户端，不表示已经得到模型回复。
3. **复用。** applyLLM 在活动配置相等时复用缓存，否则单独构造并包装 Recorder。providerForProfile 在锁内查缓存，未命中时记下代数，在锁外构造，再次加锁核对代数及是否已有竞争者写入。代数变化会重新解析。并发冷启动允许临时构造多个对象，缓存最终选定一个。按 ID 再读到配置时添加记录及侧向绑定包装，见 [server/server.go:673-708](../../../../../ARTEX/server/server.go#L673-L708)、[server/server.go:839-878](../../../../../ARTEX/server/server.go#L839-L878)、[server/side_questions.go:50-61](../../../../../ARTEX/server/side_questions.go#L50-L61)。
4. **失效。** 配置保存、删除、激活路径见 [server/server_mgmt.go:2452-2455](../../../../../ARTEX/server/server_mgmt.go#L2452-L2455)、[server/server_mgmt.go:2498-2522](../../../../../ARTEX/server/server_mgmt.go#L2498-L2522)、[server/server_mgmt.go:2551-2570](../../../../../ARTEX/server/server_mgmt.go#L2551-L2570)。invalidateProfileAgents 与 invalidateTaskAgents 清理缓存引用（[server/server.go:919-928](../../../../../ARTEX/server/server.go#L919-L928)、[server/task_llm.go:862-873](../../../../../ARTEX/server/task_llm.go#L862-L873)）。Provider 接口没有 Close。由此只能推断后续解析可以获得新实例，不能保证在途请求立即中断、旧连接立即关闭，或配置变更与正在执行的 Session 原子切换。

### 2.3 任务角色的选择顺序

taskLLMRuntime 仅保存 Server、taskID、agentKey。Stream 与 Complete 先向上下文补充任务 ID，再通过 hooks.current 调用 currentFor。taskLLMSelection 保存本次的任务、链版本、实际 Provider、策略、链配置 ID 及健康统计 ID。选择过程见 [server/task_llm.go:233-278](../../../../../ARTEX/server/task_llm.go#L233-L278)、[server/task_llm.go:341-385](../../../../../ARTEX/server/task_llm.go#L341-L385)、[server/task_llm.go:792-835](../../../../../ARTEX/server/task_llm.go#L792-L835)。

| 条件（依次判断） | 实际行为 |
|---|---|
| 任务 ID 非法、查询异常或任务消失 | 返回错误，无法仅凭缓存继续请求 |
| 角色绑定成功解析 | 优先使用绑定，可能经 poolForBinding。绑定读取失败返回未命中，继续向下选择 |
| 任务有配置链 | 需要活动项。上下文固定的 ID 仍在 ready 集合时可覆盖活动项。直接按 ID 获取，不经候选池。链耗尽或选中项无效时报错 |
| 任务没有链且没有可用角色绑定 | 使用全局 Provider，仍不可用时包含 ErrGoalDecompositionNoProvider |

健康统计使用的 ID 与允许更新任务配置链的 profileID 分开。只有链分支给后者赋值。activeCfg 供 nonStreaming 和 maxTokens 读取，解析失败可返回默认值，还可能读到全局配置。它没有接收请求的固定 ID 上下文，不能拿这些辅助值证明某次实际命中的模型（[server/task_llm.go:288-326](../../../../../ARTEX/server/task_llm.go#L288-L326)）。

## 3. 四个角色怎样接入

Server.agentsForTask 按任务 ID 加锁缓存组合，为 goals、planner、worker、mainagent 各建一份路由对象，创建 transcript 存储并注入三个 Agent。构造时的 task-router 是路由标签。多个角色可以共享同一底层配置。Server 还为 Engine 注册按任务取 Planner 和 Worker 的解析器（[server/server.go:294-300](../../../../../ARTEX/server/server.go#L294-L300)、[server/task_llm.go:868-933](../../../../../ARTEX/server/task_llm.go#L868-L933)）。

| 角色 | 调用方、持有关系与调用结束条件 |
|---|---|
| Goals | [server/goals.go:466-517](../../../../../ARTEX/server/goals.go#L466-L517) 从组合取 runtime，BeginLLMCall 和 EndLLMCall 包围分解函数。[agent/goals.go:213-305](../../../../../ARTEX/agent/goals.go#L213-L305) 将入口交给临时 Session，检查实际新增的有效目标，必要时复用会话再尝试一次。该路径没有常驻 GoalsAgent 实例。无 Provider 的特定错误可回退为原始目标，已调用但契约失败则上抛 |
| Planner | [server/engine.go:1365-1368](../../../../../ARTEX/server/engine.go#L1365-L1368) 调 Plan，[agent/planner_progress.go:47-101](../../../../../ARTEX/agent/planner_progress.go#L47-L101) 的 planningProvider 包装角色入口，观察本轮停止原因和预算。[agent/planner.go:746-815](../../../../../ARTEX/agent/planner.go#L746-L815) 将观察者和本轮限制交给会话。一次 Plan 可能经过多个尝试，见 [agent/planner_progress.go:101-160](../../../../../ARTEX/agent/planner_progress.go#L101-L160) |
| Worker | [server/engine.go:1126-1133](../../../../../ARTEX/server/engine.go#L1126-L1133)、[server/engine.go:1681-1709](../../../../../ARTEX/server/engine.go#L1681-L1709) 的多个执行循环复用 Worker。[agent/worker.go:830-911](../../../../../ARTEX/agent/worker.go#L830-L911)、[agent/worker.go:911-960](../../../../../ARTEX/agent/worker.go#L911-L960) 将 w.prov 交给每次执行自己的 Session，按工作身份恢复历史并在退出时关闭。并发共享入口，执行过程中的消息和取消信号各自独立 |
| Main | [server/server.go:5148-5259](../../../../../ARTEX/server/server.go#L5148-L5259) 从任务组合获取 main，用户会话有自己的上下文。[agent/mainagent.go:131-197](../../../../../ARTEX/agent/mainagent.go#L131-L197)、[agent/mainagent.go:205-247](../../../../../ARTEX/agent/mainagent.go#L205-L247) 将 m.prov 交给当前会话，按分段恢复记录，结束返回文本或错误。用户会话与 Worker 执行循环分开 |

### Session 和 Provider 的分界

[agent/session.go:27-34](../../../../../ARTEX/agent/session.go#L27-L34) 规范化选项并创建 Norma Session。[agent/capture.go:34-45](../../../../../ARTEX/agent/capture.go#L34-L45) 的 captureRun 负责建会话并延迟关闭，调用已有会话的 captureRunSession 则消费 Prompt 事件。[Norma/agentcore/agentcore.go:493-510](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L493-L510)、[Norma/agentcore/agentcore.go:542-589](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L542-L589) 把消息、Provider、上限及流选项送入 Query，收到终态才把终态消息和用量赋回 Session。Resume 恢复会话历史，Close 清理本会话后台资源（[Norma/agentcore/agentcore.go:374-405](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L374-L405)）。

**设计推断**　调用方应串行使用同一可变 Session。Provider 可以被不同 Session 引用，不能从这一点推导出同一 Session 的并发写安全。结束一个会话也不应关闭其他会话共用的客户端。

## 4. 从一次请求到上层收到结果

### 4.1 接口和数据

[Norma/llm/provider.go:180-185](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L180-L185) 的 Provider 只有两种调用方式。两者都接收 context.Context 和 CompletionRequest。Complete 等待整条 Message、停止原因字符串、Usage 和错误。Stream 返回由调用者迭代的事件与错误序列。任务层流式选择在遍历序列时执行，单纯得到序列并不证明已发出请求（[server/task_llm.go:471-478](../../../../../ARTEX/server/task_llm.go#L471-L478)）。

| 数据与定位 | 字段 | 使用含义 |
|---|---|---|
| CompletionRequest，[Norma/llm/types.go:196-214](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L196-L214) | System、DynamicBoundary、Messages、Tools | 系统段及其动态边界、已有消息、可用结构声明。调用上下文单独传递 |
| 同上 | MaxTokens、Temperature、Stop、Thinking | 输出限制、可选采样参数、停止序列和模式选项，实际使用取决于调用方和协议 |
| Message 与 ContentBlock，[Norma/llm/types.go:35-94](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L35-L94)、[Norma/llm/types.go:121-151](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L121-L151) | Role、Content、Type、Text、ID、Name、Input、ToolUseID 等 | 消息由有序内容块组成。只取 Text 会丢掉其他类型和关联标识 |
| StreamEvent，[Norma/llm/provider.go:16-56](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L16-L56) | Type、Text、ToolID、ToolName、ToolIndex、StopReason、Usage | 区分起始、文本或其他分片、消息增量与结束。部分事件只有计量信息 |
| Usage，[Norma/llm/types.go:154-186](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L154-L186) | InputTokens、OutputTokens、CacheReadTokens、CacheWriteTokens | 四个整数字段，零值不能单独证明供应商报告了精确零 |

**结构化输出的实际边界。** [Norma/llm/types.go:189-214](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L189-L214) 中 ToolSchema.InputSchema 用于描述特定输入，CompletionRequest 未声明通用最终回复 JSON Schema。[Norma/harness/query.go:827-865](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L827-L865) 会聚合结构化片段，部分无效输入甚至会被替换为空对象。不能把这条路径当成严格的最终回复验证。Goals 在 [agent/goals.go:235-305](../../../../../ARTEX/agent/goals.go#L235-L305) 以新增有效业务记录验证结果。能解析 JSON、满足字段约束、业务写入成功是三道独立检查。这里没有验证各远端协议可能额外支持的能力。

### 4.2 两条执行路径

1. Session.Prompt 构造 QueryInput。默认情况下 QueryDeps 把 CallModel 和 CallModelSync 分别指向 Provider.Stream 和 Complete，显式注入的调用依赖可覆盖默认路径（[Norma/harness/query.go:197-202](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L197-L202)）。查询循环在 [Norma/harness/query.go:815-825](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L815-L825) 构造本轮请求并依据 NonStreaming 分流。
2. **整包路径。** completeTaskLLM 解析当前选择、调用底层 Complete、先累加尝试用量再判断错误和重试。成功一次性返回消息、停止原因及累计量。上层 completeAndExecute 遇到错误会先返回，不能保证失败尝试全部出现在上层累计数中（[server/task_llm.go:386-466](../../../../../ARTEX/server/task_llm.go#L386-L466)、[Norma/harness/query.go:909-924](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L909-L924)）。
3. **流路径。** streamTaskLLM 暂存尚未交付有效输出的头部事件。非空文本等分片、结构开始、消息增量或结束可跨过交付边界，随即依次转发缓冲及后续事件。失败时区分能否重放，未交付的尝试仍可能有用量。这里的 committed 指输出已经可见，与数据库提交无关（[server/task_llm.go:471-577](../../../../../ARTEX/server/task_llm.go#L471-L577)、[server/task_llm.go:649-676](../../../../../ARTEX/server/task_llm.go#L649-L676)）。
4. **组装与反馈。** 查询循环消费事件、向上发出部分可见内容，以 Accumulator 组装 Message、Usage 和 StopReason。流出错仍可能带部分消息（[Norma/harness/query.go:848-899](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L848-L899)）。[agent/capture.go:105-120](../../../../../ARTEX/agent/capture.go#L105-L120)、[agent/capture.go:175-223](../../../../../ARTEX/agent/capture.go#L175-L223) 再将上层事件转换为活动，区分执行错误、上下文取消和终态。消息结束、Session 结束与任务结束由不同层判定。

### 4.3 并发、超时、取消和失败

| 场景 | 处理与限制 |
|---|---|
| 并发调用 | 多个 Worker 循环可以同时调用共享入口。每个流迭代闭包单独保存 selection、pending、committed 和尝试用量。缓存锁仅在查找与发布期间持有。SDK 限流器随实例复用，速率限制与同时在途数含义不同（[server/task_llm.go:471-526](../../../../../ARTEX/server/task_llm.go#L471-L526)、[server/server.go:839-878](../../../../../ARTEX/server/server.go#L839-L878)、[Norma/llm/provider.go:195-198](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L195-L198)） |
| 异步与背压 | Go 的 iter.Seq2 由消费方拉动，yield 返回 false 后停止转发。迭代本身不保证另起 goroutine。上层并发来自执行循环。Recorder 在消费者提前退出且尚未看到 message_stop 时记录放弃，有上下文错误时优先记该错误（[llmrec/llmrec.go:238-272](../../../../../ARTEX/llmrec/llmrec.go#L238-L272)、[llmrec/llmrec.go:299-325](../../../../../ARTEX/llmrec/llmrec.go#L299-L325)） |
| 超时 | Planner 和 Worker 把剩余限制传给 MaxDuration。[Norma/harness/query.go:406-416](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L406-L416)、[Norma/harness/query.go:592-604](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L592-L604) 维护循环时间和独立的 toolCtx，模型调用用 l.ctx。[agent/provider.go:748-775](../../../../../ARTEX/agent/provider.go#L748-L775) 的客户端构造未设置统一总 Timeout。[agent/provider.go:862-870](../../../../../ARTEX/agent/provider.go#L862-L870) 的 30 秒属于连通性测试。不能据此承诺所有模型请求都有相同硬截止 |
| 取消 | SDK 请求绑定上下文，限流与重试等待观察取消，协议路径负责关闭响应体（[Norma/llm/retry.go:29-56](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/retry.go#L29-L56)、[Norma/llm/retry.go:90-100](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/retry.go#L90-L100)、[Norma/llm/ratelimit.go:70-80](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/ratelimit.go#L70-L80)、[Norma/llm/anthropic.go:120-125](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/anthropic.go#L120-L125)）。任务层在退避前后检查上下文。上游停止等待不能证明远端没有消耗 Token |
| 短暂错误 | 连接与空响应在 SDK 处理。任务层 sameProviderRetryPolicy 和 isRetryableStreamError 判断进一步重试。流已输出时不能透明地从开头重播。非流式可以在未交付时再次尝试，仍可能产生用量（[server/task_llm.go:408-429](../../../../../ARTEX/server/task_llm.go#L408-L429)、[server/task_llm.go:551-577](../../../../../ARTEX/server/task_llm.go#L551-L577)、[server/task_llm.go:701-747](../../../../../ARTEX/server/task_llm.go#L701-L747)） |
| 耗尽和连续失败 | 显式链在配额错误或连续失败达到条件后可能调整状态。hooks.exhaust 使用链版本并回读任务，数据库事务锁任务行，旧版本标为 Stale。配额切换可重新选择，普通连续失败分支可能更新链后仍将本次错误返回。流已交付时即使链更新也不能重放（[server/task_llm.go:341-367](../../../../../ARTEX/server/task_llm.go#L341-L367)、[server/task_llm.go:434-466](../../../../../ARTEX/server/task_llm.go#L434-L466)、[server/task_llm.go:590-640](../../../../../ARTEX/server/task_llm.go#L590-L640)、[db/task_context.go:505-585](../../../../../ARTEX/db/task_context.go#L505-L585)） |
| 可选池 | Pool.Stream、Complete 另有成员排序及故障转移判断（[llmpool/pool.go:99-215](../../../../../ARTEX/llmpool/pool.go#L99-L215)、[llmpool/pool.go:265-303](../../../../../ARTEX/llmpool/pool.go#L265-L303)）。任务显式配置链与这个池是两种选择机制。未核实任何部署是否打开池功能 |

## 5. Token 到底统计在哪一层

| 观察点 | 粒度和落点 | 怎样解读 |
|---|---|---|
| 底层 Recorder | [llmrec/llmrec.go:184-260](../../../../../ARTEX/llmrec/llmrec.go#L184-L260)、[llmrec/llmrec.go:330-371](../../../../../ARTEX/llmrec/llmrec.go#L330-L371)、[llmrec/llmrec.go:390-417](../../../../../ARTEX/llmrec/llmrec.go#L390-L417) | 一次被包装的 Stream 或 Complete 调用。根据上下文及会话关联任务和角色，向可选用量接收函数报告，再尝试 InsertLLMUsage，包含模型、配置名、延迟、状态和四项用量。写入失败记录日志。SDK 内部多次传输尝试不一定逐条可见 |
| 正文与诊断 | [llmrec/llmrec.go:238-260](../../../../../ARTEX/llmrec/llmrec.go#L238-L260)、[llmrec/llmrec.go:424-484](../../../../../ARTEX/llmrec/llmrec.go#L424-L484) | 正文记录和上下文遥测有独立开关。关闭正文不等于停用轻量计量。正文可能包含敏感输入，不宜默认复制到其他系统 |
| 流合并 | [llmrec/llmrec.go:284-299](../../../../../ARTEX/llmrec/llmrec.go#L284-L299)、[Norma/llm/types.go:162-186](../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L162-L186)、[server/task_llm.go:494-513](../../../../../ARTEX/server/task_llm.go#L494-L513) | 起始用量 Add。MergeEcho 对回显的输入及缓存取较大值，输出按增量累加。任务层再把本次新增部分向上转发。该规则依赖具体事件协议 |
| 运行预算 | [server/engine_budget.go:85-95](../../../../../ARTEX/server/engine_budget.go#L85-L95)、[server/engine_budget.go:123-133](../../../../../ARTEX/server/engine_budget.go#L123-L133) | 通过上下文注册接收者，供运行期计量。它和数据库明细可能观察同一次调用 |
| 会话活动 | [agent/capture.go:175-220](../../../../../ARTEX/agent/capture.go#L175-L220)、[server/engine.go:918-974](../../../../../ARTEX/server/engine.go#L918-L974)、[db/exploration.go:1675-1690](../../../../../ARTEX/db/exploration.go#L1675-L1690) | usage 展示进行中的累计快照，result 携带终态累计值。Engine 处理活动追加和通知。活动与底层计量分别写入，不能假设同一事务 |

举例说明合并规则。消息开始报告输入 12、缓存读取 3，后续增量回显输入 12、缓存读取 3 并报告输出 4。合并后为输入 12、缓存读取 3、输出 4。若上层又收到相同的 usage 和 result 快照，不能再把两行与底层明细累加。这个算例仅解释字段合并，不推导供应商计费公式。

## 6. 供移植时核对的结论

- **直接可复用的边界**　角色通过统一接口请求模型。共享只读配置和受控资源，消息、取消上下文、分片与用量在调用内隔离。流交付后禁止透明重放。业务完成由调用方检查。
- **与 ARTEX 绑定较深的机制**　角色绑定、配置链版本、候选池、健康状态、正文记录与会话亲和需要额外存储和运维策略。只移植 Provider 契约即可先验证并发、回收和用量。
- **仍待实测**　未执行协议兼容性、底层连接回收、配置热更新竞态、远端实际计费及取消时延验证。源码中的错误处理路径不能替代这些测试。
