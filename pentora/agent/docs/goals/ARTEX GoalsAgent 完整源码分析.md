# ARTEX GoalsAgent 完整源码分析

2026-12-23 · 正式 Goals 设计前的独立源码复核

本文的 A 路径相对本机 /home/wang/ARTEX，HEAD 为 b84e669，按实际工作树标行。N 路径相对 /home/wang/go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13。A/go.mod:83 将 Norma 替换到这一版本。下文未特别标注的执行行为均来自源码。测试指仓库中已有的断言，本轮没有运行 Go 测试或调用模型。涉及并发窗口的推论单独标明。

## 1. 先明确交付物

ARTEX 的 Goals 是由 Server 在首次启动阶段调用的目标分解函数。它将任务原文中的**独立最终交付物**整理为一个或多个可追踪的开放目标，同时可提取明确的操作约束和范围声明。它不领取工作，不执行检查，不判断目标已经达成。函数的成功标准是能在探索库里读到至少一个此前不存在、正文非空的目标。这个标准比“所有目标、约束和边都正确提交”弱。

入口见 A/agent/goals.go:77–105、139–159、235–305，启动者见 A/server/goals.go:49–89、466–518。建议阅读时先看启动函数和最后的读回函数，再看工具。这样能区分 Server 以什么判成功、模型被要求做什么、数据库真正保证了什么。

## 2. 从任务创建到首次启动

| 阶段 | 源码位置 | 实际行为 |
|---|---|---|
| HTTP 输入 | A/server/server.go:2163–2221、2251–2255，A/server/goal_gate.go:18–46 | 任务创建入口校验模型配置和目标，描述空白时使用默认值。一般目标检查长度和目标标识，Go 的 len 对字符串计字节，另有无目标分析标记。该检查只说明这一入口的受理条件，不能替代授权 |
| 建立归属 | A/server/manager.go:1309–1329、1435–1449，A/db/tasks.go:247–281、311–336 | 创建探索、起始 fact 和任务。起始事实保存最初的描述与目标。taskFromPG 将任务字段及绑定该探索的 Store 放到内存 Task。此时已经存在任务原文和起点，尚未由分解器生成目标 |
| 共同启动路径 | A/server/server.go:2255，A/server/orchestration.go:424，A/server/goals.go:34–47 | 两条创建路径汇入 launchTask。前置初始化、异步背景工作和可选初始 Intent 由 Server 单独安排。它们的产物没有作为 Goals 的显式模型输入 |
| 准入 | A/server/goals.go:126–145、171–206、209–278、291–319、401–418，A/server/engine_timeout.go:60–76 | 首次启动用 bootstrap。容量与配置可能使任务等待。实际获准后登记在途操作，必要时解除等待屏障，再以 goroutine 调用 startTaskEngine，退出时减少在途计数。普通 resume 路径直接 Run 和 Resume |
| 第 0 轮 | A/server/goals.go:49–89 | 从 Engine 取任务执行上下文，检查取消和删除，写 planner 的 round 活动，调用 createGoals。返回后又检查取消和删除。正常失败写错误活动并尝试带保护的 failed 转换。成功逐条显示文本和可选分类，再检查一次后启动 Engine |

任务创建成功、启动获准、第 0 轮结束、Planner 真正开始是四个不同时间点。创建接口返回不能证明模型已可用；即使分解成功，Engine.Run 还有自己的启动检查。A/server/engine.go:1064–1108。

## 3. 对象、入口和所有权

| 对象或函数 | 关键数据及来源 | 作用域和责任 |
|---|---|---|
| Server.createGoals | Task.ID、Goal、Description、Store，Manager.Assets、数据目录、活动回调 | 将字符串任务号转成数值，取得本任务的模型入口，登记和结束活动调用计数。返回内部 goalSpec 切片或错误。A/server/goals.go:16–19、466–518 |
| taskAgentBundle.runtime | 持有 Server、taskID 和角色键 goals 的 taskLLMRuntime | agentsForTask 在互斥锁下按任务缓存。另有 planner、worker、mainagent 路由实例及具体角色对象。没有长期驻留的 GoalsAgent 结构体。A/server/task_llm.go:862–879、895–931 |
| DecomposeGoals | 上下文、Provider、目录、任务文本、两个 Store、任务号、emit | 简便入口，委托给带配置版本，默认 nonStreaming 为假、maxTokens 为 0。任务正式入口直接使用 DecomposeGoalsWithProvider。A/agent/goals.go:139–159 |
| ToolSet | as、ts、taskID、worker 固定为 goals | 每次分解新建。绑定本任务和本探索，工具共享这些依赖。本路径没有赋值 notifyGoal、notify 或 resumeTask。A/agent/goals.go:173–204，A/agent/tools.go:2605–2628 |
| Norma Session | Provider、静态系统段、有限工具集、模型选项及本次消息 | 每次分解新建一个，第一次提示和可能的一次纠正共用，defer Close。不会关闭借来的任务路由。A/agent/goals.go:209–235、250–261，N/agentcore/agentcore.go:374–379 |
| GoalSpec、goalSpec | Text、可选 VulnClass | 前者由持久化节点投影，后者由 Server 再次去空白后生成。都没有节点编号、边、审批、执行状态或完成证据。A/agent/goals.go:77–80、286–305，A/server/goals.go:508–517 |

