# ARTEX PlannerAgent 完整源码分析

2026-12-23 · 对照本地 ARTEX 工作树（HEAD b84e669）及实际替换依赖 Norma v0.4.13。下文路径相对 /home/wang/ARTEX，N/ 指 Go 模块缓存 github.com/BaaRai/Norma@v0.4.13（go.mod 的 replace）。行号按工作树计。本文是静态调用链分析，未运行 ARTEX。工具只分析接口、持久化与控制边界，不展开真实目标操作或策略。

## 1. 从一个容易误读的返回值开始

源码里的对象叫 **agent.Planner**。Engine 调用 Plan，收到的是「是否判定目标已满足、理由、错误」。返回 false、空理由、nil 完全可能对应一次有效规划。因为在 Plan 返回前，工具可能已经写了 Intent，Worker 甚至可能已经领取。判断本轮做了什么，要同时看图、规划进度和活动，单独看模型末句或返回值都会漏掉状态。

|层次|谁持有|更新发生在何时|源码入口|
|---|---|---|---|
|任务与运行循环|Server、Task、Engine|启动、通知、暂停、结算|server/goals.go:49–89，server/engine.go:1064–1145、1207–1432|
|角色对象|任务级 taskAgentBundle.pl|首次解析时构造，缓存失效可重建|server/task_llm.go:862–932|
|一次规划轮|Engine 发出 round，Planner.Plan 组织尝试|通常一次 planOnce，特定空轮可再一次|server/engine.go:1346–1367，agent/planner_progress.go:101–161|
|一次尝试|局部 ToolSet、planningProvider、Norma Session|每次 planOnce 重建，轮内可以有多个模型请求|agent/planner.go:657–695、751–867，agent/capture.go:34–45|
|跨轮业务记忆|探索图、planner_progress，另有内存 Todo|工具写图，程序复核，下一轮重读|db/planner_progress.go:34–144，agent/planner.go:150–164|

普通循环中的主链是 startTaskEngine → createGoals → Engine.Run → plannerLoop → snapshotFor → Planner.Plan → planOnce → captureRun → Session.Prompt → 工具写图 → checkPlanningProgress。Worker 从数据库独立领取，写回后通过 Task 通知，下一轮再次从图取数。超时另有直接调用 Plan 的入口。

## 2. 谁创建对象，谁拥有状态

server/server.go:294–300 注册权威解析器，先检查角色运行条件。server/engine.go:1012–1054、1260–1263 每轮取当前组合。server/task_llm.go:868–932 在 taskAgentMu 下按任务 ID 查缓存，未命中时建立四个带角色键的 taskLLMRuntime，共用 transcript.Store 的存储入口，分别构造 Worker、Planner、Main，Goals 持有的是调用所需路由。invalidateTaskAgents 清缓存，不等同于中止持有旧引用的调用。

|Planner 字段组|设计目的与实际装配|位置|
|---|---|---|
|prov、model、workDir、tx|构造时传任务路由、标识 task-router、工作目录与记录存储。真正请求走 prov，不应从 model 推断供应商|agent/planner.go:30–69，server/task_llm.go:895–905|
|window、windowFn、maxTurns、runTimeout、settlementGrace|动态窗口优先，回合上限结合预算。构造器未给 runTimeout 赋非零值。当前任务工厂显式给 Worker 设置时限，未见对 pl 的同等设置，不能断言每轮都有独立固定超时|agent/planner.go:67–75、109–116、746–750，agent/budget.go:527–555，agent/planner_progress.go:117–125|
|nonStreamingFn、maxTokensFn、noaEnabledFn、injectConstraints、lessonsBlock|前两项由路由动态提供，其他是可配置开关或补充材料。约束开关缺省注入。具备 setter 不代表当前工厂启用了全部功能|agent/planner.go:85–145、734–740、791–815|
|killWork、steerWork|引用 Engine 回调，把在途工作的控制权留在 Engine|server/task_llm.go:898–903，agent/planner.go:164–169、684–685，server/engine.go:745–759、900–913|
|findingRecorder、triage、proxyAddr、proxyCACert、webSearch|按装配情况向本次工具集和会话提供公共服务。SetFactTraffic 当前为空实现|agent/planner.go:30–65、119–127、669–683、752–776|
|compactor、todoMu、todos|图压缩组件独立于 Session。按探索 ID 复用 TodoStore，互斥锁保护映射访问。新角色对象不会自动还原旧内存待办|agent/planner.go:150–161、782，agent/compaction.go:79–127|

