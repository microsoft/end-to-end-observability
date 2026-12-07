"""Offline, deterministic Phase A case projections. No storage or delivery side effects."""
from .contracts import OutputScope
from .projection import project_case, validate_projection
from .reducer import notification_preview, reduce_case, validate_case_revision

__all__ = [
    "OutputScope", "project_case", "validate_projection", "reduce_case",
    "validate_case_revision", "notification_preview",
]
