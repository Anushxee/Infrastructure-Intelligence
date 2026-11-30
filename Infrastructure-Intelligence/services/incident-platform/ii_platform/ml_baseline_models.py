"""Validation models for explicit ML healthy-baseline approvals."""
from __future__ import annotations

from datetime import datetime
from typing import Any
from pydantic import BaseModel, ConfigDict, Field, model_validator


class BaselineApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: str = Field(min_length=1, max_length=200)
    metric: str = Field(min_length=1, max_length=200)
    unit: str = Field(default="", max_length=80)
    labels: dict[str, Any] = Field(default_factory=dict)
    source: str = Field(default="", max_length=120)
    healthy_from: datetime
    healthy_until: datetime
    rationale: str = Field(min_length=12, max_length=1000)
    provenance: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_window(self):
        if self.healthy_from.tzinfo is None or self.healthy_until.tzinfo is None:
            raise ValueError("healthy baseline timestamps must include a timezone")
        if self.healthy_until <= self.healthy_from:
            raise ValueError("healthy_until must be after healthy_from")
        self.rationale = self.rationale.strip()
        if len(self.rationale) < 12:
            raise ValueError("rationale must contain at least 12 non-whitespace characters")
        return self
