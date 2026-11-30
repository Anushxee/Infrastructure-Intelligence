"""Canonical topology models. All to_dict() outputs conform to shared/contracts/topology/*.

Identity rules
  service_id : stable BUSINESS identity (container *name*), survives restarts / new container ids.
  node id    : RUNTIME identity (container:<id>); may change on every restart. Never used as business identity.
  edge_id    : '<source service_id>-><target service_id>:<remote_port>'; source DEPENDS ON target.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum


def make_edge_id(source: str, target: str, remote_port: int) -> str:
    return f"{source}->{target}:{remote_port}"


@dataclass(frozen=True)
class Service:
    service_id: str
    name: str
    type: str
    environment: str
    host: str
    port: int | None
    status: str                      # healthy|degraded|down|unknown  (discovery alone can only say unknown/down)
    version: str | None = None
    labels: dict = field(default_factory=dict)
    dependencies: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"service_id": self.service_id, "name": self.name, "type": self.type, "environment": self.environment,
                "host": self.host, "port": self.port, "status": self.status, "version": self.version,
                "labels": dict(self.labels), "dependencies": list(self.dependencies)}


@dataclass(frozen=True)
class TopologyNode:
    id: str
    service_id: str
    type: str
    name: str
    image: str | None
    state: str
    networks: tuple[dict, ...]
    docker_exposed_ports: tuple[int, ...]
    observed_listening_ports: tuple[int, ...]
    identified_via: str

    def to_dict(self) -> dict:
        d = {"id": self.id, "service_id": self.service_id, "type": self.type, "name": self.name, "state": self.state,
             "networks": [dict(n) for n in self.networks], "docker_exposed_ports": list(self.docker_exposed_ports),
             "observed_listening_ports": list(self.observed_listening_ports), "identified_via": self.identified_via}
        if self.image is not None:
            d["image"] = self.image
        return d


@dataclass(frozen=True)
class TopologyEdge:
    """One observation of 'source depends on target'. Lifecycle across snapshots lives in TrackedEdge."""
    edge_id: str
    source: str
    target: str
    protocol: str
    remote_port: int
    state: str
    observed_connections: int
    observed_at: str
    evidence: str | None = None

    def to_dict(self) -> dict:
        d = {"edge_id": self.edge_id, "source": self.source, "target": self.target, "protocol": self.protocol,
             "remote_port": self.remote_port, "state": self.state, "observed_connections": self.observed_connections,
             "observed_at": self.observed_at}
        if self.evidence:
            d["evidence"] = self.evidence
        return d


@dataclass(frozen=True)
class Warning_:
    code: str
    message: str
    subject: str | None = None

    def to_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.subject:
            d["subject"] = self.subject
        return d


@dataclass(frozen=True)
class TopologySnapshot:
    snapshot_id: str
    captured_at: str
    discovery_method: str | None
    docker_enrichment_active: bool | None
    nodes: tuple[TopologyNode, ...]
    edges: tuple[TopologyEdge, ...]
    services: tuple[Service, ...]
    warnings: tuple[Warning_, ...] = ()
    schema_version: int = 1

    def service_ids(self) -> set[str]:
        return {s.service_id for s in self.services}

    def edge_ids(self) -> set[str]:
        return {e.edge_id for e in self.edges}

    def to_dict(self) -> dict:
        d = {"schema_version": self.schema_version, "snapshot_id": self.snapshot_id, "captured_at": self.captured_at,
             "generated_at": self.captured_at, "nodes": [n.to_dict() for n in self.nodes],
             "edges": [e.to_dict() for e in self.edges], "services": [s.to_dict() for s in self.services],
             "warnings": [w.to_dict() for w in self.warnings]}
        if self.discovery_method is not None:
            d["discovery_method"] = self.discovery_method
        if self.docker_enrichment_active is not None:
            d["docker_enrichment_active"] = self.docker_enrichment_active
        return d


class EdgeStatus(str, Enum):
    ACTIVE = "ACTIVE"          # seen in the latest snapshot
    UNOBSERVED = "UNOBSERVED"  # both endpoints up, edge simply not sampled -> NOT evidence of removal
    BROKEN = "BROKEN"          # at least one endpoint service is absent
    EXPIRED = "EXPIRED"        # not observed within TTL -> topology knowledge is stale
