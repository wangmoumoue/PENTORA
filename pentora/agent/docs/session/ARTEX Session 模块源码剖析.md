# ARTEX Session 模块源码剖析

2026-12-21 · 静态源码核对 · [PENTORA 适配设计](PENTORA%20Agent%20Session%20与轻量工具接口架构设计.md)

**最重要的区分是“谁还活着”和“什么被保留了”。** ARTEX 可以在一次任务里长期复用同一个 Worker，在每次执行时新建 Session，按意图编号恢复旧消息，在一次 Prompt 内多次请求共享 Provider。释放本次 Session 后，历史文件、任务对象和底层客户端仍可能存在。四个层次各有自己的身份和终止条件。

## 1. 核对范围与阅读方式

以本机 /home/wang/ARTEX 工作树为准，HEAD 为 b84e669。A/ 表示该仓库。[A/go.mod:6-6](../../../../../../ARTEX/go.mod#L6) 声明 github.com/Autumn-27/norma v0.4.11，[A/go.mod:83-83](../../../../../../ARTEX/go.mod#L83) 使用 replace 将实际实现指向 github.com/BaaRai/Norma v0.4.13。N/ 表示本机 Go 模块缓存 github.com/!baa!rai/!norma@v0.4.13。链接针对本机目录，换机器时可按文件名、符号和行号检索。

下文的“已实现”来自这些源码中的调用和赋值。“推断”表示从分支或缺少同步保证推导的使用限制。“未确认”列出静态阅读不能证明的运行结果。未执行 ARTEX、模型或外部工具。工具分析止于声明、准入、调用与结果交接。

### 1.1 对象地图

| 层次 | 创建和持有 | 对外可见的边界 |
|---|---|---|
| 任务角色组合 | Server.agentsForTask 在锁内按任务 ID 缓存 taskAgentBundle，组合包含四个 taskLLMRuntime 和三个角色实例。工厂把同一 transcript.Store 注入这三个角色。[A/server/task_llm.go:25-33](../../../../../../ARTEX/server/task_llm.go#L25-L33)、[A/server/task_llm.go:862-933](../../../../../../ARTEX/server/task_llm.go#L862-L933) | 任务可多次进入同一角色。缓存失效允许重建组合 |
| 角色对象 | Planner、Worker、MainAgent 持有 prov、tx、窗口和轮数设置等。[A/agent/planner.go:30-71](../../../../../../ARTEX/agent/planner.go#L30-L71)、[A/agent/worker.go:73-95](../../../../../../ARTEX/agent/worker.go#L73-L95)、[A/agent/mainagent.go:23-53](../../../../../../ARTEX/agent/mainagent.go#L23-L53) | 承担业务输入、选项和结果验收。Goals 在这个入口由函数承担 |
| Session 实例 | 业务函数或 captureRun 创建 agentcore.Session，持有选项、历史和可选记录器。[A/agent/session.go:27-34](../../../../../../ARTEX/agent/session.go#L27-L34)、[N/agentcore/agentcore.go:268-292](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L268-L292) | 一个实例能按顺序接受多个 Prompt。文件名相同不保证复用同一个内存对象 |
| 一次 Prompt / Query | Prompt 准备输入，Query 在迭代时创建局部 loop。[N/agentcore/agentcore.go:493-589](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L493-L589)、[N/harness/query.go:211-224](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L211-L224) | 包含当前轮次、当前累计量、继续条件和终态。可有零次、一次或多次模型调用 |
| Provider 与一次请求 | 角色路由实现 Provider，按请求解析实际模型。[N/llm/provider.go:180-185](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L180-L185)、[A/server/task_llm.go:233-278](../../../../../../ARTEX/server/task_llm.go#L233-L278)、[A/server/server.go:839-878](../../../../../../ARTEX/server/server.go#L839-L878) | 一次 Complete 或 Stream 接收一份 CompletionRequest 和上下文。共享客户端不等于共享消息 |
| 业务存储和通知 | 图、活动、主会话分段以及本地 transcript 各自保存不同内容。[A/db/exploration.go:1675-1690](../../../../../../ARTEX/db/exploration.go#L1675-L1690)、[A/db/exploration.go:2589-2604](../../../../../../ARTEX/db/exploration.go#L2589-L2604)、[N/transcript/transcript.go:37-61](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L37-L61) | 活动通知、历史文件和业务记录没有统一的事务提交点 |

### 1.2 一条可追踪的正常路径

以 Worker 为例。Server 装配时将 workerRuntime 及历史存储注入 NewWorker。Engine 的一个工作循环拿到执行上下文并调用 Execute。Worker 在 execute 内构造选项，为当前意图建立会话，有存储时恢复历史，随后调用 captureRunSession。后者遍历 Session.Prompt。Norma 将会话输入送给 Query，由查询循环构造请求并调用角色 Provider。模型结果回到查询循环后，可能继续一轮，也可能交付 Terminal。ARTEX 消费终态，返回终止原因、业务写入统计及错误，延迟调用 Close。引擎据此处理后续运行。

对应位置为 [A/server/task_llm.go:874-888](../../../../../../ARTEX/server/task_llm.go#L874-L888)、[A/server/engine.go:1681-1709](../../../../../../ARTEX/server/engine.go#L1681-L1709)、[A/agent/worker.go:687-705](../../../../../../ARTEX/agent/worker.go#L687-L705)、[A/agent/worker.go:911-991](../../../../../../ARTEX/agent/worker.go#L911-L991)、[A/agent/capture.go:105-121](../../../../../../ARTEX/agent/capture.go#L105-L121)、[N/harness/query.go:800-825](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L800-L825)、[N/harness/query.go:373-381](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L373-L381)。下文拆开最容易混淆的环节。

## 2. 从 ARTEX 选项到 Norma 实例

### 2.1 包装入口为什么有必要

**已实现。** [A/agent/session.go:27-46](../../../../../../ARTEX/agent/session.go#L27-L46) 在工具列表为 nil 时主动传入空切片。Norma 的 NewSession 遇到 nil 会装入默认工具集，见 [N/agentcore/agentcore.go:284-292](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L284-L292)、[N/tool/registry.go:62-65](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/registry.go#L62-L65)。ARTEX 通过区分“未设置”和“显式为空”避免无意加载默认能力。要求沙箱或没有匹配的 Shell 类工具时还会禁用后台任务。这个检查不取消其他显式选项所增加的能力。

两种所有权入口在 [A/agent/capture.go:34-45](../../../../../../ARTEX/agent/capture.go#L34-L45) 分开。captureRun 自建会话并延迟关闭，captureRunSession 借用已有会话，只消费这次输入。后者使 Goals 能在第一次业务验收未通过后，带着已有历史再提交一次。[A/agent/session.go:57-61](../../../../../../ARTEX/agent/session.go#L57-L61) 的 resumeSession 仅转交恢复并包装错误，没有自动降级到空历史的异常分支。

### 2.2 Options 是构造输入

| 字段组 | 语义与设计目的 | 依据 |
|---|---|---|
| Provider、Deps、NonStreaming | 提供模型入口，可覆盖单次调用依赖，控制整包或流式读取 | [N/agentcore/agentcore.go:29-42](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L29-L42)、[N/agentcore/agentcore.go:231-240](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L231-L240) |
| SystemPrompt、AppendSystemPrompt、DynamicBoundary、SystemReminderFunc | 区分系统段、追加段、动态边界和本次提醒。提醒不必作为普通历史永久追加 | [N/agentcore/agentcore.go:37-39](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L37-L39)、[N/agentcore/agentcore.go:157-168](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L157-L168)、[N/harness/query.go:807-821](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L807-L821) |
| Tools、DeferredTools、UnlockSet、PermissionMode、AllowedTools、DisallowedTools、CanUseTool、Hooks | 分开声明能力、可见性、执行前裁决和事件钩子 | [N/agentcore/agentcore.go:42-63](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L42-L63) |
| Compaction、Compactor、OnWarn | 内置上下文管理、自定义上下文管理和配置警告。两者同时设置时优先自定义实现 | [N/agentcore/agentcore.go:67-83](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L67-L83)、[N/agentcore/agentcore.go:297-305](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L297-L305) |
| MaxTurns、MaxDuration、Settlement、MaxTokens、Temperature、MaxConcurrency、TokenBudget | 分别控制轮次、时长、收尾、单次输出、请求参数、工具并发和继续条件，不属于一个统一计数器 | [N/agentcore/agentcore.go:168-180](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L168-L180)、[N/agentcore/agentcore.go:212-223](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L212-L223) |
| Transcript、SessionID、DisableBackgroundTasks | 指定可选存储、历史标识以及后台资源开关 | [N/agentcore/agentcore.go:212-231](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L212-L231) |

**两个不同的压缩入口。** [A/server/task_llm.go:913-913](../../../../../../ARTEX/server/task_llm.go#L913) 给 Planner 注入 ARTEX 自己的 Compactor，[A/agent/planner_progress.go:108-115](../../../../../../ARTEX/agent/planner_progress.go#L108-L115) 在规划轮开始时把探索存储交给它，[A/agent/compaction.go:79-97](../../../../../../ARTEX/agent/compaction.go#L79-L97) 根据探索状态判断是否需要处理。Norma 的会话压缩则接收本轮消息与上下文窗口。两条路径可以共享 Provider，但触发条件和处理对象不同。这里不继续追踪压缩算法。

### 2.3 Session 真正持有的字段

字段定义集中在 [N/agentcore/agentcore.go:268-281](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L268-L281)，构造顺序见 [N/agentcore/agentcore.go:284-368](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L284-L368)。

| 字段 | 所属资源和变化时机 |
|---|---|
| opts | 保存传入的 Options 值。接口、指针和切片仍可指向外部对象，不能推断为深复制 |
| registry、unlock | 本次工具目录和延迟能力可见性。UnlockSet 可以由外部传入，存在跨实例共享的可能 |
| compactor、planCtrl | 可选上下文管理和权限模式控制。只有启用相应选项才会创建 |
| messages | 当前内存消息序列。Prompt 接收输入、终态回写、Resume、Reset 都可能改变它 |
| usage | 最近回写的用量或刚从历史恢复的累计值。精确口径见第 5 节 |
| sessionID | 显式标识或新生成的 ID。决定关联与文件名，不是互斥锁 |
| store、writer | 可选的历史存储和本次写入游标。没有 Transcript 仍有内存 Session |
| tasks | 可选后台资源管理对象。Session.Close 直接处理的资源，仅此字段对应的管理对象 |

**推断。** 这里看不到保护整个 Prompt、Resume、Reset 的会话级串行化机制。Messages 直接返回当前切片，Query 仅复制外层消息切片。Writer 的锁也只保护写入路径。因此调用方应避免对同一 Session 并发修改，不能将不同会话共享 Provider 的做法直接套用到 Session。依据见 [N/agentcore/agentcore.go:383-413](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L383-L413)、[N/harness/query.go:220-224](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L220-L224)、[N/transcript/transcript.go:159-169](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L159-L169)。

## 3. 消息历史、上下文和恢复

### 3.1 三份不同的数据

1. **会话内存。** Prompt 先按选项处理记忆、钩子及后台通知，再把用户消息追加到 s.messages。有 writer 时同步发起记录，并把标识放入上下文。上述动作在返回迭代器前已经执行。只创建迭代器却没有消费，也可能留下用户消息。见 [N/agentcore/agentcore.go:493-541](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L493-L541)。
2. **本次模型可见的上下文。** system 合并系统段和可选索引。Query 构造局部消息，按需调用 Compactor.Pre。请求采用 ContextView.View 或 MessagesForAPI，后者取边界后消息，移除边界标记及不配对的调用块。SystemReminder 会临时放到模型请求前部。见 [N/agentcore/agentcore.go:475-481](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L475-L481)、[N/harness/query.go:433-439](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L433-L439)、[N/harness/query.go:800-820](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L800-L820)、[N/llm/boundary.go:90-140](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/boundary.go#L90-L140)。
3. **可恢复记录。** Store 按会话 ID 形成 JSONL 主文件。记录有 UUID、父记录、时间、消息、可选用量或边界信息。每次 Append 打开、追加、刷新并关闭文件。Store 和 Writer 各有锁，作用域是相应对象。见 [N/transcript/transcript.go:37-98](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L37-L98)、[N/transcript/transcript.go:159-226](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L159-L226)。文件存在不代表下一次调用自动把它读入。

当显式开启可选上下文扩展时，ARTEX 的 enableNoa 尝试设置外部 Compactor，成功后清除内置 Compaction 并包装 Provider。失败会警告并保留原路径。[N/noaadapter/noa.go:31-49](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/noaadapter/noa.go#L31-L49) 内部还有自身的会话状态，不能把它等同于 agentcore.Session。见 [A/agent/noa.go:44-81](../../../../../../ARTEX/agent/noa.go#L44-L81)。未确认具体部署是否启用。

### 3.2 落盘与恢复的精确边界

| 操作 | 实际行为与影响 |
|---|---|
| NewWriter | 按指定 ID 定位文件，初始 last 为空。文件已有内容也不会因此执行 Resume。[N/transcript/transcript.go:174-190](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L174-L190) |
| Load | 文件不存在返回空记录和空错误，损坏行返回错误。缺少 Transcript 与文件暂不存在是两种情况。[N/transcript/transcript.go:103-126](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L103-L126)、[N/agentcore/agentcore.go:401-409](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L401-L409) |
| Resume | 提取消息和累计量，清理不适合重放的内容及孤立调用块，重设 ID，以末条 UUID 构造续写器。提取时跳过 boundary 元记录，不是按 ParentUUID 只重建一条分支。[N/transcript/transcript.go:132-153](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L132-L153)、[N/agentcore/agentcore.go:409-449](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L409-L449) |
| 新边界 | 查询循环记录边界和边界后需要保留的消息，重记部分使用零用量。恢复出的记录列表与一次模型实际可见消息可能不同。[N/harness/query.go:335-352](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L335-L352) |
| Writer 失败 | write 保存首次追加错误，Err 可查询。RecordMessage 无错误返回值，当前 Session.Close 未检查 Writer.Err。模型成功本身不证明记录已完整落盘。[N/transcript/transcript.go:194-226](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L194-L226)、[N/agentcore/agentcore.go:374-379](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L374-L379) |
| Reset / Close | Reset 只清空内存消息和用量。Close 清理可选后台资源。未见删除 transcript、关闭共享 Provider 或将实例标为不可再次使用的统一状态。[N/agentcore/agentcore.go:374-396](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L374-L396)、[N/tool/task.go:627-638](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/task.go#L627-L638) |

**活动另走一条路径。** ARTEX 的 captureRunSession 产生上层活动并交给 emit 回调。Engine 的 emitActivity 处理活动追加失败和通知，写入目标为 exploration 下的 activity。该路径与 Writer 追加原始消息各自执行，不能用收到通知来证明历史文件可恢复。见 [A/agent/capture.go:69-81](../../../../../../ARTEX/agent/capture.go#L69-L81)、[A/server/engine.go:918-974](../../../../../../ARTEX/server/engine.go#L918-L974)、[A/db/exploration.go:1675-1690](../../../../../../ARTEX/db/exploration.go#L1675-L1690)。

**审查推断。** 用户消息、助手消息和工具结果逐步追加。中断时可能只有前半段。Resume 的清理能改善下一次输入，但不能撤销此前发生的业务写入。ARTEX 在一次调用中生成的活动记录，也不构成上述文件写入的原子确认。

## 4. 一次 Prompt 究竟运行了什么

### 4.1 从模型入口到终态

1. **装入调用依赖。** Session.Prompt 生成 QueryInput，传递历史、系统段、Provider、工具目录、选项和可选 Recorder。QueryDeps.withDefaults 在未覆盖时才绑定 Provider.Stream 和 Complete。Worker 与 Main 可以通过 attachSideCapture 包装这两个入口，缺少必要关联信息或发布者时维持原路径。依据为 [N/agentcore/agentcore.go:542-579](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L542-L579)、[N/harness/query.go:187-208](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L187-L208)、[A/agent/side_questions.go:12-22](../../../../../../ARTEX/agent/side_questions.go#L12-L22)、[A/sidequestion/capture.go:88-107](../../../../../../ARTEX/sidequestion/capture.go#L88-L107)。
2. **进入局部循环。** 迭代 Query 时创建 loop，复制本次消息切片，准备工具声明，初始化轮数、起始时间和工具上下文。每次 Prompt 都有新的 loop。Go 的迭代接口本身不要求为每次 Prompt 另开线程。见 [N/harness/query.go:211-224](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L211-L224)、[N/harness/query.go:394-439](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L394-L439)。
3. **交给模型。** CompletionRequest 包含 System、DynamicBoundary、Messages、Tools、MaxTokens 和可选参数。流式路径逐事件累积，整包路径等待 Message、停止原因、Usage 和错误。外层复用统一的事件模型，整包模式同样可能产生多个上层事件。见 [N/llm/types.go:189-214](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L189-L214)、[N/llm/provider.go:180-185](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L180-L185)、[N/harness/query.go:807-899](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L807-L899)、[N/harness/query.go:909-944](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L909-L944)。
4. **决定是否继续。** 成功时追加助手消息，记录本次增量并可能发出累计用量。无工具调用时，输出限制恢复、停止钩子、通知或 Token 条件仍可能延续查询。存在工具交接时，结果以相关联的内容块进入历史，随后判断取消、时长和轮次。见 [N/harness/query.go:463-549](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L463-L549)、[N/harness/query.go:551-606](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L551-L606)。
5. **终态回写。** finish 生成 KindResult。Terminal 中有 Reason、Err、Usage、Turns、Messages 和 Text。Prompt 在向消费者转交这个终态前更新 s.messages 与 s.usage。若消费者提前中止，不能假定收到终态或完成统一回写。见 [N/harness/event.go:25-48](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/event.go#L25-L48)、[N/harness/event.go:66-73](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/event.go#L66-L73)、[N/harness/query.go:373-381](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L373-L381)、[N/agentcore/agentcore.go:579-589](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L579-L589)。
6. **应用侧收口。** captureRunSession 观察文本、调用、结果、用量和终态，返回最终文本、终止原因和错误。它还会维护跟踪信息并在特定保护条件下提前返回。应用层最终是否接受由角色判断。见 [A/agent/capture.go:45-75](../../../../../../ARTEX/agent/capture.go#L45-L75)、[A/agent/capture.go:109-175](../../../../../../ARTEX/agent/capture.go#L109-L175)、[A/agent/capture.go:190-223](../../../../../../ARTEX/agent/capture.go#L190-L223)。

### 4.2 哪些结构经过了校验

| 对象 | 能确认的性质 | 不能直接得出的结论 |
|---|---|---|
| llm.Message、ContentBlock | 保留角色、文本和带 ID 的结构块。[N/llm/types.go:35-94](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L35-L94)、[N/llm/types.go:121-151](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L121-L151) | 把文本拼起来无法还原所有结构和引用 |
| ToolSchema、调用输入 | 工具声明有输入 Schema。流式聚合时，空或非法片段可被替换为空对象，常规执行入口另有输入校验。[N/harness/query.go:827-865](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L827-L865)、[N/harness/tools.go:28-46](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/tools.go#L28-L46) | 无法据此承诺最终助手回复通过了任意 JSON Schema |
| Terminal | 统一报告终止原因、错误、文本、消息和计量。部分限制路径的错误为 nil。[N/harness/query.go:531-532](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L531-L532)、[N/harness/query.go:590-604](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L590-L604) | 有终态、文本非空或无错误都不能单独证明业务目标达成 |
| 角色结果 | Goals 读取实际新记录，Planner 检查业务进展，Worker 返回写入计数，Main 返回用户文本。见第 7 节 | 四种结果不应被统一解释为模型生成的成功标记 |

## 5. 轮数、Token 和失败语义

### 5.1 四个需要单独计数的单位

| 单位 | 定义与限制 |
|---|---|
| 角色调用 | 一次 Plan 或目标初始化可以多次尝试。上层恢复与重试不受单个 Query 的轮数统一约束。[A/agent/planner_progress.go:101-163](../../../../../../ARTEX/agent/planner_progress.go#L101-L163)、[A/agent/goals.go:235-271](../../../../../../ARTEX/agent/goals.go#L235-L271) |
| Prompt | 每次建新的 Query 区域。复用同一 Session 时带着消息进入新一轮，但 loop 的 turnCount 从 1 开始。[N/harness/query.go:220-224](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L220-L224)、[N/harness/query.go:394-406](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L394-L406) |
| 工具轮 | 处理完工具结果后计算下一轮，超过正数 MaxTurns 才切入收尾或终止。若一次回复包含多个调用块，并不会对每个块都加一轮。[N/harness/query.go:536-605](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L536-L605) |
| 模型尝试 | 同一轮可能因输出限制或上下文恢复再次发请求，底层路由也可能重试。Query 另有 10000 次循环防护。[N/harness/query.go:269-278](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L269-L278)、[N/harness/query.go:426-461](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L426-L461)、[N/harness/query.go:660-676](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L660-L676)、[A/server/task_llm.go:386-429](../../../../../../ARTEX/server/task_llm.go#L386-L429) |

例如 MaxTurns 为 1 时，第一份回复可触发工具交接，之后尝试进入下一普通轮时才命中轮数上限。若设置 Settlement，还可能发出收尾请求。settleMaxTurns 采用显式正数或回退到 2，收尾仍保留最初的限制原因。见 [N/harness/query.go:491-498](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L491-L498)、[N/harness/query.go:576-641](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L576-L641)。TokenBudget 的 checkBudgetContinue 参考输出量决定是否鼓励继续，不能当作强制计费上限，见 [N/harness/query.go:681-704](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L681-L704)。

### 5.2 为什么 Session.Usage 可能比历史总量小

- **请求层。** Usage 有输入、输出、缓存读取和写入四项。流式 Accumulator 处理增量和回显，整包路径在无调用错误时才把返回用量加到 loop。见 [N/llm/types.go:154-186](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L154-L186)、[N/llm/accumulate.go:31-87](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/accumulate.go#L31-L87)、[N/harness/query.go:885-893](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L885-L893)、[N/harness/query.go:909-917](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L909-L917)。
- **本次查询。** loop 新建时未从 Session.usage 初始化。usageDelta 计算消息增量，写入 Writer。KindUsage 与 Terminal.Usage 则给出这次查询截至当时的累计量。见 [N/harness/query.go:211-224](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L211-L224)、[N/harness/query.go:354-361](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L354-L361)、[N/harness/query.go:463-475](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L463-L475)、[N/harness/query.go:373-381](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L373-L381)。
- **跨 Prompt。** Resume 先从历史还原总量，但下一次 KindResult 是赋值替换。举例，若恢复得到 100 个输入 Token，新 Prompt 的终态报告 30，收到终态后的 Usage 返回 30。若完整写入了这 30 且历史无重复记账，再次从历史恢复才可能得到 130。这是根据赋值规则推演的算例。见 [N/agentcore/agentcore.go:386-413](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L386-L413)、[N/agentcore/agentcore.go:542-589](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L542-L589)、[N/transcript/transcript.go:132-145](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L132-L145)。
- **应用记录。** captureRunSession 发送 usage 快照和 result，底层 Recorder 还可单独向用量接收者和数据库报告。不能把同一调用的多份观测相加。部分失败尝试在底层可见，上层未必完整累计。见 [A/agent/capture.go:175-220](../../../../../../ARTEX/agent/capture.go#L175-L220)、[A/llmrec/llmrec.go:330-371](../../../../../../ARTEX/llmrec/llmrec.go#L330-L371)、[A/llmrec/llmrec.go:390-417](../../../../../../ARTEX/llmrec/llmrec.go#L390-L417)、[A/server/engine_budget.go:85-95](../../../../../../ARTEX/server/engine_budget.go#L85-L95)。

### 5.3 超时、取消、错误和资源退出

**信号如何到达会话。** runTaskRoutine 把运行上下文交给各循环。Planner 从 execContextFor 派生当前执行上下文。Worker 通过 intentWorkContext 增加独立的工作取消函数，还可能固定本次使用的模型配置。角色再把上下文沿 captureRunSession、Prompt、Query 传给模型调用。Main 的回合从 Server 上下文单独派生。参见 [A/server/engine.go:360-365](../../../../../../ARTEX/server/engine.go#L360-L365)、[A/server/engine.go:1342-1366](../../../../../../ARTEX/server/engine.go#L1342-L1366)、[A/server/engine.go:1583-1599](../../../../../../ARTEX/server/engine.go#L1583-L1599)、[A/server/engine.go:1642-1654](../../../../../../ARTEX/server/engine.go#L1642-L1654)、[A/server/server.go:5167-5171](../../../../../../ARTEX/server/server.go#L5167-L5171)。执行单元可以分别取消，不能据共享 Provider 推断它们共享取消状态。


| 边界 | 实际行为 |
|---|---|
| 任务控制 | ARTEX 的 Pause 设置暂停并取消执行上下文。Resume 清除暂停标识并通知，execContextFor 在可运行且旧上下文无效时生成新上下文。不能让已取消的 Prompt 原地复活。[A/server/engine.go:284-291](../../../../../../ARTEX/server/engine.go#L284-L291)、[A/server/engine.go:483-514](../../../../../../ARTEX/server/engine.go#L483-L514)、[A/server/engine.go:543-560](../../../../../../ARTEX/server/engine.go#L543-L560) |
| 角色时间 | clampMaxDuration 取角色预算与任务剩余时间中的有效较小值，计算剩余时最低按一秒。Planner 常规路径仅在设置正 runTimeout 时再加外层时限和宽限。不能假定所有工厂路径都设置它。[A/agent/taskclock.go:117-133](../../../../../../ARTEX/agent/taskclock.go#L117-L133)、[A/agent/planner_progress.go:107-125](../../../../../../ARTEX/agent/planner_progress.go#L107-L125)、[A/server/task_llm.go:880-918](../../../../../../ARTEX/server/task_llm.go#L880-L918) |
| Norma 时间 | MaxDuration 给 toolCtx 增加截止，并在工具轮结束判断时长。CallModel 和 CallModelSync 使用 l.ctx，普通无调用块的完成分支可先返回。故这不是每个模型请求的独立硬超时。[N/harness/query.go:406-416](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L406-L416)、[N/harness/query.go:491-532](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L491-L532)、[N/harness/query.go:590-603](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L590-L603)、[N/harness/query.go:848-854](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L848-L854)、[N/harness/query.go:909-915](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L909-L915) |
| 模型异常 | 父上下文已取消时报告中断。部分上下文溢出可尝试恢复，失败可报告 prompt_too_long，其他模型错误通常进入 model_error。观察者既要看迭代错误，也要看 Terminal.Err 和 Reason。[N/harness/query.go:418-461](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L418-L461)、[A/agent/capture.go:109-119](../../../../../../ARTEX/agent/capture.go#L109-L119)、[A/agent/capture.go:190-223](../../../../../../ARTEX/agent/capture.go#L190-L223) |
| 提前退出 | 消费者停止迭代时部分路径直接返回。工具等待中断时可产生合成中断结果。得到中断事件不能证明所有后台工作已退出。[N/harness/query.go:439-442](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L439-L442)、[N/harness/streaming.go:161-213](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/streaming.go#L161-L213) |
| 关闭 | Close 只对可选任务管理资源调用 Cleanup，并清空引用。未见其自动取消一个正在执行的 Prompt，亦未见关闭外部 Provider。任务 goroutine 的加入由运行时另行管理。[N/agentcore/agentcore.go:374-379](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L374-L379)、[N/tool/task.go:627-638](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/task.go#L627-L638)、[A/server/engine.go:360-377](../../../../../../ARTEX/server/engine.go#L360-L377) |

## 6. 工具抽象与 Session 交接边界

以下到达调用契约即停止，不展开任何具体工具实现。

| 环节 | 接口与可观察行为 | 源码 |
|---|---|---|
| 声明 | CoreTool 声明名称、描述、附加说明、输入结构、只读和并发属性、权限判定及 Call。ToolContext 传入关联 ID 等调用环境，Result 包含内容、错误标志和可选附加消息 | [N/tool/tool.go:22-73](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/tool.go#L22-L73)、[N/tool/tool.go:96-116](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/tool.go#L96-L116) |
| 注册与发现 | Registry 以名称查询，另存展示顺序，同名追加会替换映射。Schemas 输出模型可见声明，延迟声明还可能被过滤 | [N/tool/registry.go:6-55](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/registry.go#L6-L55)、[N/harness/query.go:394-402](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L394-L402) |
| 解析和权限 | 未知名称产生错误结果。常规输入执行结构校验，声明接受原始输入者另走分支。Evaluate 合并拒绝规则、工具裁决、权限模式和可选询问。前置钩子还能阻止或更新输入 | [N/harness/tools.go:28-83](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/tools.go#L28-L83)、[N/permission/permission.go:88-135](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/permission/permission.go#L88-L135) |
| 调用和回执 | 使用工具上下文交接，调用错误可转为 IsError 结果，后置钩子观察结果。ToolUseID 绑定原调用。工具失败有时只是下一轮输入，不必然使模型查询立即失败 | [N/harness/tools.go:85-124](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/tools.go#L85-L124)、[N/harness/query.go:536-547](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L536-L547) |
| 并发与顺序 | streamExec 根据并发属性控制开始条件，用查询局部信号量限制并发，结果按登记顺序收集。此限制针对工具，不能当作模型并发许可 | [N/harness/streaming.go:53-105](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/streaming.go#L53-L105)、[N/harness/streaming.go:218-229](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/streaming.go#L218-L229)、[N/harness/query.go:216-222](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L216-L222) |

**设计启示。** 注册、向模型展示和最终获准执行是三道判断。工具关联 ID 能配对请求和返回，不能提供权限。PENTORA 的固定合成场景只需要显式只读目录、严格参数、默认拒绝和可核对的事件，不需要移植这套执行循环。

## 7. 四个角色的会话策略

### 7.1 Goals，初始化内允许一次复用

- **创建者与输入。** Server 取任务组合的 runtime，向 DecomposeGoalsWithProvider 提供上下文、目标、描述和业务存储。函数检查 Provider、探索存储和输入，记下已有目标 ID。见 [A/server/goals.go:466-485](../../../../../../ARTEX/server/goals.go#L466-L485)、[A/agent/goals.go:149-176](../../../../../../ARTEX/agent/goals.go#L149-L176)。
- **标识与持有。** 外层上下文写入 expN-goals。Options 未传 Transcript 或 SessionID，Norma 因此另生成内部 ID。Prompt 只有配置 writer 时才再向上下文写入 SessionID。这里不应将外层标识误解为已有同名可恢复文件。活动被标注为 planner。见 [A/agent/goals.go:173-174](../../../../../../ARTEX/agent/goals.go#L173-L174)、[A/agent/goals.go:213-235](../../../../../../ARTEX/agent/goals.go#L213-L235)、[N/agentcore/agentcore.go:339-342](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L339-L342)、[N/agentcore/agentcore.go:532-537](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L532-L537)。
- **退出与验收。** MaxTurns 为 8。第一次调用无运行错误却未新增有效目标时，原 Session 再提交一次。每次 Prompt 重新计算轮数。取消和执行错误直接返回。最终读取新增记录，不接受纯文本替代，退出时关闭。Server 对明确缺少 Provider 有单独的原始目标回退。见 [A/agent/goals.go:229-305](../../../../../../ARTEX/agent/goals.go#L229-L305)、[A/server/goals.go:486-517](../../../../../../ARTEX/server/goals.go#L486-L517)。

### 7.2 Planner，稳定的记录标识与短生命周期对象

- Engine 包装执行上下文调用 Plan。普通分支允许一次符合条件的无进展恢复，可能进入两次 planOnce。每次都通过 captureRun 新建和关闭 Session。见 [A/server/engine.go:1361-1367](../../../../../../ARTEX/server/engine.go#L1361-L1367)、[A/agent/planner_progress.go:101-163](../../../../../../ARTEX/agent/planner_progress.go#L101-L163)、[A/agent/capture.go:34-38](../../../../../../ARTEX/agent/capture.go#L34-L38)。
- 角色入口再包 planningProvider 观察本次拒绝和预算。turnCap 结合已有上限与剩余预算，MaxDuration 和 Settlement 分开传入。见 [A/agent/planner_progress.go:47-79](../../../../../../ARTEX/agent/planner_progress.go#L47-L79)、[A/agent/budget.go:527-554](../../../../../../ARTEX/agent/budget.go#L527-L554)、[A/agent/planner.go:746-795](../../../../../../ARTEX/agent/planner.go#L746-L795)。
- ID 固定为 expN-planner，有存储时写到同一路径。这条 captureRun 路径没有调用 Resume。是否允许继续由业务进展判断，返回目标是否满足、原因和错误。参见 [A/agent/planner.go:807-820](../../../../../../ARTEX/agent/planner.go#L807-L820)、[A/agent/planner.go:848-867](../../../../../../ARTEX/agent/planner.go#L848-L867)。不能用同一文件名推导出每次从头回放历史。

### 7.3 Worker，共享角色与按意图隔离的执行

- Server 创建 Worker，Engine 启动多个工作循环，通过 Execute 或 ExecuteWithMessage 进入同一执行函数。实例持有 Provider 等配置。本次的 Session、输入、回调和写入统计在执行路径内产生。见 [A/server/engine.go:1126-1133](../../../../../../ARTEX/server/engine.go#L1126-L1133)、[A/server/engine.go:1681-1709](../../../../../../ARTEX/server/engine.go#L1681-L1709)、[A/agent/worker.go:225-235](../../../../../../ARTEX/agent/worker.go#L225-L235)、[A/agent/worker.go:687-717](../../../../../../ARTEX/agent/worker.go#L687-L717)。
- WorkerSessionID 使用探索号和意图号组成 expN-worker-iM，不依赖工作循环名。选项绑定当前时限、轮数和收尾。活动另标明节点号及执行者。见 [A/agent/worker.go:136-138](../../../../../../ARTEX/agent/worker.go#L136-L138)、[A/agent/worker.go:830-920](../../../../../../ARTEX/agent/worker.go#L830-L920)、[A/agent/budget.go:559-572](../../../../../../ARTEX/agent/budget.go#L559-L572)。
- 每次新建 Session。有历史存储时恢复，恢复失败返回错误。存在历史时会按本次是否有消息和请求 ID 调整继续方式。最终返回终止原因、写入统计和错误。Engine 层的重试也会重新调用角色。见 [A/agent/worker.go:938-991](../../../../../../ARTEX/agent/worker.go#L938-L991)。**未确认** 同一意图被错误地同时调用两次时能否安全合并历史，文件级锁本身不能保证这点。

### 7.4 Main，用户回合占用和历史分段分开管理

- Server 用 chatMu、chatBusy、chatCancel 按任务维护占用，基于服务上下文建立独立回合，选定分段并启动 goroutine。取消发出信号，结束路径删除登记。见 [A/server/server.go:5158-5226](../../../../../../ARTEX/server/server.go#L5158-L5226)、[A/server/server.go:5235-5259](../../../../../../ARTEX/server/server.go#L5235-L5259)、[A/server/server.go:5268-5284](../../../../../../ARTEX/server/server.go#L5268-L5284)。
- newMainSession 新建数据库分段，CurrentMainSeg 缺省为 0。它们不负责创建内存中的 agentcore.Session。见 [A/server/server.go:5061-5077](../../../../../../ARTEX/server/server.go#L5061-L5077)、[A/db/exploration.go:2589-2604](../../../../../../ARTEX/db/exploration.go#L2589-L2604)、[A/db/exploration.go:2624-2631](../../../../../../ARTEX/db/exploration.go#L2624-L2631)。
- Chat 每次接收任务、分段、用户消息和业务依赖，借用 m.prov，传入 m.maxTurns 等选项。原始段使用 expN-main，正分段使用 expN-main-sK。有存储时按段恢复后提交消息，返回文本与错误并关闭。见 [A/agent/mainagent.go:131-188](../../../../../../ARTEX/agent/mainagent.go#L131-L188)、[A/agent/mainagent.go:205-247](../../../../../../ARTEX/agent/mainagent.go#L205-L247)。任务控制回调属于上层业务装配，Session 本身不掌握任务生命周期。

## 8. 责任归属与移植结论

| 层次 | ARTEX 已有责任 | 对 PENTORA 的建议 |
|---|---|---|
| Engine / Server | 启动并发循环、传递取消、任务准入和用户回合占用。见第 5、7 节 | 保留现有运行架构和 Main 独立入口，沿用 PENTORA 自己的暂停语义 |
| 具体 Agent | 构造业务上下文、选择会话范围、核对结果和业务记录。见第 7 节 | 每次调用显式借用依赖，按工作或回合隔离状态 |
| Session / Query | 组织消息、维护局部历史和轮数、交接事件、汇总结果。见第 2 至 5 节 | 保留可解释的历史和计量，简化为显式调用，拒绝自动续跑 |
| Provider | 单次模型请求、响应、取消和底层计量。见第 4、5 节 | 复用已验收的异步 Provider，不另建客户端或并发池 |
| 工具与存储 | 目录、授权、调用结果关联及可选历史存储。见第 3、6 节 | 首版仅固定合成结果和脱敏审计，不移植真实执行、文件恢复与复杂压缩 |

**证据边界。** 以上是本地静态源码分析。没有通过运行验证可选扩展启用情况、同一会话并发编辑、故障后磁盘完整性或后台操作实际退出时间。伴随设计中的新约束是工程建议，并非对 ARTEX 已具备能力的断言。

