import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta
import logging
import random
import re
from time import monotonic
from typing import Awaitable, Callable, cast

from misskey import Misskey

from .. import clock, config, intents, responses, utils
from ..services import emoji_catalog as emoji_catalog_mod
from ..services import image_utils, llm, openrouter, speedtest, web_search
from ..services.note_poster import NotePoster
from ..stores.user_store import UserStore
from ..utils import create_mention_string

logger = logging.getLogger(__name__)

# リプライ元の会話ツリーを遡る最大件数と1件あたりの最大文字数
MAX_REPLY_CONTEXT_DEPTH = 5
MAX_REPLY_CONTEXT_CHARS_PER_NOTE = 300
MAX_TRACKED_REPLY_THREADS = 500
NOBOT_CACHE_TTL = 600.0

# FF内ユーザー紹介のコンテキスト上限・安全定数
MAX_USER_INTRO_QUERY_LENGTH = 40
MAX_USER_INTRO_BIO_CHARS = 500
MAX_USER_INTRO_DESC_CHARS = 500
MAX_USER_INTRO_PINNED_NOTES = 3
MAX_USER_INTRO_PINNED_NOTE_CHARS = 250

_MENTION_TOKEN_RE = re.compile(r"@([A-Za-z0-9_]+)(?:@([A-Za-z0-9.-]+))?")
_USER_INTRO_SELF_TERMS = frozenset({
    "わたし", "私", "あたし", "おれ", "俺", "ぼく", "僕", "自分",
})
_USER_INTRO_EXCLUDED_TERMS = frozenset({
    "さんご", "さんごちゃん", "あなた", "きみ", "君", "お前", "おまえ",
    "これ", "それ", "あれ", "ここ", "そこ", "あそこ",
    "今日", "明日", "昨日", "天気", "機能", "できること",
    "何", "なに", "なん", "だれ", "誰",
})
_USER_INTRO_HONORIFICS = ("さん", "ちゃん", "くん", "氏", "殿", "様")
_USER_INTRO_PATTERNS = (
    (
        re.compile(
            r"(?:^|[\s、。！？!?])(?P<target>[^\s、。！？!?]+(?:[ \t]+[^\s、。！？!?]+)?)"
            r"\s*(?:って|とは)\s*(?:どんな人|どういう人|だれ|誰|何者)"
        ),
        True,
    ),
    (
        re.compile(
            r"(?:^|[\s、。！？!?])(?P<target>[^\s、。！？!?]+(?:[ \t]+[^\s、。！？!?]+)?)"
            r"\s*(?:のこと|について)\s*(?:教えて|おしえて|知ってる|しってる|紹介して)"
        ),
        False,
    ),
    (
        re.compile(
            r"(?:^|[\s、。！？!?])(?P<target>[^\s、。！？!?]+(?:[ \t]+[^\s、。！？!?]+)?)"
            r"\s*(?:を紹介して|って知ってる)"
        ),
        False,
    ),
)
_USER_INTRO_NOT_FOUND_CONTEXT = (
    "状態: 対象ユーザーは紹介できません（知らない相手として扱ってください）。\n"
    "フォロー関係や設定などの理由は一切推測・言及せず、"
    "「その人のことはよく知らないんだ」「あんまり知らないかも……」のようにさんごらしく素直に返してください。"
)
_USER_INTRO_AMBIGUOUS_CONTEXT = (
    "状態: 同じ名前の候補が複数人いるため特定できませんでした。\n"
    "誰のことか「@」付きのユーザーIDなどで教えてほしい旨をさんごらしく返してください。"
)

# Web検索の起動パターンとフォールバック文言
_WEB_SEARCH_COMMAND_PATTERNS = (
    re.compile(r"^(?:検索\s*[:：]|/search(?=\s|$)|search\s*[:：])\s*(?P<query>.*)$", re.IGNORECASE | re.DOTALL),
    re.compile(r"^検索\s+(?P<query>.+)$", re.DOTALL),
    re.compile(r"^(?P<query>.+?)\s+検索[\s？?！!。]*$", re.DOTALL),
)
_WEB_SEARCH_NATURAL_PATTERNS = (
    re.compile(
        r"^(?:ねえ|ねぇ|あの|ちょっと)?[\s、。]*(?P<query>.+?)\s*(?:について|のことを|を|って)\s*"
        r"(?:調べて|しらべて|検索して|ググって|ぐぐって)(?:ほしい|欲しい|くれ|ください|みて|くれる|もらえる|ね|よ)?[\s？?！!。]*$"
    ),
    re.compile(
        r"^(?:ねえ|ねぇ|あの|ちょっと)?[\s、。]*(?P<query>.+?)\s*"
        r"(?:調べて|しらべて|検索して|ググって|ぐぐって)(?:ほしい|欲しい|くれ|ください|みて|くれる|もらえる|ね|よ)?[\s？?！!。]*$"
    ),
)
_WEB_SEARCH_IGNORED_QUERIES = frozenset({
    "これ", "それ", "あれ", "さっきの", "ここ", "そこ", "あそこ", "どれ", "なに", "何",
})
_WEB_SEARCH_EMPTY_QUERY_REPLY = "なにを調べればいいのかな……？"
_WEB_SEARCH_COOLDOWN_REPLY = "さっき調べたばかりだから、もう少し時間をおいてね……"
_WEB_SEARCH_DAILY_LIMIT_REPLY = "今日はたくさん調べ物したから、また明日にしてほしいな……"
_WEB_SEARCH_ERROR_REPLY = "ごめんね、今うまく調べられなかったみたい……少し経ってから試してみて？"

# コマンド誤爆を防ぐためのアンカー付き正規表現（メンション除去後の本文に対して判定）
_FOLLOW_COMMAND_RE = re.compile(r"^フォローして(?:ください|ほしい|欲しい|ね|よ)?[\s？?！!。、…]*$")
_UNFOLLOW_COMMAND_RE = re.compile(r"^フォロー解除して(?:ください|ほしい|欲しい|ね|よ)?[\s？?！!。、…]*$")
_CLEANUP_COMMAND_RE = re.compile(r"^クリーンアップ[\s？?！!。、…]*$")
_EMOJI_CATS_COMMAND_RE = re.compile(r"^絵文字カテゴリ一覧[\s？?！!。、…]*$")
_EMOJI_SYNC_COMMAND_RE = re.compile(r"^絵文字同期[\s？?！!。、…]*$")
_EMOJI_SCAN_COMMAND_RE = re.compile(r"^絵文字スキャン(?:\s+.*)?$")
_NICKNAME_SET_RE = re.compile(
    r"(?:と呼んで|って呼んで)(?=(?:ください|ほしい|欲しい|ね|よ|！|!|。|、|\s|$))"
)
_NICKNAME_CLEAR_RE = re.compile(
    r"^(?:呼び名を忘れて|あだ名を消して)(?:ください|ほしい|欲しい|ね|よ)?[\s？?！!。、…]*$"
)
_TODO_COMMAND_RE = re.compile(r"^todo(?:\s*[:：]|\s|$)", re.IGNORECASE)
_TODO_DONE_KEYWORDS = ("やった", "終わった", "おわった", "完了", "できた")
_TODO_QUIET_START_HOUR = 3
_TODO_QUIET_END_HOUR = 8
_URL_RE = re.compile(r"https?://\S+")
_DICE_RE = re.compile(r"(?<![A-Za-z0-9_])(\d+)d(\d+)(?![A-Za-z0-9_])")


def _compute_todo_delay(now: datetime | None = None, raw_delay: int | None = None) -> int:
    """Todo リマインダーの待機秒数を計算し、3:00〜7:59 の深夜帯は 8:00 以降へ繰り延べる。"""
    delay = random.randint(600, 43200) if raw_delay is None else raw_delay
    current = clock.now() if now is None else now
    target = current + timedelta(seconds=delay)
    if _TODO_QUIET_START_HOUR <= target.hour < _TODO_QUIET_END_HOUR:
        jitter = random.randint(0, 900)
        shifted = target.replace(
            hour=_TODO_QUIET_END_HOUR, minute=0, second=0, microsecond=0
        ) + timedelta(seconds=jitter)
        return max(60, int((shifted - current).total_seconds()))
    return delay


def _sanitize_mentions(text: str) -> str:
    """返信や参考テキストに含まれる @ を無害化し、意図しないメンション通知を防ぐ。"""
    return re.sub(r"@(?!\u200b)", "@\u200b", text)


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "…"


import misskey.exceptions

