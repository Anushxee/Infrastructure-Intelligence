"""Raw discovery-agent output  ->  canonical TopologySnapshot.

The discovery agent is NOT modified for this: the normalizer is a pure function over its JSON,
so repeated discovery of the same observation always yields identical ids (idempotent).
"""
from __future__ import annotations
import json, os, re, uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .models import Service, TopologyEdge, TopologyNode, TopologySnapshot, Warning_, make_edge_id

SNAPSHOT_NAMESPACE = uuid.UUID("6f1c2f4e-3b1a-4c53-9a3e-1d1f0b7a9c10")
_SID = re.compile(r"[^a-z0-9_.-]+")
_NODE_ID = re.compile(r"^container:[0-9a-f]+$|^proc:.+$")


class NormalizationError(ValueError):
    pass


@lru_cache(maxsize=None)
def _constants_cached(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_constants(path: str | os.PathLike | None = None) -> dict:
    from ..contracts import shared_dir
    return _constants_cached(str(path or shared_dir() / "constants" / "topology.json"))


def to_utc_z(ts: str) -> str:
    """Parse ISO-8601 (Z, +00:00, or naive=UTC) -> canonical 'YYYY-MM-DDTHH:MM:SS[.ffffff]Z'."""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError) as e:
        raise NormalizationError(f"unparseable timestamp {ts!r}") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def derive_service_id(name: str | None) -> str | None:
    if not name:
        return None
    sid = _SID.sub("-", name.strip().lstrip("/").lower()).strip("-.")
    return sid[:63] or None


def service_display_name(service_id: str, constants: dict) -> str:
    for p in constants.get("strip_name_prefixes", []):
        if service_id.startswith(p) and len(service_id) > len(p):
            return service_id[len(p):]
    return service_id


def _service_type(image: str | None, constants: dict) -> str:
    img = (image or "").lower()
    for kw, typ in constants.get("image_type_keywords", {}).items():
        if kw in img:
            return typ
    return "service"


def _edge_state(raw_edge: dict, constants: dict) -> str:
    codes = constants["tcp_state_codes"]
    if isinstance(raw_edge.get("state"), str):
        return raw_edge["state"].upper()
    states = [codes.get(str(c).upper()) for c in raw_edge.get("observed_states", [])]
    states = [s for s in states if s]
    if "ESTABLISHED" in states:
        return "ESTABLISHED"
    return states[0] if states else "UNKNOWN"


def normalize_snapshot(raw: dict, constants: dict | None = None) -> TopologySnapshot:
    c = constants or load_constants()
    ts = next((raw.get(k) for k in ("generated_at", "captured_at", "timestamp", "observed_at") if raw.get(k)), None)
    if ts is None:
        raise NormalizationError("snapshot has no timestamp (generated_at/captured_at/timestamp/observed_at)")
    captured_at = to_utc_z(ts)
    warnings: list[Warning_] = []

    # ---- nodes -> services (business identity = container NAME) --------------------------------
    chosen: dict[str, dict] = {}
    runtime_to_service: dict[str, str] = {}
    for n in raw.get("nodes", []):
        sid = derive_service_id(n.get("name"))
        if sid is None:
            port = (n.get("observed_listening_ports") or [None])[0]
            sid = f"unnamed-{n.get('type', 'node')}-{port}" if port else None
            if sid is None:
                warnings.append(Warning_("NO_STABLE_NAME", "node has neither a name nor a listening port; skipped", str(n.get("id"))))
                continue
            warnings.append(Warning_("NO_STABLE_NAME", f"node has no name; using fallback service_id {sid}", str(n.get("id"))))
        runtime_to_service[n["id"]] = sid
        prev = chosen.get(sid)
        if prev is not None:
            warnings.append(Warning_("DUPLICATE_SERVICE", f"two nodes resolve to service_id {sid}; preferring a running one", sid))
            if prev.get("state") == "running" and n.get("state") != "running":
                continue
        chosen[sid] = n

    # ---- edges: source DEPENDS ON target ----------------------------------------------------
    edges: dict[str, TopologyEdge] = {}
    for e in raw.get("edges", []):
        src, tgt = runtime_to_service.get(e.get("source")), runtime_to_service.get(e.get("target"))
        port = e.get("remote_port")
        if src is None or tgt is None:
            warnings.append(Warning_("UNRESOLVED_ENDPOINT", "edge endpoint is not a discovered service; dropped", f"{e.get('source')}->{e.get('target')}"))
            continue
        if src == tgt:
            warnings.append(Warning_("SELF_EDGE", "edge from a service to itself; dropped", src))
            continue
        if not isinstance(port, int) or not (1 <= port <= 65535):
            warnings.append(Warning_("INVALID_PORT", f"edge has invalid remote_port {port!r}; dropped", f"{src}->{tgt}"))
            continue
        if port >= c["ephemeral_port_min"]:
            warnings.append(Warning_("EPHEMERAL_REMOTE_PORT",
                                     f"remote_port {port} is in the ephemeral range: a client-side port, so the edge direction is "
                                     f"inverted/legacy (pre-sampling agent). Dropped.", f"{src}->{tgt}:{port}"))
            continue
        eid = make_edge_id(src, tgt, port)
        edge = TopologyEdge(eid, src, tgt, e.get("protocol", "tcp"), port, _edge_state(e, c),
                            int(e.get("observed_connections", 0)), captured_at, e.get("evidence"))
        if eid in edges:
            warnings.append(Warning_("DUPLICATE_EDGE", "duplicate edge observation merged (max connections kept)", eid))
            if edge.observed_connections <= edges[eid].observed_connections:
                continue
        edges[eid] = edge

    # ---- services -------------------------------------------------------------------------
    deps: dict[str, set[str]] = {}
    for ed in edges.values():
        deps.setdefault(ed.source, set()).add(ed.target)
    nodes, services = [], []
    for sid in sorted(chosen):
        n = chosen[sid]
        listening = tuple(sorted(n.get("observed_listening_ports") or []))
        exposed = tuple(sorted(n.get("docker_exposed_ports") or []))
        node_id = n["id"] if _NODE_ID.match(n["id"]) else f"proc:{n['id']}"
        nodes.append(TopologyNode(node_id, sid, n.get("type", "container"), n.get("name") or sid, n.get("image"),
                                  n.get("state", "unknown"), tuple(dict(x) for x in n.get("networks", [])), exposed, listening,
                                  n.get("identified_via", "unknown")))
        running = n.get("state") == "running"
        networks = [x.get("name") for x in n.get("networks", []) if x.get("name")]
        services.append(Service(sid, service_display_name(sid, c), _service_type(n.get("image"), c), c["environment"], c["default_host"],
                                (listening or exposed or (None,))[0], "unknown" if running else "down", None,
                                {"image": n.get("image") or "", **({"network": networks[0]} if networks else {})},
                                tuple(sorted(deps.get(sid, ())))))

    ordered_edges = tuple(edges[k] for k in sorted(edges))
    fingerprint = "|".join([captured_at, ",".join(f"{s.service_id}:{s.status}" for s in services), ",".join(sorted(edges))])
    snapshot_id = str(uuid.uuid5(SNAPSHOT_NAMESPACE, fingerprint))
    return TopologySnapshot(snapshot_id, captured_at, raw.get("discovery_method"), raw.get("docker_enrichment_active"),
                            tuple(nodes), ordered_edges, tuple(services), tuple(warnings))


def normalize_file(path: str | os.PathLike, constants: dict | None = None) -> TopologySnapshot:
    return normalize_snapshot(json.loads(Path(path).read_text(encoding="utf-8")), constants)
