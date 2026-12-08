import logging
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIClient
from wit.models import ResponseLog
from wit.providers.base import AIProvider, AIResponse, StreamUsage
from wit.providers.claude_provider import ClaudeProvider
from wit.providers.config import ProviderSpec, ProviderType
from wit.providers.gemini_provider import GeminiProvider
from wit.providers.openai_compatible import OpenAICompatibleProvider
from wit.services import WitService


class _OneShotProvider(AIProvider):
    """Provider with no streaming override — exercises the base fallback."""

    @property
    def name(self):
        return "dummy"

    @property
    def model(self):
        return "m"

    def generate(self, system_prompt, user_prompt, temperature=0.9, max_tokens=200):
        return AIResponse(
            text="whole thing",
            tokens_used=7,
            model="m",
            provider="dummy",
            input_tokens=3,
            output_tokens=4,
        )

    def health_check(self):
        return True


def test_base_generate_stream_yields_text_then_usage():
    out = list(_OneShotProvider().generate_stream("sys", "user"))
    assert out[0] == "whole thing"
    assert out[-1] == StreamUsage(input_tokens=3, output_tokens=4)
    assert out[-1].tokens_used == 7


class _CtxManager:
    """Minimal fake for ``with client.x(...) as y`` streaming context managers."""

    def __init__(self, value):
        self._value = value

    def __enter__(self):
        return self._value

    def __exit__(self, *exc):
        return False


def _spec(provider_type, name):
    return ProviderSpec(
        name=name,
        type=provider_type,
        model="m",
        key_env=f"{name.upper()}_API_KEY",
        url=(
            "https://llm.example.test/v1"
            if provider_type is ProviderType.OPENAI_COMPATIBLE
            else None
        ),
    )


class TestProviderStreamUsage:
    """Each fake accepts ONLY the kwargs the provider actually passes, so an
    unexpected/renamed kwarg raises TypeError like the real SDK would. This
    closes the gap that let the ``stream_options`` break (#70) pass CI — the
    prior permissive MagicMocks accepted any kwarg."""

    @patch("openai.OpenAI")
    def test_openai_compatible_stream_yields_deltas_then_usage(self, mock_cls):
        client = MagicMock()
        mock_cls.return_value = client
        c1 = MagicMock(
            usage=None,
            choices=[MagicMock(finish_reason=None, delta=MagicMock(content="No"))],
        )
        c2 = MagicMock(
            usage=None,
            choices=[MagicMock(finish_reason=None, delta=MagicMock(content=" thanks"))],
        )
        # Final chunk (include_usage): empty choices, populated usage.
        usage_chunk = MagicMock(
            choices=[], usage=MagicMock(prompt_tokens=11, completion_tokens=4)
        )

        def fake_create(
            *,
            model,
            max_tokens,
            temperature,
            messages,
            stream,
            stream_options,
            extra_body,
        ):
            # An unexpected kwarg raises TypeError here, like the real SDK.
            stream = MagicMock()
            stream.__enter__.return_value = iter([c1, c2, usage_chunk])
            return stream

        client.chat.completions.create.side_effect = fake_create

        provider = OpenAICompatibleProvider(
            _spec(ProviderType.OPENAI_COMPATIBLE, "ollama"), "k"
        )
        out = list(provider.generate_stream("s", "u"))

        assert [o for o in out if isinstance(o, str)] == ["No", " thanks"]
        assert out[-1] == StreamUsage(input_tokens=11, output_tokens=4)
        call_kwargs = client.chat.completions.create.call_args.kwargs
        assert call_kwargs["stream_options"] == {"include_usage": True}

    @patch("anthropic.Anthropic")
    def test_claude_stream_yields_deltas_then_usage(self, mock_cls):
        client = MagicMock()
        mock_cls.return_value = client
        stream_ctx = MagicMock()
        stream_ctx.text_stream = iter(["No", " thanks"])
        stream_ctx.get_final_message.return_value = MagicMock(
            usage=MagicMock(input_tokens=9, output_tokens=5)
        )

        def fake_stream(*, model, max_tokens, temperature, system, messages):
            return _CtxManager(stream_ctx)

        client.messages.stream.side_effect = fake_stream

        out = list(
            ClaudeProvider(_spec(ProviderType.CLAUDE, "claude"), "k").generate_stream(
                "s", "u"
            )
        )

        assert [o for o in out if isinstance(o, str)] == ["No", " thanks"]
        assert out[-1] == StreamUsage(input_tokens=9, output_tokens=5)

    @patch("google.genai.Client")
    def test_gemini_stream_yields_deltas_then_usage(self, mock_cls):
        client = MagicMock()
        mock_cls.return_value = client
        c1 = MagicMock(
            prompt_feedback=None, candidates=[], text="No", usage_metadata=None
        )
        c2 = MagicMock(
            prompt_feedback=None,
            candidates=[],
            text=" thanks",
            usage_metadata=MagicMock(prompt_token_count=20, candidates_token_count=6),
        )

        def fake_stream(*, model, contents, config):
            return iter([c1, c2])

        client.models.generate_content_stream.side_effect = fake_stream

        out = list(
            GeminiProvider(_spec(ProviderType.GEMINI, "gemini"), "k").generate_stream(
                "s", "u"
            )
        )

        assert [o for o in out if isinstance(o, str)] == ["No", " thanks"]
        assert out[-1] == StreamUsage(input_tokens=20, output_tokens=6)


