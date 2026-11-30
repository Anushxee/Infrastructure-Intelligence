"""Opt-in, authenticated and bounded HTTP fault injection for demo services."""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
from time import perf_counter
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("ii.http_faults")
MIN_DURATION_SECONDS = 5
MAX_DURATION_SECONDS = 20
MAX_DELAY_MS = 2000


class HttpFaultController:
    def __init__(self, service_id: str, environ=None):
        env = os.environ if environ is None else environ
        self.service_id = service_id
        self.enabled = env.get("II_HTTP_FAULTS_ENABLED") == "1"
        self.token = env.get("II_HTTP_FAULT_TOKEN", "")
        if self.enabled and len(self.token) < 24:
            raise RuntimeError("II_HTTP_FAULT_TOKEN must contain at least 24 characters when HTTP fault injection is enabled")
        self.active: dict[str, Any] | None = None

    def _authorize(self, authorization: str | None) -> None:
        supplied = authorization[7:] if authorization and authorization.lower().startswith("bearer ") else ""
        if not self.enabled or not self.token or not hmac.compare_digest(supplied, self.token):
            raise HTTPException(status_code=403 if self.enabled else 404, detail="forbidden" if self.enabled else "HTTP fault injection is disabled")

    def current(self):
        if self.active and time.monotonic() >= self.active["expires_at"]:
            self.active = None
        return self.active

    def install(self, app: FastAPI, metrics=None) -> None:
        @app.middleware("http")
        async def apply_fault(request: Request, call_next):
            if request.url.path in {"/health", "/metrics"} or request.url.path.startswith("/__faults/"):
                return await call_next(request)
            state = self.current()
            if not state:
                return await call_next(request)
            inject_error = False
            if state["mode"] == "http_5xx":
                import random
                inject_error = random.random() < state["error_rate"]
            if state["mode"] == "http_5xx" and not inject_error:
                return await call_next(request)
            started = perf_counter()
            request.scope.setdefault("state", {})["ii_fault_metrics_recorded"] = True
            if state["mode"] == "latency":
                await asyncio.sleep(state["delay_ms"] / 1000)
                response = await call_next(request)
            else:
                response = JSONResponse(status_code=503, content={"detail": "controlled fault injection", "service": self.service_id})
            if metrics is not None:
                metrics.record((perf_counter() - started) * 1000.0, response.status_code)
            return response

        @app.post("/__faults/activate", include_in_schema=False)
        async def activate(payload: dict, authorization: str | None = Header(default=None)):
            self._authorize(authorization)
            mode = payload.get("mode")
            duration = payload.get("duration_seconds")
            delay = payload.get("delay_ms", 500)
            rate = payload.get("error_rate", 1.0)
            if mode not in {"latency", "http_5xx"}:
                raise HTTPException(400, "mode must be latency or http_5xx")
            if type(duration) is not int or not MIN_DURATION_SECONDS <= duration <= MAX_DURATION_SECONDS:
                raise HTTPException(400, f"duration_seconds must be {MIN_DURATION_SECONDS}-{MAX_DURATION_SECONDS}")
            if mode == "latency" and (type(delay) is not int or not 100 <= delay <= MAX_DELAY_MS):
                raise HTTPException(400, f"delay_ms must be 100-{MAX_DELAY_MS}")
            if mode == "http_5xx" and (type(rate) not in {int, float} or not 0 < rate <= 1):
                raise HTTPException(400, "error_rate must be greater than 0 and at most 1")
            self.active = {"mode": mode, "delay_ms": delay, "error_rate": float(rate),
                           "expires_at": time.monotonic() + duration}
            logger.warning("controlled HTTP fault started service=%s mode=%s duration=%s", self.service_id, mode, duration)
            return {"ok": True, "service": self.service_id, "mode": mode, "duration_seconds": duration}

        @app.post("/__faults/deactivate", include_in_schema=False)
        async def deactivate(authorization: str | None = Header(default=None)):
            self._authorize(authorization)
            was_active = self.current() is not None
            self.active = None
            logger.warning("controlled HTTP fault stopped service=%s", self.service_id)
            return {"ok": True, "service": self.service_id, "was_active": was_active}

        @app.get("/__faults/status", include_in_schema=False)
        async def status(authorization: str | None = Header(default=None)):
            self._authorize(authorization)
            state = self.current()
            return {"enabled": self.enabled, "active": bool(state), "mode": state["mode"] if state else None}


def install_http_faults(app: FastAPI, service_id: str, metrics=None) -> HttpFaultController:
    controller = HttpFaultController(service_id)
    controller.install(app, metrics)
    return controller
