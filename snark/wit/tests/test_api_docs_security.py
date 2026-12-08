from drf_spectacular.generators import SchemaGenerator


def _schema():
    return SchemaGenerator().get_schema(request=None, public=True)


def test_api_key_scheme_is_a_documented_bearer_token():
    scheme = _schema()["components"]["securitySchemes"]["ApiKeyAuth"]
    assert scheme["type"] == "http"
    assert scheme["scheme"] == "bearer"
    assert "snk_" in scheme["description"]


def test_generation_endpoints_accept_the_api_key():
    paths = _schema()["paths"]
    for path in ("/v1/wit/say-no/", "/v1/wit/reply/", "/v1/wit/batch/"):
        for operation in paths[path].values():
            assert {"ApiKeyAuth": []} in operation["security"], path


def test_endpoints_without_key_support_do_not_list_it():
    paths = _schema()["paths"]
    for operation in paths["/v1/wit/health/live/"].values():
        assert "ApiKeyAuth" not in str(operation.get("security", []))
