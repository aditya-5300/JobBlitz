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

    if res_status == "dry_run_verified" and not clicked:
        return ATTEMPT_PRE_SUBMISSION

    if res_status in ("applied", "submitted", "applied_successfully"):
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


def classify_outcome(
    result: Optional[Dict[str, Any]],
    *,
    dry_run: bool = False,
    is_shutdown: bool = False,
) -> tuple[str, str, Optional[str], str]:
    """Classify an apply result into (status, queue_status, error_message, attempt_state).

    Centralizes explicit status mapping across all workflows so paused, expired,
    skipped, failed, or unknown outcomes never default to 'applied'.
    """
    if not isinstance(result, dict):
        return "failed", "failed", "Invalid empty application result.", ATTEMPT_UNKNOWN

    res_status = str(result.get("status") or "").strip().lower()
    res_path = str(result.get("path") or "").strip().lower()
    raw_msg = str(result.get("message") or "").strip()
    attempt_state = classify_attempt_state(result)
    explicit_state = str(result.get("attempt_state") or "").strip().lower()
    is_already_applied = res_path == "already_applied" or res_status == "already_applied"

    if (
        result.get("uncertain")
        or res_status == "uncertain"
        or (
            res_status not in (
                "applied",
                "submitted",
                "applied_successfully",
                "dry_run_verified",
                "expired",
                "skipped",
                "needs_user_answer",
            )
            and not is_already_applied
            and attempt_state in (ATTEMPT_SUBMITTED_UNCONFIRMED, ATTEMPT_UNKNOWN)
        )
        or (is_shutdown and attempt_state in (ATTEMPT_SUBMITTED_UNCONFIRMED, ATTEMPT_UNKNOWN))
        or ("cannot schedule new futures after shutdown" in raw_msg.lower() and attempt_state in (ATTEMPT_SUBMITTED_UNCONFIRMED, ATTEMPT_UNKNOWN))
    ):
        return (
            "uncertain",
            "uncertain",
            raw_msg or "Submission attempted or interrupted with unverified state; marked uncertain.",
            attempt_state,
        )

    if res_status == "needs_user_answer":
        return (
            "needs_user_answer",
            "deferred",
            raw_msg or "Screening question requires candidate input.",
            attempt_state,
        )

    if res_status == "expired" or res_path == "listing_expired":
        return "expired", "expired", raw_msg or "Listing expired or unavailable", attempt_state

    if res_status == "skipped":
        return "skipped", "skipped", raw_msg or "Skipped", attempt_state

    if is_already_applied:
        return "applied", "completed", None, attempt_state

    if res_status == "dry_run_verified":
        if dry_run and not bool(result.get("clicked_apply", False)):
            return "dry_run_verified", "completed", None, ATTEMPT_PRE_SUBMISSION
        return (
            "uncertain",
            "uncertain",
            raw_msg or "Dry-run result cannot satisfy live submission or ambiguous click state.",
            attempt_state,
        )

    if res_status in ("applied", "submitted", "applied_successfully"):
        if dry_run:
            return "dry_run_verified", "completed", None, ATTEMPT_PRE_SUBMISSION
        if explicit_state == ATTEMPT_CONFIRMED or (explicit_state == "" and attempt_state == ATTEMPT_CONFIRMED):
            return "applied", "completed", None, ATTEMPT_CONFIRMED
        return (
            "uncertain",
            "uncertain",
            raw_msg or "Live submission lacked portal confirmation.",
            attempt_state,
        )

    return "failed", "failed", raw_msg or "Application failed", attempt_state
