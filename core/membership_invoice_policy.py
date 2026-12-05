"""Effective-dated policy selection for membership invoice issuance."""

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DECEMBER_EXCEPTION = "december_exception"
REQUESTS_PAUSED = "paused"
STANDARD_POLICY = "standard"


def _configured_datetime(value, timezone):
    """Parse an ISO datetime, interpreting naive values in the community zone."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invoice policy boundaries must be ISO datetimes.") from exc

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone)
    return parsed.astimezone(timezone)


def select_membership_invoice_policy(
    now,
    *,
    exception_cutoff,
    new_policy_start,
    community_timezone,
):
    """Select the exception, paused, or standard policy at an aware instant."""
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("Invoice policy selection requires an aware datetime.")

    try:
        timezone = ZoneInfo(str(community_timezone))
    except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("A valid community timezone is required.") from exc

    cutoff = _configured_datetime(exception_cutoff, timezone)
    policy_start = _configured_datetime(new_policy_start, timezone)
    if cutoff >= policy_start:
        raise ValueError("The invoice exception cutoff must precede policy start.")

    local_now = now.astimezone(timezone)
    if local_now < cutoff:
        return DECEMBER_EXCEPTION
    if local_now < policy_start:
        return REQUESTS_PAUSED
    return STANDARD_POLICY
