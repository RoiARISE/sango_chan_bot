"""外部 Web 検索 API（Tavily REST API）クライアントとコスト保護レートリミッタ。

LLM プロバイダに依存せず最新の外部情報を取得するための薄いサービス層。
将来別の検索プロバイダへ差し替える場合も、このモジュール内に閉じ込める。
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from time import monotonic

import httpx

from .. import clock, config

logger = logging.getLogger(__name__)

MAX_RESULT_TITLE_CHARS = 120
MAX_RESULT_CONTENT_CHARS = 300


@dataclass(frozen=True)
class SearchResult:
    title: str
    content: str
    url: str = ""


def _sanitize_mentions(text: str) -> str:
    return re.sub(r"@(?!\u200b)", "@\u200b", text)


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "…"


class WebSearchRateLimiter:
    """ユーザー別クールダウンと全体 1 日上限を管理するインメモリレートリミッタ。"""

    def __init__(
        self,
        *,
        cooldown_seconds: float | None = None,
        daily_limit: int | None = None,
    ) -> None:
        self._cooldown_seconds = cooldown_seconds
        self._daily_limit = daily_limit
        self._lock = asyncio.Lock()
        self._day: str = ""
        self._daily_count: int = 0
        self._last_used_by_user: dict[str, float] = {}

    def _reset_if_new_day(self) -> None:
        today = clock.today()
        if today != self._day:
            self._day = today
            self._daily_count = 0

    async def check(self, user_id: str, *, is_admin: bool = False) -> str | None:
        """制限に掛かる場合は理由コード（'cooldown' / 'daily_limit'）、許可なら None を返す。"""
        if is_admin:
            return None

        async with self._lock:
            self._reset_if_new_day()
            cooldown = (
                config.WEB_SEARCH_USER_COOLDOWN_SECONDS
                if self._cooldown_seconds is None
                else self._cooldown_seconds
            )
            last_used = self._last_used_by_user.get(user_id)
            if last_used is not None and (monotonic() - last_used) < cooldown:
                return "cooldown"

            limit = (
                config.WEB_SEARCH_DAILY_LIMIT
                if self._daily_limit is None
                else self._daily_limit
            )
            if self._daily_count >= limit:
                return "daily_limit"

            return None

    async def record_success(self, user_id: str, *, is_admin: bool = False) -> None:
        """検索 API 呼び出しが成功したときのみ消費を記録する。"""
        if is_admin:
            return

        async with self._lock:
            self._reset_if_new_day()
            self._daily_count += 1
            self._last_used_by_user[user_id] = monotonic()


async def search_web(
    query: str,
    *,
    max_results: int | None = None,
) -> list[SearchResult] | None:
    """Tavily REST API で Web 検索を実行する。失敗時は None を返す。"""
    if not config.WEB_SEARCH_ENABLE or not config.TAVILY_API_KEY:
        return None

    cleaned_query = query.strip()
    if not cleaned_query:
        return []

    limit = config.WEB_SEARCH_MAX_RESULTS if max_results is None else max_results
    headers = {
        "Authorization": f"Bearer {config.TAVILY_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "query": cleaned_query,
        "search_depth": "basic",
        "topic": "general",
        "max_results": limit,
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
    }

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(
                url=config.WEB_SEARCH_ENDPOINT,
                headers=headers,
                json=payload,
                timeout=config.WEB_SEARCH_TIMEOUT,
            )
        except httpx.TimeoutException:
            logger.error("Web検索タイムアウト: endpoint=%s", config.WEB_SEARCH_ENDPOINT)
            return None
        except httpx.RequestError as e:
            logger.error(
                "Web検索通信エラー: endpoint=%s, error=%s",
                config.WEB_SEARCH_ENDPOINT,
                type(e).__name__,
            )
            return None
        except Exception:
            logger.error("Web検索で予期せぬエラーが発生しました", exc_info=True)
            return None

    if not response.is_success:
        logger.error("Web検索エラーレスポンス: status=%s", response.status_code)
        return None

    try:
        body = response.json()
    except Exception:
        logger.error("Web検索レスポンスのJSONパースに失敗しました", exc_info=True)
        return None

    if not isinstance(body, dict):
        logger.error("Web検索レスポンスの形式が不正です")
        return None

    raw_results = body.get("results")
    if not isinstance(raw_results, list):
        logger.error("Web検索レスポンスに results リストがありません")
        return None

    parsed: list[SearchResult] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title and not content:
            continue
        parsed.append(SearchResult(title=title, content=content, url=url))
        if len(parsed) >= limit:
            break

    return parsed


def format_search_context(query: str, results: list[SearchResult]) -> str:
    """検索結果を URL 非含有の安全な単発コンテキスト文字列に整形する。"""
    safe_query = _sanitize_mentions(query.strip())
    if not results:
        return (
            f"検索クエリ: {safe_query}\n"
            "結果: 該当する情報が見つかりませんでした。"
            "無理に推測せず、調べてみたけれどよくわからなかった旨をさんごらしく素直に伝えてください。"
        )

    lines = [f"検索クエリ: {safe_query}", "検索結果（抜粋・URL省略）:"]
    for idx, item in enumerate(results[: config.WEB_SEARCH_MAX_RESULTS], start=1):
        title = _sanitize_mentions(_truncate(item.title, MAX_RESULT_TITLE_CHARS)) if item.title else "（無題）"
        content = _sanitize_mentions(_truncate(item.content, MAX_RESULT_CONTENT_CHARS)) if item.content else ""
        if content:
            lines.append(f"{idx}. {title}: {content}")
        else:
            lines.append(f"{idx}. {title}")

    return "\n".join(lines)
