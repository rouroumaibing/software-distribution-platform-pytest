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

require_root() {
    if [[ "$(id -u)" -ne 0 ]]; then
        echo "this installer must run as root" >&2
        exit 1
    fi
}

prepare() {
    log "prepare: firewall / swap / selinux / kernel forwarding"
    systemctl stop firewalld 2>/dev/null || true
    systemctl disable firewalld 2>/dev/null || true
    sed -ri 's/^([^#].*)swap/#\1swap/' /etc/fstab || true
    swapoff -a 2>/dev/null || true
    setenforce 0 2>/dev/null || true
    sed -i 's/^SELINUX=enforcing$/SELINUX=permissive/' /etc/selinux/config || true

    modprobe br_netfilter 2>/dev/null || true
    grep -q '^modprobe br_netfilter$' /etc/profile 2>/dev/null || echo 'modprobe br_netfilter' >> /etc/profile
    cat > /etc/sysctl.d/kubernetes.conf <<'SYSEOF'
net.bridge.bridge-nf-call-ip6tables = 1
net.bridge.bridge-nf-call-iptables = 1
net.ipv4.ip_forward = 1
SYSEOF
    sysctl -p /etc/sysctl.d/kubernetes.conf >/dev/null
}

install_containerd() {
    if command -v containerd >/dev/null 2>&1; then
        log "containerd already present, skip"
    else
        log "install containerd.io"
        wget -q -O /etc/yum.repos.d/docker-ce.repo "${CONTAINERD_REPO}"
        yum makecache -q
        yum install -y containerd.io
        mkdir -p /etc/containerd
        containerd config default > /etc/containerd/config.toml
        sed -i 's/SystemdCgroup =.*/SystemdCgroup = true/g' /etc/containerd/config.toml
    fi
    systemctl enable --now containerd
}

install_kubeadm() {
    if command -v kubeadm >/dev/null 2>&1; then
        log "kubeadm present: $(kubeadm version -o short 2>/dev/null || true)"
    else
        log "install kubelet/kubeadm/kubectl from ${K8S_REPO}"
        local key_url="${K8S_REPO}/repodata/repomd.xml.key"
        cat > /etc/yum.repos.d/kubernetes.repo <<REPOEOF
[kubernetes]
name=Kubernetes
baseurl=${K8S_REPO}
enabled=1
gpgcheck=1
gpgkey=${key_url}
exclude=kubelet kubeadm kubectl cri-tools kubernetes-cni
REPOEOF
        yum install -y kubelet kubeadm kubectl --disableexcludes=kubernetes
    fi
    systemctl enable --now kubelet
}

align_sandbox_image() {
    log "align containerd sandbox_image with kubeadm pause image"
    local pause_image
    pause_image="$(kubeadm config images list | grep pause | tr -d '\n')"
    if [[ -z "${pause_image}" ]]; then
        echo "cannot resolve pause image from kubeadm config images list" >&2
        exit 1
    fi
    sed -i "s#sandbox_image =.*#sandbox_image = \"${pause_image}\"#g" /etc/containerd/config.toml
    systemctl restart containerd
}

main() {
    require_root
    prepare
    install_containerd
    install_kubeadm
    align_sandbox_image
    log "NODE PREPARED — ready to join with the command from master"
}

main "$@"
