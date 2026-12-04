#!/bin/bash
# Install a single-master Kubernetes v1.33 cluster on CentOS Stream 9.
# Generic ECS installer: no credentials, no host addresses, no image tags
# pinned to a private registry. All site-specific values are CLI parameters.
#
# Usage:
#   bash install_master.sh \
#     --pod-cidr <pod-cidr> \
#     --service-cidr <service-cidr> \
#     --k8s-repo https://pkgs.k8s.io/core:/stable:/v1.33/rpm \
#     --containerd-repo https://download.docker.com/linux/centos/docker-ce.repo \
#     --monitoring           # install Prometheus stack + Hubble dashboard

set -euo pipefail

POD_CIDR=""
SERVICE_CIDR=""
K8S_REPO="https://pkgs.k8s.io/core:/stable:/v1.33/rpm"
CONTAINERD_REPO="https://download.docker.com/linux/centos/docker-ce.repo"
INSTALL_MONITORING=0
ADVERTISE_IFACE=""

usage() {
    cat <<'USAGE'
Usage: install_master.sh [options]
  --pod-cidr <cidr>        Pod network CIDR (required)
  --service-cidr <cidr>    Service CIDR (required)
  --k8s-repo <url>         kubeadm rpm repo base (default pkgs.k8s.io v1.33)
  --containerd-repo <url>  docker-ce repo for containerd.io
  --iface <name>           interface for apiserver advertise IP (default: default-route source)
  --monitoring             install Prometheus stack + Hubble dashboard
  -h, --help               show this help
USAGE
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --pod-cidr) POD_CIDR="${2:?--pod-cidr needs a value}"; shift 2 ;;
        --service-cidr) SERVICE_CIDR="${2:?--service-cidr needs a value}"; shift 2 ;;
        --k8s-repo) K8S_REPO="${2:?--k8s-repo needs a value}"; shift 2 ;;
        --containerd-repo) CONTAINERD_REPO="${2:?--containerd-repo needs a value}"; shift 2 ;;
        --iface) ADVERTISE_IFACE="${2:?--iface needs a value}"; shift 2 ;;
        --monitoring) INSTALL_MONITORING=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown option: $1" >&2; usage; exit 1 ;;
    esac
done

if [[ -z "${POD_CIDR}" || -z "${SERVICE_CIDR}" ]]; then
    echo "--pod-cidr and --service-cidr are required" >&2
    usage
    exit 1
fi

log() { echo "[install_master] $*"; }

require_root() {
    if [[ "$(id -u)" -ne 0 ]]; then
        echo "this installer must run as root" >&2
        exit 1
    fi
}

require_cmd() {
    command -v "$1" >/dev/null 2>&1 || { echo "required command missing: $1" >&2; exit 1; }
}

# Advertise IP: prefer explicit iface; otherwise default-route source address.
# Uses the token after "src" rather than $NF (some kernels append "uid 0").
detect_advertise_ip() {
    local ip
    if [[ -n "${ADVERTISE_IFACE}" ]]; then
        ip="$(ip -4 -o addr show dev "${ADVERTISE_IFACE}" | awk '{print $4}' | cut -d/ -f1 | head -1)"
    else
        ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") {print $(i + 1); break}}')"
    fi
    if [[ -z "${ip}" ]]; then
        echo "cannot resolve advertise IP; pass --iface <name>" >&2
        exit 1
    fi
    printf '%s' "${ip}"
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
    kubeadm config images pull
}

init_cluster() {
    local ip
    ip="$(detect_advertise_ip)"
    log "kubeadm init: advertise=${ip} pod=${POD_CIDR} service=${SERVICE_CIDR}"
    # kube-proxy is replaced by Cilium in kube-proxy-free mode.
    kubeadm init \
        --apiserver-advertise-address="${ip}" \
        --service-cidr="${SERVICE_CIDR}" \
        --pod-network-cidr="${POD_CIDR}" \
        --skip-phases=addon/kube-proxy

    mkdir -p "${HOME}/.kube"
    cp -i /etc/kubernetes/admin.conf "${HOME}/.kube/config"
    chown "$(id -u):$(id -g)" "${HOME}/.kube/config"
    kubectl cluster-info
}

install_helm() {
    if command -v helm >/dev/null 2>&1; then
        log "helm present: $(helm version --short 2>/dev/null || true)"
        return
    fi
    log "install helm"
    local tmp_script
    tmp_script="$(mktemp)"
    trap 'rm -f "${tmp_script}"' RETURN
    curl -fsSL -o "${tmp_script}" https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3
    chmod 700 "${tmp_script}"
    bash "${tmp_script}"
}

init_helm_repos() {
    log "add helm repos"
    helm repo add cilium https://helm.cilium.io/ 2>/dev/null || true
    helm repo add kube-prometheus-stack https://prometheus-community.github.io/helm-charts 2>/dev/null || true
    helm repo update
}

