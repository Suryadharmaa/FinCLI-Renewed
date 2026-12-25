"""AssetFeed provider: daily mention counts and sentiment for one asset.

It is not a market provider: it serves no quotes, history, news or fundamentals and never
touches orders. Only /mentions reads it.

Endpoint (Bearer key, https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=FinCLI-Renewed):
- GET /api/v2/get_chart_data?class=&identifier=&kind=mentions|index&days=
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any

import httpx

from fincli.app.utils.errors import DataUnavailableError, ProviderError, RateLimitError

if TYPE_CHECKING:
    from collections.abc import Callable

API_BASE_URL = "https://api.assetfeed.com/api/v2"
KEY_ENV = "ASSETFEED_API_KEY"
INFO_URL = "https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=FinCLI-Renewed"
ASSET_CLASSES = ("stock", "etf", "crypto", "forex", "commodity")
# Coins and commodities are identified by a lowercase slug, the rest by an uppercase ticker or pair.
_SLUG_CLASSES = ("crypto", "commodity")
DAYS_ENV = "ASSETFEED_DAYS"
DEFAULT_DAYS = 7
# The windows the API accepts. Which of them a key may ask for depends on the key.
DAY_CHOICES = (3, 7, 14, 30, 90, 180, 365)
CACHE_TTL_SECONDS = 60 * 60


@dataclass(frozen=True, slots=True)
class DailyAttention:
    date: str
    mentions: int | None
    sentiment: float | None


@dataclass(frozen=True, slots=True)
class AttentionReport:
    identifier: str
    asset_class: str
    name: str
    days: tuple[DailyAttention, ...]
    sentiment_note: str | None = None


class AssetFeedProvider:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = API_BASE_URL,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._clock = clock
        self._cache: dict[tuple[str, str, int], tuple[float, AttentionReport]] = {}

    async def daily(self, identifier: str, asset_class: str = "stock") -> AttentionReport:
        """The last days of mention counts and sentiment that AssetFeed has for one asset."""
        identifier = identifier.strip()
        identifier = identifier.lower() if asset_class in _SLUG_CLASSES else identifier.upper()
        key = (self._api_key or os.getenv(KEY_ENV) or "").strip()
        if not key:
            raise ProviderError(f"AssetFeed API key not set: {KEY_ENV} is empty.", f"Set it in your environment or .env: {INFO_URL}")

        days = _history_days()
        cached = self._cache.get((asset_class, identifier, days))
        if cached is not None and self._clock() - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]

        client = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            mentions_data = await self._chart(client, key, asset_class, identifier, "mentions", days)
            note = None
            try:
                index_data = await self._chart(client, key, asset_class, identifier, "index", days)
            except DataUnavailableError as exc:
                index_data, note = {"series": []}, str(exc)
        finally:
            if self._client is None:
                await client.aclose()

        mentions = _series(mentions_data)
        sentiment = _series(index_data)
        asset = mentions_data.get("asset")
        report = AttentionReport(
            identifier=identifier,
            asset_class=asset_class,
            name=str((asset or {}).get("name") or identifier),
            days=tuple(
                DailyAttention(
                    date=day,
                    mentions=None if mentions.get(day) is None else int(mentions[day]),
                    sentiment=sentiment.get(day),
                )
                for day in sorted(mentions.keys() | sentiment.keys())
            ),
            sentiment_note=note,
        )
        self._cache[(asset_class, identifier, days)] = (self._clock(), report)
        return report

    async def _chart(
        self, client: httpx.AsyncClient, key: str, asset_class: str, identifier: str, kind: str, days: int
    ) -> dict[str, Any]:
        try:
            response = await client.get(
                f"{self._base_url}/get_chart_data",
                params={"class": asset_class, "identifier": identifier, "kind": kind, "days": days},
                headers={"Authorization": f"Bearer {key}"},
            )
        except httpx.TimeoutException as exc:
            raise ProviderError("AssetFeed request timed out.") from exc
        except httpx.TransportError as exc:
            raise ProviderError(f"AssetFeed network error ({type(exc).__name__}).") from exc
        _raise_for_status(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("AssetFeed returned a response that is not JSON.") from exc
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("series"), list):
            raise ProviderError("AssetFeed returned an unexpected response shape.")
        return data


def _history_days() -> int:
    raw = (os.getenv(DAYS_ENV) or "").strip()
    if not raw:
        return DEFAULT_DAYS
    if raw.isdecimal() and int(raw) in DAY_CHOICES:
        return int(raw)
    raise ProviderError(f"{DAYS_ENV} must be one of {', '.join(map(str, DAY_CHOICES))}.")


def _series(data: dict[str, Any]) -> dict[str, float | None]:
    """{date: value}; a null value stays None, it is a day without data and not a zero."""
    series: dict[str, float | None] = {}
    for point in data["series"]:
        if not isinstance(point, dict) or not isinstance(point.get("date"), str):
            raise ProviderError("AssetFeed returned an unexpected response shape.")
        value = point.get("value")
        if value is not None and (isinstance(value, bool) or not isinstance(value, int | float)):
            raise ProviderError("AssetFeed returned an unexpected response shape.")
        series[point["date"]] = value
    return series


def _raise_for_status(response: httpx.Response) -> None:
    code = response.status_code
    if code < 400:
        return
    if code == 401:
        raise ProviderError("AssetFeed HTTP 401: the API key was refused.", f"Check {KEY_ENV}: {INFO_URL}")
    if code == 403:
        if _api_code(response) == "tier_restricted":
            raise ProviderError(f"AssetFeed HTTP 403: this key does not include that many days. Set {DAYS_ENV} to 7 or fewer.")
        raise ProviderError("AssetFeed HTTP 403: the key has no access to this data.")
    if code == 422:
        raise DataUnavailableError(_api_message(response) or "AssetFeed has no data for this asset.")
    if code == 429:
        raise RateLimitError("AssetFeed HTTP 429: this key has no requests left for now. Try again later.")
    if code >= 500:
        raise ProviderError(f"AssetFeed HTTP {code}: service unavailable.")
    raise ProviderError(f"AssetFeed HTTP {code}: request refused.")


def _api_code(response: httpx.Response) -> str:
    try:
        return str(response.json()["error"]["code"])
    except (ValueError, KeyError, TypeError):
        return ""


def _api_message(response: httpx.Response) -> str:
    """The API's own reason ({"error": {"message": ...}}), shortened."""
    try:
        body = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return str(message)[:200] if message else ""