taskLLMRuntime.currentFor 读取当前任务，先看角色绑定，再看任务配置链中的有效配置，未配置链时看全局选择。已配置链耗尽有显式错误。具体 Complete 与 Stream 由这个路由转发（server/task_llm.go:233–277、369–647）。因此复用 Planner 不保证每次都用同一底层模型。

**并发边界。** 普通 plannerLoop 在同一 goroutine 中同步执行 runRound。Worker 循环和图压缩可以并行。todoMu、planningOutcome 的锁和 planningProvider 的原子标志各管自己的数据（agent/planner_progress.go:20–79）。没有看到覆盖整个 Plan 的互斥锁。超时协调器有额外入口，排空超时后会发出取消，不能据此证明旧调用已经退出。外部调用者不应假设 Planner 任意并发重入安全。

## 3. 从启动到获得一次规划机会

server/goals.go:49–89 先以 planner 身份写第 0 轮活动，再调用 createGoals。失败时走受保护的 failed 写入，取消或删除时提前返回。成功后调用 Run，目标通过任务和探索图传入后续环节。第 0 轮的活动标签不能证明 Planner.Plan 已执行。

server/engine.go:1064–1145 对已存在的运行发送通知。新运行分别启动规划、领取过期清理和多个 Worker 循环。有可运行或运行中 Intent 时可以直接交给 Worker，否则主动通知首轮。Main 也能通过任务接口改变图，无须共享 Planner 会话。

### 3.1 信号与事件

server/manager.go:96–102、1328、2502–2630 中 notify 是容量 1 的非阻塞信号通道，pendingTriggers 是 trigMu 保护的变化列表，drainTriggers 取走并清空。多个信号可以合并，列表仍可包含多项。纯 Notify 可以没有具体变化。两者都不是持久消息队列。

|来源|传递数据及消费方式|证据|
|---|---|---|
|done、finding|IntentID，后者带 Detail。前者补读工作摘要、活动与产出 Fact ID|server/engine.go:1682–1684、1890–1901，agent/planner.go:301–379|
|goal、goal_edited、goal_deleted|Goals 或 OldGoal/NewGoal 或删除文本。重新判断当前有效目标|server/goals_api.go:77、135、180，server/manager.go:2545–2604|
|hint|Hints 和 HintOrigin。渲染区分操作员与其他来源|server/server.go:5200–5245，server/manager.go:2564–2573，agent/planner.go:308–329|
|cancelled|保留删除前的 Summary、IntentID 和原因，节点可能已不可读|server/task_control.go:296–304，server/manager.go:2614–2623|
|planning_recovery|程序附加上轮失败原因，分别出现在立即重试及 stalled 到期分支|agent/planner_progress.go:153–161，server/engine.go:1355–1360|
|纯唤醒、周期检查、到期复查|Engine 内部来源 edge、heartbeat、recovery 与 TriggerEvent.Kind 分开。三者都可能带积累事件|server/engine.go:1207–1259、1411–1444，agent/planner.go:828–841|

Main 的 Chat 接收 Notify、NotifyGoal、NotifyHint，编排入口也注入回调（server/server.go:5245，server/orchestration.go:190–191）。Planner 读取变更后的业务数据，没有接收 Main 的整个聊天历史。renderTriggers 的 default 走完成反馈分支，扩展事件类型必须同步检查渲染。

