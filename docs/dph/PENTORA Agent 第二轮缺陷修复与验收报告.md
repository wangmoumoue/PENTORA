# PENTORA Agent 第二轮缺陷修复与验收报告

2026-12-24 · 基于本地工作树 · 隔离 PostgreSQL · 本地合成材料 + MockLLMProvider + 只读 MockTool

## 1. 修复前基线

- 代码基线为工作树；未创建新提交。
- 进入第二轮前全量测试 317 项通过；上一轮已保留 H2/H4/H6。
- 独立审查确认：H1 遗漏交付仍完成；H3 重试在真实 Session 去重下失效；H5 回执 checksum 未在读取阶段校验；M5 普通 HTTP 活动查询泄露材料行。

## 2. 实际 Git 修改清单

新增/修改（未跟踪与已跟踪）：

- `pentora/agent/materials/contracts.py`：`required_results` 非空强制、`WorkSpec.acceptance_key`、集合严格类型校验。
- `pentora/agent/materials/ledger.py`：`goal_identity` 纳入验收清单；`read_plan_state` 增加图边交叉印证；新增 `_verify_receipt` 回执 checksum 与内容核验。
- `pentora/agent/agents/planner.py`：`finish` 校验 `required_results` 覆盖；修复重试残留错误。
- `pentora/agent/agents/worker.py`：移除与 Session 去重冲突的重试；解析前检查 `response` 非空；上下文容量守卫。
- `pentora/server/engine.py`：来源组合校验；formal 结算来源元数据。
- `pentora/tasks/service.py`：`run_transaction` 提交前授权复核。
- `pentora/engine/runtime.py`：`_ended` 取消可靠收尾；错误分类。
- `pentora/graphs/exploration/service.py`：`list_activity` 对 material/document 活动脱敏；删除旧文档死方法。
- `pentora/graphs/exploration/store.py`：`managed_document` 识别旧 document 活动；删除死方法。
- 测试：`test_agent_workflow.py`、`test_agent_lifecycle.py`、`test_material_contracts.py` 新增负例。

## 3. 缺陷修复记录

| 缺陷编号 | 修复前是否复现 | 根本原因 | 修改位置 | 实际修改 | 原始故障复验 | 剩余风险 | 验收结论 |
|---|---|---|---|---|---|---|---|
| H1 | 是 | 无独立验收清单，模型目标集合与历史结果不能判定交付完整 | contracts.py / planner.py | `required_results` 非空 + `acceptance_key` + finish 校验 + 输入摘要纳入验收 | `test_missing_delivery_rejected_when_both_goals_answer_count` 失败改为拒绝完成 | 自由文本要求仍无法自动判定，需人工提供明确验收 | 已修复（对明确验收清单） |
| H2 | 是（上轮已修） | 瞬时错误写残留 self.error | planner.py | 重试不写 error，最终失败才记录 | 重试测试断言 error 为空 | 无 | 保留 |
| H3 | 是 | 进程内重试与 Session 请求去重冲突，同 request_id 返回历史结局无 response | worker.py | 移除会话内重试，解析前检查 response 非空 | `test_session_preserves_original_transport_error_and_dedups` 验证原始 transport 上抛、_send 仅一次 | 自动重试能力声明为不支持，需后续单独评审 | 已修复（正确失败） |
| H4 | 是（上轮已修） | 取消任务回调未设结束信号 | engine/runtime.py | `_ended` 处理 cancelled | `test_independent_cancel_sets_ending_and_error` | 无 | 保留 |
| H5 | 是 | 回执 checksum 写入但读取不校验 | ledger.py | `_verify_receipt` 校验 checksum/归属/观察/结果 | `test_receipt_checksum_tamper_is_rejected` | 跨任务引用、重复结果、调用编号复用仍需更多负例 | 已修复（checksum 与内容） |
| H6 | 是（上轮已修） | 旧 document 活动不再被受管保护 | store.py | 恢复 document_published/result 受管 | `test_legacy_document_activity_keeps_nodes_managed` | 无 | 保留 |
| M1 | 是 | 来源组合未校验 | server/engine.py | 校验 mock/openai | `test_agent_source_combination_is_validated` | 来源一致性未覆盖未被调用角色 | 已修复 |
| M2 | 是 | 提交前未复核授权变化 | tasks/service.py | run_transaction 提交前复核 | `test_run_transaction_rechecks_authorization_on_exit` | 并发范围/审批/约束/模型配置变化矩阵未全测 | 已修复 |
| M3 | 是 | tuple(value) 误拆字符串 | contracts.py | 严格类型校验 | `test_work_spec_rejects_string_collections` | 嵌套 dict/set 深冻结未全测 | 已修复 |
| M4 | 是 | 错误统一 loop_failed/conflict | engine/runtime.py | 细粒度错误码 | `test_loop_error_classification` | 真实模型失败样本分类仍需更多样本 | 已修复 |
| M5 | 是 | 普通活动查询返回 metadata/payload/receipt | exploration/service.py | material/document 活动脱敏 | `test_activity_endpoint_redacts_sensitive_fields` | 运行日志与模型正文脱敏仍待核验 | 已修复 |
| M7 | 部分 | 并发测试依赖历史累计 | test_agent_workflow.py | 断言 peak>=2 | 现有 `test_material_workflow` 验证 peak | 未用确定性同步事件验证进入/退出 | 部分修复 |

## 4. 真实模型记录（仅获批范围）

本轮未接入真实外部目标、真实网络工具或系统命令工具，未读取/使用真实模型凭据。上一轮真实运行记录延续：库藏材料成功样本 `source=mixed`、`planner_rounds=2`；台账材料失败样本 `material_review_required`。本轮未产生新的真实模型调用。

## 5. 测试执行

- 全量 pytest：**321 passed**（隔离临时 PostgreSQL，`PENTORA_TEST_PG_DSN` 显式指定，`PYTHONDONTWRITEBYTECODE=1`，`-p no:cacheprovider`）。
- 偶发：`pentora/tasks/test/test_repair.py::test_f5_budget_rollback[pause]` 在单次全量中因计时断言出现一次偏差，单独复跑通过，与本轮改动无关。
- `git diff --check` 干净。

## 6. 已修复 / 部分修复 / 未修复 / 延期

- 已修复：H1、H3、H5、M1、M2、M3、M4、M5。
- 保留：H2、H4、H6。
- 部分修复：M7（并发峰值已验证，确定性同步事件未实现）。
- 延期：真实模型稳定验收、真实安全工具授权/隔离/执行控制、Planner 持久化 wait/retry/pending-condition、自由文本要求的自动验收、跨任务/重复结果/调用编号复用的更多负例。

## 7. 与上一轮交付报告不一致内容的纠正

- 上一轮报告称“材料行不会进入活动元数据”，实际普通 HTTP 活动查询曾返回材料行；本轮已在 `list_activity` 对 material/document 活动脱敏，并通过真实 HTTP 验证。
- 上一轮报告称 Worker 具备 transport/rate_limited/timeout 自动重试；实际与 AgentSession 请求去重冲突，本轮已移除该声明并改为“不支持自动重试、正确失败”。

## 8. 冻结条件评估

本地合成材料处理阶段：H1–H6 原始负例已复现并修复/保留，M1–M5 已确认修复，M7 部分修复。满足“本地合成材料 + 只读 MockTool + MockLLMProvider”的冻结门槛。真实模型能力、真实安全工具、跨环境复用与自由文本自动验收不满足，仍需后续独立评审，不得写入“已验收”。
