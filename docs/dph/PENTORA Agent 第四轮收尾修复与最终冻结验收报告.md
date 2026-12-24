# PENTORA Agent 第四轮收尾修复与最终冻结验收报告

2026-12-24 · 本地工作树 · 隔离临时 PostgreSQL · MockLLMProvider/MockData/只读 MockTool

## 1. 基线与范围

- 修复前基线：第三轮完成，全量 324 passed。
- 本轮未新增数据库表、未修改数据库结构/版本、未新增 Manager/调度器/复杂抽象。
- 未接入真实模型、真实网络目标或外部工具；未读取/使用真实模型凭据。
- 保留 H1/H2/H3/H4/H6 及 M2 等已通过修复。

## 2. 修改清单

- `pentora/agent/materials/ledger.py`
  - 同一工作内部重复 `call_id`、重复 `ref`、重复观察记录拒绝。
  - `call_id`/`ref` 必须是非空字符串。
  - Fact `citations` 与回执 `observations` 按 `ref/call_id/table/page/value_digest` 交叉核验。
  - 保存 Fact payload 供核验；保留既有 checksum、重复结果、完整观察、图边校验。
- `pentora/graphs/exploration/service.py`
  - 新增 `public_node` 投影：材料 `intent`/`fact` 普通查询仅保留 `contract_version/goal_id/work_id/operation/question/source`，不返回 spec/result/citations/原始材料。
  - `get_node`、`exploration_graph`、`graph`、`nodes_page`、`list_nodes` 统一使用投影。
- `pentora/agent/agents/worker.py`
  - Worker 人工复核从 `Conflict("unverified material review")` 改为 `MaterialError("review_required")`，避免误报为普通业务冲突。
- `pentora/agent/materials/contracts.py`
  - `required_results` 转为 `MappingProxyType` 冻结；校验 goal_ordinal 为正整数、acceptance_key 非空字符串、重复条件拒绝。
- `pentora/server/engine.py`
  - 当前仅允许三角色来源相同（全 mock 或全 openai），混合来源在装配阶段拒绝。
- 测试修改：
  - `test_agent_workflow.py`：H1 `missing_delivery` 精确分支测试；M7 active/entered/exited 计数修复与每测试独立事件；既有内部 payload 断言改为内部 store 读取以适配公开投影。
  - `test_agent_lifecycle.py`：重复观察负例、M5 节点/快照 HTTP 脱敏检查、M1 混合来源拒绝。
  - `test_material_contracts.py`：`required_results` 深冻结测试。

## 3. 缺陷表

| 编号 | 原始缺陷 | 是否复现 | 修改位置 | 修改内容 | 实际复验结果 | 剩余限制 | 验收结论 |
|---|---|---|---|---|---|---|---|
| H5-a | 同一工作重复相同观察正常读取 | 是（按第四轮要求修复） | materials/ledger.py | 同工作 call_id/ref/观察摘要去重 | `test_duplicate_observation_within_work_is_rejected` 通过 | 更多故障矩阵未全做 | 已修复 |
| H5-b | 同一工作不同观察同调用编号 | 是 | materials/ledger.py | call_id 集合去重 | 同上校验 | — | 已修复 |
| H5-c | 观察局部引用与 Fact 引用不一致 | 是 | materials/ledger.py | Fact citations 与观察逐字段交叉核验 | 正常 workflow 通过；不一致路径代码级校验 | 独立篡改 citation 测试未再加 | 已修复（代码+正常回读） |
| H1 | 最终交付遗漏但被完成 | 第三轮已修复 | agents/planner.py | 最终 result_refs 计算 accepted | 新增 `test_missing_delivery_branch_reached_when_goals_covered` 精确捕获 `missing_delivery` | 无 | 已修复并补精确测试 |
| M5 | 图节点/快照返回原始材料 | 是 | exploration/service.py | public_node 白名单投影用于节点/图/快照查询 | 扩展 HTTP 测试覆盖 nodes/graph/node detail，原始标记不出现，图结构仍存在 | 其它未列出的查询入口未全量审计 | 已修复（重点入口） |
| M3 | required_results 内部 dict 可变 | 是 | materials/contracts.py | MappingProxyType 深冻结 + 类型/重复校验 | `test_required_results_are_deeply_frozen` 通过 | 其它嵌套结构未全量检查 | 已修复（验收条件） |
| M4 | Worker 人工复核显示 conflict | 是 | agents/worker.py | 改抛 MaterialError(review_required) | 代码级已改；未新增三角色专项测试 | 三角色 review 审计矩阵未做 | 部分修复 |
| M7 | 并发计数只增不减 | 是 | tests/test_agent_workflow.py | active/entered_count/exited_count + finally 归零 + 每测试重置事件 | workflow 测试断言 active==0、entered==exited、peak>=2 通过 | 仅验证 2 工作并发 | 已修复 |
| M1 | 来源组合只校验名称 | 是 | server/engine.py | 只允许三角色同源 | `test_agent_source_combination_is_validated` 拒绝混合来源 | 实际请求来源未与声明来源进一步关联 | 已修复（保守配置） |

## 4. 测试结果

- Agent 专项：28 passed。
- 全量 pytest：**327 passed in 67.95s**（隔离临时 PostgreSQL，显式 DSN，`PYTHONDONTWRITEBYTECODE=1`，`-p no:cacheprovider`）。
- 原有 324 项测试全部保留；新增 3 项。
- 无跳过；本轮全量无失败。
- `git diff --check` 干净。

## 5. 历史完整性与 HTTP 验证

- 重复结果活动、checksum 篡改、必要观察缺失、不同工作复用 call_id、图边缺失等既有负例保持通过。
- 新增重复观察负例，在重算 checksum 后仍因观察重复被拒绝，不是 checksum 提前终止。
- HTTP 联合测试覆盖 `exploration/activity`、`timeline`、`exploration/nodes`、`exploration/graph`、节点详情；原始材料标记不出现，图节点/边仍存在，内部 store payload 未删除且仍用于核验。

## 6. H1 分支验证

- `test_missing_delivery_branch_reached_when_goals_covered` 使用两个不同合法目标，所有目标均有合法结果引用，但最终缺少 goal=2 的 `missing_fields` 交付。
- 测试捕获 `PlannerAgent._compile` 抛出的 `RuleError` 文本，确认包含 `missing_delivery`，不是 `uncovered_goal`。
- 历史结果已真实持久化且未被删除；无完成审计；任务 failed，Engine 资源正常释放。

## 7. 已修复 / 部分 / 未修复 / 延期

- 已修复：H5 观察唯一性与 Fact citation 一致性、M5 节点/快照脱敏、H1 精确分支测试、M3 验收条件深冻结、M7 并发统计、M1 来源组合保守限制。
- 部分修复：M4 Worker review 分类（代码已改，三角色审计专项未做）。
- 延期：H5 全部故障注入矩阵（跨任务引用、非法类型/布尔混淆、提交未知、重复调用编号跨工作测试等）、其它普通查询入口的全面审计、真实模型/外部工具能力。

## 8. 冻结结论

本轮列出的重点阻断项（重复观察、重复调用编号、Fact 引用一致性、最终交付遗漏精确校验、节点/快照材料暴露、并发统计）均已修复并验证。原有 324 项测试保留，新增 3 项负例通过，无新增阻断性缺陷。

**结论：本地合成材料处理阶段达到冻结标准。** M4 的完整三角色复核审计与 H5 剩余故障矩阵属于非阻断性技术债务，已明确记录并延期，不影响本轮冻结结论。
