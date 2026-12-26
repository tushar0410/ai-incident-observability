import pytest

from incident_operator.cluster import ActionRefused
from incident_operator.diagnosis import Diagnoser
from incident_operator.engine import Engine
from incident_operator.models import Context, Policy, Workload
from incident_operator.store import Store


class FakeCluster:
    def __init__(self):
        self.pod_list, self.deployment_list, self.policy_list = [], [], []
        self.executed, self.refuse, self.events = [], {}, []
        self.ctx = Context(recent_rollout=True)

    def pods(self):
        return self.pod_list

    def deployments(self):
        return self.deployment_list

    def deployment(self, namespace, name):
        return next((d for d in self.deployment_list if d["metadata"]["name"] == name), None)

    def pod(self, namespace, name):
        return next((p for p in self.pod_list if p["metadata"]["name"] == name), None)

    def policies(self, namespace):
        return [p for p in self.policy_list if p.namespace == namespace]

    def workload_of(self, pod):
        return Workload(
            pod["metadata"]["namespace"], "Deployment", pod["metadata"]["labels"]["app"]
        )

    def context(self, workload, signal, policy):
        return self.ctx

    def emit_event(self, workload, reason, message, warning):
        self.events.append(reason)

    def execute(self, action, workload, signal, policy):
        if action in self.refuse:
            raise ActionRefused(self.refuse[action])
        if not policy.dry_run:
            self.executed.append((str(action), workload.name))
        return f"done {action}"


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


class World:
    """An engine wired to fakes, plus helpers that change the cluster."""

    def __init__(self, llm=None):
        self.cluster, self.clock, self.store = FakeCluster(), Clock(), Store(":memory:")
        self.engine = Engine(
            self.cluster, Diagnoser(llm), self.store, stabilization=60, clock=self.clock
        )

    def policy(self, rules, dry_run=False, name="default", **limits):
        spec = {
            "dryRun": dry_run,
            "limits": limits,
            "rules": [{"failure": f, "actions": a} for f, a in rules.items()],
        }
        meta = {"namespace": "shop", "name": name}
        self.cluster.policy_list = [Policy.from_resource({"metadata": meta, "spec": spec})]

    def crash(self, app="web"):
        self.cluster.pod_list.append(crashing_pod(app))
        self.cluster.deployment_list.append(deployment(app, available=0))

    def recover(self, app="web"):
        self.cluster.pod_list = []
        self.cluster.deployment_list = [deployment(app)]

    def sweep(self, after=0):
        self.clock.now += after
        self.engine.sweep()

    def incident(self, id_=1):
        return self.store.get(id_)

    def timeline(self, id_=1):
        return [e["type"] for e in self.incident(id_)["timeline"]]


@pytest.fixture
def world():
    return World()


def pod(status, app="web"):
    return {
        "metadata": {
            "name": f"{app}-1",
            "namespace": "shop",
            "labels": {"app": app},
            "creationTimestamp": "2026-01-01T00:00:00Z",
        },
        "status": status,
    }


def container(state, last=None, restarts=3):
    return {
        "name": "app",
        "image": "web:2",
        "restartCount": restarts,
        "state": state,
        "lastState": last or {},
    }


def crashing_pod(app="web"):
    state = {"waiting": {"reason": "CrashLoopBackOff"}}
    last = {"terminated": {"exitCode": 1, "reason": "Error"}}
    return pod({"phase": "Running", "containerStatuses": [container(state, last)]}, app)


def deployment(app="web", available=2):
    return {
        "metadata": {"name": app, "namespace": "shop", "generation": 2, "uid": "d1"},
        "spec": {"replicas": 2, "template": {"metadata": {"labels": {"app": app}}}},
        "status": {
            "observedGeneration": 2,
            "replicas": 2,
            "updatedReplicas": 2,
            "availableReplicas": available,
        },
    }
