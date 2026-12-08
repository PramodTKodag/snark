from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from base.admin import snark_admin_site
from django.core.cache import cache
from rest_framework.test import APIClient
from wit import spend
from wit.admin import ApiKeyAdmin
from wit.exceptions import BudgetExceeded, BudgetUnavailable, DailyBudgetExhausted
from wit.models import ApiKey
from wit.providers.base import AIResponse, StreamUsage
from wit.services import WitService

GENERATED = {"response": "x", "persona": "p", "cached": False}
JAN = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
FEB = datetime(2026, 2, 2, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _local_cache(settings):
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    settings.DAILY_BUDGET_USD = Decimal("0")
    cache.clear()
    yield
    cache.clear()
    spend.bind(None)


def _bearer(raw):
    return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}


@pytest.mark.django_db
class TestRecording:
    def test_cost_is_added_to_the_daily_total(self):
        spend.record(0.25, now=JAN)
        spend.record(0.5, now=JAN)
        assert spend.daily_spend_usd(now=JAN) == Decimal("0.75")

    def test_fractions_of_a_cent_are_kept(self):
        spend.record(0.000044, now=JAN)
        assert spend.daily_spend_usd(now=JAN) == Decimal("0.000044")

    def test_zero_cost_changes_nothing(self):
        spend.record(0, now=JAN)
        assert spend.daily_spend_usd(now=JAN) == 0

    def test_cost_is_charged_to_the_bound_key(self):
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)

        spend.record(1.5, now=JAN)

        assert spend.key_spend_usd(key, now=JAN) == Decimal("1.5")

    def test_cost_is_not_charged_to_a_key_when_none_is_bound(self):
        key, _ = ApiKey.issue(name="ci")
        spend.bind(None)

        spend.record(1.5, now=JAN)

        assert spend.key_spend_usd(key, now=JAN) == 0
        assert spend.daily_spend_usd(now=JAN) == Decimal("1.5")

    def test_key_spend_starts_over_each_month(self):
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)
        spend.record(4, now=JAN)

        assert spend.key_spend_usd(key, now=FEB) == 0

    def test_a_cache_failure_while_recording_does_not_raise(self):
        with patch("wit.spend.cache") as broken:
            broken.add.side_effect = ConnectionError("redis down")
            spend.record(1, now=JAN)


@pytest.mark.django_db
class TestChecking:
    def test_key_under_budget_passes(self):
        key, _ = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("5"))
        spend.bind(key)
        spend.record(4.99, now=JAN)
        spend.check(key, now=JAN)

    def test_key_exactly_at_budget_passes(self):
        key, _ = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("5"))
        spend.bind(key)
        spend.record(5, now=JAN)
        spend.check(key, now=JAN)

    def test_key_over_budget_is_blocked_until_next_month(self):
        key, _ = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("5"))
        spend.bind(key)
        spend.record(5.01, now=JAN)

        with pytest.raises(BudgetExceeded) as blocked:
            spend.check(key, now=JAN)
        assert blocked.value.wait > 0
        spend.check(key, now=FEB)

    def test_one_keys_spend_does_not_block_another(self):
        spender, _ = ApiKey.issue(name="a", monthly_budget_usd=Decimal("1"))
        other, _ = ApiKey.issue(name="b", monthly_budget_usd=Decimal("1"))
        spend.bind(spender)
        spend.record(2, now=JAN)
        spend.check(other, now=JAN)

    def test_daily_cap_blocks_everyone_including_anonymous(self, settings):
        settings.DAILY_BUDGET_USD = Decimal("10")
        spend.bind(None)
        spend.record(10.01, now=JAN)

        with pytest.raises(DailyBudgetExhausted) as blocked:
            spend.check(None, now=JAN)
        assert blocked.value.wait > 0

    def test_daily_cap_resets_the_next_day(self, settings):
        settings.DAILY_BUDGET_USD = Decimal("10")
        spend.record(10.01, now=JAN)
        spend.check(None, now=datetime(2026, 1, 16, 0, 1, tzinfo=timezone.utc))

    def test_daily_cap_of_zero_means_no_cap(self):
        spend.record(1000, now=JAN)
        spend.check(None, now=JAN)

    def test_unavailable_store_fails_closed_for_a_key(self):
        key, _ = ApiKey.issue(name="ci")
        with patch("wit.spend.cache") as broken:
            broken.get.side_effect = ConnectionError("redis down")
            with pytest.raises(BudgetUnavailable):
                spend.check(key, now=JAN)

    def test_unavailable_store_fails_closed_when_a_daily_cap_is_set(self, settings):
        settings.DAILY_BUDGET_USD = Decimal("10")
        with patch("wit.spend.cache") as broken:
            broken.get.side_effect = ConnectionError("redis down")
            with pytest.raises(BudgetUnavailable):
                spend.check(None, now=JAN)

    def test_anonymous_without_a_daily_cap_never_touches_the_store(self):
        with patch("wit.spend.cache") as store:
            spend.check(None, now=JAN)
        assert store.method_calls == []


