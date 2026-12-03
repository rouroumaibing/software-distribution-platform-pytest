#!/usr/bin/env bash
# 集群内 PostgreSQL 安装（部署用例 db_mode=local 的安装动作真源）。
# manifest 由调用方渲染上传（镜像/存储类/命名空间可变），本脚本只固化
# 「apply + rollout 收敛等待 + 超时诊断」流程；幂等可重入。
#
# 用法：
#   ./install-postgresql.sh --manifest /tmp/sdp-pg-manifest.yaml \
#       [--namespace sdp-workflow] [--deployment postgres] [--timeout 600]
# 退出码：0=Deployment available；非 0=apply 失败或超时（stderr 带诊断）
set -euo pipefail

MANIFEST=""
NAMESPACE="sdp-workflow"
DEPLOYMENT="postgres"
TIMEOUT=600

usage() {
    sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --manifest)   MANIFEST="${2:?--manifest 缺值}"; shift 2 ;;
        --namespace)  NAMESPACE="${2:?--namespace 缺值}"; shift 2 ;;
        --deployment) DEPLOYMENT="${2:?--deployment 缺值}"; shift 2 ;;
        --timeout)    TIMEOUT="${2:?--timeout 缺值}"; shift 2 ;;
        -h|--help) usage ;;
        *) echo "ERROR: 未知参数 $1" >&2; usage ;;
    esac
done

[[ -s "${MANIFEST}" ]] || { echo "ERROR: manifest 文件不存在或为空: ${MANIFEST}" >&2; exit 1; }
command -v kubectl >/dev/null 2>&1 || { echo "ERROR: 缺依赖命令 kubectl" >&2; exit 1; }

kubectl apply -f "${MANIFEST}" >/dev/null
echo "[1/2] manifest applied"

# rollout 收敛轮询（kubectl rollout status 的 180s 上限装不进长超时窗口）
deadline=$(( $(date +%s) + TIMEOUT ))
while true; do
    payload=$(kubectl -n "${NAMESPACE}" get deploy "${DEPLOYMENT}" -o json 2>/dev/null || echo '{}')
    ok=$(printf '%s' "${payload}" | python3 -c "
import json,sys
try:
    d=json.load(sys.stdin)
    s=d.get('status',{})
    print('yes' if s.get('replicas',0)>0 and s.get('readyReplicas',0)>=s.get('replicas',1) else 'no')
except Exception:
    print('no')")
    [ "${ok}" = "yes" ] && { echo "[2/2] deployment ${NAMESPACE}/${DEPLOYMENT} available"; break; }
    [ "$(date +%s)" -lt "${deadline}" ] || {
        echo "ERROR: deployment ${NAMESPACE}/${DEPLOYMENT} ${TIMEOUT}s 未收敛，诊断：" >&2
        kubectl -n "${NAMESPACE}" get pods -o wide 2>/dev/null | sed 's/^/    | /' >&2
        kubectl -n "${NAMESPACE}" get pods -o jsonpath='{range .items[*]}{.metadata.name}{"  phase="}{.status.phase}{"  state="}{.status.containerStatuses[0].state}{"\n"}{end}' 2>/dev/null | sed 's/^/    | /' >&2
        exit 1
    }
    sleep 5
done

echo "POSTGRES-INSTALL-OK"
