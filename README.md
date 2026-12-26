# AI Incident Observability

A Kubernetes operator that detects failing workloads, diagnoses the cause with an LLM or
built-in rules, and applies a fix **only from the actions your policy allows**. It then
checks that the workload recovered and keeps a timeline of every incident.

```
=== CrashLoopBackOff: roll back
  +0s   detected    CrashLoopBackOff: container app restarted 1 times, last exit code 1
  +0s   diagnosed   Exit code 1: the process exits on its own. The failure started shortly after
                    a new rollout. Last log line: FATAL: DB_HOST is not set (confidence 0.80, by rules)
  +0s   action      RollbackDeployment: rolled back revision 2 to 1
  +14s  resolved    healthy for 10s
```

*Output of `scripts/e2e.sh`, which uses short intervals. Defaults are more conservative.*

## How it works

```mermaid
flowchart LR
  K[Pod and Deployment events] --> D[Detect]
  A[Prometheus / Alertmanager] -->|webhook| D
  D --> P{Policy matches?}
  P -->|no| X[Ignore]
  P -->|yes| G[Diagnose: LLM or rules]
  G --> R{Guardrails}
  R -->|pass| F[Remediate]
  R -->|blocked| H[Escalate to a human]
  F --> V[Verify recovery]
  V -->|healthy| Z[Resolved]
  V -->|still failing| R
```

| Failure | Detected from | Possible fixes |
|---|---|---|
| `CrashLoopBackOff` | container status | roll back, restart pod |
| `ImagePullBackOff` | container status | roll back |
| `OOMKilled` | container status | raise memory limit, roll back |
| `PodPending` | unschedulable longer than a grace period | roll back |
| `DeploymentFailed` | rollout progress deadline | roll back |
| `HighResourceUsage` | Alertmanager | scale up |

## Try it

Needs Docker, [kind](https://kind.sigs.k8s.io), kubectl, Helm and jq.

```bash
scripts/e2e.sh
```

This creates a cluster, breaks seven workloads and checks each outcome.

## Install

The image is published to GHCR when a `v*` tag is pushed. To use a local build, set
`image.repository` and `image.tag`.

```bash
helm install incident-operator charts/incident-operator -n incident-operator --create-namespace
```

For Argo CD, apply [`deploy/argocd/application.yaml`](deploy/argocd/application.yaml).

Nothing happens until a namespace has a policy, and policies start in dry-run mode:

```yaml
apiVersion: aiops.tushar0410.github.io/v1alpha1
kind: RemediationPolicy
metadata:
  name: default
  namespace: shop
spec:
  dryRun: true            # diagnose and validate, but change nothing
  selector:
    matchLabels: {tier: backend}
  limits:
    maxActionsPerHour: 5
    cooldownSeconds: 300
    maxAttempts: 2        # then escalate
    maxMemory: 1Gi
  rules:
    - failure: CrashLoopBackOff
      actions: [RollbackDeployment, RestartPod]
    - failure: OOMKilled
      actions: [IncreaseMemoryLimit]
```

### Enable an LLM

`openai` works with any OpenAI-compatible API, including self-hosted ones. `anthropic` is also
supported.

```bash
kubectl -n incident-operator create secret generic llm --from-literal=api-key="$KEY"
helm upgrade incident-operator charts/incident-operator -n incident-operator \
  --set llm.provider=openai,llm.model=<model>,llm.existingSecret=llm
```

This sends logs and events to the provider. Common credential formats are redacted first, but
redaction is best effort.

### Connect Alertmanager

Create a Secret with the key `token`, set `webhook.existingSecret`, and add a receiver like the
one in [`deploy/demo/alertmanager.yaml`](deploy/demo/alertmanager.yaml). Alerts need the labels
`namespace`, `failure_type: HighResourceUsage`, and `pod` or `deployment`.
`prometheusRule.enabled=true` installs matching CPU and memory alerts.

## Safety decisions

- **The LLM chooses, it does not command.** Its answer must be one of the policy's allowed
  actions. Anything else is discarded and the rules take over, so a prompt injection in a pod
  log can at worst pick a different action that you already permitted.
- **Rollback only blames recent changes.** If the current revision is older than
  `rollbackWindowMinutes`, the cause is probably elsewhere. A rollback never runs twice in one
  incident, because the second would restore the broken version.
- **Git stays the source of truth.** Spec changes to Argo CD-managed Deployments are refused,
  since Argo CD would revert them. Set `allowGitopsDrift` to override.
- **Bounded blast radius.** Cooldowns, hourly limits, attempt limits and resource caps are
  stored on disk, so an operator restart does not reset them.
- **No guessing about recovery.** An incident closes only after the workload stays healthy for
  a full stabilization period.
- **Least privilege.** The operator cannot read Secrets, and the webhook is closed until a
  token is configured.

## API

| Endpoint | Purpose |
|---|---|
| `GET /incidents?status=&namespace=` | List incidents |
| `GET /incidents/{id}` | One incident with its timeline |
| `POST /webhooks/alertmanager` | Alertmanager receiver (bearer token) |
| `GET /metrics` | Incident, action and recovery-time metrics |
| `GET /healthz` | Fails if the reconcile loop stalls |

The read endpoints have no authentication and return log excerpts, so keep the Service internal.

## Limitations

- Runs as a single replica with SQLite, without leader election.
- Rollback, memory and scaling actions support Deployments only. Other controllers can only
  have pods restarted.
- Tested on kind. It has not been run on AKS or in production.
- LLM clients are tested against mocked responses, so diagnosis quality depends on your model
  and has not been benchmarked.

## Development

```bash
pip install -e '.[dev]'
ruff check . && ruff format --check . && pytest
```

[`ai-engine/`](ai-engine) holds the original prototype, a rolling 3-sigma CPU anomaly detector.
The operator does not use it.

## License

Apache 2.0 (planned)
