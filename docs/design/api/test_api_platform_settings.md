# test_api_platform_settings.py — 平台设置 API 用例设计

## 1. 目标与范围

覆盖平台设置 KV 面（§6.3 / ui-09 附 D.1 Platform rows）的 API 契约：变更窗口与 agent-op 升级审批超时。**不含**对象存储设置（已有独立用例面与加密语义）与 run 审批超时（流水线模板级 `approval_config.timeoutSeconds`，属编排域）。

## 2. 前置条件

| 项 | 来源 | 缺失行为 |
|---|---|---|
| hub 在线且账号含 platform-admin 角色（platform 组路由） | e2e 账号矩阵 | 401/403 → 用例 FAIL（环境前提破坏，不 skip） |
| 端点已部署（hub ≥ 审批超时特性版本） | 部署链 | 404 → FAIL；旧环境跑本套件属部署欠账 |

## 3. 用例清单

| 用例 | 操作 | 断言 | 期望值来源 |
|---|---|---|---|
| `test_change_window_get_put_roundtrip_restores` | GET → 归一化（零值 `start/end=''` 按 UI 同语义补默认 `09:00/18:00`）→ PUT → GET | PUT 200；GET 与归一化值逐字段相等；finally 回写归一化值 | hub `LoadChangeWindow`/`SaveChangeWindow`。**历史行裁定**：云上存储行曾是零值形状（`start/end=''`，2026-12-10 实测），API 校验拒绝空 HH:MM 是正确设计（UI 加载时归一化、从不发空串）——roundtrip 对不可写的原值断言 200 属过度断言，已改为归一化探针 + probe 恢复（probe 与零值行行为等价：`enabled=false` 时窗口字段无运行时效果） |
| `test_change_window_put_validates_shape` | PUT `start=25:99` | 400；存储值未被改动 | hub `parseHHMM` 严格两位校验（`window.go`） |
| `test_approval_timeout_get_within_documented_bounds` | GET | `timeoutSeconds` 为 int 且 ∈ [60, 2592000] | hub `MinAgentOpApprovalTimeout`/`MaxAgentOpApprovalTimeout` |
| `test_approval_timeout_put_roundtrip_restores` | PUT 7200 → GET | PUT 200；GET 回读 7200；finally 恢复原值 | hub `SaveAgentOpApprovalTimeout` 边界内直存 |
| `test_approval_timeout_put_rejects_out_of_bounds` | PUT 59 / 0 / 2592001 | 各 400；GET 与原值相等 | hub API 边界拒绝（vs sweep 侧 clamp——手改库行不会卡死扫描，两语义分层是设计裁定） |

## 4. 环境纪律（共享环境写恢复）

每条用例**读-改-恢复**：变更前 GET 存原值，`finally` 中无条件写回——变更窗用例写回的是**归一化后的有效形状**（历史零值行经 API 不可再写入，见 §3 表内裁定），行为等价；审批超时用例写回原值。任何用例失败或中断都不遗留脏设置；套件乱序执行互不影响。审批超时保存后 ≤1 sweep tick 生效（无需重启），恢复同样即时。

## 5. 断言强度

- 状态码精确断言（200/400），无放宽；
- 回读相等断言为逐值（`==`），非包含；
- 恢复语义本身就是断言对象（被拒绝的 PUT 不得改存储）。

## 6. 变更历史

- 2026-12-10：新建，随 hub `agent_op_approval_timeout` 平台设置特性（hub 20151b1）与左栏显性化裁定（ui-11 N-37）落地；5 用例 + 读-改-恢复纪律。
