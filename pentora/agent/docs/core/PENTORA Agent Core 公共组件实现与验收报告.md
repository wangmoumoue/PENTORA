# PENTORA Agent Core 公共组件实现与验收报告

2026-12-23 · 对照 [Agent Core 公共组件架构设计 v0.3](PENTORA%20Agent%20Core%20公共组件架构设计.md) · 本地合成数据阶段

## 1. 验收范围

本轮交付可独立使用的公共会话组件。一次显式提交至多读取一次受控文档样本、调用一次已有 MockLLMProvider、提交一条最终记录。没有通过真实模型、网络工具或四类角色驱动测试。组件不导入任务管理、Engine 或图服务。没有改变数据库、已有角色夹具、Provider 或运行时装配。

## 2. 修改清单与持有关系

以下按实现和独立测试顺序排列。组件的公共导出集中在 [core/__init__.py](../../core/__init__.py)。

| 位置 | 职责与持有关系 |
|---|---|
| [models.py](../../core/models.py) | SessionScope 固定主体、任务、探索、角色、运行或分段、模板和来源。TurnInput 复制输入映射。TurnRecord 校验一条终结记录。ContextView 和 TurnResult 分别承载本次模型输入和交付结果 |
| [prompt.py](../../core/prompt.py) | 装配方创建不可变 PromptTemplate。只允许受信任的 system 或 developer 段和声明过的简单命名字段，按精确类型、单次替换和 UTF-8 上限校验 |
| [memory.py](../../core/memory.py) | ConversationMemory 由 Session 内部不可变记录元组及 history 投影实现。UsageTracker 使用 usage_tracker 归并函数，从已确认记录重算四种用量。缺失与已知零独立统计 |
| [context.py](../../core/context.py) | ContextBuilder 与 ContextCompactor 分别落为 build_context 和 compact_context。策略可共享，候选消息、摘要与诊断数据只属于本次调用 |
| [transcript.py](../../core/transcript.py) | TranscriptStore 共享根目录和容量配置，打开凭据归每个 Session 独占。对完整候选做版本核对、同目录原子替换和同步，按归属恢复 |
| [mock_tool.py](../../core/mock_tool.py) | MockTool 保存不可变文档标题样本。Permission 绑定归属、可见名称和文档。显式查询仅返回存在性和长度。调用号、开始与终结状态、耗时和错误码嵌入回合，归属和请求号由快照头及回合提供 |
| [session.py](../../core/session.py) | AgentSession 由调用方异步新建或恢复，借用同循环 MockLLMProvider，持有本实例额度、历史索引、当前任务及退出信号。关闭等待实际退出，释放文件锁并清除正文引用，Provider 由装配方关闭 |
| [test_components.py](../../tests/test_components.py)、[test_session.py](../../tests/test_session.py)、[pytest.ini](../../../../pytest.ini) | 分别测试独立组件和联合调用。加入默认收集路径，无新增依赖 |

设计中的八项职责保留为两个有独立生命周期的对象、不可变数据和普通函数。没有新增 Manager、角色基类或调度循环。

## 3. 一次回合如何完成

1. 可信调用方提供 SessionScope、匹配的模板、所属事件循环的 MockLLMProvider 和可选的 Store、工具许可。未传 Store 时显式使用内存模式。持久模式先创建空快照或独占恢复原快照。恢复检查规范编码、归属、记录连续性、重复请求、消息完整性和历史工具许可。恢复不执行工具和模型。
2. run_turn 在第一次异步等待前检查循环、状态、已提交请求号、本实例额度及历史容量。同一请求号只返回原序号、版本和结果状态，不重发或交付旧正文。不同输入不能借同号改写历史。已受理失败占用本次额度，入口拒绝不计入。
3. Session 渲染模板并按显式 MockCall 校验权限。用户原文和获准的合成投影分字段保留，发送时合成一条用户消息。已确认的成功问答才能参与下一轮。失败、取消、截断和无效结构只保留受控元数据。
4. ContextBuilder 先测量完整输入。超限后优先保证模板、本轮输入和最近的完整问答，再向前保留连续尾部。仅显式选择 mock_summary 时尝试一次旧前缀摘要。校验归属、版本、来源、精确覆盖序号、标识和容量。样本缺失、受控失败或长度不合格时使用纯裁剪。归属错误、意外异常及取消会终止本轮。
5. 复用 LLMRequest、CallContext 和 Provider.complete，沿用现有许可、截止时间、结构化校验和取消清理。Session 检查请求号、来源和停止原因。结构化结果供本轮使用，历史保存成功回复原文。
6. 提交前再次检查完整 JSON 大小。超出容量时只提交 history_full 元数据，保留已经发生的用量，不交付成功正文。提交确认后切换记录和索引。业务调用方仍须独立核实运行身份和业务记录，再决定是否写图。
7. 关闭开始后拒绝新回合。尚未发起提交的迟到回复按取消处理。已进入提交的文件工作必须等到结束，确认落盘的完整记录不会因调用者取消而删除。取消关闭等待者不取消内部清理。关闭单个 Session 不关闭共享 Provider。

