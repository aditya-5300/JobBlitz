"""Shared explicit submission attempt-state contract across Naukri and ATS apply flows."""
from typing import Any, Dict, Optional

ATTEMPT_PRE_SUBMISSION = "pre_submission"
ATTEMPT_SUBMITTED_UNCONFIRMED = "submission_attempted"
ATTEMPT_CONFIRMED = "confirmed"
ATTEMPT_UNKNOWN = "unknown"

VALID_ATTEMPT_STATES = {
    ATTEMPT_PRE_SUBMISSION,
    ATTEMPT_SUBMITTED_UNCONFIRMED,
    ATTEMPT_CONFIRMED,
    ATTEMPT_UNKNOWN,
}

_STATE_RANK = {
    ATTEMPT_PRE_SUBMISSION: 0,
    ATTEMPT_UNKNOWN: 1,
    ATTEMPT_SUBMITTED_UNCONFIRMED: 2,
    ATTEMPT_CONFIRMED: 3,
}


def advance_attempt_state(
    current: Optional[str],
    candidate: Optional[str],
    *,
    explicit_proof: bool = False,
) -> str:
    """Monotonically advance attempt_state without silent downgrades to pre_submission."""
    cur = str(current or "").strip().lower()
    cand = str(candidate or "").strip().lower()
    if cur not in VALID_ATTEMPT_STATES:
        cur = ATTEMPT_UNKNOWN if current is not None else ATTEMPT_PRE_SUBMISSION
    if cand not in VALID_ATTEMPT_STATES:
        cand = ATTEMPT_UNKNOWN

    if explicit_proof and cand == ATTEMPT_PRE_SUBMISSION and cur in (ATTEMPT_PRE_SUBMISSION, ATTEMPT_UNKNOWN):
        return ATTEMPT_PRE_SUBMISSION

    return cand if _STATE_RANK[cand] >= _STATE_RANK[cur] else cur


def classify_attempt_state(result: Optional[Dict[str, Any]]) -> str:
    """Classify an application result into the explicit attempt-state contract.

    Missing or ambiguous state never defaults to pre_submission so potentially
    submitted work is never retried or requeued blindly.
    """
    if not isinstance(result, dict):
        return ATTEMPT_UNKNOWN

    res_status = str(result.get("status") or "").strip().lower()
    is_uncertain = bool(result.get("uncertain")) or res_status == "uncertain"
    clicked = bool(result.get("clicked_apply", False))
    explicit = str(result.get("attempt_state") or "").strip().lower()

    if is_uncertain:
        return ATTEMPT_SUBMITTED_UNCONFIRMED if clicked else ATTEMPT_UNKNOWN

    if res_status in ("applied", "submitted", "applied_successfully", "dry_run_verified"):
        return ATTEMPT_CONFIRMED

    if explicit in VALID_ATTEMPT_STATES:
        if explicit == ATTEMPT_PRE_SUBMISSION and clicked:
            return ATTEMPT_SUBMITTED_UNCONFIRMED
        return explicit

    if clicked:
        return ATTEMPT_SUBMITTED_UNCONFIRMED

    return ATTEMPT_UNKNOWN


def should_requeue_on_shutdown(
    result: Optional[Dict[str, Any]],
    *,
    is_shutdown: bool,
) -> bool:
    """Return True only for proven pre-submission failures during server/executor shutdown."""
    if not isinstance(result, dict):
        return False
    res_status = str(result.get("status") or "").strip().lower()
    raw_msg = str(result.get("message") or "").lower()
    shutdown_signal = is_shutdown or ("cannot schedule new futures after shutdown" in raw_msg)
    if not shutdown_signal or res_status not in ("error", "failed"):
        return False
    return classify_attempt_state(result) == ATTEMPT_PRE_SUBMISSION