**模型解析。** A/server/task_llm.go:233–277 的 currentFor 每次根据任务读取配置。角色绑定优先，再看任务配置链当前项和可用的固定选择，最后才是无任务链时的全局配置。明确配置链耗尽、配置无效和无全局 Provider 是不同错误。activeCfg、nonStreaming、maxTokens 在 288–325 读取调用选项。Complete 与 Stream 的分派和底层重试见 369–471、471–647。因此源码注释中“共享 Provider”应理解为经过共同的模型基础设施，不能据此认定四个角色持有同一指针或必然选择同一模型。

**并发边界。** A/server/engine.go:591–605 的计数器包围一次 createGoals 内的分解调用，既不计每次模型请求，也不互斥同一探索上的写入。A/server/task_llm.go:868–874 的互斥锁只管缓存。每次调用的 beforeIDs、ToolSet 和 Session 独立，数据库却可以相同。仅从这些函数无法证明多个分解请求或人工编辑完全串行。

## 4. 模型真正看到的内容

| 数据 | 获取和使用 | 依据 |
|---|---|---|
| 原始目标和描述 | 读取内存任务字段。目标去首尾空白并拒绝空值。用户消息先写目标，非空描述作为背景追加一次 | A/server/goals.go:466–484，A/agent/goals.go:156–159、184–189、205–208 |
| 现有目标 | 调用前读取最多一万条 goal 编号作基线，结束后比较。既有正文不作为用户消息历史注入 | A/agent/goals.go:174–177、274–305，A/db/exploration.go:919–929 |
| 起始事实 | 写目标时查找同探索最早的 origin fact，供建立 spawns 边。未取整份起始事实作为额外提示 | A/agent/tools.go:2538–2558，A/db/exploration.go:349–356 |
| 资产图 | 资产 Store 与正任务号共同决定是否提供范围登记能力。此路径未加载资产清单、公司清单、覆盖数据或相关任务的资产上下文 | A/agent/goals.go:183–208，A/agent/tools_insert.go:552–607 |
| 探索图与约束 | 写入目标及约束，未将整张图、既有约束列表、Finding、活动历史拼入首次提示。Planner 另有 Root、PlanningSnapshot 和可选约束注入 | A/agent/goals.go:189–208，A/agent/planner.go:634–659、723–740 |

### 4.1 模板的来源及约束强度

A/agent/promptcatalog.go:161 登记内置正文。A/server/server.go:313–324 注入按角色查当前提示版本的回调。A/agent/prompt.go:73–101 先尝试非空覆盖模板，用缺字段报错的模板引擎渲染，失败回到内置模板，仍失败返回默认正文。A/agent/prompt.go:47 声明 GoalsVars 的 EngagementDescription、DataDir、Now，A/agent/goals.go:189 只传 DataDir 和 Now，描述变量保持空值。内置正文当前没有动态变量。任务描述放在用户消息中，避免重复或进入受信任指令段。

A/agent/goals.go:19–49 的内置语义依次要求提取明确约束、识别用户真正要求的可核验交付物、按相互独立性确定数量、可选标注分类、结构化提交。过程、执行手段、检查步骤不应单列成结果。A/agent/goals.go:51–73、201–204 在范围工具可用时追加代码维护的边界说明，强调依据原文和保持具体范围。正文可被配置替换，工具是否存在由程序决定。独立性、语义忠实度和分类正确性均未由这些提示本身证明。

### 4.2 Session、模型请求和活动

