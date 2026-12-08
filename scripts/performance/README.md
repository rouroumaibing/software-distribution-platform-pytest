# PERFORMANCE — 基线度量工具（PERFORMANCE-100X §5，M-1~M-5）

> 产出统一落 `evidence/performance/`，文件名带环境与时间戳，供验收对账。

## M-1 / M-2 / M-4 — HTTP 域（baseline.py）

```bash
python3 scripts/performance/baseline.py \
    --pipeline-id <uuid> --targets <uuid,uuid,...> --runs 5
```

- M-1 触发→运行启动延迟（任意 task startTime；P50/P95）
- M-2 感知延迟代理：trigger → progress SSE 首事件到达
- M-4 扇出：N target 并发触发的启动延迟分布 + 全批完成时间

认证与端点取自根 `config.yaml` api 段（密码 `${VAR}` 经 `.env` 注入，与用例同源）。

## M-3 — 冷/热构建（build-bench.sh）

```bash
scripts/performance/build-bench.sh hub <hub-repo-root> 26.12.0
```

冷跑清 `${HOME}/.cache/sdp-build/`（P-7 共享缓存目录），热跑缓存命中；对比即缓存收益。

## M-5 — 任务 Pod 冷启动（kubectl 域）

Job Created→Running 时间差（区分镜像拉取段需 node 级 crictl）：

```bash
# P50/P95 of (started - created) across job pods
kubectl get jobs -n sdp-run -o json | jq '[.items[] |
  {created: .metadata.creationTimestamp, started: .status.startTime}]'
# 镜像拉取段：kubectl get pods -o jsonpath='{..status.containerStatuses[*].state}' 或节点 crictl
```

预热收益对比：`prewarm-daemonset.yaml` 部署前后各跑一轮 M-1/M-5。