### 三种容量及恢复

| 范围 | 默认及恢复行为 |
|---|---|
| 实例 | 每次打开默认受理 1 轮。Main 可用新票据、新请求号和同一合法分段恢复，重新获得本次额度。旧历史、用量及去重信息保留 |
| 持久历史 | 默认 128 条、4 MiB。预检为失败元数据与最小成功记录留空间。满额仍可读取。上层显式选择新分段后才能另存历史 |
| 单次上下文 | 默认 64 KiB，保留最近一轮，摘要最多 1 KiB。按消息正文 UTF-8 字节计量。Budget 与 token_budget 只用假计数器验证替换接口，尚未配置真实分词器 |

三轮样本由独立预期消息元组驱动。第一、二轮实际输入为 45、81 字节。重开后第三轮完整视图为 113 字节。96 字节窗口下纯裁剪为 56 字节，插入 32 字节 Mock 摘要为 88 字节。87 字节窗口下降级到 56 字节，55 字节窗口在第三次模型请求前拒绝。成功分支再恢复得到三对原文、版本 3、已知输入 50 和输出 13 Token。计量来自预置回执，不能从字节长度推导。

## 4. 专项验收证据

表中测试名称省略 test_ 前缀。验收范围为当前组件。涉及真实角色、服务事务和应用关闭的部分另列在第 6 节。

| 编号 | 主要用例 | 观察结果 |
|---|---|---|
| C01 | three_turns | 显式三轮、二轮后重开，逐消息匹配并恢复原始历史 |
| C02 | contract、exclusive_restore、worker_wrong_run_or_work、reject_invalid_dependencies_before_open | 错主体、任务、工作、运行、探索、分段、来源、模板或许可不能续用原会话 |
| C03 | exclusive_restore、parallel_sessions | 同历史第二次打开返回 busy，无关历史可同时工作 |
| C04 | context_boundaries、capacity_exact_utf8 | 中文、转义、恰满和超限按实际编码判断，保留完整消息对 |
| C05 | summary、three_turns、summary_interruption | 摘要不可用时降级，恢复大窗口仍有原文 |
| C06 | write_fault、fault_blocks_writes、session_storage_failure_before_replace | 临时文件失败、替换前失败、替换后确认丢失和目录同步失败分别验证，无二次计量 |
| C07 | invalid_history、exclusive_restore | 缺失、截断、错版本、序号空洞、重复号、符号链接和超限拒绝，锁可再次取得 |
| C08 | parallel_sessions、shared_provider_limit | 同实例拒绝并发，独立实例可逆序返回，共享单许可时第二个发送受限 |
| C09 | history_usage、non_success、cancel_provider_and_close | 已知零、缺失、模型失败、截断、结构错误和取消按尝试独立计量 |
| C10 | cancel_provider_and_close、cancel_disk、waiter_timeout_and_duplicates、close_while_in_provider | 外层等待超时不取消在途工作，文件操作实际结束前保持独占，重复关闭安全 |
| C11 | template、tools、non_success、three_turns | 非法模板、未知工具、重复目录、错样本类型、越权查询和恢复许可撤销被拒绝。工具成功与模型失败可分别观察 |
| C12 | business_failure_no_replay | **仅验证组件边界**。模拟上层拒绝错误任务结果，恢复不会再次交付该结果。未连接图事务 |
| C13 | loop_and_repeated_close、cancel_disk、cancel_provider_and_close | 跨循环拒绝、打开期间取消、重复开关和借用 Provider 继续可用 |
| C14 | contract、non_success、exclusive_restore | 合成敏感标记不出现在受测异常、状态、日志和失败快照，数据文件为 0600 |
| C15 | main_reopen_and_limit、three_turns | 实例额度与历史解耦，重开可续聊，重复编号不消耗新轮数 |
| C16 | main_reopen_and_limit | 一次成功和一次失败占满两条，恢复只读，新段写入不改变旧文件 |
| C17 | capacity、capacity_exact_utf8 | 恰满、少一字节、预检拒绝及回复后超限均覆盖，无半轮正文 |
| C18 | summary | 旧前缀跳过失败记录，错来源、错归属、错版本、覆盖重叠中止，标识和长度异常降级 |
| C19 | three_turns、context_boundaries | 比对完整、裁剪、摘要、降级及必需段过大的独立分支 |
| C20 | token_budget | 假窗口 100、预留 20 和固定开销及余量各 5 得到 70，71 触发裁剪。提高输出预留后剩 60 |
| C21 | cancel_disk、fault_blocks_writes、non_success、main_reopen_and_limit | 取消和提交先后次序受控，重复确认不重发，未确认失败阻止本实例继续写入 |
| C22 | summary_interruption | 取消和意外异常不发送模型请求，清理后可以用新编号继续，受控故障可以降级 |

