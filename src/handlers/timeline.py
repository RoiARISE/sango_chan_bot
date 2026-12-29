import asyncio
from collections import deque
import logging
import random
import re
from time import monotonic

from misskey import Misskey

from .. import clock, config
from ..services import openrouter
from ..stores.user_store import UserStore
from ..utils import Audience, reply_audience

logger = logging.getLogger(__name__)

# nobot 判定のキャッシュ有効期間（秒）
NOBOT_CACHE_TTL = 600.0

# 時報システム（responses.SIGNALS）の空白期間に合わせて 3:00〜7:59 は独り言を控える
MONOLOGUE_QUIET_START_HOUR = 3
MONOLOGUE_QUIET_END_HOUR = 8
MONOLOGUE_SNIPPET_MAX_CHARS = 200
MONOLOGUE_SNIPPET_MIN_CHARS = 5
MONOLOGUE_OUTPUT_MAX_CHARS = 280

# プロフィール中の #nobot ハッシュタグ（全角＃・大文字小文字も許容）
# MFM のハッシュタグは空白・改行と `.,!?'"#:/【】<>`、閉じ括弧で終端する。
# 日本語などはタグの一部になるため、#nobotです は #nobot とは別のタグになる。
# 開き括弧は対になる場合だけタグに含まれるので、保守的に終端扱いしない。
NOBOT_HASHTAG_RE = re.compile(
    r"(?<![A-Za-z0-9])[#＃]nobot(?=$|[\s.,!?'\"#:/【】<>\]\)」）])",
    re.IGNORECASE,
)

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_.-]+(?:@[A-Za-z0-9.-]+)?")
_URL_RE = re.compile(r"https?://\S+")
_WHITESPACE_RE = re.compile(r"\s+")


def _has_sensitive_file(note: dict) -> bool:
    files = note.get("files") or []
    return any(isinstance(f, dict) and bool(f.get("isSensitive")) for f in files)


def _sanitize_monologue_snippet(text: str) -> str:
    """タイムライン本文からメンション表記・URLを除き、匿名スニペットへ整形する。"""
    cleaned = _URL_RE.sub("", text)
    cleaned = _MENTION_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) < MONOLOGUE_SNIPPET_MIN_CHARS:
        return ""
    if len(cleaned) > MONOLOGUE_SNIPPET_MAX_CHARS:
        cleaned = cleaned[:MONOLOGUE_SNIPPET_MAX_CHARS]
    return cleaned


