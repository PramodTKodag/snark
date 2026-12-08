"""
Django settings for snark — AI-Powered Humor & Utility API.

Anonymous use is rate limited per IP; optional API keys add per-key limits and budgets.
"""

from decimal import Decimal
from pathlib import Path

from decouple import config

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = config("SECRET_KEY")
DEBUG = config("DEBUG", default=False, cast=bool)

ALLOWED_HOSTS = config(
    "ALLOWED_HOSTS",
    default="localhost,127.0.0.1,wit.snark.test,snark",
    cast=lambda v: [h.strip() for h in v.split(",")],
)

# Public API mount point — single source of truth for the URL prefix.
# Change API_VERSION or API_NAMESPACE here to re-version or re-namespace every
# route, the OpenAPI schema path, and the static URL at once. API_PREFIX has no
# surrounding slashes (e.g. "v1/wit"); add them at each use site as needed.
API_VERSION = "v1"
API_NAMESPACE = "wit"
API_PREFIX = f"{API_VERSION}/{API_NAMESPACE}"

# NOTE: django.contrib.auth/sessions/messages are retained intentionally — they
# are required by the Django admin, which operators use to manage Persona rows.
# API keys are optional and enabled per view (wit.authentication), so the default is none.
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "base",
    "wit",
    "rest_framework",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "corsheaders",
    "django_prometheus",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

APPEND_SLASH = True

ROOT_URLCONF = "base.urls"

# Number of trusted reverse proxies in front of the app. When deployed behind
# a proxy (nginx, load balancer, CDN), set NUM_PROXIES to how many so DRF
# resolves the real client IP from X-Forwarded-For for per-IP throttling,
# instead of bucketing every client under the proxy's address. Default None
# keeps the direct-connection behaviour (uses REMOTE_ADDR).
NUM_PROXIES = config(
    "NUM_PROXIES", default=None, cast=lambda v: int(v) if v not in (None, "") else None
)

# Max concurrent SSE streams per worker process. Streaming pins a worker thread
# for the whole LLM call, so bound it (keep it below GUNICORN_THREADS) to leave
# threads free for normal JSON requests. 0 disables the cap.
MAX_CONCURRENT_STREAMS = config("MAX_CONCURRENT_STREAMS", default=6, cast=int)

REST_FRAMEWORK = {
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 10,
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": [],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "wit.exceptions.api_exception_handler",
    "NUM_PROXIES": NUM_PROXIES,
    # No default throttle — BaseWitView applies WitAnonThrottle explicitly.
    # This keeps Swagger/schema/health views unthrottled.
    "DEFAULT_THROTTLE_RATES": {
        "anon": "50/hour",
    },
}

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "base.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql_psycopg2",
        "NAME": config("POSTGRES_DB", default="snark"),
        "USER": config("POSTGRES_USER", default="postgres"),
        "PASSWORD": config("POSTGRES_PASSWORD"),
        "HOST": config("POSTGRES_HOST", default="localhost"),
        "PORT": config("POSTGRES_PORT", default=5432, cast=int),
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# Logging. LOG_FORMAT=json emits one JSON line per record (for Loki/Grafana);
# plain is the human-readable default for local/dev.
LOG_FORMAT = config("LOG_FORMAT", default="plain")
LOG_LEVEL = config("LOG_LEVEL", default="INFO")

# Prometheus /metrics is served on the same public port as the API, so it is
# bearer-token authenticated and OFF by default. An empty token means the
# endpoint returns 404 (does not exist). Set a long random value to enable it.
METRICS_AUTH_TOKEN = config("METRICS_AUTH_TOKEN", default="")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        },
        "json": {"()": "base.logging.JsonFormatter"},
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json" if LOG_FORMAT == "json" else "plain",
        },
    },
    "root": {"handlers": ["console"], "level": LOG_LEVEL},
}

STATIC_URL = f"/{API_PREFIX}/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

STORAGES = {
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Production security hardening
if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# When behind a TLS-terminating proxy that sets X-Forwarded-Proto, trust it so
# Django recognises HTTPS requests (otherwise SECURE_SSL_REDIRECT loops forever
# behind the proxy). Opt-in: trusting this header without such a proxy in front
# would let clients spoof HTTPS, so enable it only in proxied deployments.
if config("USE_PROXY_SSL_HEADER", default=False, cast=bool):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Redis Configuration
REDIS_HOST = config("REDIS_HOST", default="localhost")
REDIS_PORT = config("REDIS_PORT", default=6379, cast=int)
REDIS_DB = config("REDIS_DB", default=9, cast=int)
REDIS_PASSWORD = config("REDIS_PASSWORD", default=None)

if REDIS_PASSWORD:
    REDIS_URL = f"redis://:{REDIS_PASSWORD}@{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"
else:
    REDIS_URL = f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "SOCKET_CONNECT_TIMEOUT": 5,
            "SOCKET_TIMEOUT": 5,
            "CONNECTION_POOL_KWARGS": {
                "max_connections": 50,
                "retry_on_timeout": True,
            },
        },
        "KEY_PREFIX": "snark",
        "TIMEOUT": 300,
    },
}

# AI providers (default, fallback order, models, endpoints) live in a YAML file;
# API keys are read from the environment by the provider registry, never here.
AI_PROVIDERS_FILE = config(
    "AI_PROVIDERS_FILE", default=str(BASE_DIR.parent / "config" / "providers.yaml")
)
AI_DEFAULT_MAX_TOKENS = config("AI_DEFAULT_MAX_TOKENS", default=300, cast=int)