1. A/agent/goals.go:160–174 设置格式为 `exp%d-goals` 的上下文关联标识，其中数字取自探索号。N/agentcore/agentcore.go:339–367、533–537 表明内部实例另有 SessionID，只有具备 writer 才会在 Prompt 中用它覆盖上下文标识。Goals 未提供 transcript store，稳定关联标识不能恢复历史。
2. A/agent/session.go:27–35 明确空工具集，防止 Norma 默认工具意外进入。A/agent/goals.go:219–233 使用一个静态系统段、动态边界 1、明确列出的工具、ModeBypass、禁用后台任务、MaxTurns 为 8，并传递流式开关和回复上限。这里没有自动注入长期记忆、业务专用压缩器或独立运行时限的配置。
3. A/agent/capture.go:45–78、109–135 调用 Session.Prompt 并消费事件。N/agentcore/agentcore.go:493–552、573–590 将用户消息追加到当前历史，构建 Query 输入，在终结事件更新 messages 与 usage。N/harness/query.go:198–201、591–608、848、911 分别接到流式或完整回复。8 是每次 Query 的轮次判断，不能当作整个分解过程的 HTTP 次数上限。
4. 工具返回值随本次对话用于后续模型请求。A/agent/capture.go:109–175、175–223 区分工具调用、结果、用量、终结原因、终结错误和上下文取消。A/agent/goals.go:213–218 将活动 worker 改为 planner。节点来源仍是 goals。usage 事件和终结汇总都有用量，统计时不能直接叠加两种记录。活动持久化有独立失败处理，见 A/server/engine.go:918–946。
5. 角色函数只取终结文本和运行错误，忽略单独返回的终结原因。文本仅用于最终诊断。每次执行完后先处理父上下文和错误，再读回数据库。A/agent/goals.go:235–271。模型内部思考无法通过源码确认，能核实的只有输入、调用、工具副作用和返回契约。

## 5. 三种写操作与数据库边界

### 5.1 目标、分类与边

A/agent/tools.go:2525–2559、2567–2604、2630–2641 定义单项和批量入口。非空 goals 数组优先，否则读取顶层 text 与 vulnclass。处理器使用已绑定的探索 Store，参数中的任务号不切换归属。逐项修剪文本，空文本失败。分类只做修剪，非空才写入 payload，没有固定类别枚举、置信评分或独立分类模型。每项写成 kind 为 goal、state 为 open、优先级 0、来源 goals 的节点，未附资产锚点。

A/db/exploration.go:260–288 的 AddNode 自行开启并提交事务。之后 A/agent/tools.go:2555–2557 才查起点并调用 Link。A/db/exploration.go:349–356、375–380 将同探索起始事实指向目标，关系为 spawns，重复边忽略。起点查询和连边错误未向上返回。因此目标存在与连边存在是两个独立检查项。

批量结果的 ids 按输入位置排列，失败位置保留零值，errors 以索引记录错误，继续处理其他项。单项成功为文本回执。正常初始化没有安装通知回调。A/server/goals_api.go:40–84 的人工新增另行写 human、通知并尝试唤起任务。不能把该行为归给初始化函数。

### 5.2 操作约束与范围声明

- A/agent/tools.go:2644–2667、2678–2726 支持单条或数组。文本去空白，类型转小写，缺省为 deny，其他只接受 allow 或 deny。A/db/constraints.go:47–58 逐条写 task_constraints，绑定探索号和来源。未见批次整体回滚、语义矛盾消解或完整性复核。提示要求先提取，处理器没有强制执行顺序。
- A/agent/tools_insert.go:552–607 处理单条或 entries，整批共享顶层 reason。每条通过 AddAgentScope 写入并独立返回结果。A/db/task_scope.go:217–232、233–291、292–305 将来源标为 agent，传入人工批准标志为假，判断范围扩展失败时保守标为扩展。工具支持的类型比默认提示列出的更宽。描述中要求提供理由，所查入口没有把空理由作为必然拒绝条件。
- A/agent/tools.go:506–528 的写工具使用程序给定的处理函数。Norma 工具权限决定和业务上的人工授权是不同概念。此路径不能证明新增声明已经获得操作许可。A/db/task_scope.go:78–134 对普通来源的重复范围执行冲突忽略，只有操作员批准分支能提升已有行的批准状态。因此 added 数组也不能当作新增授权行数。范围登记不创建目标锚点。

## 6. 成功、重试与失败分支

