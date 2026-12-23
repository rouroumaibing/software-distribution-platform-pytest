#!/usr/bin/env bash
# Install the promtool CLI used by the alerting-rules validation test.
#
# promtool ships with Prometheus (single static binary). The test
# TestCase/ssh/test_ssh_ops_scripts.py::test_alerting_rules_yaml_syntax_valid_and_alerts_fire_as_expected
# needs one of two local backends: docker (pinned prom/prometheus image) or
# this promtool binary. This script provides the binary path.
#
# Primary path (macOS/Linux): pinned release tarball from the Prometheus
# project, promtool extracted into INSTALL_DIR. --via-brew switches macOS to
# `brew install prometheus` (may build from source with heavy dependencies —
# opt-in only).
#
# Usage:
#   install-promtool.sh [--version vX.Y.Z] [--install-dir DIR] [--via-brew] [--force]
set -euo pipefail

PROMTOOL_VERSION="${PROMTOOL_VERSION:-v3.4.1}"   # 与用例 PROMETHEUS_IMAGE 同源
DOWNLOAD_URL_BASE="${DOWNLOAD_URL_BASE:-https://github.com/prometheus/prometheus/releases/download}"
VIA_BREW=0
FORCE=0

if [ -w /usr/local/bin ]; then
    INSTALL_DIR="/usr/local/bin"
else
    INSTALL_DIR="${HOME}/.local/bin"
fi

usage() {
    sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version)     PROMTOOL_VERSION="${2:?--version 缺值}"; shift 2 ;;
        --install-dir) INSTALL_DIR="${2:?--install-dir 缺值}"; shift 2 ;;
        --via-brew)    VIA_BREW=1; shift ;;
        --force)       FORCE=1; shift ;;
        -h|--help)     usage 0 ;;
        *) echo "unknown option: $1" >&2; usage 1 ;;
    esac
done

if [[ "${FORCE}" -eq 0 ]] && command -v promtool >/dev/null 2>&1; then
    echo "OK: promtool already installed: $(command -v promtool)"
    promtool --version | head -2
    exit 0
fi

command -v curl >/dev/null 2>&1 || { echo "ERROR: curl not found" >&2; exit 1; }
mkdir -p "${INSTALL_DIR}"

OS="$(uname -s)"
if [[ "${OS}" == "Darwin" && "${VIA_BREW}" -eq 1 ]]; then
    command -v brew >/dev/null 2>&1 || { echo "ERROR: brew not found" >&2; exit 1; }
    brew install prometheus
else
    case "${OS}" in
        Darwin) OS_LOWER="darwin" ;;
        Linux)  OS_LOWER="linux" ;;
        *) echo "ERROR: unsupported OS: ${OS}" >&2; exit 1 ;;
    esac
    ARCH="$(uname -m)"
    case "${ARCH}" in
        x86_64)  ARCH="amd64" ;;
        aarch64|arm64) ARCH="arm64" ;;
        *) echo "ERROR: unsupported arch: ${ARCH}" >&2; exit 1 ;;
    esac
    # release tag 带 v 前缀，tarball 文件名不带（prometheus-3.4.1.darwin-amd64.tar.gz）
    VERSION_NO_V="${PROMTOOL_VERSION#v}"
    TARBALL="prometheus-${VERSION_NO_V}.${OS_LOWER}-${ARCH}.tar.gz"
    URL="${DOWNLOAD_URL_BASE}/${PROMTOOL_VERSION}/${TARBALL}"
    TMPPATH="$(mktemp -d)"
    trap 'rm -rf "${TMPPATH}"' EXIT
    echo "downloading ${URL}"
    curl -fSL --retry 3 -o "${TMPPATH}/${TARBALL}" "${URL}"
    tar -xzf "${TMPPATH}/${TARBALL}" -C "${TMPPATH}"
    install -m 0755 "${TMPPATH}/prometheus-${VERSION_NO_V}.${OS_LOWER}-${ARCH}/promtool" "${INSTALL_DIR}/promtool"
fi

command -v promtool >/dev/null 2>&1 || {
    echo "ERROR: promtool still not on PATH after install (INSTALL_DIR=${INSTALL_DIR})" >&2
    exit 1
}
echo "OK: $(promtool --version 2>&1 | head -1)"
