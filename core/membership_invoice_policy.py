"""Effective-dated policy selection for membership invoice issuance."""

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DECEMBER_EXCEPTION = "december_exception"
REQUESTS_PAUSED = "paused"
STANDARD_POLICY = "standard"
STANDARD_INVOICE_EXPIRY_SECONDS = 24 * 60 * 60


class MembershipInvoiceRequestsPaused(ValueError):
    """Raised when a new membership invoice is requested during a pause."""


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


def membership_invoice_policy_for(config, now):
    """Select policy from application config, defaulting legacy callers to standard."""
    cutoff = config.get("MEMBERSHIP_INVOICE_EXCEPTION_CUTOFF")
    policy_start = config.get("MEMBERSHIP_INVOICE_NEW_POLICY_START")
    if cutoff is None and policy_start is None:
        return STANDARD_POLICY
    if cutoff is None or policy_start is None:
        raise ValueError("Both membership invoice policy boundaries are required.")

    timezone_name = config.get("COMMUNITY_TIMEZONE", "America/Mexico_City")
    return select_membership_invoice_policy(
        now,
        exception_cutoff=cutoff,
        new_policy_start=policy_start,
        community_timezone=timezone_name,
    )


def membership_invoice_expiry_seconds(config, policy):
    """Return the invoice lifetime selected by the effective pricing policy."""
    if policy == DECEMBER_EXCEPTION:
        raw_expiry = config.get("MEMBERSHIP_INVOICE_EXCEPTION_EXPIRY_SECONDS", 172800)
        try:
            expiry_seconds = int(raw_expiry)
        except (TypeError, ValueError) as exc:
            raise ValueError("Exception invoice expiry must be an integer.") from exc
    else:
        expiry_seconds = STANDARD_INVOICE_EXPIRY_SECONDS

    if expiry_seconds <= 0:
        raise ValueError("Membership invoice expiry must be greater than zero.")
    return expiry_seconds


def membership_invoice_policy_summary(config, now):
    """Return a secret-free summary suitable for startup logs and verification."""
    policy = membership_invoice_policy_for(config, now)
    timezone_name = config.get("COMMUNITY_TIMEZONE", "America/Mexico_City")
    cutoff = config.get("MEMBERSHIP_INVOICE_EXCEPTION_CUTOFF", "not configured")
    policy_start = config.get("MEMBERSHIP_INVOICE_NEW_POLICY_START", "not configured")
    exception_expiry = membership_invoice_expiry_seconds(
        config,
        DECEMBER_EXCEPTION,
    )
    standard_expiry = membership_invoice_expiry_seconds(config, STANDARD_POLICY)
    active_expiry = (
        "none"
        if policy == REQUESTS_PAUSED
        else membership_invoice_expiry_seconds(config, policy)
    )
    return (
        f"Membership invoice policy={policy}; timezone={timezone_name}; "
        f"exception_cutoff={cutoff}; new_policy_start={policy_start}; "
        f"active_expiry_seconds={active_expiry}; "
        f"exception_expiry_seconds={exception_expiry}; "
        f"standard_expiry_seconds={standard_expiry}"
    )
