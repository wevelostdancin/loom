"""HTTP surface of the updater service (internal compose network only).

The service is reachable only from other compose services (its port is never
published) and is protected by the shared ``LOOM_UPDATER_TOKEN`` when one is
set. It answers three questions: is a newer image available (``/check``), what
is the current phase (``/status``), and please update (``/apply``).
"""

from __future__ import annotations

import threading
import time
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException

from loom.update.agent import Agent, AgentConfig
from loom.update.state import read_state

__all__ = ["CHECK_TTL_S", "create_updater_app", "run_agent"]

#: How long one registry probe is reused: the UI may poll without hammering
#: the registry, while an explicit "Проверить обновления" bypasses the cache.
CHECK_TTL_S = 300.0


def create_updater_app(config: AgentConfig, *, agent: Agent | None = None) -> FastAPI:
    """Build the updater app; ``agent`` is injectable for tests."""
    app = FastAPI(title="loom updater", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    app.state.agent = agent or Agent(config)
    app.state.busy = False
    app.state.lock = threading.Lock()
    app.state.check_cache = None

    def verify(authorization: str | None = Header(default=None)) -> None:
        """Bearer check; an empty configured token keeps the internal call open."""
        if not config.token:
            return
        if authorization != f"Bearer {config.token}":
            raise HTTPException(status_code=401, detail="Unauthorized")

    secure = [Depends(verify)]

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/status", dependencies=secure)
    def status() -> dict[str, Any]:
        return read_state(config.state_file)

    @app.get("/check", dependencies=secure)
    def check(refresh: bool = False) -> dict[str, Any]:
        """Whether the registry serves an image with a different id."""
        now = time.monotonic()
        with app.state.lock:
            cached = app.state.check_cache
            if not refresh and cached is not None and now - cached[0] < CHECK_TTL_S:
                return cached[1]
        result = app.state.agent.check()
        with app.state.lock:
            app.state.check_cache = (time.monotonic(), result)
        return result

    @app.post("/apply", dependencies=secure, status_code=202)
    def apply() -> dict[str, Any]:
        """Start the pipeline in the background; the API is recreated under it."""
        with app.state.lock:
            if app.state.busy:
                raise HTTPException(status_code=409, detail="an update is already running")
            app.state.busy = True

        def worker() -> None:
            try:
                app.state.agent.apply()
            finally:
                with app.state.lock:
                    app.state.busy = False
                    app.state.check_cache = None

        threading.Thread(target=worker, name="loom-update-apply", daemon=True).start()
        return {"started": True}

    return app


def run_agent(config: AgentConfig, host: str = "0.0.0.0", port: int = 8099) -> None:
    """Serve the updater (uvicorn) until the process is stopped."""
    import uvicorn

    uvicorn.run(create_updater_app(config), host=host, port=port, log_level="info")
