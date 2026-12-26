from fastapi.testclient import TestClient

from conftest import World, deployment
from incident_operator.api import create_app

LABELS = {"namespace": "shop", "deployment": "web", "failure_type": "HighResourceUsage"}
PAYLOAD = {"alerts": [{"status": "firing", "labels": LABELS}]}


def client(token="t0ken", alive=True):
    world = World()
    world.policy({"HighResourceUsage": ["ScaleUp"]})
    world.cluster.deployment_list = [deployment()]
    return TestClient(create_app(world.engine, world.store, token, lambda: alive))


def test_authenticated_alert_becomes_an_incident_with_a_timeline():
    api = client()
    headers = {"Authorization": "Bearer t0ken"}
    assert api.post("/webhooks/alertmanager", json=PAYLOAD, headers=headers).status_code == 202
    assert [i["name"] for i in api.get("/incidents?status=remediating").json()] == ["web"]
    timeline = api.get("/incidents/1").json()["timeline"]
    assert [e["type"] for e in timeline] == ["detected", "diagnosed", "action"]


def test_webhook_rejects_bad_tokens_and_is_closed_without_one():
    headers = {"Authorization": "Bearer "}
    assert client().post("/webhooks/alertmanager", json=PAYLOAD, headers=headers).status_code == 401
    closed = client(token="")
    assert closed.post("/webhooks/alertmanager", json=PAYLOAD, headers=headers).status_code == 403


def test_health_reports_a_stalled_loop():
    assert client(alive=False).get("/healthz").status_code == 503
