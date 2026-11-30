"""Tamper check for a paused run: the checkpointed findings must match the audit log.

The cascade writes one ``cascade.finding`` event per control whose ``output_hash`` is the hash of
the finding. A checkpoint file that was edited (a status flipped, a finding invented or dropped)
no longer matches. This needs no key: it catches an edit of one of the two files, and an attacker
who can rewrite both is as strong as one who can write the run folder directly.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from vendorguard.errors import ConfigError
from vendorguard.models.finding import ControlFinding
from vendorguard.observability.audit_log import read_audit_log
from vendorguard.utils.hashing import hash_obj


def finding_hash(raw: dict[str, Any]) -> str:
    """Hash of a finding as the cascade wrote it (an analyst override is not part of it)."""
    finding = ControlFinding.model_validate(raw).model_copy(update={"override": None})
    return hash_obj(finding.model_dump(mode="json"))


def check_findings_against_audit(findings: Sequence[dict[str, Any]], audit_file: Path) -> None:
    """Raise ``ConfigError`` unless every checkpointed finding has a matching audit event."""
    recorded = {
        e.control_id: e.output_hash
        for e in read_audit_log(audit_file)
        if e.stage == "cascade.finding" and e.control_id
    }
    seen: set[str] = set()
    for raw in findings:
        cid = str(raw.get("control_id"))
        if cid in seen or recorded.get(cid) != finding_hash(raw):
            raise ConfigError(
                f"the checkpoint of this run does not match its audit log (control '{cid}'): "
                "it was changed or is damaged, so it is not resumed"
            )
        seen.add(cid)


__all__ = ["check_findings_against_audit", "finding_hash"]
