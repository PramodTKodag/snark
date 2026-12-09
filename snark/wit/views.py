import json
import logging
import re
import threading
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings
from django.core.cache import cache
from django.http import StreamingHttpResponse
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from . import spend
from .authentication import ApiKeyAuthentication
from .constants import ALLOWED_MOODS
from .docs import (
    BATCH_DESC,
    BUG_BLAME_DESC,
    CODE_REVIEW_DESC,
    COMMIT_MESSAGE_DESC,
    COMPLIMENT_DESC,
    CORPORATE_JARGON_DESC,
    DEBUG_STORY_DESC,
    EXPLAIN_LIKE_IM_5_DESC,
    FORTUNE_COOKIE_DESC,
    HONEST_CHANGELOG_DESC,
    HOROSCOPE_DESC,
    HOT_TAKE_DESC,
    INCIDENT_POSTMORTEM_DESC,
    INTERVIEW_QUESTION_DESC,
    JARGON_TRANSLATOR_DESC,
    MEETING_EXCUSE_DESC,
    MOODS_DESC,
    MOTIVATION_DESC,
    NAME_SUGGESTION_DESC,
    PERSONAS_DESC,
    PICKUP_LINE_DESC,
    PROVERB_DESC,
    RANDOM_DESC,
    RANDOM_EXCUSE_DESC,
    RATE_ANYTHING_DESC,
    REPLY_DESC,
    ROAST_DESC,
    ROAST_GITHUB_DESC,
    ROAST_URL_DESC,
    SAY_NO_DESC,
    SOCIAL_BIO_DESC,
    STANDUP_UPDATE_DESC,
    STATS_DESC,
    TECH_BATTLE_DESC,
    TLDR_DESC,
    WORTH_IT_DESC,
)
from .exceptions import SPEND_ERRORS, error_body
from .github import (
    GitHubError,
    GitHubUserNotFoundError,
    build_roast_context,
    fetch_profile,
)
from .models import ApiKey, Persona
from .og_extract import build_roast_context as build_url_roast_context
from .og_extract import extract_summary
from .providers.base import ProviderError
from .serializers import (
    BatchRequestSerializer,
    BatchResponseSerializer,
    HealthResponseSerializer,
    MoodsResponseSerializer,
    PersonaListItemSerializer,
    ProbeStatusSerializer,
    ReplyRequestSerializer,
    RoastUrlQuerySerializer,
    StatsResponseSerializer,
    WitQuerySerializer,
    WitResponseSerializer,
)
from .services import PersonaNotFoundError, WitService
from .stats import usage_stats
from .throttling import ApiKeyRateThrottle, WitAnonThrottle
from .url_fetch import UnsafeUrlError, UrlUnreachableError, fetch_url

logger = logging.getLogger(__name__)

# Per-worker cap so streams can't consume every gthread worker thread and
# starve normal JSON requests. None = disabled.
_stream_semaphore = (
    threading.BoundedSemaphore(settings.MAX_CONCURRENT_STREAMS)
    if settings.MAX_CONCURRENT_STREAMS > 0
    else None
)


def _get_version():
    try:
        from __version__ import __version__

        return __version__
    except Exception:
        return "0.1.0"


# Anonymous callers are limited per IP; key holders per key.
THROTTLES = [WitAnonThrottle, ApiKeyRateThrottle]


class SpendGuardMixin:
    """Refuse a request when its spend cap is used up; charge it to its key.

    Runs after authentication and throttling, so ``request.auth`` is known.
    """

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        api_key = request.auth if isinstance(request.auth, ApiKey) else None
        spend.bind(api_key)
        spend.check(api_key)


