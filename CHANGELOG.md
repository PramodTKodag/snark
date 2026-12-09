# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.1] - 2026-12-09

### Fixed

- Spend caps (per-key monthly budget and `DAILY_BUDGET_USD`) are now hard caps. Each provider call first holds its worst-case cost with one atomic increment and is refused if that would pass a cap, then settles to the real cost, so concurrent requests can no longer all pass the same stale total and overshoot. Failed, content-filtered and dropped calls release or settle their hold, streamed text is charged even if the client leaves, and budget refusals during a stream or batch item are reported with their own error code instead of `internal_error`

## [0.6.0] - 2026-12-08

### Changed

- The default provider is now a local Ollama (`default: ollama`, fallback `ollama, gemini, claude`), which needs no API key
- The vendored price map no longer includes Groq models, and `update_pricing` no longer fetches them

### Removed

- The bundled Groq entry in `config/providers.yaml`, `GROQ_API_KEY` from `.env.example` and the README, and every other Groq reference in code, tests and docs. Any OpenAI-compatible provider, Groq included, can still be added to your own `providers.yaml`; set `price` or `free` on it, since its prices are no longer in the vendored map

### Fixed

- A Redis outage now returns `503` with `{"error": ..., "code": "cache_unavailable"}` and a `Retry-After` header instead of an opaque `500`. Requests are refused rather than served without rate limits or spend caps
- Claude requests time out after 30 seconds (5 to connect) with one retry, instead of the SDK's 10 minute default, so one stalled call can no longer hold a worker and the next provider is tried sooner
- README no longer points to a free public API or public instance (there is none), no longer says no API keys are used, and lists every MCP tool, including `snark_rate_anything` and `snark_roast_url`

## [0.5.0] - 2026-12-08

### Added

- `snark-mcp` 0.2.0: set `SNARK_API_KEY` to send an API key as a Bearer token. The key is only sent over HTTPS (or to localhost), and a rejected, rate-limited or over-budget key is reported with its reason and retry time
- Spend caps: each API key has a monthly USD budget (`429 budget_exceeded` once spent), and `DAILY_BUDGET_USD` caps the whole deployment per day (`503 daily_budget_exhausted`). Spend is counted in cache from real generation cost; cached responses are free, and the check fails closed (`503 budget_unavailable`) if spend cannot be read. The admin shows each key's budget and spend this month
- API keys: operators issue `snk_` keys in the admin; send them as `Authorization: Bearer`. Each key has its own per-minute rate limit, and only its SHA-256 hash is stored. An invalid, revoked or expired key returns `401 invalid_api_key` instead of falling back to anonymous access. A new key's secret is shown once on a dedicated admin page, and the API key scheme appears in Swagger and ReDoc
- `run_evals` management command and `wit/evals.py`: golden humor cases checked against rules (required format, sentence cap, on-topic, no stock filler) using the configured provider

### Changed

- `make` project targets (`test`, `lint`, `format`, `migrate`, `makemigrations`, `seed`, `shell`, `admin`, `ensure-admin`, `prune-logs`, `update-pricing`) now run inside the dev container instead of requiring Python on the host; the separate `*-docker` targets are removed
- Rate-limit (`429`) responses now use the API's standard error body, `{"error": ..., "code": "rate_limited"}`, instead of DRF's `{"detail": ...}`
- Roast, rate-anything, and worth-it persona prompts now ask for criteria and jokes specific to the subject instead of forcing name puns and stock cosmic/pizza metrics

### Fixed

- `snark-mcp`: a blank `name` or `username` is rejected with a clear message instead of a bare 404
- `snark-mcp`: an unknown persona slug now says so and points to `snark_list_personas`; persona slugs are URL-encoded

## [0.4.1] - 2026-10-13

### Changed

- API docs (Swagger/ReDoc) endpoints are grouped into six described categories (Roasts & Verdicts, Excuses & Replies, Developer Humor, Life & Fun, Personas & Discovery, Health) instead of one large `Wit` group
- The Dockerfile now reads `INTERNAL_PORT` (default 8094) for `EXPOSE` and the gunicorn bind, matching `docker-compose.yml`

### Fixed

- Liveness and readiness probes now document their response body, removing the "unable to guess serializer" errors during schema generation

## [0.4.0] - 2026-10-13

### Added

