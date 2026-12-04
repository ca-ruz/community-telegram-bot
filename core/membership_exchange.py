"""Exchange-rate retrieval and MXN-to-millisatoshi conversion helpers."""

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_UP
import json
import logging
import threading
from urllib.request import Request, urlopen
from urllib.parse import urlsplit

from core.community_timezone import get_community_timezone
from tools.local.data_manager import load_json, save_json

logger = logging.getLogger(__name__)
_MONTHLY_RATE_LOCK = threading.Lock()

MSATOSHIS_PER_BTC = Decimal("100000000000")


class ExchangeRateError(ValueError):
    """Raised when a usable exchange rate is unavailable."""


class MonthlyRateSnapshotExists(ValueError):
    """Raised when a monthly exchange-rate snapshot already exists."""


def _timestamp(now=None):
    """Return a timezone-aware UTC datetime for cache comparisons."""
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        return current_time.replace(tzinfo=timezone.utc)
    return current_time.astimezone(timezone.utc)


def _timestamp_text(value):
    """Return an ISO timestamp for a cache record."""
    return _timestamp(value).isoformat()


def _parse_timestamp(value):
    """Parse a cache timestamp or return ``None`` for invalid input."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _timestamp(parsed)


def _normalize_rate(value):
    """Return a positive finite MXN-per-BTC rate as a Decimal."""
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ExchangeRateError("Exchange rate is not numeric.") from None
    if not rate.is_finite() or rate <= 0:
        raise ExchangeRateError("Exchange rate must be positive and finite.")
    return rate


def parse_mxn_per_btc_rate(payload):
    """Extract an MXN-per-BTC rate from a supported provider response."""
    value = None
    if isinstance(payload, dict):
        bitcoin = payload.get("bitcoin")
        if isinstance(bitcoin, dict):
            value = bitcoin.get("mxn")
        if value is None:
            value = payload.get("mxn_per_btc", payload.get("rate"))
    return _normalize_rate(value)


def fetch_mxn_per_btc_rate(url, timeout_seconds):
    """Fetch and parse one MXN-per-BTC exchange rate from an HTTP endpoint."""
    request = Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "membership-payment-bot"},
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            payload = json.load(response)
    except Exception as error:
        raise ExchangeRateError("Could not fetch the exchange rate.") from error
    return parse_mxn_per_btc_rate(payload)


class MxnBtcRateProvider:
    """Load a bounded exchange-rate cache and refresh it when it expires."""

    def __init__(
        self,
        url,
        cache_file,
        max_age_seconds=900,
        timeout_seconds=10,
        fetcher=None,
    ):
        """Initialize a provider with a URL, cache path, and freshness limit."""
        self.url = str(url).strip()
        self.cache_file = cache_file
        self.max_age_seconds = int(max_age_seconds)
        self.timeout_seconds = int(timeout_seconds)
        self.fetcher = fetcher or fetch_mxn_per_btc_rate

    def _cached_rate(self, now):
        """Return a fresh cached rate, or ``None`` when the cache is unusable."""
        cached = load_json(self.cache_file, {})
        if not isinstance(cached, dict):
            return None
        fetched_at = _parse_timestamp(cached.get("fetched_at"))
        if fetched_at is None:
            return None
        age_seconds = (now - fetched_at).total_seconds()
        if age_seconds < 0 or age_seconds > self.max_age_seconds:
            return None
        try:
            return _normalize_rate(cached.get("mxn_per_btc"))
        except ExchangeRateError:
            return None

    def get_rate(self, now=None):
        """Return a fresh rate, refreshing the cache or raising on failure."""
        current_time = _timestamp(now)
        cached_rate = self._cached_rate(current_time)
        if cached_rate is not None:
            return cached_rate
        if not self.url:
            raise ExchangeRateError("Exchange-rate URL is not configured.")
        if self.max_age_seconds <= 0 or self.timeout_seconds <= 0:
            raise ExchangeRateError("Exchange-rate cache and timeout settings are invalid.")

        try:
            rate = _normalize_rate(self.fetcher(self.url, self.timeout_seconds))
        except ExchangeRateError:
            raise
        except Exception as error:
            raise ExchangeRateError("Could not obtain a valid exchange rate.") from error

        save_json(
            self.cache_file,
            {
                "mxn_per_btc": str(rate),
                "fetched_at": _timestamp_text(current_time),
                "source_url": self.url,
            },
        )
        return rate


def normalize_rate_period(period):
    """Validate and normalize a monthly billing period as YYYY-MM."""
    if not isinstance(period, str) or len(period) != 7 or period[4] != "-":
        raise ValueError("Billing period must use YYYY-MM format.")
    try:
        parsed = date.fromisoformat(f"{period}-01")
    except ValueError:
        raise ValueError("Billing period must use YYYY-MM format.") from None
    if parsed.strftime("%Y-%m") != period:
        raise ValueError("Billing period must use YYYY-MM format.")
    return period


def load_monthly_mxn_btc_rates(file_path):
    """Load valid first-day exchange-rate snapshots keyed by billing period."""
    stored = load_json(file_path, {})
    raw_periods = stored.get("periods") if isinstance(stored, dict) else None
    if not isinstance(raw_periods, dict):
        return {}

    snapshots = {}
    for raw_period, snapshot in raw_periods.items():
        if not isinstance(snapshot, dict):
            continue
        try:
            period = normalize_rate_period(raw_period)
            rate = _normalize_rate(snapshot.get("mxn_per_btc"))
        except (ExchangeRateError, ValueError):
            continue
        source = str(snapshot.get("source", "")).strip()
        if not source or _parse_timestamp(snapshot.get("captured_at")) is None:
            continue
        snapshots[period] = {**snapshot, "mxn_per_btc": str(rate)}
    return snapshots


def get_monthly_mxn_btc_rate(file_path, period):
    """Return a saved monthly snapshot or raise when that period is missing."""
    normalized_period = normalize_rate_period(period)
    snapshot = load_monthly_mxn_btc_rates(file_path).get(normalized_period)
    if snapshot is None:
        raise ExchangeRateError(
            f"No first-day exchange-rate snapshot exists for {normalized_period}."
        )
    return snapshot


def set_monthly_mxn_btc_rate(
    file_path,
    period,
    rate,
    source,
    actor_id,
    now=None,
    capture_method="manual",
):
    """Persist a monthly rate once, refusing to overwrite an existing snapshot."""
    normalized_period = normalize_rate_period(period)
    normalized_rate = _normalize_rate(rate)
    normalized_source = str(source).strip()
    if not normalized_source:
        raise ValueError("Exchange-rate source is required.")
    if len(normalized_source) > 200:
        raise ValueError("Exchange-rate source must be 200 characters or fewer.")

    with _MONTHLY_RATE_LOCK:
        stored = load_json(file_path, {})
        if not isinstance(stored, dict):
            stored = {}
        periods = stored.get("periods")
        if not isinstance(periods, dict):
            periods = {}
        if normalized_period in periods:
            raise MonthlyRateSnapshotExists(
                f"A first-day rate already exists for {normalized_period}."
            )

        periods[normalized_period] = {
            "mxn_per_btc": str(normalized_rate),
            "source": normalized_source,
            "captured_at": _timestamp_text(now),
            "capture_method": capture_method,
            "actor_id": str(actor_id),
        }
        stored["version"] = 1
        stored["periods"] = periods
        save_json(file_path, stored, raise_on_error=True)
        return periods[normalized_period]


def _rate_source_label(url):
    """Return a source label without query parameters that may contain secrets."""
    parsed = urlsplit(str(url).strip())
    return f"{parsed.netloc}{parsed.path}" or "configured live exchange-rate source"


def capture_monthly_mxn_btc_rate(config, now=None):
    """Capture the live quote once on the community-local first day of a month."""
    current_time = _timestamp(now)
    local_time = current_time.astimezone(get_community_timezone())
    if local_time.day != 1:
        return None

    period = local_time.strftime("%Y-%m")
    cache_file = config.get(
        "PAYMENT_MONTHLY_EXCHANGE_RATES_FILE",
        "data/payment_monthly_exchange_rates.json",
    )
    if period in load_monthly_mxn_btc_rates(cache_file):
        return None

    rate_url = config.get("PAYMENT_EXCHANGE_RATE_URL", "")
    timeout_seconds = int(config.get("PAYMENT_EXCHANGE_RATE_TIMEOUT_SECONDS", 10))
    if timeout_seconds <= 0:
        raise ExchangeRateError("Exchange-rate timeout setting is invalid.")
    rate = fetch_mxn_per_btc_rate(rate_url, timeout_seconds)
    try:
        snapshot = set_monthly_mxn_btc_rate(
            cache_file,
            period,
            rate,
            _rate_source_label(rate_url),
            actor_id="automatic",
            now=current_time,
            capture_method="automatic",
        )
    except MonthlyRateSnapshotExists:
        return None
    return {"period": period, **snapshot}


def membership_price_mxn(member, plans):
    """Return a member's total MXN price using plan and quantity metadata."""
    if not isinstance(member, dict) or not isinstance(plans, dict):
        raise ValueError("Member pricing data is not configured.")
    plan_key = str(member.get("membership_plan", "")).strip().lower()
    plan = plans.get(plan_key)
    if not isinstance(plan, dict):
        raise ValueError("Member does not have a configured membership plan.")
    try:
        price_mxn = Decimal(str(plan["price_mxn"]))
        quantity = Decimal(str(member.get("membership_quantity", 1)))
    except (KeyError, InvalidOperation, TypeError, ValueError):
        raise ValueError("Member pricing data is invalid.") from None
    if not price_mxn.is_finite() or price_mxn <= 0 or not quantity.is_finite() or quantity <= 0:
        raise ValueError("Member pricing values must be positive and finite.")
    return price_mxn * quantity


def mxn_to_msat(amount_mxn, mxn_per_btc):
    """Convert an MXN amount to whole millisatoshis, rounding up safely."""
    try:
        amount = Decimal(str(amount_mxn))
        rate = _normalize_rate(mxn_per_btc)
    except (ExchangeRateError, InvalidOperation, TypeError, ValueError):
        raise ValueError("MXN amount and exchange rate must be valid.") from None
    if not amount.is_finite() or amount <= 0:
        raise ValueError("MXN amount must be positive and finite.")
    millisatoshis = (amount / rate * MSATOSHIS_PER_BTC).quantize(
        Decimal("1"),
        rounding=ROUND_UP,
    )
    return int(millisatoshis)
