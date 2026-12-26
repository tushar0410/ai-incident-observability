#!/usr/bin/env bash
# Deploys the operator through Argo CD in a kind cluster and waits for Synced and Healthy.
# Usage: REVISION=<pushed commit or branch> scripts/argocd-e2e.sh
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER=incident-operator-argocd
IMAGE=incident-operator:e2e
ARGOCD_VERSION=v3.1.0
export KUBECONFIG
KUBECONFIG=$(mktemp)

finish() {
  code=$?
  if [ "$code" -ne 0 ]; then
    kubectl -n argocd get applications -o yaml || true
    kubectl get pods -A || true
  fi
  kind delete cluster --name "$CLUSTER" -q || true
  rm -f "$KUBECONFIG"
  exit "$code"
}
trap finish EXIT

kind create cluster --name "$CLUSTER" --wait 120s -q
docker build -q -t "$IMAGE" . >/dev/null
kind load docker-image "$IMAGE" --name "$CLUSTER" -q

kubectl create namespace argocd
kubectl apply -n argocd --server-side -f \
  "https://raw.githubusercontent.com/argoproj/argo-cd/$ARGOCD_VERSION/manifests/install.yaml" >/dev/null
# argocd-server creates the default project and the server.secretkey the controller needs.
kubectl -n argocd rollout status deployment/argocd-server --timeout=240s
kubectl -n argocd wait appproject/default --for=create --timeout=60s
kubectl -n argocd rollout status deployment/argocd-repo-server --timeout=240s
kubectl -n argocd rollout status statefulset/argocd-application-controller --timeout=240s

# Use the committed Application, pointed at this revision and the locally built image.
kubectl patch --local -f deploy/argocd/application.yaml --type merge -o yaml -p '{"spec":{"source":{
  "targetRevision":"'"${REVISION:?}"'",
  "helm":{"parameters":[
    {"name":"image.repository","value":"'"${IMAGE%:*}"'"},
    {"name":"image.tag","value":"'"${IMAGE#*:}"'"}]}}}}' | kubectl apply -f -

kubectl -n argocd wait application/incident-operator --for=jsonpath='{.status.sync.status}'=Synced --timeout=240s
kubectl -n argocd wait application/incident-operator --for=jsonpath='{.status.health.status}'=Healthy --timeout=240s
kubectl -n incident-operator rollout status deployment/incident-operator --timeout=60s
