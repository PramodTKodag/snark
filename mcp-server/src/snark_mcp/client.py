"""Async HTTP client for the Snark REST API.

Each method maps to one Snark endpoint and returns the parsed JSON. Any
non-2xx response or network failure is surfaced as ``SnarkAPIError`` with a
message suitable for showing to an LLM.
"""

from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .config import API_PREFIX, REQUEST_TIMEOUT, api_base_url
from .config import api_key as configured_api_key

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class SnarkAPIError(Exception):
    """The Snark API returned an error or could not be reached."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _require_text(value: str, field: str) -> str:
    """Reject blank input before it becomes an empty URL path segment."""
    if not value or not value.strip():
        raise SnarkAPIError(f"`{field}` must not be empty.")
    return value


class SnarkClient:
    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = REQUEST_TIMEOUT,
        api_key: str | None = None,
    ):
        self._base_url = (base_url or api_base_url()).rstrip("/")
        self._timeout = timeout
        self._api_key = api_key if api_key is not None else configured_api_key()

    def _headers(self) -> dict:
        """Request headers; the API key goes out only over a safe connection."""
        headers = {"Accept": "application/json"}
        if self._api_key:
            parts = urlsplit(self._base_url)
            if parts.scheme != "https" and parts.hostname not in _LOCAL_HOSTS:
                raise SnarkAPIError(
                    "Refusing to send SNARK_API_KEY over plain HTTP to "
                    f"{parts.hostname}. Use an https:// SNARK_API_URL."
                )
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _url(self, path: str) -> str:
        return f"{self._base_url}/{API_PREFIX}/{path}"

    @staticmethod
    def _params(values: dict) -> dict:
        # Drop None/empty values so we never send blank query params.
        return {k: v for k, v in values.items() if v}

    @staticmethod
    def _parse(resp: httpx.Response) -> Any:
        if resp.is_success:
            return resp.json()
        # Only trust a JSON error body (the API's {"error": ...} shape). Non-JSON
        # bodies (e.g. an HTML 404 page from an unrouted slug) would otherwise dump
        # a whole page into the model's context, so fall back to the status code.
        message = ""
        if "application/json" in resp.headers.get("content-type", ""):
            try:
                message = resp.json().get("error", "")
            except Exception:
                message = ""
        if not message:
            message = f"HTTP {resp.status_code}"
        if resp.status_code == 401:
            message = (
                f"{message}. Check that SNARK_API_KEY is set to a valid key that "
                "has not been revoked or expired."
            )
        retry_after = resp.headers.get("retry-after")
        if retry_after and resp.status_code in (429, 503):
            message = f"{message} (retry after {retry_after}s)"
        raise SnarkAPIError(
            f"Snark API error ({resp.status_code}): {message}", resp.status_code
        )

    async def _get(self, path: str, params: dict | None = None) -> Any:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.get(
                    self._url(path),
                    params=self._params(params or {}),
                    headers=self._headers(),
                )
        except httpx.RequestError as exc:
            raise SnarkAPIError(
                f"Could not reach the Snark API at {self._base_url}: {exc}"
            ) from exc
        return self._parse(resp)

    async def _post(self, path: str, body: dict) -> Any:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(
                    self._url(path),
                    json=body,
                    headers=self._headers(),
                )
        except httpx.RequestError as exc:
            raise SnarkAPIError(
                f"Could not reach the Snark API at {self._base_url}: {exc}"
            ) from exc
        return self._parse(resp)

    async def wit(self, persona, q="", mood=None, length=None, lang=None) -> dict:
        try:
            return await self._get(
                f"{quote(persona, safe='')}/",
                {"q": q, "mood": mood, "length": length, "lang": lang},
            )
        except SnarkAPIError as exc:
            if exc.status_code == 404:
                raise SnarkAPIError(
                    f"Unknown persona '{persona}'. "
                    "Call snark_list_personas for the valid slugs.",
                    404,
                ) from exc
            raise

    async def roast(self, name, mood=None, length=None, lang=None) -> dict:
        _require_text(name, "name")
        return await self._get(
            f"roast/{quote(name, safe='')}/", {"mood": mood, "length": length, "lang": lang}
        )

    async def roast_github(self, username, mood=None, length=None, lang=None) -> dict:
        _require_text(username, "username")
        return await self._get(
            f"roast-github/{quote(username, safe='')}/",
            {"mood": mood, "length": length, "lang": lang},
        )

    async def roast_url(self, url, mood=None, length=None, lang=None) -> dict:
        return await self._get(
            "roast-url/",
            {"url": url, "mood": mood, "length": length, "lang": lang},
        )

    async def worth_it(self, thing, mood=None, length=None, lang=None) -> dict:
        return await self._get(
            "worth-it/", {"q": thing, "mood": mood, "length": length, "lang": lang}
        )

    async def reply(self, post, mood=None, length=None, lang=None) -> dict:
        body = {"post": post}
        for key, value in {"mood": mood, "length": length, "lang": lang}.items():
            if value:
                body[key] = value
        return await self._post("reply/", body)

    async def list_personas(self) -> list:
        return await self._get("personas/")
