#!/bin/bash
# Prepare a CentOS Stream 9 host as a Kubernetes v1.33 worker node.
# Joining is intentionally NOT done here: the pytest case obtains a fresh
# `kubeadm join` command from the master at runtime (token is regenerable).
# Generic ECS installer: no credentials, no host addresses in this file.
#
# Usage:
#   bash install_node.sh \
#     --k8s-repo https://pkgs.k8s.io/core:/stable:/v1.33/rpm \
#     --containerd-repo https://download.docker.com/linux/centos/docker-ce.repo

set -euo pipefail

K8S_REPO="https://pkgs.k8s.io/core:/stable:/v1.33/rpm"
CONTAINERD_REPO="https://download.docker.com/linux/centos/docker-ce.repo"

usage() {
    cat <<'USAGE'
Usage: install_node.sh [options]
  --k8s-repo <url>         kubeadm rpm repo base (default pkgs.k8s.io v1.33)
  --containerd-repo <url>  docker-ce repo for containerd.io
  -h, --help               show this help
USAGE
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --k8s-repo) K8S_REPO="${2:?--k8s-repo needs a value}"; shift 2 ;;
        --containerd-repo) CONTAINERD_REPO="${2:?--containerd-repo needs a value}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown option: $1" >&2; usage; exit 1 ;;
    esac
done

log() { echo "[install_node] $*"; }

# Shared steps (require_root / prepare / install_containerd / install_kubeadm /
# align_sandbox_image) live in _common.sh next to this script.
# shellcheck source=_common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

main() {
    require_root
    prepare
    install_containerd
    install_kubeadm
    align_sandbox_image
    log "NODE PREPARED — ready to join with the command from master"
}

main "$@"
