#!/usr/bin/env bash
# M-3 冷/热构建分段计时（PERFORMANCE-100X §5）。
# 用法: build-bench.sh <hub|runner|console> <repo-root> [version]
#   冷跑：显式清空 SDP 共享缓存目录后构建；热跑：缓存就位直接构建。
#   分段时间经各仓 build.sh 的 stdout 行 + 整体 SECONDS 采样；产物
#   tmp/evidence/performance/build-bench-<comp>-<stamp>.json（pytest 仓内）
set -euo pipefail

comp="${1:?usage: build-bench.sh <hub|runner|console> <repo-root> [version]}"
repo="${2:?usage: build-bench.sh <hub|runner|console> <repo-root> [version]}"
version="${3:-}"
build_script="${repo}/build/${comp}/build.sh"
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

[ -x "${build_script}" ] || { echo "ERROR: ${build_script} 不可执行" >&2; exit 1; }

outdir="${script_dir}/../../tmp/evidence/performance"
mkdir -p "${outdir}"
stamp=$(date +%Y%m%dT%H%M%SZ)
result="${outdir}/build-bench-${comp}-${stamp}.json"

run_build() {  # $1=phase label；输出该跑总秒数
    local label="$1" start
    start=${SECONDS}
    if [ -n "${version}" ]; then
        "${build_script}" "${version}" > /tmp/build-bench-${comp}.log 2>&1
    else
        "${build_script}" > /tmp/build-bench-${comp}.log 2>&1
    fi
    echo $(( SECONDS - start ))
}

# 分段粗计：go build 段与镜像段从日志时间戳差值近似（build.sh 无逐段计时钩子，
# 以 grep 锚点行为准——需要更细分段时给 build.sh 加 SDP_BUILD_TIMING 再说）。
segment() {  # $1=锚点开始 $2=锚点结束 → 秒（日志无时间戳时返回空）
    grep -n "$1" /tmp/build-bench-${comp}.log | head -1 | cut -d: -f1
}

echo "== cold run（清 SDP 共享缓存）=="
rm -rf "${HOME}/.cache/sdp-build/go-build" "${HOME}/.cache/sdp-build/go-mod"
if [ "${comp}" = "console" ]; then
    # console 冷跑 = 无 node_modules + 空 pnpm store（依赖经 npmmirror 重拉）；
    # 不清则冷/热跑等价，缓存收益对比失真。
    store_dir="${SDP_PNPM_STORE_DIR:-${HOME}/.cache/sdp-build/pnpm-store}"
    rm -rf "${repo}/node_modules" "${store_dir}"
    export SDP_PNPM_STORE_DIR="${store_dir}"
fi
cold=$(run_build cold)

echo "== warm run（缓存命中）=="
warm=$(run_build warm)

go_build_lines=$(grep -c "== go build\|== pnpm build" /tmp/build-bench-${comp}.log || true)
cat > "${result}" <<EOF
{
  "component": "${comp}",
  "measuredAt": "${stamp}",
  "cold_seconds": ${cold},
  "warm_seconds": ${warm},
  "speedup": $(python3 -c "print(round(${cold} / max(${warm},1), 2))" 2>/dev/null || echo "n/a"),
  "log": "/tmp/build-bench-${comp}.log"
}
EOF
echo "result: ${result}"
cat "${result}"
