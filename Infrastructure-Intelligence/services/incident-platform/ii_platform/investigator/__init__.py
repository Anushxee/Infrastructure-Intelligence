"""AI investigator (Stage 18). The investigator is an ASSISTANT over stored, structured evidence - never a source of truth, never an executor.
Layers: context (citable facts from durable data) -> provider (proposes an answer; the default is deterministic, no external LLM) -> guard (rejects
anything not backed by a cited fact, caps confidence at the RCA's, allows only runbook-suggested allowlisted actions, and always sets executes=false)."""
from .context import build_context
from .guard import ground
from .provider import DeterministicProvider, QUESTIONS, classify_question
from .service import investigate

__all__ = ["build_context", "ground", "DeterministicProvider", "QUESTIONS", "classify_question", "investigate"]
