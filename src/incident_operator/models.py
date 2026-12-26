from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class Failure(StrEnum):
    CRASH_LOOP = "CrashLoopBackOff"
    IMAGE_PULL = "ImagePullBackOff"
    PENDING = "PodPending"
    OOM = "OOMKilled"
    DEPLOYMENT = "DeploymentFailed"
    HIGH_USAGE = "HighResourceUsage"


class Action(StrEnum):
    NOTIFY = "NotifyOnly"
    RESTART = "RestartPod"
    ROLLBACK = "RollbackDeployment"
    MEMORY = "IncreaseMemoryLimit"
    SCALE = "ScaleUp"


class Status(StrEnum):
    OPEN = "open"
    DRY_RUN = "dry_run"
    THROTTLED = "throttled"
    REMEDIATING = "remediating"
    ESCALATED = "escalated"
    RESOLVED = "resolved"


@dataclass(frozen=True)
class Workload:
    namespace: str
    kind: str
    name: str

    def __str__(self) -> str:
        return f"{self.namespace}/{self.kind}/{self.name}"


@dataclass(frozen=True)
class Signal:
    failure: Failure
    message: str
    pod: str | None = None
    container: str | None = None
    exit_code: int | None = None
    source: str = "kubernetes"


@dataclass
class Context:
    """Evidence handed to the diagnosers. Text fields are already redacted."""

    logs: str = ""
    events: list[str] = field(default_factory=list)
    recent_rollout: bool = False


class Diagnosis(BaseModel):
    summary: str = Field(min_length=1, max_length=500)
    root_cause: str = Field(min_length=1, max_length=2000)
    confidence: float = Field(ge=0, le=1)
    recommended_action: Action
    diagnosed_by: str = "rules"


class _Spec(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class Rule(_Spec):
    failure: Failure
    actions: list[Action] = Field(min_length=1)


class Limits(_Spec):
    max_actions_per_hour: int = Field(5, ge=1)
    cooldown_seconds: int = Field(300, ge=0)
    max_attempts: int = Field(2, ge=1)
    min_confidence: float = Field(0.6, ge=0, le=1)
    rollback_window_minutes: int = Field(60, ge=1)
    memory_increase_percent: int = Field(50, ge=1, le=200)
    max_memory: str | None = None
    max_replicas: int | None = Field(None, ge=1)


class Selector(_Spec):
    match_labels: dict[str, str] = Field(default_factory=dict)


class Policy(_Spec):
    namespace: str
    name: str
    dry_run: bool = True
    allow_gitops_drift: bool = False
    selector: Selector = Field(default_factory=Selector)
    limits: Limits = Field(default_factory=Limits)
    rules: list[Rule] = Field(min_length=1)

    @classmethod
    def from_resource(cls, body: dict) -> Policy:
        meta = body["metadata"]
        return cls(**{**body["spec"], "namespace": meta["namespace"], "name": meta["name"]})

    @property
    def key(self) -> str:
        return f"{self.namespace}/{self.name}"

    def matches(self, labels: dict[str, str]) -> bool:
        return all(labels.get(k) == v for k, v in self.selector.match_labels.items())

    def rule_for(self, failure: str) -> Rule | None:
        return next((r for r in self.rules if r.failure == failure), None)
