"""Incident memory + similarity (Stage 19). Signatures are structured facts derived from stored incident data; similarity is a transparent weighted comparison whose
every component and reason is returned, so 'why is this similar' is always answerable. Below MIN_SCORE nothing is shown: no random 'previous incidents'."""
from .store import refresh, similar, signature_of
from .similarity import MIN_SCORE, WEIGHTS, score

__all__ = ["refresh", "similar", "signature_of", "MIN_SCORE", "WEIGHTS", "score"]
