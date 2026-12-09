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
from wit.providers.base import (
    AIResponse,
    ContentFilterError,
    ProviderError,
    StreamUsage,
)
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
        service_cache.get.return_value = None
        provider = _stream_provider(
            registry, ["No", " thanks"], StreamUsage(1_000_000, 1_000_000)
        )
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)

        list(WitService.generate_stream("say-no"))

        assert provider.generate_stream.called
        assert spend.key_spend_usd(key) == Decimal("4")
        assert spend.daily_spend_usd() == Decimal("4")


def _stream_provider(registry, chunks, usage=None, error=None):
    provider = MagicMock()
    provider.name = "claude"
    provider.model = "test-model"

    def stream(**kwargs):
        yield from chunks
        if error is not None:
            raise error
        if usage is not None:
            yield usage

    provider.generate_stream.side_effect = stream
    registry.get.return_value = provider
    registry.get_fallbacks.return_value = []
    return provider


def _response(input_tokens, output_tokens):
    return AIResponse(
        text="No thanks",
        tokens_used=input_tokens + output_tokens,
        model="test-model",
        provider="claude",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


@pytest.mark.django_db
class TestReserve:
    def test_a_hold_is_counted_until_it_is_settled(self):
        key = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("5"))[0]
        spend.bind(key)

        hold = spend.reserve(2, now=JAN)
        assert spend.key_spend_usd(key, now=JAN) == Decimal("2")
        assert spend.daily_spend_usd(now=JAN) == Decimal("2")

        hold.settle(0.5)
        assert spend.key_spend_usd(key, now=JAN) == Decimal("0.5")
        assert spend.daily_spend_usd(now=JAN) == Decimal("0.5")

    def test_settling_above_the_hold_charges_the_difference(self):
        spend.bind(None)
        hold = spend.reserve(1, now=JAN)
        hold.settle(1.5)
        assert spend.daily_spend_usd(now=JAN) == Decimal("1.5")

    def test_release_returns_the_whole_hold(self):
        key = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("5"))[0]
        spend.bind(key)
        spend.reserve(2, now=JAN).release()
        assert spend.key_spend_usd(key, now=JAN) == 0
        assert spend.daily_spend_usd(now=JAN) == 0

    def test_a_hold_closes_once(self):
        spend.bind(None)
        hold = spend.reserve(1, now=JAN)
        hold.settle(1)
        hold.release()
        hold.settle(9)
        assert spend.daily_spend_usd(now=JAN) == Decimal("1")

    def test_a_hold_reaching_exactly_the_key_budget_passes(self):
        key = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("5"))[0]
        spend.bind(key)
        spend.reserve(5, now=JAN)

    def test_a_hold_past_the_key_budget_is_refused_and_leaves_no_trace(self, settings):
        settings.DAILY_BUDGET_USD = Decimal("100")
        key = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("5"))[0]
        spend.bind(key)
        spend.reserve(4, now=JAN)

        with pytest.raises(BudgetExceeded):
            spend.reserve(1.01, now=JAN)

        assert spend.key_spend_usd(key, now=JAN) == Decimal("4")
        assert spend.daily_spend_usd(now=JAN) == Decimal("4")

    def test_a_hold_past_the_daily_cap_is_refused_and_leaves_no_trace(self, settings):
        settings.DAILY_BUDGET_USD = Decimal("10")
        key = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("50"))[0]
        spend.bind(key)
        spend.reserve(9, now=JAN)

        with pytest.raises(DailyBudgetExhausted):
            spend.reserve(1.01, now=JAN)

        assert spend.key_spend_usd(key, now=JAN) == Decimal("9")
        assert spend.daily_spend_usd(now=JAN) == Decimal("9")

    def test_a_free_call_holds_nothing_and_is_never_refused(self, settings):
        settings.DAILY_BUDGET_USD = Decimal("1")
        key = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("1"))[0]
        spend.bind(key)
        spend.record(5, now=JAN)

        spend.reserve(0, now=JAN).settle(0)

        assert spend.daily_spend_usd(now=JAN) == Decimal("5")

    def test_only_calls_that_fit_get_through_when_many_arrive_together(self):
        key = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("1"))[0]
        spend.bind(key)
        outcomes = []
        for _ in range(20):
            try:
                spend.reserve(0.1, now=JAN)
                outcomes.append("held")
            except BudgetExceeded:
                outcomes.append("refused")

        assert outcomes.count("held") == 10
        assert spend.key_spend_usd(key, now=JAN) == Decimal("1")

    def test_requests_in_separate_threads_cannot_overshoot_the_budget(self):
        from concurrent.futures import ThreadPoolExecutor

        key = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("1"))[0]

        def attempt(_):
            spend.bind(key)
            try:
                spend.reserve(0.1, now=JAN)
                return True
            except BudgetExceeded:
                return False

        with ThreadPoolExecutor(max_workers=16) as pool:
            held = sum(pool.map(attempt, range(60)))

        assert held == 10
        assert spend.key_spend_usd(key, now=JAN) == Decimal("1")

    def test_an_unreachable_store_refuses_the_call(self):
        spend.bind(None)
        with patch("wit.spend.cache.incr", side_effect=ConnectionError("down")):
            with pytest.raises(BudgetUnavailable):
                spend.reserve(1, now=JAN)