| 条件 | 实际结果 | 源码 |
|---|---|---|
| Provider 接口为空、探索 Store 为空或空目标 | 入口提前返回不同错误，不构建 Session | A/agent/goals.go:149–159 |
| 首次执行无运行错误 | 按旧编号集合排除历史节点，从新节点 payload 取非空 text 和可选分类。至少一条即成功 | A/agent/goals.go:235–248、274–305 |
| 正常结束但没有有效新增目标 | 同一个 Session 再发一次更严格的结构化提交要求，沿用原基线和先前工具结果。再次没有目标则返回契约错误，有非空终结文字时补充诊断 | A/agent/goals.go:101–105、250–271 |
| 上下文已取消、运行失败、读取失败 | 先返回取消或相应错误，不走普通纠正。已有写入未统一撤销 | A/agent/goals.go:173–177、235–245、254–264 |
| 错误链命中无 Provider 哨兵 | Server 单独用任务原文创建 system 来源的开放目标，尝试连边。显式模型链耗尽或模型返回无效内容不应概括成这个分支 | A/server/task_llm.go:253–274，A/server/goals.go:486–506 |
| 其他失败 | 启动函数检查取消和删除后记录错误，尝试受保护的任务失败转换，不调用本路径末尾的 Run | A/server/goals.go:59–77 |

**读回契约的局限。** A/db/exploration.go:919–929 按 ID 倒序截取一万行。最终切片顺序不保证等于模型提交顺序。A/agent/goals.go:286–305 没有比对工具回执 ID、来源、状态、边或约束，也忽略 JSON 解码错误本身。实现依据是新增行差集。静态推论是并发人工新增可能误入结果，部分成功可能阻止纠正，已写约束可能在纠正时重复。以上属于可由源码定位的风险，本轮未做数据库并发复现。

## 7. 取消、恢复与 Planner 接手

- **取消传播。** A/server/engine.go:284–308、498–513、543–560 按任务缓存可取消上下文，暂停和删除取消执行，暂停期间获取会得到已取消上下文。A/server/goals.go:49–89 在入口、分解返回和启动前检查。写工具回调未将传入上下文贯穿到这些数据库写操作，已提交的记录不会随取消消失。
- **时钟。** A/server/engine_timeout.go:151–175、191–219 和 A/server/engine.go:1133、1339、1620 显示首次实际规划或执行才调用 stampFirstRun。第 0 轮只检查 BeginLLMCall 不能认定已开始同一任务倒计时。底层具体 Provider 的有效超时取决于配置，本文不推定固定时长。
- **恢复。** A/server/task_control.go:76–91 先看排队模式，首次运行时间为零且成功查询到无目标时重新走 bootstrap，否则多走 resume。A/server/goals.go:291–319 显示前者重新创建分解调用，后者直接启动运行循环。A/server/server.go:459–481 重载时还会对未排队、非终态任务直接 Run。没有通用的分解会话断点恢复保证。
- **Planner 接手。** A/server/engine.go:1098–1107、1126–1145 已启动时仅通知，初次启动建立 Planner 等循环。没有可运行或运行中 Intent 时才主动触发首次通知。A/server/engine.go:1292–1306、1332–1365、1382–1403 另有开放目标判断、调度和收口。传给 Planner 的是任务原目标、探索和资产 Store 等，未直接传第 0 轮 GoalSpec 切片。
- **上下文与验收。** A/agent/planner.go:615–659 优先使用传入目标，其次探索根目标，再检查最多 100 个目标节点是否有正文，缺少有效条件才拒绝。此后读取规划快照，并按配置注入约束，见 723–740。生成开放目标、后续证据判断及任务最终结算是三个阶段。

## 8. 证据强度与迁移结论

A/agent/goals_contract_test.go:78–120 针对纯文本失败，121–151 检查纠正成功共三次模型调用，152–182 检查一次批量提交两个目标且模型调用两次，183–212 检查空输入和空参数，213–286 检查 Planner 空上下文，287–299 检查无 Provider 哨兵。A/server/goals_test.go:28–136、143–214 覆盖契约失败阻止启动和无 Provider 的原文回退。它们能说明预期契约，不能证明并发归属、断电恢复或所有批次完整性。

对 PENTORA 最有价值的部分是**支持多项独立交付物、结构化契约、来源可辨认、以持久化记录确认结果、成功后再交给 Planner**。需重新设计的部分是模型写权限、目标与边原子性、请求归属、无模型时的处理及暂停语义。对应取舍见 [PENTORA GoalsAgent 架构设计](PENTORA%20GoalsAgent%20架构设计.md)。
