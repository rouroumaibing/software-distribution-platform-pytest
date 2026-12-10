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
