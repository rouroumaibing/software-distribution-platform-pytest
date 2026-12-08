#!/usr/bin/env python3
"""M-4 备料：从部署 runner Deployment 模板派生 6 个 perf-target runner Pod。
同 ns 同 SA（RBAC 复用），仅覆写 TARGET_NAME；LEADER_ELECTION 关掉避免 6 实例选主抖动。
幂等：已存在同名 Pod 先删。
"""
import subprocess
import time

import yaml

NS = "sdp-workflow"
REF_PATH = "/tmp/perf-runner-deploy-ref.yaml"
with open(REF_PATH) as f:
    ref = yaml.safe_load(f)
tpl = ref["spec"]["template"]["spec"]

targets = [f"perf-target-{n:02d}" for n in range(1, 7)]

def k(*args):
    return subprocess.run(["kubectl", "-n", NS, *args], capture_output=True, text=True, check=False)

for t in targets:
    name = f"perf-runner-{t.split('-')[-1]}"
    k("delete", "pod", name, "--ignore-not-found", "--wait=false")
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "labels": {"app": "perf-runner", "sdp.io/target": t}},
        "spec": yaml.safe_load(yaml.safe_dump(tpl)),  # deep copy
    }
    spec = pod["spec"]
    spec["serviceAccountName"] = "sdp-runner"
    spec["restartPolicy"] = "Never"
    for c in spec["containers"]:
        if c["name"] != "runner" and not c.get("name"):
            continue
        c["name"] = "runner"
        envs = [e for e in c.get("env", []) if e["name"] not in ("TARGET_NAME", "LEADER_ELECTION")]
        envs.append({"name": "TARGET_NAME", "value": t})
        envs.append({"name": "LEADER_ELECTION", "value": "false"})
        c["env"] = envs
    # 单容器裁剪：只留第一个容器（原模板即单容器）
    spec["containers"] = [c for c in spec["containers"] if c["name"] == "runner"]
    manifest = f"/tmp/{name}.yaml"
    with open(manifest, "w") as f:
        f.write(yaml.safe_dump(pod))
    r = k("apply", "-f", manifest)
    print(name, r.returncode, (r.stdout or r.stderr).strip()[:120])

time.sleep(3)
for t in targets:
    name = f"perf-runner-{t.split('-')[-1]}"
    r = k("get", "pod", name, "-o", "jsonpath={.status.phase}")
    print(name, r.stdout.strip() or r.stderr.strip()[:100])