@pytest.mark.django_db
@patch("wit.views.WitService.generate", return_value=GENERATED)
class TestBudgetResponses:
    def test_key_over_budget_gets_429_with_retry_after(self, gen):
        key, raw = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("1"))
        spend.bind(key)
        spend.record(1.5)

        response = APIClient().get("/v1/wit/say-no/", **_bearer(raw))

        assert response.status_code == 429
        assert response.json()["code"] == "budget_exceeded"
        assert int(response["Retry-After"]) > 0
        gen.assert_not_called()

    def test_key_within_budget_is_served(self, gen):
        _, raw = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("1"))
        response = APIClient().get("/v1/wit/say-no/", **_bearer(raw))
        assert response.status_code == 200

    def test_daily_cap_gets_503_for_anonymous_callers_too(self, gen, settings):
        settings.DAILY_BUDGET_USD = Decimal("1")
        spend.record(1.5)

        response = APIClient().get("/v1/wit/say-no/")

        assert response.status_code == 503
        assert response.json()["code"] == "daily_budget_exhausted"
        assert int(response["Retry-After"]) > 0
        gen.assert_not_called()

    def test_unavailable_store_gets_503(self, gen):
        _, raw = ApiKey.issue(name="ci")
        with patch("wit.spend.cache") as broken:
            broken.get.side_effect = ConnectionError("redis down")
            response = APIClient().get("/v1/wit/say-no/", **_bearer(raw))

        assert response.status_code == 503
        assert response.json()["code"] == "budget_unavailable"
        gen.assert_not_called()

    def test_post_endpoints_enforce_the_budget(self, gen):
        key, raw = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("1"))
        spend.bind(key)
        spend.record(1.5)

        response = APIClient().post(
            "/v1/wit/reply/", {"text": "hi"}, format="json", **_bearer(raw)
        )

        assert response.status_code == 429
        assert response.json()["code"] == "budget_exceeded"


@pytest.mark.django_db
@patch("wit.services.ProviderRegistry")
@patch("wit.services.cache")
class TestServiceRecordsCost:
    def _provider(self, registry):
        provider = MagicMock()
        provider.name = "claude"
        provider.model = "test-model"
        provider.generate.return_value = AIResponse(
            text="No thanks",
            tokens_used=2_000_000,
            model="test-model",
            provider="claude",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
        )
        registry.get.return_value = provider
        return provider

    def test_generation_adds_its_cost_to_daily_and_key_totals(
        self, service_cache, registry, persona_no, claude_priced_providers
    ):
        service_cache.get.return_value = None
        self._provider(registry)
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)

        WitService.generate("say-no")

        # 1M input * $1/1M + 1M output * $3/1M
        assert spend.daily_spend_usd() == Decimal("4")
        assert spend.key_spend_usd(key) == Decimal("4")

    def test_a_cached_response_costs_nothing(
        self, service_cache, registry, persona_no, claude_priced_providers
    ):
        service_cache.get.side_effect = lambda key, *args: (
            None if key.startswith("persona:") else "cached text"
        )
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)

        result = WitService.generate("say-no")

        assert result["cached"] is True
        assert spend.daily_spend_usd() == 0
        assert spend.key_spend_usd(key) == 0

    def test_a_streamed_response_adds_its_cost(
        self, service_cache, registry, persona_no, claude_priced_providers
    ):
        provider = MagicMock()
        provider.name = "claude"
        provider.model = "test-model"
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)

        WitService._log_stream(
            persona_no,
            "hi",
            "text",
            provider,
            10,
            StreamUsage(input_tokens=1_000_000, output_tokens=1_000_000),
        )

        assert spend.key_spend_usd(key) == Decimal("4")


@pytest.mark.django_db
class TestApiKeyBudgetSetting:
    def test_new_keys_default_to_the_configured_monthly_budget(self, settings):
        settings.API_KEY_DEFAULT_MONTHLY_BUDGET_USD = Decimal("12.50")
        key, _ = ApiKey.issue(name="ci")
        assert key.monthly_budget_usd == Decimal("12.50")

    def test_budget_can_be_set_per_key(self):
        key, _ = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("40"))
        key.refresh_from_db()
        assert key.monthly_budget_usd == Decimal("40.00")


@pytest.mark.django_db
class TestAdminShowsSpend:
    def test_list_shows_budget_and_spend_this_month(self):
        key, _ = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("5"))
        spend.bind(key)
        spend.record(1.25)
        admin = ApiKeyAdmin(ApiKey, snark_admin_site)

        assert "spent_this_month" in admin.list_display
        assert "monthly_budget_usd" in admin.list_display
        assert admin.spent_this_month(key) == "$1.25"