class EventStreamRenderer(BaseRenderer):
    """Advertises text/event-stream so DRF content negotiation accepts SSE
    clients (which send ``Accept: text/event-stream``). The streaming view
    returns a ``StreamingHttpResponse`` directly, so this renderer's ``render``
    is never actually invoked — it exists purely to satisfy negotiation."""

    media_type = "text/event-stream"
    format = "event-stream"
    charset = None

    def render(self, data, accepted_media_type=None, renderer_context=None):
        # Streaming bypasses this (it returns a StreamingHttpResponse directly),
        # so this only runs for a non-stream request that set
        # Accept: text/event-stream. Return valid JSON bytes, not the raw dict.
        return json.dumps(data).encode()


class BaseWitView(SpendGuardMixin, APIView):
    authentication_classes = [ApiKeyAuthentication]
    permission_classes = []
    throttle_classes = THROTTLES
    renderer_classes = [JSONRenderer, EventStreamRenderer]
    # Endpoints that need a non-empty ?q= set require_q = True; q_hint
    # optionally extends the 400 message with per-endpoint guidance.
    require_q = False
    q_hint = ""

    def handle_generate(self, request, slug, user_input=None):
        params = WitQuerySerializer(data=request.query_params)
        if not params.is_valid():
            return Response(
                {
                    "error": "Invalid query parameters",
                    "code": "invalid_request",
                    "details": params.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        query = params.validated_data.get("q", "")
        if self.require_q and not query:
            message = "Query parameter 'q' is required"
            if self.q_hint:
                message += f" — {self.q_hint}"
            return Response(
                {"error": message, "code": "invalid_request"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        mood = params.validated_data.get("mood") or None
        length = params.validated_data.get("length") or None
        lang = params.validated_data.get("lang") or None
        effective_input = user_input if user_input is not None else query

        if params.validated_data.get("stream"):
            return self._stream_response(slug, effective_input, mood, length, lang)

        try:
            result = WitService.generate(
                slug=slug,
                user_input=effective_input,
                mood=mood,
                length=length,
                lang=lang,
            )
            return Response(result, status=status.HTTP_200_OK)
        except PersonaNotFoundError:
            return Response(
                {"error": f"Persona '{slug}' not found", "code": "persona_not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ProviderError as exc:
            logger.error("ProviderError for slug=%s: %s", slug, exc, exc_info=True)
            return Response(
                {
                    "error": "AI service temporarily unavailable",
                    "code": "provider_unavailable",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            logger.exception("Unexpected error for slug=%s: %s", slug, exc)
            return Response(
                {"error": "Internal server error", "code": "internal_error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def _stream_response(self, slug, user_input, mood, length, lang):
        if _stream_semaphore is not None and not _stream_semaphore.acquire(
            blocking=False
        ):
            return self._stream_busy_response()
        response = StreamingHttpResponse(
            self._sse_events_guarded(slug, user_input, mood, length, lang),
            content_type="text/event-stream",
        )
        response["Cache-Control"] = "no-cache"
        # Tell reverse proxies (nginx) not to buffer the stream.
        response["X-Accel-Buffering"] = "no"
        return response

    @staticmethod
    def _sse_events_guarded(slug, user_input, mood, length, lang):
        try:
            yield from BaseWitView._sse_events(slug, user_input, mood, length, lang)
        finally:
            # Runs on normal completion AND on client disconnect (GeneratorExit),
            # so a dropped stream frees its slot.
            if _stream_semaphore is not None:
                _stream_semaphore.release()

    @staticmethod
    def _stream_busy_response():
        def _busy():
            err = {
                "error": "Server busy — too many concurrent streams, retry shortly",
                "code": "stream_capacity",
            }
            yield f"data: {json.dumps(err)}\n\n"
            yield "data: [DONE]\n\n"

        response = StreamingHttpResponse(
            _busy(), content_type="text/event-stream", status=503
        )
        response["Cache-Control"] = "no-cache"
        response["Retry-After"] = "5"
        return response

    @staticmethod
    def _sse_events(slug, user_input, mood, length, lang):
        try:
            for event in WitService.generate_stream(
                slug=slug,
                user_input=user_input,
                mood=mood,
                length=length,
                lang=lang,
            ):
                yield f"data: {json.dumps(event)}\n\n"
        except PersonaNotFoundError:
            err = {"error": f"Persona '{slug}' not found", "code": "persona_not_found"}
            yield f"data: {json.dumps(err)}\n\n"
        except SPEND_ERRORS as exc:
            yield f"data: {json.dumps(error_body(exc))}\n\n"
        except ProviderError:
            err = {
                "error": "AI service temporarily unavailable",
                "code": "provider_unavailable",
            }
            yield f"data: {json.dumps(err)}\n\n"
        except Exception:
            logger.exception("Unexpected streaming error for slug=%s", slug)
            err = {"error": "Internal server error", "code": "internal_error"}
            yield f"data: {json.dumps(err)}\n\n"
        yield "data: [DONE]\n\n"


# ---------------------------------------------------------------------------
# Shared OpenAPI parameters
# ---------------------------------------------------------------------------

_Q_PARAM = OpenApiParameter(
    "q",
    str,
    OpenApiParameter.QUERY,
    required=False,
    description="Optional context for a personalized response",
)
_MOOD_PARAM = OpenApiParameter(
    "mood",
    str,
    OpenApiParameter.QUERY,
    required=False,
    description="Response mood. One of: " + ", ".join(sorted(ALLOWED_MOODS)),
)
_LENGTH_PARAM = OpenApiParameter(
    "length",
    str,
    OpenApiParameter.QUERY,
    required=False,
    description="Response length preset. One of: short, medium, long.",
)
_LANG_PARAM = OpenApiParameter(
    "lang",
    str,
    OpenApiParameter.QUERY,
    required=False,
    description="Language to respond in (e.g. Spanish, French). Defaults to English.",
)
_STREAM_PARAM = OpenApiParameter(
    "stream",
    bool,
    OpenApiParameter.QUERY,
    required=False,
    description=(
        "When true, stream the response token-by-token as Server-Sent Events "
        "(text/event-stream) instead of a single JSON object."
    ),
)


# ---------------------------------------------------------------------------
# Core Wit Endpoints
# ---------------------------------------------------------------------------


@extend_schema(
    tags=["Excuses & Replies"],
    summary="Creative excuse to say no",
    description=SAY_NO_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class SayNoView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "say-no")


@extend_schema(
    tags=["Excuses & Replies"],
    summary="Random excuse generator",
    description=RANDOM_EXCUSE_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class RandomExcuseView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "random-excuse")


@extend_schema(
    tags=["Developer Humor"],
    summary="Corporate jargon generator",
    description=CORPORATE_JARGON_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class CorporateJargonView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "corporate-jargon")


@extend_schema(
    tags=["Developer Humor"],
    summary="Honest git commit message",
    description=COMMIT_MESSAGE_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class CommitMessageView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "commit-message")


@extend_schema(
    tags=["Roasts & Verdicts"],
    summary="Spicy hot take on anything",
    description=HOT_TAKE_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class HotTakeView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "hot-take")


@extend_schema(
    tags=["Life & Fun"],
    summary="Wholesome compliment",
    description=COMPLIMENT_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class ComplimentView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "compliment")


@extend_schema(
    tags=["Roasts & Verdicts"],
    summary="Who to blame when things go wrong",
    description=BUG_BLAME_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class BugBlameView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "bug-blame")


@extend_schema(
    tags=["Roasts & Verdicts"],
    summary="Personalized roast",
    description=ROAST_DESC,
    parameters=[
        OpenApiParameter("name", str, OpenApiParameter.PATH),
        _Q_PARAM,
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class RoastView(BaseWitView):
    def get(self, request, name):
        sanitized = re.sub(r"[^a-zA-Z0-9 ]", "", name)[:100].strip()
        if not sanitized:
            return Response(
                {
                    "error": "Name must contain at least one alphanumeric character",
                    "code": "invalid_request",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self.handle_generate(request, "roast", user_input=sanitized)


@extend_schema(
    tags=["Roasts & Verdicts"],
    summary="Is it worth it? Decision oracle",
    description=WORTH_IT_DESC,
    parameters=[
        OpenApiParameter(
            "q",
            str,
            OpenApiParameter.QUERY,
            required=True,
            description="What to evaluate",
        ),
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class WorthItView(BaseWitView):
    require_q = True

    def get(self, request):
        return self.handle_generate(request, "worth-it")


@extend_schema(
    tags=["Life & Fun"],
    summary="Explain like I'm 5",
    description=EXPLAIN_LIKE_IM_5_DESC,
    parameters=[
        OpenApiParameter(
            "q",
            str,
            OpenApiParameter.QUERY,
            required=True,
            description="Topic to explain",
        ),
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class ExplainLikeIm5View(BaseWitView):
    require_q = True

    def get(self, request):
        return self.handle_generate(request, "explain-like-im-5")


# ---------------------------------------------------------------------------
# Viral & Workplace Humor Endpoints
# ---------------------------------------------------------------------------


@extend_schema(
    tags=["Life & Fun"],
    summary="Clever themed pickup lines",
    description=PICKUP_LINE_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class PickupLineView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "pickup-line")


@extend_schema(
    tags=["Life & Fun"],
    summary="Social media bio generator",
    description=SOCIAL_BIO_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class SocialBioView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "social-bio")


@extend_schema(
    tags=["Life & Fun"],
    summary="Absurd motivational quote",
    description=MOTIVATION_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class MotivationView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "motivation")


@extend_schema(
    tags=["Life & Fun"],
    summary="Fortune cookie wisdom",
    description=FORTUNE_COOKIE_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class FortuneCookieView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "fortune-cookie")


@extend_schema(
    tags=["Life & Fun"],
    summary="Absurd name suggestions for anything",
    description=NAME_SUGGESTION_DESC,
    parameters=[
        OpenApiParameter(
            "q",
            str,
            OpenApiParameter.QUERY,
            required=True,
            description="What you need to name",
        ),
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class NameSuggestionView(BaseWitView):
    require_q = True

    def get(self, request):
        return self.handle_generate(request, "name-suggestion")


@extend_schema(
    tags=["Developer Humor"],
    summary="Brutally honest status update",
    description=STANDUP_UPDATE_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class StandupUpdateView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "standup-update")


@extend_schema(
    tags=["Developer Humor"],
    summary="Passive-aggressive peer feedback",
    description=CODE_REVIEW_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class CodeReviewView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "code-review")


@extend_schema(
    tags=["Excuses & Replies"],
    summary="Meeting excuse or fake agenda",
    description=MEETING_EXCUSE_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class MeetingExcuseView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "meeting-excuse")


@extend_schema(
    tags=["Developer Humor"],
    summary="Insider vs outsider jargon translator",
    description=JARGON_TRANSLATOR_DESC,
    parameters=[
        OpenApiParameter(
            "q",
            str,
            OpenApiParameter.QUERY,
            required=True,
            description="Phrase to translate",
        ),
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class JargonTranslatorView(BaseWitView):
    require_q = True

    def get(self, request):
        return self.handle_generate(request, "jargon-translator")


@extend_schema(
    tags=["Developer Humor"],
    summary="Incident post-mortem generator",
    description=INCIDENT_POSTMORTEM_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class IncidentPostmortemView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "incident-postmortem")


# ---------------------------------------------------------------------------
# New Endpoints
# ---------------------------------------------------------------------------


@extend_schema(
    tags=["Roasts & Verdicts"],
    summary="Battle judge — anything vs anything",
    description=TECH_BATTLE_DESC,
    parameters=[
        OpenApiParameter(
            "q",
            str,
            OpenApiParameter.QUERY,
            required=True,
            description="Matchup (e.g. 'coffee vs tea')",
        ),
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class TechBattleView(BaseWitView):
    require_q = True
    q_hint = "provide a matchup like 'coffee vs tea'"

    def get(self, request):
        return self.handle_generate(request, "tech-battle")


@extend_schema(
    tags=["Roasts & Verdicts"],
    summary="Rate anything 1-10",
    description=RATE_ANYTHING_DESC,
    parameters=[
        OpenApiParameter(
            "q", str, OpenApiParameter.QUERY, required=True, description="What to rate"
        ),
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class RateAnythingView(BaseWitView):
    require_q = True
    q_hint = "tell us what to rate"

    def get(self, request):
        return self.handle_generate(request, "rate-anything")


@extend_schema(
    tags=["Life & Fun"],
    summary="Modern horoscope",
    description=HOROSCOPE_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class HoroscopeView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "horoscope")


@extend_schema(
    tags=["Roasts & Verdicts"],
    summary="Brutally honest TL;DR",
    description=TLDR_DESC,
    parameters=[
        OpenApiParameter(
            "q",
            str,
            OpenApiParameter.QUERY,
            required=True,
            description="What to summarize",
        ),
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class TldrView(BaseWitView):
    require_q = True
    q_hint = "describe what to summarize"

    def get(self, request):
        return self.handle_generate(request, "tldr")


@extend_schema(
    tags=["Developer Humor"],
    summary="Absurd interview question",
    description=INTERVIEW_QUESTION_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class InterviewQuestionView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "interview-question")


@extend_schema(
    tags=["Developer Humor"],
    summary="Honest changelog entry",
    description=HONEST_CHANGELOG_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class HonestChangelogView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "honest-changelog")


@extend_schema(
    tags=["Developer Humor"],
    summary="Troubleshooting narrator",
    description=DEBUG_STORY_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class DebugStoryView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "debug-story")


@extend_schema(
    tags=["Life & Fun"],
    summary="Ancient modern proverb",
    description=PROVERB_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class ProverbView(BaseWitView):
    def get(self, request):
        return self.handle_generate(request, "proverb")


# ---------------------------------------------------------------------------
# Discovery & meta endpoints
# ---------------------------------------------------------------------------


@extend_schema(
    tags=["Personas & Discovery"],
    summary="List all available personas",
    description=PERSONAS_DESC,
    responses={200: PersonaListItemSerializer(many=True)},
)
class PersonaListView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = []

    def get(self, request):
        from django.core.cache import cache

        cache_key = "wit:personas:list"
        personas = cache.get(cache_key)
        if personas is None:
            personas = list(
                Persona.objects.filter(is_active=True)
                .order_by("name")
                .values("slug", "name", "tone")
            )
            cache.set(cache_key, personas, 300)
        return Response(personas)


@extend_schema(
    tags=["Personas & Discovery"],
    summary="List accepted mood values",
    description=MOODS_DESC,
    responses={200: MoodsResponseSerializer},
)
class MoodsView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = []

    def get(self, request):
        return Response({"moods": sorted(ALLOWED_MOODS)})


@extend_schema(
    tags=["Personas & Discovery"],
    summary="Random persona — surprise me",
    description=RANDOM_DESC,
    parameters=[_Q_PARAM, _MOOD_PARAM, _LENGTH_PARAM, _LANG_PARAM, _STREAM_PARAM],
    responses={200: WitResponseSerializer},
)
class RandomWitView(BaseWitView):
    def get(self, request):
        slug = (
            Persona.objects.filter(is_active=True)
            .order_by("?")
            .values_list("slug", flat=True)
            .first()
        )
        if not slug:
            return Response(
                {"error": "No personas available", "code": "persona_not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return self.handle_generate(request, slug)


@extend_schema(
    tags=["Roasts & Verdicts"],
    summary="Roast a GitHub profile",
    description=ROAST_GITHUB_DESC,
    parameters=[
        OpenApiParameter("username", str, OpenApiParameter.PATH),
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class RoastGithubView(BaseWitView):
    def get(self, request, username):
        # GitHub usernames are alphanumeric or single hyphens, max 39 chars.
        cleaned = re.sub(r"[^a-zA-Z0-9-]", "", username)[:39].strip("-")
        if not cleaned:
            return Response(
                {"error": "Invalid GitHub username", "code": "invalid_request"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            profile = fetch_profile(cleaned)
        except GitHubUserNotFoundError:
            return Response(
                {
                    "error": f"GitHub user '{cleaned}' not found",
                    "code": "github_user_not_found",
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        except GitHubError as exc:
            logger.warning("GitHub fetch failed for %s: %s", cleaned, exc)
            return Response(
                {"error": "Could not reach GitHub", "code": "github_unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return self.handle_generate(
            request, "roast", user_input=build_roast_context(profile)
        )


@extend_schema(
    tags=["Roasts & Verdicts"],
    summary="Roast any public URL",
    description=ROAST_URL_DESC,
    parameters=[
        OpenApiParameter("url", str, OpenApiParameter.QUERY, required=True),
        _MOOD_PARAM,
        _LENGTH_PARAM,
        _LANG_PARAM,
        _STREAM_PARAM,
    ],
    responses={200: WitResponseSerializer},
)
class RoastUrlView(BaseWitView):
    # Cache the derived roast context per URL so repeat roasts skip the fetch.
    URL_CONTEXT_CACHE_TTL = 15 * 60

    def get(self, request):
        params = RoastUrlQuerySerializer(data=request.query_params)
        if not params.is_valid():
            return Response(
                {
                    "error": "A valid 'url' query parameter is required",
                    "code": "invalid_request",
                    "details": params.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        url = params.validated_data["url"]
        try:
            context = self._roast_context_for(url)
        except UnsafeUrlError as exc:
            logger.warning("Blocked unsafe roast-url target: %s", exc)
            return Response(
                {"error": "That URL cannot be fetched", "code": "unsafe_url"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except UrlUnreachableError as exc:
            logger.warning("roast-url fetch failed: %s", exc)
            return Response(
                {"error": "Could not reach that URL", "code": "url_unreachable"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return self.handle_generate(request, "roast", user_input=context)

    @classmethod
    def _roast_context_for(cls, url):
        """Fetch + extract a URL into a roast context, cached by normalized URL."""
        normalized = cls._normalize_url(url)
        cache_key = f"roasturl:context:{normalized}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        page = fetch_url(normalized)
        summary = extract_summary(page.html)
        context = build_url_roast_context(summary, page.final_url)
        cache.set(cache_key, context, cls.URL_CONTEXT_CACHE_TTL)
        return context

    @staticmethod
    def _normalize_url(url):
        parts = urlsplit(url)
        return urlunsplit(
            (parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, "")
        )


@extend_schema(
    tags=["Personas & Discovery"],
    summary="Usage statistics",
    description=STATS_DESC,
    responses={200: StatsResponseSerializer},
)
class StatsView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = []

    def get(self, request):
        from django.core.cache import cache

        cache_key = "wit:stats"
        stats = cache.get(cache_key)
        if stats is None:
            stats = usage_stats()
            cache.set(cache_key, stats, 60)
        return Response(stats)


@extend_schema(
    tags=["Excuses & Replies"],
    summary="Sarcastic reply to a social post",
    description=REPLY_DESC,
    request=ReplyRequestSerializer,
    responses={200: WitResponseSerializer},
)
class ReplyView(SpendGuardMixin, APIView):
    authentication_classes = [ApiKeyAuthentication]
    permission_classes = []
    throttle_classes = THROTTLES

    def post(self, request):
        serializer = ReplyRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {
                    "error": "Invalid reply request",
                    "code": "invalid_request",
                    "details": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = serializer.validated_data
        try:
            result = WitService.generate(
                slug="reply",
                user_input=data["post"],
                mood=data.get("mood") or None,
                # Default to a tweet-safe length unless the caller asks otherwise.
                length=data.get("length") or "short",
                lang=data.get("lang") or None,
            )
            return Response(result, status=status.HTTP_200_OK)
        except PersonaNotFoundError:
            logger.error("Reply persona missing — run seed_personas")
            return Response(
                {
                    "error": "Reply persona not configured",
                    "code": "persona_not_found",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ProviderError as exc:
            logger.error("Reply ProviderError: %s", exc)
            return Response(
                {
                    "error": "AI service temporarily unavailable",
                    "code": "provider_unavailable",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            logger.exception("Reply unexpected error: %s", exc)
            return Response(
                {"error": "Internal server error", "code": "internal_error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


@extend_schema(
    tags=["Personas & Discovery"],
    summary="Batch — many personas in one request",
    description=BATCH_DESC,
    request=BatchRequestSerializer,
    responses={200: BatchResponseSerializer},
)
class BatchView(SpendGuardMixin, APIView):
    authentication_classes = [ApiKeyAuthentication]
    permission_classes = []
    throttle_classes = THROTTLES

    def post(self, request):
        serializer = BatchRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {
                    "error": "Invalid batch request",
                    "code": "invalid_request",
                    "details": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        results = []
        for item in serializer.validated_data["requests"]:
            slug = item["persona"]
            try:
                results.append(
                    WitService.generate(
                        slug=slug,
                        user_input=item.get("q", ""),
                        mood=item.get("mood") or None,
                        length=item.get("length") or None,
                        lang=item.get("lang") or None,
                    )
                )
            except PersonaNotFoundError:
                results.append(
                    {
                        "error": f"Persona '{slug}' not found",
                        "code": "persona_not_found",
                        "persona": slug,
                    }
                )
            except SPEND_ERRORS as exc:
                results.append({**error_body(exc), "persona": slug})
            except ProviderError as exc:
                logger.error("Batch ProviderError for slug=%s: %s", slug, exc)
                results.append(
                    {
                        "error": "AI service temporarily unavailable",
                        "code": "provider_unavailable",
                        "persona": slug,
                    }
                )
            except Exception as exc:
                logger.exception("Batch unexpected error for slug=%s: %s", slug, exc)
                results.append(
                    {
                        "error": "Internal server error",
                        "code": "internal_error",
                        "persona": slug,
                    }
                )

        return Response({"results": results}, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Health Endpoints
# ---------------------------------------------------------------------------


@extend_schema(
    tags=["Health"],
    summary="Liveness probe",
    responses={200: ProbeStatusSerializer},
)
class LivenessView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = []

    def get(self, request):
        return Response({"status": "ok"})


@extend_schema(
    tags=["Health"],
    summary="Readiness probe",
    responses={200: ProbeStatusSerializer, 503: ProbeStatusSerializer},
)
class ReadinessView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = []

    def get(self, request):
        from django.db import connection

        try:
            connection.ensure_connection()
            return Response({"status": "ok"})
        except Exception:
            return Response(
                {"status": "unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )


@extend_schema(
    tags=["Health"],
    summary="Full health status",
    responses={200: HealthResponseSerializer},
)
class HealthStatusView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = []

    def get(self, request):
        from django.core.cache import cache
        from django.db import connection

        components = {}

        try:
            connection.ensure_connection()
            components["database"] = "healthy"
        except Exception:
            components["database"] = "unhealthy"

        try:
            cache.set("health_check", "ok", 5)
            val = cache.get("health_check")
            components["redis"] = "healthy" if val == "ok" else "unhealthy"
        except Exception:
            components["redis"] = "unhealthy"

        all_healthy = all(v == "healthy" for v in components.values())
        return Response(
            {
                "status": "healthy" if all_healthy else "degraded",
                "timestamp": timezone.now().isoformat(),
                "service": "snark",
                "version": _get_version(),
                "components": components,
            },
            status=(
                status.HTTP_200_OK
                if all_healthy
                else status.HTTP_503_SERVICE_UNAVAILABLE
            ),
        )
