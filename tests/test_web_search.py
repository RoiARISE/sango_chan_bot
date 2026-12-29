"""Unit tests for ``src.services.web_search``."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from unittest import mock

import httpx
import pytest

from src.services import web_search


class FakeResponse:
    def __init__(self, *, status: int = 200, body=None, json_error: bool = False):
        self.status_code = status
        self._body = body
        self._json_error = json_error

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self):
        if self._json_error:
            raise ValueError("invalid json")
        return self._body


class FakeAsyncClient:
    instances: list["FakeAsyncClient"] = []

    def __init__(self, *, response: FakeResponse | None = None, error: Exception | None = None):
        self._response = response
        self._error = error
        self.request: dict | None = None
        FakeAsyncClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, **kwargs):
        self.request = kwargs
        if self._error is not None:
            raise self._error
        return self._response


@contextmanager
def install_client(*, response: FakeResponse | None = None, error: Exception | None = None):
    FakeAsyncClient.instances.clear()

    def factory(*args, **kwargs):
        return FakeAsyncClient(response=response, error=error)

    with mock.patch.object(web_search.httpx, "AsyncClient", side_effect=factory):
        yield


async def test_search_web_returns_none_when_disabled_or_missing_key(monkeypatch):
    monkeypatch.setattr(web_search.config, "WEB_SEARCH_ENABLE", False)
    monkeypatch.setattr(web_search.config, "TAVILY_API_KEY", "tvly-secret")
    assert await web_search.search_web("Misskey") is None

    monkeypatch.setattr(web_search.config, "WEB_SEARCH_ENABLE", True)
    monkeypatch.setattr(web_search.config, "TAVILY_API_KEY", "")
    assert await web_search.search_web("Misskey") is None


async def test_search_web_sends_tavily_request_and_parses_results(monkeypatch):
    monkeypatch.setattr(web_search.config, "WEB_SEARCH_ENABLE", True)
    monkeypatch.setattr(web_search.config, "TAVILY_API_KEY", "tvly-test-key")
    monkeypatch.setattr(web_search.config, "WEB_SEARCH_ENDPOINT", "https://api.tavily.com/search")
    monkeypatch.setattr(web_search.config, "WEB_SEARCH_TIMEOUT", 12.0)

    body = {
        "results": [
            {
                "title": "Misskey公式",
                "content": "オープンソースSNS",
                "url": "https://misskey.example/1",
                "published_date": "2026-12-28",
            },
            {"title": "", "content": ""},  # skipped
            {"title": "解説記事", "content": "仕組みの説明", "url": "https://misskey.example/2"},
            {"title": "3件目", "content": "上限で切られる", "url": "https://misskey.example/3"},
        ]
    }

    with install_client(response=FakeResponse(body=body)):
        results = await web_search.search_web(
            "  Misskey  ",
            max_results=2,
            time_range="month",
            topic="news",
        )

    assert results == [
        web_search.SearchResult(
            title="Misskey公式",
            content="オープンソースSNS",
            url="https://misskey.example/1",
            published_date="2026-12-28",
        ),
        web_search.SearchResult(title="解説記事", content="仕組みの説明", url="https://misskey.example/2"),
    ]
    req = FakeAsyncClient.instances[0].request
    assert req["url"] == "https://api.tavily.com/search"
    assert req["headers"] == {
        "Authorization": "Bearer tvly-test-key",
        "Content-Type": "application/json",
    }
    assert req["json"] == {
        "query": "Misskey",
        "search_depth": "basic",
        "topic": "news",
        "max_results": 2,
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
        "time_range": "month",
    }
    assert req["timeout"] == 12.0

    # 不正な time_range / topic は安全なデフォルトへ正規化される
    with install_client(response=FakeResponse(body={"results": []})):
        await web_search.search_web("Misskey", time_range="century", topic="invalid")
    normalized_payload = FakeAsyncClient.instances[0].request["json"]
    assert normalized_payload["topic"] == "general"
    assert "time_range" not in normalized_payload


@pytest.mark.parametrize(
    "kwargs",
    [
        {"error": httpx.TimeoutException("timeout")},
        {"error": httpx.ConnectError("connect failed")},
        {"response": FakeResponse(status=500, body={"error": "server"})},
        {"response": FakeResponse(status=200, json_error=True)},
        {"response": FakeResponse(status=200, body={"results": "not-a-list"})},
    ],
)
async def test_search_web_returns_none_on_errors_without_leaking_api_key(
    monkeypatch, caplog, kwargs
):
    secret_key = "tvly-super-secret-value"
    monkeypatch.setattr(web_search.config, "WEB_SEARCH_ENABLE", True)
    monkeypatch.setattr(web_search.config, "TAVILY_API_KEY", secret_key)

    with caplog.at_level(logging.ERROR), install_client(**kwargs):
        result = await web_search.search_web("Misskey")

    assert result is None
    assert secret_key not in caplog.text


def test_format_search_context_omits_urls_sanitizes_mentions_and_truncates():
    long_content = "あ" * 260
    results = [
        web_search.SearchResult(
            title="記事 @author",
            content=f"内容 @someone {long_content}",
            url="https://secret-url.example/path",
            published_date="2026-12-28",
        )
    ]

    formatted = web_search.format_search_context(
        "テスト @query", results, time_range="week", topic="news"
    )

    assert "テスト @\u200bquery (topic=news, time_range=week)" in formatted
    assert "[公開日: 2026-12-28]" in formatted
    assert "記事 @\u200bauthor" in formatted
    assert "@\u200bsomeone" in formatted
    assert "https://secret-url.example/path" not in formatted
    assert "…" in formatted
    assert web_search.config.WEB_SEARCH_MAX_RESULTS == 3


def test_format_search_context_handles_empty_results():
    formatted = web_search.format_search_context("珍しい言葉", [])
    assert "珍しい言葉" in formatted
    assert "見つかりませんでした" in formatted


async def test_rate_limiter_enforces_cooldown_daily_limit_reset_and_admin_bypass(monkeypatch):
    current_day = "2026-12-29"
    current_time = 100.0
    monkeypatch.setattr(web_search.clock, "today", lambda: current_day)
    monkeypatch.setattr(web_search, "monotonic", lambda: current_time)

    limiter = web_search.WebSearchRateLimiter(cooldown_seconds=60.0, daily_limit=2)

    assert await limiter.check("u1") is None
    await limiter.record_success("u1")

    # 同一ユーザーは60秒未満でクールダウン
    current_time = 130.0
    assert await limiter.check("u1") == "cooldown"

    # 別ユーザーは利用可能だが、2回成功すると全体日次上限に到達
    assert await limiter.check("u2") is None
    await limiter.record_success("u2")

    current_time = 200.0
    assert await limiter.check("u1") == "daily_limit"
    assert await limiter.check("u3") == "daily_limit"

    # 管理者はクールダウンも日次上限もバイパス
    assert await limiter.check("admin", is_admin=True) is None
    await limiter.record_success("admin", is_admin=True)

    # 日付が変わると日次上限がリセット
    current_day = "2026-12-30"
    assert await limiter.check("u3") is None


async def test_rate_limiter_request_scoped_cooldown_allows_multi_step_followups(monkeypatch):
    current_day = "2026-12-29"
    current_time = 500.0
    monkeypatch.setattr(web_search.clock, "today", lambda: current_day)
    monkeypatch.setattr(web_search, "monotonic", lambda: current_time)

    limiter = web_search.WebSearchRateLimiter(cooldown_seconds=60.0, daily_limit=3)

    # 1リクエスト内で3回連続 record_api_call しても cooldown はまだ掛からない
    assert await limiter.check_cooldown("u1") is False
    for _ in range(3):
        assert await limiter.check_daily_limit() is False
        await limiter.record_api_call()
    assert await limiter.check_daily_limit() is True
    assert await limiter.check_cooldown("u1") is False

    # リクエスト終了時にクールダウンを記録すると次リクエストはクールダウンで止まる
    await limiter.record_user_cooldown("u1")
    current_time = 520.0
    assert await limiter.check_cooldown("u1") is True
    current_time = 561.0
    assert await limiter.check_cooldown("u1") is False