# MisskeyAPIException が詳細なエラー情報(info等)を出力できるように拡張
if not hasattr(misskey.exceptions.MisskeyAPIException, "_patched"):
    _orig_init = misskey.exceptions.MisskeyAPIException.__init__

    def _patched_init(self, response_dict: dict):
        _orig_init(self, response_dict)
        self.raw_error = response_dict.get("error", {})

    misskey.exceptions.MisskeyAPIException.__init__ = _patched_init
    misskey.exceptions.MisskeyAPIException.__str__ = lambda self: (
        f"{self.code}({self.id}): {self.message} "
        f"[詳細: {getattr(self, 'raw_error', {}).get('info', {})}]"
    )
    misskey.exceptions.MisskeyAPIException._patched = True


class MentionHandler:
    def __init__(
        self,
        msk: Misskey,
        store: UserStore,
        admin_id: str | None,
        cleanup_callback: Callable[[], Awaitable[tuple[int, int]]] | None = None,
        my_username: str | None = None,
        emoji_catalog: emoji_catalog_mod.EmojiCatalog | None = None,
    ):
        self._msk = msk
        self._store = store
        self._admin_id = admin_id
        self._cleanup_callback = cleanup_callback
        self._my_username = (my_username or "").lstrip("@").strip().lower()
        self._note_poster = NotePoster(msk, my_id=getattr(store, "_my_id", None))
        self._emoji_catalog = (
            emoji_catalog if emoji_catalog is not None else emoji_catalog_mod.EmojiCatalog()
        )
        self._emoji_scan_lock = asyncio.Lock()
        self._todo_stop_events: dict[str, asyncio.Event] = {}
        # 同時実行数の確認と登録を競合させない
        self._todo_lock = asyncio.Lock()
        # user_id -> (判定時刻, nobot かどうか)
        self._nobot_cache: dict[str, tuple[float, bool]] = {}
        # bot が送信した返信ノートID -> 会話スレッドID の逆引き（LRU）
        self._reply_note_to_thread: OrderedDict[str, str] = OrderedDict()
        # Web検索コスト保護用のレートリミッタ
        self._web_search_limiter = web_search.WebSearchRateLimiter()

    def _remember_thread_note(self, note_id: str | None, thread_id: str | None) -> None:
        """送信した返信ノートIDをスレッドIDへ紐付けて記録する（LRU上限付き）。"""
        if not note_id or not thread_id:
            return
        self._reply_note_to_thread[note_id] = thread_id
        self._reply_note_to_thread.move_to_end(note_id)
        while len(self._reply_note_to_thread) > MAX_TRACKED_REPLY_THREADS:
            self._reply_note_to_thread.popitem(last=False)

    def _get_reply_kwargs(self, note: dict, text: str, **kwargs) -> dict:
        return self._note_poster.build_reply_params(note, text, **kwargs)

    async def _send_reply(self, note: dict, text: str, **kwargs) -> dict:
        return await self._note_poster.reply(note, text, **kwargs)

    async def handle(self, note: dict) -> None:
        """メンションを受け取ったときの処理"""
        text = note.get("text") or ""
        cleaned_text = utils.strip_mentions_and_llm_tag(text)

        if _FOLLOW_COMMAND_RE.fullmatch(cleaned_text):
            await self._handle_follow_request(note)
            return
        elif _UNFOLLOW_COMMAND_RE.fullmatch(cleaned_text):
            await self._handle_unfollow_request(note)
            return
        elif _CLEANUP_COMMAND_RE.fullmatch(cleaned_text):
            await self._handle_cleanup_command(note)
            return
        elif _EMOJI_CATS_COMMAND_RE.fullmatch(cleaned_text):
            await self._handle_emoji_categories_command(note)
            return
        elif _EMOJI_SYNC_COMMAND_RE.fullmatch(cleaned_text):
            await self._handle_emoji_sync_command(note)
            return
        elif _EMOJI_SCAN_COMMAND_RE.fullmatch(cleaned_text):
            await self._handle_emoji_scan_command(note)
            return

        user = note["user"]
        user_id = user["id"]

        # 管理者以外のユーザーに対してFF関係（相互フォロー）をチェック
        if user_id != self._admin_id:
            try:
                relation = await asyncio.to_thread(self._msk.users_show, user_id=user_id)
                relation = cast(dict, relation)
                is_mutual = relation.get("isFollowing") and relation.get("isFollowed")
                if not is_mutual:
                    logger.info("FF外からのメンションのため反応しません: %s (%s)", user.get("username"), user_id)
                    return
            except Exception:
                logger.error("ユーザー関係性の取得に失敗したため処理を中断します: %s", user_id, exc_info=True)
                return

        # 表示名キャッシュを最新化（既存レコードがある場合のみ更新）
        if user.get("name"):
            self._store.update_display_name(user_id, str(user["name"]))

        # Todoリマインダー完了チェック（「やった」「終わった」「完了」等の返信で停止）
        reply_id = note.get("replyId")
        if (
            reply_id
            and reply_id in self._todo_stop_events
            and any(kw in cleaned_text for kw in _TODO_DONE_KEYWORDS)
        ):
            stop_event = self._todo_stop_events[reply_id]
            # リマインダーを止められるのは、Todoを作成した本人だけ
            if getattr(stop_event, "owner_id", None) == user_id:
                stop_event.set()
                await self._send_reply(note, text="終わらせたんだね、お疲れさま")
            return

        direct_images, direct_sensitive = self._extract_images_from_note(note)
        dice_text = _URL_RE.sub("", cleaned_text).lower()
        intent = intents.find_intent(text)

        if _NICKNAME_SET_RE.search(cleaned_text):
            await self._handle_nickname_set(note)
        elif _NICKNAME_CLEAR_RE.fullmatch(cleaned_text):
            await self._handle_nickname_clear(note)
        elif "回線速度" in cleaned_text and "計測" in cleaned_text:
            await self._handle_speedtest(note)
        elif _TODO_COMMAND_RE.match(cleaned_text):
            await self._handle_todo(note)
        elif "何が好き？" in cleaned_text and note.get("replyId") is not None:
            await asyncio.sleep(1)
            await self._send_reply(note, text="チョココーヒー よりもあ・な・た♪")
            await asyncio.sleep(10)
            await self._note_poster.standalone("さっきのなに……？")
        elif _DICE_RE.search(dice_text):
            await self._handle_dice(note)
        elif intent is not None:
            await self._handle_intent(note, intent, direct_images, direct_sensitive)
        elif cleaned_text or direct_images:
            await self._handle_llm(note, direct_images=direct_images, direct_sensitive=direct_sensitive)
        else:
            await self._handle_dice(note)

    async def _handle_follow_request(self, note: dict) -> None:
        user = note["user"]
        user_id = user["id"]
        try:
            relation = await asyncio.to_thread(self._msk.users_show, user_id=user_id)
            relation = cast(dict, relation)
        except Exception:
            logger.error("Error fetching user relation", exc_info=True)
            await self._note_poster.reply(
                note,
                text="ごめんね、今ちょっと調子が悪いみたい……",
            )
            return

        if not relation.get("isFollowed"):
            await self._note_poster.reply(
                note,
                text="……だれ？",
            )
            return

        if relation.get("isFollowing"):
            name = self._store.get_display_name(user_id, user)
            await self._note_poster.reply(
                note,
                text=f"{name}さん、もうフォローしてるよー",
            )
            return

        try:
            await asyncio.to_thread(self._msk.following_create, user_id=user_id)
            self._store.ensure_user(user_id, user.get("username", ""), user.get("name") or "")
            logger.info("JSONに %s さんを登録しました", user.get("username"))

            name = self._store.get_display_name(user_id, user)
            mention = create_mention_string(user)
            await self._note_poster.reply(
                note,
                text=f"{mention} フォローバックしたよ、{name}さん。これからよろしくね",
            )
            logger.info("%s さんをフォローしました", name)
        except Exception:
            logger.error("フォロー作成エラー", exc_info=True)
            await self._note_poster.reply(
                note,
                text="フォローしようとしたけど、うまくいかなかったみたい……",
            )

    async def _handle_unfollow_request(self, note: dict) -> None:
        user = note["user"]
        user_id = user["id"]
        try:
            relation = await asyncio.to_thread(self._msk.users_show, user_id=user_id)
            relation = cast(dict, relation)
        except Exception:
            logger.error("Error fetching user relation", exc_info=True)
            await self._note_poster.reply(
                note,
                text="ごめんね、今ちょっと調子が悪いみたい……",
            )
            return

        if relation.get("isFollowing"):
            mention = create_mention_string(user)
            await self._note_poster.reply(
                note,
                text=f"{mention} さよなら、になっちゃうのかな……",
            )
            await asyncio.sleep(10)
            try:
                await asyncio.to_thread(self._msk.following_delete, user_id=user_id)
                logger.info("%s さんのフォローを解除しました", user.get("username"))
                self._store.remove_user(user_id)
                logger.info("%s さんの情報をデータベースから削除しました", user.get("username"))
            except Exception:
                logger.error("フォロー解除またはデータ削除エラー", exc_info=True)
                await self._note_poster.reply(
                    note,
                    text="フォロー解除しようとしたけど、うまくいかなかったみたい……",
                )
        else:
            mention = create_mention_string(user)
            await self._note_poster.reply(
                note,
                text=f"{mention} もともとフォローしてないよー",
            )

    async def _handle_cleanup_command(self, note: dict) -> None:
        user = note["user"]
        user_id = user["id"]

        if user_id != self._admin_id:
            await self._note_poster.reply(
                note,
                text="この機能は使える人が限られてるんだ。ゴメンね",
            )
            return

        await self._note_poster.reply(
            note,
            text="関係性のクリーンアップを確認するから、少し待っててね……",
        )

        if self._cleanup_callback:
            try:
                checked_count, removed_count = await self._cleanup_callback()
                await self._note_poster.reply(
                    note,
                    text=f"終わったよー\n検証対象: {checked_count}人\n削除/解除対象: {removed_count}人",
                )
            except Exception:
                logger.error("手動クリーンアップ実行エラー", exc_info=True)
                await self._note_poster.reply(
                    note,
                    text="ごめん、クリーンアップ中にエラーが発生しちゃったみたい……",
                )
        else:
            await self._note_poster.reply(
                note,
                text="クリーンアップ機能が正しく設定されていないみたいだよ",
            )

    async def _handle_emoji_categories_command(self, note: dict) -> None:
        if note["user"]["id"] != self._admin_id:
            await self._note_poster.reply(
                note,
                text="この機能は使える人が限られてるんだ。ゴメンね",
            )
            return

        if not config.CUSTOM_EMOJI_ENABLE:
            await self._note_poster.reply(
                note,
                text="カスタム絵文字機能はいま無効になってるみたいだよ",
            )
            return

        ok = await self._emoji_catalog.refresh()
        self._emoji_catalog.load_descriptions()
        if not ok and self._emoji_catalog.emoji_count == 0:
            await self._note_poster.reply(
                note,
                text="ごめんね、カスタム絵文字一覧の取得に失敗しちゃったみたい……",
            )
            return

        counts = self._emoji_catalog.category_counts()
        palette_count = len(self._emoji_catalog.get_palette_emojis())
        lines = [
            f"自鯖のカスタム絵文字は合計 {self._emoji_catalog.emoji_count}件だよ"
            f"（リアクションパレット: {palette_count}件 / 説明登録済み: {self._emoji_catalog.description_count}件）",
            "",
        ]
        for cat, cnt in counts[:30]:
            lines.append(f"・{cat}: {cnt}件")
        if len(counts) > 30:
            lines.append(f"……ほか {len(counts) - 30} カテゴリ")

        await self._note_poster.reply(note, text="\n".join(lines))

    async def _handle_emoji_sync_command(self, note: dict) -> None:
        if note["user"]["id"] != self._admin_id:
            await self._note_poster.reply(
                note,
                text="この機能は使える人が限られてるんだ。ゴメンね",
            )
            return

        if not config.CUSTOM_EMOJI_ENABLE:
            await self._note_poster.reply(
                note,
                text="カスタム絵文字機能はいま無効になってるみたいだよ",
            )
            return

        ok = await self._emoji_catalog.refresh()
        self._emoji_catalog.load_descriptions()
        if not ok:
            await self._note_poster.reply(
                note,
                text="ごめんね、カスタム絵文字の同期に失敗しちゃったみたい……",
            )
            return

        sensitive_pruned, missing_pruned = self._emoji_catalog.prune_stale_descriptions(
            remove_missing=ok
        )
        if sensitive_pruned > 0 or missing_pruned > 0:
            try:
                self._emoji_catalog.save_descriptions()
            except Exception:
                logger.warning("不要エントリ除外後の辞書保存に失敗しました", exc_info=True)

        palette_count = len(self._emoji_catalog.get_palette_emojis())
        extra_parts: list[str] = []
        if sensitive_pruned > 0:
            extra_parts.append(f" / センシティブ辞書削除: {sensitive_pruned}件")
        if missing_pruned > 0:
            extra_parts.append(f" / 削除済み絵文字整理: {missing_pruned}件")
        await self._note_poster.reply(
            note,
            text=(
                f"カスタム絵文字を同期したよ！\n"
                f"自鯖登録: {self._emoji_catalog.emoji_count}件 / "
                f"パレット対象: {palette_count}件 / "
                f"説明登録済み: {self._emoji_catalog.description_count}件{''.join(extra_parts)}"
            ),
        )

    async def _handle_emoji_scan_command(self, note: dict) -> None:
        if note["user"]["id"] != self._admin_id:
            await self._note_poster.reply(
                note,
                text="この機能は使える人が限られてるんだ。ゴメンね",
            )
            return

        if not config.CUSTOM_EMOJI_ENABLE:
            await self._note_poster.reply(
                note,
                text="カスタム絵文字機能はいま無効になってるみたいだよ",
            )
            return

        if not config.LLM_ENABLE:
            await self._note_poster.reply(
                note,
                text="LLM機能が無効だから絵文字のスキャンはできないみたいだよ",
            )
            return

        if self._emoji_scan_lock.locked():
            await self._note_poster.reply(
                note,
                text="いま絵文字を確認中だから、少し待っててね……",
            )
            return

        raw_text = note.get("text") or ""
        scan_animated = ("アニメ" in raw_text) or ("動画" in raw_text)
        scan_all = ("全件" in raw_text) or scan_animated
        force = ("強制" in raw_text) or scan_animated

        async with self._emoji_scan_lock:
            if scan_animated:
                start_msg = "了解、アニメーション絵文字を探してコマ送りで覚え直すから少し待っててね……"
            elif scan_all:
                start_msg = "了解、自鯖のカスタム絵文字を全件まとめて見て覚えるから少し待っててね……"
            else:
                start_msg = "了解、カスタム絵文字を見て覚えるから少し待っててね……"
            await self._note_poster.reply(note, text=start_msg)
            refresh_ok = await self._emoji_catalog.refresh()
            self._emoji_catalog.load_descriptions()
            pruned_sensitive, pruned_missing = self._emoji_catalog.prune_stale_descriptions(
                remove_missing=refresh_ok
            )
            if pruned_sensitive > 0 or pruned_missing > 0:
                try:
                    self._emoji_catalog.save_descriptions()
                except Exception:
                    logger.warning("不要エントリ除外後の辞書保存に失敗しました", exc_info=True)

            targets = (
                self._emoji_catalog.get_all_emojis(include_sensitive=True)
                if scan_all
                else self._emoji_catalog.get_palette_emojis()
            )
            if not targets:
                await self._note_poster.reply(
                    note,
                    text=(
                        "スキャン対象の絵文字が見つからなかったよ。"
                        "「絵文字スキャン 全件」を試すか、CUSTOM_EMOJI_CATEGORIES / CUSTOM_EMOJI_ALLOWLIST を設定してみてね"
                    ),
                )
                return

            learned = 0
            skipped = 0
            sensitive_skipped = 0
            failed = 0
            candidates_to_prepare: list[emoji_catalog_mod.CustomEmoji] = []

            for emoji in targets:
                if emoji.is_sensitive:
                    sensitive_skipped += 1
                    continue

                if not force and self._emoji_catalog.get_description(emoji.name):
                    skipped += 1
                    continue

                if not emoji_catalog_mod.is_supported_emoji_image_url(emoji.url):
                    failed += 1
                    continue

                candidates_to_prepare.append(emoji)

            sem = asyncio.Semaphore(4)
            host_cache: dict[str, float] = {}

            async with image_utils.create_emoji_http_client() as http_client:
                async def _prepare_one(
                    emoji: emoji_catalog_mod.CustomEmoji,
                ) -> tuple[emoji_catalog_mod.CustomEmoji, image_utils.PreparedEmojiImage | None]:
                    async with sem:
                        return emoji, await image_utils.prepare_emoji_image(
                            emoji.url,
                            client=http_client,
                            host_cache=host_cache,
                        )

                prepared_pairs = await asyncio.gather(
                    *(_prepare_one(emoji) for emoji in candidates_to_prepare)
                )
            pending: list[tuple[emoji_catalog_mod.CustomEmoji, image_utils.PreparedEmojiImage]] = []
            for emoji, prepared in prepared_pairs:
                if prepared is None:
                    failed += 1
                    continue
                if scan_animated and not prepared.is_animated:
                    skipped += 1
                    continue
                pending.append((emoji, prepared))

            batch_size = max(1, config.CUSTOM_EMOJI_SCAN_BATCH_SIZE)
            total = len(targets)
            processed = skipped + sensitive_skipped + failed

            for start in range(0, len(pending), batch_size):
                chunk = pending[start : start + batch_size]
                batch_learned = 0
                missing: list[tuple[emoji_catalog_mod.CustomEmoji, image_utils.PreparedEmojiImage]] = []

                if len(chunk) > 1:
                    batch_items = [
                        {
                            "name": emoji.name,
                            "url": prepared.image_url,
                            "category": emoji.category,
                            "aliases": emoji.aliases,
                            "animation_note": prepared.animation_note,
                        }
                        for emoji, prepared in chunk
                    ]
                    batch_result = await openrouter.describe_custom_emojis_batch(batch_items)
                    if batch_result is None:
                        missing = list(chunk)
                    else:
                        for emoji, prepared in chunk:
                            entry = batch_result.get(emoji.name)
                            if entry is not None:
                                self._emoji_catalog.set_description(
                                    emoji.name,
                                    entry["description"],
                                    tags=entry.get("tags", ()),
                                    reaction_ready=entry.get("reaction_ready", True),
                                )
                                learned += 1
                                batch_learned += 1
                            else:
                                missing.append((emoji, prepared))
                else:
                    missing = list(chunk)

                # バッチ失敗または結果漏れがあった絵文字だけ1枚ずつフォールバック
                for emoji, prepared in missing:
                    entry = await openrouter.describe_custom_emoji_entry(
                        emoji.name,
                        prepared.image_url,
                        category=emoji.category,
                        aliases=emoji.aliases,
                        animation_note=prepared.animation_note,
                    )
                    if entry is not None:
                        self._emoji_catalog.set_description(
                            emoji.name,
                            entry["description"],
                            tags=entry.get("tags", ()),
                            reaction_ready=entry.get("reaction_ready", True),
                        )
                        learned += 1
                        batch_learned += 1
                    else:
                        failed += 1
                    await asyncio.sleep(0.2)

                if batch_learned > 0:
                    try:
                        self._emoji_catalog.save_descriptions()
                    except Exception:
                        logger.error("絵文字説明辞書の途中保存に失敗しました", exc_info=True)
                        await self._note_poster.reply(
                            note,
                            text="絵文字の読み取りはできたけど、辞書の保存に失敗しちゃったみたい……",
                        )
                        return

                processed += len(chunk)
                logger.info(
                    "カスタム絵文字スキャン進捗: %d/%d (新規: %d, スキップ: %d, 失敗: %d)",
                    processed,
                    total,
                    learned,
                    skipped,
                    failed,
                )
                await asyncio.sleep(0.5)

            sensitive_part = (
                f" / センシティブ除外: {sensitive_skipped}件"
                if sensitive_skipped > 0
                else ""
            )
            await self._note_poster.reply(
                note,
                text=(
                    f"終わったよー\n"
                    f"新規学習: {learned}件 / 既存スキップ: {skipped}件{sensitive_part} / 失敗・非対応: {failed}件"
                ),
            )

    async def _handle_nickname_set(self, note: dict) -> None:
        user = note["user"]
        user_id = user["id"]
        text = note.get("text", "")

        nickname = utils.extract_nickname(text)
        if not nickname:
            await self._note_poster.reply(
                note,
                text="えっと、名前がうまく聞き取れなかったかも……",
            )
            return
        if len(nickname) > config.MAX_NICKNAME_LENGTH:
            await self._note_poster.reply(
                note,
                text=f"えぇっと、その名前はちょっと長いかも……\n{config.MAX_NICKNAME_LENGTH}文字以内にしてほしいな",
            )
            return
        sanitized = utils.sanitize_nickname(nickname)
        if not utils.validate_nickname(sanitized):
            await self._note_poster.reply(
                note,
                text="えぇっと、その名前はちょっと……、だめかも……",
            )
            return
        self._store.set_nickname(user_id, sanitized, user.get("username", ""))
        await self._note_poster.reply(
            note,
            text=f"わかった。これからは{sanitized}さんって呼ぶね\nこれからもよろしくね、{sanitized}さん",
        )
        logger.info("あだ名を登録: %s -> %s", user_id, sanitized)

    async def _handle_nickname_clear(self, note: dict) -> None:
        user = note["user"]
        user_id = user["id"]

        record = self._store.get(user_id)
        if record and record.get("nickname"):
            old_nickname = utils.sanitize_nickname(str(record["nickname"]))
            self._store.clear_nickname(user_id)
            try:
                mentioner_data = await asyncio.to_thread(self._msk.users_show, user_id=user_id)
                new_name = self._store.get_display_name(user_id, mentioner_data)
            except Exception:
                new_name = user.get("username", user_id)
            await self._note_poster.reply(
                note,
                text=f"うん、「{old_nickname}」さんって呼び方は忘れたよ。これからは{new_name}さんって呼ぶね",
            )
            logger.info("あだ名をリセット: %s", user_id)
        else:
            await self._note_poster.reply(
                note,
                text="もともと特別な呼び名は登録されていないみたいだよ",
            )

    async def _handle_speedtest(self, note: dict) -> None:
        user_id = note["user"]["id"]
        vis, _ = utils.reply_audience(note)

        if user_id != self._admin_id:
            await self._note_poster.reply(
                note,
                text="この機能は使える人が限られてるんだ。ゴメンね",
            )
            return

        await self._note_poster.reply(
            note,
            text="了解。じゃあ計測してくるね",
        )
        try:
            speedtest_task = asyncio.create_task(
                asyncio.wait_for(speedtest.run_speedtest(), timeout=60)
            )
            await asyncio.sleep(10)
            await self._note_poster.reply(
                note,
                text="計測中だよ、いまは話しかけないでね……",
            )
            speed_result = await speedtest_task

            if "ごめん、計測中にエラーが起きちゃったみたい" in speed_result:
                raise Exception(speed_result)

            if vis == "public":
                await self._note_poster.renote(
                    note,
                    text=speed_result,
                )
            else:
                await self._note_poster.reply(
                    note,
                    text=speed_result,
                )
        except asyncio.TimeoutError:
            logger.error("Speedtest エラー: タイムアウト")
            await self._note_poster.reply(
                note,
                text="ごめん、計測が1分経っても終わらないみたい……",
            )
        except Exception:
            logger.error("Speedtest エラー", exc_info=True)
            await self._note_poster.reply(
                note,
                text="何かがおかしいかも……、もう一度やってみて？",
            )

    def _active_todo_count(self, user_id: str | None = None) -> int:
        """Count distinct Reminder events, optionally for one owner.

        The same event is registered under the original note id and each
        reminder note id, so count unique objects rather than dict entries.
        """
        events = {id(event): event for event in self._todo_stop_events.values()}
        if user_id is None:
            return len(events)
        return sum(
            1 for event in events.values()
            if getattr(event, "owner_id", None) == user_id
        )

    async def _handle_todo(self, note: dict) -> None:
        user_id = note["user"]["id"]
        vis, _ = utils.reply_audience(note)
        note_id = note["id"]

        text_to_send = "これやった？"
        if user_id == self._admin_id:
            text_to_send = "ロイちゃん、これやった？"

        rejection = None
        stop_event: asyncio.Event | None = None
        async with self._todo_lock:
            if self._active_todo_count() >= config.MAX_ACTIVE_TODOS:
                rejection = "いまはリマインダーがいっぱいみたい……。少し時間をおいてね"
            elif self._active_todo_count(user_id) >= config.MAX_ACTIVE_TODOS_PER_USER:
                rejection = (
                    f"リマインダーは一度に{config.MAX_ACTIVE_TODOS_PER_USER}件までだよ。"
                    "終わったものから「やった」って教えてね"
                )
            else:
                stop_event = asyncio.Event()
                stop_event.owner_id = user_id  # type: ignore[attr-defined]
                # 反応を待つ前に登録し、同時に来た別のtodoが上限をすり抜けないようにする
                self._todo_stop_events[note_id] = stop_event

        if rejection is not None or stop_event is None:
            await self._send_reply(note, text=rejection or "いまはリマインダーを登録できないみたい……")
            return

        try:
            await asyncio.to_thread(self._msk.notes_reactions_create, note_id=note_id, reaction="👍")
        except Exception:
            self._todo_stop_events.pop(note_id, None)
            raise

        try:
            while not stop_event.is_set():
                delay = _compute_todo_delay()
                logger.debug(
                    "Todoリマインダー 開始 (待機 %s秒 / 約%s分): %s",
                    delay, delay // 60, note_id
                )

                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    break  # イベントが発火 → ループ終了
                except asyncio.TimeoutError:
                    pass  # 待機完了 → リマインダー送信へ

                if stop_event.is_set():
                    break

                logger.debug("Todoリマインダー実行 (vis: %s): %s", vis, note_id)
                try:
                    result = await self._note_poster.reply(
                        note,
                        text=text_to_send,
                    )

                    # リマインダーのノートIDを追跡（「やった」返信の検知用）
                    if isinstance(result, dict):
                        created = result.get("createdNote", result)
                        reminder_id = created.get("id")
                        if reminder_id:
                            self._todo_stop_events[reminder_id] = stop_event
                except Exception:
                    logger.error("Todoリマインダー送信エラー: %s", note_id, exc_info=True)
                    break
        finally:
            # この stop_event に紐づく全エントリを削除
            to_remove = [k for k, v in self._todo_stop_events.items() if v is stop_event]
            for k in to_remove:
                self._todo_stop_events.pop(k, None)
            logger.debug("Todoリマインダー終了: %s", note_id)

    def _extract_images_from_note(self, note: dict) -> tuple[list[str], bool]:
        """ノートから画像URLのリストと、センシティブ画像が含まれているかのフラグを返す"""
        files = note.get("files", [])
        image_urls = []
        has_sensitive = False
        for f in files:
            file_type = f.get("type", "")
            if file_type.startswith("image/"):
                url = f.get("url")
                if url:
                    image_urls.append(url)
                    if f.get("isSensitive"):
                        has_sensitive = True
        return image_urls, has_sensitive

    async def _fetch_parent_images(
        self,
        reply_id: str,
        audience: utils.Audience | None = None,
        parent_note: dict | None = None,
    ) -> tuple[list[str], bool]:
        """リプライ先の親ノートから画像URLとセンシティブフラグを取得する。

        親ノートの聴衆が今回の返信より狭い場合は、内容を広げないため取得しない。
        ``parent_note`` が渡された場合は notes_show を省略する。
        """
        try:
            if parent_note is None:
                parent_note = await asyncio.to_thread(self._msk.notes_show, note_id=reply_id)
            if isinstance(parent_note, dict):
                current = audience if audience is not None else utils.Audience("unknown")
                parent_audience = utils.Audience.from_note(
                    parent_note, getattr(self._store, "_my_id", None)
                )
                if not parent_audience.covers(current):
                    logger.info(
                        "親ノートの聴衆が返信より狭いため画像を取得しません: reply_id=%s, parent=%s, reply=%s",
                        reply_id,
                        parent_audience.visibility,
                        current.visibility,
                    )
                    return [], False
                return self._extract_images_from_note(parent_note)
        except Exception as e:
            logger.debug("親ノート画像取得スキップ/エラー (%s): %s", reply_id, e)
        return [], False

    async def _resolve_reply_parent(self, note: dict) -> tuple[bool, dict | None]:
        """リプライ先が自分宛てかを判定し、API で取得した親ノートも返す。

        戻り値の親ノートは notes_show で取得した場合のみ設定される。
        note に親ノートが埋め込まれている場合は API を呼ばないため None になる。
        """
        reply_id = note.get("replyId")
        if not reply_id:
            return False, None

        my_id = getattr(self._store, "_my_id", None)
        if not my_id:
            return False, None

        # MisskeyのストリーミングAPIのnoteオブジェクトに reply が含まれている場合
        reply_note = note.get("reply")
        if isinstance(reply_note, dict):
            parent_uid = reply_note.get("userId") or reply_note.get("user", {}).get("id")
            return parent_uid == my_id, None

        # 含まれていない場合はAPIで親ノートを取得
        try:
            parent = await asyncio.to_thread(self._msk.notes_show, note_id=reply_id)
        except Exception as e:
            logger.debug("親ノート取得エラー (%s): %s", reply_id, e)
            return False, None

        if not isinstance(parent, dict):
            return False, None
        parent_uid = parent.get("userId") or parent.get("user", {}).get("id")
        return parent_uid == my_id, parent

    async def _is_reply_to_me(self, note: dict) -> bool:
        """このノートが自分宛てのリプライ（会話スレッドの継続）かどうかを判定する"""
        is_reply, _ = await self._resolve_reply_parent(note)
        return is_reply

    async def _is_nobot_user(self, user: dict) -> bool:
        """プロフィールに #nobot ハッシュタグが含まれるユーザーかどうかを返す（取得失敗時は fail-closed）。"""
        user_id = user.get("id")
        if not user_id:
            return True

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
                logger.warning(
                    "プロフィール取得に失敗したため親ノート参照をスキップします: %s",
                    user.get("username") or user_id,
                    exc_info=True,
                )
                return True
            if isinstance(profile, dict):
                description = profile.get("description")

        is_nobot = utils.has_nobot_tag(description)
        self._nobot_cache[user_id] = (monotonic(), is_nobot)
        return is_nobot

    async def _fetch_reply_context(
        self,
        note: dict,
        current_audience: utils.Audience,
        first_parent: dict | None = None,
    ) -> tuple[str, list[str], bool]:
        """リプライ元の上の会話ツリー（最大 MAX_REPLY_CONTEXT_DEPTH 件）と直近親ノートの画像を取得する。

        第三者ノートは public / home のみ許可し、followers / specified / #nobot / CW 不一致 /
        取得失敗に当たった時点でその手前で打ち切る（fail-closed）。
        """
        my_id = getattr(self._store, "_my_id", None)
        caller_id = note["user"]["id"]
        caller_has_cw = bool(note.get("cw"))
        next_id = note.get("replyId")
        visited: set[str] = set()
        if note.get("id"):
            visited.add(note["id"])

        ancestors: list[dict] = []
        parent_images: list[str] = []
        parent_sensitive = False

        for depth in range(MAX_REPLY_CONTEXT_DEPTH):
            if not next_id or next_id in visited:
                break
            visited.add(next_id)

            ancestor: dict | None = None
            if depth == 0 and isinstance(first_parent, dict):
                ancestor = first_parent
            elif depth == 0 and isinstance(note.get("reply"), dict):
                embedded = note["reply"]
                embedded_uid = embedded.get("userId") or (embedded.get("user") or {}).get("id")
                if "visibility" in embedded:
                    embedded_aud = utils.Audience.from_note(embedded, my_id)
                    if embedded_uid != my_id and not embedded_aud.is_public:
                        break
                    if "text" in embedded or "files" in embedded:
                        ancestor = embedded

            if ancestor is None:
                try:
                    fetched = await asyncio.to_thread(self._msk.notes_show, note_id=next_id)
                except Exception as e:
                    logger.debug("親会話ノート取得エラー (%s): %s", next_id, e)
                    break
                if not isinstance(fetched, dict):
                    break
                ancestor = fetched

            if not ancestor or not ancestor.get("visibility"):
                break

            ancestor_user = ancestor.get("user") if isinstance(ancestor.get("user"), dict) else {}
            ancestor_uid = ancestor.get("userId") or ancestor_user.get("id")
            if not ancestor_uid:
                break

            ancestor_audience = utils.Audience.from_note(ancestor, my_id)
            if ancestor_uid == my_id:
                if not ancestor_audience.covers(current_audience):
                    break
            elif not ancestor_audience.is_public:
                break

            # 呼び出しノートに CW が無いのに祖先ノートに CW がある場合はネタバレ防止のため打ち切る
            if ancestor.get("cw") and not caller_has_cw:
                break

            # 第三者ユーザーの #nobot を尊重（取得失敗時も fail-closed で打ち切る）
            if ancestor_uid != my_id and ancestor_uid != caller_id:
                user_for_check = dict(ancestor_user)
                user_for_check.setdefault("id", ancestor_uid)
                if await self._is_nobot_user(user_for_check):
                    break

            ancestors.append(ancestor)
            if depth == 0:
                parent_images, parent_sensitive = self._extract_images_from_note(ancestor)

            next_id = ancestor.get("replyId")

        lines: list[str] = []
        for anc in reversed(ancestors):
            anc_user = anc.get("user") if isinstance(anc.get("user"), dict) else {}
            anc_uid = anc.get("userId") or anc_user.get("id") or ""
            speaker = "さんご" if anc_uid == my_id else self._store.get_display_name(anc_uid, anc_user)
            body = (anc.get("text") or "").strip()
            if not body:
                imgs, _ = self._extract_images_from_note(anc)
                if imgs:
                    body = "（画像が添付されています）"
            if not body:
                continue
            if len(body) > MAX_REPLY_CONTEXT_CHARS_PER_NOTE:
                body = body[:MAX_REPLY_CONTEXT_CHARS_PER_NOTE] + "…"
            line = f"[{speaker}]: {body}"
            my_reaction = (anc.get("myReaction") or "").strip()
            if my_reaction and my_reaction != "💭":
                reaction_label = (
                    self._emoji_catalog.format_reaction_for_context(my_reaction)
                    if config.CUSTOM_EMOJI_ENABLE
                    else my_reaction
                )
                line += f" [さんごのリアクション: {reaction_label}]"
            lines.append(line)

        return "\n".join(lines), parent_images, parent_sensitive

    async def _fetch_renote_context(
        self,
        note: dict,
        current_audience: utils.Audience,
    ) -> tuple[str, list[str], bool]:
        """引用リノート（renote / renoteId）の本文と画像を1ホップだけ fail-closed で取得する。"""
        renote_id = note.get("renoteId")
        embedded = note.get("renote") if isinstance(note.get("renote"), dict) else None
        if not renote_id and embedded is None:
            return "", [], False

        my_id = getattr(self._store, "_my_id", None)
        caller_id = note["user"]["id"]
        caller_has_cw = bool(note.get("cw"))

        renote_note: dict | None = None
        if embedded is not None and "visibility" in embedded:
            embedded_uid = embedded.get("userId") or (embedded.get("user") or {}).get("id")
            embedded_aud = utils.Audience.from_note(embedded, my_id)
            if embedded_uid == my_id:
                if not embedded_aud.covers(current_audience):
                    return "", [], False
            elif not embedded_aud.is_public:
                return "", [], False
            if "text" in embedded or "files" in embedded:
                renote_note = embedded

        if renote_note is None and renote_id:
            try:
                fetched = await asyncio.to_thread(self._msk.notes_show, note_id=renote_id)
            except Exception as e:
                logger.debug("引用元ノート取得エラー (%s): %s", renote_id, e)
                return "", [], False
            if isinstance(fetched, dict):
                renote_note = fetched

        if not renote_note or not renote_note.get("visibility"):
            return "", [], False

        renote_user = renote_note.get("user") if isinstance(renote_note.get("user"), dict) else {}
        renote_uid = renote_note.get("userId") or renote_user.get("id")
        if not renote_uid:
            return "", [], False

        renote_audience = utils.Audience.from_note(renote_note, my_id)
        if renote_uid == my_id:
            if not renote_audience.covers(current_audience):
                return "", [], False
        elif not renote_audience.is_public:
            return "", [], False

        if renote_note.get("cw") and not caller_has_cw:
            return "", [], False

        if renote_uid != my_id and renote_uid != caller_id:
            user_for_check = dict(renote_user)
            user_for_check.setdefault("id", renote_uid)
            if await self._is_nobot_user(user_for_check):
                return "", [], False

        renote_images, renote_sensitive = self._extract_images_from_note(renote_note)
        speaker = "さんご" if renote_uid == my_id else self._store.get_display_name(renote_uid, renote_user)
        body = (renote_note.get("text") or "").strip()
        if not body and renote_images:
            body = "（画像が添付されています）"
        if not body:
            return "", renote_images, renote_sensitive

        if len(body) > MAX_REPLY_CONTEXT_CHARS_PER_NOTE:
            body = body[:MAX_REPLY_CONTEXT_CHARS_PER_NOTE] + "…"
        line = f"[引用元ノート ({speaker})]: {body}"
        my_reaction = (renote_note.get("myReaction") or "").strip()
        if my_reaction and my_reaction != "💭":
            reaction_label = (
                self._emoji_catalog.format_reaction_for_context(my_reaction)
                if config.CUSTOM_EMOJI_ENABLE
                else my_reaction
            )
            line += f" [さんごのリアクション: {reaction_label}]"
        return line, renote_images, renote_sensitive

    def _strip_bot_mention(self, text: str) -> str:
        """本文から +LLM と Bot 自身への呼び出しメンションを取り除く。"""
        cleaned = re.sub(r"\+LLM", "", text).strip()
        if self._my_username:
            bot_mention_re = re.compile(
                rf"(?<![A-Za-z0-9_])@{re.escape(self._my_username)}(?:@[A-Za-z0-9.-]+)?\b",
                re.IGNORECASE,
            )
            return bot_mention_re.sub("", cleaned).strip()

        # my_username が未設定の場合（主にテスト）、先頭の呼び出しメンションだけを状況に応じて除外
        leading = re.match(r"^\s*(@[A-Za-z0-9_]+(?:@[A-Za-z0-9.-]+)?)\s+", cleaned)
        if leading:
            rest = cleaned[leading.end():].strip()
            # 先頭メンションを除いた残り自体が紹介または検索パターンに一致するなら、先頭は Bot 宛てとみなす
            if (
                any(p.search(rest) for p, _ in _USER_INTRO_PATTERNS)
                or any(p.match(rest) for p in _WEB_SEARCH_COMMAND_PATTERNS)
                or any(p.match(rest) for p in _WEB_SEARCH_NATURAL_PATTERNS)
            ):
                return rest
        return cleaned

    def _extract_user_intro_query(self, text: str) -> dict | None:
        """自然な言い回しから FF ユーザー紹介クエリを抽出する。該当しなければ None。"""
        body = self._strip_bot_mention(text)
        if not body:
            return None

        raw_target: str | None = None
        explicit_person = False
        for pattern, is_person_pattern in _USER_INTRO_PATTERNS:
            match = pattern.search(body)
            if match:
                raw_target = match.group("target")
                explicit_person = is_person_pattern
                break

        if not raw_target:
            return None

        target = raw_target.strip().strip("「」『』\"'‘’“”").strip()
        if not target or len(target) > MAX_USER_INTRO_QUERY_LENGTH:
            return None

        # @username または @username@host 形式
        mention_match = _MENTION_TOKEN_RE.fullmatch(target)
        if mention_match:
            username, host = mention_match.group(1), mention_match.group(2)
            if self._my_username and username.lower() == self._my_username:
                return None
            return {"kind": "mention", "username": username, "host": host}

        # 末尾に敬称が付いた @username（例: @bobさん）にも対応
        for suffix in _USER_INTRO_HONORIFICS:
            if target.endswith(suffix):
                without_suffix = target[: -len(suffix)].strip()
                m_suffix = _MENTION_TOKEN_RE.fullmatch(without_suffix)
                if m_suffix:
                    username, host = m_suffix.group(1), m_suffix.group(2)
                    if self._my_username and username.lower() == self._my_username:
                        return None
                    return {"kind": "mention", "username": username, "host": host}
                break

        base = target
        for suffix in _USER_INTRO_HONORIFICS:
            if base.endswith(suffix) and len(base) > len(suffix):
                base = base[: -len(suffix)].strip()
                break

        if target in _USER_INTRO_SELF_TERMS or base in _USER_INTRO_SELF_TERMS:
            return {"kind": "self"}

        if target in _USER_INTRO_EXCLUDED_TERMS or base in _USER_INTRO_EXCLUDED_TERMS:
            return None

        return {"kind": "name", "query": target, "explicit_person": explicit_person}

    @staticmethod
    def _extract_safe_pinned_notes(profile: dict, target_id: str) -> list[str]:
        """users_show レスポンスの pinnedNotes から安全な公開・非CW・非センシティブ単独投稿のみ抽出する。"""
        pinned_notes = profile.get("pinnedNotes")
        if not isinstance(pinned_notes, list):
            return []

        results: list[str] = []
        for pnote in pinned_notes:
            if not isinstance(pnote, dict):
                continue

            vis = pnote.get("visibility")
            if not isinstance(vis, str) or vis.lower() != "public":
                continue

            if pnote.get("cw"):
                continue

            if pnote.get("isSensitive"):
                continue

            files = pnote.get("files") or []
            if isinstance(files, list) and any(
                isinstance(f, dict) and f.get("isSensitive") for f in files
            ):
                continue

            if pnote.get("replyId") or pnote.get("renoteId"):
                continue

            pnote_uid = pnote.get("userId") or (
                pnote.get("user").get("id") if isinstance(pnote.get("user"), dict) else None
            )
            if pnote_uid and pnote_uid != target_id:
                continue

            body = (pnote.get("text") or "").strip()
            if not body:
                continue

            safe_body = _sanitize_mentions(_truncate_text(body, MAX_USER_INTRO_PINNED_NOTE_CHARS))
            results.append(safe_body)
            if len(results) >= MAX_USER_INTRO_PINNED_NOTES:
                break

        return results

    async def _resolve_user_intro_context(self, note: dict) -> str:
        """FF内ユーザー紹介の質問を検知・検証し、単発の LLM 参考コンテキストを返す。"""
        if not config.FF_USER_INTRO_ENABLE or not config.LLM_ENABLE:
            return ""

        query = self._extract_user_intro_query(note.get("text") or "")
        if query is None:
            return ""

        my_id = getattr(self._store, "_my_id", None)
        caller_id = note["user"]["id"]
        profile: dict | None = None

        try:
            if query["kind"] == "self":
                fetched = await asyncio.to_thread(self._msk.users_show, user_id=caller_id)
                profile = fetched if isinstance(fetched, dict) else None
            elif query["kind"] == "mention":
                kwargs: dict = {"username": query["username"]}
                if query.get("host"):
                    kwargs["host"] = query["host"]
                fetched = await asyncio.to_thread(self._msk.users_show, **kwargs)
                profile = fetched if isinstance(fetched, dict) else None
            else:
                candidates = self._store.find_users_by_query(query["query"])
                if not candidates:
                    if query.get("explicit_person"):
                        return _USER_INTRO_NOT_FOUND_CONTEXT
                    return ""
                if len(candidates) > 1:
                    return _USER_INTRO_AMBIGUOUS_CONTEXT
                fetched = await asyncio.to_thread(
                    self._msk.users_show, user_id=candidates[0]["id"]
                )
                profile = fetched if isinstance(fetched, dict) else None
        except Exception:
            logger.warning("FFユーザー紹介のプロフィール取得に失敗しました（fail-closed）", exc_info=True)
            return _USER_INTRO_NOT_FOUND_CONTEXT

        if not profile:
            return _USER_INTRO_NOT_FOUND_CONTEXT

        target_id = profile.get("id")
        if not target_id:
            return _USER_INTRO_NOT_FOUND_CONTEXT

        # Bot 自身への質問は通常会話・自己紹介に委ねる
        if my_id and target_id == my_id:
            return ""

        is_self = target_id == caller_id
        if not is_self:
            is_mutual = (
                profile.get("isFollowing") is True and profile.get("isFollowed") is True
            )
            if not is_mutual:
                return _USER_INTRO_NOT_FOUND_CONTEXT
            if utils.has_nobot_tag(profile.get("description")):
                return _USER_INTRO_NOT_FOUND_CONTEXT

        public_name = utils.sanitize_nickname(
            str(profile.get("name") or profile.get("username") or "")
        )
        bio_raw = (profile.get("description") or "").strip()
        bio = (
            _sanitize_mentions(_truncate_text(bio_raw, MAX_USER_INTRO_BIO_CHARS))
            if bio_raw
            else "（未記載）"
        )
        stored_desc_raw = (self._store.get_profile(target_id) or "").strip()
        stored_desc = (
            _sanitize_mentions(_truncate_text(stored_desc_raw, MAX_USER_INTRO_DESC_CHARS))
            if stored_desc_raw
            else "（まだあまり話したことがない）"
        )
        pinned_notes = self._extract_safe_pinned_notes(profile, target_id)

        target_label = "質問者本人" if is_self else "FF内の別ユーザー"
        lines = [
            f"対象種別: {target_label}",
            f"公開表示名: {public_name}",
            f"Misskeyプロフィール(bio): {bio}",
            f"さんごが公開会話から把握している特徴: {stored_desc}",
        ]
        if pinned_notes:
            lines.append("公開ピン留めノート:")
            for ptext in pinned_notes:
                lines.append(f"- {ptext}")

        return "\n".join(lines)

    def _extract_web_search_query(self, text: str) -> tuple[str | None, bool]:
        """本文から Web 検索クエリとコマンド形式かどうかのフラグを抽出する。

        該当しなければ ``(None, False)``、コマンド形式だがクエリ空なら ``("", True)`` を返す。
        """
        body = self._strip_bot_mention(text)
        if not body:
            return None, False

        for pattern in _WEB_SEARCH_COMMAND_PATTERNS:
            match = pattern.match(body)
            if match:
                raw_query = (match.group("query") or "").strip().strip("「」『』\"'‘’“”").strip()
                if not raw_query:
                    return "", True
                if len(raw_query) <= 1 or len(raw_query) > config.WEB_SEARCH_MAX_QUERY_LENGTH:
                    return None, False
                if raw_query in _WEB_SEARCH_IGNORED_QUERIES:
                    return None, False
                return raw_query, True

        for pattern in _WEB_SEARCH_NATURAL_PATTERNS:
            match = pattern.match(body)
            if match:
                raw_query = (match.group("query") or "").strip().strip("「」『』\"'‘’“”").strip()
                if not raw_query or len(raw_query) <= 1 or len(raw_query) > config.WEB_SEARCH_MAX_QUERY_LENGTH:
                    return None, False
                if raw_query in _WEB_SEARCH_IGNORED_QUERIES:
                    return None, False
                return raw_query, False

        return None, False

    async def _prepare_web_search(
        self, note: dict
    ) -> tuple[
        Callable[[str, str | None, str], Awaitable[tuple[str, bool]]] | None,
        Callable[[], Awaitable[None]] | None,
        str,
        str | None,
    ]:
        """自律 Web 検索用のコールバック・後処理・明示トリガーヒント・即返信文言を準備する。"""
        if not config.WEB_SEARCH_ENABLE or not config.TAVILY_API_KEY or not config.LLM_ENABLE:
            return None, None, "", None

        query, is_command = self._extract_web_search_query(note.get("text") or "")
        if is_command and query == "":
            return None, None, "", _WEB_SEARCH_EMPTY_QUERY_REPLY

        user_id = note["user"]["id"]
        is_admin = bool(self._admin_id and user_id == self._admin_id)

        # 明示的な検索依頼時にすでに制限中なら、LLM を呼ばず即座に案内する
        if query is not None:
            if await self._web_search_limiter.check_cooldown(user_id, is_admin=is_admin):
                return None, None, "", _WEB_SEARCH_COOLDOWN_REPLY
            if await self._web_search_limiter.check_daily_limit(is_admin=is_admin):
                return None, None, "", _WEB_SEARCH_DAILY_LIMIT_REPLY

        request_succeeded = False
        checked_request_cooldown = False

        async def _execute_search(
            search_query: str,
            time_range: str | None,
            topic: str,
        ) -> tuple[str, bool]:
            nonlocal request_succeeded, checked_request_cooldown

            if not checked_request_cooldown:
                checked_request_cooldown = True
                if await self._web_search_limiter.check_cooldown(user_id, is_admin=is_admin):
                    return (
                        "レート制限（ユーザー別クールダウン）のため検索を実行できませんでした。"
                        "さっき調べたばかりなので少し時間をおいてほしい旨をさんごらしく伝えてください。",
                        False,
                    )

            if await self._web_search_limiter.check_daily_limit(is_admin=is_admin):
                return (
                    "本日の全体検索上限に達したため、これ以上検索を実行できません。"
                    "ここまでの情報だけで答えるか、また明日にしてほしい旨をさんごらしく伝えてください。",
                    False,
                )

            results = await web_search.search_web(
                search_query,
                time_range=time_range,
                topic=topic,
            )
            if results is None:
                return (
                    "外部検索APIとの通信に失敗しました。"
                    "無理に推測せず、今うまく調べられなかった旨をさんごらしく伝えてください。",
                    False,
                )

            request_succeeded = True
            await self._web_search_limiter.record_api_call(is_admin=is_admin)
            return (
                web_search.format_search_context(
                    search_query,
                    results,
                    time_range=time_range,
                    topic=topic,
                ),
                True,
            )

        async def _finalize_search() -> None:
            if request_succeeded:
                await self._web_search_limiter.record_user_cooldown(
                    user_id, is_admin=is_admin
                )

        return _execute_search, _finalize_search, (query or ""), None

    async def _handle_intent(
        self,
        note: dict,
        intent: intents.Intent,
        direct_images: list[str],
        direct_sensitive: bool,
    ) -> None:
        """意図つきのメンションを、定型文または LLM で処理する"""
        user = note["user"]
        display_name = self._store.get_display_name(user["id"], user)

        if intent.fixed:
            if intent.reply_only and note.get("replyId") is None:
                return
            await self._send_reply(note, text=intent.render_fallback(display_name))
            return

        if not config.LLM_ENABLE:
            await self._send_reply(note, text=intent.render_fallback(display_name))
            return

        await self._handle_llm(
            note,
            direct_images=direct_images,
            direct_sensitive=direct_sensitive,
            intent_hint=intent.build_hint(),
            fallback_text=intent.render_fallback(display_name),
        )

    async def _handle_llm(
        self,
        note: dict,
        direct_images: list[str] | None = None,
        direct_sensitive: bool = False,
        intent_hint: str | None = None,
        fallback_text: str | None = None,
    ) -> None:
        user = note["user"]
        user_id = user["id"]
        text = note.get("text") or ""
        audience = utils.Audience.from_note(note, getattr(self._store, "_my_id", None))

        async def process():
            try:
                await asyncio.to_thread(self._msk.notes_reactions_create, note_id=note["id"], reaction="💭")
            except Exception:
                pass

            cleaned_text = utils.strip_mentions_and_llm_tag(text)
            user_name = self._store.get_display_name(user_id, user)

            if config.CUSTOM_EMOJI_ENABLE and config.LLM_ENABLE:
                await self._emoji_catalog.ensure_loaded()

            # リプライ先が bot 自身のノートのときだけ会話スレッドを継続する
            is_reply, parent_note = await self._resolve_reply_parent(note)

            parent_id = note.get("replyId")
            if is_reply and parent_id:
                mapped_thread = self._reply_note_to_thread.get(parent_id)
                thread_id: str | None = mapped_thread or str(note.get("threadId") or parent_id)
            else:
                raw_tid = note.get("threadId") or note.get("id")
                thread_id = str(raw_tid) if raw_tid else None

            # 画像URLおよびリプライ元・引用元の参考コンテキストを特定
            image_urls = list(direct_images) if direct_images else []
            has_sensitive = direct_sensitive
            reply_context_parts: list[str] = []

            if is_reply and parent_id:
                if llm.has_session_history(user_id, thread_id):
                    if not image_urls:
                        image_urls, has_sensitive = await self._fetch_parent_images(
                            parent_id, audience, parent_note=parent_note
                        )
                else:
                    # 時報・独り言・再起動後・react終了後などでキャッシュに無い自己ノート返信は親文脈を復元
                    hydrated_ctx, parent_images, parent_sensitive = await self._fetch_reply_context(
                        note, audience, first_parent=parent_note
                    )
                    if hydrated_ctx:
                        reply_context_parts.append(hydrated_ctx)
                    if not image_urls and parent_images:
                        image_urls = parent_images
                        has_sensitive = parent_sensitive
            elif not is_reply and parent_id:
                parent_ctx, parent_images, parent_sensitive = await self._fetch_reply_context(
                    note, audience, first_parent=parent_note
                )
                if parent_ctx:
                    reply_context_parts.append(parent_ctx)
                if not image_urls and parent_images:
                    image_urls = parent_images
                    has_sensitive = parent_sensitive

            # 引用リノート（renote / renoteId）があれば1ホップで文脈と画像を安全に補完
            renote_ctx, renote_images, renote_sensitive = await self._fetch_renote_context(
                note, audience
            )
            if renote_ctx:
                reply_context_parts.append(renote_ctx)
            if not image_urls and renote_images:
                image_urls = renote_images
                has_sensitive = renote_sensitive

            reply_context = "\n".join(reply_context_parts)

            # FF内ユーザー紹介・自律Web検索の準備（既存インテント時は無効）
            user_intro_context = ""
            web_search_executor = None
            web_search_finalize = None
            web_search_hint = ""
            if not intent_hint:
                user_intro_context = await self._resolve_user_intro_context(note)
                if not user_intro_context:
                    (
                        web_search_executor,
                        web_search_finalize,
                        web_search_hint,
                        search_direct_reply,
                    ) = await self._prepare_web_search(note)
                    if search_direct_reply is not None:
                        try:
                            await asyncio.to_thread(self._msk.notes_reactions_delete, note_id=note["id"])
                        except Exception:
                            pass
                        await self._send_reply(note, text=search_direct_reply)
                        return

            # 画像URLはローカルで取得せず、検証したうえでAPIにそのまま渡す
            validated_image_urls = None
            using_emoji_images = False
            emoji_context = ""
            emoji_history_note = ""
            reaction_emoji_palette = ""

            if image_urls and config.LLM_ENABLE:
                validated_image_urls = await image_utils.validate_image_urls(image_urls)

            if config.CUSTOM_EMOJI_ENABLE and config.LLM_ENABLE:
                reaction_emoji_palette = self._emoji_catalog.build_reaction_palette_text(
                    query_text=cleaned_text
                )

                body_without_bot = self._strip_bot_mention(text)
                tokens = emoji_catalog_mod.extract_custom_emoji_tokens(body_without_bot)
                if tokens:
                    raw_emoji_urls, emoji_meta = self._emoji_catalog.resolve_emoji_media(
                        note, tokens
                    )
                    emoji_history_note = self._emoji_catalog.build_emoji_history_note(emoji_meta)
                    # 直接添付画像も親ノート画像も無く、絵文字単体〜短文のときだけオンデマンド視覚認識
                    if not validated_image_urls and emoji_catalog_mod.is_short_emoji_message(
                        body_without_bot
                    ):
                        prepared_emoji_images: list[image_utils.PreparedEmojiImage] = []
                        if raw_emoji_urls:
                            max_imgs = min(
                                config.CUSTOM_EMOJI_VISUAL_MAX_IMAGES,
                                image_utils.MAX_IMAGES_COUNT,
                            )
                            target_urls = raw_emoji_urls[:max_imgs]
                            raw_prepared = await asyncio.gather(
                                *(image_utils.prepare_emoji_image(u) for u in target_urls)
                            )
                            img_meta_items = [m for m in emoji_meta if m.get("has_image")][:max_imgs]
                            for item, prep in zip(img_meta_items, raw_prepared):
                                if prep is None:
                                    item["has_image"] = False
                                    continue
                                prepared_emoji_images.append(prep)
                                if prep.animation_note:
                                    item["animation_note"] = prep.animation_note
                        if prepared_emoji_images:
                            validated_image_urls = [p.image_url for p in prepared_emoji_images]
                            using_emoji_images = True
                        emoji_context = self._emoji_catalog.build_emoji_context(
                            emoji_meta,
                            has_attached_images=bool(prepared_emoji_images),
                            images_requested=True,
                        )
                    else:
                        described_meta = [
                            item
                            for item in emoji_meta
                            if item.get("description") or item.get("is_sensitive")
                        ]
                        if described_meta:
                            emoji_context = self._emoji_catalog.build_emoji_context(
                                described_meta,
                                has_attached_images=False,
                                images_requested=False,
                            )

            try:
                result = await llm.run_llm(
                    user_id=user_id,
                    user_name=user_name,
                    text=cleaned_text,
                    is_reply=is_reply,
                    store=self._store,
                    image_urls=validated_image_urls,
                    has_sensitive_image=has_sensitive,
                    intent_hint=intent_hint or "",
                    audience=audience,
                    reply_context=reply_context,
                    user_intro_context=user_intro_context,
                    emoji_context=emoji_context,
                    emoji_history_note=emoji_history_note,
                    reaction_emoji_palette=reaction_emoji_palette,
                    image_retry_on_error=using_emoji_images,
                    web_search_executor=web_search_executor,
                    web_search_hint=web_search_hint,
                    thread_id=thread_id,
                )
            finally:
                if web_search_finalize is not None:
                    await web_search_finalize()

            action = result.get("action", "reply")
            reaction = result.get("reaction") or "❤️"
            if config.CUSTOM_EMOJI_ENABLE:
                reaction = self._emoji_catalog.sanitize_reaction(reaction)
            reply_text = result.get("reply", "")
            reason = result.get("reason", "")

            # 考え中リアクション 💭 を削除
            try:
                await asyncio.to_thread(self._msk.notes_reactions_delete, note_id=note["id"])
            except Exception:
                pass

            if fallback_text is not None and action != "reply":
                # 意図ヒント付きのメッセージには必ず返信させる
                logger.info(
                    "[%s] 意図ヒント付きのメッセージに LLM が返信しなかったため、定型文で返します: action=%s, reason=%s",
                    user_name, action, reason
                )
                await self._send_reply(note, text=fallback_text)
                return

            if action == "react":
                # リアクションのみ付与して会話終了（フェードアウト）
                logger.info(
                    "[%s] 会話をリアクションでフェードアウト終了します: reaction=%s, reason=%s",
                    user_name, reaction, reason
                )
                try:
                    await asyncio.to_thread(self._msk.notes_reactions_create, note_id=note["id"], reaction=reaction)
                except Exception as e:
                    logger.warning("終了リアクション付与に失敗: %s", e)

            elif action == "none":
                # 既読スルー（何もしない）
                logger.info("[%s] 会話を沈黙で終了します: reason=%s", user_name, reason)

            else:
                # 通常返信 (action == "reply")
                if (user_intro_context or result.get("used_web_search")) and reply_text:
                    reply_text = _sanitize_mentions(reply_text)
                if reaction:
                    reaction_label = (
                        self._emoji_catalog.format_reaction_for_context(reaction)
                        if config.CUSTOM_EMOJI_ENABLE
                        else reaction
                    )
                    llm.record_last_reaction(user_id, reaction_label, audience, thread_id=thread_id)
                    try:
                        await asyncio.to_thread(self._msk.notes_reactions_create, note_id=note["id"], reaction=reaction)
                    except Exception:
                        pass
                sent_note = await self._send_reply(note, text=reply_text)
                if isinstance(sent_note, dict):
                    created_note = sent_note.get("createdNote", sent_note)
                    if isinstance(created_note, dict):
                        self._remember_thread_note(created_note.get("id"), thread_id)

        task = asyncio.create_task(process())
        task.add_done_callback(
            lambda t: logger.error("LLMプロセスエラー: %s", t.exception()) if t.exception() else None
        )

    async def _handle_dice(self, note: dict) -> None:
        text = note.get("text", "")
        cleaned = _URL_RE.sub("", utils.strip_mentions_and_llm_tag(text)).lower()
        match = _DICE_RE.search(cleaned)
        if not match:
            return
        count_str, sides_str = match.groups()
        rolls = responses.roll_dice(count_str, sides_str)
        if not rolls:
            await self._send_reply(note, text="……うーん？")
        else:
            reply = f"{rolls[0]} だよ" if len(rolls) == 1 else f"{', '.join(map(str, rolls))} だよ"
            user_mention = create_mention_string(note["user"])
            await self._send_reply(note, text=f"{user_mention} {reply}")
