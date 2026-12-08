"""USD spend accounting for API keys and the whole deployment.

Spend is kept as integer micro-dollars in the cache (Redis in production), one
counter per key per month and one global counter per day. A request is checked
*before* it runs; its real cost is added *after* the provider answers, so a
caller can overshoot a cap by at most one request (a batch counts as one
request per item). Cached responses cost nothing and add nothing.

If the counters cannot be read the check fails closed: no spend, no service.
"""

import logging
from contextvars import ContextVar
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .exceptions import BudgetExceeded, BudgetUnavailable, DailyBudgetExhausted

logger = logging.getLogger(__name__)

MICROS_PER_USD = 1_000_000
_DAY_TTL = 2 * 24 * 3600
_MONTH_TTL = 40 * 24 * 3600

# The API key the current request is charged to. Set when a request starts
# (see SpendGuardMixin), read when the service records a generation's cost.
_charged_key_id = ContextVar("spend_charged_key_id", default=None)


def bind(api_key):
    """Charge spend recorded from now on to ``api_key`` (``None`` = nobody)."""
    _charged_key_id.set(api_key.pk if api_key is not None else None)


def _micros(usd):
    return int(round(Decimal(str(usd)) * MICROS_PER_USD))


def _usd(micros):
    return Decimal(micros) / MICROS_PER_USD


def _day_key(now):
    return f"spend:day:{now:%Y-%m-%d}"


def _month_key(key_id, now):
    return f"spend:key:{key_id}:{now:%Y-%m}"


def _read(cache_key):
    try:
        return cache.get(cache_key, 0)
    except Exception as exc:
        logger.exception("spend_store_unavailable")
        raise BudgetUnavailable() from exc


def _add(cache_key, micros, ttl):
    cache.add(cache_key, 0, ttl)
    cache.incr(cache_key, micros)


def daily_spend_usd(now=None):
    return _usd(_read(_day_key(now or timezone.now())))


def key_spend_usd(api_key, now=None):
    return _usd(_read(_month_key(api_key.pk, now or timezone.now())))


def record(cost_usd, now=None):
    """Add a finished generation's cost. Never raises: the answer already exists."""
    micros = _micros(cost_usd)
    if micros <= 0:
        return
    now = now or timezone.now()
    try:
        _add(_day_key(now), micros, _DAY_TTL)
        key_id = _charged_key_id.get()
        if key_id is not None:
            _add(_month_key(key_id, now), micros, _MONTH_TTL)
    except Exception:
        logger.exception("spend_record_failed")


def _seconds_until(moment, now):
    return max(1, int((moment - now).total_seconds()))


def _next_midnight(now):
    tomorrow = now.date() + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=dt_timezone.utc)


def _next_month(now):
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return datetime(year, month, 1, tzinfo=dt_timezone.utc)


def check(api_key, now=None):
    """Raise if the deployment's daily cap or ``api_key``'s monthly cap is spent.

    ``api_key`` is ``None`` for anonymous callers, who are only subject to the
    daily cap. A cap of 0 for ``DAILY_BUDGET_USD`` means no daily cap.
    """
    daily_cap = settings.DAILY_BUDGET_USD
    if not daily_cap and api_key is None:
        return
    now = now or timezone.now()

    if daily_cap and _read(_day_key(now)) > _micros(daily_cap):
        raise DailyBudgetExhausted(wait=_seconds_until(_next_midnight(now), now))

    if api_key is not None:
        spent = _read(_month_key(api_key.pk, now))
        if spent > _micros(api_key.monthly_budget_usd):
            raise BudgetExceeded(wait=_seconds_until(_next_month(now), now))
