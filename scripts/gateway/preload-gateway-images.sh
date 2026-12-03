#!/usr/bin/env bash
# gateway 三镜像节点预载（节点直连 docker.io 不通的环境）：
# SWR 拉取 → ctr -n k8s.io retag 回 docker.io 原引用 → kubelet IfNotPresent 直接命中。
# 覆盖镜像（与 EG v1.6.1 消费的镜像对齐，源=SWR 备货）：
#   envoyproxy/gateway:v1.6.1 / envoyproxy/envoy:distroless-v1.36.3 /
#   envoyproxy/ratelimit:99d85510
# SWR 凭据从节点 /root/dockerlogin.txt 解析（docker login -u USER -p PASS REGISTRY），
# 脚本不落任何密钥。幂等：DS 覆盖式 apply + ctr pull 自带去重。
#
# 用法：
#   ./preload-gateway-images.sh [--image-prefix swr.cn-north-4.myhuaweicloud.com/sdp-2026] \
#       [--dockerlogin-file /root/dockerlogin.txt] [--timeout 600]
# 退出码：0=全部节点镜像就位；非 0=凭据缺失/预载超时/镜像缺失
set -euo pipefail

IMAGE_PREFIX="swr.cn-north-4.myhuaweicloud.com/sdp-2026"
DOCKERLOGIN_FILE="/root/dockerlogin.txt"
TIMEOUT=600
PRELOAD_NS="sdp-image-preload"
DS_NAME="gw-preload"

usage() {
    sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --image-prefix)     IMAGE_PREFIX="${2:?--image-prefix 缺值}"; shift 2 ;;
        --dockerlogin-file) DOCKERLOGIN_FILE="${2:?--dockerlogin-file 缺值}"; shift 2 ;;
        --timeout)          TIMEOUT="${2:?--timeout 缺值}"; shift 2 ;;
        -h|--help) usage ;;
        *) echo "ERROR: 未知参数 $1" >&2; usage ;;
    esac
done

[[ -s "${DOCKERLOGIN_FILE}" ]] || { echo "ERROR: dockerlogin 文件不存在或为空: ${DOCKERLOGIN_FILE}" >&2; exit 1; }
for tool in kubectl ctr python3; do
    command -v "${tool}" >/dev/null 2>&1 || { echo "ERROR: 缺依赖命令 ${tool}" >&2; exit 1; }
done

# 解析 docker login 行（-u 后为用户名，-p 后为密码，末尾为 registry 地址）
LOGIN_LINE=$(grep '^docker login' "${DOCKERLOGIN_FILE}" | head -1)
SWR_USER=$(printf '%s' "${LOGIN_LINE}" | python3 -c "import re,sys; m=re.search(r'-u\s+(\S+)\s+-p\s+(\S+)', sys.stdin.read()); print(m.group(1) if m else '')")
SWR_PASS=$(printf '%s' "${LOGIN_LINE}" | python3 -c "import re,sys; m=re.search(r'-u\s+(\S+)\s+-p\s+(\S+)', sys.stdin.read()); print(m.group(2) if m else '')")
[[ -n "${SWR_USER}" && -n "${SWR_PASS}" ]] || { echo "ERROR: 无法从 ${DOCKERLOGIN_FILE} 解析凭据" >&2; exit 1; }

# 预载 DaemonSet：特权挂 containerd sock，SWR pull 后 retag 回 docker.io 引用
kubectl create ns "${PRELOAD_NS}" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl -n "${PRELOAD_NS}" create secret generic swr-plain \
    --from-literal=user="${SWR_USER}" --from-literal=pass="${SWR_PASS}" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl -n "${PRELOAD_NS}" create secret docker-registry swr-cred \
    --docker-server="${IMAGE_PREFIX%%/*}" \
    --docker-username="${SWR_USER}" --docker-password="${SWR_PASS}" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null

cat <<EOF | kubectl apply -f - >/dev/null
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: gw-preload
  namespace: ${PRELOAD_NS}
spec:
  selector:
    matchLabels: {app: gw-preload}
  template:
    metadata:
      labels: {app: gw-preload}
    spec:
      imagePullSecrets: [{name: swr-cred}]
      tolerations:
      - operator: Exists
      hostNetwork: true
      containers:
      - name: preload
        image: ${IMAGE_PREFIX}/ctr-loader:1.0
        imagePullPolicy: IfNotPresent
        command: ["/bin/bash", "-c"]
        args:
        - |
          set -e
          USER=\$(cat /etc/swr/user); PASS=\$(cat /etc/swr/pass)
          pull_and_tag() {
            src="\$1"; dst="\$2"
            ctr -n k8s.io images pull --user "\$USER:\$PASS" "\$src" >/dev/null 2>&1
            ctr -n k8s.io images tag "\$src" "\$dst" 2>/dev/null \\
              || ctr -n k8s.io images tag --force "\$src" "\$dst" >/dev/null
          }
          pull_and_tag ${IMAGE_PREFIX}/envoy-gateway:v1.6.1 docker.io/envoyproxy/gateway:v1.6.1
          pull_and_tag ${IMAGE_PREFIX}/envoy-proxy:distroless-v1.36.3 docker.io/envoyproxy/envoy:distroless-v1.36.3
          pull_and_tag ${IMAGE_PREFIX}/envoy-ratelimit:99d85510 docker.io/envoyproxy/ratelimit:99d85510
          echo PRELOAD-DONE
          sleep infinity
        securityContext:
          privileged: true
        volumeMounts:
        - {name: sock, mountPath: /var/run/containerd/containerd.sock}
        - {name: swr, mountPath: /etc/swr, readOnly: true}
      volumes:
      - name: sock
        hostPath: {path: /var/run/containerd/containerd.sock, type: Socket}
      - name: swr
        secret: {secretName: swr-plain}
EOF

kubectl -n "${PRELOAD_NS}" rollout status ds/gw-preload --timeout="${TIMEOUT}s" >/dev/null

# 逐节点校验三个 docker.io 引用均已入 containerd k8s.io ns
FAIL=0
for POD in $(kubectl -n "${PRELOAD_NS}" get pods -o name); do
    NODE=$(kubectl -n "${PRELOAD_NS}" get "${POD}" -o jsonpath='{.spec.nodeName}')
    CNT=$(kubectl -n "${PRELOAD_NS}" exec "${POD}" -- ctr -n k8s.io images ls -q 2>/dev/null \
        | grep -c '^docker.io/envoyproxy/' || true)
    if [ "${CNT}" -ge 3 ]; then
        echo "node ${NODE}: images=${CNT} ok"
    else
        echo "node ${NODE}: images=${CNT} MISSING" >&2
        FAIL=1
    fi
done
[ "${FAIL}" -eq 0 ] || exit 1

echo "GATEWAY-PRELOAD-OK"