### 3.2 Engine 的筛选顺序

1. plannerLoop 用独立 ticker 和按 NextCheck 装填的恢复计时器。进入轮次后用固定时间窗消化突发信号，收到新信号不重新起算。恢复延迟至少一秒。已被一次真实调用覆盖的旧 heartbeat 会跳过（server/engine.go:1152–1172、1207–1259、1411–1444）。
2. 解析不到 Planner、暂停、删除、终态或正在收尾时返回。确认没有开放 Goal 时清空事件，有活动 Intent 则继续等，确认无活动才尝试受保护地写 done。读取失败不能直接推导为空（server/engine.go:1260–1306）。
3. 先检查预算，再询问 PlanningAllowed。进度读取异常跳过本轮。quiet 模式仅对 edge 生效，开放目标指纹未变且还有就绪或在途工作时可丢弃这一批提示，心跳仍独立运行（server/engine.go:1177–1186、1310–1334）。
4. 登记在途操作、初始化时钟、取得执行上下文、发 round 活动、取走事件，叠加任务边界及预算后调用 Plan。BeginLLMCall 和 EndLLMCall 包围整个 Plan，不能当作请求次数。返回后处理恢复竞争、错误、完成、指纹刷新与预算唤醒（server/engine.go:1335–1408）。

## 4. 一轮里模型究竟看到了什么

Plan 的参数按来源分为 ctx 和 hooks（运行限制）、taskID 和两个 Store（数据归属）、goal 和 triggers（目标与增量）、emit（观察出口）。没有内嵌完整图，也没有 Worker 实例。planOnce 拒绝空探索仓储。目标文本优先使用参数，再回退 Root 的目标，仍为空时最多检查 100 个目标节点的非空 text。节点可证明存在目标，但不会把所有文本拼成根目标。外层 Plan 与尝试内部各有一次开始快照，分别服务于失败归因和本次前后比较（agent/planner.go:615–659，agent/planner_progress.go:101–139）。

|材料|读取方式与局限|依据|
|---|---|---|
|目标、提示、工作|开放目标优先取 100 个并另读总数，提示最多 50 个，开放工作窗口 30，从近期 300 个 Intent 中抽取运行与终结项，暂停项独立读取。最多 5000 条边用于整理来源和产出|agent/tools.go:604–732，agent/planner_focus.go:43–59，db/planner_focus.go:15–35|
|历史结果|按 Intent 读取最多 1000 条活动，遍历优先 result，缺省回退 text，再取详情或摘要，调用 truncOutput 限制到 800。另有产出事实、近期结果、只有事实的工作和摘要展开能力|agent/planner.go:364–377、409–452、490–529，agent/tools.go:789–852、3170–3177|
|跨窗口记录|按 confirmed Fact 中的检查点或阻塞复查信息分页，支持向前游标。候选仍须核对当前状态，未出现在近期窗口不能证明没有历史|db/planner_focus.go:37–58，agent/planner_focus.go:28–76|
|资产与关联任务|任务概况、相关任务、按配置读取的覆盖统计及主机数。图概览可能含敏感材料，不能直接照搬为外发字段清单。覆盖只反映记录关联|agent/tools.go:853–949，agent/planner.go:678–683|
|时间与约束|执行上下文提供时钟、收尾标志、预算。约束按开关注入，运行时另装 hooks|agent/planner.go:200–224、716–750、799–803|

多次查询没有覆盖整个生成过程的统一数据库快照，部分查询忽略错误或只返回提示。图概览适合判断下一步需要核对什么，不能替代提交前的一致性检查。

### 4.1 Prompt、Session 和压缩

