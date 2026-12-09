import logging

from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError
from rest_framework import status
from rest_framework.exceptions import APIException, Throttled
from rest_framework.response import Response
from rest_framework.views import exception_handler

from .authentication import InvalidApiKey

logger = logging.getLogger(__name__)

# Seconds a client is told to wait before retrying while the cache store is down.
CACHE_UNAVAILABLE_RETRY_AFTER = 30

# What django-redis and redis-py raise when the store is down or times out.
_CACHE_STORE_ERRORS = (ConnectionInterrupted, RedisError)


class BudgetExceeded(Throttled):
    """The calling API key has used its monthly USD budget."""


class DailyBudgetExhausted(APIException):
    """The deployment's daily USD cap is spent; nobody is served until it resets."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Daily budget exhausted."
    default_code = "daily_budget_exhausted"

    def __init__(self, wait=None):
        super().__init__()
        self.wait = wait


class BudgetUnavailable(APIException):
    """Spend could not be checked, so the request is refused rather than risk overspend."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Budget check unavailable."
    default_code = "budget_unavailable"


# First match wins, so subclasses are listed before their parents.
_ERROR_BODIES = (
    (InvalidApiKey, "Invalid API key", "invalid_api_key"),
    (BudgetExceeded, "Monthly budget exceeded", "budget_exceeded"),
    (Throttled, "Rate limit exceeded", "rate_limited"),
    (DailyBudgetExhausted, "Daily budget exhausted", "daily_budget_exhausted"),
    (BudgetUnavailable, "Budget check unavailable", "budget_unavailable"),
)


# Raised when a call is refused for spend, so streaming and batch code that
# cannot let them reach DRF's handler can report them in the same shape.
SPEND_ERRORS = (BudgetExceeded, DailyBudgetExhausted, BudgetUnavailable)


def error_body(exc):
    """The API's ``{"error", "code"}`` body for ``exc``, or ``None`` if it has none."""
    for error_class, message, code in _ERROR_BODIES:
        if isinstance(exc, error_class):
            return {"error": message, "code": code}
    return None


def api_exception_handler(exc, context):
    """DRF's handler, with auth, throttle and budget errors in the API's error shape."""
    response = exception_handler(exc, context)
    if response is None:
        if isinstance(exc, _CACHE_STORE_ERRORS):
            return _cache_unavailable_response(exc)
        return None
    body = error_body(exc)
    if body is not None:
        response.data = body
    return response


def _cache_unavailable_response(exc):
    """A clear 503 when the cache store is down, instead of an opaque 500.

    The store holds the rate-limit and spend counters, so requests are refused
    rather than served without limits.
    """
    logger.error("cache_store_unavailable: %s", exc.__class__.__name__)
    return Response(
        {"error": "Service temporarily unavailable", "code": "cache_unavailable"},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
        headers={"Retry-After": str(CACHE_UNAVAILABLE_RETRY_AFTER)},
    )
