# ARTEX WorkerAgent 完整源码分析

2026-12-23 · 独立静态调研 · 供 PENTORA Worker 评审使用

路径从本地 /home/wang/ARTEX 工作树（HEAD b84e669）起算。N/ 表示本机 Go 模块缓存 github.com/BaaRai/Norma@v0.4.13。go.mod:6、83 的 replace 决定实际阅读版本。下文按执行入口和可观察行为追踪，工具仅讨论通用接口与数据边界。没有运行 ARTEX、调用外部工具或据此作并发安全认证。

## 1. 一个 Worker 究竟对应多少工作

**常规装配下，同一任务缓存的一份 Worker 指针由多个工作循环共享。每项领取有自己的控制记录，每次 Execute 又各自新建会话及业务工具集。** 因而四个工作循环、四个并发 Intent、四个活跃会话可以只涉及一个 Worker 对象。反过来，同一 Intent 在重试或恢复时可以先后对应多个 Session 对象。

|从哪里看|实际代码行为|能证明什么|
|---|---|---|
|server/server.go:294–300，server/task_llm.go:862–932|权威解析器检查任务可用性后调用 agentsForTask。taskAgentMu 下按 t.ID 查 taskAgents，未命中才创建 wk 并保存到组合|缓存粒度是任务。失效清空映射，之后可以重新创建，不能推断整个进程只有一个 Worker|
|server/engine.go:1012–1054、1064–1145|Run 登记运行，分别启动规划、过期检查和按配置数量创建的工作 goroutine，给循环分配 work# 名称|循环名称描述运行槽位，不能唯一标识 Intent 或角色实例|
|server/engine.go:1509–1573|每个循环反复 snapshotFor(t)，拿到 worker 后传给 runWorkerStep|常规解析器返回缓存中的同一指针。解析器能替换，旧调用仍可能持有原引用|
|server/engine.go:212–216、624–650、1618–1631|按 Intent ID 注册 workExecution，保存 cancel、done、action|这是控制请求与结算之间的同步记录，里面没有模型客户端、工具集或对话|
|agent/worker.go:687–746、895–942|Execute 和 ExecuteWithMessage 汇入 execute，局部构造 ToolSet、Options、TodoStore、Session 与闭包|本次调用才拥有正在处理的 Intent、工具结果与消息|
|server/engine.go:1921–1963|对暂停项的人工消息入口独立领取，另起 goroutine 复用 runIntent|普通工作循环个数不能用作包括人工续作在内的绝对并发上界|

### 1.1 共享对象的字段

真实类型为 agent.Worker。NewWorker 只保存构造参数，其余通过 setter 装配。定义见 agent/worker.go:73–127、225–227，赋值入口见 server/task_llm.go:874–915。

|字段|持有目的及作用域|
|---|---|
|prov、model|prov 指向带 taskID 和角色键的 taskLLMRuntime，model 装配标识为 task-router。底层配置按运行时选择，不能把字符串当作最终模型名|
|workDir、tx|任务工作根目录和共用 transcript.Store。执行时按工作推导子目录和会话标识。tx 在此指对话存储，和 SQL 事务无关|
|window、windowFn、maxTurns、runTimeout|窗口可从函数动态获取，轮数与持续时间还要结合外层上下文预算。单项时限由工厂显式设置|
|nonStreamingFn、maxTokensFn、noaEnabledFn|在装配当前执行选项时读取。一次 Execute 选定的 Options 与后续请求的模型路由是两层配置|
|findingRecorder、triage|前者承担业务及证据记录，后者提供可选重复判断。它们是共享依赖，记录计数另存于调用内 ToolSet|
|extraTools、gateTraffic、webSearch、proxyAddr、proxyCACert|可选工具、记录查询及环境配置。复用切片里的接口值并不保证底层实例被复制|
|injectConstraints、lessonsBlock|控制约束呈现和附加经验。文本可见性与实际许可分别检查|

