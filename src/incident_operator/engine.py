"""Incident lifecycle: detect, diagnose, remediate within policy, verify recovery."""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from collections.abc import Callable

from kubernetes.client.exceptions import ApiException
from prometheus_client import Counter, Histogram

from .cluster import ActionRefused, Cluster
from .detectors import deployment_healthy, detect_deployment, detect_pod
from .diagnosis import Diagnoser
from .models import Action, Failure, Policy, Signal, Status, Workload
from .store import Store

log = logging.getLogger(__name__)

INCIDENTS = Counter("incident_operator_incidents", "Incidents opened", ["failure"])
ACTIONS = Counter("incident_operator_actions", "Remediation attempts", ["action", "outcome"])
RECOVERY = Histogram(
    "incident_operator_recovery_seconds",
    "Time from detection to verified recovery",
    ["failure"],
    buckets=(30, 60, 120, 300, 600, 1800, 3600, 14400),
)


class Engine:
    def __init__(
        self,
        cluster: Cluster,
        diagnoser: Diagnoser,
        store: Store,
        *,
        stabilization: float = 60,
        pending_grace: float = 60,
        excluded_namespaces: frozenset[str] = frozenset(),
        clock: Callable[[], float] = time.time,
    ):
        self.cluster, self.diagnoser, self.store = cluster, diagnoser, store
        self.stabilization, self.pending_grace = stabilization, pending_grace
        self.excluded, self.clock = excluded_namespaces, clock
        self._workload_locks: dict[Workload, threading.Lock] = defaultdict(threading.Lock)
        self._action_lock = threading.Lock()
        self._noted: set[tuple[int, str]] = set()

    def handle_pod(self, pod: dict) -> Workload | None:
        """Process a pod and return its workload if the pod is failing."""
        if pod["metadata"]["namespace"] in self.excluded:
            return None
        signal = detect_pod(pod, self.clock(), self.pending_grace)
        if signal is None:
            return None
        workload = self.cluster.workload_of(pod)
        self.process(workload, pod["metadata"].get("labels", {}), signal)
        return workload

    def handle_deployment(self, deployment: dict) -> Workload | None:
        meta = deployment["metadata"]
        signal = detect_deployment(deployment)
        if meta["namespace"] in self.excluded or signal is None:
            return None
        workload = Workload(meta["namespace"], "Deployment", meta["name"])
        self.process(workload, _template_labels(deployment), signal)
        return workload

    def handle_alert(self, status: str, labels: dict[str, str], message: str) -> bool:
        """Process one Alertmanager alert. Returns False if it does not map to a workload."""
        namespace, failure = labels.get("namespace"), labels.get("failure_type")
        if not namespace or namespace in self.excluded or failure not in list(Failure):
            return False
        pod_name = labels.get("pod")
        if name := labels.get("deployment"):
            deployment = self.cluster.deployment(namespace, name)
            if deployment is None:
                return False
            workload = Workload(namespace, "Deployment", name)
            workload_labels = _template_labels(deployment)
        elif pod_name and (pod := self.cluster.pod(namespace, pod_name)):
            workload = self.cluster.workload_of(pod)
            workload_labels = pod["metadata"].get("labels", {})
        else:
            return False

        if status == "resolved":
            with self._workload_locks[workload]:
                incident = self.store.active_for(workload)
                if incident and incident["source"] == "alertmanager":
                    self._resolve(incident, workload, "Alertmanager reports the alert resolved")
            return True
        signal = Signal(
            Failure(failure), message, pod_name, labels.get("container"), source="alertmanager"
        )
        self.process(workload, workload_labels, signal)
        return True

    def process(self, workload: Workload, labels: dict[str, str], signal: Signal) -> None:
        policies = self.cluster.policies(workload.namespace)
        with self._workload_locks[workload]:
            incident = self.store.active_for(workload)
            failure = incident["failure"] if incident else signal.failure
            policy = next((p for p in policies if p.matches(labels) and p.rule_for(failure)), None)
            if policy is None:
                return
            if incident is None:
                incident = self._open(workload, signal, policy)
            else:
                self.store.set_healthy_since(incident["id"], None)
                key = (incident["id"], signal.failure)
                if signal.failure != incident["failure"] and key not in self._noted:
                    self._noted.add(key)
                    message = f"{signal.failure}: {signal.message}"
                    self.store.note(incident["id"], "observed", message, self.clock())
            self._remediate(incident, workload, signal, policy)

    def _open(self, workload: Workload, signal: Signal, policy: Policy) -> dict:
        incident_id = self.store.open(workload, signal, policy.key, self.clock())
        INCIDENTS.labels(signal.failure).inc()
        log.info("incident %s opened for %s: %s", incident_id, workload, signal.failure)
        allowed = policy.rule_for(signal.failure).actions
        context = self.cluster.context(workload, signal, policy)
        diagnosis = self.diagnoser.diagnose(workload, signal, context, allowed)
        self.store.set_diagnosis(incident_id, diagnosis, self.clock())
        self.cluster.emit_event(workload, "IncidentDiagnosed", diagnosis.root_cause, warning=True)
        return self.store.active_for(workload)

    def _remediate(
        self, incident: dict, workload: Workload, signal: Signal, policy: Policy
    ) -> None:
        now, limits, status = self.clock(), policy.limits, incident["status"]
        if status == Status.ESCALATED or (status == Status.DRY_RUN and policy.dry_run):
            return
        if incident["recommended_action"] is None:
            self._escalate(incident, workload, "the operator restarted during diagnosis")
            return
        if incident["recommended_action"] == Action.NOTIFY:
            self._escalate(incident, workload, "no permitted action addresses the cause")
            return
        if incident["confidence"] < limits.min_confidence:
            reason = f"confidence {incident['confidence']:.2f} is below {limits.min_confidence}"
            self._escalate(incident, workload, reason)
            return
        last = self.store.last_action_at(workload)
        if last is not None and now - last < limits.cooldown_seconds:
            return
        tried = self.store.actions_for(incident["id"])
        if len(tried) >= limits.max_attempts:
            self._escalate(incident, workload, f"still failing after {len(tried)} attempts")
            return

        with self._action_lock:
            if self.store.actions_since(policy.key, now - 3600) >= limits.max_actions_per_hour:
                if status != Status.THROTTLED:
                    self.store.set_status(incident["id"], Status.THROTTLED, now)
                    message = f"policy limit of {limits.max_actions_per_hour} actions per hour"
                    self.store.note(incident["id"], "throttled", message, now)
                return
            self._act(incident, workload, signal, policy, tried)

    def _act(
        self,
        incident: dict,
        workload: Workload,
        signal: Signal,
        policy: Policy,
        tried: list[str],
    ) -> None:
        now, incident_id = self.clock(), incident["id"]
        allowed = policy.rule_for(incident["failure"]).actions
        recommended = Action(incident["recommended_action"])
        candidates = [a for a in dict.fromkeys([recommended, *allowed]) if a in allowed]
        for action in candidates:
            # After one rollback the "previous" revision is the broken one, so never repeat it.
            if action == Action.NOTIFY or (action == Action.ROLLBACK and action in tried):
                continue
            try:
                result = self.cluster.execute(action, workload, signal, policy)
            except ActionRefused as exc:
                ACTIONS.labels(action, "refused").inc()
                self.store.note(incident_id, "refused", f"{action}: {exc}", now)
                continue
            except ApiException as exc:
                ACTIONS.labels(action, "error").inc()
                result = f"{action} failed: HTTP {exc.status} {exc.reason}"
                self.store.note(incident_id, "error", result, now)
                if policy.dry_run:
                    self.store.set_status(incident_id, Status.DRY_RUN, now)
                    return
            else:
                if policy.dry_run:
                    ACTIONS.labels(action, "dry_run").inc()
                    self.store.note(incident_id, "dry_run", f"{action}: would have {result}", now)
                    self.store.set_status(incident_id, Status.DRY_RUN, now)
                    return
                ACTIONS.labels(action, "applied").inc()
                self.store.note(incident_id, "action", f"{action}: {result}", now)
                self.cluster.emit_event(workload, "Remediated", result, warning=False)
            log.info("incident %s: %s", incident_id, result)
            self.store.record_action(incident, workload, action, now)
            self.store.set_status(incident_id, Status.REMEDIATING, now)
            return
        self._escalate(incident, workload, "every permitted action was refused or already tried")

    def _escalate(self, incident: dict, workload: Workload, reason: str) -> None:
        now = self.clock()
        self.store.set_status(incident["id"], Status.ESCALATED, now)
        self.store.note(incident["id"], "escalated", f"needs a human: {reason}", now)
        self.cluster.emit_event(workload, "IncidentEscalated", reason, warning=True)
        log.warning("incident %s escalated: %s", incident["id"], reason)

    def _resolve(self, incident: dict, workload: Workload, reason: str) -> None:
        now = self.clock()
        self.store.set_status(incident["id"], Status.RESOLVED, now)
        self.store.note(incident["id"], "resolved", reason, now)
        RECOVERY.labels(incident["failure"]).observe(now - incident["opened_at"])
        self.cluster.emit_event(workload, "IncidentResolved", reason, warning=False)
        log.info("incident %s resolved: %s", incident["id"], reason)

    def sweep(self) -> None:
        """Re-evaluate the whole cluster: retries, time-based failures and recoveries."""
        deployments = self.cluster.deployments()
        failing: set[Workload] = set()
        complete = True
        objects = [(self.handle_pod, p) for p in self.cluster.pods()]
        objects += [(self.handle_deployment, d) for d in deployments]
        for handle, obj in objects:
            try:
                if workload := handle(obj):
                    failing.add(workload)
            except Exception:
                complete = False
                log.exception("sweep failed for %s", obj["metadata"]["name"])
        # A failed evaluation could hide a broken workload, so do not declare recoveries.
        if complete:
            self._check_recoveries(deployments, failing)

    def _check_recoveries(self, deployments: list[dict], failing: set[Workload]) -> None:
        by_key = {(d["metadata"]["namespace"], d["metadata"]["name"]): d for d in deployments}
        for incident in self.store.active():
            workload = Workload(incident["namespace"], incident["kind"], incident["name"])
            if workload in failing:
                continue
            deployment = by_key.get((workload.namespace, workload.name))
            is_deployment = workload.kind == "Deployment"
            with self._workload_locks[workload]:
                if is_deployment and deployment is None:
                    self._resolve(incident, workload, "the workload was deleted")
                elif incident["source"] == "alertmanager":
                    continue
                elif is_deployment and not deployment_healthy(deployment):
                    self.store.set_healthy_since(incident["id"], None)
                elif incident["healthy_since"] is None:
                    self.store.set_healthy_since(incident["id"], self.clock())
                elif self.clock() - incident["healthy_since"] >= self.stabilization:
                    message = f"healthy for {self.stabilization:.0f}s"
                    self._resolve(incident, workload, message)


def _template_labels(deployment: dict) -> dict[str, str]:
    return deployment["spec"]["template"]["metadata"].get("labels", {})
