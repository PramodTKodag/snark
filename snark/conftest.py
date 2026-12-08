import importlib

import pytest
from rest_framework.test import APIClient
from wit.models import Persona


@pytest.fixture(scope="session", autouse=True)
def _rebuild_urlconf_admin_disabled():
    """Rebuild the URL conf with ADMIN_ENABLED=False at session start.

    The dev .env has ADMIN_ENABLED=True, so base.urls is imported at
    Django setup with the admin route already wired in. Reset it once
    per session to match the default (False) so routing tests that
    assert 404 for /admin/ pass without modifying the dev environment.
    """
    import base.urls as _urls
    from django.conf import settings as django_settings
    from django.urls import clear_url_caches

    original = django_settings.ADMIN_ENABLED
    django_settings.ADMIN_ENABLED = False
    importlib.reload(_urls)
    clear_url_caches()
    yield
    django_settings.ADMIN_ENABLED = original
    importlib.reload(_urls)
    clear_url_caches()


@pytest.fixture(autouse=True)
def _disable_ssl_redirect(settings):
    """Keep the test client on HTTP.

    Production runs with DEBUG=False, which enables SECURE_SSL_REDIRECT. CI
    also runs the suite with DEBUG=False, so without this every test-client
    request would be 301-redirected to HTTPS before reaching a view. Disable
    the redirect for tests so they exercise the views directly; production
    behaviour is unchanged.
    """
    settings.SECURE_SSL_REDIRECT = False


@pytest.fixture(autouse=True)
def _reset_provider_registry():
    """Drop loaded providers around every test.

    The registry caches providers built from the providers file and the process
    environment; resetting keeps tests that override either from leaking.
    """
    from wit.providers import ProviderRegistry

    ProviderRegistry.reset()
    yield
    ProviderRegistry.reset()


@pytest.fixture
def use_providers_file(tmp_path, settings):
    """Point the registry at a providers file with the given YAML text."""
    from wit.providers import ProviderRegistry

    def _use(text: str) -> None:
        path = tmp_path / "providers.yaml"
        path.write_text(text)
        settings.AI_PROVIDERS_FILE = str(path)
        ProviderRegistry.reset()

    return _use


@pytest.fixture
def claude_priced_providers(use_providers_file):
    """A providers file where `claude` costs $1 in / $3 out per 1M tokens.

    Only the name and price matter to the pricing tests, so the entry is a
    generic `openai_compatible` one rather than the native Claude adapter.
    """
    use_providers_file("""\
default: claude
fallback: [claude]
providers:
  claude:
    type: openai_compatible
    url: https://llm.example.test/v1
    model: test-model
    price: [1, 3]
""")


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def persona_no(db):
    return Persona.objects.create(
        slug="say-no",
        name="The Refusal Artist",
        system_prompt="You are a creative refusal generator.",
        rules=["Keep it short", "Be creative"],
        tone="witty",
        temperature=0.95,
        max_tokens=200,
        is_active=True,
    )


@pytest.fixture
def persona_roast(db):
    return Persona.objects.create(
        slug="roast",
        name="The Friendly Roaster",
        system_prompt="You roast people playfully.",
        rules=["Be playful", "Use name puns"],
        tone="playful",
        temperature=0.9,
        max_tokens=200,
        is_active=True,
    )


@pytest.fixture
def admin_urls():
    """Register the admin URLconf for the duration of a test.

    The session-scoped conftest fixture builds ``base.urls`` with
    ``ADMIN_ENABLED=False`` (no admin namespace), so the default admin index
    would raise ``NoReverseMatch`` while building the app list. Enable the admin
    route here, then restore the disabled state afterwards so other routing
    tests still see /admin/ as unregistered.
    """
    import importlib

    import base.urls as urls
    from django.conf import settings as dj_settings
    from django.urls import clear_url_caches

    original = dj_settings.ADMIN_ENABLED
    dj_settings.ADMIN_ENABLED = True
    importlib.reload(urls)
    clear_url_caches()
    try:
        yield
    finally:
        dj_settings.ADMIN_ENABLED = original
        importlib.reload(urls)
        clear_url_caches()
