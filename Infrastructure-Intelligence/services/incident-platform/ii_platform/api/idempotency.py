"""Command execution wrapper: ONE transaction around [idempotency reservation + mutation + response record].

* A crash can never leave a recorded key without its effect (or the reverse): they commit together.
* Two concurrent requests with the same key serialise on the key's unique index: the second waits, then replays.
* Domain errors are returned as responses INSIDE the transaction, so their audit rows (REJECTED/CONFLICT/DENIED) are committed;
  the reservation is deleted so the client may retry after fixing the cause. Unexpected exceptions roll everything back (500).
* Successful (2xx) responses are stored and replayed byte-for-byte with 'Idempotent-Replay: true'.
Key scope = actor + method + path + client key; reuse with a DIFFERENT body is a 409 (IDEMPOTENCY_KEY_REUSED).
"""
from __future__ import annotations
import hashlib, json, re
from typing import Callable

from psycopg.types.json import Jsonb
from fastapi.responses import JSONResponse

from . import errors
from .errors import ApiError

_KEY = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")
TTL_HOURS = 24


def purge_expired(conn, hours: int = TTL_HOURS) -> int:
    return conn.execute("DELETE FROM idempotency_keys WHERE created_at < now() - make_interval(hours => %s)", (hours,)).rowcount


def _hash(method: str, path: str, body) -> str:
    return hashlib.sha256(json.dumps([method, path, body], sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def execute(conn, *, actor: str, method: str, path: str, body, key: str | None, required: bool,
            handler: Callable[[], tuple[int, dict]]) -> JSONResponse:
    if key is not None and not _KEY.match(key):
        raise ApiError(400, "INVALID_IDEMPOTENCY_KEY", "Idempotency-Key must be 8-128 characters of [A-Za-z0-9_.:-]")
    if key is None and required:
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", f"{method} {path} requires an Idempotency-Key header (a client-generated unique id per command)")
    composite = f"{actor}|{method}|{path}|{key}" if key else None
    req_hash = _hash(method, path, body)
    with conn.transaction():
        if composite:
            reserved = False
            for _ in range(2):
                mine = conn.execute("INSERT INTO idempotency_keys(key,request_hash,response_status,response_body) VALUES (%s,%s,0,'{}') ON CONFLICT (key) DO NOTHING RETURNING key",
                                    (composite, req_hash)).fetchone()
                if mine:
                    reserved = True
                    break
                row = conn.execute("SELECT request_hash, response_status, response_body, (created_at < now() - make_interval(hours => %s)) AS expired FROM idempotency_keys WHERE key=%s",
                                   (TTL_HOURS, composite)).fetchone()
                if row and row["expired"]:
                    conn.execute("DELETE FROM idempotency_keys WHERE key=%s", (composite,)); continue
                if row["request_hash"] != req_hash:
                    return JSONResponse(errors.body("IDEMPOTENCY_KEY_REUSED", "this Idempotency-Key was already used with a different request"), status_code=409)
                return JSONResponse(row["response_body"], status_code=row["response_status"], headers={"Idempotent-Replay": "true"})
            if not reserved:                                             # lost the race twice: never run the handler without a reservation
                raise ApiError(409, "IDEMPOTENCY_IN_PROGRESS", "an identical request is being processed; retry shortly")
        try:
            status, payload = handler()
        except Exception as e:                                           # noqa: BLE001
            translated = errors.translate(e)
            if translated is None:
                raise                                                    # unexpected: roll back everything, 500
            if composite:
                conn.execute("DELETE FROM idempotency_keys WHERE key=%s", (composite,))
            return JSONResponse(translated[1], status_code=translated[0], headers=getattr(e, "headers", None) or None)
        if composite:
            conn.execute("UPDATE idempotency_keys SET response_status=%s, response_body=%s WHERE key=%s", (status, Jsonb(payload), composite))
        return JSONResponse(payload, status_code=status)
