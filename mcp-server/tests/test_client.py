import httpx
import pytest
import respx

from snark_mcp.client import SnarkAPIError, SnarkClient

BASE = "http://localhost:8100"


def _client():
    return SnarkClient(base_url=BASE)


@respx.mock
async def test_wit_builds_url_and_returns_json():
    route = respx.get(f"{BASE}/v1/wit/hot-take/").mock(
        return_value=httpx.Response(
            200, json={"response": "Tabs win.", "persona": "The Hot Take Machine", "cached": False}
        )
    )
    data = await _client().wit("hot-take", q="tabs vs spaces", mood="spicy")
    assert data["response"] == "Tabs win."
    assert route.called
    sent = route.calls.last.request
    assert sent.url.params["q"] == "tabs vs spaces"
    assert sent.url.params["mood"] == "spicy"


@respx.mock
async def test_wit_omits_empty_params():
    route = respx.get(f"{BASE}/v1/wit/hot-take/").mock(
        return_value=httpx.Response(200, json={"response": "x", "persona": "p", "cached": False})
    )
    await _client().wit("hot-take")
    assert "q" not in route.calls.last.request.url.params
    assert "mood" not in route.calls.last.request.url.params


@respx.mock
async def test_roast_url_encodes_name():
    route = respx.get(f"{BASE}/v1/wit/roast/Ada%20Lovelace/").mock(
        return_value=httpx.Response(200, json={"response": "r", "persona": "p", "cached": False})
    )
    await _client().roast("Ada Lovelace")
    assert route.called


@respx.mock
async def test_roast_encodes_slash_in_name():
    route = respx.get(f"{BASE}/v1/wit/roast/a%2Fb/").mock(
        return_value=httpx.Response(200, json={"response": "r", "persona": "p", "cached": False})
    )
    await _client().roast("a/b")
    assert route.called
    assert "%2F" in str(route.calls.last.request.url)


@respx.mock
async def test_roast_github_uses_hyphenated_path():
    route = respx.get(f"{BASE}/v1/wit/roast-github/torvalds/").mock(
        return_value=httpx.Response(200, json={"response": "r", "persona": "p", "cached": False})
    )
    await _client().roast_github("torvalds")
    assert route.called


@respx.mock
async def test_roast_url_passes_url_as_query_param():
    route = respx.get(f"{BASE}/v1/wit/roast-url/").mock(
        return_value=httpx.Response(200, json={"response": "r", "persona": "p", "cached": False})
    )
    await _client().roast_url("https://example.com/x")
    assert route.called
    assert "url=https" in str(route.calls.last.request.url)


@respx.mock
async def test_worth_it_maps_thing_to_q():
    route = respx.get(f"{BASE}/v1/wit/worth-it/").mock(
        return_value=httpx.Response(
            200, json={"response": "VERDICT: NO", "persona": "The Decision Oracle", "cached": False}
        )
    )
    await _client().worth_it("a standing desk")
    assert route.calls.last.request.url.params["q"] == "a standing desk"


@respx.mock
async def test_reply_posts_body():
    route = respx.post(f"{BASE}/v1/wit/reply/").mock(
        return_value=httpx.Response(200, json={"response": "lol", "persona": "The Reply Guy", "cached": False})
    )
    await _client().reply("ship it on friday", mood="sarcastic")
    body = respx.calls.last.request.read()
    assert b"ship it on friday" in body
    assert b"sarcastic" in body
    assert route.called


@respx.mock
async def test_list_personas_returns_list():
    respx.get(f"{BASE}/v1/wit/personas/").mock(
        return_value=httpx.Response(200, json=[{"slug": "roast", "name": "The Friendly Roaster", "tone": "playful"}])
    )
    personas = await _client().list_personas()
    assert isinstance(personas, list)
    assert personas[0]["slug"] == "roast"


@respx.mock
async def test_error_response_raises_with_message():
    respx.get(f"{BASE}/v1/wit/roast/x/").mock(
        return_value=httpx.Response(404, json={"error": "Persona 'roast' not found", "code": "persona_not_found"})
    )
    with pytest.raises(SnarkAPIError) as exc:
        await _client().roast("x")
    assert "not found" in str(exc.value)


@respx.mock
async def test_network_error_raises_snark_api_error():
    respx.get(f"{BASE}/v1/wit/hot-take/").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(SnarkAPIError) as exc:
        await _client().wit("hot-take")
    assert "Could not reach" in str(exc.value)


@respx.mock
async def test_html_error_body_is_not_dumped():
    # An unrouted path returns Django's HTML 404 page, not JSON. The whole page
    # must not end up in the error message — just the status.
    respx.get(f"{BASE}/v1/wit/personas/").mock(
        return_value=httpx.Response(
            404, html="<!DOCTYPE html><html><body>Page not found (404)</body></html>"
        )
    )
    with pytest.raises(SnarkAPIError) as exc:
        await _client().list_personas()
    msg = str(exc.value)
    assert "HTTP 404" in msg
    assert "DOCTYPE" not in msg and "<html" not in msg


