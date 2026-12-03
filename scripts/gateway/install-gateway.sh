#!/usr/bin/env bash
# Envoy Gateway 控制器安装（SDP 平台入口网关安装分支的真源脚本）。
# 用例侧只做探测与调用，安装细节全部收口在本脚本，幂等可重入。
#
# 职责（按序）：
#   ① EG 自有 CRDs 幂等预应用（gateway-crds-helm chart templates/generated/，
#      gateway.envoyproxy.io 组，含 EnvoyProxy——v1.6 起 gateway-helm 不再捆绑）
#   ② x-k8s.io 扩展 CRDs 幂等预应用——托管集群（CCE 等）常预装 Gateway API
#      CRDs 并挂 safe-upgrades 准入策略，禁止 chart 捆绑的旧版
#      gateway.networking.k8s.io CRDs 覆盖写入；EG v1.6 自有 CRDs 并入
#      gateway.networking.x-k8s.io 实验通道命名，不受该策略管辖
#   ③ helm --skip-crds 安装控制器（CRDs 已由 ①②/集群提供）
#   ④ 控制器 available 等待
#   ⑤ GatewayClass 兜底声明（get 命中即跳过，不覆盖 CCE 插件自建的 class）
#
# 用法：
#   ./install-gateway.sh --chart /root/sdp/gateway-scripts/gateway-helm-v1.6.1.tgz \
#       --crds-chart /root/sdp/gateway-scripts/gateway-crds-helm-v1.6.1.tgz \
#       [--class envoy-gateway] [--timeout 300]
# 退出码：0=安装收敛；非 0=任一步失败（stderr 带步骤前缀）
set -euo pipefail

CHART_PATH=""
CRDS_CHART=""
GATEWAY_CLASS="envoy-gateway"
TIMEOUT=300

usage() {
    sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --chart)      CHART_PATH="${2:?--chart 缺值}"; shift 2 ;;
        --crds-chart) CRDS_CHART="${2:?--crds-chart 缺值}"; shift 2 ;;
        --class)      GATEWAY_CLASS="${2:?--class 缺值}"; shift 2 ;;
        --timeout)    TIMEOUT="${2:?--timeout 缺值}"; shift 2 ;;
        -h|--help) usage ;;
        *) echo "ERROR: 未知参数 $1" >&2; usage ;;
    esac
done

[[ -n "${CHART_PATH}" ]] || { echo "ERROR: --chart 必填" >&2; usage; }
[[ -n "${CRDS_CHART}" ]] || { echo "ERROR: --crds-chart 必填" >&2; usage; }
[[ -s "${CHART_PATH}" ]] || { echo "ERROR: chart 文件不存在或为空: ${CHART_PATH}" >&2; exit 1; }
[[ -s "${CRDS_CHART}" ]] || { echo "ERROR: crds chart 文件不存在或为空: ${CRDS_CHART}" >&2; exit 1; }
for tool in kubectl helm python3 tar; do
    command -v "${tool}" >/dev/null 2>&1 || { echo "ERROR: 缺依赖命令 ${tool}" >&2; exit 1; }
done

# ① EG 自有 CRDs（gateway.envoyproxy.io 组，不受 Gateway API 准入策略管辖）。
# generated/*.yaml 是 helm 模板（crds.envoyGateway.enabled 开关包裹），经
# helm template 渲染展开；gatewayAPI.enabled=false 跳过捆绑的 Gateway API
# CRDs（由 ②/集群提供，捆绑旧版会撞托管集群 safe-upgrades 准入策略）
helm template gateway-crds "${CRDS_CHART}" \
    --set crds.envoyGateway.enabled=true \
    --set crds.gatewayAPI.enabled=false \
    | kubectl apply --server-side --force-conflicts -f - >/dev/null
echo "[1/5] EG CRDs applied"

# ② x-k8s.io 扩展 CRDs（从主 chart 流式抽取并按 CRD 名过滤）
tar -xzf "${CHART_PATH}" -O gateway-helm/crds/gatewayapi-crds.yaml \
    | python3 -c "import sys; docs=sys.stdin.read().split('\n---\n'); print('\n---\n'.join(d for d in docs if 'gateway.networking.x-k8s.io' in d))" \
    | kubectl apply -f - >/dev/null
echo "[2/5] x-k8s.io CRDs applied"

# ③ 控制器安装（--skip-crds：CRDs 已由 ①②/集群提供）
helm upgrade --install envoy-gateway "${CHART_PATH}" \
    -n envoy-gateway-system --create-namespace --skip-crds >/dev/null
echo "[3/5] helm release envoy-gateway installed"

# ④ 控制器 available 等待
kubectl -n envoy-gateway-system wait --for=condition=available \
    deploy/envoy-gateway --timeout="${TIMEOUT}s" >/dev/null
echo "[4/5] controller available"

# ⑤ GatewayClass 兜底（控制器不自建 class；存在即跳过）
if ! kubectl get gatewayclass "${GATEWAY_CLASS}" -o name >/dev/null 2>&1; then
    kubectl apply -f - <<EOF
apiVersion: gateway.networking.k8s.io/v1
kind: GatewayClass
metadata:
  name: ${GATEWAY_CLASS}
spec:
  controllerName: gateway.envoyproxy.io/gatewayclass-controller
EOF
    echo "[5/5] GatewayClass ${GATEWAY_CLASS} created"
else
    echo "[5/5] GatewayClass ${GATEWAY_CLASS} already present, skip"
fi

echo "GATEWAY-INSTALL-OK"
