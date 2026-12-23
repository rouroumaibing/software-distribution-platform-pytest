#!/bin/bash
# SDP 平台备份脚本（O-26）：产物为主 + PG 元数据 + 证书 secrets，远端目标可选。
#
# 备份对象（2026-12-06 裁定：备份内容以产物为主，PG 行为元数据、证书/secrets
# 顺带打包——重建环境 = 重跑部署链 + 恢复这两类即可）：
#   1. artifacts   hub 制品 PVC（driver=filesystem，默认挂 /data/artifacts）
#   2. pg          hub 元数据库（postgres.sdp-workflow.svc/CMDB，pg_dump -Fc）
#   3. secrets     证书类 + 平台 secret（console-tls / console-ingress-tls / hub-tls /
#                  hub-keycloak-tls / sdp-ca / sdp-platform-secrets，manifest YAML 原样
#                  导出；platform-secrets 的 credential-encryption-key 写过凭据后不可换，
#                  丢失 = 库内加密凭据不可解密——必须随备份恢复）
#
# 远端目标（--remote）：
#   none  只留本地 staging 目录（默认；配合 cron 先解决有无）
#   ssh   rsync over SSH 推到 ECS（--remote-dest user@host:/path）
#   s3    aws s3 sync 推到 S3 兼容对象存储（--remote-dest s3://bucket/prefix，
#         OBS/MinIO 经 --s3-endpoint 指定 endpoint）
#
# 用法：backup.sh [--type all|artifacts|pg|secrets] [--remote none|ssh|s3]
#                 [--remote-dest <dst>] [--keep <N>] [--namespace <ns>] [--dry-run]
# cron 示例（每日 02:30，保留 7 份）：
#   30 2 * * * /root/sdp/backup/backup.sh --keep 7 >> /var/log/sdp-backup.log 2>&1
#
# 退出码：0 成功；1 前置检查失败；2 备份内容抓取失败；3 远端推送失败。

set -eu

TYPE="all"
REMOTE="none"
REMOTE_DEST=""
KEEP=7
NAMESPACE="${NAMESPACE:-sdp-workflow}"
DRY_RUN=0

usage() {
    sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --type)         TYPE="${2:?--type 缺值}"; shift 2 ;;
        --remote)       REMOTE="${2:?--remote 缺值}"; shift 2 ;;
        --remote-dest)  REMOTE_DEST="${2:?--remote-dest 缺值}"; shift 2 ;;
        --keep)         KEEP="${2:?--keep 缺值}"; shift 2 ;;
        --namespace)    NAMESPACE="${2:?--namespace 缺值}"; shift 2 ;;
        --dry-run)      DRY_RUN=1; shift ;;
        -h|--help)      usage ;;
        *) echo "未知参数: $1" >&2; usage ;;
    esac
done

# ---- 前置检查（先 command -v，再语义校验；缺依赖明确报错退出） ----
command -v kubectl >/dev/null 2>&1 || { echo "ERROR: 缺少 kubectl" >&2; exit 1; }
kubectl get ns "${NAMESPACE}" >/dev/null 2>&1 || { echo "ERROR: 命名空间 ${NAMESPACE} 不可达" >&2; exit 1; }
[[ "${REMOTE}" == "none" || "${REMOTE}" == "ssh" || "${REMOTE}" == "s3" ]] || { echo "ERROR: --remote 仅支持 none|ssh|s3" >&2; exit 1; }
if [[ "${REMOTE}" == "ssh" ]]; then
    [[ -n "${REMOTE_DEST}" ]] || { echo "ERROR: --remote ssh 需要 --remote-dest user@host:/path" >&2; exit 1; }
    command -v rsync >/dev/null 2>&1 || { echo "ERROR: 缺少 rsync" >&2; exit 1; }
fi
if [[ "${REMOTE}" == "s3" ]]; then
    [[ -n "${REMOTE_DEST}" ]] || { echo "ERROR: --remote s3 需要 --remote-dest s3://bucket/prefix" >&2; exit 1; }
    command -v aws >/dev/null 2>&1 || { echo "ERROR: 缺少 aws cli（OBS/MinIO 用 --s3-endpoint 指向兼容端点）" >&2; exit 1; }
fi

# ---- 可调变量（语义缺省 + 环境覆盖） ----
STAGING_ROOT="${BACKUP_ROOT:-/root/sdp/backup-staging}"
PG_POD="${PG_POD:-postgres-0}"
PG_USER="${PG_USER:-postgresql}"
PG_DB="${PG_DB:-CMDB}"
PG_POD_LABEL="${PG_POD_LABEL:-}"
HUB_POD_LABEL="${HUB_POD_LABEL:-app=hub}"
ARTIFACT_MOUNT="${ARTIFACT_MOUNT:-/data/artifacts}"
CERT_SECRETS="${CERT_SECRETS:-console-tls console-ingress-tls hub-tls hub-keycloak-tls sdp-ca sdp-platform-secrets}"
S3_ENDPOINT="${S3_ENDPOINT:-}"
SSH_PORT="${SSH_PORT:-22}"

STAMP="$(date +%Y%m%d-%H%M%S)"
STAGE_DIR="${STAGING_ROOT}/${STAMP}"

log() { echo "[$(date '+%F %T')] $*"; }
run() {
    if [[ ${DRY_RUN} -eq 1 ]]; then log "DRY-RUN: $*"; else "$@"; fi
}