# Per-length output-token ceilings, applied when a request passes ?length=.
# Tunable per deployment (e.g. raise them for reasoning models). No length
# param falls back to the persona's own max_tokens.
LENGTH_MAX_TOKENS = {
    "short": config("LENGTH_TOKENS_SHORT", default=60, cast=int),
    "medium": config("LENGTH_TOKENS_MEDIUM", default=150, cast=int),
    "long": config("LENGTH_TOKENS_LONG", default=320, cast=int),
}

# Global floor for the effective output-token budget of every generation. 0
# (default) is off. Raise it to give reasoning models room without editing each
# persona (e.g. set 256 so gpt-oss has budget for thinking + answer).
PERSONA_MAX_TOKENS_FLOOR = config("PERSONA_MAX_TOKENS_FLOOR", default=0, cast=int)

# drf-spectacular settings
SPECTACULAR_SETTINGS = {
    "TITLE": "Snark API",
    "DESCRIPTION": "AI-Powered Humor & Utility API — every response uniquely generated.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    # Keep the default enum hook; also drop text/event-stream (the SSE shim
    # renderer) from the documented bodies — it's runtime-only, not a JSON body.
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "base.schema.remove_event_stream_media_type",
    ],
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
    "SERVERS": [],
    # Ordered, described groups shown in Swagger/ReDoc. Every operation's tag
    # in wit/views.py must be listed here (enforced by test_api_docs_tags).
    "TAGS": [
        {
            "name": "Roasts & Verdicts",
            "description": "Roasts, hot takes, ratings and judgments on people, code, URLs and ideas.",
        },
        {
            "name": "Excuses & Replies",
            "description": "Excuses to get out of things, and sarcastic replies to posts.",
        },
        {
            "name": "Developer Humor",
            "description": "Commit messages, stand-ups, code reviews, post-mortems and other engineering-flavored wit.",
        },
        {
            "name": "Life & Fun",
            "description": "Compliments, horoscopes, fortune cookies, pickup lines and other everyday wit.",
        },
        {
            "name": "Personas & Discovery",
            "description": "List personas and moods, get a random persona, batch requests and usage stats.",
        },
        {
            "name": "Health",
            "description": "Liveness, readiness and full health status probes.",
        },
    ],
    "SCHEMA_PATH_PREFIX": f"/{API_PREFIX}/",
    # docExpansion "list" opens every group but keeps endpoints collapsed;
    # groups keep the order listed in TAGS.
    "SWAGGER_UI_SETTINGS": {
        "deepLinking": True,
        "persistAuthorization": True,
        "displayRequestDuration": True,
        "docExpansion": "list",
        "operationsSorter": "alpha",
        "tryItOutEnabled": True,
    },
}

# CORS — public, read-only, no-credential API. Allow all origins by default;
# restrict per deployment by setting CORS_ALLOW_ALL_ORIGINS=False and listing
# CORS_ALLOWED_ORIGINS.
CORS_ALLOW_ALL_ORIGINS = config("CORS_ALLOW_ALL_ORIGINS", default=True, cast=bool)
CORS_ALLOWED_ORIGINS = config(
    "CORS_ALLOWED_ORIGINS",
    default="",
    cast=lambda v: [o.strip() for o in v.split(",") if o.strip()],
)
CORS_ALLOW_CREDENTIALS = False

# --- Admin panel (opt-in; OFF by default so public deployments never expose a
# login by accident). When enabling on an internet-facing host, set ADMIN_URL to
# a non-guessable path and keep the admin behind a reverse proxy / IP allowlist.
ADMIN_ENABLED = config("ADMIN_ENABLED", default=False, cast=bool)

# --- Spend caps (USD) --------------------------------------------------------
# Estimated from token usage and model prices. A new API key's monthly budget
# defaults to this; each key can be given its own in the admin.
API_KEY_DEFAULT_MONTHLY_BUDGET_USD = config(
    "API_KEY_DEFAULT_MONTHLY_BUDGET_USD", default="5", cast=Decimal
)
# Whole-deployment cap per UTC day, anonymous callers included. 0 = no cap.
DAILY_BUDGET_USD = config("DAILY_BUDGET_USD", default="0", cast=Decimal)
ADMIN_URL = config(
    "ADMIN_URL", default="admin/"
)  # no leading slash; keep trailing slash
ADMIN_USERNAME = config("ADMIN_USERNAME", default="")
ADMIN_EMAIL = config("ADMIN_EMAIL", default="")
ADMIN_PASSWORD = config("ADMIN_PASSWORD", default="")

# Data retention & privacy (privacy-forward defaults; pruned on startup + cron).
# Days to keep raw request logs / reliability events (0 = keep forever).
RESPONSE_LOG_RETENTION_DAYS = config(
    "RESPONSE_LOG_RETENTION_DAYS", default=30, cast=int
)
GENERATION_EVENT_RETENTION_DAYS = config(
    "GENERATION_EVENT_RETENTION_DAYS", default=90, cast=int
)
# How to persist the user's input on ResponseLog:
#   redacted (default) — strip structured PII (email/phone/card/ssn) + truncate
#   none               — don't store it at all
#   raw                — store verbatim (opt-in; users may paste PII publicly)
LOG_INPUT_MODE = config("LOG_INPUT_MODE", default="redacted")