@pytest.mark.parametrize("blank", ["", "   "])
async def test_roast_rejects_blank_name_without_calling_api(blank):
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__startswith=BASE)
        with pytest.raises(SnarkAPIError, match="name"):
            await _client().roast(blank)
    assert not route.called


@pytest.mark.parametrize("blank", ["", "   "])
async def test_roast_github_rejects_blank_username_without_calling_api(blank):
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__startswith=BASE)
        with pytest.raises(SnarkAPIError, match="username"):
            await _client().roast_github(blank)
    assert not route.called


@respx.mock
async def test_wit_unknown_persona_gives_actionable_error():
    respx.get(f"{BASE}/v1/wit/does-not-exist/").mock(
        return_value=httpx.Response(404, text="<html>Not found</html>", headers={"content-type": "text/html"})
    )
    with pytest.raises(SnarkAPIError, match="snark_list_personas") as exc_info:
        await _client().wit("does-not-exist")
    assert "does-not-exist" in str(exc_info.value)
    assert exc_info.value.status_code == 404


@respx.mock
async def test_wit_encodes_persona_slug():
    route = respx.get(f"{BASE}/v1/wit/a%2F..%2Fb/").mock(
        return_value=httpx.Response(200, json={"response": "r", "persona": "p", "cached": False})
    )
    await _client().wit("a/../b")
    assert route.called


KEY = "snk_" + "k" * 43


def _keyed_client(base_url=BASE):
    return SnarkClient(base_url=base_url, api_key=KEY)


def _ok():
    return httpx.Response(200, json={"response": "r", "persona": "p", "cached": False})


@respx.mock
async def test_get_sends_the_api_key_as_a_bearer_token():
    route = respx.get(f"{BASE}/v1/wit/hot-take/").mock(return_value=_ok())
    await _keyed_client().wit("hot-take")
    assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY}"


@respx.mock
async def test_post_sends_the_api_key_as_a_bearer_token():
    route = respx.post(f"{BASE}/v1/wit/reply/").mock(return_value=_ok())
    await _keyed_client().reply("hello")
    assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY}"


@respx.mock
async def test_no_authorization_header_without_a_key():
    route = respx.get(f"{BASE}/v1/wit/hot-take/").mock(return_value=_ok())
    await SnarkClient(base_url=BASE, api_key=None).wit("hot-take")
    assert "authorization" not in route.calls.last.request.headers


@respx.mock
async def test_key_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("SNARK_API_KEY", KEY)
    route = respx.get(f"{BASE}/v1/wit/hot-take/").mock(return_value=_ok())
    await SnarkClient(base_url=BASE).wit("hot-take")
    assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY}"


@respx.mock
async def test_key_is_sent_over_https_to_a_remote_host():
    route = respx.get("https://snark.example.com/v1/wit/hot-take/").mock(
        return_value=_ok()
    )
    await _keyed_client("https://snark.example.com").wit("hot-take")
    assert route.called


@respx.mock
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
async def test_key_is_sent_over_plain_http_to_the_local_machine(host):
    route = respx.get(f"http://{host}:8100/v1/wit/hot-take/").mock(return_value=_ok())
    await _keyed_client(f"http://{host}:8100").wit("hot-take")
    assert route.called


async def test_key_is_never_sent_over_plain_http_to_a_remote_host():
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__startswith="http://snark.example.com")
        with pytest.raises(SnarkAPIError, match="https://") as exc:
            await _keyed_client("http://snark.example.com").wit("hot-take")
    assert not route.called
    assert KEY not in str(exc.value)


@respx.mock
async def test_rejected_key_gives_an_actionable_error():
    respx.get(f"{BASE}/v1/wit/hot-take/").mock(
        return_value=httpx.Response(
            401, json={"error": "Invalid API key", "code": "invalid_api_key"}
        )
    )
    with pytest.raises(SnarkAPIError, match="SNARK_API_KEY") as exc:
        await _keyed_client().wit("hot-take")
    assert exc.value.status_code == 401
    assert KEY not in str(exc.value)


@respx.mock
async def test_budget_error_is_passed_through_with_retry_after():
    respx.get(f"{BASE}/v1/wit/hot-take/").mock(
        return_value=httpx.Response(
            429,
            json={"error": "Monthly budget exceeded", "code": "budget_exceeded"},
            headers={"Retry-After": "3600"},
        )
    )
    with pytest.raises(SnarkAPIError) as exc:
        await _keyed_client().wit("hot-take")
    assert "Monthly budget exceeded" in str(exc.value)
    assert "3600" in str(exc.value)


@respx.mock
async def test_unauthorised_error_names_the_setting_even_when_no_key_is_set():
    respx.get(f"{BASE}/v1/wit/hot-take/").mock(
        return_value=httpx.Response(401, json={"error": "Invalid API key"})
    )
    with pytest.raises(SnarkAPIError) as exc:
        await SnarkClient(base_url=BASE, api_key=None).wit("hot-take")
    assert "SNARK_API_KEY" in str(exc.value)