server/task_llm.go:233–277、369–381 的 currentFor、Stream、Complete 负责把角色请求路由到实际 Provider。优先检查角色绑定，再看任务配置链，未配置时可使用全局选择。server/engine.go:1583–1600 还会把本次工作选择的配置提示放到子上下文。Worker 不持有可变的当前工作号，也不负责销毁共享路由。agent/worker.go:161–226、248–274 的 setter 直接修改字段，未见统一的读写锁。合理使用前提是对象发布前装配完毕。未验证并发调用 setter 的安全性。

### 1.2 三层隔离和两个例外

- **执行控制。** workMu 保护登记与分离，steerMu 保护工作消息。控制请求在锁内登记 action 和发出取消，放锁后再等 done、调用者取消或超时。detachWork 先移除映射，完成函数在结算路径退出时回传错误。映射消失和数据库写入完成之间有时间差（server/engine.go:624–710）。
- **模型输入。** execute 用局部变量保存当前节点、数据包、工具集、选项及用量。emitWrap 把本次 Intent 编号和循环名称写入活动。每次都分配 TodoStore，不能依赖它跨重试保留（agent/worker.go:702–717、769–795、895–921）。
- **工具参数与输出。** Norma 每次 Query 分配新的 loop、信号量和消息切片。每次调用有独立 ToolContext、ToolUseID 和结果块（N/harness/query.go:211–225，N/harness/tools.go:28–124）。
- **例外一。** 相同探索和 Intent 故意使用相同会话键、可能复用目录。隔离依赖有效领取。不能靠相同会话文件名防止旧持有者迟到写入。
- **例外二。** 多项工作共用图、Provider、记录服务及注入的工具引用。模型也能按许可看到任务级历史。隔离的是本次局部状态，不能推断不同工作互相看不到已提交的任务资料。上述边界来自静态阅读，未做竞态检测。

## 2. 从已发布 Intent 到一次 Execute

Planner 的业务工具逐项登记工作，默认 open，规范化时间后写节点和锚点，再补来源关系。Worker 不接收 Planner 的对话或一份直接传入的工作数组（agent/tools.go:1550–1645、1673–1716，db/exploration.go:326–334）。

|阶段|动作和失败出口|位置|
|---|---|---|
|等待|循环检查根上下文、角色是否就绪、暂停、删除、收尾、预算与终态。有些状态继续可取消等待，删除或结束则退出。没有工作也有等待间隔|server/engine.go:1509–1558|
|挑选|claimNext 读取最多 20 项 ReadyFrontier，数据库先筛本探索、open、时间已到，再按优先级降序和 ID 升序排序|server/engine.go:1989–1998，db/intent_schedule.go:43–62|
|争用|ClaimIntentToken 按状态和到期条件更新一行，记录 owner、令牌、心跳和 running。受影响行数不为一时没有领取成功。claimNext 忽略部分读取和领取错误，空闲表象也可能来自失败|db/exploration.go:1538–1552，server/engine.go:1989–1998|
|准入后复查|runIntent 更新运行时钟。intentWorkContext 取得任务执行上下文，派生带原因取消的 workCtx。若任务已不能执行，尝试按令牌退回 open|server/engine.go:1583–1600、1618–1629|
|登记|注册取消句柄，启动领取续期，附加任务、执行者、权限、环境、预算、事件输出与控制钩子。种子工作另有首次写入唤醒和时限|server/engine.go:1630–1675|
|调用|传工作上下文、循环名、任务 ID、资产仓储、探索仓储、Intent、钩子、活动出口、补充处理回调及 Finding 通知。人工分支另带 requestID 和 message|server/engine.go:1676–1686，agent/worker.go:687–701|
|返回|TerminalReason 说明本次模型循环如何结束，WriteCounts 分 Facts、Assets、Findings，error 表示调用错误。末尾文本通过活动呈现，execute 不把它当作控制协议返回|agent/tools.go:291–319，agent/worker.go:990–991，agent/capture.go:191–224|