install_cilium() {
    log "install Cilium (kube-proxy-free, Hubble enabled)"
    local api_ip api_port
    api_ip="$(kubectl get ep kubernetes -o jsonpath='{.subsets..addresses..ip}')"
    api_port="$(kubectl get ep kubernetes -o jsonpath='{.subsets..ports..port}')"
    helm install cilium cilium/cilium \
        --namespace kube-system \
        --set kubeProxyReplacement=true \
        --set "k8sServiceHost=${api_ip}" \
        --set "k8sServicePort=${api_port}" \
        --set hubble.enabled=true \
        --set hubble.relay.enabled=true \
        --set hubble.ui.enabled=true
}

install_prometheus() {
    log "install kube-prometheus-stack"
    kubectl create ns monitoring 2>/dev/null || true
    helm install kube-prometheus-stack kube-prometheus-stack/kube-prometheus-stack \
        --namespace monitoring --wait=false
    kubectl get svc kube-prometheus-stack-prometheus -n monitoring -o yaml \
        | sed 's/type: ClusterIP/type: NodePort/' | kubectl replace -f -
    kubectl get svc kube-prometheus-stack-grafana -n monitoring -o yaml \
        | sed 's/type: ClusterIP/type: NodePort/' | kubectl replace -f -
}

update_cilium_monitoring() {
    log "wire Cilium/Hubble metrics into Prometheus"
    helm upgrade cilium cilium/cilium \
        --namespace kube-system \
        --reuse-values \
        --set 'hubble.metrics.enabled={dns,drop,tcp,flow,icmp,http}' \
        --set hubble.metrics.serviceMonitor.enabled=true \
        --set hubble.metrics.serviceMonitor.labels.release=kube-prometheus-stack \
        --set hubble.relay.prometheus.enabled=true \
        --set hubble.relay.prometheus.serviceMonitor.enabled=true \
        --set hubble.relay.prometheus.serviceMonitor.labels.release=kube-prometheus-stack
    kubectl get svc hubble-ui -n kube-system -o yaml \
        | sed 's/type: ClusterIP/type: NodePort/' | kubectl replace -f -
}

import_hubble_dashboard() {
    log "import Hubble dashboard into Grafana"
    local tmp_dir
    tmp_dir="$(mktemp -d)"
    trap 'rm -rf "${tmp_dir}"' RETURN
    curl -fsSL -o "${tmp_dir}/monitoring-example.yaml" \
        https://raw.githubusercontent.com/cilium/cilium/refs/heads/main/examples/kubernetes/addons/prometheus/monitoring-example.yaml
    awk '/^  hubble-dashboard.json:/{flag=1;next}/^---$/{flag=0}flag' "${tmp_dir}/monitoring-example.yaml" \
        | sed 's/^    //' > "${tmp_dir}/hubble-dashboard.json"
    sed -i '/"uid":/d;/"id":/d' "${tmp_dir}/hubble-dashboard.json"
    printf '{"dashboard": %s, "overwrite": true, "inputs": [], "folderId": 0}' \
        "$(cat "${tmp_dir}/hubble-dashboard.json")" > "${tmp_dir}/formatted-hubble-dashboard.json"

    local grafana_passwd grafana_port grafana_url http_code
    grafana_passwd="$(kubectl get secret --namespace monitoring kube-prometheus-stack-grafana \
        -o jsonpath='{.data.admin-password}' | base64 --decode; echo)"
    grafana_port="$(kubectl get svc kube-prometheus-stack-grafana -n monitoring \
        -o jsonpath='{.spec.ports..nodePort}')"
    grafana_url="$(kubectl get nodes -o jsonpath='{.items[0].status.addresses[0].address}')"
    log "waiting for Grafana to start"
    sleep 20
    http_code="$(curl -s -X POST -H 'Content-Type: application/json' \
        -u "admin:${grafana_passwd}" \
        "http://${grafana_url}:${grafana_port}/api/dashboards/db" \
        -d "@${tmp_dir}/formatted-hubble-dashboard.json" -o /dev/null -w '%{http_code}')"
    if [[ "${http_code}" == "200" ]]; then
        log "Hubble dashboard imported"
    else
        log "WARN: Hubble dashboard import returned HTTP ${http_code} (non-blocking)"
    fi
}

main() {
    require_root
    require_cmd ip
    prepare
    install_containerd
    install_kubeadm
    align_sandbox_image
    init_cluster
    install_helm
    init_helm_repos
    install_cilium
    if [[ "${INSTALL_MONITORING}" -eq 1 ]]; then
        install_prometheus
        update_cilium_monitoring
        import_hubble_dashboard
    fi
    local join_cmd
    join_cmd="$(kubeadm token create --print-join-command 2>/dev/null || true)"
    log "MASTER READY"
    log "join command (also regenerable via kubeadm token create --print-join-command on master):"
    echo "${join_cmd}"
}

main "$@"
