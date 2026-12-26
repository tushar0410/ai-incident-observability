import json

import httpx
import pytest

from incident_operator.diagnosis import Diagnoser, make_client
from incident_operator.models import Action, Context, Failure, Signal, Workload
from incident_operator.redact import redact

WORKLOAD = Workload("shop", "Deployment", "web")
SIGNAL = Signal(Failure.CRASH_LOOP, "restarted 3 times", "web-1", "app", 1)
ALLOWED = [Action.ROLLBACK, Action.RESTART]


def answer(action="RollbackDeployment", confidence=0.9):
    return json.dumps(
        {
            "summary": "bad config",
            "root_cause": "DB_HOST is missing",
            "confidence": confidence,
            "recommended_action": action,
        }
    )


def diagnose(provider, respond):
    http = httpx.Client(transport=httpx.MockTransport(respond))
    llm = make_client(provider, "test-model", "key", http=http)
    return Diagnoser(llm).diagnose(WORKLOAD, SIGNAL, Context(recent_rollout=True), ALLOWED)


def openai_reply(text):
    return lambda _: httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


def test_openai_compatible_provider():
    result = diagnose("openai", openai_reply(f"```json\n{answer()}\n```"))
    assert result.recommended_action == Action.ROLLBACK
    assert result.diagnosed_by == "openai:test-model"


def test_anthropic_provider():
    def respond(request):
        assert request.url.path == "/v1/messages"
        assert request.headers["x-api-key"] == "key"
        return httpx.Response(200, json={"content": [{"type": "text", "text": answer()}]})

    assert diagnose("anthropic", respond).diagnosed_by == "anthropic:test-model"


@pytest.mark.parametrize(
    "respond",
    [
        lambda _: httpx.Response(500),
        openai_reply("I think you should restart it"),
        openai_reply(answer(action="kubectl delete namespace shop")),
        openai_reply(answer(action="ScaleUp")),
        openai_reply(answer(confidence=7)),
    ],
    ids=["http-error", "not-json", "invented-action", "action-not-in-policy", "bad-confidence"],
)
def test_unusable_llm_answers_fall_back_to_rules(respond):
    result = diagnose("openai", respond)
    assert result.diagnosed_by == "rules (LLM unavailable)"
    assert result.recommended_action in ALLOWED


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("DB_PASSWORD=hunter2 retrying", "hunter2"),
        ('{"api_key": "abc123", "user": "bob"}', "abc123"),
        ("postgres://app:s3cret@db:5432/shop", "s3cret"),
        ("Authorization: Bearer abcdef123456", "abcdef123456"),
        ("using AKIAABCDEFGHIJKLMNOP", "AKIAABCDEFGHIJKLMNOP"),
    ],
)
def test_redaction(line, secret):
    assert secret not in redact(line)


def test_redaction_keeps_ordinary_log_lines():
    line = "ERROR connection to db:5432 refused after 3 attempts"
    assert redact(line) == line
