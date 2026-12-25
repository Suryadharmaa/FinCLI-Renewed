"""/mentions: daily mention counts and sentiment from AssetFeed, with mocked API responses."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import httpx
import pytest
from rich.console import Console

from fincli.app.cli.commands import CommandRegistry
from fincli.app.cli.router import CommandRouter
from fincli.app.providers.assetfeed_provider import AssetFeedProvider
from fincli.app.storage.config import ConfigManager
from fincli.app.storage.database import FinCLIDatabase
from fincli.app.utils.errors import DataUnavailableError, ProviderError, RateLimitError

# Seven days ending the day before yesterday, which is what a delayed series looks like.
LAST = date.today() - timedelta(days=2)
DAYS = [(LAST - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]
MENTIONS = [410, 388, 0, 120, 97, None, 455]
SENTIMENT = [52, 55, 61, None, 47, 49, 58]


def _series(kind: str, values: list, identifier: str = "AAPL", asset_class: str = "stock") -> dict:
    return {
        "success": True,
        "data": {
            "asset": {"class": asset_class, "identifier": identifier, "name": "Apple Inc."},
            "kind": kind,
            "days": 7,
            "series": [{"date": day, "value": value} for day, value in zip(DAYS, values, strict=True)],
        },
        "meta": None,
    }


def _provider(handler, **kwargs) -> AssetFeedProvider:
    kwargs.setdefault("api_key", "test-key")
    return AssetFeedProvider(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), **kwargs)


def _ok(request: httpx.Request) -> httpx.Response:
    kind = request.url.params["kind"]
    return httpx.Response(200, json=_series(kind, MENTIONS if kind == "mentions" else SENTIMENT))


def _render(renderable: object) -> str:
    console = Console(record=True, width=120)
    console.print(renderable)
    return console.export_text()


def _router(tmp_path, provider: AssetFeedProvider) -> CommandRouter:
    router = CommandRouter(config=ConfigManager(tmp_path / "config.json"), db=FinCLIDatabase(tmp_path / "fincli.db"))
    router._assetfeed = provider
    return router


def test_requests_seven_days_of_mentions_and_index_with_the_bearer_key(monkeypatch) -> None:
    monkeypatch.delenv("ASSETFEED_DAYS", raising=False)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(request)

    report = asyncio.run(_provider(handler).daily("aapl", "stock"))

    assert [r.url.path for r in seen] == ["/api/v2/get_chart_data"] * 2
    assert {r.url.params["kind"] for r in seen} == {"mentions", "index"}
    for request in seen:
        assert request.url.params["days"] == "7"
        assert request.url.params["class"] == "stock"
        assert request.url.params["identifier"] == "AAPL"
        assert request.headers["Authorization"] == "Bearer test-key"
    assert [day.date for day in report.days] == DAYS
    assert report.name == "Apple Inc."


def test_null_stays_missing_and_zero_stays_zero() -> None:
    report = asyncio.run(_provider(_ok).daily("AAPL", "stock"))

    assert report.days[2].mentions == 0
    assert report.days[5].mentions is None
    assert report.days[3].sentiment is None


def test_identifier_case_follows_the_asset_class() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["identifier"])
        return _ok(request)

    asyncio.run(_provider(handler).daily("Bitcoin", "crypto"))
    asyncio.run(_provider(handler).daily("eur-usd", "forex"))

    assert seen == ["bitcoin", "bitcoin", "EUR-USD", "EUR-USD"]


def test_answer_is_reused_within_the_cache_window() -> None:
    calls: list[int] = []
    now = [0.0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return _ok(request)

    provider = _provider(handler, clock=lambda: now[0])
    asyncio.run(provider.daily("AAPL", "stock"))
    asyncio.run(provider.daily("AAPL", "stock"))
    assert len(calls) == 2
    now[0] = 3601.0
    asyncio.run(provider.daily("AAPL", "stock"))
    assert len(calls) == 4


def test_mentions_are_shown_when_the_asset_has_no_index() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["kind"] == "index":
            return httpx.Response(422, json={"success": False, "error": {"message": "No index for this asset."}})
        return _ok(request)

    report = asyncio.run(_provider(handler).daily("AAPL", "stock"))

    assert report.days[0].mentions == 410
    assert all(day.sentiment is None for day in report.days)
    assert report.sentiment_note == "No index for this asset."


@pytest.mark.parametrize(
    ("status", "error", "text"),
    [
        (401, ProviderError, "key was refused"),
        (403, ProviderError, "no access"),
        (422, DataUnavailableError, "Unknown asset"),
        (429, RateLimitError, "no requests left"),
        (503, ProviderError, "unavailable"),
    ],
)
def test_api_errors_are_reported(status, error, text) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"success": False, "error": {"message": "Unknown asset"}})

    with pytest.raises(error, match=text):
        asyncio.run(_provider(handler).daily("AAPL", "stock"))


@pytest.mark.parametrize(
    ("status", "code", "text"),
    [
        (401, "invalid_api_key", "key was refused"),
        (403, "tier_restricted", "Set ASSETFEED_DAYS to 7 or fewer"),
        (429, "credits_exhausted", "no requests left for now"),
        (429, "insufficient_credits", "no requests left for now"),
        (429, "rate_limited", "no requests left for now"),
    ],
)
def test_key_and_quota_errors_say_what_happened(tmp_path, status, code, text) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"success": False, "error": {"code": code, "message": "server text"}})

    result = _router(tmp_path, _provider(handler)).route("/mentions AAPL")

    assert result.status == "error"
    assert text in " ".join(_render(result.renderable).replace("\u2502", " ").split())


def test_days_setting_changes_the_window(monkeypatch) -> None:
    monkeypatch.setenv("ASSETFEED_DAYS", "30")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["days"])
        return _ok(request)

    asyncio.run(_provider(handler).daily("AAPL", "stock"))

    assert seen == ["30", "30"]


@pytest.mark.parametrize("value", ["8", "a week", "-7"])
def test_days_setting_outside_the_api_windows_is_refused(monkeypatch, value) -> None:
    monkeypatch.setenv("ASSETFEED_DAYS", value)

    with pytest.raises(ProviderError, match="ASSETFEED_DAYS must be one of"):
        asyncio.run(_provider(_ok).daily("AAPL", "stock"))


@pytest.mark.parametrize(
    "payload",
    [[], {"success": False}, {"success": True, "data": {}}, {"success": True, "data": {"series": [1]}}],
)
def test_unexpected_shapes_are_errors(payload) -> None:
    with pytest.raises(ProviderError, match="unexpected response"):
        asyncio.run(_provider(lambda request: httpx.Response(200, json=payload)).daily("AAPL", "stock"))


def test_missing_key_stops_before_any_request(monkeypatch) -> None:
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request without a key")

    with pytest.raises(ProviderError, match="ASSETFEED_API_KEY"):
        asyncio.run(_provider(handler, api_key=None).daily("AAPL", "stock"))


def test_key_is_read_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("ASSETFEED_API_KEY", "env-key")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return _ok(request)

    asyncio.run(_provider(handler, api_key=None).daily("AAPL", "stock"))

    assert seen == ["Bearer env-key"] * 2


def test_mentions_command_shows_each_day(tmp_path) -> None:
    result = _router(tmp_path, _provider(_ok)).route("/mentions AAPL")
    text = _render(result.renderable)

    assert result.status != "error"
    for day in DAYS:
        assert day in text
    assert "Apple Inc." in text
    assert "410" in text
    assert f"Latest day returned: {LAST.isoformat()}" in text
    assert "not zero" in text
    rows = {day: next(line for line in text.splitlines() if day in line) for day in DAYS}
    assert [cell.strip() for cell in rows[DAYS[5]].split("│")[3:5]] == ["-", "49"]
    assert [cell.strip() for cell in rows[DAYS[3]].split("│")[3:5]] == ["120", "-"]


@pytest.mark.parametrize("command", ["/mentions", "/mentions AAPL bond", "/mentions AAPL stock extra"])
def test_mentions_command_rejects_bad_input(tmp_path, command) -> None:
    result = _router(tmp_path, _provider(_ok)).route(command)

    assert result.status == "error"
    assert "/mentions <identifier>" in _render(result.renderable)


def test_mentions_command_is_registered() -> None:
    assert "/mentions" in {spec.name for spec in CommandRegistry().all()}
