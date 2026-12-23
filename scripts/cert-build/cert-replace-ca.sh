#!/bin/bash
# 正规 CA 证书替换（O-29 生产 hardening 步骤 2）：自签 → 正规签发证书。
#
# 边界（设计文档 shared/certificate-lifecycle.md §3）：
#   - 正规 CA 只覆盖公网入口域（www/harbor.sdpworkflow.com）——正规 CA 不能
#     签发集群内部名（hub.sdp-workflow.svc 等），后端 svc 链（hub-tls /
#     hub-keycloak-tls / sdp-ca + BackendTLSPolicy）保持自签，不动；
#   - 替换对象 = console-ingress-tls（tls 型，网关入口）+ harbor 服务端证书。
#
# 用法：
#   cert-replace-ca.sh --ingress-cert <leaf.pem> --ingress-chain <chain.pem> \
#                      --ingress-key <leaf.key> \
#                      [--harbor-cert <pem>] [--harbor-key <pem>] \
#                      [--harbor-secret <name>] [--namespace <ns>] [--dry-run-apply]
#
# 前置：证书必须覆盖当前入口域名（--check-domain 自动核对 SAN）。

set -eu

WORKPATH="$(cd "$(dirname "$0")" && pwd)"
NAMESPACE="${NAMESPACE:-sdp-workflow}"
DOMAINNAME="${DOMAINNAME:-sdpworkflow.com}"
HARBOR_SECRET="harbor-tls"
INGRESS_CERT=""; INGRESS_CHAIN=""; INGRESS_KEY=""
HARBOR_CERT=""; HARBOR_KEY=""
DO_HARBOR=0
TMPDIR_CERT="$(mktemp -d)"
trap 'rm -rf "${TMPDIR_CERT}"' EXIT

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --ingress-cert)   INGRESS_CERT="${2:?--ingress-cert 缺值}"; shift 2 ;;
        --ingress-chain)  INGRESS_CHAIN="${2:?--ingress-chain 缺值}"; shift 2 ;;
        --ingress-key)    INGRESS_KEY="${2:?--ingress-key 缺值}"; shift 2 ;;
        --harbor-cert)    HARBOR_CERT="${2:?--harbor-cert 缺值}"; DO_HARBOR=1; shift 2 ;;
        --harbor-key)     HARBOR_KEY="${2:?--harbor-key 缺值}"; shift 2 ;;
        --harbor-secret)  HARBOR_SECRET="${2:?--harbor-secret 缺值}"; shift 2 ;;
        --namespace)      NAMESPACE="${2:?--namespace 缺值}"; shift 2 ;;
        -h|--help) usage ;;
        *) echo "未知参数: $1" >&2; usage ;;
    esac
done

command -v kubectl >/dev/null 2>&1 || { echo "ERROR: 缺少 kubectl" >&2; exit 1; }
command -v openssl >/dev/null 2>&1 || { echo "ERROR: 缺少 openssl" >&2; exit 1; }
[[ -n "${INGRESS_CERT}" && -n "${INGRESS_KEY}" ]] || { echo "ERROR: --ingress-cert/--ingress-key 必填" >&2; usage; }

# ---- 静态门：cert/key 匹配 + 域名覆盖，两门全过才允许 apply ----
cert_modulus="$(openssl x509 -in "${INGRESS_CERT}" -noout -modulus 2>/dev/null | openssl sha256)"
key_modulus="$(openssl rsa -in "${INGRESS_KEY}" -noout -modulus 2>/dev/null | openssl sha256)"
[[ "${cert_modulus}" == "${key_modulus}" ]] || { echo "ERROR: ingress 证书与私钥不匹配" >&2; exit 1; }

sans="$(openssl x509 -in "${INGRESS_CERT}" -noout -ext subjectAltName 2>/dev/null)"
[[ "${sans}" == *"${DOMAINNAME}"* || "${sans}" == *"*.${DOMAINNAME}"* ]] || {
    echo "ERROR: 证书 SAN 未覆盖 ${DOMAINNAME}：${sans}" >&2; exit 1; }

if [[ ${DO_HARBOR} -eq 1 ]]; then
    hcert_mod="$(openssl x509 -in "${HARBOR_CERT}" -noout -modulus 2>/dev/null | openssl sha256)"
    hkey_mod="$(openssl rsa -in "${HARBOR_KEY}" -noout -modulus 2>/dev/null | openssl sha256)"
    [[ "${hcert_mod}" == "${hkey_mod}" ]] || { echo "ERROR: harbor 证书与私钥不匹配" >&2; exit 1; }
fi

# ---- 组装 + apply ----
# tls 型 secret：tls.crt = leaf + chain（正规 CA 链验证需带中间证书）
cat "${INGRESS_CERT}" > "${TMPDIR_CERT}/tls.crt"
if [[ -n "${INGRESS_CHAIN}" ]]; then
    cat "${INGRESS_CHAIN}" >> "${TMPDIR_CERT}/tls.crt"
fi
cp "${INGRESS_KEY}" "${TMPDIR_CERT}/tls.key"

echo "==> 替换 console-ingress-tls（网关入口，tls 型）"
kubectl create secret tls console-ingress-tls \
    --cert="${TMPDIR_CERT}/tls.crt" --key="${TMPDIR_CERT}/tls.key" \
    --dry-run=client -o yaml | kubectl apply -n "${NAMESPACE}" -f -

if [[ ${DO_HARBOR} -eq 1 ]]; then
    echo "==> 替换 harbor 证书（secret=${HARBOR_SECRET}）"
    # harbor core/jobservice 挂载要求 key 名 tls.crt/tls.key（harbor chart 约定）
    kubectl create secret generic "${HARBOR_SECRET}" \
        --from-file=tls.crt="${HARBOR_CERT}" --from-file=tls.key="${HARBOR_KEY}" \
        --dry-run=client -o yaml | kubectl apply -n "${NAMESPACE}" -f -
    echo "==> 滚动重启 harbor core/jobservice"
    kubectl rollout restart deployment/harbor-core deployment/harbor-jobservice -n "${NAMESPACE}" 2>/dev/null || \
        kubectl rollout restart deployment/harbor -n "${NAMESPACE}" 2>/dev/null || true
fi

echo "==> 滚动重启网关后端消费者（console）"
kubectl rollout restart deployment/console -n "${NAMESPACE}"
kubectl rollout status deployment/console -n "${NAMESPACE}" --timeout=180s

echo "替换完成。后端 svc 链（hub-tls/hub-keycloak-tls/sdp-ca）保持自签不动。"
echo "回归：curl -sSI https://www.${DOMAINNAME} 应返回 200 且签发方为正规 CA；"
echo "      runner/taskjob 对 hub 的 https 调用不受影响（走 sdp-hub-ca）。"
