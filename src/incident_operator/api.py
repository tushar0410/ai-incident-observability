from __future__ import annotations

import hmac
import logging
from collections.abc import Callable
from typing import Annotated

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from . import __version__
from .engine import Engine
from .models import Status
from .store import Store

log = logging.getLogger(__name__)


class Alert(BaseModel):
    status: str
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)


class AlertmanagerPayload(BaseModel):
    alerts: list[Alert]


def create_app(
    engine: Engine, store: Store, webhook_token: str, is_alive: Callable[[], bool]
) -> FastAPI:
    app = FastAPI(title="Incident Operator", version=__version__)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        if not is_alive():
            raise HTTPException(503, "the reconcile loop has stalled")
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/incidents")
    def list_incidents(
        status: Status | None = None,
        namespace: str | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
    ) -> list[dict]:
        return store.search(status, namespace, limit)

    @app.get("/incidents/{incident_id}")
    def get_incident(incident_id: int) -> dict:
        incident = store.get(incident_id)
        if incident is None:
            raise HTTPException(404, "incident not found")
        return incident

    @app.post("/webhooks/alertmanager", status_code=202)
    def alertmanager(
        payload: AlertmanagerPayload,
        background: BackgroundTasks,
        authorization: Annotated[str, Header()] = "",
    ) -> dict[str, int]:
        # Alerts can trigger remediation, so the endpoint stays closed until a token is set.
        if not webhook_token:
            raise HTTPException(403, "the webhook is disabled: no token is configured")
        expected = f"Bearer {webhook_token}".encode()
        if not hmac.compare_digest(authorization.encode(), expected):
            raise HTTPException(401, "invalid token")
        background.add_task(_handle_alerts, engine, payload.alerts)
        return {"accepted": len(payload.alerts)}

    return app


def _handle_alerts(engine: Engine, alerts: list[Alert]) -> None:
    for alert in alerts:
        name = alert.labels.get("alertname", "alert")
        message = alert.annotations.get("description") or alert.annotations.get("summary") or name
        try:
            if not engine.handle_alert(alert.status, alert.labels, message):
                log.info("ignored %s: it does not map to a known workload", name)
        except Exception:
            log.exception("could not process alert %s", name)
