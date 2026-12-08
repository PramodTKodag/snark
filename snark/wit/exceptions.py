from rest_framework.exceptions import Throttled
from rest_framework.views import exception_handler

from .authentication import InvalidApiKey


def api_exception_handler(exc, context):
    """DRF's handler, with auth and throttle errors in the API's error shape."""
    response = exception_handler(exc, context)
    if response is None:
        return None
    if isinstance(exc, InvalidApiKey):
        response.data = {"error": "Invalid API key", "code": "invalid_api_key"}
    elif isinstance(exc, Throttled):
        response.data = {"error": "Rate limit exceeded", "code": "rate_limited"}
    return response