class TimelineHandler:
    def __init__(self, msk: Misskey, store: UserStore, my_id: str):
        self._msk = msk
        self._store = store
        self._my_id = my_id
        # user_id -> (判定時刻, nobot かどうか)
        self._nobot_cache: dict[str, tuple[float, bool]] = {}
        # (monotonic時刻, 投稿者ID[人数集計専用], 匿名化済みテキスト)
        self._topic_buffer: deque[tuple[float, str, str]] = deque(
            maxlen=config.TIMELINE_MONOLOGUE_BUFFER_SIZE
        )
        self._last_monologue_post_at: float | None = None
        self._last_monologue_eval_at: float | None = None
        self._monologue_lock = asyncio.Lock()

    async def _is_nobot(self, user: dict) -> bool:
        """プロフィールに #nobot ハッシュタグが含まれるユーザーかどうかを返す"""
        user_id = user["id"]
        cached = self._nobot_cache.get(user_id)
        if cached is not None:
            checked_at, is_nobot = cached
            if monotonic() - checked_at < NOBOT_CACHE_TTL:
                return is_nobot

        description = user.get("description")
        if description is None:
            try:
                profile = await asyncio.to_thread(self._msk.users_show, user_id=user_id)
            except Exception:
                # プロフィールを確認できない場合は、能動的な反応は控える。
                # 一時的な失敗をキャッシュせず、次回は再取得する。
                logger.warning(
                    "プロフィール取得に失敗したためタイムライン反応をスキップします: %s",
                    user.get("username"),
                    exc_info=True,
                )
                return True
            if isinstance(profile, dict):
                description = profile.get("description")

        is_nobot = NOBOT_HASHTAG_RE.search(description or "") is not None
        self._nobot_cache[user_id] = (monotonic(), is_nobot)
        return is_nobot

    async def handle(self, note: dict) -> None:
        """ホームタイムラインのノートに対する処理 (homeTimeline)"""
        if not note.get("text") or note.get("renoteId") or note["user"]["id"] == self._my_id:
            return

        text = note["text"]
        user = note["user"]
        user_id = user["id"]
        vis, forced_visible_ids = reply_audience(note)

        # メンション処理は MentionHandler が担当
        if self._my_id in note.get("mentions", []):
            return

        if "さんごちゃん" in text:
            if random.randint(1, 3) == 1:
                parts = text.split("さんごちゃん", 1)
                before = parts[0].strip()
                after = parts[1].strip()
                if before or after:
                    if await self._is_nobot(user):
                        logger.info(
                            "nobot指定のためタイムライン反応をスキップします: %s (%s)",
                            user.get("username"),
                            user_id,
                        )
                        return
                    name = self._store.get_display_name(user_id, user)
                    params = {
                        "text": f"呼んだ？ {name}さん",
                        "reply_id": note["id"],
                        "visibility": vis,
                    }
                    if forced_visible_ids is not None:
                        params["visible_user_ids"] = forced_visible_ids
                    await asyncio.to_thread(self._msk.notes_create, **params)
                    return

        await self._record_for_monologue(note)

    def _prune_topic_buffer(self, now: float) -> None:
        window = config.TIMELINE_MONOLOGUE_WINDOW_SECONDS
        while self._topic_buffer and (now - self._topic_buffer[0][0]) > window:
            self._topic_buffer.popleft()

    @staticmethod
    def _is_quiet_hour() -> bool:
        hour = clock.now().hour
        return MONOLOGUE_QUIET_START_HOUR <= hour < MONOLOGUE_QUIET_END_HOUR

    def _can_evaluate_monologue(self, now: float) -> bool:
        if not (config.LLM_ENABLE and config.TIMELINE_MONOLOGUE_ENABLE):
            return False
        if self._is_quiet_hour():
            return False

        self._prune_topic_buffer(now)
        if len(self._topic_buffer) < config.TIMELINE_MONOLOGUE_MIN_NOTES:
            return False

        authors = {author_id for _, author_id, _ in self._topic_buffer}
        if len(authors) < config.TIMELINE_MONOLOGUE_MIN_AUTHORS:
            return False

        if (
            self._last_monologue_post_at is not None
            and (now - self._last_monologue_post_at) < config.TIMELINE_MONOLOGUE_POST_COOLDOWN_SECONDS
        ):
            return False

        if (
            self._last_monologue_eval_at is not None
            and (now - self._last_monologue_eval_at) < config.TIMELINE_MONOLOGUE_EVAL_COOLDOWN_SECONDS
        ):
            return False

        return True

    async def _record_for_monologue(self, note: dict) -> None:
        """公開・非CW・非bot・非#nobot の単独ノートのみ匿名バッファへ追加し、条件を満たせば独り言を判定する。"""
        if not (config.LLM_ENABLE and config.TIMELINE_MONOLOGUE_ENABLE):
            return

        if (
            note.get("cw")
            or note.get("replyId")
            or note.get("renoteId")
            or note.get("mentions")
            or _has_sensitive_file(note)
        ):
            return

        user = note.get("user") or {}
        user_id = user.get("id")
        if not user_id or user_id == self._my_id or user.get("isBot"):
            return

        if not Audience.from_note(note, self._my_id).is_public:
            return

        snippet = _sanitize_monologue_snippet(note.get("text") or "")
        if not snippet:
            return

        if await self._is_nobot(user):
            return

        now = monotonic()
        self._prune_topic_buffer(now)
        self._topic_buffer.append((now, user_id, snippet))

        if self._can_evaluate_monologue(now):
            await self._maybe_post_monologue()

    async def _maybe_post_monologue(self) -> None:
        if self._monologue_lock.locked():
            return

        async with self._monologue_lock:
            now = monotonic()
            if not self._can_evaluate_monologue(now):
                return

            self._last_monologue_eval_at = now
            snippets = [text for _, _, text in self._topic_buffer]

            result = await openrouter.generate_timeline_monologue(snippets)
            if not result.get("should_post"):
                logger.debug(
                    "タイムライン独り言をスキップしました: reason=%s",
                    result.get("reason", ""),
                )
                return

            post_text = str(result.get("text") or "").strip()
            if not post_text:
                return
            if "@" in post_text:
                logger.warning("メンション誤爆防止のためタイムライン独り言の投稿を中止しました")
                return
            if len(post_text) > MONOLOGUE_OUTPUT_MAX_CHARS:
                post_text = post_text[:MONOLOGUE_OUTPUT_MAX_CHARS]

            try:
                await asyncio.to_thread(
                    self._msk.notes_create,
                    text=post_text,
                    visibility="public",
                )
            except Exception:
                logger.error("タイムライン独り言の投稿に失敗しました", exc_info=True)
                return

            self._topic_buffer.clear()
            self._last_monologue_post_at = monotonic()
            logger.info("タイムライン独り言を投稿しました: %s", post_text[:40])
