"""USD spend accounting for API keys and the whole deployment.

Spend is kept as integer micro-dollars in the cache (Redis in production), one
counter per key per month and one global counter per day.

Before each provider call, ``reserve`` holds that call's worst-case cost on the
counters with one atomic increment and refuses the call if the cap would be
exceeded, so concurrent requests cannot all pass the same stale total. Once the
provider answers, ``Hold.settle`` replaces the hold with the real cost; a call
that fails releases it. ``check`` is the cheap early refusal for a cap that is
already spent. Cached responses cost nothing and hold nothing.

A hold is only lost if its worker is killed mid-call. That leaves at most one
worst-case estimate counted until the counter's period ends, never less.

If the counters cannot be read or written the request fails closed: no spend
accounting, no service.
"""

import logging
from contextvars import ContextVar
from dataclasses import dataclass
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


@dataclass(frozen=True)
class _ChargedKey:
    id: object
    budget_micros: int


# The API key the current request is charged to. Set when a request starts
# (see SpendGuardMixin), read when the service reserves and records spend.
_charged_key = ContextVar("spend_charged_key", default=None)


def bind(api_key):
    """Charge spend from now on to ``api_key`` (``None`` = nobody)."""
    _charged_key.set(
        None
        if api_key is None
        else _ChargedKey(api_key.pk, _micros(api_key.monthly_budget_usd))
    )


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
    """Atomically add ``micros`` (may be negative) and return the new total."""
    cache.add(cache_key, 0, ttl)
    return cache.incr(cache_key, micros)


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
        charged = _charged_key.get()
        if charged is not None:
            _add(_month_key(charged.id, now), micros, _MONTH_TTL)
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


class Hold:
    """Worst-case cost set aside for one provider call.

    ``settle`` swaps it for the real cost; ``release`` drops it. Only the first
    of the two has any effect, so a ``finally: hold.release()`` is always safe.
    """

    def __init__(self, held_micros, counters):
        self._held = held_micros
        self._counters = counters
        self._open = True

    def settle(self, cost_usd):
        self._close(_micros(cost_usd))

    def release(self):
        self._close(0)

    def _close(self, final_micros):
        if not self._open:
            return
        self._open = False
        delta = final_micros - self._held
        if delta == 0:
            return
        try:
            for cache_key, ttl in self._counters:
                _add(cache_key, delta, ttl)
        except Exception:
            logger.exception("spend_settle_failed")


def reserve(cost_usd, now=None):
    """Hold ``cost_usd`` against the daily and key counters, or raise.

    The hold is added to each counter first and refused if the new total passes
    a cap, so of any number of concurrent calls only those that fit are let
    through. A refused call leaves no trace. A total exactly at a cap passes.
    """
    held = max(_micros(cost_usd), 0)
    now = now or timezone.now()
    daily_cap = settings.DAILY_BUDGET_USD
    charged = _charged_key.get()

    # (counter key, ttl, cap in micros or None, error to raise past the cap)
    limits = [
        (
            _day_key(now),
            _DAY_TTL,
            _micros(daily_cap) if daily_cap else None,
            lambda: DailyBudgetExhausted(wait=_seconds_until(_next_midnight(now), now)),
        )
    ]
    if charged is not None:
        limits.append(
            (
                _month_key(charged.id, now),
                _MONTH_TTL,
                charged.budget_micros,
                lambda: BudgetExceeded(wait=_seconds_until(_next_month(now), now)),
            )
        )
    counters = [(cache_key, ttl) for cache_key, ttl, _, _ in limits]
    if held == 0:
        return Hold(0, counters)

    applied = []
    try:
        for cache_key, ttl, cap, refusal in limits:
            total = _add(cache_key, held, ttl)
            applied.append((cache_key, ttl))
            if cap is not None and total > cap:
                raise refusal()
    except (BudgetExceeded, DailyBudgetExhausted):
        _roll_back(applied, held)
        raise
    except Exception as exc:
        _roll_back(applied, held)
        logger.exception("spend_store_unavailable")
        raise BudgetUnavailable() from exc
    return Hold(held, counters)


def _roll_back(applied, held):
    for cache_key, ttl in applied:
        try:
            _add(cache_key, -held, ttl)
        except Exception:
            logger.exception("spend_rollback_failed")
