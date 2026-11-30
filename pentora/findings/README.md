# Findings 模块

```
pentora/findings/
├── schema.py     # findings / finding_traffic_bindings / finding_retests
├── models.py     # Finding、验证、证据绑定、复测请求模型
├── service.py    # Finding 生命周期和证据/复测操作
└── routes.py     # /api/tasks/{task_id}/findings
```

## 状态

- `status`：`pending`、`in_progress`、`unconfirmed`、`confirmed`、`resolved`、`fixed`、`false_positive`、`ignored`、`duplicate`、`risk_accepted`
- `verification_status`：`unverified`、`verified`、`inconclusive`、`false_positive`、`blocked`
- Finding 节点状态：`candidate`、`unconfirmed`、`confirmed`、`dismissed`

工具产生的候选发现默认为 `status='unconfirmed'`、`verification_status='unverified'`，不会自动视为已确认漏洞。

## 安全工具写回

`web_security_headers`、`lab_vulnerability_case` 的结果由 `tools/pipeline.py` 写回：

1. 创建 Fact 节点和资产锚点；
2. 创建 `finding` 节点（初始 `candidate`）；
3. 写入 `findings` 行；
4. 建立 `fact --proves--> finding` 和 `intent --yields--> finding`；
5. 写入 `finding_candidate` Activity 和 `tool_usage` 原始结果。

`lab_vulnerability_case` 只允许在 `lab*` 或隔离网络环境执行。
