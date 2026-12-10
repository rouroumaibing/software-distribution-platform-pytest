#!/usr/bin/env bash
# SeaweedFS 短生命周期对端（backup.sh --remote s3 形态的部署节点本地真跑依赖）。
#
# 在部署节点上起一个一次性 SeaweedFS（S3 兼容对象存储，单二进制 weed）+
# 自举 aws cli，供 backup.sh --remote s3 真跑验证；--teardown 幂等回收进程
# 与数据目录。选型说明：MinIO 开源版已归档停发（dl.min.io 410）、镜像代理
# 对 minio 拉取 403——SeaweedFS 为活跃单二进制 S3 兼容实现，节点禁 docker
# 约束下以 nohup 进程形态运行（先例=节点长命令 nohup + pgrep 存活检查）。
# aws cli 安装包 zip 由调用方预先放置（下载归驱动侧，本脚本不联网下载）。
# 幂等可重入：进程/桶/aws cli 已在位则复用。
#
# 用法：
#   ./s3-endpoint-ephemeral.sh --ensure --weed-bin <weed二进制> \
#       [--awscli-zip /tmp/awscliv2.zip] [--port 9000] [--bucket sdp-backup-test]
#   ./s3-endpoint-ephemeral.sh --teardown [--port 9000]
# 退出码：0=就绪（或已回收）；非 0=前置缺失或启动失败（stderr 带诊断）。
#
# 凭据约定：S3 网关匿名可读写（weed 默认 identity 全放行），aws cli 侧用
# 占位凭据（AK=AKIAIOSFODNN7 风格占位）；仅 127.0.0.1 回环监听，不暴露外网。
set -euo pipefail

ACTION=""
WEED_BIN=""
WEED_INSTALL="/usr/local/bin/weed"
AWSCLI_ZIP="/tmp/awscliv2.zip"
PORT="9000"
BUCKET="sdp-backup-test"
DATA_DIR="/tmp/sdp-s3-endpoint-data"
PID_FILE="/tmp/sdp-s3-endpoint.pid"
LOG_FILE="/tmp/sdp-s3-endpoint.log"

usage() {
    sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --ensure)     ACTION="ensure"; shift ;;
        --teardown)   ACTION="teardown"; shift ;;
        --weed-bin)   WEED_BIN="${2:?--weed-bin 缺值}"; shift 2 ;;
        --awscli-zip) AWSCLI_ZIP="${2:?--awscli-zip 缺值}"; shift 2 ;;
        --port)       PORT="${2:?--port 缺值}"; shift 2 ;;
        --bucket)     BUCKET="${2:?--bucket 缺值}"; shift 2 ;;
        -h|--help)    usage ;;
        *) echo "ERROR: 未知参数 $1" >&2; usage ;;
    esac
done
[[ -n "${ACTION}" ]] || usage

need() { command -v "$1" >/dev/null 2>&1 || { echo "ERROR: 缺少命令 $1" >&2; exit 2; }; }

proc_running() {
    [[ -f "${PID_FILE}" ]] && kill -0 "$(cat "${PID_FILE}")" 2>/dev/null
}

do_teardown() {
    if proc_running; then
        kill "$(cat "${PID_FILE}")" && echo "TEARDOWN: weed process $(cat "${PID_FILE}") killed"
    else
        # PID 文件丢失但进程仍在的兜底（pgrep 按命令行特征匹配）
        # pkill 模式用 [r] 方括号防自匹配（bash -c 命令串含同字样会被误杀）
        pkill -f "weed serve[r] -dir ${DATA_DIR}" 2>/dev/null && echo "TEARDOWN: weed killed via pkill" \
            || echo "TEARDOWN: no weed process (nothing to do)"
    fi
    rm -f "${PID_FILE}"
    rm -rf "${DATA_DIR}"
    echo "TEARDOWN: data dir ${DATA_DIR} removed"
}

