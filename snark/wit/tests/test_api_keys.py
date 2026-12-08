import hashlib
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from base.admin import snark_admin_site
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.cookie import CookieStorage
from django.core.cache import cache
from django.test import RequestFactory
from django.utils import timezone
from rest_framework.test import APIClient
from wit.admin import ApiKeyAdmin
from wit.models import ApiKey

GENERATED = {"response": "x", "persona": "p", "cached": False}


@pytest.fixture(autouse=True)
def _local_cache(settings):
    """Throttle counters live in the cache; keep them in-process and isolated."""
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def client():
    return APIClient()


def _bearer(raw):
    return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}


@pytest.mark.django_db
class TestApiKeyModel:
    def test_issue_returns_the_secret_once_and_stores_only_its_hash(self):
        key, raw = ApiKey.issue(name="ci")

        assert raw.startswith("snk_")
        assert len(raw) > 40
        assert key.prefix == raw[:8]
        assert key.key_hash == hashlib.sha256(raw.encode()).hexdigest()
        stored = list(ApiKey.objects.values_list("name", "prefix", "key_hash"))
        assert all(raw not in field for row in stored for field in row)

    def test_each_key_is_unique(self):
        _, first = ApiKey.issue(name="a")
        _, second = ApiKey.issue(name="b")
        assert first != second

    def test_active_key_is_usable(self):
        key, _ = ApiKey.issue(name="ci")
        assert key.is_usable()

    def test_revoked_key_is_not_usable(self):
        key, _ = ApiKey.issue(name="ci", is_active=False)
        assert not key.is_usable()

    def test_expired_key_is_not_usable(self):
        key, _ = ApiKey.issue(name="ci", expires_at=timezone.now() - timedelta(1))
        assert not key.is_usable()

    def test_future_expiry_is_usable(self):
        key, _ = ApiKey.issue(name="ci", expires_at=timezone.now() + timedelta(1))
        assert key.is_usable()


@pytest.mark.django_db
@patch("wit.views.WitService.generate", return_value=GENERATED)
class TestApiKeyAuthentication:
    def test_no_header_stays_anonymous(self, _gen, client):
        assert client.get("/v1/wit/say-no/").status_code == 200

    def test_valid_key_is_accepted(self, _gen, client):
        _, raw = ApiKey.issue(name="ci")
        assert client.get("/v1/wit/say-no/", **_bearer(raw)).status_code == 200

    def test_valid_key_records_last_used(self, _gen, client):
        key, raw = ApiKey.issue(name="ci")
        client.get("/v1/wit/say-no/", **_bearer(raw))
        key.refresh_from_db()
        assert key.last_used_at is not None

    @pytest.mark.parametrize(
        "token",
        ["snk_" + "x" * 43, "not-a-snark-key", "snk_", ""],
        ids=["unknown", "wrong-format", "prefix-only", "empty"],
    )
    def test_invalid_key_is_rejected_not_downgraded_to_anonymous(
        self, _gen, client, token
    ):
        response = client.get("/v1/wit/say-no/", **_bearer(token))

        assert response.status_code == 401
        assert response.json()["code"] == "invalid_api_key"
        assert response["WWW-Authenticate"].startswith("Bearer")
        _gen.assert_not_called()

    def test_revoked_key_is_rejected(self, _gen, client):
        _, raw = ApiKey.issue(name="ci", is_active=False)
        response = client.get("/v1/wit/say-no/", **_bearer(raw))
        assert response.status_code == 401
        assert response.json()["code"] == "invalid_api_key"

    def test_expired_key_is_rejected(self, _gen, client):
        _, raw = ApiKey.issue(name="ci", expires_at=timezone.now() - timedelta(1))
        assert client.get("/v1/wit/say-no/", **_bearer(raw)).status_code == 401

    def test_malformed_header_is_rejected(self, _gen, client):
        response = client.get("/v1/wit/say-no/", HTTP_AUTHORIZATION="Bearer a b")
        assert response.status_code == 401

    def test_other_auth_scheme_is_ignored(self, _gen, client):
        response = client.get("/v1/wit/say-no/", HTTP_AUTHORIZATION="Basic abc")
        assert response.status_code == 200

    def test_post_endpoints_accept_a_key(self, _gen, client):
        _, raw = ApiKey.issue(name="ci")
        response = client.post(
            "/v1/wit/reply/", {"text": "hello"}, format="json", **_bearer(raw)
        )
        assert response.status_code != 401

    def test_post_endpoints_reject_an_invalid_key(self, _gen, client):
        response = client.post(
            "/v1/wit/reply/", {"text": "hello"}, format="json", **_bearer("snk_bad")
        )
        assert response.status_code == 401