@pytest.mark.django_db
class TestServiceStreaming:
    @patch("wit.services.ProviderRegistry")
    @patch("wit.services.cache")
    def test_yields_deltas_then_done_and_logs(
        self, mock_cache, mock_registry, persona_no
    ):
        mock_cache.get.return_value = None
        provider = MagicMock()
        provider.name = "ollama"
        provider.model = "test-model"
        provider.generate_stream.return_value = iter(["No", " thanks"])
        mock_registry.get.return_value = provider
        mock_registry.get_fallbacks.return_value = []

        events = list(WitService.generate_stream("say-no"))

        deltas = [e["delta"] for e in events if "delta" in e]
        assert "".join(deltas) == "No thanks"
        assert events[-1] == {"persona": "The Refusal Artist", "done": True}
        log = ResponseLog.objects.get(persona=persona_no)
        assert log.response_text == "No thanks"
        assert log.provider_name == "ollama"
        assert log.model_name == "test-model"

    @patch("wit.services.ProviderRegistry")
    @patch("wit.services.cache")
    def test_stream_redacts_input_by_default(
        self, mock_cache, mock_registry, persona_no, settings
    ):
        settings.LOG_INPUT_MODE = "redacted"
        mock_cache.get.return_value = None
        provider = MagicMock()
        provider.name = "ollama"
        provider.model = "test-model"
        provider.generate_stream.return_value = iter(["No", " thanks"])
        mock_registry.get.return_value = provider
        mock_registry.get_fallbacks.return_value = []

        list(WitService.generate_stream("say-no", user_input="reach me at a@b.com"))

        log = ResponseLog.objects.get(persona=persona_no)
        assert log.input_text == "reach me at [email]"

    @patch("wit.services.ProviderRegistry")
    @patch("wit.services.cache")
    def test_stream_persists_split_tokens(self, mock_cache, mock_registry, persona_no):
        mock_cache.get.return_value = None
        provider = MagicMock()
        provider.name = "claude"
        provider.model = "test-model"
        provider.generate_stream.return_value = iter(
            ["No", " thanks", StreamUsage(input_tokens=9, output_tokens=5)]
        )
        mock_registry.get.return_value = provider
        mock_registry.get_fallbacks.return_value = []

        events = list(WitService.generate_stream("say-no"))

        deltas = [e["delta"] for e in events if "delta" in e]
        # The usage marker must not leak into the SSE deltas.
        assert deltas == ["No", " thanks"]
        assert "".join(deltas) == "No thanks"
        log = ResponseLog.objects.get(persona=persona_no)
        assert log.input_tokens == 9
        assert log.output_tokens == 5
        assert log.tokens_used == 14

    @patch("wit.services.ProviderRegistry")
    @patch("wit.services.cache")
    def test_stream_emits_generation_log(
        self, mock_cache, mock_registry, persona_no, claude_priced_providers, caplog
    ):
        mock_cache.get.return_value = None
        provider = MagicMock()
        provider.name = "claude"
        provider.model = "test-model"
        provider.generate_stream.return_value = iter(
            ["No", " thanks", StreamUsage(input_tokens=9, output_tokens=5)]
        )
        mock_registry.get.return_value = provider
        mock_registry.get_fallbacks.return_value = []

        with caplog.at_level(logging.INFO, logger="wit.services"):
            list(WitService.generate_stream("say-no"))

        records = [
            r for r in caplog.records if getattr(r, "event", None) == "generation"
        ]
        assert len(records) == 1
        record = records[0]
        assert record.streamed is True
        assert record.persona == "say-no"
        assert record.provider == "claude"
        assert record.model == "test-model"
        assert record.input_tokens == 9
        assert record.output_tokens == 5
        assert record.tokens == 14
        # 9 input * $1/1M + 5 output * $3/1M
        assert hasattr(record, "cost_usd")
        assert record.cost_usd == pytest.approx(2.4e-5)


@pytest.mark.django_db
class TestStreamingEndpoint:
    @pytest.fixture(autouse=True)
    def setup(self, settings):
        settings.CACHES = {
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
        }
        self.client = APIClient()

    @patch("wit.views.WitService.generate_stream")
    def test_stream_true_returns_sse(self, mock_stream, persona_no):
        mock_stream.return_value = iter(
            [{"delta": "Hi"}, {"persona": "The Refusal Artist", "done": True}]
        )
        resp = self.client.get("/v1/wit/say-no/?stream=true")
        assert resp.status_code == 200
        assert resp["Content-Type"].startswith("text/event-stream")
        body = b"".join(resp.streaming_content).decode()
        assert 'data: {"delta": "Hi"}' in body
        assert "data: [DONE]" in body

    @patch("wit.views.WitService.generate_stream")
    def test_accept_event_stream_header_is_negotiable(self, mock_stream, persona_no):
        # A real SSE client sends Accept: text/event-stream; it must not 406.
        mock_stream.return_value = iter(
            [{"persona": "The Refusal Artist", "done": True}]
        )
        resp = self.client.get(
            "/v1/wit/say-no/?stream=true", HTTP_ACCEPT="text/event-stream"
        )
        assert resp.status_code == 200
        assert resp["Content-Type"].startswith("text/event-stream")

    @patch("wit.views.WitService.generate")
    @patch("wit.views.WitService.generate_stream")
    def test_default_is_not_streamed(self, mock_stream, mock_gen, persona_no):
        mock_gen.return_value = {
            "response": "Nope",
            "persona": "The Refusal Artist",
            "cached": False,
        }
        resp = self.client.get("/v1/wit/say-no/")
        assert resp.status_code == 200
        assert resp.json()["response"] == "Nope"
        mock_stream.assert_not_called()