do_ensure() {
    need curl
    # 1) weed 二进制就位（调用方已把单二进制放到 --weed-bin 指向路径）
    if command -v weed >/dev/null 2>&1 || [[ -x "${WEED_INSTALL}" ]]; then
        echo "ENSURE: weed already installed"
    else
        [[ -n "${WEED_BIN}" && -s "${WEED_BIN}" ]] || {
            echo "ERROR: weed binary required: pass --weed-bin <file>" >&2
            exit 2
        }
        install -m 0755 "${WEED_BIN}" "${WEED_INSTALL}"
        echo "ENSURE: weed installed to ${WEED_INSTALL}"
    fi

    # 2) aws cli 自举（已装则跳过；zip 由调用方放置）
    if ! command -v aws >/dev/null 2>&1; then
        command -v unzip >/dev/null 2>&1 || { echo "ERROR: 缺少 unzip（aws cli zip 解包依赖）" >&2; exit 2; }
        [[ -f "${AWSCLI_ZIP}" ]] || {
            echo "ERROR: aws cli absent and --awscli-zip missing: ${AWSCLI_ZIP}" >&2
            exit 2
        }
        echo "ENSURE: installing aws cli from ${AWSCLI_ZIP}"
        unzip -qo "${AWSCLI_ZIP}" -d /tmp/awscli-install
        /tmp/awscli-install/aws/install >/dev/null
        rm -rf /tmp/awscli-install
    fi
    aws --version

    # 3) 起 SeaweedFS（master+volume+s3 同进程；已跑则复用）
    if proc_running; then
        echo "ENSURE: weed already running (pid=$(cat "${PID_FILE}"))"
    else
        # -s3 是布尔开关（仅给 -s3.port 不启用组件，实测 s3 网关不监听）；s3 网关
        # 依赖 filer，-filer 必须同给；setsid 脱离 SSH 会话（paramiko 关 channel
        # 会给进程组发信号，裸 nohup 仍被优雅杀掉）
        mkdir -p "${DATA_DIR}"
        setsid "${WEED_INSTALL}" server -dir "${DATA_DIR}" \
            -ip 127.0.0.1 -ip.bind 127.0.0.1 \
            -master.volumeSizeLimitMB 1024 \
            -filer -s3 -s3.port "${PORT}" \
            > "${LOG_FILE}" 2>&1 < /dev/null &
        echo $! > "${PID_FILE}"
        echo "ENSURE: weed started (pid=$(cat "${PID_FILE}"), log=${LOG_FILE})"
    fi

    # 4) S3 就绪等待（s3 网关 HTTP 探活）
    local i=0
    while [[ "${i}" -lt 60 ]]; do
        curl -sf --max-time 3 "http://127.0.0.1:${PORT}/" >/dev/null 2>&1 && break
        proc_running || { echo "ERROR: weed exited unexpectedly, log tail:" >&2; tail -20 "${LOG_FILE}" >&2; exit 3; }
        sleep 1; i=$((i + 1))
    done
    curl -sf --max-time 3 "http://127.0.0.1:${PORT}/" >/dev/null 2>&1 || {
        echo "ERROR: s3 gateway not ready in 60s, log tail:" >&2
        tail -20 "${LOG_FILE}" >&2
        exit 3
    }
    echo "ENSURE: s3 gateway ready on http://127.0.0.1:${PORT}"

    # 5) 桶幂等创建（匿名写放行，aws cli 用占位凭据）
    export AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI \
        AWS_EC2_METADATA_DISABLED=true
    if aws --endpoint-url "http://127.0.0.1:${PORT}" s3 ls "s3://${BUCKET}" >/dev/null 2>&1; then
        echo "ENSURE: bucket ${BUCKET} already exists"
    else
        aws --endpoint-url "http://127.0.0.1:${PORT}" s3 mb "s3://${BUCKET}" >/dev/null
        echo "ENSURE: bucket ${BUCKET} created"
    fi

    echo "S3-ENDPOINT-READY endpoint=http://127.0.0.1:${PORT} bucket=${BUCKET}"
}

case "${ACTION}" in
    ensure)   do_ensure ;;
    teardown) do_teardown ;;
esac