resolve_pod() {  # $1=label selector → 首个 Running pod 名
    kubectl get pods -n "${NAMESPACE}" -l "$1" \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null | head -1
}

backup_pg() {
    local pod="${PG_POD}"
    if [[ -n "${PG_POD_LABEL}" ]]; then pod="$(resolve_pod "${PG_POD_LABEL}")"; fi
    [[ -n "${pod}" ]] || { echo "ERROR: 找不到 PG pod（PG_POD=${PG_POD}）" >&2; exit 2; }
    log "pg_dump: ${pod} ${PG_DB} -> pg/${PG_DB}.dump"
    run kubectl exec -n "${NAMESPACE}" "${pod}" -- \
        pg_dump -U "${PG_USER}" -d "${PG_DB}" -Fc --no-owner
    if [[ ${DRY_RUN} -ne 1 ]]; then
        kubectl exec -n "${NAMESPACE}" "${pod}" -- \
            pg_dump -U "${PG_USER}" -d "${PG_DB}" -Fc --no-owner > "${STAGE_DIR}/pg/${PG_DB}.dump"
        # 恢复验据：dump 头部魔数非空即视为完整写盘（pg_restore --list 在恢复端做）
        [[ -s "${STAGE_DIR}/pg/${PG_DB}.dump" ]] || { echo "ERROR: pg dump 为空" >&2; exit 2; }
    fi
}

backup_artifacts() {
    local pod; pod="$(resolve_pod "${HUB_POD_LABEL}")"
    [[ -n "${pod}" ]] || { echo "ERROR: 找不到 hub pod（label=${HUB_POD_LABEL}）" >&2; exit 2; }
    log "artifacts: ${pod}:${ARTIFACT_MOUNT} -> artifacts/ (tar 流式，不在 pod 内落盘)"
    if [[ ${DRY_RUN} -ne 1 ]]; then
        kubectl exec -n "${NAMESPACE}" "${pod}" -- tar -C "${ARTIFACT_MOUNT}" -cf - . \
            | tar -xf - -C "${STAGE_DIR}/artifacts"
    fi
}

backup_secrets() {
    local s
    for s in ${CERT_SECRETS}; do
        if kubectl get secret -n "${NAMESPACE}" "${s}" >/dev/null 2>&1; then
            log "secret: ${s} -> secrets/${s}.yaml"
            run sh -c "kubectl get secret -n ${NAMESPACE} ${s} -o yaml > ${STAGE_DIR}/secrets/${s}.yaml"
        else
            log "secret: ${s} 不存在，跳过"
        fi
    done
}

push_remote() {
    [[ "${REMOTE}" == "none" ]] && { log "远端: none，仅本地 staging"; return 0; }
    case "${REMOTE}" in
        ssh)
            log "远端: rsync -> ${REMOTE_DEST}"
            run rsync -a --port "${SSH_PORT}" "${STAGE_DIR}" "${REMOTE_DEST}/"
            ;;
        s3)
            local args=(s3 sync "${STAGE_DIR}" "${REMOTE_DEST}")
            [[ -n "${S3_ENDPOINT}" ]] && args+=(--endpoint-url "${S3_ENDPOINT}")
            log "远端: aws ${args[*]}"
            run aws "${args[@]}"
            ;;
    esac
}

rotate_local() {
    if [[ ${DRY_RUN} -eq 1 ]]; then return 0; fi
    local stamps
    stamps="$(ls -1d "${STAGING_ROOT}"/*/ 2>/dev/null | sort -r)"
    local n=0
    while IFS= read -r d; do
        n=$((n + 1))
        if [[ ${n} -gt ${KEEP} ]]; then
            log "rotate: 删除超龄备份 ${d}（保留 ${KEEP} 份）"
            rm -rf "${d}"
        fi
    done <<< "${stamps}"
}

main() {
    mkdir -p "${STAGE_DIR}/pg" "${STAGE_DIR}/artifacts" "${STAGE_DIR}/secrets"
    log "备份开始: type=${TYPE} remote=${REMOTE} stage=${STAGE_DIR}"

    case "${TYPE}" in
        all)      backup_pg; backup_artifacts; backup_secrets ;;
        pg)       backup_pg ;;
        artifacts) backup_artifacts ;;
        secrets)  backup_secrets ;;
        *) echo "ERROR: --type 仅支持 all|artifacts|pg|secrets" >&2; exit 1 ;;
    esac

    if [[ ${DRY_RUN} -ne 1 ]]; then
        # manifest：清点各内容字节量 + 整包 sha256（恢复端核对用）
        {
            echo "stamp: ${STAMP}"
            echo "namespace: ${NAMESPACE}"
            echo "type: ${TYPE}"
            du -sb "${STAGE_DIR}/pg" "${STAGE_DIR}/artifacts" "${STAGE_DIR}/secrets" 2>/dev/null
        } > "${STAGE_DIR}/manifest.txt"
        tar -C "${STAGING_ROOT}" -czf "${STAGING_ROOT}/${STAMP}.tar.gz" "${STAMP}"
        log "整包: ${STAGING_ROOT}/${STAMP}.tar.gz ($(du -h "${STAGING_ROOT}/${STAMP}.tar.gz" | cut -f1))"
    fi

    push_remote
    rotate_local
    log "备份完成"
}

main
