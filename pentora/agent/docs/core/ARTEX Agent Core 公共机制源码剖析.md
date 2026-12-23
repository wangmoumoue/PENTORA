# ARTEX Agent Core 公共机制源码剖析

2026-12-22 · 本地源码复核 · [PENTORA 设计](PENTORA%20Agent%20Core%20公共组件架构设计.md) · [前次 Session 剖析](../session/ARTEX%20Session%20模块源码剖析.md)

**阅读结论**　ARTEX 把角色选项、模板来源、模型路由和业务结果留在应用层。Norma 的 Session 负责把这些依赖交给一次查询，查询循环再决定本次模型能看到什么。会话对象、历史文件和实际发给模型的消息有三套不同的更新规则。移植时最值得保留的是这三者的分工，以及让业务层独立核实模型结果的做法。

## 1. 源码范围与证据等级

A/ 为本机 /home/wang/ARTEX 工作树，HEAD b84e669。[A/go.mod:6-6](../../../../../../ARTEX/go.mod#L6) 声明 Autumn-27/norma v0.4.11，[A/go.mod:83-83](../../../../../../ARTEX/go.mod#L83) 实际替换为 BaaRai/Norma v0.4.13。N/ 为本机 Go 缓存 github.com/!baa!rai/!norma@v0.4.13。行号与链接按此次本地文件生成，跨仓库链接在其他目录布局下可按标注路径定位。

“源码行为”依据实际赋值和分支。“推断”描述调用方应遵守的边界或风险。未执行远端模型、真实工具或运行验证。本文追踪到公共接口、状态变化和释放责任，省略角色提示正文和具体业务策略。

### 1.1 先区分四个执行单位

| 单位 | 创建者、作用域 | 一次结束的含义 |
|---|---|---|
| 角色调用 | Engine 调用 Planner 或 Worker，Server 负责 Goals 初始化及 Main 用户回合。[A/server/engine.go:1361-1367](../../../../../../ARTEX/server/engine.go#L1361-L1367)、[A/server/engine.go:1681-1709](../../../../../../ARTEX/server/engine.go#L1681-L1709)、[A/server/goals.go:466-485](../../../../../../ARTEX/server/goals.go#L466-L485)、[A/server/server.go:5195-5259](../../../../../../ARTEX/server/server.go#L5195-L5259) | 角色依据业务结果返回。一次调用可创建多个 Session 或多次提交输入 |
| Session.Prompt | 角色创建或借用 agentcore.Session，提交一次输入。[A/agent/capture.go:34-45](../../../../../../ARTEX/agent/capture.go#L34-L45)、[N/agentcore/agentcore.go:493-589](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L493-L589) | 一个查询循环交付 Terminal 或提前停止。收到终态前后的内存状态不同 |
| 模型请求 | harness 根据本轮上下文构造 CompletionRequest，调用 Provider.Stream 或 Complete。[N/harness/query.go:187-208](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L187-L208)、[N/harness/query.go:800-825](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L800-L825)、[N/llm/provider.go:180-185](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/provider.go#L180-L185) | 一次模型返回。可能还有继续轮、收尾轮、上下文压缩的附加模型请求或底层重试 |
| 持久化会话 | 可选 transcript.Store 按 SessionID 定位文件，Writer 持有游标。[N/transcript/transcript.go:37-71](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L37-L71)、[N/transcript/transcript.go:159-190](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L159-L190) | 文件可以跨越多个内存实例。写入同一文件与恢复旧上下文是两个显式选择 |

### 1.2 从装配到释放

1. Server.agentsForTask 在锁内按任务缓存角色组合。它为四个角色构造各自的 taskLLMRuntime，建立共享的 transcript.Store，交给 Worker、Planner、MainAgent。Goals 在函数入口收到自己的模型路由。见 [A/server/task_llm.go:25-33](../../../../../../ARTEX/server/task_llm.go#L25-L33)、[A/server/task_llm.go:868-933](../../../../../../ARTEX/server/task_llm.go#L868-L933)。
2. 角色根据当前调用设置 agentcore.Options。ARTEX 的 newSession 将 nil 工具列表变成显式空列表，避免触发 Norma 的默认工具加载，并按条件禁用后台任务。见 [A/agent/session.go:27-46](../../../../../../ARTEX/agent/session.go#L27-L46)、[N/agentcore/agentcore.go:284-305](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L284-L305)。此举没有排除其他显式功能选项后续添加声明。
3. captureRun 创建并延迟关闭会话。captureRunSession 借用会话，遍历 Prompt，跟踪活动及停止原因，将结果投影成文本、终止原因和错误。见 [A/agent/capture.go:34-75](../../../../../../ARTEX/agent/capture.go#L34-L75)、[A/agent/capture.go:105-121](../../../../../../ARTEX/agent/capture.go#L105-L121)、[A/agent/capture.go:175-223](../../../../../../ARTEX/agent/capture.go#L175-L223)。
4. Model Provider 按请求解析角色绑定、任务配置或全局配置。实际客户端可按配置 ID 缓存。即使两个角色最终选中同一客户端，也没有共用会话历史的必要。见 [A/server/task_llm.go:233-278](../../../../../../ARTEX/server/task_llm.go#L233-L278)、[A/server/task_llm.go:369-385](../../../../../../ARTEX/server/task_llm.go#L369-L385)、[A/server/server.go:839-878](../../../../../../ARTEX/server/server.go#L839-L878)。
5. Close 处理 Session 创建的可选后台资源，外部 Provider、业务数据库与历史存储另有所有者。运行循环、暂停与用户回合的取消另由上层处理。见 [N/agentcore/agentcore.go:374-396](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L374-L396)、[N/tool/task.go:627-638](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/task.go#L627-L638)、[A/server/engine.go:284-291](../../../../../../ARTEX/server/engine.go#L284-L291)、[A/server/server.go:5268-5284](../../../../../../ARTEX/server/server.go#L5268-L5284)。

## 2. Session、短期历史和长期记忆

### 2.1 哪些是构造参数，哪些是可变状态

| 对象及字段 | 责任和变化点 | 源码 |
|---|---|---|
| Options.Provider、Deps、NonStreaming | 提供模型入口、可选的调用覆盖、整包或流式选择。QueryDeps 只补齐缺少的入口 | [N/agentcore/agentcore.go:29-42](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L29-L42)、[N/agentcore/agentcore.go:231-240](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L231-L240)、[N/harness/query.go:196-208](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L196-L208) |
| SystemPrompt、AppendSystemPrompt、DynamicBoundary、SystemReminderFunc | 定义固定段、附加段、动态区域边界和调用期提醒。最终请求还要叠加历史视图 | [N/agentcore/agentcore.go:37-39](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L37-L39)、[N/agentcore/agentcore.go:157-168](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L157-L168)、[N/agentcore/agentcore.go:538-553](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L538-L553) |
| Compaction、Compactor、Memory | 可选内置压缩配置、替代实现及独立记忆库。自定义压缩器优先，同时设置会警告 | [N/agentcore/agentcore.go:67-94](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L67-L94)、[N/agentcore/agentcore.go:297-317](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L297-L317) |
| MaxTurns、MaxDuration、Settlement、MaxTokens、MaxConcurrency、TokenBudget | 分别控制轮次、执行时长、收尾、单次输出、工具并发和继续条件 | [N/agentcore/agentcore.go:168-180](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L168-L180)、[N/agentcore/agentcore.go:212-223](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L212-L223) |
| Session.opts、registry、unlock、tasks、planCtrl | 保存选项、会话能力目录与可选局部状态。指针型依赖可由外部传入 | [N/agentcore/agentcore.go:268-305](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L268-L305)、[N/agentcore/agentcore.go:339-368](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L339-L368) |
| messages、usage、compactor | 当前消息、最近一次回写的计量及压缩器状态。Prompt、Resume、Reset 会改变其中不同部分 | [N/agentcore/agentcore.go:383-414](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L383-L414)、[N/agentcore/agentcore.go:579-589](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L579-L589) |
| sessionID、store、writer | 独立身份、可选存储和当前写入游标。没有 Store 也会获得 SessionID | [N/agentcore/agentcore.go:339-342](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L339-L342)、[N/agentcore/agentcore.go:364-368](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L364-L368) |

**推断。** Messages 直接返回自己的切片，Query 初始化只复制外层序列，Prompt、Resume 和 Reset 没有覆盖整个操作的互斥保护。因此不能把同一 Session 当作可并发写入的公共客户端。Registry 或 Writer 的局部保护不能解决两轮交叉覆盖消息的问题。见 [N/harness/query.go:211-224](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L211-L224)、[N/agentcore/agentcore.go:383-413](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L383-L413)。

### 2.2 三种历史，另加一个可选记忆库

| 数据 | 何时形成 | 用途与限制 |
|---|---|---|
| 内存历史 | Prompt 在返回迭代器之前已追加通知及本轮用户消息。后续收到 KindResult 时用终态消息替换 | 再次 Prompt 的起点。没有完整消费时也可能留下新输入。[N/agentcore/agentcore.go:516-536](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L516-L536)、[N/agentcore/agentcore.go:579-589](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L579-L589) |
| 本次模型视图 | 系统段、请求期提醒和经过筛选或压缩的消息，在发出请求前组合 | 只代表本次可见数据。可能包含仅本次新增的提醒或缺少较早轮次。[N/harness/query.go:800-820](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L800-L820) |
| transcript | 在用户输入、助手消息、工具回执或压缩边界等节点增量记录 | 可尝试恢复历史，不能证明业务已提交。[N/harness/query.go:297-302](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L297-L302)、[N/harness/query.go:335-352](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L335-L352)、[N/harness/query.go:464-475](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L464-L475)、[N/harness/query.go:536-547](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L536-L547) |
| memory.Store | 单独目录中的命名条目，含名称、描述、类型、内容、文件路径和修改时间 | 供显式启用的长期记忆索引和相关条目检索。并非会话消息列表。[N/memory/memory.go:29-44](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/memory/memory.go#L29-L44)、[N/memory/memory.go:103-125](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/memory/memory.go#L103-L125)、[N/memory/relevant.go:52-81](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/memory/relevant.go#L52-L81) |

Norma 的 MemoryOptions 可在系统段中加入索引，或在 Prompt 输入阶段按相关性注入条目，未设置正数时此处默认最多三条。见 [N/agentcore/agentcore.go:255-266](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L255-L266)、[N/agentcore/agentcore.go:475-504](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L475-L504)。四个任务角色本次核对的 Options 构造位置没有直接配置该记忆库，不能把 SDK 可选能力当作 ARTEX 四角色都在使用的能力。具体构造位置见第 7 节。

## 3. Transcript 的保存、恢复及一致性

### 3.1 写入链

| 环节 | 源码行为 |
|---|---|
| 记录结构 | Record 包含 UUID、ParentUUID、SessionID、AgentID、侧链标志、时间、类型和可选 Message、Usage、Boundary。主路径按会话标识组成 JSONL 文件。[N/transcript/transcript.go:37-67](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L37-L67) |
| 追加 | Writer.write 在写入器锁内补充标识和时间，调用 Store.Append。后者在该 Store 的锁内逐条序列化、追加、刷新缓冲并关闭。成功后才更新 last。[N/transcript/transcript.go:71-99](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L71-L99)、[N/transcript/transcript.go:194-226](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L194-L226) |
| 错误 | Writer.err 保存首次追加错误，Err 可读取。RecordMessage 不返回错误。当前 Session.Close 未从 writer 取错。不能只凭模型成功或 Close 成功证明历史完整。[N/transcript/transcript.go:194-226](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L194-L226)、[N/agentcore/agentcore.go:374-379](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L374-L379) |
| 边界 | recordNewBoundary 在发现新增边界时写入元数据，再从最后一条边界位置开始写入消息，重记的部分使用零用量。[N/harness/query.go:335-352](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L335-L352)、[N/transcript/transcript.go:230-233](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L230-L233) |

Store.Append 的刷新是写缓冲刷新。该函数没有显式文件同步、跨进程写锁或整轮原子提交。不同 Store 实例也不共用同一个互斥量。这些是从实现可见的保证范围，没有通过故障注入复现丢失。

### 3.2 恢复链

1. 必须配置 Transcript。Resume 调用 Load 读取目标路径。文件不存在时 Load 返回空记录和空错误，行损坏时返回解析错误。ARTEX 的 resumeSession 对错误增加上下文后上抛。见 [N/agentcore/agentcore.go:401-414](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L401-L414)、[N/transcript/transcript.go:103-126](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L103-L126)、[A/agent/session.go:57-61](../../../../../../ARTEX/agent/session.go#L57-L61)。
2. transcript.Messages 按文件顺序读取消息、累加有用量的记录，跳过独立的 boundary 元记录及空消息。它没有根据 ParentUUID 重新选择一条分支。ResumeWriter 继承末条记录的 UUID。NewWriter 只选择路径，不主动定位上一条记录。见 [N/transcript/transcript.go:132-153](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L132-L153)、[N/transcript/transcript.go:174-190](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/transcript/transcript.go#L174-L190)。
3. cleanResumed 移除不能重放的部分内容，配对调用和结果并处理末尾不完整消息。恢复中先统计用量、再清理内容，所以可见消息数量无法反推累计用量。见 [N/agentcore/agentcore.go:409-449](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L409-L449)、[N/llm/boundary.go:113-146](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/boundary.go#L113-L146)。
4. **容易忽略的区别。** 独立 boundary 元记录和消息内的边界标记不同。记录器还会记录带标记的消息，后续 MessagesForAPI 才按最后边界筛选。恢复完整列表不代表模型会再次看到所有消息。见 [N/llm/boundary.go:32-39](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/boundary.go#L32-L39)、[N/llm/boundary.go:60-99](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/boundary.go#L60-L99)、[N/harness/query.go:343-350](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L343-L350)。

**推断。** 发生中断时，历史可能只有用户输入、只有部分调用结果，或者旧尾部被再次记录。不能据 JSONL 行数判断成功回合数。Reset 只清空内存中的 messages 和 usage，不能用于销毁历史文件或证明调用已取消，见 [N/agentcore/agentcore.go:383-396](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L383-L396)。

## 4. 从模板到模型可见上下文

### 4.1 模板与运行时变量由谁负责

| 阶段 | 对象和机制 | 依据 |
|---|---|---|
| 版本管理 | SavePrompt 在同一事务写入新版本并更新 agents.current_prompt_id。CurrentPrompt 通过当前指针读取。重置也是保存一个版本 | [A/db/config.go:894-901](../../../../../../ARTEX/db/config.go#L894-L901)、[A/db/config.go:909-948](../../../../../../ARTEX/db/config.go#L909-L948) |
| 装配 | Server 在有数据库时设置 SetPromptOverride，按角色查配置及当前模板，查不到或读失败就表示没有覆盖。收尾模板有单独入口 | [A/server/server.go:313-332](../../../../../../ARTEX/server/server.go#L313-L332) |
| 共享依赖 | promptOverrideMu 保护回调指针的读取和更新。每个角色有各自的变量结构，正文和渲染数据由调用方准备 | [A/agent/prompt.go:18-47](../../../../../../ARTEX/agent/prompt.go#L18-L47) |
| 渲染 | renderSystem 优先选择非空覆盖版本。renderTmpl 使用 text/template 和 missingkey=error。失败时重新渲染默认模板，再失败会返回默认原文 | [A/agent/prompt.go:73-101](../../../../../../ARTEX/agent/prompt.go#L73-L101) |
| 使用点 | 目标、规划、工作、主会话分别在角色层调用公共渲染方法。函数提供的是模板选择和求值，角色决定哪些信息进入本轮 | [A/agent/goals.go:189-189](../../../../../../ARTEX/agent/goals.go#L189)、[A/agent/planner.go:592-592](../../../../../../ARTEX/agent/planner.go#L592)、[A/agent/worker.go:551-551](../../../../../../ARTEX/agent/worker.go#L551)、[A/agent/mainagent.go:119-119](../../../../../../ARTEX/agent/mainagent.go#L119) |

**推断。** 读写锁保护的是回调引用，无法保证跨多个 Prompt 的模板版本固定。这个回退策略也不向上层保证所有模板变量都已成功替换。若需要复现实验，应显式记录模板身份和版本。没有必要为首版 PENTORA 复制运行中编辑和全局覆盖回调。

### 4.2 真正送出的消息如何形成

Session.system 复制系统段并追加可选内容。Prompt 在当前输入上处理钩子等附加信息，构造 QueryInput。Query 在迭代时创建独立 loop 并复制消息切片。每次模型调用之前执行压缩预处理，再由 requestMessages 选择自定义 ContextView 或默认 MessagesForAPI。之后可能在消息开头追加本次提醒。系统段、DynamicBoundary、可见消息、工具声明和输出上限最后一同进入 CompletionRequest。

源码见 [N/agentcore/agentcore.go:475-548](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L475-L548)、[N/harness/query.go:211-224](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L211-L224)、[N/harness/query.go:433-440](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L433-L440)、[N/harness/query.go:800-823](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L800-L823)、[N/llm/types.go:189-214](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L189-L214)。这里的 DynamicBoundary 针对系统段的组织，和历史数组中表示压缩位置的 BoundaryMessage 用途不同。

## 5. 上下文窗口及三条压缩路径

### 5.1 配置如何传入会话

ARTEX 的 Config.CompactionWindow 采用 ContextWindowK，未设置时取 200，限制到 32 至 1000，再乘以 1000。ContextWindowTokens 的下限处理与压缩窗口不同。taskLLMRuntime.CompactionWindow 优先考虑有效角色绑定，任务链有多个可解析配置时使用其中较小的压缩窗口。compactionConfig 只把窗口传给 Norma，其他默认项由依赖库填入。见 [A/agent/provider.go:189-191](../../../../../../ARTEX/agent/provider.go#L189-L191)、[A/agent/provider.go:253-294](../../../../../../ARTEX/agent/provider.go#L253-L294)、[A/server/task_llm.go:749-780](../../../../../../ARTEX/server/task_llm.go#L749-L780)。

### 5.2 Norma 内置 Compactor

| 步骤 | 触发条件、状态和结果 | 源码 |
|---|---|---|
| 计算可用空间 | Config 默认窗口 200000、最大输出配置 8000、保留最近 8 条非标记消息。摘要预留最多 20000。有效窗口再按区间扣除缓冲得到自动压缩阈值 | [N/compaction/compaction.go:36-56](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L36-L56)、[N/compaction/compaction.go:92-118](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L92-L118) |
| 估算 | count 优先采用上次已知值。查询循环实际传入上一轮输入与输出之和。缺值时对 API 消息估算，按 Go 字符串字节长度近似，再加保守系数。不是精确分词，也没有在这里完整统计系统和工具声明 | [N/compaction/compaction.go:126-166](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L126-L166)、[N/harness/query.go:464-469](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L464-L469) |
| 轻度清理 | 不超过有效窗口六成直接返回。超过时尝试把部分旧工具结果替换为占位文本，保留最近若干相关调用。对要修改的内容另建切片，修改后重新估算 | [N/compaction/compaction.go:67-71](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L67-L71)、[N/compaction/compaction.go:173-194](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L173-L194)、[N/compaction/compaction.go:249-286](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L249-L286) |
| 摘要 | 达到自动阈值或预测可能越界时，选择最后边界之后、最近尾部之前的一段。调用摘要函数，在旧前缀和保留尾部之间加入新边界、摘要及可选补充内容 | [N/compaction/compaction.go:227-241](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L227-L241)、[N/compaction/compaction.go:295-338](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L295-L338) |
| 失败 | 摘要调用出错则保留传入该步骤的消息。此前轻度清理可能已经发生。连续三次摘要错误使当前压缩器停止自动摘要，成功会清零失败计数 | [N/compaction/compaction.go:67-79](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L67-L79)、[N/compaction/compaction.go:295-315](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L295-L315) |
| 过长错误 | 模型报告可识别的溢出时，Query 可调用 Reactive。内置实现只有估算长度确实缩短才建议重试。该次失败链路设有尝试标志，正常模型返回后再重置 | [N/compaction/compaction.go:200-224](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/compaction.go#L200-L224)、[N/harness/query.go:443-464](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L443-L464) |

**数值例子。** 使用库默认值时，有效窗口为 192000，轻度清理阈值为 115200，自动阈值为 179000。预测增长按 8000 加 15000 估计，清理后估算值若仍为 170000，加上 23000 就超过有效窗口。即使尚未达到 179000 也可触发摘要。这是源码公式的算例，不是实测模型容量。

**额外请求与计量。** NewSession 将 ProviderSummarizer 绑定到同一 Provider。摘要函数本身可能发起整包或流式请求，在有限范围处理错误，最后只返回摘要文本和错误。普通查询的 loop.usage 没有从这个接口获得摘要的独立用量。底层 Provider 记录器仍可能看到请求。见 [N/agentcore/agentcore.go:297-305](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L297-L305)、[N/compaction/summarizer.go:30-101](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/compaction/summarizer.go#L30-L101)、[N/harness/query.go:433-440](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L433-L440)、[A/llmrec/llmrec.go:390-417](../../../../../../ARTEX/llmrec/llmrec.go#L390-L417)。

### 5.3 可选 Noa 视图与 ARTEX 图压缩

| 路径 | 输入、修改范围与生命周期 |
|---|---|
| 内置历史压缩 | Pre 可返回新的工作消息数组，Query 接收并在终态把它回写给 Session。边界前内容仍可能存在，但旧工具正文在工作副本里可被替换。不能承诺 Session.messages 永远逐字等同原始输入。[N/harness/query.go:433-435](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L433-L435)、[N/agentcore/agentcore.go:579-589](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L579-L589) |
| Noa 适配器 | ARTEX 显式启用后安装替代 Compactor，成功时取消内置配置并包装 Provider，失败时保留内置方案。Pre 记录用量提示并返回原消息，View 在锁内构造临时投影，同时更新自身压缩状态。Reactive 可以调整投影后仍返回原消息。[A/agent/noa.go:44-81](../../../../../../ARTEX/agent/noa.go#L44-L81)、[N/noaadapter/noa.go:31-49](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/noaadapter/noa.go#L31-L49)、[N/noaadapter/compactor.go:25-80](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/noaadapter/compactor.go#L25-L80)、[N/noaadapter/session.go:170-216](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/noaadapter/session.go#L170-L216) |
| ARTEX 探索图 Compactor | 由 Server 给 Planner 单独注入，OnPlannerRound 接收探索存储，按图状态决定是否启动后台工作。使用独立时限且可跨过当前规划调用的取消边界。它不直接承担 Session 的历史恢复。[A/server/task_llm.go:913-913](../../../../../../ARTEX/server/task_llm.go#L913)、[A/agent/planner_progress.go:108-115](../../../../../../ARTEX/agent/planner_progress.go#L108-L115)、[A/agent/compaction.go:79-117](../../../../../../ARTEX/agent/compaction.go#L79-L117) |

**移植判断。** 若目标是保护原始历史，应把压缩产物限定为一次请求的临时表示。无需将摘要写回消息、生成探索节点或启动后台模型请求。Noa 的投影边界可借鉴，具体存档和策略不属于本阶段目标。未确认本地部署是否启用该可选功能。

## 6. 轮数、计量、工具与错误

### 6.1 计量有四个观察点

| 观察点 | 真实口径 | 依据 |
|---|---|---|
| Provider 调用 | Usage 有输入、输出、缓存读和缓存写。流事件可能回显输入侧，MergeEcho 对输入和缓存取较大值、输出按增量相加 | [N/llm/types.go:154-186](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L154-L186)、[N/llm/accumulate.go:31-87](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/accumulate.go#L31-L87) |
| Query | 每次遍历建立新 loop。整包调用先判断错误，再记成功用量。流式路径可先计入累积值再返回错误。对成功消息写入的是 usageDelta，KindUsage 和 KindResult 给出当前查询累计 | [N/harness/query.go:211-224](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L211-L224)、[N/harness/query.go:354-361](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L354-L361)、[N/harness/query.go:373-381](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L373-L381)、[N/harness/query.go:464-475](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L464-L475)、[N/harness/query.go:885-917](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L885-L917) |
| Session | Resume 按记录还原总量。下一次 KindResult 直接赋给 s.usage，Query 未从上次 Session.usage 初始化累计值 | [N/agentcore/agentcore.go:401-414](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L401-L414)、[N/agentcore/agentcore.go:542-589](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/agentcore/agentcore.go#L542-L589) |
| ARTEX | captureRunSession 将动态快照和最终结果投影为活动，Recorder 还可能写独立用量明细。不能把实时快照、终态和底层记录合计 | [A/agent/capture.go:175-223](../../../../../../ARTEX/agent/capture.go#L175-L223)、[A/llmrec/llmrec.go:330-371](../../../../../../ARTEX/llmrec/llmrec.go#L330-L371)、[A/llmrec/llmrec.go:390-417](../../../../../../ARTEX/llmrec/llmrec.go#L390-L417) |

假设恢复得到输入 100，下一次 Prompt 单独累计 20。终态后读取 Session.Usage 可能得到 20，按完整无重复记录重新恢复则可能得到 120。这个例子说明为什么跨会话累计需要明确的数据源。

### 6.2 工具只追踪到交接点

| 接口 | 公共层做什么 | 依据 |
|---|---|---|
| CoreTool、ToolContext、Result | 声明名称、描述、参数、权限判断和调用方法。输入带调用身份，返回内容、错误状态和可选附加消息 | [N/tool/tool.go:22-73](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/tool.go#L22-L73)、[N/tool/tool.go:96-116](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/tool.go#L96-L116) |
| Registry | 按名查询并按顺序生成声明，同名注册可以替换原条目。声明可见不等于获准调用 | [N/tool/registry.go:6-55](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/tool/registry.go#L6-L55) |
| execOne | 解析名称、校验常规输入、合并权限判断并处理前置钩子。不获准时产生错误回执。结果按原调用 ID 关联 | [N/harness/tools.go:28-124](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/tools.go#L28-L124)、[N/permission/permission.go:88-135](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/permission/permission.go#L88-L135) |
| Query | 把结果放进后续消息，必要时继续一轮。工具执行并发限制独立于模型请求限制。中断时合成的结果不能证明底层资源已退出 | [N/harness/query.go:536-565](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L536-L565)、[N/harness/streaming.go:53-105](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/streaming.go#L53-L105)、[N/harness/streaming.go:161-229](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/streaming.go#L161-L229) |

工具输入声明与最终助手文本的结构校验是两件事。Norma 的 CompletionRequest 有 Tools，但没有此处 PENTORA 采用的最终输出类型字段。工具返回成功也不能替代角色自己的记录检查。见 [N/llm/types.go:189-214](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/llm/types.go#L189-L214)、[A/agent/goals.go:235-271](../../../../../../ARTEX/agent/goals.go#L235-L271)。

### 6.3 终止不等于成功

- Query 从第 1 轮开始，主要在工具结果处理后计算下一普通轮。输出限制恢复、钩子继续和收尾都可能发起其他请求。TokenBudget 也可触发继续。故 MaxTurns 不直接等于网络请求数。见 [N/harness/query.go:394-428](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L394-L428)、[N/harness/query.go:482-532](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L482-L532)、[N/harness/query.go:576-641](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L576-L641)、[N/harness/query.go:660-704](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L660-L704)。
- MaxDuration 为工具上下文增加时限，普通模型调用仍使用 l.ctx。角色还可能在外层提供截止。暂停时 ARTEX 取消执行上下文，恢复时通知并允许建立新的执行上下文。见 [N/harness/query.go:406-416](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L406-L416)、[N/harness/query.go:848-854](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L848-L854)、[N/harness/query.go:909-915](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L909-L915)、[A/server/engine.go:483-514](../../../../../../ARTEX/server/engine.go#L483-L514)、[A/server/engine.go:543-560](../../../../../../ARTEX/server/engine.go#L543-L560)。
- Terminal 同时携带 Reason、Err、Text、Messages、Turns 和 Usage。部分到达限制的分支错误为空，迭代提前结束也可能根本没有终态。上层应分别检查交付、截止、错误和业务结果。见 [N/harness/event.go:35-48](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/event.go#L35-L48)、[N/harness/event.go:66-73](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/event.go#L66-L73)、[N/harness/query.go:373-381](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L373-L381)、[N/harness/query.go:439-461](../../../../../../go/pkg/mod/github.com/!baa!rai/!norma@v0.4.13/harness/query.go#L439-L461)、[A/agent/capture.go:109-118](../../../../../../ARTEX/agent/capture.go#L109-L118)。

## 7. 四类角色如何复用公共层

| 角色 | 创建、持有、恢复和结束 | 不能混淆的边界 |
|---|---|---|
| Goals | DecomposeGoalsWithProvider 手动创建临时会话，MaxTurns 为 8。第一次无有效新增记录时可借用同一实例再提交一次，函数退出时关闭。[A/agent/goals.go:173-176](../../../../../../ARTEX/agent/goals.go#L173-L176)、[A/agent/goals.go:219-271](../../../../../../ARTEX/agent/goals.go#L219-L271) | 外层上下文有角色标识，但此处 Options 未显式传入 Transcript 和 SessionID。不能据此宣称有同名可恢复文件 |
| Planner | planOnce 构造观察包装和选项，设置 expN-planner，调用 captureRun 创建并关闭。相同标识可追加到同一文件，此入口未调用 Resume。[A/agent/planner.go:746-815](../../../../../../ARTEX/agent/planner.go#L746-L815)、[A/agent/planner.go:848-867](../../../../../../ARTEX/agent/planner.go#L848-L867)、[A/agent/capture.go:34-38](../../../../../../ARTEX/agent/capture.go#L34-L38) | 一次 Plan 在特定错误下可调用两次 planOnce。不同实例可写同一文件，不必回放其全部历史。[A/agent/planner_progress.go:132-163](../../../../../../ARTEX/agent/planner_progress.go#L132-L163) |
| Worker | 共享角色，每次执行新建 Session，按探索与意图组成 expN-worker-iM。有存储时恢复，活动另绑节点号，退出返回终止原因、写入统计和错误。[A/agent/worker.go:136-138](../../../../../../ARTEX/agent/worker.go#L136-L138)、[A/agent/worker.go:830-920](../../../../../../ARTEX/agent/worker.go#L830-L920)、[A/agent/worker.go:938-991](../../../../../../ARTEX/agent/worker.go#L938-L991) | 工作协程名称、意图 ID 和 Session 实例不同。不能用工作协程作为业务历史归属 |
| Main | Server 按任务管理忙碌和取消。每次 Chat 新建实例，按探索及分段使用原始或带序号的标识，有存储才恢复。[A/server/server.go:5158-5215](../../../../../../ARTEX/server/server.go#L5158-L5215)、[A/agent/mainagent.go:181-247](../../../../../../ARTEX/agent/mainagent.go#L181-L247) | 主会话分段行只记录分段身份，聊天占用在内存，历史另存。[A/db/exploration.go:2589-2604](../../../../../../ARTEX/db/exploration.go#L2589-L2604)、[A/db/exploration.go:2624-2631](../../../../../../ARTEX/db/exploration.go#L2624-L2631) |

## 8. 对 PENTORA 的设计输入

| 保留 | 简化或改变 | 延期 |
|---|---|---|
| 会话与客户端分离，显式历史归属，模型输入按次构建，调用结果与业务验收分开 | 为成功回合设单一历史提交点，按一次请求一次计量。摘要只作临时投影，采用可复现的长度限制。模板版本固定，错误直接报告 | 持久长期记忆、模型摘要、动态模板后台、图压缩、自动续轮、真实工具调度和自主规划 |

上述选择是对照源码后的建议。未通过实测证明 ARTEX 发生文件丢失、并发覆盖或计量偏差，也没有验证任何实际模型窗口。具体的归属键、恢复失败处理、并发验证和阶段门槛见[公共组件架构设计](PENTORA%20Agent%20Core%20公共组件架构设计.md)。

