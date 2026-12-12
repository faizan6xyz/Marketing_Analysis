#!/usr/bin/env bash
set -Eeuo pipefail
NAMESPACE="leo-social"
trap 'echo "ERROR: deployment failed at line $LINENO." >&2' ERR
retry() {
  local tries="$1"; shift
  local n=1
  until "$@"; do
    if (( n >= tries )); then return 1; fi
    echo "Retrying ($n/$tries): $*"
    n=$((n + 1))
    sleep 5
  done
}
for cmd in minikube kubectl; do
  command -v "$cmd" >/dev/null 2>&1 || { echo "Missing required command: $cmd" >&2; exit 1; }
done
required_files=( minikube/service_webhook.yml minikube/hpa_webhook.yml minikube/stateful_webhook.yml minikube/network_webhook.yml minikube/ingresswebhook.yml)
for f in "${required_files[@]}"; do
  [[ -f "$f" ]] || { echo "Missing required file: $f" >&2; exit 1; }
done
kubectl apply -f minikube/service_webhook.yml
kubectl apply -f minikube/hpa_webhook.yml
kubectl apply -f minikube/stateful_webhook.yml
kubectl apply -f minikube/network_webhook.yml
echo "Waiting for webhook..."
kubectl rollout status statefulset/webhook -n "$NAMESPACE" --timeout=180s
retry 5 kubectl apply -f minikube/ingresswebhook.yml
echo
echo "Deployment completed!"
kubectl get pods -n "$NAMESPACE" -o wide
kubectl get services -n "$NAMESPACE"
kubectl get ingress -n "$NAMESPACE"
cat <<'EOF'
NOTE: with the rootless podman driver the ingress is not reachable on the node IP
from the host. Run `minikube tunnel` in another terminal, or use:
  kubectl port-forward -n ingress-nginx svc/ingress-nginx-controller 8080:80
EOF