@pytest.mark.django_db
@patch("wit.views.WitService.generate", return_value=GENERATED)
class TestApiKeyRateLimit:
    def test_key_is_limited_to_its_own_rate_per_minute(self, _gen, client):
        _, raw = ApiKey.issue(name="ci", rate_per_minute=3)

        statuses = [
            client.get("/v1/wit/say-no/", **_bearer(raw)).status_code for _ in range(4)
        ]

        assert statuses == [200, 200, 200, 429]

    def test_limited_response_names_the_error_and_says_when_to_retry(
        self, _gen, client
    ):
        _, raw = ApiKey.issue(name="ci", rate_per_minute=1)
        client.get("/v1/wit/say-no/", **_bearer(raw))

        response = client.get("/v1/wit/say-no/", **_bearer(raw))

        assert response.status_code == 429
        assert response.json()["code"] == "rate_limited"
        assert int(response["Retry-After"]) > 0

    def test_keys_are_limited_independently(self, _gen, client):
        _, first = ApiKey.issue(name="a", rate_per_minute=1)
        _, second = ApiKey.issue(name="b", rate_per_minute=1)
        client.get("/v1/wit/say-no/", **_bearer(first))

        assert client.get("/v1/wit/say-no/", **_bearer(first)).status_code == 429
        assert client.get("/v1/wit/say-no/", **_bearer(second)).status_code == 200

    def test_key_is_not_held_to_the_anonymous_hourly_limit(self, _gen, client):
        _, raw = ApiKey.issue(name="ci", rate_per_minute=1000)

        statuses = [
            client.get("/v1/wit/say-no/", **_bearer(raw)).status_code for _ in range(51)
        ]

        assert set(statuses) == {200}

    def test_anonymous_limit_response_uses_the_standard_error_shape(self, _gen, client):
        for _ in range(50):
            client.get("/v1/wit/say-no/")

        response = client.get("/v1/wit/say-no/")

        assert response.status_code == 429
        assert response.json()["code"] == "rate_limited"


def _admin_request():
    request = RequestFactory().post("/")
    request.user = get_user_model().objects.create_superuser(
        username=f"admin-{uuid.uuid4().hex[:8]}", password="x" * 16
    )
    setattr(request, "_messages", CookieStorage(request))
    return request


@pytest.mark.django_db
@pytest.mark.usefixtures("admin_urls")
class TestApiKeyAdmin:
    @pytest.fixture(autouse=True)
    def _plain_static_storage(self, settings):
        """Rendering admin pages needs no collectstatic manifest in tests."""
        settings.STORAGES = {
            **settings.STORAGES,
            "staticfiles": {
                "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
            },
        }

    def _admin(self):
        return ApiKeyAdmin(ApiKey, snark_admin_site)

    def _create(self, name="ci"):
        request = _admin_request()
        admin = self._admin()
        key = ApiKey(name=name)
        admin.save_model(request, key, form=None, change=False)
        return admin, request, key

    def test_creating_a_key_stores_only_its_hash(self):
        _, _, key = self._create()

        stored = ApiKey.objects.get(pk=key.pk)
        assert stored.prefix.startswith("snk_")
        assert len(stored.key_hash) == 64

    def test_creating_a_key_shows_the_secret_on_a_dedicated_page(self):
        admin, request, key = self._create()

        response = admin.response_add(request, key)
        response.render()

        secret = response.context_data["secret"]
        assert secret.startswith("snk_")
        assert secret in response.content.decode()
        assert key.key_hash == hashlib.sha256(secret.encode()).hexdigest()
        page = response.content.decode()
        assert "shown only once" in page
        # The secret and the curl example can each be copied; the way back is a button.
        assert page.count('data-copy-target="') == 2
        assert 'class="button" href=' in page

    def test_creating_a_key_does_not_leave_the_secret_in_messages(self):
        admin, request, key = self._create()

        response = admin.response_add(request, key)

        secret = response.context_data["secret"]
        assert all(secret not in str(m) for m in request._messages)

    def test_the_created_page_is_not_cacheable(self):
        admin, request, key = self._create()
        response = admin.response_add(request, key)
        assert "no-store" in response["Cache-Control"]

    def test_editing_a_key_does_not_change_its_secret(self):
        key, _ = ApiKey.issue(name="ci")
        original = key.key_hash
        request = _admin_request()
        key.name = "renamed"

        self._admin().save_model(request, key, form=None, change=True)

        key.refresh_from_db()
        assert key.key_hash == original
        assert list(request._messages) == []

    def test_revoke_action_deactivates_the_selected_keys(self):
        key, _ = ApiKey.issue(name="ci")

        self._admin().revoke(_admin_request(), ApiKey.objects.filter(pk=key.pk))

        key.refresh_from_db()
        assert key.is_active is False

    def test_secret_is_not_editable_or_listed(self):
        admin = self._admin()
        assert "key_hash" not in admin.list_display
        assert "key_hash" not in admin.get_fields(_admin_request())
