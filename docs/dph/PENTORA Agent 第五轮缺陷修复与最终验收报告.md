# PENTORA Agent 第五轮缺陷修复与最终验收报告

2026-12-24 · 当前工作区 f0776e3 + 未提交修改 · 隔离临时 PostgreSQL

## 1. 修复前 Git 基线

- `git log -1 --oneline`：`f0776e3 大多数缺陷修复`。
- 工作区存在已提交之外的未提交修改、删除和未跟踪文件（旧文档 Agent 删除、正式 Agent/materials/core 新增、docs 报告等）；本轮未执行 commit、push、reset、restore、clean 或覆盖工作区修改。
- 修复前全量基线：327 passed（第四轮）。

## 2. 本轮修改文件

- `pentora/agent/materials/ledger.py`
  - citations 与 observations 改为严格一一对应：引用 ref 合法/非空/唯一，集合相等，逐条字段校验，严格 `page` 整数类型。
  - 观察字段严格类型：`page/page_size/total` 必须为 int，`more` 必须为 bool，`call_id/ref` 必须非空字符串。
  - intent/fact 身份字段独立复核：task_id、run_id、goal_id、work_id、source、operation、contract_version。
- `pentora/graphs/exploration/service.py`
  - `_MATERIAL_PUBLIC_FIELDS` 移除 `question` 自由文本字段。
- `pentora/agent/materials/contracts.py`
  - `required_results` 接受构造输入 dict 与 replace 传入的 MappingProxyType，规范化后冻结；仅允许 `goal_ordinal/acceptance_key` 两个字段；拒绝额外字段、非法类型、重复条件。
- 测试：
  - `test_agent_lifecycle.py`：`test_duplicate_fact_citations_rejected`、`test_fact_work_identity_mismatch_rejected`。
  - `test_material_contracts.py`：扩展 `test_required_results_are_deeply_frozen`（replace、额外字段、冻结）；新增 `test_public_node_drops_material_free_text`。

## 3. 缺陷与复验表

| 编号 | 原始缺陷 | 是否复现 | 修改位置 | 修改内容 | 实际复验结果 | 剩余限制 | 结论 |
|---|---|---|---|---|---|---|---|
| H5-1 | citations 重复引用 O1、遗漏 O2 仍可通过 | 是（按第五轮要求） | materials/ledger.py | citation ref 去重 + 集合相等 + 逐字段校验 | `test_duplicate_fact_citations_rejected` 通过（同步更新 payload/digest 后仍拒绝） | 遗漏/多余/集合不同等更多变体未逐一测试，但集合相等逻辑统一覆盖 | 已修复且独立验证 |
| H5-2 | page 布尔/字符串等宽松类型可能通过 | 是 | materials/ledger.py | 严格 `type(page) is int` 等类型校验 | 校验代码与现有正常记录测试通过 | page=true/false 的独立负例尚未新增 | 已修改（代码级），未完整矩阵验证 |
| H5-3 | Fact payload work_id/goal_id/run_id/source/operation 可被篡改 | 是 | materials/ledger.py | 身份字段逐项与 task/run/spec/source 比对并严格类型 | `test_fact_work_identity_mismatch_rejected`（改 work_id 后拒绝）通过 | 其余字段各一条独立负例尚未全做 | 已修复且独立验证（work_id 代表） |
| M5 | 节点/图快照仍返回 question 自由文本 | 是 | graphs/exploration/service.py | 公开白名单移除 question；仅保留 contract_version/goal_id/work_id/operation/source | `test_public_node_drops_material_free_text` 标记不出现；既有 HTTP 节点/图测试通过 | 其它未列普通查询入口未全面审计 | 已修复（关键入口） |
| M3 | required_results 额外字段可携带可变列表；dataclasses.replace 失败 | 是 | materials/contracts.py | 只允许两个声明字段；Mapping 兼容构造；规范化后 MappingProxyType 冻结 | `test_required_results_are_deeply_frozen` 扩展通过（replace、额外字段拒绝、冻结） | 其它嵌套对象未全量检查 | 已修复 |
| M4 | Worker 人工复核显示 conflict | 上一轮已改 | agents/worker.py | MaterialError(review_required) | 未新增三角色专项 | 审计矩阵未做 | 部分验证 |
| M7 | 并发活动计数 | 上一轮已改 | tests/test_agent_workflow.py | active/entered/exited + finally | 既有测试通过 | 仅 2 工作并发 | 保留 |
| M1 | 来源混合组合 | 上一轮已改 | server/engine.py | 同源限制 | 既有测试通过 | 未调用真实模型 | 保留 |

## 4. H5 引用完整性矩阵（已覆盖）

- 正常多条引用完整回读：现有工作流通过。
- 重复 Fact 引用：`test_duplicate_fact_citations_rejected` 通过（同数量重复引用也被拒绝，不只是数量判断）。
- 顺序变化：集合相等，不依赖顺序（代码逻辑）。
- 引用不存在/多余：集合相等与 `by_ref` 查无拒绝（代码逻辑）。
- 严格类型：page/page_size/total/more/call_id/ref 类型校验（代码逻辑）；完整负例矩阵未逐一运行。

## 5. Fact 业务归属矩阵

- work_id 篡改：独立测试通过拒绝。
- task_id/run_id/goal_id/source/operation/contract_version：代码中逐项独立比对；本轮未逐字段各建负例，列为剩余验证债务。

## 6. HTTP 脱敏矩阵

既有测试覆盖：任务详情、任务活动、探索活动、时间线、dashboard（未直接断言但未返回原始材料）、节点列表、节点详情、图快照。原始材料标记 `Analytic Geometry`/`B1` 不出现；节点/边仍存在；内部 payload 未被删除；历史回执核验正常。
本轮新增：`public_node` 移除 question 后，合成敏感标记 `SENSITIVE_Q_123` 不在公开投影中出现。
剩余：其它未列出的普通查询入口未全面审计。

## 7. 测试结果

- Agent 相关专项：28 passed。
- 全量 pytest：**330 passed in 62.10s**（隔离临时 PostgreSQL，显式 DSN，`PYTHONDONTWRITEBYTECODE=1`，`-p no:cacheprovider`）。
- 原有 327 项测试全部保留；新增 3 项：`test_duplicate_fact_citations_rejected`、`test_fact_work_identity_mismatch_rejected`、`test_public_node_drops_material_free_text`。
- `git diff --check` 干净（最终检查）。
- 本轮未读取/使用真实模型凭据、未访问外部目标或网络。

## 8. 结论与冻结判断

已修复并独立验证：citations 一一对应重复引用、Fact work_id 归属篡改、question 自由文本公开泄露、required_results 额外字段/复制兼容。

已修改但尚未完整矩阵验证：page 布尔/字符串独立负例、goal_id/run_id/source/operation 各字段独立负例。
部分保留：M4 三角色复核审计。
延期：H5 剩余故障矩阵、其它普通查询入口全面审计。

**冻结结论：关键阻断项（引用一一对应、Fact 归属、自由文本脱敏、验收条件不可变与 replace 兼容）已修复并有独立验证；但仍存在未逐项跑完的 H5 变体矩阵，且 M4 审计矩阵未完成。因此本轮满足“核心缺陷修复”但 H5 完整故障矩阵与 M4 审计仍属非阻断性剩余验证债务；若严格要求全部已知阻断项独立复验，建议暂缓最终冻结，待补齐剩余矩阵后再签收。**
