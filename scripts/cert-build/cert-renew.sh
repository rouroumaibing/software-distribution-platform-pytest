#!/bin/bash
# 证书续期检查 / 轮换（O-27）：自签 CA 体系内闭环。
#
# 现状事实（决定本脚本形态）：
#   - leaf 证书有效期 10000 天（~27 年），到期不是现实风险；
#   - CA（ca.key/ca.crt）持久在 cert-build/certs/ 本地目录，**不进集群**——
#     sdp-ca secret 只含 ca.crt，ca.key 丢失即全链不可续（真实风险）；
#   - 续期 = 同 CA 重新签 leaf + 重 apply secret + 滚动重启，cert-create.sh
#     已幂等（CA 存在则复用，只重签 leaf）。
#
# 模式：
#   --check-only  只读：打印各 secret 证书剩余天数；任一低于 --threshold
#                 （默认 30 天）退出码 1（cron + 告警接线用）。顺带检查
#                 本地 ca.key 在位，缺失给明确告警。
#   --renew       续期：重跑 cert-create.sh（同 CA 重签 leaf）→ apply 全部
#                 secret → 滚动重启 hub/console（TLS 挂载方）。
#
# 用法：cert-renew.sh [--check-only|--renew] [--threshold <days>] [--namespace <ns>]
# cron 示例（每周一 08:00 检查，降级到告警通道）：
#   0 8 * * 1 /root/sdp/cert-build/cert-renew.sh --check-only >> /var/log/sdp-cert-check.log 2>&1

set -eu

WORKPATH="$(cd "$(dirname "$0")" && pwd)"
# 产物目录可由 CERTPATH 环境变量覆盖（用例/调用方传入），默认 <脚本目录>/certs；
# CA 复用/在位判定以 CERTPATH 下 ca.key/ca.crt 为准（与 self-signed-ca-cert.sh 同约定）
CERTPATH="${CERTPATH:-${WORKPATH}/certs}"
NAMESPACE="${NAMESPACE:-sdp-workflow}"
THRESHOLD=30
MODE=""

usage() { sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --check-only) MODE="check"; shift ;;
        --renew)      MODE="renew"; shift ;;
        --threshold)  THRESHOLD="${2:?--threshold 缺值}"; shift 2 ;;
        --namespace)  NAMESPACE="${2:?--namespace 缺值}"; shift 2 ;;
        -h|--help) usage ;;
        *) echo "未知参数: $1" >&2; usage ;;
    esac
done
[[ -z "${MODE}" ]] && { echo "ERROR: 必须指定 --check-only 或 --renew" >&2; usage; }
command -v kubectl >/dev/null 2>&1 || { echo "ERROR: 缺少 kubectl" >&2; exit 1; }
command -v openssl >/dev/null 2>&1 || { echo "ERROR: 缺少 openssl" >&2; exit 1; }

# 检查对象：secret 名 -> 证书所在 key（generic 用 server.crt，tls 型用 tls.crt）
CHECK_TARGETS=(console-tls:server.crt console-ingress-tls:tls.crt hub-tls:server.crt hub-keycloak-tls:tls.crt)

remaining_days() {  # $1=secret $2=key → 剩余天数；secret 缺失输出 -1
    # key 名含点（server.crt/tls.crt），jsonpath 的 .data.server.crt 会按嵌套
    # 路径解析——go-template 的 index 才能按字面 key 取值
    local b64 tmpf
    b64="$(kubectl get secret -n "${NAMESPACE}" "$1" -o go-template="{{index .data \"$2\"}}" 2>/dev/null)"
    [[ -z "${b64}" ]] && { echo "-1"; return; }
    tmpf="$(mktemp)"
    printf '%s' "${b64}" | base64 -d > "${tmpf}" 2>/dev/null || { rm -f "${tmpf}"; echo "-1"; return; }
    local enddate end_ts now_ts
    enddate="$(openssl x509 -in "${tmpf}" -noout -enddate 2>/dev/null | cut -d= -f2)"
    rm -f "${tmpf}"
    [[ -z "${enddate}" ]] && { echo "-1"; return; }
    # macOS（date -j）与 Linux（date -d）双形态解析
    end_ts="$(date -j -f "%b %d %H:%M:%S %Y %Z" "${enddate}" +%s 2>/dev/null \
        || date -d "${enddate}" +%s 2>/dev/null || true)"
    now_ts="$(date +%s)"
    [[ -z "${end_ts}" ]] && { echo "-1"; return; }
    echo $(( (end_ts - now_ts) / 86400 ))
}

do_check() {
    local rc=0 days s key
    for pair in "${CHECK_TARGETS[@]}"; do
        s="${pair%%:*}"; key="${pair##*:}"
        days="$(remaining_days "${s}" "${key}")"
        if [[ "${days}" == "-1" ]]; then
            echo "WARN  ${s} (${key}): secret 缺失或不可读"
            rc=1
        else
            echo "OK    ${s} (${key}): 剩余 ${days} 天"
            [[ ${days} -lt ${THRESHOLD} ]] && rc=1
        fi
    done
    if [[ -f "${CERTPATH}/ca.key" && -f "${CERTPATH}/ca.crt" ]]; then
        echo "OK    CA key: 在位（${CERTPATH}）"
    else
        echo "ALERT CA key 缺失（${CERTPATH}/ca.key）：全链不可续签，立即从备份恢复或重新签发全量证书"
        rc=1
    fi
    exit ${rc}
}

do_renew() {
    [[ -f "${CERTPATH}/ca.key" && -f "${CERTPATH}/ca.crt" ]] || {
        echo "ERROR: ${CERTPATH} 缺 CA key/crt——续期必须在原 cert-build 工作目录执行（sdp-ca secret 不含私钥）" >&2; exit 1; }
    echo "重签 leaf 证书（同 CA，cert-create.sh 幂等复用既有 CA）..."
    bash "${WORKPATH}/cert-create.sh"
    echo "apply 全部 secret..."
    for f in "${CERTPATH}"/*-server-secret.yaml "${CERTPATH}/hub-keycloak-tls.yaml"; do
        [[ -f "${f}" ]] || continue
        kubectl apply -n "${NAMESPACE}" -f "${f}"
    done
    echo "滚动重启 TLS 挂载方..."
    kubectl rollout restart deployment/hub deployment/console -n "${NAMESPACE}"
    kubectl rollout status deployment/hub -n "${NAMESPACE}" --timeout=180s
    echo "续期完成；建议跑 do_check 复核"
}

case "${MODE}" in
    check) do_check ;;
    renew) do_renew ;;
esac
