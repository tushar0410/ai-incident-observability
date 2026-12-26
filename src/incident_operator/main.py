from __future__ import annotations

import logging
import os
import threading
import time

import kopf
import uvicorn
from kubernetes import config

from .api import create_app
from .cluster import Cluster
from .diagnosis import Diagnoser, make_client
from .engine import Engine
from .store import Store

log = logging.getLogger(__name__)
env = os.environ.get


class Runtime:
    def __init__(self) -> None:
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        self.interval = float(env("SWEEP_INTERVAL_SECONDS", "30"))
        self.last_sweep = time.monotonic()
        store = Store(env("DATABASE_PATH", "incidents.db"))
        llm = make_client(
            env("LLM_PROVIDER", "none"),
            env("LLM_MODEL", ""),
            env("LLM_API_KEY", ""),
            env("LLM_BASE_URL", ""),
        )
        self.engine = Engine(
            Cluster(),
            Diagnoser(llm),
            store,
            stabilization=float(env("STABILIZATION_SECONDS", "60")),
            pending_grace=float(env("PENDING_GRACE_SECONDS", "60")),
            excluded_namespaces=frozenset(env("EXCLUDED_NAMESPACES", "kube-system").split(",")),
        )
        app = create_app(self.engine, store, env("WEBHOOK_TOKEN", ""), self.alive)
        host, port = env("API_HOST", "127.0.0.1"), int(env("API_PORT", "8080"))
        self.server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, access_log=False))

    def alive(self) -> bool:
        return time.monotonic() - self.last_sweep < max(self.interval * 5, 180)

    def start(self) -> None:
        threading.Thread(target=self.server.run, name="api", daemon=True).start()
        threading.Thread(target=self._sweep_forever, name="sweep", daemon=True).start()

    def _sweep_forever(self) -> None:
        while True:
            time.sleep(self.interval)
            try:
                self.engine.sweep()
                self.last_sweep = time.monotonic()
            except Exception:
                log.exception("sweep failed, retrying in %ss", self.interval)


@kopf.on.startup()
def startup(settings: kopf.OperatorSettings, memo: kopf.Memo, **_) -> None:
    settings.posting.enabled = False
    # The watched resource types are fixed, so the operator needs no access to CRDs.
    settings.scanning.disabled = True
    settings.watching.server_timeout = 300
    settings.execution.max_workers = 10
    memo.runtime = Runtime()
    memo.runtime.start()


@kopf.on.event("pods")
def pod_event(type: str | None, body: kopf.Body, memo: kopf.Memo, **_) -> None:
    if type != "DELETED":
        memo.runtime.engine.handle_pod(dict(body))


@kopf.on.event("apps", "v1", "deployments")
def deployment_event(type: str | None, body: kopf.Body, memo: kopf.Memo, **_) -> None:
    if type != "DELETED":
        memo.runtime.engine.handle_deployment(dict(body))


def run() -> None:
    kopf.configure(verbose=False)
    logging.getLogger("kopf.objects").setLevel(logging.WARNING)  # one line per pod event
    kopf.run(clusterwide=True, standalone=True)


if __name__ == "__main__":
    run()
