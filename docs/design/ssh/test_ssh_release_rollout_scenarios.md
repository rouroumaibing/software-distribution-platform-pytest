# test_ssh_release_rollout_scenarios — Release Rollout 场景验收

用例文件：`TestCase/ssh/test_ssh_release_rollout_scenarios.py`
探索真源：`docs/automation/release-rollout-exploration.md`（契约逐段 + C 类探针 + D 类假设）

## 被转译场景

| shell 脚本 | 用例 | 断言组 |
| --- | --- | --- |
| `e2e-canary.sh`（9 组） | `test_canary_rollout_dual_version_traffic_at_50_window_and_full_occupancy_at_100` | 50% 窗口双版本副本收敛（≥2 且 ready==spec）+ 双版本真实流量（40 采样，各 ≥10 命中）+ run Succeeded + 终态 weight=100 + canary 占满；权重回流 informational |
| `e2e-example-release.sh` | `test_example_release_rollout_fills_canary_and_drains_stable_at_weight_100` | fresh workload 由 controller 现建 + run Succeeded + weight=100 + canary 占满 4 副本 + stable 归零 |

## 分层设计

- **API 编排走本机隧道**（`rollout_hub_client` fixture：ApiTunnel + HubClient，与 api 套件同一契约通道）；**kubectl 只走 `deploy_ssh_executor`**（唯一集群路径）。
- **共享 helper 单文件承载**（铁律 5）：reset_workload / prewarm_sample_pod / sample_dual_traffic / rollout_state / get_cr_name / wait_run_terminal / _build_release_tree。
- **复位双保险**：`workload_baseline` fixture 测试前后各复位一次（删同 workloadRef rollout + scale 基线）——遗留 rollout 的 controller 会与新 rollout 互踩副本数（shell 注释自证），尾清理消除跨轮抖动源。

## 与 shell 的实现差异（不弱化断言）

| 差异 | 理由 |
| --- | --- |
| 采样 pod 预热失败不计 FAIL | 预热是优化手段不是契约；真实契约=双版本流量命中数，由采样断言直接守护 |
| 采样 debug 信息（svc 存在性 / exec stderr / stdout 长度） | shell EXECDbg 等价物；`-s` 静默 curl 使拒连/DNS 失败不可归因，已改 `-sS` + FQDN |
| crName 轮询 30s 且失败带 run phase | 重部署后 runner WS 重连秒级延迟；区分「派发延迟」与「run 提前终态」 |

## 落地过程中修复的环境/部署真源缺陷（各自有 commit）

1. **`rollout.imagePullSecret` 未随部署传递**（fd2f228）→ SWR 401；部署用例现注入 `rollout.imagePullSecret=sdp-registry-auth` 并把平台 ns 收敛的凭据复制进 sdp-run（动态 ns 无法靠 default SA patch）。
2. **`rollout.serviceTargetPort` 未随部署传递**（e92fa31）→ svc targetPort 兜底 8080，nginx(80) 拒连（连接拒绝 1ms 实证）；部署用例现显式 `--set rollout.serviceTargetPort=80`。
3. **realm admin 密码重部署即漂移**（85c4c51/1f92050）→ `--import-realm` 对存量 realm skip + KC 引导口令重启不更新；部署用例收敛后自动对齐（A-realm-pw 断言 verify-login 200）。

## 已知开放项（不影响本用例 gate）

- 权重快照回流（runner→hub canary CurrentWeight）未接线：informational 打印，接线后自动升硬断言。
- WS 亲和（B 类开放项）：本套件实测 runner 重连后派发正常；若未来出现 run 卡 Pending + `dispatch_jobs` pending 堆积，先查 runner WS 是否已重连（`kubectl logs deploy/runner | grep connector`）。

## 复核

```bash
SDP_E2E_API_TUNNEL=1 .venv/bin/python scripts/run_pytest.py \
  TestCase/ssh/test_ssh_release_rollout_scenarios.py -q
```
