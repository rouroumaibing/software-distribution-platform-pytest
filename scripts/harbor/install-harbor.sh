#!/usr/bin/env bash
# 自建 Harbor 安装（部署用例 registry_mode=local 的安装动作真源；
# 参考真源=env 仓 local-kind-dev/deploy-local.sh stage_harbor，云上差异点：
# 无 nodePort 固定 patch（kind extraPortMappings 专属）、无 CoreDNS rewrite
# 与口令/项目初始化（用例侧 /etc/hosts + login 流程承接））。
# values/gateway-yaml 由调用方渲染上传（镜像地址/域名/存储类可变），
# 本脚本固化「helm 安装 + pods 收敛 + 网关 apply + 数据面 svc 发现 + Programmed 等待」；
# 幂等可重入（helm upgrade --install、kubectl apply、重复等待均无副作用）。
#
# 用法：
#   ./install-harbor.sh --chart /root/sdp/harbor-27.0.3.tgz \
#       --values /tmp/harbor-values.yaml --gateway-yaml /tmp/harbor-gateway.yaml \
#       [--namespace harbor] [--gateway-name harbor-gateway] [--timeout 600]
# 退出码：0=安装收敛（stdout 末行输出数据面 svc 名）；非 0=超时或失败（stderr 带诊断）
set -euo pipefail

CHART=""
VALUES=""
GATEWAY_YAML=""
NAMESPACE="harbor"
GATEWAY_NAME="harbor-gateway"
TIMEOUT=600

usage() {
    sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --chart)       CHART="${2:?--chart 缺值}"; shift 2 ;;
        --values)      VALUES="${2:?--values 缺值}"; shift 2 ;;
        --gateway-yaml) GATEWAY_YAML="${2:?--gateway-yaml 缺值}"; shift 2 ;;
        --namespace)   NAMESPACE="${2:?--namespace 缺值}"; shift 2 ;;
        --gateway-name) GATEWAY_NAME="${2:?--gateway-name 缺值}"; shift 2 ;;
        --timeout)     TIMEOUT="${2:?--timeout 缺值}"; shift 2 ;;
        -h|--help) usage ;;
        *) echo "ERROR: 未知参数 $1" >&2; usage ;;
    esac
done

[[ -s "${CHART}" ]] || { echo "ERROR: chart 文件不存在或为空: ${CHART}" >&2; exit 1; }
[[ -s "${VALUES}" ]] || { echo "ERROR: values 文件不存在或为空: ${VALUES}" >&2; exit 1; }
[[ -s "${GATEWAY_YAML}" ]] || { echo "ERROR: gateway-yaml 文件不存在或为空: ${GATEWAY_YAML}" >&2; exit 1; }
for tool in kubectl helm; do
    command -v "${tool}" >/dev/null 2>&1 || { echo "ERROR: 缺依赖命令 ${tool}" >&2; exit 1; }
done

kubectl create ns "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f - >/dev/null

# helm 安装（幂等 upgrade --install：已装也走同路径，values 变更可自愈）
helm upgrade --install harbor "${CHART}" -n "${NAMESPACE}" -f "${VALUES}" >/dev/null
echo "[1/4] helm release harbor installed"

# pods 收敛轮询；超时输出诊断（镜像拉取 vs 内部依赖）
deadline=$(( $(date +%s) + TIMEOUT ))
while true; do
    notready=$(kubectl -n "${NAMESPACE}" get pods -l app.kubernetes.io/name=harbor \
        -o jsonpath='{.items[?(@.status.phase!="Running")].metadata.name}' 2>/dev/null || echo "")
    if [ -z "${notready}" ]; then
        ready=$(kubectl -n "${NAMESPACE}" get pods -l app.kubernetes.io/name=harbor \
            -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[0].ready}{"\n"}{end}' 2>/dev/null \
            | grep -cv ' true$' || true)
        if [ "${ready:-0}" -eq 0 ]; then
            echo "[2/4] harbor pods ready"
            break
        fi
    fi
    if [ "$(date +%s)" -ge "${deadline}" ]; then
        echo "ERROR: harbor pods ${TIMEOUT}s 未全部 ready，诊断：" >&2
        kubectl -n "${NAMESPACE}" get pods -o wide 2>/dev/null | sed 's/^/    | /' >&2
        kubectl -n "${NAMESPACE}" get pods -o jsonpath='{range .items[*]}{.metadata.name}{"  phase="}{.status.phase}{"  state="}{.status.containerStatuses[0].state}{"\n"}{end}' 2>/dev/null | sed 's/^/    | /' >&2
        exit 1
    fi
    sleep 5
done

# 网关资源（GatewayClass/EnvoyProxy/Gateway/HTTPRoute 同文件，幂等 apply）
kubectl apply -f "${GATEWAY_YAML}" >/dev/null
echo "[3/4] gateway resources applied"

# envoy 数据面 svc 发现（EG 按 owning-gateway-name 标签创建，较端口启发式精准）；
# harbor 未 Ready 时 Gateway 不 Programmed，svc 出现滞后，轮询消竞态
deadline=$(( $(date +%s) + TIMEOUT ))
ENVOY_SVC=""
while [ -z "${ENVOY_SVC}" ]; do
    ENVOY_SVC=$(kubectl get svc -A -l "gateway.envoyproxy.io/owning-gateway-name=${GATEWAY_NAME}" \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
    [ -n "${ENVOY_SVC}" ] && break
    [ "$(date +%s)" -lt "${deadline}" ] || { echo "ERROR: 数据面 svc（owning-gateway-name=${GATEWAY_NAME}）${TIMEOUT}s 内未出现" >&2; exit 1; }
    sleep 5
done
echo "[4/4] envoy dataplane svc: ${ENVOY_SVC}"

# Gateway Programmed 等待（Gateway API 标准条件只有 Accepted/Programmed，无 Ready）
deadline=$(( $(date +%s) + TIMEOUT ))
while true; do
    st=$(kubectl -n "${NAMESPACE}" get gateway "${GATEWAY_NAME}" \
        -o jsonpath='{.status.conditions[?(@.type=="Programmed")].status}' 2>/dev/null || true)
    [ "${st}" = "True" ] && break
    [ "$(date +%s)" -lt "${deadline}" ] || { echo "ERROR: Gateway ${GATEWAY_NAME} Programmed ${TIMEOUT}s 未达成" >&2; exit 1; }
    sleep 5
done

echo "HARBOR-INSTALL-OK"
