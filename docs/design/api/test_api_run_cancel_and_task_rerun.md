# test_api_run_cancel_and_task_rerun.py 设计文档

## 定位

`env/test/e2e-cancel-rerun.sh` 的 API 层转译（11 项 PASS 断言 → 4 个意图化用例），
归层 `TestCase/api`（纯 HTTP 契约，无需节点 kubectl）。前置依赖同 smoke 套件：
`TestCase/api/conftest.py` 的跳板机 SSH direct-tcpip 隧道（`SDP_E2E_API_TUNNEL=1`）。

## 用例与契约映射

| 用例 | shell 场景段 | 断言 |
| --- | --- | --- |
| `test_running_run_cancels_to_cancelled_and_rejects_second_cancel_with_409` | A) 取消运行 | Running 窗口内 cancel→200；相位到 Cancelled；终态重复取消→409 |
| `test_cancelled_run_tasks_no_longer_report_running_phase` | A) 取消运行 | 取消后 run tasks 的 phase 均非 Running（在途 TaskRun 已清理） |
| `test_failed_run_task_rerun_starts_new_attempt` | B) 单任务重跑 | 必败 run 到 Failed；rerun→200；出现新尝试（相位离开 Failed 或 completionTime 被清/变化） |
| `test_rerun_unknown_task_name_is_rejected` | B) 单任务重跑 | 未知任务名 rerun 非 200（幽灵路径拒绝） |

fixture 链与 smoke 套件同构：module 级 org→tree→svc→comp→target(online)→env，
两条 build 流水线（`sleep 600` 长任务给取消留 Running 窗口；`sleep 4; exit 1`
必败任务给重跑提供 Failed 态），自造自清理。

## 2026-12-09 环境实证补充的两层语义

### 1) 503 = ErrRunnerOffline（多副本路由态，可重试）

hub 多副本下 runner WebSocket 连接是 per-pod registry（`gateway.HasLocalConn`），
控制命令（cancel/rerun/approve/rollout control）经 LB 落到无连接副本时，
`gateway.ErrNoRunner` 在修复前被 `fmt.Errorf(%w)` 包住 → `AbortWithError`
type-assert 不识别 → 裸 500（实测对同一 run cancel 连续 `[500,500,500,500,500,200]`）。

修复（hub 仓 `internal/run/service/run_control.go`）：新增编码错误
`ErrRunnerOffline`（KindRun seq 3，**503** + 可重试 reasons），四条命令路径的
`ErrNoRunner` 统一映射；`run_control_test.go` 契约断言同步更新。

测试侧：`_dispatch_control_command` 对 503 退避重试（≤8 次）后断言最终 200——
命令在轮询路由下必然命中持有 WS 的副本，属可重试态；不降级 cancel/rerun 契约
本身。**真正的修复（WS 亲和/跨副本投递）属协调框架待定项，B 类上报。**

### 2) 403 = 权限强制上线后的历史资源语义

重部署（2026-12-09）带上权限控制强制：历史遗留 org 的 run 对 admin 无
`ActionPipelineTrigger` 绑定 → cancel 403 `insufficient permission`（只读 GET
同资源 200）。新建 org 下 creator 自动绑定，全链路不受影响。历史卡 Running
run 的清理因此不能走 API cancel——属权限模型迁移的遗留数据问题，另行处理。

## 运行

```bash
cd software-distribution-platform-pytest
SDP_E2E_API_TUNNEL=1 .venv/bin/python -m pytest TestCase/api/test_api_run_cancel_and_task_rerun.py -q
```

2026-12-09 重部署后实测：4 passed；全量回归（smoke + cancel/rerun + ops）19 passed + 1 skipped（promtool 镜像未备货，预期 SKIP）。
