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
required_files=( minikube/service_payment.yml minikube/statefulset_payment.yml minikube/hpa_payment.yml minikube/netwrok_payment.yml minikube/ingress_payment.yml )
for f in "${required_files[@]}"; do
  [[ -f "$f" ]] || { echo "Missing required file: $f" >&2; exit 1; }
done
kubectl apply -f minikube/service_payment.yml
kubectl apply -f minikube/statefulset_payment.yml
kubectl apply -f minikube/hpa_payment.yml
kubectl apply -f minikube/netwrok_payment.yml
echo "Waiting for payment..."
kubectl rollout status statefulset/payment -n "$NAMESPACE" --timeout=180s
retry 5 kubectl apply -f minikube/ingress_payment.yml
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