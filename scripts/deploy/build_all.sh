#!/bin/bash
# 组件并行构建器（节点侧执行）。
#
# 与旧串行 build_all.sh 的差异：各组件 build.sh 互不依赖（各自打 buildkitd），
# 并行后冷路径墙钟 = 最慢单仓（hub ~61s），不再串行累加（~111s）。
# 构建完成后把 output/ 产物搬运到包目录（部署用例只认 /root/sdp/*.tar.gz——
# 历史坑：build.sh 产物落在 <repo>/output/，不搬运则用例永远选不到新包）。
#
# 用法见 usage()；亦可用环境变量给默认值：
#   SDP_BUILD_VERSION / SDP_BUILD_ARCH / SDP_WORKROOT / SDP_PACKAGE_DIR
set -eu

VERSION="${SDP_BUILD_VERSION:-26.12.0}"
ARCH="${SDP_BUILD_ARCH:-amd64}"
WORKROOT="${SDP_WORKROOT:-/root}"
PACKAGE_DIR="${SDP_PACKAGE_DIR:-/root/sdp}"
LOGDIR="${SDP_BUILD_LOGDIR:-/root/sdp/build-logs}"
SERIAL=0
COMPONENTS=(hub runner console)

usage() {
  cat <<USAGE
用法: build_all.sh [--version X.Y.Z] [--arch amd64|arm64]
              [--components hub,runner,console] [--serial]
              [--workroot /root] [--package-dir /root/sdp]
  --components   逗号分隔组件清单（默认 hub,runner,console）
  --serial       串行构建（buildkitd 并发异常时的回退位）
  其余参数覆盖默认路径/版本；环境变量 SDP_* 提供同义默认值。
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)     VERSION="${2:?--version 缺值}"; shift 2 ;;
    --arch)        ARCH="${2:?--arch 缺值}"; shift 2 ;;
    --components)  IFS=',' read -r -a COMPONENTS <<< "$2"; shift 2 ;;
    --serial)      SERIAL=1; shift ;;
    --workroot)    WORKROOT="${2:?--workroot 缺值}"; shift 2 ;;
    --package-dir) PACKAGE_DIR="${2:?--package-dir 缺值}"; shift 2 ;;
    -h|--help)     usage; exit 0 ;;
    *) echo "未知参数: $1" >&2; usage; exit 1 ;;
  esac
done

command -v nerdctl >/dev/null 2>&1 || { echo "缺少 nerdctl（build.sh 依赖 containerd 构建链）" >&2; exit 1; }
mkdir -p "${LOGDIR}" "${PACKAGE_DIR}"

# 并行段：每组件一个后台任务，日志落 ${LOGDIR}/<comp>.log
PIDS=()
NAMES=()
for comp in "${COMPONENTS[@]}"; do
  # issue #38：runner 执行镜像的构建资产已迁入 hub 仓 build/runner/
  # （源码 internal/runnerexec + cmd/runner），runner 仓退役；组件名保留
  # runner（交付包名 / EXEC_IMAGE 契约不变），目录映射到 hub 仓。
  if [[ "${comp}" == "runner" ]]; then
    repo="software-distribution-platform-hub"
  else
    repo="software-distribution-platform-${comp}"
  fi
  builddir="${WORKROOT}/${repo}/build/${comp}"
  if [[ ! -f "${builddir}/build.sh" ]]; then
    echo "SKIP: ${builddir}/build.sh 不存在（节点快照缺该仓？）" >&2
    exit 1
  fi
  log="${LOGDIR}/${comp}.log"
  echo "[build] ${comp} -> ${log}"
  if [[ "${SERIAL}" -eq 1 ]]; then
    ( cd "${builddir}" && ./build.sh "${VERSION}" --"${ARCH}" ) > "${log}" 2>&1
  else
    ( cd "${builddir}" && ./build.sh "${VERSION}" --"${ARCH}" ) > "${log}" 2>&1 &
    PIDS+=("${!}")
    NAMES+=("${comp}")
  fi
done

# 收割段：逐 pid wait 收集退出码，任一失败不中断其余收割
FAILED=()
if [[ "${SERIAL}" -ne 1 ]]; then
  for i in "${!PIDS[@]}"; do
    pid="${PIDS[$i]}"; name="${NAMES[$i]}"
    if wait "${pid}"; then
      echo "[ok]    ${name}"
    else
      echo "[FAIL]  ${name}（日志: ${LOGDIR}/${name}.log）"
      FAILED+=("${name}")
    fi
  done
fi

if [[ "${#FAILED[@]}" -gt 0 ]]; then
  echo "---- 失败组件日志尾部 ----"
  for name in "${FAILED[@]}"; do
    echo "== ${name} =="; tail -n 30 "${LOGDIR}/${name}.log" || true
  done
  exit 1
fi

# 搬运段：产物 cp 进包目录（部署用例的取包路径）
echo "[copy]  ${PACKAGE_DIR}/"
for comp in "${COMPONENTS[@]}"; do
  if [[ "${comp}" == "runner" ]]; then
    outdir="${WORKROOT}/software-distribution-platform-hub/output"
  else
    outdir="${WORKROOT}/software-distribution-platform-${comp}/output"
  fi
  ls "${outdir}"/"${comp}"_"${VERSION}"_"${ARCH}"_*.tar.gz >/dev/null 2>&1 || {
    echo "产物缺失: ${outdir}/${comp}_${VERSION}_${ARCH}_*.tar.gz" >&2; exit 1; }
  cp -f "${outdir}"/"${comp}"_"${VERSION}"_"${ARCH}"_*.tar.gz "${PACKAGE_DIR}/"
done

echo "ALL-BUILDS-DONE components=${COMPONENTS[*]} version=${VERSION} arch=${ARCH}"
