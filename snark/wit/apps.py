from django.apps import AppConfig


class WitConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "wit"
    verbose_name = "Wit"

    def ready(self):
        from . import (  # noqa: F401  (signal receivers, OpenAPI extension)
            schema,
            signals,
        )
        from .providers import ProviderRegistry

        # Fail closed: an invalid providers file stops startup.
        ProviderRegistry.load()
