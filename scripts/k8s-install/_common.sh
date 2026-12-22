#!/bin/bash
# Shared installer steps for install_master.sh and install_node.sh.
#
# Both scripts run on a freshly provisioned CentOS Stream 9 host and do the
# same four things before they diverge: prepare the host, install containerd,
# install kubelet/kubeadm/kubectl, and align containerd's sandbox image with
# kubeadm's pause image. Those four functions live here so a fix to one of
# them cannot land in only one script.
#
# This file is not executable on its own. The caller must define, before
# sourcing it:
#   K8S_REPO          kubeadm rpm repo base URL
#   CONTAINERD_REPO   docker-ce repo URL for containerd.io
#   log               a one-argument logging function (each script tags its
#                     own output with its role name)
# and is expected to have run `set -euo pipefail`.

require_root() {
    if [[ "$(id -u)" -ne 0 ]]; then
        echo "this installer must run as root" >&2
        exit 1
    fi
}

require_cmd() {
    command -v "$1" >/dev/null 2>&1 || { echo "required command missing: $1" >&2; exit 1; }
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
