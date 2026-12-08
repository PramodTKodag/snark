"""OpenAPI description of the API-key credential, shown in Swagger and ReDoc."""

from drf_spectacular.extensions import OpenApiAuthenticationExtension


class ApiKeyAuthenticationScheme(OpenApiAuthenticationExtension):
    target_class = "wit.authentication.ApiKeyAuthentication"
    name = "ApiKeyAuth"

    def get_security_definition(self, auto_schema):
        return {
            "type": "http",
            "scheme": "bearer",
            "description": (
                "Optional. An API key (`snk_...`) issued by the operator, sent as "
                "`Authorization: Bearer snk_...`. Without one, requests are "
                "limited per IP; a key gets its own per-minute limit. An invalid "
                "key is rejected with 401."
            ),
        }
