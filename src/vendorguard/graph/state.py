"""The typed state that flows through the graph and is checkpointed after every step.

Only plain JSON data lives here (so any checkpointer can store it); the heavy collaborators
(providers, agents, retrieval evidence) sit in ``GraphRuntime`` and are rebuilt on resume.
"""

from typing import TypedDict

from vendorguard.models._base import ContractModel, NonEmptyStr
from vendorguard.models.finding import DraftStatus


class OverrideRequest(ContractModel):
    """One analyst decision handed to a paused run."""

    control_id: NonEmptyStr
    status: DraftStatus
    reason: NonEmptyStr
    analyst: NonEmptyStr


class GraphState(TypedDict, total=False):
    """Everything the nodes read and write. ``total=False``: it fills up as the run advances."""

    vendor_id: str
    run_id: str
    doc_paths: list[str]
    profile: dict[str, object]  # VendorProfile
    inherent: dict[str, object]  # InherentRisk
    pending: list[str]  # control ids still to assess, sorted
    findings: list[dict[str, object]]  # ControlFinding dumps, in assessment order
    needs_review: list[str]  # control ids the system could not settle
    overrides: list[dict[str, object]]  # OverrideRequest dumps, set by the analyst while paused
    result_hash: str
    status: str  # running | paused | done


__all__ = ["GraphState", "OverrideRequest"]
