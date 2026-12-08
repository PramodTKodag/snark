import logging

from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle

from .models import ApiKey

logger = logging.getLogger(__name__)


class WitAnonThrottle(AnonRateThrottle):
    """Per-IP limit for callers without a key."""

    rate = "50/hour"


class ApiKeyRateThrottle(SimpleRateThrottle):
    """Per-key limit read from the authenticated key's ``rate_per_minute``."""

    scope = "api_key"

    def __init__(self):
        # The rate depends on the key, so it is set per request in allow_request.
        self.rate = None

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": request.auth.pk}

    def allow_request(self, request, view):
        api_key = request.auth
        if not isinstance(api_key, ApiKey):
            return True
        self.rate = f"{api_key.rate_per_minute}/min"
        self.num_requests, self.duration = self.parse_rate(self.rate)
        allowed = super().allow_request(request, view)
        if not allowed:
            logger.warning(
                "api_key_rate_limited",
                extra={
                    "event": "api_key_rate_limited",
                    "api_key_prefix": api_key.prefix,
                },
            )
        return allowed
