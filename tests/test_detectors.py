import pytest

from conftest import container, crashing_pod, pod
from incident_operator.detectors import detect_deployment, detect_pod, parse_time
from incident_operator.models import Failure

NOW = parse_time("2026-01-01T01:00:00Z")
OOM = {"terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": "2026-01-01T00:59:00Z"}}
RUNNING = {"running": {"startedAt": "2026-01-01T00:59:01Z"}}


def running(*containers):
    return pod({"phase": "Running", "containerStatuses": list(containers)})


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        (crashing_pod(), Failure.CRASH_LOOP),
        (running(container({"waiting": {"reason": "ImagePullBackOff"}})), Failure.IMAGE_PULL),
        (running(container(OOM)), Failure.OOM),
        # An OOM kill also shows up as CrashLoopBackOff; the specific cause must win.
        (running(container({"waiting": {"reason": "CrashLoopBackOff"}}, OOM)), Failure.OOM),
        (running(container(RUNNING, OOM)), Failure.OOM),
        (running(container(RUNNING)), None),
    ],
)
def test_container_failures(subject, expected):
    signal = detect_pod(subject, NOW)
    assert (signal and signal.failure) == expected


def test_old_oom_on_a_recovered_container_is_ignored():
    assert detect_pod(running(container(RUNNING, OOM)), NOW + 3600) is None


def test_terminating_pod_is_ignored():
    subject = crashing_pod()
    subject["metadata"]["deletionTimestamp"] = "2026-01-01T00:59:00Z"
    assert detect_pod(subject, NOW) is None


def test_unschedulable_pod_is_reported_only_after_the_grace_period():
    condition = {"type": "PodScheduled", "status": "False", "message": "Insufficient cpu"}
    subject = pod({"phase": "Pending", "conditions": [condition]})
    created = parse_time("2026-01-01T00:00:00Z")
    assert detect_pod(subject, created + 59, pending_grace=60) is None
    assert detect_pod(subject, created + 60, pending_grace=60).failure == Failure.PENDING


def test_stalled_rollout():
    condition = {"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"}
    assert detect_deployment({"status": {"conditions": [condition]}}).failure == Failure.DEPLOYMENT
