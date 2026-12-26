from conftest import World, deployment

CRASH_RULE = {"CrashLoopBackOff": ["RollbackDeployment", "RestartPod"]}


def test_failure_is_diagnosed_remediated_and_verified(world):
    world.policy(CRASH_RULE)
    world.crash()
    world.sweep()
    assert world.cluster.executed == [("RollbackDeployment", "web")]
    assert world.incident()["status"] == "remediating"

    world.recover()
    world.sweep(after=10)
    assert world.incident()["status"] == "remediating"
    world.sweep(after=60)
    assert world.incident()["status"] == "resolved"
    assert world.timeline() == ["detected", "diagnosed", "action", "resolved"]


def test_workload_without_a_policy_is_left_alone(world):
    world.crash()
    world.sweep()
    assert world.incident() is None


def test_dry_run_records_the_plan_without_acting(world):
    world.policy(CRASH_RULE, dry_run=True)
    world.crash()
    world.sweep()
    world.sweep(after=1000)
    assert world.cluster.executed == []
    assert world.timeline() == ["detected", "diagnosed", "dry_run"]

    world.policy(CRASH_RULE, dry_run=False)
    world.sweep()
    assert world.cluster.executed == [("RollbackDeployment", "web")]


def test_retries_wait_for_cooldown_never_repeat_rollback_then_escalate(world):
    world.policy(CRASH_RULE, cooldownSeconds=300, maxAttempts=2)
    world.crash()
    world.sweep()
    world.sweep(after=299)
    assert len(world.cluster.executed) == 1
    world.sweep(after=1)
    assert [a for a, _ in world.cluster.executed] == ["RollbackDeployment", "RestartPod"]
    world.sweep(after=300)
    world.sweep(after=300)
    assert len(world.cluster.executed) == 2
    assert world.incident()["status"] == "escalated"
    assert world.timeline().count("escalated") == 1


def test_refused_action_falls_back_to_the_next_allowed_one(world):
    world.policy(CRASH_RULE)
    world.cluster.refuse = {"RollbackDeployment": "managed by Argo CD"}
    world.crash()
    world.sweep()
    assert world.cluster.executed == [("RestartPod", "web")]
    assert "refused" in world.timeline()


def test_hourly_limit_is_shared_by_workloads_and_expires(world):
    world.policy(CRASH_RULE, maxActionsPerHour=1)
    world.crash("web")
    world.crash("api")
    world.sweep()
    world.sweep(after=60)
    assert world.cluster.executed == [("RollbackDeployment", "web")]
    assert world.incident(2)["status"] == "throttled"
    assert world.timeline(2).count("throttled") == 1

    world.cluster.pod_list = [p for p in world.cluster.pod_list if p["metadata"]["name"] == "api-1"]
    world.sweep(after=3600)
    assert world.cluster.executed[-1] == ("RollbackDeployment", "api")


def test_low_confidence_escalates_instead_of_acting(world):
    world.policy(CRASH_RULE, minConfidence=0.95)
    world.crash()
    world.sweep()
    assert world.cluster.executed == []
    assert world.incident()["status"] == "escalated"


def test_recovery_needs_continuous_health(world):
    world.policy(CRASH_RULE)
    world.crash()
    world.sweep()
    crashing = world.cluster.pod_list
    world.recover()
    world.sweep(after=10)
    world.cluster.pod_list = crashing
    world.sweep(after=30)
    world.recover()
    world.sweep(after=30)
    assert world.incident()["status"] == "remediating"


def test_no_recovery_is_declared_when_a_workload_could_not_be_evaluated(world):
    world.policy(CRASH_RULE)
    world.crash()
    world.sweep()
    world.cluster.deployment_list = [deployment()]

    def broken(_):
        raise RuntimeError("API timeout")

    world.cluster.workload_of = broken
    world.sweep(after=10)
    world.sweep(after=100)
    assert world.incident()["status"] == "remediating"


def test_alert_drives_scale_up_and_only_the_alert_resolves_it():
    world = World()
    world.policy({"HighResourceUsage": ["ScaleUp"]})
    world.cluster.deployment_list = [deployment()]
    labels = {"namespace": "shop", "deployment": "web", "failure_type": "HighResourceUsage"}

    assert world.engine.handle_alert("firing", labels, "CPU at 95%")
    assert world.cluster.executed == [("ScaleUp", "web")]
    world.sweep(after=30)
    world.sweep(after=600)
    assert world.incident()["status"] == "remediating"
    world.engine.handle_alert("resolved", labels, "")
    assert world.incident()["status"] == "resolved"


def test_unmappable_alerts_are_ignored(world):
    assert not world.engine.handle_alert("firing", {"alertname": "Watchdog"}, "")
