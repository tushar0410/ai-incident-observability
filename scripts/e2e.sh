#!/usr/bin/env bash
# Breaks real workloads in a kind cluster and checks that the operator recovers them.
# Usage: scripts/e2e.sh
#   KEEP_CLUSTER=1      leave the cluster running afterwards
#   KIND_CONFIG=<file>  use a custom kind configuration
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER=incident-operator-e2e
NS=incident-operator
IMAGE=incident-operator:e2e
API=http://127.0.0.1:18080
export KUBECONFIG
KUBECONFIG=$(mktemp)

finish() {
  code=$?
  if [ "$code" -ne 0 ]; then
    echo "--- FAILED: operator logs and incidents"
    kubectl -n "$NS" logs deploy/incident-operator --tail=80 || true
    curl -s "$API/incidents" | jq . || true
    kubectl -n demo get pods || true
  fi
  kill "${FORWARD_PID:-}" 2>/dev/null || true
  if [ -z "${KEEP_CLUSTER:-}" ]; then
    kind delete cluster --name "$CLUSTER" -q || true
    rm -f "$KUBECONFIG"
  else
    echo "Cluster kept. export KUBECONFIG=$KUBECONFIG"
  fi
  exit "$code"
}
trap finish EXIT

step() { printf '\n=== %s\n' "$*"; }

incident() { curl -sf "$API/incidents?namespace=demo" | jq -c --arg n "$1" 'map(select(.name == $n))[0] // empty'; }

# expect <workload> <failure> <status>: wait for the incident, then print its timeline.
expect() {
  for _ in $(seq 90); do
    found=$(incident "$1" || true)
    if [ -n "$found" ] && [ "$(jq -r .status <<<"$found")" = "$3" ]; then
      [ "$(jq -r .failure <<<"$found")" = "$2" ] || { echo "wrong failure: $found"; return 1; }
      curl -sf "$API/incidents/$(jq -r .id <<<"$found")" |
        jq -r '.opened_at as $t | .timeline[] | "  +\(.at - $t | floor)s\t\(.type)\t\(.message)"'
      return 0
    fi
    sleep 2
  done
  echo "timed out waiting for $1 to be $3; last seen: ${found:-nothing}"
  return 1
}

equals() { [ "$1" = "$2" ] || { echo "expected '$2', got '$1'"; return 1; }; }

# workload <name> <policy label>: a healthy two-replica Deployment.
workload() {
  kubectl apply -f - >/dev/null <<EOF
apiVersion: apps/v1
kind: Deployment
metadata: {name: $1, namespace: demo}
spec:
  replicas: 2
  progressDeadlineSeconds: ${3:-600}
  selector: {matchLabels: {app: $1}}
  template:
    metadata: {labels: {app: $1, remediate: "$2"}}
    spec:
      terminationGracePeriodSeconds: 0
      containers:
        - name: app
          image: busybox:1.36
          command: [sleep, infinity]
          resources: {limits: {memory: 48Mi}, requests: {cpu: 1m}}
EOF
}

break_with() { kubectl -n demo patch deployment "$1" --type json -p "$2" >/dev/null; }
field() { kubectl -n demo get deployment "$1" -o jsonpath="{.spec$2}"; }
C=/spec/template/spec/containers/0

step "Create cluster and install the chart"
kind create cluster --name "$CLUSTER" --wait 120s -q ${KIND_CONFIG:+--config "$KIND_CONFIG"}
docker build -q -t "$IMAGE" . >/dev/null
kind load docker-image "$IMAGE" --name "$CLUSTER" -q
kubectl create namespace "$NS" >/dev/null
kubectl -n "$NS" create secret generic incident-operator-webhook \
  --from-literal=token="$(head -c 24 /dev/urandom | base64 | tr -d '/+=')" >/dev/null
helm install incident-operator charts/incident-operator -n "$NS" --wait --timeout 3m \
  --set image.repository="${IMAGE%:*}",image.tag="${IMAGE#*:}" \
  --set operator.sweepIntervalSeconds=5,operator.stabilizationSeconds=10 \
  --set operator.pendingGraceSeconds=5 \
  --set webhook.existingSecret=incident-operator-webhook >/dev/null
