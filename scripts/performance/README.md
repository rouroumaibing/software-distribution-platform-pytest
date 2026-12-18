# PERFORMANCE — 基线度量工具（PERFORMANCE-100X §5，M-1~M-5）

> 产出统一落 `tmp/evidence/performance/`，文件名带环境与时间戳，供验收对账。

## M-1 / M-2 / M-4 — HTTP 域（baseline.py）

```bash
python3 scripts/performance/baseline.py \
    --pipeline-id <uuid> --targets <uuid,uuid,...> --runs 5
```

- M-1 触发→运行启动延迟（任意 task startTime；P50/P95）
- M-2 感知延迟代理：trigger → progress SSE 首事件到达
- M-4 扇出：N target 并发触发的启动延迟分布 + 全批完成时间

M-4 批次要求目标可达：每个离线 target 须有一个 runner 实例认领。集群内备料用
`m4_runner_pods.py`（部署节点上执行；从已部署 runner Deployment 模板派生 N 个
单 target runner Pod，同 SA 复用 RBAC，仅覆写 TARGET_NAME）：

```bash
kubectl -n sdp-workflow get deploy runner -o yaml > /tmp/perf-runner-deploy-ref.yaml
python3 scripts/performance/m4_runner_pods.py    # 节点侧执行；benchmark 后删 pod 回收
```

认证与端点取自根 `config.yaml` api 段（密码 `${VAR}` 经 `.env` 注入，与用例同源）。

## M-3 — 冷/热构建（build-bench.sh）

```bash
scripts/performance/build-bench.sh hub <hub-repo-root> 26.12.0
```

冷跑清 `${HOME}/.cache/sdp-build/`（P-7 共享缓存目录），热跑缓存命中；对比即缓存收益。

## M-5 — 任务 Pod 冷启动（kubectl 域）

Job Created→Running 时间差（区分镜像拉取段需 node 级 crictl）。采集器
`m5_collect.py`（部署节点上执行）按 `batch.kubernetes.io/job-name` 关联 job 与
pod，逐 job 输出各分段并汇总 P50/P95：

```bash
# since 取触发时刻（略早 5s），先触发 run 再采集
python3 scripts/performance/m5_collect.py <since_iso8601> tmp/evidence/performance/m5-<stamp>.json
# 采样口径：K8s 时间戳秒级量化，亚秒差值显示为 0/1000ms；镜像拉取段近似
# podCreated→running（无 node 级 crictl 时）
```

预热收益对比：`prewarm-daemonset.yaml` 部署前后各跑一轮 M-1/M-5。

## T-1 / T-5 — #39 对账后仍成立的度量项（t_metrics.py）

M-x 是 PERFORMANCE-100X 的原始度量项；T-x 是 hub issue #39 重新评估后的剩余两项，
**口径以 #39 评论区的实测修正为准**（早期代理口径已作废，见下）。认证与 api 用例同源
（`testkit.ConfigRegistry` 读根 `config.yaml`，`${VAR}` 占位与 `.env` 自动替换）。

```bash
# 本地 kind：先 port-forward，再用项目 venv（testkit 只装在 .venv）
kubectl port-forward -n sdp-workflow svc/hub 18443:8080 &
SDP_API_BASE_URL=https://127.0.0.1:18443/api/v1 \
    .venv/bin/python scripts/performance/t_metrics.py \
    --pipeline-id <uuid> [--runs 100] [--concurrency 5] [--target-namespace perf-smoke] \
    [--mode t1|t5|both] [--output tmp/evidence/performance]
```

- **T-1 触发 → executor 领取**：`dispatch_jobs.claimed_at - created_at`，两列都由
  postgres `now()` 写入，差值不离开 DB 时钟。**不要**用 `updated_at`（含整个 Job 执行
  时间，早期量出 P50 10.9s）或 hub 日志时间戳配对（容器时钟偏差量出负值）。
  分位数在 SQL 内用 `percentile_cont` 计算，证据可仅凭 DB 复现。
- **T-5 任务 Pod 冷启动**：`PodScheduled → container startedAt`，对象是
  `sdp-workflow/sdp-exec-*`（hub exec Job），**不是**目标 ns 的 `taskrun-*`（busybox echo）。
  采样必须在 run 运行**期间**进行（`fire_runs(sampler=...)`，波内每 0.3s 一次）。
  按 5s 创建窗口分组：低并发组（≤5 pod）是单 pod 冷启动成本，高并发组尾部是 kubelet
  沙箱串行创建——按线上形态决定，不作回归门。

验收门（`TestCase/api/test_api_performance_t_metrics.py`，与 CLI 共用同一模块）：

| 用例 | 断言 | 来源 |
|---|---|---|
| `test_t1_claim_latency_p95_under_200ms` | 20 触发，`P95 < 200ms` 且 `unclaimed == 0` | #39 T-1 目标；修后实测 97ms@100 / 20ms@20 |
| `test_t5_single_pod_cold_start_under_5s` | 低并发组 `P95 < 5000ms`，样本 <3 则 skip | #39 T-5 目标；实测 ~2–4s |

```bash
SDP_API_BASE_URL=https://127.0.0.1:18443/api/v1 SDP_E2E_PASS=<admin-password> \
    .venv/bin/pytest TestCase/api/test_api_performance_t_metrics.py -v
```

前提与边界：
- **本地 kind 专用**。T-1 经 `kubectl exec` 直查集群内 PG；用例开头检查 kubectl 可达且
  PG pod 存在，否则 `skip("local kind only; cloud path unverified")`。云上须走
  `common.clients.PgClient`（SSH 跳板机）——**本脚本未实现该分流，【未运行验证】**。
- **口令漂移**：`.env` 未入库，集群重新部署后 `admin-password` 会变。CLI 在 config 口令
  被拒（401）时自动改用集群 Secret `sdp-platform-secrets` 重试一次；用例走 `hub_client`
  fixture，须以 `SDP_E2E_PASS` 传入当前口令。
- T-5 时间戳为 K8s 秒级量化，亚秒差值显示为 0/1000ms（与 M-5 同）。
