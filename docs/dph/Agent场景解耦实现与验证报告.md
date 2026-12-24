> 已被 [Agent架构审查与重构交付报告](Agent架构审查与重构交付报告.md) 取代。本文保留历史记录，其中 MaterialGoalsAgent/MaterialPlannerAgent/MaterialWorkerAgent 已在后续重构中删除。

# PENTORA Agent 场景解耦实现与验证报告

- 日期：2026-12-23
- 代码基线：`9232f78` 之后的工作树，未创建新提交
- 数据库结构版本：33（36 张表、333 个字段，未新增表/字段/迁移）
- 验证环境：隔离临时 PostgreSQL 16.2、项目虚拟环境 Python 3.12

## 1. 背景与目标

本轮之前，PENTORA 的 Agent 实现仍然与“合成文档”场景高度绑定：

- `GoalsAgent` 依赖 `DocumentCase`，按中文句首和固定类别 `核对/计数/汇总` 拆分目标；
- `PlannerAgent` 依赖 `DocumentCatalog`，以 `A1/B1/S1` 枚举工作、依赖和答案；
- `WorkerAgent` 依赖 `document_records.py` 中的固定材料与答案规则；
- 材料格式、业务核验和公共 Agent 组件被放在一起，难以用同一套代码验证不同数据集。

本轮目标是在**本地合成材料处理范围**内完成解耦：

1. 把材料格式、业务核验规则和公共 Agent 组件分开；
2. 不按数据集复制整套 Agent；
3. 保留现有会话、上下文、用量、任务、并发、事务、授权和双图持久化机制；
4. 用预批准本地只读 MockTool/MockData 验证不同数据集；
5. 在获批条件下用真实 LLM 做受控验证；
6. 交付可运行代码与测试，不重复编写架构设计文档。

旧文档路径为了兼容 487 项既有回归而原样保留，新路径不与旧路径混用。

## 2. 实现方案

新增 `pentora/agent/materials/` 包，作为通用材料路径。三类 Agent 分别命名为：

- `MaterialGoalsAgent`
- `MaterialPlannerAgent`
- `MaterialWorkerAgent`

它们只理解：

- 任务原文、约束、授权别名；
- 冻结的本地 `MockData`；
- 受信任的通用操作 `read_rows / count_rows / missing_fields / compare_fields / summarize_results`。

它们不包含：

- `DocumentCase`、`DocumentCatalog`；
- `A1/B1/S1` 等固定样本编号；
- 文档标题、章节数、固定答案；
- 文件路径、SQL、可执行函数或外部资源。

### 2.1 数据契约

`MockTable` 表示一张已审核的本地表：

```python
MockTable(
    "books",
    ("id", "title", "source"),
    (
        ("B1", "Analytic Geometry", "catalogue"),
        ("B2", "Field Notes", ""),
        ("B3", "Lab Almanac", "archive"),
    ),
)
```

约束：

- 列名唯一且匹配 `[a-z][a-z0-9_]{0,31}`；
- 首列是唯一、非空的稳定记录标识；
- 值只允许 `str | int | bool | None`，禁止浮点、对象或函数。

`MockData` 是冻结快照：

```python
MockData("library", "v1", (books_table,))
```

`MockData` 只包含已经过授权过滤的数据，不包含隐藏答案、文件路径、连接或函数。`overview()` 只暴露表结构（表名、列名、行数），不暴露单元格值。

### 2.2 通用操作

`rules.py` 提供五个只读、可独立复算的操作：

| 操作 | 参数 | 独立复算结果 |
|---|---|---|
| `read_rows` | `table` | 完整行集合 |
| `count_rows` | `table` | `{count: 行数}` |
| `missing_fields` | `table`, `fields` | 每个缺失字段及其记录 |
| `compare_fields` | 左右表、左右键、左右字段 | 匹配数、不一致项、未匹配项 |
| `summarize_results` | 已确认 `result_ids` | 复制已确认结果并重算 totals |

规则只描述可验证的数据关系，不规定下一步执行什么工作、不决定任务终态，也不包含标准答案。

### 2.3 只读 MockTool

`MockTool` 每个工作创建一份：

```python
tool = MockTool(data, work_id=work_id, tables=frozenset({"books"}), page_size=2)
obs = await tool.read({"table": "books", "page": 1})
```

限制：

- 只能读取当前工作获准的表；
- 只能按页读取，不能过滤、排序或执行任意查询；
- 未批准表返回 `denied`，不存在的表返回 `missing`，非法页返回 `invalid_arguments`；
- 每次观察包含 `call_id/ref/work_id/table/page/page_size/status/columns/rows/more/total`；
- 结果摘要覆盖表、页、列、行、more、total，供提交时独立复算。

### 2.4 持久化与保护

新路径复用现有三张表：

- `exploration_nodes`：Goal / Intent / Fact；
- `exploration_edges`：spawns / derived_from / yields；
- `activity`：`material_goal`、`material_goals_initialized`、`material_plan`、`material_published`、`material_result`。

不新增表、字段、索引或迁移。

所有写入都在 `TaskService.run_transaction` 取得的任务事务内完成，并做提交后回读校验。受管节点和边通过扩展后的 `managed_document` 保护，普通接口不能改写或删除。

## 3. 关键调用链

