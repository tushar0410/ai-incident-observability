"""All reads from and writes to the Kubernetes API."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from decimal import Decimal

from kubernetes import client
from kubernetes.client.exceptions import ApiException
from kubernetes.utils import parse_quantity

from .detectors import parse_time
from .models import Action, Context, Policy, Signal, Workload
from .redact import redact

log = logging.getLogger(__name__)

GROUP, VERSION, PLURAL = "aiops.tushar0410.github.io", "v1alpha1", "remediationpolicies"
REVISION = "deployment.kubernetes.io/revision"
MAX_LOG_CHARS = 6000
MI = 1024 * 1024


class ActionRefused(Exception):
    """A guardrail or precondition blocked the action. Nothing was changed."""


def gitops_managed(obj: dict) -> bool:
    meta = obj["metadata"]
    return "argocd.argoproj.io/tracking-id" in meta.get(
        "annotations", {}
    ) or "argocd.argoproj.io/instance" in meta.get("labels", {})


def revision_of(obj: dict) -> int:
    return int(obj["metadata"].get("annotations", {}).get(REVISION, 0))


def split_revisions(deployment: dict, replica_sets: list[dict]) -> tuple[dict | None, dict | None]:
    """Return the ReplicaSets for the current and the previous revision."""
    uid, current_rev = deployment["metadata"]["uid"], revision_of(deployment)
    owned = [
        rs
        for rs in replica_sets
        if any(o["uid"] == uid for o in rs["metadata"].get("ownerReferences", []))
    ]
    current = next((rs for rs in owned if revision_of(rs) == current_rev), None)
    older = [rs for rs in owned if 0 < revision_of(rs) < current_rev]
    return current, max(older, key=revision_of, default=None)


def next_memory_limit(current: str, increase_percent: int, maximum: str) -> str:
    now, cap = parse_quantity(current), parse_quantity(maximum)
    if now >= cap:
        raise ActionRefused(f"memory limit {current} is already at the policy maximum {maximum}")
    target = min(now * (100 + increase_percent) / Decimal(100), cap)
    return f"{int(target // MI)}Mi"


class Cluster:
    def __init__(self, api: client.ApiClient | None = None):
        self.core = client.CoreV1Api(api)
        self.apps = client.AppsV1Api(api)
        self.autoscaling = client.AutoscalingV2Api(api)
        self.custom = client.CustomObjectsApi(api)

    @staticmethod
    def _json(call, *args, **kwargs) -> dict:
        return json.loads(call(*args, **kwargs, _preload_content=False).data)

    def _get(self, call, *args) -> dict | None:
        try:
            return self._json(call, *args)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    def pods(self) -> list[dict]:
        return self._json(self.core.list_pod_for_all_namespaces, resource_version="0")["items"]

    def deployments(self) -> list[dict]:
        listing = self._json(self.apps.list_deployment_for_all_namespaces, resource_version="0")
        return listing["items"]

    def pod(self, namespace: str, name: str) -> dict | None:
        return self._get(self.core.read_namespaced_pod, name, namespace)

    def deployment(self, namespace: str, name: str) -> dict | None:
        return self._get(self.apps.read_namespaced_deployment, name, namespace)

    def policies(self, namespace: str) -> list[Policy]:
        listing = self.custom.list_namespaced_custom_object(GROUP, VERSION, namespace, PLURAL)
        policies = []
        for item in sorted(listing["items"], key=lambda i: i["metadata"]["name"]):
            try:
                policies.append(Policy.from_resource(item))
            except ValueError as exc:
                log.error("ignoring invalid policy %s: %s", item["metadata"]["name"], exc)
        return policies

    def workload_of(self, pod: dict) -> Workload:
        namespace = pod["metadata"]["namespace"]
        owner = _controller(pod)
        if owner is None:
            return Workload(namespace, "Pod", pod["metadata"]["name"])
        if owner["kind"] == "ReplicaSet":
            rs = self._get(self.apps.read_namespaced_replica_set, owner["name"], namespace)
            owner = (_controller(rs) if rs else None) or owner
        return Workload(namespace, owner["kind"], owner["name"])

    def _revisions(self, deployment: dict) -> tuple[dict | None, dict | None]:
        namespace = deployment["metadata"]["namespace"]
        listing = self._json(self.apps.list_namespaced_replica_set, namespace)
        return split_revisions(deployment, listing["items"])

    def _recent_rollout(self, deployment: dict, window_minutes: int) -> bool:
        current, previous = self._revisions(deployment)
        if current is None or previous is None:
            return False
        age = time.time() - parse_time(current["metadata"]["creationTimestamp"])
        return age <= window_minutes * 60

    def context(self, w: Workload, signal: Signal, policy: Policy) -> Context:
        """Collect evidence. Missing evidence must not stop an incident from being recorded."""
        ctx = Context()
        try:
            if w.kind == "Deployment" and (deployment := self.deployment(w.namespace, w.name)):
                window = policy.limits.rollback_window_minutes
                ctx.recent_rollout = self._recent_rollout(deployment, window)
            if signal.pod:
                selector = f"involvedObject.name={signal.pod}"
                events = self._json(
                    self.core.list_namespaced_event, w.namespace, field_selector=selector
                )["items"]
                ctx.events = [
                    redact(f"{e.get('reason')}: {e.get('message')}")[:500] for e in events[-15:]
                ]
            if signal.pod and signal.container:
                ctx.logs = self._logs(w.namespace, signal.pod, signal.container)
        except ApiException as exc:
            log.warning("incomplete evidence for %s: HTTP %s", w, exc.status)
        return ctx

    def _logs(self, namespace: str, pod: str, container: str) -> str:
        for previous in (True, False):
            try:
                raw = self.core.read_namespaced_pod_log(
                    pod,
                    namespace,
                    container=container,
                    previous=previous,
                    tail_lines=60,
                    _preload_content=False,
                ).data
            except ApiException:
                continue
            return redact(raw.decode(errors="replace"))[-MAX_LOG_CHARS:]
        return ""

    def emit_event(self, w: Workload, reason: str, message: str, warning: bool) -> None:
        api_version = {"Pod": "v1", "Job": "batch/v1"}.get(w.kind, "apps/v1")
        now = datetime.now(UTC)
        body = client.CoreV1Event(
            metadata=client.V1ObjectMeta(generate_name="incident-operator-"),
            involved_object=client.V1ObjectReference(
                api_version=api_version, kind=w.kind, name=w.name, namespace=w.namespace
            ),
            reason=reason,
            message=message[:1000],
            type="Warning" if warning else "Normal",
            source=client.V1EventSource(component="incident-operator"),
            first_timestamp=now,
            last_timestamp=now,
            count=1,
        )
        try:
            self.core.create_namespaced_event(w.namespace, body)
        except ApiException as exc:
            log.warning("could not emit event for %s: HTTP %s", w, exc.status)

    def execute(self, action: Action, w: Workload, signal: Signal, policy: Policy) -> str:
        """Run one action and describe it. In dry-run mode the API server validates but discards."""
        options = {"dry_run": "All"} if policy.dry_run else {}
        if action == Action.RESTART:
            return self._restart(w, signal, options)

        if w.kind != "Deployment":
            raise ActionRefused(f"{action} supports only Deployments, not {w.kind}")
        deployment = self.deployment(w.namespace, w.name)
        if deployment is None:
            raise ActionRefused("the Deployment no longer exists")
        if gitops_managed(deployment) and not policy.allow_gitops_drift:
            raise ActionRefused(f"{action} would drift from Git; Argo CD manages this Deployment")

        run = {
            Action.ROLLBACK: self._rollback,
            Action.MEMORY: self._increase_memory,
            Action.SCALE: self._scale_up,
        }[action]
        return run(deployment, signal, policy, options)

    def _restart(self, w: Workload, signal: Signal, options: dict) -> str:
        pod = self.pod(w.namespace, signal.pod) if signal.pod else None
        if pod is None:
            raise ActionRefused("there is no pod to restart")
        if _controller(pod) is None:
            raise ActionRefused("the pod has no controller, so deleting it would lose it")
        self.core.delete_namespaced_pod(signal.pod, w.namespace, **options)
        return f"deleted pod {signal.pod} so its controller recreates it"

    def _patch(self, deployment: dict, body: dict | list, options: dict) -> None:
        meta = deployment["metadata"]
        self.apps.patch_namespaced_deployment(meta["name"], meta["namespace"], body, **options)

    def _rollback(self, deployment: dict, _: Signal, policy: Policy, options: dict) -> str:
        window = policy.limits.rollback_window_minutes
        _, previous = self._revisions(deployment)
        if previous is None:
            raise ActionRefused("there is no previous revision")
        if not self._recent_rollout(deployment, window):
            raise ActionRefused(f"the current revision is older than {window} minutes")
        template = previous["spec"]["template"]
        template["metadata"].get("labels", {}).pop("pod-template-hash", None)
        # The test op aborts the patch if someone deploys between our read and this write.
        revision_path = "/metadata/annotations/" + REVISION.replace("/", "~1")
        patch = [
            {"op": "test", "path": revision_path, "value": str(revision_of(deployment))},
            {"op": "replace", "path": "/spec/template", "value": template},
        ]
        self._patch(deployment, patch, options)
        return f"rolled back revision {revision_of(deployment)} to {revision_of(previous)}"

    def _increase_memory(
        self, deployment: dict, signal: Signal, policy: Policy, options: dict
    ) -> str:
        if not policy.limits.max_memory:
            raise ActionRefused("the policy sets no maxMemory")
        containers = deployment["spec"]["template"]["spec"]["containers"]
        container = next((c for c in containers if c["name"] == signal.container), None)
        current = (container or {}).get("resources", {}).get("limits", {}).get("memory")
        if not current:
            raise ActionRefused("the container has no memory limit to raise")
        limits = policy.limits
        target = next_memory_limit(current, limits.memory_increase_percent, limits.max_memory)
        resources = {"limits": {"memory": target}}
        patch = {"containers": [{"name": signal.container, "resources": resources}]}
        self._patch(deployment, {"spec": {"template": {"spec": patch}}}, options)
        return f"raised {signal.container} memory limit from {current} to {target}"

    def _scale_up(self, deployment: dict, _: Signal, policy: Policy, options: dict) -> str:
        maximum, replicas = policy.limits.max_replicas, deployment["spec"].get("replicas", 1)
        if not maximum:
            raise ActionRefused("the policy sets no maxReplicas")
        if replicas >= maximum:
            raise ActionRefused(f"already at the policy maximum of {maximum} replicas")
        meta = deployment["metadata"]
        list_hpas = self.autoscaling.list_namespaced_horizontal_pod_autoscaler
        for hpa in self._json(list_hpas, meta["namespace"])["items"]:
            target = hpa["spec"]["scaleTargetRef"]
            if target["kind"] == "Deployment" and target["name"] == meta["name"]:
                raise ActionRefused("a HorizontalPodAutoscaler already controls the replicas")
        self._patch(deployment, {"spec": {"replicas": replicas + 1}}, options)
        return f"scaled from {replicas} to {replicas + 1} replicas"


def _controller(obj: dict) -> dict | None:
    owners = obj["metadata"].get("ownerReferences", [])
    return next((o for o in owners if o.get("controller")), None)