db/exploration.go:41–46、449–459 与 server/engine.go:1452–1507 将领取保活和任务时限分开。心跳间隔 15 秒，失效门槛 90 秒。重置按数据库时间把过期或缺心跳的运行项退回 open 并清除令牌。心跳确认丢失领取时取消本次工作，普通续期错误记录后再试。停止函数等待续期 goroutine 退出。令牌约束领取及结算，不能由此推出每一项独立业务副作用都带同样的令牌检查。

## 3. 单项工作如何构造模型输入

### 3.1 任务、图和历史的来源

1. agent/worker.go:702–717 新建 ToolSet，绑定本任务探索、任务编号、ownerNode、资产与公司服务、记录器及回调。ownerNode 是本次关联的默认节点，和数据库里记录领取者的 owner 含义不同。
2. agent/tools.go:604–732、789–949 的 graphOverviewDataFor 提供目标、工作窗口、近期事实、相关结果及历史摘要。Worker 传 planning=false，并在专用视图移除 coverage 和规划续作候选。较长的历史摘要只展示前 300 个字符并标记截断（agent/worker.go:623–645、774–776）。
3. agent/intent_context.go:12–52 独立获取本任务 Intent 显式引用，启动时给两秒和首批 16 项。引用按允许的来源读取，缺失项标注 unavailable。近期概览看不到一项，不代表显式依赖不存在。
4. agent/task_brief.go:36–93、157–183 组织目标摘要、活跃工作和任务状态等，目标窗口最多 50，略过 met 和空文本。Worker 的入口没有独立 goal 参数。任务目的来自图、任务简报和本次交付要求。
5. agent/worker.go:596–610、795–823 从 Intent 解析资产引用，按 ID 取详情并放入本轮数据区。开启覆盖时还调用 writeIntentAutoScope（同文件 662–671，db/task_scope.go:152–186）。这是可见的额外持久化副作用，调用方忽略该写入错误。不能把自动统计范围当成人工授权。

### 3.2 Prompt 的真实位置

workerSystemParts 渲染角色模板，把相对稳定的角色说明与动态部分分开。动态部分追加工作目录说明、经验、可选约束和本项任务。assembleWorkerSystem 按配置决定是否拆为两段并设置动态边界。代码明确把 renderIntentTask 追加进 dynamicTail。附近有旧注释将它称为用户消息，应以实际赋值为准（agent/worker.go:550–562、578–610、784–795、824–825）。

首次用户输入主要是图概览、显式引用、任务简报和资产资料。空概览有简短回退。若已有对话，可改用继续提示。因此每次重新计算概览不等于每次都把概览全文送入模型。提示词说明职责，实际工具可见性和业务许可另有独立检查（agent/worker.go:931–976）。

## 4. Session、历史和上下文窗口

**同一 Intent 可恢复历史，不复用旧 Session 指针。** WorkerSessionID 以 explorationID 和 intentID 组成稳定键，未包含循环名、尝试次数或领取令牌（agent/worker.go:136–146、911–915）。一次执行对应下列顺序。

|顺序|执行行为|依据|
|---|---|---|
|装配|结合单项时间、任务截止、种子上限和轮数预算，配置收尾、工具、窗口、Todo、传输选项和钩子|agent/worker.go:829–907，agent/budget.go:559–571|
|创建|newSession 避免 nil 工具列表触发默认集，按运行条件禁用后台任务。Norma 创建本会话注册表、记录写入器和可选资源|agent/session.go:27–35，N/agentcore/agentcore.go:284–311、335–379|
|恢复|存在 Store 时显式 Resume。文件不存在按空历史处理，读取失败返回错误。恢复消息、用量和追加位置，清理不完整的内容及不成对的工具块|agent/session.go:57–62，N/transcript/transcript.go:103–117，N/agentcore/agentcore.go:401–449|
|续作|恢复后从历史补充可见工具状态。人工消息以请求标记检查是否已记录。重复消息走继续分支，未记录的输入才附加|agent/worker.go:142–159、950–976，agent/deferred.go:97 起|
|运行|captureRunSession 消费同一 Session.Prompt 的事件。Prompt 追加输入，构造 QueryInput，终止事件回填 Session 的 messages 与 usage|agent/capture.go:45–119、191–224，N/agentcore/agentcore.go:493–592|
|释放|defer s.Close 清理会话后台资源，随后执行更早登记的扩展工具 cleanup。持久记录留给以后读取。未见该路径检查 Close 的返回值|agent/worker.go:746–747、940–942，N/agentcore/agentcore.go:374–381|