```text
POST /api/tasks
  -> TaskRepository.create
       -> 探索 + 起始事实 + 约束 + 授权范围

POST /api/tasks/{id}/start
  -> TaskService 校验授权/预算/唯一名额，预留 run_id
  -> runtime_factory = material_workflow_factory(...)
       -> MaterialGoalsAgent
       -> MaterialPlannerAgent
       -> MaterialWorkerAgent
  -> EngineControl deferred start
  -> 提交任务事务后再开放 gate

MaterialGoalsAgent.goals
  -> 只读 goal/description/scope/constraints + data.overview
  -> 模型输出 goals/source_quote/purpose/deliverables
  -> 宿主定位原文引文、去重、限制 1..8 个目标
  -> 写 material_goal + material_goals_initialized
  -> 同一事务回读，校验一致

MaterialPlannerAgent.plan（第 1 轮）
  -> 只读材料结构与已核验结果，不含行值或工作清单
  -> 模型提出 count_rows / missing_fields / compare_fields 等工作
  -> 宿主规范化 WorkSpec，去重并校验参数
  -> 写 material_published + material_plan
  -> 返回已确认 work_ids

EngineRuntime（多个 Worker 协程并发）
  -> 每项工作独立 WorkContext + MockTool
  -> 分页读取、受控观察
  -> 从原始 MockData 独立重算 expected
  -> 通过后写 material_result + yields + Intent done
  -> 提交后只回读，不重发模型

MaterialPlannerAgent.plan（批次完成）
  -> 依据已确认结果提出 summarize_results
  -> 独立重算 totals/results
  -> 最后一轮 finish 并校验每个 Goal 均被结果覆盖

TaskService 结算任务终态并释放两层运行引用
```

## 4. 修改清单

### 4.1 新增通用材料包

- `pentora/agent/materials/__init__.py`
- `pentora/agent/materials/contracts.py`
- `pentora/agent/materials/rules.py`
- `pentora/agent/materials/tools.py`
- `pentora/agent/materials/ledger.py`
- `pentora/agent/materials/goals.py`
- `pentora/agent/materials/planner.py`
- `pentora/agent/materials/worker.py`
- `pentora/agent/materials/io.py`

### 4.2 修改现有文件

- `pentora/engine/models.py`：`Components` 增加 `checkpointed_worker`。
- `pentora/engine/runtime.py`：`checkpointed_worker` 时走 `check_with_control`，旧 `document_checkpoints` 保留。
- `pentora/graphs/exploration/store.py`：受管节点保护增加 `material_goal/material_published/material_result`。
- `pentora/graphs/exploration/service.py`：目标节点同样纳入受管写保护。
- `pentora/server/engine.py`：新增 `material_workflow_factory`。

### 4.3 新增测试

- `pentora/agent/tests/test_material_workflow.py`
- `pentora/agent/tests/test_material_contracts.py`

## 5. 验证结果

### 5.1 全量测试

使用隔离临时 PostgreSQL，关闭字节码和 pytest 缓存：

```text
492 passed in 87.56s
```

基线 487 项全部保留，本轮新增 5 项：

- 2 项端到端工作流场景（库藏清单、资产台账）；
- 3 项纯内存契约测试（工具授权、规则复算、错误拒绝）。

### 5.2 两套数据集

同一套通用 Agent 代码验证了两种不同业务：

**库藏清单**

- 统计馆藏记录数量；
- 列出缺少来源说明的记录；
- 汇总核对结果。

**资产台账**

- 统计获批服务数量；
- 核对应用登记版次与服务登记版次；
- 核对凭单登记版次与服务登记版次；
- 汇总不一致项。

更换数据集时只替换 `MaterialCase + MockData + 测试脚本`，不改动 `MaterialGoalsAgent / MaterialPlannerAgent / MaterialWorkerAgent`。

### 5.3 并发与证据

- 并发屏障观察到 `peak >= 2`，两项预定工作同时进入 Worker 会话。
- 非汇总 Fact 均保存 `citations`（`ref/call_id/table/page/value_digest`）。
- 汇总 Fact 只引用已确认结果，不伪造原始观察。
- 材料生成的 Goal/Intent/Fact 无法通过普通接口改写。

### 5.4 真实 LLM 验证

在获批本地 `.deepseek.key` 条件下，对库藏材料执行了一次真实 DeepSeek Goals 调用：

- 返回结构合法；
- 成功拆出两个目标；
- 两个 `source_quote` 均能精确定位到任务原文；
- 模型主动设置 `needs_review=true`，指出“缺失来源”判定口径未明确、且未提供行值；
- 宿主按预期拒绝自动确认并返回 `review_required`。

这验证了模型理解能力和宿主安全门的边界。本轮**未运行**真实 Planner/Worker 多轮调用，也未接入外部目标或开放工具。

## 6. 尚未解决的耦合与边界

1. 旧文档路径原样保留：`GoalsAgent/PlannerAgent/WorkerAgent`、`DocumentCase/DocumentCatalog/document_records` 仍绑定文档语义。
2. `agent/core/mock_tool.py` 的 `document_lookup` 会话通道仍为旧文档专用；新 Worker 通过 Session 外工具调用绕过该通道。
3. 通用 `MaterialPlannerAgent` 未实现 wait/retry/pending-condition 的持久化状态机；LLM 瞬时错误会走任务失败。
4. `summarize_results` 只验证被引用结果的完整性和汇总数值；自由文本解释不参与真实性判定。
5. 默认应用仍不加载任何生产 Agent；通用路径只能显式注入。
6. 通用回执仍存于 `activity` JSONB，没有独立规划账本表，长期高频重放需另行评审。
7. 真实 LLM 仅覆盖 Goals 一档；动态反馈、多轮决策、工具选择、分析质量的真实验证尚未执行。

## 7. 工作树状态

- 本轮新增文件目前是未跟踪状态。
- 未执行 `git add` / `git commit`。
- 未修改数据库结构，也未连接工作数据库。
- `git diff --check` 通过。