## 5. 实际运行结果与修正

使用 Python 3.12.3 和现有虚拟环境。专项用例使用临时私有目录和本地 MockScript，事件及线程屏障决定先后次序，超时仅用于防止测试挂起。全量回归通过 pgserver 自带的 PostgreSQL 16.2 创建临时簇，只启用私有 Unix 套接字。通过 PENTORA_TEST_PG_DSN 交给项目原夹具创建隔离测试数据库。执行结束后停止实例并清理临时目录。没有使用工作库。

| 执行 | 结果 |
|---|---|
| 按顺序独立运行数据契约、模板、历史与计量、上下文、存储、工具 | 首批分别通过 1、1、1、3、6、1 项，之后补充边界用例 |
| 首轮完整回归 | 290 通过，47.33 秒。此后继续补测并收紧恢复校验 |
| 最终专项，PYTHONASYNCIODEBUG=1 python -m pytest -q pentora/agent/tests -W error --tb=short | **43 通过，1.60 秒** |
| 最终全量，python -m pytest -q --tb=short | **299 通过，47.62 秒**，包含 43 项专项测试及原有 256 项，不重复相加 |

**实现过程中的修正**

- 替换成功但目录同步持续失败时，单纯读到新文件不足以解除不确定状态。恢复时增加重新同步，故障持续时返回 commit_unknown。故障注入用例先断言拒绝恢复，再解除注入，验证仅恢复一次。替换前失败则保留旧历史和本实例未确认用量。
- 收紧回合结果码和工具审计字段的组合校验，防止将未定义结果当成可恢复记录。相应失败夹具使用受控的 turn_failed。受控摘要不可用与未预期异常分开测试。
- 在预检时纳入工具投影、审计及失败回执的空间。精确编码复检覆盖转义和多字节输入。提交成功后即使外部等待者取消，也保留已确认记录。

## 6. 限制与后续联调

1. **可信装配边界。** 只接收已有 MockLLMProvider 和本地固定样本。调用方负责提供合法主体、运行归属、模板变量、结构类型及获准保存的合成正文。没有实现用户认证、授权实时刷新或敏感内容识别。不能将真实会话正文放入本阶段存储。
2. **存储边界。** 依赖本地 POSIX 文件锁、同目录原子替换和目录同步。私有目录 0700、快照与锁文件 0600。文件是明文，独立锁文件可保留，关闭时释放描述符。整份快照重写适合短历史。没有加密、跨主机协调、自动归档、灾难恢复或数据库级联。未模拟机器断电。进程崩溃前未确认的请求不保证恰好执行一次。
3. **计量与上下文。** 精确 Token 计数、供应商窗口适配和真实摘要均延期。Mock 摘要只识别预定义问答，不能认定为业务证据。临时模式没有磁盘容量及恢复保证。不同 Session 共用 Provider 时仍需分配在途唯一请求号。
4. **角色及运行时。** 下一阶段由 Main 负责票据占用、旧票据隔离、权限复核和分段切换。由 EngineRuntime 负责运行准入、暂停、旧运行隔离和应用关闭顺序。各循环独立装配并释放自己的 Provider。本轮验证了 Session 层的等待、关闭、恢复和归属规则，没有改动现有角色调用链。
5. **业务事务。** 后续以独立隔离库验证角色拿到完整回执后，业务服务拒绝旧运行或图事务回滚时的查询及幂等处理。会话文件提交和业务提交互相独立。当前 C12 的模拟拒绝及原模块回归不能证明新组件与真实业务事务已联合验收。

**结论**　v0.3 所列本地合成数据组件范围通过，可进入公共接口人工评审及后续角色联调。建议冻结显式提交、历史投影、回合确认和资源所有权约定。应用级装配、跨模块事务与真实模型能力仍需单独验收。
