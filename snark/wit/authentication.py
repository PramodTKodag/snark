import logging
from datetime import timedelta

from django.utils import timezone
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed

from .models import API_KEY_PREFIX, ApiKey

logger = logging.getLogger(__name__)

# Recording last use on every request would turn each call into a DB write.
LAST_USED_RESOLUTION = timedelta(minutes=1)


class InvalidApiKey(AuthenticationFailed):
    default_detail = "Invalid API key."
    default_code = "invalid_api_key"


class ApiKeyAuthentication(BaseAuthentication):
    """Authenticate ``Authorization: Bearer snk_...`` against stored keys.

    No header means an anonymous caller. A presented key that is unknown,
    revoked or expired is rejected — it never falls back to anonymous access.
    """

    keyword = "Bearer"

    def authenticate_header(self, request):
        return self.keyword

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != self.keyword.lower().encode():
            return None
        if len(parts) != 2:
            raise self._reject()
        try:
            secret = parts[1].decode()
        except UnicodeError:
            raise self._reject()

        api_key = self._lookup(secret)
        if api_key is None:
            raise self._reject()
        self._record_use(api_key)
        return api_key, api_key

    def _lookup(self, secret):
        if not secret.startswith(API_KEY_PREFIX):
            return None
        api_key = ApiKey.objects.filter(key_hash=ApiKey.hash_secret(secret)).first()
        if api_key is None or not api_key.is_usable():
            return None
        return api_key

    @staticmethod
    def _reject():
        logger.warning("api_key_rejected", extra={"event": "api_key_rejected"})
        return InvalidApiKey()

    @staticmethod
    def _record_use(api_key):
        now = timezone.now()
        last = api_key.last_used_at
        if last is None or now - last > LAST_USED_RESOLUTION:
            api_key.last_used_at = now
            ApiKey.objects.filter(pk=api_key.pk).update(last_used_at=now)
