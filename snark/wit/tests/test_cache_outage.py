from unittest.mock import patch

import pytest
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework.test import APIClient
from wit.models import ApiKey

OUTAGES = [
    ConnectionInterrupted(connection=None),
    RedisConnectionError("redis down"),
    RedisTimeoutError("redis slow"),
]
OUTAGE_IDS = ["django-redis", "connection-error", "timeout"]


@pytest.mark.django_db
class TestCacheStoreOutage:
    @pytest.mark.parametrize("outage", OUTAGES, ids=OUTAGE_IDS)
    def test_anonymous_request_gets_a_clean_503(self, outage):
        with patch("rest_framework.throttling.SimpleRateThrottle.cache") as store:
            store.get.side_effect = outage

            response = APIClient().get("/v1/wit/say-no/")

        assert response.status_code == 503
        assert response.json() == {
            "error": "Service temporarily unavailable",
            "code": "cache_unavailable",
        }
        assert int(response["Retry-After"]) > 0

    def test_key_holder_request_gets_a_clean_503(self):
        _, raw = ApiKey.issue(name="ci")
        with patch("rest_framework.throttling.SimpleRateThrottle.cache") as store:
            store.get.side_effect = RedisConnectionError("redis down")

            response = APIClient().get(
                "/v1/wit/say-no/", HTTP_AUTHORIZATION=f"Bearer {raw}"
            )

        assert response.status_code == 503
        assert response.json()["code"] == "cache_unavailable"

    def test_the_outage_is_logged_without_the_error_detail(self, caplog):
        with patch("rest_framework.throttling.SimpleRateThrottle.cache") as store:
            store.get.side_effect = RedisConnectionError("redis://:secret@host down")

            APIClient().get("/v1/wit/say-no/")

        assert "cache_store_unavailable" in caplog.text
        assert "secret" not in caplog.text

    def test_other_errors_still_surface_as_server_errors(self):
        client = APIClient(raise_request_exception=False)
        with patch("rest_framework.throttling.SimpleRateThrottle.cache") as store:
            store.get.side_effect = ValueError("a real bug")

            response = client.get("/v1/wit/say-no/")

        assert response.status_code == 500