kubectl -n "$NS" port-forward svc/incident-operator 18080:80 >/dev/null 2>&1 &
FORWARD_PID=$!

kubectl apply -f deploy/demo/policies.yaml >/dev/null
kubectl -n "$NS" apply -f deploy/demo/alertmanager.yaml >/dev/null
for name in crash image pending oom busy; do workload "$name" true; done
workload stalled true 15
workload observed dry-run
workload unmanaged none
kubectl -n demo wait --for=condition=Available deployment --all --timeout=180s >/dev/null
kubectl -n "$NS" rollout status deployment/alertmanager --timeout=180s >/dev/null

step "Break seven workloads"
BAD_IMAGE='[{"op":"replace","path":"'$C'/image","value":"ghcr.io/tushar0410/does-not-exist:v0"}]'
break_with crash '[{"op":"replace","path":"'$C'/command","value":["sh","-c","echo FATAL: DB_HOST is not set; exit 1"]}]'
break_with image "$BAD_IMAGE"
break_with observed "$BAD_IMAGE"
break_with unmanaged "$BAD_IMAGE"
break_with pending '[{"op":"replace","path":"'$C'/resources/requests/cpu","value":"500"}]'
break_with oom '[{"op":"replace","path":"'$C'/command","value":["sh","-c","dd if=/dev/zero of=/dev/shm/x bs=1M count=56 && sleep infinity"]}]'
break_with stalled '[{"op":"add","path":"'$C'/readinessProbe","value":{"exec":{"command":["false"]},"periodSeconds":2}}]'

step "CrashLoopBackOff: roll back"
expect crash CrashLoopBackOff resolved
equals "$(field crash '.template.spec.containers[0].command[0]')" sleep

step "ImagePullBackOff: roll back"
expect image ImagePullBackOff resolved
equals "$(field image '.template.spec.containers[0].image')" busybox:1.36

step "PodPending: roll back"
expect pending PodPending resolved
equals "$(field pending '.template.spec.containers[0].resources.requests.cpu')" 1m

step "OOMKilled: raise the memory limit"
expect oom OOMKilled resolved
equals "$(field oom '.template.spec.containers[0].resources.limits.memory')" 96Mi

step "DeploymentFailed: roll back"
expect stalled DeploymentFailed resolved
equals "$(field stalled '.template.spec.containers[0].readinessProbe')" ""

step "HighResourceUsage: scale up on a real Alertmanager notification"
amtool() { kubectl -n "$NS" exec deploy/alertmanager -- amtool --alertmanager.url=http://localhost:9093 "$@"; }
ALERT=(alertname=PodCPUNearLimit namespace=demo deployment=busy failure_type=HighResourceUsage)
amtool alert add "${ALERT[@]}" --annotation='description="CPU is at 95% of the limit"'
expect busy HighResourceUsage remediating >/dev/null
amtool alert add "${ALERT[@]}" --end="$(date -u -d '-1 second' +%Y-%m-%dT%H:%M:%SZ)" --start="$(date -u -d '-1 hour' +%Y-%m-%dT%H:%M:%SZ)"
expect busy HighResourceUsage resolved
equals "$(field busy .replicas)" 3

step "Dry run: record the plan, change nothing"
expect observed ImagePullBackOff dry_run
equals "$(field observed '.template.spec.containers[0].image')" ghcr.io/tushar0410/does-not-exist:v0

step "No matching policy: leave the workload alone"
equals "$(incident unmanaged)" ""
echo "  no incident opened"

step "Incident history survives an operator restart"
before=$(curl -sf "$API/incidents" | jq length)
kill "$FORWARD_PID"
kubectl -n "$NS" rollout restart deployment/incident-operator >/dev/null
kubectl -n "$NS" rollout status deployment/incident-operator --timeout=120s >/dev/null
kubectl -n "$NS" port-forward svc/incident-operator 18080:80 >/dev/null 2>&1 &
FORWARD_PID=$!
after=$(curl -sf --retry 10 --retry-connrefused --retry-delay 1 "$API/incidents" | jq length)
equals "$after" "$before"
echo "  $after incidents before and after"

step "All scenarios passed"