plannerSystem 渲染角色模板，加入数据边界和工作环境说明，再叠加经验、约束与工具可见性。用户输入按变化提示、图概览、未归档情况、剩余预算、待办、目标和约束组织，最后追加程序维护的轮次约定。空事件按巡检语义生成开头，不代表图必然没变（agent/planner.go:177–224、523–529、591–594、707–748、828–848）。正文中的职责要求只约束模型输出，程序仍要验证。

planOnce 建立本轮 ToolSet，绑定任务、探索、资产、起始事实、权限钩子和回调，扩展资源用 defer cleanup 释放。planningProvider 包住真实路由，观察拒绝或过滤标志并检查硬预算。Norma 选项包含回合上限、持续时间、收尾策略、窗口、工具与记录器（agent/planner.go:669–696、751–815，agent/planner_progress.go:47–79）。捕获器转发工具请求、结果、文本、使用量及终止事件，区分父上下文取消与调用失败（agent/capture.go:109–224）。

**相同 SessionID 不代表沿用同一段模型对话。** exp 加探索编号和 planner 后缀用于记录归属。每次 captureRun 调用 newSession，退出 defer Close。此路径没有调用 resumeSession。Norma 的 Resume 是单独的显式操作（agent/session.go:27–35、57–62，agent/capture.go:34–45，N/agentcore/agentcore.go:364–414、493–590）。同一次 Prompt 内可以经过多次模型与工具往返，下一次尝试靠最新图、触发信息和 Todo 重建上下文。

|压缩对象|触发与结果|源码|
|---|---|---|
|本次 Session 请求窗口|动态窗口或默认窗口传给 Norma。请求前整理工作消息，遇上下文过长有一次反应式压缩重试。不会因此改写探索节点|agent/provider.go:290–295，N/harness/query.go:141–156、428–459|
|跨轮探索图|Plan 开始调用 OnPlannerRound，维护轮号和冷热标记。达到门槛后按探索互斥与冷却启动后台摘要，使用脱离父取消但有独立超时的上下文。摘要可滞后，不能当成本轮完成回执|agent/planner_progress.go:108–115，agent/compaction.go:79–138、168–218、283–315、341–363|


## 5. 决策如何变成图记录

### 5.1 工具边界和工作关系

agent/tools.go:3170–3204 的 PlannerTools 同时提供图查询、历史检索、工作登记、等待声明、目标核验和在途控制等能力。模型决定提出哪项请求，程序解析参数并执行检查。最终文本被 planOnce 丢弃，保留 terminal、错误和工具产生的本轮状态，最多收集四项相关错误用于诊断（agent/planner.go:849–867）。

1. addIntent 支持单项及批量。addOneIntent 拒绝空摘要，对已有状态、资源冲突和能力声明执行检查，部分检查可产生警示。父节点须为本任务或可见直接来源中的 Fact 或 Finding。默认优先级 5。绑定资产另作范围核对（agent/tools.go:1550–1602）。
2. payload 记录摘要及可选的时机、资产和依赖描述。AddIntent 规范化计划时间，AddNode 在单个事务内创建 open Intent 和资产锚点。随后工具单独把父节点以 derived_from 指向新 Intent，无显式父项时尝试挂到起始事实（agent/tools.go:1602–1645，db/exploration.go:260–288、326–334、375–380）。
3. **事务边界有缺口。** 父边 Link 返回错误被忽略，批量按项继续，结果可同时包含 ids 和 errors。没有整轮事务。上一步已成功的工具写入不会随下一次模型错误回滚（agent/tools.go:1632–1644、1673–1716）。
4. 工作之间可以经「Intent → yields → Fact → derived_from → 后续 Intent」追溯。来源、消耗描述、时间门槛是不同概念。ReadyFrontier 的主要条件是本探索、open 和到期，再按优先级降序与编号升序取数。这里没有沿图遍历所有前驱的通用依赖调度器（agent/tools.go:653–665，db/intent_schedule.go:43–62）。
5. 去重有多层含义。概览和提示帮助识别既有工作，关闭状态及冲突检查约束部分新增，边主键抑制同一条边重复，领取令牌约束同一行的执行。AddNode 仍直接插入，未见同业务语义 Intent 的通用唯一性保证。不能从领取互斥推断整个规划幂等（agent/tools.go:686–732、1550–1570，db/exploration.go:260–288、1538–1552）。

