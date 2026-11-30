"""Small dependency-free Prometheus metrics for the TaskFlow demo services."""
from __future__ import annotations
from collections import deque
import os
from pathlib import Path
from time import perf_counter, monotonic_ns
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse


class RequestMetrics:
    def __init__(self, service_id: str, window_size: int = 100):
        self.service_id = service_id
        self.recent = deque(maxlen=window_size)
        self.cgroup_root = Path(os.getenv("II_CGROUP_ROOT", "/sys/fs/cgroup"))
        self._previous_cpu_usage = None
        self._previous_cpu_time = None

    def _container_cpu_percent(self):
        try:
            usage_line = next(line for line in (self.cgroup_root / "cpu.stat").read_text().splitlines()
                              if line.startswith("usage_usec "))
            usage = int(usage_line.split()[1])
            quota_text, period_text = (self.cgroup_root / "cpu.max").read_text().split()
            period = int(period_text)
            capacity = (os.cpu_count() or 1) if quota_text == "max" else int(quota_text) / period
            now = monotonic_ns()
            if capacity <= 0 or period <= 0:
                return None
            if self._previous_cpu_usage is None:
                self._previous_cpu_usage, self._previous_cpu_time = usage, now
                return None
            wall_usec = (now - self._previous_cpu_time) / 1000.0
            delta_usec = max(0, usage - self._previous_cpu_usage)
            self._previous_cpu_usage, self._previous_cpu_time = usage, now
            if wall_usec <= 0:
                return None
            return max(0.0, min(100.0, delta_usec / wall_usec / capacity * 100.0))
        except (OSError, ValueError, StopIteration, ZeroDivisionError):
            return None

    def _container_memory_percent(self):
        try:
            current = int((self.cgroup_root / "memory.current").read_text())
            raw_limit = (self.cgroup_root / "memory.max").read_text().strip()
            if raw_limit == "max":
                return None
            limit = int(raw_limit)
            if limit <= 0:
                return None
            return max(0.0, min(100.0, current / limit * 100.0))
        except (OSError, ValueError, ZeroDivisionError):
            return None

    def record(self, duration_ms: float, status_code: int) -> None:
        self.recent.append((max(0.0, float(duration_ms)), int(status_code) >= 500))

    def render(self) -> str:
        count = len(self.recent)
        average = sum(item[0] for item in self.recent) / count if count else 0.0
        failures = sum(1 for _duration, failed in self.recent if failed)
        label = self.service_id.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')
        lines = [
            "# HELP ii_app_request_latency_ms Mean HTTP response latency over the most recent 100 requests.",
            "# TYPE ii_app_request_latency_ms gauge",
            f'ii_app_request_latency_ms{{service_id="{label}"}} {average}',
            "# HELP ii_app_error_rate_ratio Fraction of the most recent 100 HTTP requests returning 5xx.",
            "# TYPE ii_app_error_rate_ratio gauge",
            f'ii_app_error_rate_ratio{{service_id="{label}"}} {failures / count if count else 0.0}',
            "# HELP ii_app_requests_total Number of requests in the current rolling window.",
            "# TYPE ii_app_requests_total gauge",
            f'ii_app_requests_total{{service_id="{label}"}} {count}',
        ]
        cpu = self._container_cpu_percent()
        memory = self._container_memory_percent()
        if cpu is not None:
            lines.extend(["# HELP ii_app_cpu_percent Container CPU utilization relative to its cgroup CPU quota.",
                          "# TYPE ii_app_cpu_percent gauge", f'ii_app_cpu_percent{{service_id="{label}"}} {cpu}'])
        if memory is not None:
            lines.extend(["# HELP ii_app_memory_percent Container memory usage relative to its cgroup memory limit.",
                          "# TYPE ii_app_memory_percent gauge", f'ii_app_memory_percent{{service_id="{label}"}} {memory}'])
        lines.append("")
        return "\n".join(lines)


def install_metrics(app: FastAPI, service_id: str) -> RequestMetrics:
    metrics = RequestMetrics(service_id)

    @app.middleware("http")
    async def observe_requests(request: Request, call_next):
        if request.url.path == "/metrics" or request.url.path.startswith("/__faults/"):
            return await call_next(request)
        started = perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            if not request.scope.get("state", {}).get("ii_fault_metrics_recorded"):
                metrics.record((perf_counter() - started) * 1000.0, status_code)

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint():
        return PlainTextResponse(metrics.render(), media_type="text/plain; version=0.0.4")

    return metrics