- `GET /v1/wit/roast-url/` — roast any public URL, backed by an SSRF-hardened fetcher and Open Graph/metadata extraction (with matching CLI `url` command and `snark_roast_url` MCP tool)
- Opt-in observability stack as a Docker Compose profile (`--profile observability`): Grafana Loki + Grafana Alloy (scrapes container stdout) + Grafana with a pre-provisioned datasource and reliability dashboard — snark stays backend-neutral (standard JSON stdout), so any other aggregator can be used instead
- Structured `generation_event` log emitted at the reliability choke point, for log-based dashboards
- Token-authenticated Prometheus `/metrics` endpoint with a `snark_generations_total` reliability counter, plus a Prometheus service and error/fallback-rate panels in the bundled stack
- Configurable model tuning via environment: per-length token ceilings (`LENGTH_TOKENS_SHORT`/`_MEDIUM`/`_LONG`) and a global `PERSONA_MAX_TOKENS_FLOOR`
- AI provider config file (`config/providers.yaml`, overridable with `AI_PROVIDERS_FILE`) holding the default provider, fallback order, models, and endpoints; API keys stay in the environment
- Generic `openai_compatible` provider type for any OpenAI-compatible endpoint (Groq, OpenRouter, vLLM, a local Ollama), with per-provider `extra_body`
- Ollama support: a keyless `ollama` entry in the shipped providers file and a quick-start guide in the README
- Per-provider `price` and `free` settings for the dashboard cost estimate
- `host.docker.internal` is mapped to the host on both app services in `docker-compose.yml`, so containers can reach a local Ollama

### Changed

- Default Groq model is now `openai/gpt-oss-20b` (the previous default was retired by Groq)
- A provider's name is its key in `config/providers.yaml` (logs, stats, and fallback use it)
- `reasoning_effort` is now set through the provider's `extra_body`; there is no automatic retry without it when a model rejects it
- An empty reply from an `openai_compatible` provider now triggers fallback to the next provider instead of being returned
- Claude: a bad-request error is now treated as a content filter only when it mentions content filtering; the previous match on "blocked" could turn an unrelated 400 (for example an oversized prompt) into a content-filter fallback
- Startup now fails with an error when `config/providers.yaml` (or the file named by `AI_PROVIDERS_FILE`) is invalid

### Removed

- `AI_DEFAULT_PROVIDER` and `AI_PROVIDER_FALLBACK_ORDER` settings (use `default` and `fallback` in the providers file)
- `GROQ_MODEL`, `GROQ_REASONING_EFFORT`, `GEMINI_MODEL`, and `CLAUDE_MODEL` settings (use `model` and `extra_body` in the providers file)
- `PROVIDER_TOKEN_COST` setting (use `price` or `free` in the providers file)
- The `groq` dependency and dedicated Groq adapter, replaced by the `openai_compatible` provider

### Security

- `/metrics` is bearer-token authenticated and disabled unless `METRICS_AUTH_TOKEN` is set; requests without a valid token get a `404`. An application-layer IP allowlist was deliberately avoided because Docker's published-port NAT makes source IPs unreliable for access control

## [0.3.0] - 2026-07-02

### Added

- Opt-in structured JSON logging (`LOG_FORMAT=json`) plus a per-request cost/token log line, for shipping to log/metrics aggregation (Loki/Grafana)
- Configurable data-retention windows and PII-redaction controls for stored request data

### Changed

- Privacy-forward defaults: request logs auto-expire (30 days), reliability events (90 days), and user input is PII-redacted before storage — all env-overridable
- Streaming concurrency and gunicorn worker/thread counts are now configurable via environment variables

### Fixed

- Streaming can no longer exhaust the worker pool — concurrent SSE streams are bounded per worker (excess requests get a fast 503)

## [0.2.0] - 2026-07-01

### Added

- Opt-in admin panel with an interactive analytics dashboard — usage, cost, latency, and reliability metrics, persona management, and response-log browsing with retention pruning
- Accurate per-model cost estimation with an input/output token split, priced from a vendored, refreshable LiteLLM cost map (with a configurable override)
- Reliability tracking — error rate, provider-fallback frequency, and content-filter rate, with recent-failure detail
- Token usage now recorded for streamed responses

### Fixed

- Streaming reliability, and OpenAPI/Swagger accuracy for the streaming transport

## [0.1.0] - 2026-06-21

### Added

- 28 wit endpoints covering humor, developer culture, and workplace comedy
- AI provider abstraction with support for Groq, Gemini, and Claude
- Automatic provider fallback on content filter blocks or failures
- Persona system with configurable prompts, tone, temperature, and token limits
- Mood modifier support (15 moods: sarcastic, angry, funny, dramatic, etc.)
- Response caching (5 min) and persona caching (1 hr) via Redis
- Anti-repetition logic to keep responses fresh
- IP-based rate limiting (50 requests/hour) via DRF AnonRateThrottle
- Full health check endpoint with DB, Redis, and provider status
- Swagger UI and OpenAPI schema via drf-spectacular
- Idempotent seed command for personas
- Docker setup with dev and prod profiles
- CI pipeline with linting (Black, isort, Flake8) and testing (pytest)

[0.6.1]: https://github.com/PramodTKodag/snark/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/PramodTKodag/snark/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/PramodTKodag/snark/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/PramodTKodag/snark/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/PramodTKodag/snark/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/PramodTKodag/snark/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/PramodTKodag/snark/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/PramodTKodag/snark/releases/tag/v0.1.0