@pytest.mark.django_db
@patch("wit.services.ProviderRegistry")
@patch("wit.services.cache")
class TestServiceHoldsBeforeCalling:
    def test_a_call_over_budget_never_reaches_the_provider(
        self, service_cache, registry, persona_no, claude_priced_providers
    ):
        service_cache.get.return_value = None
        provider = MagicMock()
        provider.name = "claude"
        provider.model = "test-model"
        registry.get.return_value = provider
        key, _ = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("0.000001"))
        spend.bind(key)

        with pytest.raises(BudgetExceeded):
            WitService.generate("say-no")

        provider.generate.assert_not_called()
        assert spend.key_spend_usd(key) == 0

    def test_a_failed_call_releases_its_hold(
        self, service_cache, registry, persona_no, claude_priced_providers
    ):
        service_cache.get.return_value = None
        provider = MagicMock()
        provider.name = "claude"
        provider.model = "test-model"
        provider.generate.side_effect = ProviderError("boom")
        registry.get.return_value = provider
        registry.get_fallbacks.return_value = []
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)

        with pytest.raises(ProviderError):
            WitService.generate("say-no")

        assert spend.key_spend_usd(key) == 0
        assert spend.daily_spend_usd() == 0

    def test_a_content_filtered_call_releases_its_hold_and_the_retry_is_charged(
        self, service_cache, registry, persona_no, claude_priced_providers
    ):
        service_cache.get.return_value = None
        provider = MagicMock()
        provider.name = "claude"
        provider.model = "test-model"
        provider.generate.side_effect = [
            ContentFilterError("blocked"),
            _response(1_000_000, 1_000_000),
        ]
        registry.get.return_value = provider
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)

        WitService.generate("say-no")

        assert spend.key_spend_usd(key) == Decimal("4")

    def test_a_dropped_stream_is_charged_for_what_it_sent(
        self, service_cache, registry, persona_no, claude_priced_providers
    ):
        service_cache.get.return_value = None
        _stream_provider(registry, ["No", " thanks", " at all"])
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)

        stream = WitService.generate_stream("say-no")
        next(stream)
        stream.close()

        charged = spend.key_spend_usd(key)
        assert 0 < charged < Decimal("0.01")

    def test_a_stream_that_fails_before_any_text_releases_its_hold(
        self, service_cache, registry, persona_no, claude_priced_providers
    ):
        service_cache.get.return_value = None
        _stream_provider(registry, [], error=ProviderError("boom"))
        key, _ = ApiKey.issue(name="ci")
        spend.bind(key)

        with pytest.raises(ProviderError):
            list(WitService.generate_stream("say-no"))

        assert spend.key_spend_usd(key) == 0

    def test_a_stream_over_budget_never_reaches_the_provider(
        self, service_cache, registry, persona_no, claude_priced_providers
    ):
        service_cache.get.return_value = None
        provider = _stream_provider(registry, ["No"], StreamUsage(1, 1))
        key, _ = ApiKey.issue(name="ci", monthly_budget_usd=Decimal("0.000001"))
        spend.bind(key)

        with pytest.raises(BudgetExceeded):
            list(WitService.generate_stream("say-no"))

        provider.generate_stream.assert_not_called()


@pytest.mark.django_db
class TestRefusedHoldsReachTheCaller:
    def test_a_stream_refused_for_budget_reports_it_in_the_event_stream(
        self, persona_no
    ):
        with patch(
            "wit.views.WitService.generate_stream",
            side_effect=BudgetExceeded(wait=60),
        ):
            response = APIClient().get("/v1/wit/say-no/?stream=true")
            body = b"".join(response.streaming_content).decode()

        assert '"code": "budget_exceeded"' in body
        assert "internal_error" not in body
        assert "data: [DONE]" in body

    def test_a_batch_item_refused_for_budget_is_a_per_item_error(self):
        outcomes = [BudgetExceeded(wait=60), GENERATED]

        def generate(**kwargs):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch("wit.views.WitService.generate", side_effect=generate):
            response = APIClient().post(
                "/v1/wit/batch/",
                {"requests": [{"persona": "say-no"}, {"persona": "say-no"}]},
                format="json",
            )

        assert response.status_code == 200
        first, second = response.json()["results"]
        assert first["code"] == "budget_exceeded"
        assert first["persona"] == "say-no"
        assert second["response"] == "x"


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
