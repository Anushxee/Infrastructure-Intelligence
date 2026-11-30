"""Executes an ALREADY APPROVED, ALREADY VALIDATED action. The argv is built here from fixed templates + validated parameters:
there is no field, anywhere, that carries a command line, and no shell is ever involved (shell=False, list argv).

Modes (env II_ACTIONS_MODE):
  dry_run (default) - mutating actions are NOT executed: the exact argv that WOULD run is recorded, effects_applied=false. Read-only
                      actions (health checks) always run for real: they change nothing.
  live              - mutating actions run with a hard timeout.
A success here means 'the command exited 0'. It is NEVER recovery: the incident status is untouched and RESOLVED still needs objective evidence."""
from __future__ import annotations
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from ii_shared import contracts
from .catalog import SERVICE_RE, catalog

MODES = ("dry_run", "live")


@dataclass(frozen=True)
class ExecResult:
    ok: bool
    mode: str
    effects_applied: bool
    summary: str
    error: str | None
    duration_ms: int


def build_argv(action_type: str, params: dict) -> list[str] | None:
    """Fixed templates only. None = not a subprocess action (health check)."""
    sid = params["service_id"]
    if not SERVICE_RE.match(sid):                                   # defence in depth: validate() already guaranteed this
        raise ValueError("service_id is not a plain container name")
    if action_type in ("RESTART_SERVICE", "RESTART_DATABASE"):
        grace = params["grace_seconds"]
        if not isinstance(grace, int) or isinstance(grace, bool) or not 0 <= grace <= 30:
            raise ValueError("grace_seconds out of bounds")
        return ["docker", "restart", "-t", str(grace), sid]
    if action_type == "FLUSH_CACHE":
        return ["docker", "exec", sid, "redis-cli", "FLUSHALL"]
    if action_type == "RUN_HEALTH_CHECK":
        return None
    raise ValueError(f"no executor for {action_type}")


def _probe_url(service_id: str) -> str | None:
    probes = json.loads((contracts.shared_dir() / "constants" / "probes.json").read_text(encoding="utf-8"))
    return next((t["url"] for t in probes["targets"] if t["service_id"] == service_id), None)


class Executor:
    def __init__(self, mode: str | None = None, runner=subprocess.run, http_open=urllib.request.urlopen):
        self.mode = mode or os.environ.get("II_ACTIONS_MODE", "dry_run")
        if self.mode not in MODES:
            raise RuntimeError(f"II_ACTIONS_MODE must be one of {MODES}, got {self.mode!r}")
        self._run, self._open = runner, http_open

    def run(self, action_type: str, params: dict, timeout_s: float) -> ExecResult:
        timeout_s = min(float(timeout_s), float(catalog()["limits"]["max_execution_seconds"]))
        t0 = time.monotonic()
        ms = lambda: int((time.monotonic() - t0) * 1000)             # noqa: E731
        try:
            argv = build_argv(action_type, params)
        except ValueError as e:
            return ExecResult(False, self.mode, False, "refused: invalid parameters at execution time", str(e), ms())
        if argv is None:
            return self._health_check(params["service_id"], timeout_s, t0)
        if self.mode == "dry_run":
            return ExecResult(True, "dry_run", False, f"DRY RUN: would run `{' '.join(argv)}`; nothing was changed", None, ms())
        try:
            p = self._run(argv, shell=False, capture_output=True, text=True, timeout=timeout_s, check=False)
        except subprocess.TimeoutExpired:
            return ExecResult(False, "live", False, f"`{' '.join(argv)}` did not finish within {timeout_s:.0f}s", "timed out; the outcome is unknown, verify the service state", ms())
        except FileNotFoundError:
            return ExecResult(False, "live", False, f"`{argv[0]}` is not installed on this host", "executable not found", ms())
        except OSError as e:
            return ExecResult(False, "live", False, f"could not start `{argv[0]}`", f"{type(e).__name__}: {e}"[:900], ms())
        tail = ((p.stderr or p.stdout or "").strip())[:500]
        if p.returncode == 0:
            return ExecResult(True, "live", True, f"`{' '.join(argv)}` exited 0. This is NOT recovery: verify with telemetry and health evidence.", None, ms())
        return ExecResult(False, "live", False, f"`{' '.join(argv)}` exited {p.returncode}", f"exit {p.returncode}: {tail}"[:900], ms())

    def _health_check(self, service_id: str, timeout_s: float, t0: float) -> ExecResult:
        ms = lambda: int((time.monotonic() - t0) * 1000)             # noqa: E731
        url = _probe_url(service_id)
        if url is None:
            return ExecResult(False, "live", False, f"no health endpoint is configured for {service_id}", "no probe target", ms())
        try:
            with self._open(urllib.request.Request(url, method="GET"), timeout=timeout_s) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        except Exception as e:                                       # noqa: BLE001  (connection refused, timeout, DNS ...)
            return ExecResult(False, "live", False, f"GET {url} failed", f"{type(e).__name__}: {e}"[:900], ms())
        ok = 200 <= code < 300
        return ExecResult(ok, "live", False, f"GET {url} -> HTTP {code} (read-only; nothing changed)", None if ok else f"HTTP {code}", ms())