恢复标记只抑制重复追加人工输入，不能证明历史中所有工作都已完成。恢复失败在调用模型前返回，终止原因留空，因此不符合模型错误重试条件。

### 4.1 四种容易混淆的历史

- **持久对话**由 transcript.Store 和 writer 管理，有自己的记录顺序及会话归属。活动列表没有承担重建整段会话的职责。
- **本次循环的工作消息**由 Query 从现有消息复制切片，按轮追加模型响应和工具结果。终止时 Session 接收终态返回的消息。
- **实际模型输入**由 requestMessages 选择。若提供 ContextView，使用其视图，否则走 MessagesForAPI。系统段、工具声明与本轮消息共同形成请求（N/harness/query.go:211–225、800–824）。
- **探索图摘要**属于跨执行的业务概览。它可出现在首次输入，和模型消息压缩有不同的来源与权限。

默认路径在 N/compaction/compaction.go:173–207 先估算容量，必要时缩减旧工具输出，达到阈值或预测溢出时再摘要。N/harness/query.go:432–463 对上下文溢出有受限的反应式恢复，连续失败不能无限重试。agent/noa.go:44–69 在可选替代组件成功后清除默认 Compaction，失败则保留回退。N/agentcore/agentcore.go:292–307 同样明确同一会话只有一个上下文管理实现。摘要不能代替原始图证据，恢复也不保证在每个请求中重新发送所有历史。

## 5. 工具体系如何与模型交互

### 5.1 从声明到可用工具集合

|契约|职责与证据|
|---|---|
|CoreTool、Spec|N/tool/tool.go:96–135 定义名称、描述、提示、输入模式、只读性、并发安全性、权限判定及 Call。Spec 通过 Build 形成实现，未指定的能力按保守默认值处理|
|ToolSet|agent/tools.go:187–221、321 起、417–434 持有本次归属、业务服务、写计数及回调。agent/tools_insert.go:768–833 提供 Worker 对应的图读取、记录、资产和其他工具集合|
|AugmentTools|agent/worker.go:724–747 与 agent/assembly.go:73–108、119–140 合并基础与附加声明，应用解析、筛选及异常保护，返回集合、延迟信息和清理函数。最终可用集合依部署变化|
|Registry|N/tool/registry.go:12–53 按名字保存实现，同名替换，Schemas 提供声明。N/agentcore/agentcore.go:352–365 另处理延迟工具与解锁集合。注册、向模型展示、真正有权调用是三个问题|
|ToolContext|N/tool/tool.go:22–52，N/harness/tools.go:85–103 为每次调用提供 ID、执行环境、进度出口及输出限制。工具收到当前调用参数与上下文，不需要接管角色实例|
|Result|N/tool/tool.go:60–94 含 Content、IsError 和可选 Extra。Extra 是宿主专用的附加消息通道，外部不可信内容不能进入这一高信任通道|

ARTEX 的 writeExpTool 还检查当前探索仓储，部分兼容工具采用自行解析输入的路径（agent/tools.go:506–560）。默认声明只能说明接口约定，不能据此证明所有业务字段都由 SDK 完整校验。

### 5.2 一次模型请求和一次工具往返

