#!/usr/bin/env python3
"""M-5 采集：目标集群 default 命名空间里窗口期创建的任务 Job Created→Running 时间差。
用法: m5_collect.py <since_iso8601> <out_json>
输出 per-job: created / pod_created / scheduled / running(startedAt)，各段差值 ms。
镜像拉取段近似 = pod_created → startedAt（无 node 级 crictl 时的近似口径，README 已注明）。
"""
import json
import subprocess
import sys
from datetime import datetime, timezone

since, out_path = sys.argv[1], sys.argv[2]

def kget(kind):
    r = subprocess.run(
        ["kubectl", "-n", "default", "get", kind, "-o", "json"],
        capture_output=True, text=True, check=False)
    return json.loads(r.stdout)["items"]

def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))

jobs = [j for j in kget("jobs") if ts(j["metadata"]["creationTimestamp"]) >= ts(since)]
pods = kget("pods")
by_job_name = {}
for p in pods:
    lbl = p["metadata"].get("labels", {}).get("batch.kubernetes.io/job-name")
    if lbl:
        by_job_name.setdefault(lbl, []).append(p)

rows = []
for j in sorted(jobs, key=lambda x: x["metadata"]["creationTimestamp"]):
    run = j["metadata"].get("labels", {}).get("sdp.io/pipeline-run", "")
    created = ts(j["metadata"]["creationTimestamp"])
    row = {
        "job": j["metadata"]["name"],
        "pipelineRun": run,
        "jobCreated": j["metadata"]["creationTimestamp"],
    }
    for p in by_job_name.get(j["metadata"]["name"], []):
        if p["metadata"]["creationTimestamp"] < j["metadata"]["creationTimestamp"]:
            continue  # 旧 run 的同名 pod（重跑）取 >= job created 的
        conds = {c["type"]: c["lastTransitionTime"] for c in p["status"].get("conditions", [])}
        started = None
        for cs in p["status"].get("containerStatuses", []):
            st = cs.get("state", {}).get("running", {}).get("startedAt") or \
                 cs.get("state", {}).get("terminated", {}).get("startedAt")
            if st and (started is None or st < started):
                started = st
        row.update({
            "pod": p["metadata"]["name"],
            "podCreated": p["metadata"]["creationTimestamp"],
            "podScheduled": conds.get("PodScheduled"),
            "podRunningStartedAt": started,
            "phase": p["status"].get("phase"),
        })
        if started:
            created_dt = created
            pod_created = ts(p["metadata"]["creationTimestamp"])
            run_start = ts(started)
            row["jobCreated_to_podRunning_ms"] = int((run_start - created_dt).total_seconds() * 1000)
            row["podCreated_to_running_ms"] = int((run_start - pod_created).total_seconds() * 1000)
            sched = conds.get("PodScheduled")
            if sched:
                row["podCreated_to_scheduled_ms"] = int((ts(sched) - pod_created).total_seconds() * 1000)
        break
    rows.append(row)

sampled = [r for r in rows if "jobCreated_to_podRunning_ms" in r]
deltas = sorted(r["jobCreated_to_podRunning_ms"] for r in sampled)
def pctl(v, q):
    if not v:
        return None
    idx = min(len(v) - 1, max(0, round(q * (len(v) - 1))))
    return v[idx]

payload = {
    "measuredAt": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
    "since": since,
    "jobs": rows,
    "M5_job_created_to_pod_running_ms": {
        "samples": deltas,
        "p50": pctl(deltas, 0.5),
        "p95": pctl(deltas, 0.95),
        "n": len(deltas),
    },
}
with open(out_path, "w") as f:
    f.write(json.dumps(payload, indent=2) + "\n")
print(json.dumps(payload["M5_job_created_to_pod_running_ms"], indent=2))
for r in rows:
    print(r["job"], r.get("phase"), r.get("jobCreated_to_podRunning_ms", "no-pod-match"))