### 5.2 Worker 反馈为何必须回查

server/engine.go:1509–1582、1989–1998 的 Worker 独立读取最多 20 个就绪候选，逐一尝试 ClaimIntentToken。成功行进入 running，写 owner、令牌和心跳。执行上下文、续期与结束时的令牌校验分离，失去领取资格会取消旧调用（db/exploration.go:1538–1552、1582–1625，server/engine.go:1452–1507、1618–1684）。

|执行分支|可观察变化|依据|
|---|---|---|
|运行中产生业务变化|可先通过回调通知，工作仍可能运行|server/engine.go:1656–1684|
|人工接管、失败循环、整项任务暂停|存在单项 paused 分支，任务暂停引起的执行中断则可退回 open|server/engine.go:1765–1832|
|收尾、终态、关闭、单项停止|分别可能 exhausted、stopped、保留 running 待清理、stopped 并唤醒|server/engine.go:1833–1868|
|普通返回、错误、回合或时间耗尽|通常对应 done、blocked、exhausted。随后发送 NotifyDone。失去令牌会提前返回，其他结算错误可能仅记日志后仍通知|server/engine.go:1870–1901|

因此 done 在事件中表示一次执行告一段落，不能据此断言数据库已变为 done，更不能推断目标成立。活动提供解释，节点与边提供可复核的结构，令牌控制谁还能结算。

### 5.3 目标与任务何时结束

proveGoal 校验本任务 Goal 和证据节点，按类型核对来源与业务证明，随后尝试写 proves 边和 met 状态，并重读最多 1000 个 Goal，全部满足时设置本轮 GoalMet 与 Reason。这里两次写入也忽略了返回错误。goalMet 另行检查读取到的目标集合仍有无未满足项。该路径有查询上限，不能据此证明任意规模下的全量核验（agent/tools.go:1783–1828、1880–1982）。

Engine 收到 met 后尝试持久化 done，发出结束取消。另有无开放目标且工作清空的纯程序分支。两条路径的判据不同。普通轮错误优先看执行上下文是否仍有效（server/engine.go:1292–1306、1378–1395）。空队列本身不足以证明有开放目标的任务已经完成。

## 6. 连续规划的关键在于轮末复核

db/planner_progress.go:34–68 定义的 PlanningSnapshot 含 OpenGoals、Ready、Running、Done、Fingerprint。指纹摘要覆盖选定节点、任务描述与配置版本、约束、范围及部分关联变化等，过滤相当一部分 Planner 自产内容，避免只因自己写记录就不断解锁失败状态。它不覆盖所有边和所有资产字段。quiet 模式使用更窄的开放目标指纹。两者都不是乐观锁。

### 6.1 三次观察分别回答什么问题

- Plan 外层开始快照记录这次失败所针对的输入。出现新输入时不能把新状态也一并判为失败。
- planOnce 开始快照提供本次尝试前的 Done 计数。正常非收尾、未达成且未耗尽预算时，checkPlanningProgress 再查图。无开放目标直接返回，不替调用方宣布完成。有就绪、运行中或 Done 增加，保存 active。其余情况复核等待声明，仍不能解释则产生 PlanningNoProgressError（agent/planner.go:864–867，agent/planner_progress.go:220–249）。
- 尝试最终失败后重新读图。并发新增的就绪工作可解除可重试空轮，普通 Provider 或存储错误仍向上传递。有在途工作时可能不进入退避写入分支。确需写失败时改用最初指纹（agent/planner_progress.go:162–217）。