1. **形成请求。** Query.run 取得当前可见 schemas，隐藏延迟项。streamAndExecute 汇集系统段、动态边界、请求消息、声明、输出上限等。QueryDeps 默认映射到 Provider.Stream 或 Complete（N/harness/query.go:196–205、394–405、807–825）。
2. **谁选择工具。** 模型响应中携带工具使用内容块，含调用编号、名称、输入。流式路径收集分段内容，非流式路径检查完整消息块。两条路径都把工具使用交给本次执行器。宿主提供可选能力和拒绝条件，没有预先为每个 Intent 指定固定工具序列（N/harness/query.go:825–907、909–944）。
3. **程序校验。** execOne 按名取实现。未知名称返回关联原调用号的错误块。通常用 ValidateInput 校验 JSON 和声明，声明接受原始输入时由处理器负责。不能假定其等价于完整 JSON Schema 实现（N/harness/tools.go:15–45，N/tool/schema.go:13–42）。
4. **策略校验。** 评估工具自身决定、模式、许可列表及交互策略。Worker 设置 ModeBypass，Norma 仍先处理显式拒绝规则和工具硬拒绝，然后处理模式。ARTEX 另有 Guard、控制和预算钩子。允许后还有 PreToolUse，可阻止或替换输入。当前 execOne 中替换后未看到再次执行同一套模式校验，属于移植时要明确的边界（agent/worker.go:839–846、904–907，server/engine.go:834–859，N/permission/permission.go:86–111，N/harness/tools.go:47–83）。
5. **返回结果。** Call 返回 Result 或 error。执行错误转换为带错误标记的结果，输出按上限处理，调用 PostToolUse 后以 ToolUseID 关联。空内容会有占位表示。拒绝、参数无效等早退可能不经过 PostToolUse，所以不能仅依靠后置钩子统计全部尝试（N/harness/tools.go:85–146）。
6. **更新消息。** 助手消息先记录。出现工具使用时，按原工具顺序把结果组成用户角色消息，后面再追加受信任的额外消息。模型下一轮可以看到调用及其结果。Norma 的内部内容块与具体供应商传输字段需分开理解（N/harness/query.go:464–477、536–553，N/harness/streaming.go:218–245）。

**并发有两层。** 外层是多个 Intent 并行，内层是一条模型回复包含多个工具使用。N/harness/query.go:211–225 对每次 Query 建立信号量，未显式设置时上限为 10。N/harness/streaming.go:53–115 根据 IsConcurrencySafe 区分允许并行与独占的调用。结果按原到达顺序归集。这个数字不是整个应用或整个任务的并发上限。

**取消的实际保证。** N/harness/streaming.go:161–203 在工具上下文失效时可生成中断结果并返回。已向会话补齐中断消息，不能证明一个不响应取消的底层调用已经退出。需要分别观察查询终止、工具资源释放和业务提交。这里仅说明源码可见的保证，未实际复现资源泄漏。

### 5.3 何时结束一项工作

N/harness/query.go:417–461、477–532、550–642 依次处理取消、异常、迭代上限、无工具响应、停止钩子、通知、预算和收尾。正常没有工具使用时，Stop 仍可阻止结束或注入补充消息，待处理通知也可能引起下一轮。server/engine.go:861–889 对只有思考内容的空转有受限补充，拒绝响应不走该补充。达到轮数或时间限制时可进入有限收尾，收尾完成仍保留原终止原因。

captureRunSession 将过程事件转换为活动，处理工具异常、取消、终止文本和用量（agent/capture.go:109–224）。Terminal 的用量和单次请求用量不能重复相加。Engine 的 BeginLLMCall/EndLLMCall 包围一次 Execute，一次 Execute 可能包含多次模型请求。

## 6. 业务记录、证据和反馈

