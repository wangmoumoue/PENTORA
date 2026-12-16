# ARTEX 任务管理源码阅读指南

按 ARTEX `b84e669` 整理。本文从任务管理页面出发，追到数据库和后台引擎。链接按本机两个项目的相对目录生成，文件名后的数字是源码行号。版本变化后可以按函数名定位。对照 Pentora 时可同时打开[数据库表说明](../../../docs/数据库表.md)。

## 只看 server/server.go 时，先跳到这几段

全文件共 5,524 行。下面的行号对应 ARTEX `b84e669`。在 VS Code 打开 [server.go](../../../../../ARTEX/server/server.go) 后按 `Ctrl+G` 输入行号即可跳转。表中链接定位到每段的第一行。

**只跟一次新建任务**，按 958 → 2125 → 2157 → 2214 → 2255 的顺序读。**只看任务列表和状态**，连续读 1459–1537，然后跳到 2491 比较详情接口。

| 路由注册行 | 函数所在行 | 页面操作与处理函数 |
|---|---|---|
| [957](../../../../../ARTEX/server/server.go#L957)、[958](../../../../../ARTEX/server/server.go#L958) | [1459–1486](../../../../../ARTEX/server/server.go#L1459)、[2157–2257](../../../../../ARTEX/server/server.go#L2157) | 列表和创建共用路径，分别进入 `listTasks` 和 `createTask`。 |
| [969](../../../../../ARTEX/server/server.go#L969) | [2491–2518](../../../../../ARTEX/server/server.go#L2491) | 详情进入 `getTask`，额外读取规划进度。 |
| [1024](../../../../../ARTEX/server/server.go#L1024) | [1565–1588](../../../../../ARTEX/server/server.go#L1565) | 单任务暂停、恢复及恢复规划进入 `control`。 |
| [1033](../../../../../ARTEX/server/server.go#L1033) | [1539–1559](../../../../../ARTEX/server/server.go#L1539) | 切换当前任务进入 `setActive`。排队中的任务仅切换查看对象。 |
| [1026](../../../../../ARTEX/server/server.go#L1026) | [5463–5524](../../../../../ARTEX/server/server.go#L5463) | 延长时限进入 `extendTaskHandler`。 |
| [1027](../../../../../ARTEX/server/server.go#L1027) | [2273–2326](../../../../../ARTEX/server/server.go#L2273) | 更换模型配置进入 `updateTaskLLMProfiles`。 |

### 新建任务的关键分支

| 行号 | 重点看什么 |
|---|---|
| [2125–2155](../../../../../ARTEX/server/server.go#L2125) | 请求结构 `createTaskReq` 和 `taskCredentialReq`。先看哪些字段允许省略，再对照前端实际提交值。 |
| [2157–2179](../../../../../ARTEX/server/server.go#L2157) | 解析请求，补齐空描述，把单个模型配置转换为列表，校验模型和目标，把负数超时归零。模型校验函数在第 2259–2271 行。 |
| [2180–2198](../../../../../ARTEX/server/server.go#L2180) | 限制来源任务数量，转换编号、去重，并检查来源任务是否存在。 |
| [2199–2213](../../../../../ARTEX/server/server.go#L2199) | 规范化公司编号，处理任务规则并检查运行环境是否就绪。 |
| [2214–2234](../../../../../ARTEX/server/server.go#L2214) | 调用 Manager 创建任务，处理无效分类、公司及其他写入错误。沿 [manager.go 第 1435 行](../../../../../ARTEX/server/manager.go#L1435) 进入 [db/tasks.go 第 247 行](../../../../../ARTEX/db/tasks.go#L247) 看事务。 |
| [2235–2251](../../../../../ARTEX/server/server.go#L2235) | 任务主事务已经提交，随后逐条保存凭据。此处失败时可能已有任务记录。 |
| [2252–2257](../../../../../ARTEX/server/server.go#L2252) | 第 2255 行调用 [goals.go 的 launchTask](../../../../../ARTEX/server/goals.go#L34)，第 2256 行返回创建结果。收到 201 时任务仍有可能在排队。 |

### 列表、控制和后台恢复的关键分支

| 行号 | 重点看什么 |
|---|---|
| [1459–1486](../../../../../ARTEX/server/server.go#L1459) | `listTasks` 取当前任务、内存列表和批量指标，按公司筛选。第 1480 行开始组装返回对象，对照 [dto.go 第 150 行](../../../../../ARTEX/server/dto.go#L150) 看具体字段映射。 |
| [1494–1512](../../../../../ARTEX/server/server.go#L1494) | `applyTaskMetrics` 填入词元、目标、执行中工作数和发现项统计。最近活动时间会取数据库和引擎中较新的值。 |
| [1514–1537](../../../../../ARTEX/server/server.go#L1514) | `resolvedTaskStatus` 按顺序判断终态、排队、暂停、运行和已创建。遇到页面状态与数据库不一致，先看这一段。 |
| [1565–1588](../../../../../ARTEX/server/server.go#L1565) | `control` 校验操作，第 1582 行转交 [task_control.go](../../../../../ARTEX/server/task_control.go#L102)。紧跟着的第 1595 行是单个 Intent 的控制入口。 |
| [2273–2326](../../../../../ARTEX/server/server.go#L2273) | 更新模型配置，第 2301 行调用 `ReplaceTaskLLMProfiles`。初次创建时的模型校验入口在第 2259 行。 |
| [2491–2518](../../../../../ARTEX/server/server.go#L2491) | `getTask` 通过任务编号找对象，再通过探索编号取统计。详情额外查询归档限制和规划进度。 |
| [5463–5524](../../../../../ARTEX/server/server.go#L5463) | 延期前检查增加的秒数和任务状态。第 5496 行保存新时限，第 5502 行通知运行中的引擎。 |
| [438–482](../../../../../ARTEX/server/server.go#L438) | `restoreTaskRuntimes` 在服务启动时装载旧任务，重置遗留工作、补写活动、恢复暂停和计时，再为未排队且未结束的任务调用引擎。 |

### 这些操作在 server.go 只注册路由

| 注册行 | 实际处理位置 |
|---|---|
| [974](../../../../../ARTEX/server/server.go#L974) | 编辑名称、置顶等属性 → [task_metadata.go 的 updateTaskMetadata](../../../../../ARTEX/server/task_metadata.go#L21) |
| [985](../../../../../ARTEX/server/server.go#L985) | 批量暂停和恢复 → [task_control.go 的 controlTasksBatch](../../../../../ARTEX/server/task_control.go#L313) |
| [991–992](../../../../../ARTEX/server/server.go#L991) | 单项和批量归档 → [task_archives.go](../../../../../ARTEX/server/task_archives.go) |
| [1025](../../../../../ARTEX/server/server.go#L1025) | 调整任务方向 → [retarget.go 的 retargetTaskHandler](../../../../../ARTEX/server/retarget.go#L78) |
| [1139](../../../../../ARTEX/server/server.go#L1139) | 删除任务 → [server_mgmt.go 的 pgDeleteTask](../../../../../ARTEX/server/server_mgmt.go#L259) |

## 第一遍先读这六处

| 顺序 | 阅读入口 | 读完应能回答 |
|---|---|---|
| 1 | [`web/src/app/(main)/function/tasks/page.tsx:3220`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L3220) 的 `CreateTaskSheet` → [`web/src/lib/api.ts:388`](../../../../../ARTEX/web/src/lib/api.ts#L388) | 用户填了哪些信息，提交时怎样组成请求？ |
| 2 | [`server/server.go:2157`](../../../../../ARTEX/server/server.go#L2157) 的 `createTask` | 服务在哪一步校验输入、创建任务、提交后启动？ |
| 3 | [`server/manager.go:1435`](../../../../../ARTEX/server/manager.go#L1435) → [`db/tasks.go:247`](../../../../../ARTEX/db/tasks.go#L247) 的两层 `CreateTaskWithOptions` | 谁负责内存中的任务，谁负责把任务和探索图写入数据库？ |
| 4 | [`server/goals.go:34`](../../../../../ARTEX/server/goals.go#L34) 的 `launchTask` → [`server/goals.go:139`](../../../../../ARTEX/server/goals.go#L139) 的 `admitTaskWhen` | 为什么创建成功后可能仍在排队？ |
| 5 | [`server/task_control.go:102`](../../../../../ARTEX/server/task_control.go#L102) 的 `applyTaskControlWithCause` | 暂停和恢复如何同时影响引擎、队列和数据库？ |
| 6 | [`server/server.go:1514`](../../../../../ARTEX/server/server.go#L1514) 的 `resolvedTaskStatus` | 为什么列表状态可能与数据库的 `status` 不同？ |

第一遍可以先跳过模型请求、工具实现和前端样式。用同一个任务编号追踪一次“创建 → 排队 → 启动 → 暂停 → 恢复”，同时记下它的探索编号。任务编号用来定位管理对象，探索编号用来查节点、活动和规划进度。

## 1. 从页面操作找到后端入口

任务列表主组件在 [`web/src/app/(main)/function/tasks/page.tsx:303`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L303)。新建弹窗、并发配置、重命名和归档面板都在同一个大文件里。按下面的操作跳转比从第一行顺读更快。详情页在 [`web/src/app/(main)/function/tasks/detail/page.tsx:257`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/detail/page.tsx#L257)，首次加载任务与统计数据的逻辑在 [`web/src/app/(main)/function/tasks/detail/page.tsx:309`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/detail/page.tsx#L309)。

| 页面动作 | 前端调用位置 | 服务端入口 |
|---|---|---|
| 打开列表、按公司筛选 | [`web/src/lib/api.ts:382`](../../../../../ARTEX/web/src/lib/api.ts#L382) 的 `tasks` | [`server/server.go:1459`](../../../../../ARTEX/server/server.go#L1459) 的 `listTasks` |
| 查看详情 | [`web/src/lib/api.ts:387`](../../../../../ARTEX/web/src/lib/api.ts#L387) 的 `task` | [`server/server.go:2491`](../../../../../ARTEX/server/server.go#L2491) 的 `getTask` |
| 新建任务 | [`web/src/app/(main)/function/tasks/page.tsx:3314`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L3314) 的 `api.createTask` | [`server/server.go:2157`](../../../../../ARTEX/server/server.go#L2157) 的 `createTask` |
| 改名、置顶 | [`web/src/app/(main)/function/tasks/page.tsx:570`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L570)、[`web/src/app/(main)/function/tasks/page.tsx:586`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L586) | [`server/task_metadata.go:21`](../../../../../ARTEX/server/task_metadata.go#L21) 的 `updateTaskMetadata` |
| 暂停、恢复 | [`web/src/app/(main)/function/tasks/page.tsx:543`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L543)、[`web/src/app/(main)/function/tasks/detail/page.tsx:344`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/detail/page.tsx#L344) | [`server/server.go:1565`](../../../../../ARTEX/server/server.go#L1565) 的 `control` |
| 重新启动规划 | [`web/src/app/(main)/function/tasks/detail/page.tsx:358`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/detail/page.tsx#L358) | 同一个控制接口的 `resume_planning` 分支 |
| 批量暂停、恢复 | [`web/src/app/(main)/function/tasks/page.tsx:733`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L733) | [`server/task_control.go:313`](../../../../../ARTEX/server/task_control.go#L313) 的 `controlTasksBatch` |
| 调整分类 | [`web/src/app/(main)/function/tasks/page.tsx:783`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L783) | [`server/task_categories.go`](../../../../../ARTEX/server/task_categories.go) ，继续跟进 Manager 的 `SetTasksCategory` |
| 延长时间 | [`web/src/app/(main)/function/tasks/detail/page.tsx:372`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/detail/page.tsx#L372) | [`server/server.go:5463`](../../../../../ARTEX/server/server.go#L5463) 的 `extendTaskHandler` |
| 修改并发上限 | [`web/src/app/(main)/function/tasks/page.tsx:1111`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L1111) 的 `ConcurrencySettingsDialog` | [`server/manager.go`](../../../../../ARTEX/server/manager.go) 的 `SetConcurrency` 与 [`server/goals.go:321`](../../../../../ARTEX/server/goals.go#L321) 的 `reconcileConcurrency` |
| 归档、批量归档 | [`web/src/app/(main)/function/tasks/page.tsx:605`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L605)、[`web/src/app/(main)/function/tasks/page.tsx:703`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L703) | [`server/task_archives.go`](../../../../../ARTEX/server/task_archives.go) 的 `queueTaskArchive` 和 `queueTaskArchivesBatch` |
| 删除 | [`web/src/app/(main)/function/tasks/page.tsx:515`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L515) | [`server/server_mgmt.go:259`](../../../../../ARTEX/server/server_mgmt.go#L259) 的 `pgDeleteTask` |

查新增功能的路由时，从 [`server/server.go:957`](../../../../../ARTEX/server/server.go#L957) 开始看。创建和列表共用 `/api/tasks`，由请求方法区分。单任务控制走 `/api/tasks/{id}/control`，批量控制走 `/api/tasks/control/batch`。删除路由单独注册在 [`server/server.go:1139`](../../../../../ARTEX/server/server.go#L1139)。

## 2. 创建任务时，哪些数据一起提交

**先看请求。** 在 [`web/src/app/(main)/function/tasks/page.tsx:3314`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L3314) 对照 [`web/src/lib/api.ts:388`](../../../../../ARTEX/web/src/lib/api.ts#L388)，重点追踪描述、目标、分类、来源任务、公司、模型配置顺序和超时参数。到 [`server/server.go:2157`](../../../../../ARTEX/server/server.go#L2157) 看请求如何转换成创建选项。额外留意 `validateTaskProfileIDs` 对重复编号和不可用配置的检查。

**再看两层同名函数。** [`server/manager.go:1435`](../../../../../ARTEX/server/manager.go#L1435) 负责把持久化结果放进服务运行时。[`db/tasks.go:247`](../../../../../ARTEX/db/tasks.go#L247) 负责数据库事务。要理解字段如何落表，重点读后者。

| 写入阶段 | 对应记录 | 设计原因 |
|---|---|---|
| 建立探索 | `explorations` | 先拿到探索编号，后面的初始节点和任务都要引用它。 |
| 保存起点 | `exploration_nodes` | 用类型为 `fact`、状态为 `origin` 的节点保留任务最初的背景。它和稍后拆解出的目标节点用途不同。 |
| 写入任务 | `tasks` | 保存页面管理所需的属性和探索编号，获得任务编号。 |
| 保存创建选项 | [`db/tasks.go:522`](../../../../../ARTEX/db/tasks.go#L522) 的 `insertTaskRelations`、[`db/tasks.go:359`](../../../../../ARTEX/db/tasks.go#L359) 的 `insertTaskCompanies`、[`db/tasks.go:541`](../../../../../ARTEX/db/tasks.go#L541) 的 `insertTaskLLMProfiles` | 来源任务、公司范围和模型顺序可以有多条，随任务一起提交。还要看同一事务中的规则写入。 |

**最后看事务结束之后。** [`server/server.go:2235`](../../../../../ARTEX/server/server.go#L2235) 在任务主事务提交后继续写入用户提供的凭据，再调用 `launchTask`。如果后续校验失败，接口可能返回错误，但任务已经存在。分析“提交失败后列表里仍有任务”时，先确认失败发生在哪一步。

从另一个入口创建任务时，可对照 [`server/orchestration.go:290`](../../../../../ARTEX/server/orchestration.go#L290) 的 `toolSpawnTask`。它与页面入口共用 Manager 和启动流程，调用来源及部分选项有差异。

## 跟着参数读调度流程，Task 和 ctx 分别去了哪里

**先在 [`engine.go:1127`](../../../../../ARTEX/server/engine.go#L1127) 停一下。** 这里调用 `plannerLoop(loopCtx, t)`，两个参数来自不同地方。外层 `Run` 已经拿到任务指针 `t`，匿名函数直接引用它。另一个参数 `loopCtx` 由 [`engine.go:360`](../../../../../ARTEX/server/engine.go#L360) 的 `runTaskRoutine` 在新协程里通过 `fn(rt.ctx)` 传入。Worker 也引用同一个任务对象，另带各自的名字。

### 1. 从创建请求追到获得运行名额

| 调用位置 | 接收参数后做什么 |
|---|---|
| [`server.go:2214`](../../../../../ARTEX/server/server.go#L2214) → [`server.go:2255`](../../../../../ARTEX/server/server.go#L2255) | Manager 返回 `t *Task`。创建入口把它与初始文本、是否生成首个 Intent 的开关一起交给 `launchTask`。 |
| [`goals.go:34`](../../../../../ARTEX/server/goals.go#L34) → [`goals.go:44`](../../../../../ARTEX/server/goals.go#L44) | `launchTask` 做初始化，再把同一个 `t` 和首次启动模式 `bootstrap` 交给 `admitTask`。此时没有传 HTTP 请求上下文。 |
| [`goals.go:139`](../../../../../ARTEX/server/goals.go#L139) → [`goals.go:161`](../../../../../ARTEX/server/goals.go#L161) | `admitTaskWhen` 加锁后用 `t.ID` 重新取任务，检查当前对象是否仍是传进来的指针、是否正在删除，再读取生命周期快照。这样等待锁期间失效的旧对象不会继续被调度。 |
| [`goals.go:221`](../../../../../ARTEX/server/goals.go#L221) → [`goals.go:239`](../../../../../ARTEX/server/goals.go#L239) | 启用并发限制时，模型未就绪、有已就绪的排队任务在前、名额已满，任一条件都可使本次请求排队。这里把任务编号、原状态、新状态、排队决定和模式传给 [`manager.go:1710`](../../../../../ARTEX/server/manager.go#L1710) 的 `ApplyTaskAdmission`。 |
| [`goals.go:277`](../../../../../ARTEX/server/goals.go#L277) 或 [`goals.go:417`](../../../../../ARTEX/server/goals.go#L417) → [`goals.go:291`](../../../../../ARTEX/server/goals.go#L291) | 前者是直接获准运行，后者是队列补位。两条路径都进入 `startAdmittedTask(t, mode)`。首次启动会异步调用 `startTaskEngine(t)`，恢复已有工作则走 [`goals.go:311`](../../../../../ARTEX/server/goals.go#L311)。 |

### 2. ctx 从哪里来，为什么创建接口返回后任务还能继续

- **请求阶段**　[`server.go:2210`](../../../../../ARTEX/server/server.go#L2210) 使用 `r.Context()` 检查当前请求所需的运行环境。请求结束时这个上下文会取消。
- **服务阶段**　[`main.go:275`](../../../../../ARTEX/cmd/artex/main.go#L275) 到 [`main.go:277`](../../../../../ARTEX/cmd/artex/main.go#L277) 建立服务的关闭上下文，[`main.go:321`](../../../../../ARTEX/cmd/artex/main.go#L321) 传给 `server.New`，[`server.go:261`](../../../../../ARTEX/server/server.go#L261) 保存为 `s.ctx`。后台任务使用这条生命周期，所以浏览器收到创建结果后，后台仍可继续。
- **首次拆解目标**　[`goals.go:49`](../../../../../ARTEX/server/goals.go#L49) 中的 `startTaskEngine` 只接收 `t`。它从接收者 `s` 取出 `s.ctx`，通过 `execContextFor(s.ctx, t.ID)` 取得可暂停的执行上下文，传给 [`goals.go:466`](../../../../../ARTEX/server/goals.go#L466) 的 `createGoals`。拆解结束后 [`goals.go:88`](../../../../../ARTEX/server/goals.go#L88) 调用 `Run(s.ctx, t)`，这里重新传入服务上下文。
- **后台循环**　[`engine.go:1092`](../../../../../ARTEX/server/engine.go#L1092) 到 [`engine.go:1103`](../../../../../ARTEX/server/engine.go#L1103) 按任务编号防止重复启动，注册两个固定循环和若干 Worker。[`engine.go:344`](../../../../../ARTEX/server/engine.go#L344) 创建或复用任务运行对象，[`engine.go:1127`](../../../../../ARTEX/server/engine.go#L1127) 到 [`engine.go:1131`](../../../../../ARTEX/server/engine.go#L1131) 分别启动规划、认领清理和工作循环。

**容易读错的一点**　[`engine.go:543`](../../../../../ARTEX/server/engine.go#L543) 的 `execContextFor` 按任务编号缓存执行上下文。首次拆解目标时可能已经从 `s.ctx` 创建了它。后续传入 `loopCtx`，如果缓存仍有效就直接复用。阅读时要看缓存分支，不能假定每次调用都从本次参数新建子上下文。

### 3. 到了 Planner 和 Worker，Task 被拆成了哪些参数

| 路径 | 引擎内部 | 最终接收位置 |
|---|---|---|
| Planner | [`engine.go:1207`](../../../../../ARTEX/server/engine.go#L1207) 读取任务心跳间隔，[`engine.go:1342`](../../../../../ARTEX/server/engine.go#L1342) 取得执行上下文并附加任务时钟，[`engine.go:1355`](../../../../../ARTEX/server/engine.go#L1355) 取出累计触发事件，[`engine.go:1362`](../../../../../ARTEX/server/engine.go#L1362) 准备本轮的 `pctx`。 | [`engine.go:1365`](../../../../../ARTEX/server/engine.go#L1365) → [`planner_progress.go:101`](../../../../../ARTEX/agent/planner_progress.go#L101) 的 `Plan`。传入任务编号、探索存储 `t.Store`、目标 `t.Goal` 和触发事件。入口检查上下文是否取消，再读取预算和任务时钟。 |
| Worker | [`engine.go:1509`](../../../../../ARTEX/server/engine.go#L1509) 先检查取消、暂停和终态。[`engine.go:1566`](../../../../../ARTEX/server/engine.go#L1566) 调用 [`engine.go:1989`](../../../../../ARTEX/server/engine.go#L1989) 的 `claimNext`，领取具体 Intent 和认领令牌。没有领到工作就返回等待。 | [`engine.go:1618`](../../../../../ARTEX/server/engine.go#L1618) 的 `runIntent` 在 [`engine.go:1623`](../../../../../ARTEX/server/engine.go#L1623) 取得本次工作上下文。常规路径从 [`engine.go:1684`](../../../../../ARTEX/server/engine.go#L1684) 进入 [`worker.go:687`](../../../../../ARTEX/agent/worker.go#L687) 的 `Execute`，传入 `workCtx`、执行者名字、任务编号、探索存储和本次领取的节点。 |

两个入口都把任务所需的数据拆开传递。追查“本轮为什么被触发”应跟 `triggers`，追查“本次具体执行哪个节点”应跟 `intent`，追查“什么时候停止”则看上下文和对应的取消函数。

### 4. 以暂停再恢复为例

1. **暂停当前执行。** [`engine.go:284`](../../../../../ARTEX/server/engine.go#L284) 的 `Pause` 设置暂停标志，随后调用 [`engine.go:483`](../../../../../ARTEX/server/engine.go#L483) 的 `cancelExec`。此时当前规划或工作收到取消信号，后台循环仍可保留。Worker 在 [`engine.go:1523`](../../../../../ARTEX/server/engine.go#L1523) 检查暂停标志后等待。
2. **只取消一个工作。** [`engine.go:1583`](../../../../../ARTEX/server/engine.go#L1583) 的 `intentWorkContext` 在共享执行上下文下派生独立的 `workCtx` 和 `workCancel`。取消这个子上下文不会反向取消其他 Worker。若领取后发现任务已暂停，[`engine.go:1625`](../../../../../ARTEX/server/engine.go#L1625) 会尝试把该节点退回开放状态。
3. **恢复并重新取上下文。** 获准恢复后，[`engine.go:498`](../../../../../ARTEX/server/engine.go#L498) 清除暂停标志并调用 [`manager.go:2502`](../../../../../ARTEX/server/manager.go#L2502) 的 `Notify`。Planner 在 [`engine.go:1415`](../../../../../ARTEX/server/engine.go#L1415) 接收通知。旧上下文一旦取消便无法复活，后续执行由 [`engine.go:553`](../../../../../ARTEX/server/engine.go#L553) 检查缓存并按需创建新的上下文。
4. **区分时钟和取消。** [`engine_timeout.go:175`](../../../../../ARTEX/server/engine_timeout.go#L175) 的 `clockCtx` 把任务截止时间、预算和是否处于最后阶段附加到上下文。实际计时和到期收尾还要看 [`engine_timeout.go:219`](../../../../../ARTEX/server/engine_timeout.go#L219) 的 `deadlineCoordinator`。仅在上下文中读到截止时间，不能推断它一定设置了 Go 的自动取消定时器。

## 3. 为什么有些任务创建后没有立即运行

按下面顺序读 [`server/goals.go`](../../../../../ARTEX/server/goals.go)。这个文件同时负责首次启动、运行名额分配以及排队后的重新调度。

1. [`server/goals.go:34`](../../../../../ARTEX/server/goals.go#L34) 的 `launchTask` 初始化任务信息，根据选项建立首个 Intent，然后以 `bootstrap` 模式申请运行名额。
2. [`server/goals.go:91`](../../../../../ARTEX/server/goals.go#L91) 的 `occupiesConcurrencySlot` 和 [`server/goals.go:111`](../../../../../ARTEX/server/goals.go#L111) 的 `runningTaskCount` 定义哪些任务占用名额。这里统计的是并发任务数，每个任务内部的 Worker 数量由另一套设置控制。
3. [`server/goals.go:139`](../../../../../ARTEX/server/goals.go#L139) 的 `admitTaskWhen` 决定本次是否允许启动。首次准入的状态写入见 [`ApplyTaskAdmission`](../../../../../ARTEX/server/manager.go#L1710)。另可结合 [`server/manager.go:1845`](../../../../../ARTEX/server/manager.go#L1845) 的 `EnqueueTask` 与 [`db/tasks.go:717`](../../../../../ARTEX/db/tasks.go#L717) 的 `Enqueue` 看排队标记、入队时间和启动方式如何保存。
4. [`server/goals.go:321`](../../../../../ARTEX/server/goals.go#L321) 的 `reconcileConcurrency` 重新检查等待任务和可用名额。启用并发限制时，模型不可用且已没有活跃模型调用的任务可以退回队列，释放名额。检查顺序时留意哪些排队任务当前有条件运行。
5. [`server/goals.go:291`](../../../../../ARTEX/server/goals.go#L291) 的 `startAdmittedTask` 按模式分流。首次启动走 [`server/goals.go:49`](../../../../../ARTEX/server/goals.go#L49) 的 `startTaskEngine`，先拆解目标。恢复已有工作则调用引擎运行、恢复及截止时间协调逻辑。

**例子**　并发上限为 1，甲正在执行，乙刚创建。乙已经有任务和初始事实，但可能还没拆解目标。此时若只保存“正在排队”而丢掉 `queue_mode`，出队时就无法区分该首次拆解目标，还是继续已有工作。用 [`server/task_admission_test.go`](../../../../../ARTEX/server/task_admission_test.go) 里的 `TestAdmitKeepsQueuedBootstrapMode` 对照这条路径。

容易找错的文件是 [`server/scheduler.go`](../../../../../ARTEX/server/scheduler.go)。其 `fireTaskCreates`、`fireTaskTimeouts` 等方法负责自动化触发。研究并发名额分配时，优先看上面的 `admitTaskWhen` 和 `reconcileConcurrency`。

## 4. 同一个任务有哪几种状态

| 观察位置 | 关键入口 | 重点 |
|---|---|---|
| 数据库 | [`db/tasks.go`](../../../../../ARTEX/db/tasks.go) 的 `Task`、[`db/tasks.go:559`](../../../../../ARTEX/db/tasks.go#L559) 的 `scanTask` | 任务的持久化字段，服务重启后仍可读取。 |
| 服务内存 | [`server/manager.go:39`](../../../../../ARTEX/server/manager.go#L39) 的 `Task`、[`server/manager.go:1309`](../../../../../ARTEX/server/manager.go#L1309) 的 `taskFromPG`、[`server/manager.go:135`](../../../../../ARTEX/server/manager.go#L135) 的 `lifecycleSnapshot` | 从数据库记录构造运行对象，读取一组相互关联的状态。 |
| 执行引擎 | [`server/engine.go:1064`](../../../../../ARTEX/server/engine.go#L1064) 的 `Run`、[`server/engine.go:284`](../../../../../ARTEX/server/engine.go#L284) 的 `Pause` | 引擎是否已启动、是否暂停、当前是否具备执行条件。 |
| 用户界面 | [`server/server.go:1514`](../../../../../ARTEX/server/server.go#L1514) 的 `resolvedTaskStatus`、[`web/src/app/(main)/function/tasks/page.tsx:249`](../../../../../ARTEX/web/src/app/%28main%29/function/tasks/page.tsx#L249) 的 `taskControlAction` | 计算返回给页面的状态，并决定显示暂停还是恢复操作。 |

**页面状态的判断有先后顺序。** 先保留终态，再判断排队，其次判断任务或引擎是否暂停。已启动且模型链耗尽的任务有一个特殊分支，仍可显示运行中，让用户调整模型配置。之后判断引擎是否就绪且已启动，其余情况显示已创建。

例如数据库中一条任务记录尚未结束，但排队标记为真，页面会优先显示 `queued`。再如页面显示 `running`，也不能据此推断当前一定有 Worker 在执行。进一步看 [`server/engine.go:1207`](../../../../../ARTEX/server/engine.go#L1207) 的 `plannerLoop` 和 [`server/engine.go:1509`](../../../../../ARTEX/server/engine.go#L1509) 的 `workerLoop`，区分规划器等待和具体工作执行。

列表上的用量、目标进度等汇总值另有来源。[`server/server.go:1459`](../../../../../ARTEX/server/server.go#L1459) 会读取 Manager 中的任务，再调用 [`db/exploration.go:1886`](../../../../../ARTEX/db/exploration.go#L1886) 的 `TaskListMetricsAll` 批量查询。聚合查询失败时服务仍可能返回列表，指标显示零值。遇到整页指标突然归零，先排查这次查询。

## 5. 暂停、恢复与批量控制

- **暂停**　从 [`server/task_control.go:102`](../../../../../ARTEX/server/task_control.go#L102) 的 `pause` 分支进入。它检查当前任务实例和删除状态，暂停引擎，再通过 [`server/manager.go:1811`](../../../../../ARTEX/server/manager.go#L1811) 的 `ApplyTaskPause` 保存暂停状态。继续看保存失败时如何处理引擎，以及成功后如何通知队列补位。
- **恢复**　从同一函数的 `resume` 分支进入 [`server/goals.go:135`](../../../../../ARTEX/server/goals.go#L135) 的 `admitPausedTask`。恢复也要重新申请名额，因此返回排队状态是正常结果。[`server/task_control.go:76`](../../../../../ARTEX/server/task_control.go#L76) 的 `resumeAdmissionMode` 决定使用哪种启动方式。
- **恢复规划**　`resume_planning` 会检查任务是否已暂停。已暂停时转入恢复流程，其他情况继续跟到 [`server/engine.go:522`](../../../../../ARTEX/server/engine.go#L522) 的 `ResumePlanning`。它与恢复某一个 Intent 是不同层次的操作。
- **批量控制**　[`server/task_control.go:313`](../../../../../ARTEX/server/task_control.go#L313) 逐项调用单任务控制逻辑。读返回结果时关注每个任务的结果，一个请求中可以同时有成功和失败。单个工作节点的控制另见 [`server/task_control.go:223`](../../../../../ARTEX/server/task_control.go#L223) 的 `applyIntentControl`。

## 6. 超时、重启、归档与删除

| 场景 | 源码阅读顺序 | 带着什么问题读 |
|---|---|---|
| 第一次运行和超时 | [`db/tasks.go:809`](../../../../../ARTEX/db/tasks.go#L809) 的 `StampFirstRun` → [`server/engine_timeout.go:191`](../../../../../ARTEX/server/engine_timeout.go#L191) 的 `startDeadlineCoordinator` → [`server/engine_timeout.go:219`](../../../../../ARTEX/server/engine_timeout.go#L219) 的 `deadlineCoordinator` | 首次运行时间和截止时间何时产生？为什么规划器等待期间也需要独立计时？ |
| 延长时限 | [`server/server.go:5463`](../../../../../ARTEX/server/server.go#L5463) → [`server/manager.go:2637`](../../../../../ARTEX/server/manager.go#L2637) → [`db/tasks.go:980`](../../../../../ARTEX/db/tasks.go#L980) ，再看 [`server/engine_timeout.go:427`](../../../../../ARTEX/server/engine_timeout.go#L427) 的 `ExtendTaskDeadline` | 保存新截止时间后，正在等待的计时逻辑如何感知变化？ |
| 多条路径同时结束任务 | [`server/manager.go:1968`](../../../../../ARTEX/server/manager.go#L1968) 的 `SetTaskStatusGuarded` → [`db/tasks.go:780`](../../../../../ARTEX/db/tasks.go#L780) 的 `SetTerminalStatusGuarded` | 两个执行流程先后提交不同终态时，如何判断哪次写入生效？ |
| 服务重启 | [`server/server.go:444`](../../../../../ARTEX/server/server.go#L444) → [`server/manager.go:1642`](../../../../../ARTEX/server/manager.go#L1642) 的 `LoadExisting` → [`db/activity_outbox.go`](../../../../../ARTEX/db/activity_outbox.go) | 如何找回已有任务、重置无执行者的运行中 Intent、补写活动并恢复暂停标志？ |
| 归档与恢复 | [`server/task_archives.go`](../../../../../ARTEX/server/task_archives.go) → [`db/task_archives.go`](../../../../../ARTEX/db/task_archives.go) → [`db/task_archives_restore.go`](../../../../../ARTEX/db/task_archives_restore.go) | 哪些任务可归档，什么时候进入后台处理，恢复时如何处理原有记录？ |
| 删除 | [`server/server_mgmt.go:259`](../../../../../ARTEX/server/server_mgmt.go#L259) → [`server/manager.go:2050`](../../../../../ARTEX/server/manager.go#L2050) → [`db/tasks.go:856`](../../../../../ARTEX/db/tasks.go#L856) 的 `DeleteTaskCascadePrepared` | 怎样阻止新操作、等待已有操作退出、删除关联数据？数据库提交后若文件清理失败，如何区分已完成和未完成部分？ |

## 7. 按需求继续读

| 需要研究的功能 | 相关文件和入口 |
|---|---|
| 编辑任务名称、置顶及普通属性 | [`server/task_metadata.go`](../../../../../ARTEX/server/task_metadata.go) → [`server/manager.go`](../../../../../ARTEX/server/manager.go) 的 `UpdateTaskMetadata` → [`db/tasks.go:622`](../../../../../ARTEX/db/tasks.go#L622) |
| 修改任务方向、增删目标 | [`server/retarget.go:78`](../../../../../ARTEX/server/retarget.go#L78)、[`server/server.go:1016`](../../../../../ARTEX/server/server.go#L1016) 的目标路由、[`server/goals.go:433`](../../../../../ARTEX/server/goals.go#L433) 的 `reviveTask` |
| 分类和创建模板 | [`server/task_categories.go`](../../../../../ARTEX/server/task_categories.go)、[`db/task_categories.go`](../../../../../ARTEX/db/task_categories.go)、[`server/task_templates.go`](../../../../../ARTEX/server/task_templates.go)、[`db/task_templates.go`](../../../../../ARTEX/db/task_templates.go) |
| 来源任务、范围与资产 | [`db/task_context.go`](../../../../../ARTEX/db/task_context.go)、[`db/task_scope.go`](../../../../../ARTEX/db/task_scope.go)、[`server/task_assets.go`](../../../../../ARTEX/server/task_assets.go)、[`db/task_assets.go`](../../../../../ARTEX/db/task_assets.go) |
| 模型顺序和实际选用的模型 | [`web/src/components/task-llm-profile-chain.tsx`](../../../../../ARTEX/web/src/components/task-llm-profile-chain.tsx)、[`server/task_resolution.go:51`](../../../../../ARTEX/server/task_resolution.go#L51)、[`server/task_llm.go:935`](../../../../../ARTEX/server/task_llm.go#L935) |
| 任务结果与归档设计 | [`server/task_outcome.go`](../../../../../ARTEX/server/task_outcome.go)、[`db/task_outcome.go`](../../../../../ARTEX/db/task_outcome.go)、[`docs/task-archive-storage.md`](../../../../../ARTEX/docs/task-archive-storage.md) |

## 8. 用测试检验自己的理解

先读 [`server/task_admission_test.go`](../../../../../ARTEX/server/task_admission_test.go)。按测试名称查找，先猜测操作后的状态，再对照最后的断言。

| 测试 | 关注的行为 |
|---|---|
| `TestReadyFIFOIsAdmittedBeforeNewTask` | 旧任务已具备运行条件时，新任务能否插队？ |
| `TestQueuedTaskCanPauseAndResumeAtFIFOTail` | 排队中的任务暂停又恢复后，队列位置怎样变化？ |
| `TestAdmissionDoesNotOverwriteConcurrentTerminalStatus` | 正在分配名额时任务已结束，终态如何保留？ |
| `TestUnavailableTaskReleasesSlotForReadyQueue` | 暂时没有可用模型时，其他任务能否使用空出的名额？ |

再看 [`server/manager_lifecycle_test.go`](../../../../../ARTEX/server/manager_lifecycle_test.go) 的 `TestTaskLifecycleSnapshotConcurrentConsistency`，理解为何要在同一次读取中取得一致的状态。研究改名和置顶时，直接看 [`server/task_metadata_test.go`](../../../../../ARTEX/server/task_metadata_test.go)。

## 9. 对照 Pentora 时从哪里开始

| 对照问题 | ARTEX | Pentora |
|---|---|---|
| 新建任务怎样落库 | [`server/server.go:2157`](../../../../../ARTEX/server/server.go#L2157)、[`db/tasks.go:247`](../../../../../ARTEX/db/tasks.go#L247) | [接口](../../server/tasks.py) 和 [任务服务](../service.py) |
| 页面状态来自哪里 | [`server/server.go:1514`](../../../../../ARTEX/server/server.go#L1514)、[`server/manager.go:135`](../../../../../ARTEX/server/manager.go#L135) | [任务服务](../service.py) 和 [返回模型](../models.py) |
| 一个任务怎样找到探索和活动 | [`db/exploration.go`](../../../../../ARTEX/db/exploration.go)、[`db/tasks.go:247`](../../../../../ARTEX/db/tasks.go#L247) | [探索接口](../../server/exploration.py) 和 [活动表说明](../../../docs/数据库表.md#table-1) |
| 排队、暂停、时限如何保存 | [`server/goals.go:139`](../../../../../ARTEX/server/goals.go#L139)、[`server/task_control.go:102`](../../../../../ARTEX/server/task_control.go#L102)、[`server/engine_timeout.go:219`](../../../../../ARTEX/server/engine_timeout.go#L219) | [任务字段说明](../../../docs/数据库表.md#table-33) 和 [任务服务](../service.py) |

对照时先确认 Pentora 的接口是否写入某个字段，再找读取它并采取动作的地方。例如有 `queued_at` 可以记录入队时间，要判断是否实现了自动补位，还要找到实际读取队列并启动下一项任务的逻辑。
