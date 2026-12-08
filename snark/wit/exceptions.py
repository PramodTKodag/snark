from rest_framework import status
from rest_framework.exceptions import APIException, Throttled
from rest_framework.views import exception_handler

from .authentication import InvalidApiKey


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


def api_exception_handler(exc, context):
    """DRF's handler, with auth, throttle and budget errors in the API's error shape."""
    response = exception_handler(exc, context)
    if response is None:
        return None
    for error_class, message, code in _ERROR_BODIES:
        if isinstance(exc, error_class):
            response.data = {"error": message, "code": code}
            break
    return response
