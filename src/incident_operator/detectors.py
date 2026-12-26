"""Pure functions that turn raw Kubernetes objects into failure signals."""

from __future__ import annotations

from datetime import datetime

from .models import Failure, Signal

RECENT_OOM_SECONDS = 300


def parse_time(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _oom(state: dict, last: dict, now: float) -> bool:
    if state.get("terminated", {}).get("reason") == "OOMKilled":
        return True
    previous = last.get("terminated", {})
    if previous.get("reason") != "OOMKilled":
        return False
    if "waiting" in state:
        return True
    # A container that restarted fine long ago still reports its old OOM in lastState.
    finished = previous.get("finishedAt")
    return bool(finished) and now - parse_time(finished) < RECENT_OOM_SECONDS


def detect_pod(pod: dict, now: float, pending_grace: float = 60) -> Signal | None:
    meta, status = pod["metadata"], pod.get("status", {})
    if meta.get("deletionTimestamp") or status.get("phase") == "Succeeded":
        return None
    name = meta["name"]
    containers = status.get("initContainerStatuses", []) + status.get("containerStatuses", [])

    for c in containers:
        if _oom(c.get("state", {}), c.get("lastState", {}), now):
            message = f"container {c['name']} exceeded its memory limit"
            return Signal(Failure.OOM, message, name, c["name"], 137)

    for c in containers:
        waiting = c.get("state", {}).get("waiting", {})
        reason = waiting.get("reason")
        if reason == "CrashLoopBackOff":
            code = c.get("lastState", {}).get("terminated", {}).get("exitCode")
            message = (
                f"container {c['name']} restarted {c.get('restartCount', 0)} times, "
                f"last exit code {code}"
            )
            return Signal(Failure.CRASH_LOOP, message, name, c["name"], code)
        if reason in ("ImagePullBackOff", "InvalidImageName"):
            message = f"{c.get('image')}: {waiting.get('message') or reason}"
            return Signal(Failure.IMAGE_PULL, message, name, c["name"])

    if status.get("phase") == "Pending":
        age = now - parse_time(meta["creationTimestamp"])
        for cond in status.get("conditions", []):
            unscheduled = cond["type"] == "PodScheduled" and cond["status"] == "False"
            if unscheduled and age >= pending_grace:
                return Signal(Failure.PENDING, cond.get("message", "unschedulable"), name)
    return None


def detect_deployment(deployment: dict) -> Signal | None:
    for cond in deployment.get("status", {}).get("conditions", []):
        if cond["type"] == "Progressing" and cond.get("reason") == "ProgressDeadlineExceeded":
            return Signal(Failure.DEPLOYMENT, cond.get("message", "rollout timed out"))
    return None


def deployment_healthy(deployment: dict) -> bool:
    status = deployment.get("status", {})
    want = deployment["spec"].get("replicas", 1)
    observed = status.get("observedGeneration", 0) >= deployment["metadata"].get("generation", 0)
    counts = ("replicas", "updatedReplicas", "availableReplicas")
    return observed and all(status.get(c, 0) == want for c in counts)
