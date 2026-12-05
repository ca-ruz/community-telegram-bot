from datetime import datetime, timezone

import pytest

from core.membership_invoice_policy import (
    DECEMBER_EXCEPTION,
    REQUESTS_PAUSED,
    STANDARD_POLICY,
    membership_invoice_policy_summary,
    select_membership_invoice_policy,
)


COMMUNITY_TIMEZONE = "America/Mexico_City"
EXCEPTION_CUTOFF = "2026-12-05T00:00:00"
NEW_POLICY_START = "2026-12-07T00:00:00"


def _policy_at(instant):
    """Select the configured December policy for a UTC instant."""
    return select_membership_invoice_policy(
        instant,
        exception_cutoff=EXCEPTION_CUTOFF,
        new_policy_start=NEW_POLICY_START,
        community_timezone=COMMUNITY_TIMEZONE,
    )


def test_exception_policy_applies_before_friday_midnight_local():
    """Friday invoices use the exception policy until the local cutoff."""
    instant = datetime(2026, 12, 5, 5, 59, tzinfo=timezone.utc)

    assert _policy_at(instant) == DECEMBER_EXCEPTION


@pytest.mark.parametrize(
    "instant",
    [
        datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 7, 5, 59, tzinfo=timezone.utc),
    ],
)
def test_requests_are_paused_between_cutoff_and_monday_start(instant):
    """The weekend pause includes the exact cutoff and ends at Monday midnight."""
    assert _policy_at(instant) == REQUESTS_PAUSED


def test_standard_policy_starts_at_monday_midnight_local():
    """The new policy activates at its configured community-local boundary."""
    instant = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc)

    assert _policy_at(instant) == STANDARD_POLICY


def test_policy_boundaries_accept_explicit_timezone_offsets():
    """Explicit boundary offsets are converted into the community timezone."""
    policy = select_membership_invoice_policy(
        datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc),
        exception_cutoff="2026-12-05T00:00:00-06:00",
        new_policy_start="2026-12-07T00:00:00-06:00",
        community_timezone=COMMUNITY_TIMEZONE,
    )

    assert policy == STANDARD_POLICY


def test_policy_requires_an_aware_current_datetime():
    """Naive current times cannot silently choose a policy boundary."""
    with pytest.raises(ValueError, match="aware datetime"):
        _policy_at(datetime(2026, 12, 4, 18, 0))


def test_policy_rejects_invalid_or_reversed_boundaries():
    """Invalid settings fail explicitly instead of selecting a wrong policy."""
    with pytest.raises(ValueError, match="ISO datetimes"):
        select_membership_invoice_policy(
            datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc),
            exception_cutoff="not-a-date",
            new_policy_start=NEW_POLICY_START,
            community_timezone=COMMUNITY_TIMEZONE,
        )

    with pytest.raises(ValueError, match="must precede"):
        select_membership_invoice_policy(
            datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc),
            exception_cutoff=NEW_POLICY_START,
            new_policy_start=EXCEPTION_CUTOFF,
            community_timezone=COMMUNITY_TIMEZONE,
        )


def test_policy_rejects_unknown_community_timezone():
    """Unknown timezone names fail explicitly rather than using UTC silently."""
    with pytest.raises(ValueError, match="valid community timezone"):
        select_membership_invoice_policy(
            datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc),
            exception_cutoff=EXCEPTION_CUTOFF,
            new_policy_start=NEW_POLICY_START,
            community_timezone="Not/A_Timezone",
        )


def test_startup_summary_reports_effective_policy_and_safe_configuration():
    """Startup diagnostics identify the cutover without exposing credentials."""
    config = {
        "COMMUNITY_TIMEZONE": COMMUNITY_TIMEZONE,
        "MEMBERSHIP_INVOICE_EXCEPTION_CUTOFF": EXCEPTION_CUTOFF,
        "MEMBERSHIP_INVOICE_NEW_POLICY_START": NEW_POLICY_START,
        "MEMBERSHIP_INVOICE_EXCEPTION_EXPIRY_SECONDS": 172800,
    }

    summary = membership_invoice_policy_summary(
        config,
        datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc),
    )

    assert "policy=paused" in summary
    assert f"timezone={COMMUNITY_TIMEZONE}" in summary
    assert f"exception_cutoff={EXCEPTION_CUTOFF}" in summary
    assert f"new_policy_start={NEW_POLICY_START}" in summary
    assert "active_expiry_seconds=none" in summary
    assert "exception_expiry_seconds=172800" in summary
    assert "standard_expiry_seconds=86400" in summary
    assert "secret" not in summary.lower()