|业务路径|真实行为与局限|依据|
|---|---|---|
|Fact|校验摘要、来源、资产及关联 Intent，检查来源依据，必要时降级可信描述。创建 confirmed Fact 后单独尝试写 yields，随后增加计数。Link 的错误被忽略，因此计数不能证明关系完整|agent/tools.go:2261 起、2330–2402、2421 起，db/exploration.go:260–288、375–380|
|资产|按项写资产，成功后更新计数、锚点和任务来源，另有可配置的后续行为。任务来源写入有忽略错误的分支。未看到整个批次与所有后续动作共用一个事务|agent/tools_insert.go:186 起、420–459，agent/tools.go:434 起|
|Finding|先走业务去重与记录路径，已装配记录器时由其处理，另有仓储路径。成功后可触发通知和写计数|agent/tools.go:2053–2120，server/task_llm.go:880–894|
|Finding 与证据事务|记录器锁定任务证据，准备引用，检查任务、探索及 Intent 归属，在事务中创建图节点、锚点、关联、业务行并绑定证据。节点插入使用 confirmed，后续另有证明核验。不能把 ARTEX 的这一节点状态直接翻译成 PENTORA 候选审核通过|evidence/store.go:221–246，db/finding_traffic.go:405–489、553 起|
|活动|emitWrap 标上工作号和槽位，Engine 尝试追加活动，失败时有异常记录及入队路径。它与独立的业务写入有不同的失败边界|agent/worker.go:916–921，server/engine.go:918–984|
|反馈|Finding 可提前通知，种子首次写入有单独唤醒，普通完成路径再调用 NotifyDone。触发列表与容量有限的通知通道分离|server/engine.go:1653–1663、1681–1685、1890–1902，server/manager.go:2502–2533、2625–2630|

Planner 在 agent/planner.go:301–379、409–435 根据事件回读对应摘要、活动和事实编号，agent/planner_progress.go:220–249 再核实图上开放目标及工作变化。事件名 done 只代表执行反馈。普通错误和预算耗尽也可能进入这条通知路径，甚至非领取丢失的结算失败也可能继续通知。ARTEX 没有等待同批所有工作后才重新规划的统一屏障。

## 7. 异常、暂停和结束的责任顺序

server/engine.go:99–101、1693–1739 对符合条件的模型错误做有限、可取消重试，要求任务与单项上下文仍有效且没有暂停或收尾。重试在当前领取内重新调用 Execute，重建工具集和会话。reason、wrote、err 被后续返回值重新赋值，因此不能将最后一个 WriteCounts 当作全部尝试的累计账单。重试结束后停止续期、结束计量、读取取消原因、分离工作控制记录，最后按实际分支结算。

|触发|典型状态和控制责任|源码|
|---|---|---|
|单项暂停或人工接管|控制方请求取消，工作退出后按本次令牌结算 paused。普通单项恢复按 paused 至 open 条件更新并唤醒|server/engine.go:1730–1749，server/task_control.go:223–273|
|单项取消|先以 paused 建立停止屏障，再由控制入口执行软删除或清理并发事件。原因必填|server/engine.go:1750–1764，server/task_control.go:274–307|
|领取失效|放弃本次终态，不覆盖新领取。不能撤销之前已提交的事实|server/engine.go:1770–1773、1892–1898，db/exploration.go:1582–1625|
|重复、持续失败等保护触发|进入 paused 并产生人工接管说明，不同保护的通知行为不同|server/engine.go:1774–1814|
|任务级暂停|取消执行子上下文，活动项可退回 open。Resume 发信号，后续重新建立执行上下文|server/engine.go:284–293、498–513、543–560、1819–1824|
|进入收尾、任务终态、关闭或单项停止|分别可能写 exhausted、stopped、保留 running 待过期处理、写 stopped 并通知|server/engine.go:1829–1868|
|普通成功、执行错误、轮数或时间预算耗尽|默认 done，有 error 优先 blocked，触及轮数或时限通常 exhausted。写入计数不是默认 done 的必要条件|server/engine.go:1870–1902|

**对移植的限制。** 共享角色与独立调用、显式结果关联、有限轮次和程序复核值得保留。应分别设计工作完成和数据提交成功的判据。ARTEX 的任务级自动范围写入、工具权限模式、同一 Intent 的自动恢复以及按活动触发的即时重规划都不应作为 PENTORA 的默认行为。本文仅确认接口及静态分支，未验证各部署实际启用的工具列表、外部调用效果、异常情况下的最长清理时间或所有共享依赖的线程安全性。