等待由 reportPlanningWait 首次验证并暂存于本次 ToolSet，轮末再次验证。要求非空理由、1 至 32 个不重复的有效引用。可接受暂停、带原因的阻塞、时间字段一致且尚未到期的工作，或有证据与复查条件的阻塞事实。下次检查默认十分钟，遇更早的有效计划时间则提前。程序能验证引用条件，不能仅靠这组检查证明自然语言理由完备（agent/planner_progress.go:81–95、230–240，db/planner_progress.go:195–245）。

|持久状态|触发与后续行为|依据|
|---|---|---|
|active|有可观察工作或完成进展，失败计数清零。无进度行也允许进入|db/planner_progress.go:134–144、171–186|
|waiting|有效前提未满足，按 NextCheck 或外部变化再看|agent/planner_progress.go:230–240|
|stalled|正常结束但无进展且未拒绝时最多立即再试一次。仍无进展时安排约 30 秒后检查。同指纹失败达到 3 次转人工|agent/planner_progress.go:137–161、184–205，db/planner_progress.go:88–104|
|retrying|普通可恢复错误按已有失败计数安排 30 秒、5 分钟、30 分钟，超出序列进入人工处理|db/planner_progress.go:115–125、154–168|
|needs_attention|不可重试的空轮或达到阈值，不设到期时间。输入指纹变化、已有就绪或运行项、显式重置仍能重新开放|agent/planner_progress.go:187–195、241–249，db/planner_progress.go:171–186|

同一 Plan 的第二次尝试新建 Session，附加恢复事件。普通调用失败不享受这个空轮重试。ctx 已取消时优先返回父取消，单轮上下文超时时可用仍有效的父上下文落失败进度。保存也出错则合并错误。终局轮次跳过普通恢复过程（agent/planner_progress.go:101–125、139–175、206–217）。数据库 upsert 和后续更新时间或状态分语句执行，未见把这些语句与所有图写入合并提交。

### 6.2 一个时序例子

设本地文档任务还有两个开放交付项。第一轮登记两项工作，轮末已看到 running，记 active。第一名 Worker 回报时另一名仍在运行，普通模式可能唤醒，quiet 模式若目标未变可跳过这次 edge。第二名返回阻塞结果后，下一轮读取两项实际状态和事实。若存在有效等待前提，记 waiting。等待期间用户调整目标，指纹改变，下一次通知可以提前打开检查。若调整发生在失败轮内，失败归于旧输入，新的目标不会被旧退避一并压住。这是按分支推演的可能时序，未声称每次通知都会产生一次调用。

## 7. 暂停、恢复和收尾的所有权

- Pause 标记暂停并取消当前执行上下文，BeginDelete 先标记删除再取消。Resume 移除暂停并通知，execContextFor 可重建活的子上下文。普通恢复没有把旧 Prompt 从中间接续（server/engine.go:284–308、498–513、543–560）。
- ResumePlanning 单独增加 planResets，有限时清除规划进度并唤醒。运行中的轮次若看到计数变化会再次清理，以免迟到失败覆盖人工恢复（server/engine.go:522–538、1363–1377）。
- settleTask 进入收尾后抑制普通轮次，等待在途操作，超出宽限请求取消。硬预算耗尽可跳过最后判断，否则 runFinalPlannerRound 直接调用 Plan。终态受保护写入 done 或 timeout，预算原因另存（server/engine_timeout.go:268–350、360–414）。这一分支与单次模型请求超时不同。
- Session 的 Close、扩展工具 cleanup、Engine 计时器停止、后台图压缩各有自己的释放责任。后台压缩使用独立上下文，不能用 Plan 返回时间推断所有后台活动都已结束。

**移植结论。** 值得保留的是每轮重读事实、程序核验进展、可解释等待和独立运行控制。ARTEX 的按项提交、全局可见数据、工具直接写图、清理与最终判断可能重叠等实现细节需分别评审。本文没有证明模型判断的语义正确性、任意并发下的无竞态性或不同部署配置下的实际调用次数。
