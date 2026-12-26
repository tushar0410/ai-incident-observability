import pytest

from incident_operator.cluster import (
    REVISION,
    ActionRefused,
    Cluster,
    gitops_managed,
    next_memory_limit,
    split_revisions,
)
from incident_operator.models import Action, Failure, Policy, Signal, Workload

WORKLOAD = Workload("shop", "Deployment", "web")
SIGNAL = Signal(Failure.OOM, "oom", "web-1", "app")


def policy(**spec):
    rules = [{"failure": "OOMKilled", "actions": ["IncreaseMemoryLimit"]}]
    meta = {"namespace": "shop", "name": "p"}
    return Policy.from_resource({"metadata": meta, "spec": {"rules": rules, **spec}})


def replica_set(revision, uid="d1"):
    meta = {"annotations": {REVISION: str(revision)}, "ownerReferences": [{"uid": uid}]}
    return {"metadata": meta}


def test_previous_revision_is_the_highest_older_one_owned_by_the_deployment():
    deployment = {"metadata": {"uid": "d1", "annotations": {REVISION: "5"}}}
    sets = [replica_set(2), replica_set(5), replica_set(3), replica_set(4, uid="other")]
    assert split_revisions(deployment, sets) == (sets[1], sets[2])


@pytest.mark.parametrize(
    ("current", "maximum", "expected"),
    [("64Mi", "256Mi", "96Mi"), ("200Mi", "256Mi", "256Mi"), ("1Gi", "2Gi", "1536Mi")],
)
def test_memory_increase_is_capped(current, maximum, expected):
    assert next_memory_limit(current, 50, maximum) == expected


def test_memory_increase_is_refused_at_the_cap():
    with pytest.raises(ActionRefused):
        next_memory_limit("256Mi", 50, "256Mi")


def test_spec_changes_are_refused_for_argocd_workloads(monkeypatch):
    cluster = Cluster()
    managed = {"metadata": {"annotations": {"argocd.argoproj.io/tracking-id": "shop:apps/..."}}}
    monkeypatch.setattr(cluster, "deployment", lambda *_: managed)
    assert gitops_managed(managed)
    with pytest.raises(ActionRefused, match="Git"):
        cluster.execute(Action.MEMORY, WORKLOAD, SIGNAL, policy(dryRun=False))


def test_pod_without_a_controller_is_never_deleted(monkeypatch):
    cluster = Cluster()
    monkeypatch.setattr(cluster, "pod", lambda *_: {"metadata": {"name": "web-1"}})
    with pytest.raises(ActionRefused, match="no controller"):
        cluster.execute(Action.RESTART, WORKLOAD, SIGNAL, policy(dryRun=False))
