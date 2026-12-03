#!/usr/bin/env bash
# envoy 数据面 Service 绑 ELB（CCE 云供应商要求 Service 显式携带
# kubernetes.io/elb.id 注解或 loadBalancerIP，裸 LoadBalancer 不自动建 ELB）。
# 输出 GATEWAY-ADDRESS=<ip> 供调用方捕获；幂等可重入。
#
# 用法：
#   ./wire-gateway-elb.sh --elb-id-file /root/elb-id.txt \
#       [--gw-ns sdp-workflow] [--gw-name sdp-gateway] [--timeout 300]
# 退出码：0=ELB 地址已绑定；非 0=超时或前置缺失
set -euo pipefail

ELB_ID_FILE=""
GW_NS="sdp-workflow"
GW_NAME="sdp-gateway"
TIMEOUT=300

usage() {
    sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --elb-id-file) ELB_ID_FILE="${2:?--elb-id-file 缺值}"; shift 2 ;;
        --gw-ns)       GW_NS="${2:?--gw-ns 缺值}"; shift 2 ;;
        --gw-name)     GW_NAME="${2:?--gw-name 缺值}"; shift 2 ;;
        --timeout)     TIMEOUT="${2:?--timeout 缺值}"; shift 2 ;;
        -h|--help) usage ;;
        *) echo "ERROR: 未知参数 $1" >&2; usage ;;
    esac
done

[[ -n "${ELB_ID_FILE}" ]] || { echo "ERROR: --elb-id-file 必填" >&2; usage; }
[[ -s "${ELB_ID_FILE}" ]] || { echo "ERROR: ELB ID 文件不存在或为空: ${ELB_ID_FILE}" >&2; exit 1; }
ELB_ID=$(tr -d '[:space:]' < "${ELB_ID_FILE}")
[[ -n "${ELB_ID}" ]] || { echo "ERROR: ELB ID 文件内容为空: ${ELB_ID_FILE}" >&2; exit 1; }
command -v kubectl >/dev/null 2>&1 || { echo "ERROR: 缺依赖命令 kubectl" >&2; exit 1; }

SVC_PREFIX="envoy-${GW_NS}-${GW_NAME}-"

# 等 EG 控制器创建数据面 Service（Gateway apply 后数秒内出现）
SVC=""
deadline=$(( $(date +%s) + TIMEOUT ))
while [ -z "${SVC}" ]; do
    SVC=$(kubectl get svc -n envoy-gateway-system -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null \
        | grep "^${SVC_PREFIX}" | head -1 || true)
    [ -n "${SVC}" ] && break
    [ "$(date +%s)" -lt "${deadline}" ] || { echo "ERROR: 数据面 Service ${SVC_PREFIX}* ${TIMEOUT}s 内未出现" >&2; exit 1; }
    sleep 2
done
echo "envoy service: ${SVC}"

# 幂等绑定 ELB（重复 patch 同值无副作用）
kubectl -n envoy-gateway-system patch svc "${SVC}" --type=merge \
    -p "{\"metadata\":{\"annotations\":{\"kubernetes.io/elb.id\":\"${ELB_ID}\"}}}" >/dev/null

# 轮询 ELB 地址
deadline=$(( $(date +%s) + TIMEOUT ))
ADDR=""
while [ -z "${ADDR}" ]; do
    ADDR=$(kubectl -n envoy-gateway-system get svc "${SVC}" \
        -o jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>/dev/null || true)
    [ -n "${ADDR}" ] && break
    [ "$(date +%s)" -lt "${deadline}" ] || { echo "ERROR: ELB 地址 ${TIMEOUT}s 内未绑定（检查 elb.id 归属 VPC/子网）" >&2; exit 1; }
    sleep 3
done

echo "GATEWAY-ADDRESS=${ADDR}"
