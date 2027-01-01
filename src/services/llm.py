import asyncio
from collections import OrderedDict
import logging
from typing import Awaitable, Callable

from .. import config
from . import openrouter
from ..stores.user_store import UserStore
from ..utils import Audience

logger = logging.getLogger(__name__)

# 記憶を保存する辞書（botが起動している間だけ保持されます。キーは session_key）
user_memories: dict = {}
# 各発言をどの聴衆のノートで交わしたか（user_memories と同じ長さ・同じ順序）
user_memory_audiences: dict[str, list[Audience]] = {}
# セッションごとの連続会話で何往復完了したかを記録する辞書
user_turns: dict[str, int] = {}
# セッションごとの直前ターンでさんごが付けたリアクション（ラベル, 聴衆）
user_last_reactions: dict[str, tuple[str, Audience]] = {}
# user_memories[session_key] のうちプロフィール/親密度分析へ回し終えた先頭件数
user_analyzed_upto: dict[str, int] = {}
# セッションごとのデバウンス待機タイマー
user_profile_timers: dict[str, asyncio.Task] = {}
# デバウンス待機中の更新対象 session_key -> (user_id, user_name, store)
_pending_profile_targets: dict[str, tuple[str, str, UserStore]] = {}
# 実行中のバックグラウンドプロフィール更新タスク
_active_profile_update_tasks: set[asyncio.Task] = set()
# ユーザーごとのバックグラウンドプロフィール更新直列化ロック（SQLite競合防止のため常に user_id キー）
user_profile_update_locks: dict[str, asyncio.Lock] = {}
# セッションごとの排他ロック
user_locks: dict[str, asyncio.Lock] = {}
# スレッド単位セッションの LRU 管理: session_key -> (user_id, user_name, store)
_session_order: OrderedDict[str, tuple[str, str, UserStore | None]] = OrderedDict()
# 過去何往復分の会話を覚えているか（いまのところ10件＝5往復に制限）
MAX_HISTORY = 10
# 連続会話の安全上限（往復数）。これを超えると強制的にリアクションで終了する
MAX_TURNS = 8
# 1ユーザーあたり／全体でメモリに保持する最大スレッド数（LRU破棄）
MAX_THREADS_PER_USER = 8
MAX_TOTAL_THREADS = 200
# reply 終了後に次の返信が無ければ会話一区切りとみなすデバウンス待機秒数
PROFILE_UPDATE_DELAY = 60.0

# 聴衆が分からない発言は、最も狭いものとして扱う（fail-closed）
_UNKNOWN_AUDIENCE = Audience("unknown")


def make_session_key(user_id: str, thread_id: str | None = None) -> str:
    """ユーザーIDとスレッドIDから会話セッションキーを生成する。thread_id 未指定時は後方互換で user_id。"""
    cleaned = (thread_id or "").strip()
    return f"{user_id}:{cleaned}" if cleaned else user_id


def has_session_history(user_id: str, thread_id: str | None = None) -> bool:
    """指定ユーザー・スレッドに有効なインメモリ会話履歴が残っているかを返す。"""
    return bool(user_memories.get(make_session_key(user_id, thread_id)))


def _align_audiences(session_key: str) -> list[Audience]:
    """履歴の長さに聴衆リストを合わせる。

    直接履歴が差し替えられた場合は、情報の無いターンを unknown で埋める。
    unknown はどの聴衆も包含しないので、LLM には渡らない。
    """
    history = user_memories.setdefault(session_key, [])
    audiences = user_memory_audiences.setdefault(session_key, [])
    if len(audiences) < len(history):
        audiences.extend([_UNKNOWN_AUDIENCE] * (len(history) - len(audiences)))
    elif len(audiences) > len(history):
        del audiences[len(history):]
    return audiences


def _append_turn(session_key: str, message: dict, audience: Audience) -> None:
    audiences = _align_audiences(session_key)
    user_memories[session_key].append(message)
    audiences.append(audience)


def _drop_last_turn(session_key: str) -> None:
    audiences = _align_audiences(session_key)
    if user_memories.get(session_key):
        user_memories[session_key].pop()
    if audiences:
        audiences.pop()
    if session_key in user_analyzed_upto:
        user_analyzed_upto[session_key] = min(
            user_analyzed_upto[session_key], len(user_memories.get(session_key, []))
        )


def _reset_history(session_key: str) -> None:
    user_memories[session_key] = []
    user_memory_audiences[session_key] = []
    user_turns[session_key] = 0
    user_analyzed_upto[session_key] = 0
    user_last_reactions.pop(session_key, None)


def _drop_session_state(session_key: str) -> None:
    """LRU 破棄されたセッションのインメモリ状態を完全に解放する。"""
    _cancel_profile_timer(session_key)
    _session_order.pop(session_key, None)
    user_memories.pop(session_key, None)
    user_memory_audiences.pop(session_key, None)
    user_turns.pop(session_key, None)
    user_last_reactions.pop(session_key, None)
    user_analyzed_upto.pop(session_key, None)
    lock = user_locks.get(session_key)
    if lock is not None and not lock.locked():
        user_locks.pop(session_key, None)


def _touch_and_evict_sessions(
    session_key: str,
    user_id: str,
    user_name: str,
    store: UserStore | None,
) -> None:
    """セッションを LRU 最新位置へ移動し、上限を超えた古いセッションを整理する。"""
    _session_order[session_key] = (user_id, user_name, store)
    _session_order.move_to_end(session_key)

    # 同一ユーザー内のスレッド上限超過を古い順に破棄
    user_keys = [k for k, (uid, _, _) in _session_order.items() if uid == user_id]
    while len(user_keys) > MAX_THREADS_PER_USER:
        victim = user_keys.pop(0)
        if victim == session_key:
            continue
        ev_uid, ev_uname, ev_store = _session_order[victim]
        _cancel_profile_timer(victim)
        _schedule_profile_update(victim, ev_uname, ev_store, target_user_id=ev_uid, delay=0.0)
        _drop_session_state(victim)

    # 全体スレッド上限超過を古い順に破棄
    while len(_session_order) > MAX_TOTAL_THREADS:
        victim = next(iter(_session_order))
        if victim == session_key:
            break
        ev_uid, ev_uname, ev_store = _session_order[victim]
        _cancel_profile_timer(victim)
        _schedule_profile_update(victim, ev_uname, ev_store, target_user_id=ev_uid, delay=0.0)
        _drop_session_state(victim)


def record_last_reaction(
    user_id: str,
    reaction_label: str,
    audience: Audience | None = None,
    *,
    thread_id: str | None = None,
) -> None:
    """継続スレッドの次ターンで参照できるよう、直前の自分のリアクションを記録する。"""
    session_key = make_session_key(user_id, thread_id)
    cleaned = (reaction_label or "").strip()
    if not cleaned:
        user_last_reactions.pop(session_key, None)
        return
    aud = audience if audience is not None else _UNKNOWN_AUDIENCE
    user_last_reactions[session_key] = (cleaned, aud)


def _truncate_history(session_key: str) -> None:
    audiences = _align_audiences(session_key)
    overflow = len(user_memories[session_key]) - MAX_HISTORY
    if overflow > 0:
        user_memories[session_key] = user_memories[session_key][-MAX_HISTORY:]
        user_memory_audiences[session_key] = audiences[-MAX_HISTORY:]
        user_analyzed_upto[session_key] = max(0, user_analyzed_upto.get(session_key, 0) - overflow)


def _visible_history(session_key: str, audience: Audience) -> list[dict]:
    """今の聴衆にも見えていた発言だけを返す。"""
    history = user_memories.get(session_key, [])
    audiences = _align_audiences(session_key)
    return [
        message
        for message, recorded in zip(history, audiences)
        if recorded.covers(audience)
    ]


def _session_is_public_only(session_key: str) -> bool:
    """このセッションの全発言が誰でも閲覧できるノートで交わされたか。

    home は配信範囲の違いで閲覧できる人は public と同じなので含める。
    プロフィール要約は発言内容をそのまま含むため、非公開の会話が
    1 つでも混ざっていれば更新しない。
    """
    return all(audience.is_public for audience in _align_audiences(session_key))


async def _update_user_profile_in_background(
    user_id: str,
    user_name: str,
    history: list,
    current_profile: str,
    current_intimacy: int,
    store: UserStore,
    *,
    delay: float = 5.0,
    refresh_from_store: bool = False,
) -> None:
    try:
        # 返信直後の連続リクエストによるクォータ超過(429)を避けるため少し待機
        if delay > 0:
            await asyncio.sleep(delay)

        update_lock = user_profile_update_locks.setdefault(user_id, asyncio.Lock())
        async with update_lock:
            profile = store.get_profile(user_id) if refresh_from_store else current_profile
            intimacy = store.get_intimacy(user_id) if refresh_from_store else current_intimacy
            analysis = await openrouter.analyze_user_interaction(
                history, profile, intimacy, user_name
            )
            new_profile = analysis.get("description")
            intimacy_change = analysis.get("intimacy_change", 0)

            if new_profile:
                store.set_profile(user_id, new_profile, user_name)
                logger.info("[%s] プロファイルを更新しました: %s", user_name, new_profile)

            if intimacy_change != 0:
                new_intimacy, applied = store.change_intimacy(user_id, intimacy_change, user_name)
                if applied:
                    logger.info(
                        "[%s] 親密度が変化しました: %d (%+d)",
                        user_name,
                        new_intimacy,
                        intimacy_change
                    )
                else:
                    logger.info(
                        "[%s] 親密度の上昇要求がありましたが、1日1回の制限のため適用されませんでした。(現在: %d)",
                        user_name,
                        new_intimacy
                    )
    except Exception:
        logger.error("[%s] プロファイル/親密度更新中にエラーが発生しました", user_name, exc_info=True)


def _cancel_profile_timer(session_key: str) -> None:
    _pending_profile_targets.pop(session_key, None)
    task = user_profile_timers.pop(session_key, None)
    if task is not None and not task.done():
        task.cancel()


def _schedule_profile_update(
    session_key: str,
    user_name: str,
    store: UserStore | None,
    current_profile: str | None = None,
    current_intimacy: int | None = None,
    *,
    target_user_id: str | None = None,
    delay: float = 5.0,
) -> asyncio.Task | None:
    """公開会話のみの未分析セッションがあればバックグラウンドでプロフィール/親密度更新を予約する。"""
    history = user_memories.get(session_key)
    if store is None or not history:
        return None
    upto = min(user_analyzed_upto.get(session_key, 0), len(history))
    if upto >= len(history):
        return None
    if not _session_is_public_only(session_key):
        logger.info("[%s] 非公開の会話を含むためプロフィール/親密度の更新をスキップします", user_name)
        return None

    uid = target_user_id if target_user_id is not None else session_key
    unanalyzed = list(history[upto:])
    user_analyzed_upto[session_key] = len(history)
    profile = store.get_profile(uid) if current_profile is None else current_profile
    intimacy = store.get_intimacy(uid) if current_intimacy is None else current_intimacy
    task = asyncio.create_task(
        _update_user_profile_in_background(
            uid,
            user_name,
            unanalyzed,
            profile,
            intimacy,
            store,
            delay=delay,
            refresh_from_store=True,
        )
    )
    _active_profile_update_tasks.add(task)
    task.add_done_callback(_active_profile_update_tasks.discard)
    return task


async def _debounced_profile_update_worker(
    session_key: str, user_id: str, user_name: str, store: UserStore
) -> None:
    try:
        if PROFILE_UPDATE_DELAY > 0:
            await asyncio.sleep(PROFILE_UPDATE_DELAY)
        lock = user_locks.setdefault(session_key, asyncio.Lock())
        async with lock:
            _pending_profile_targets.pop(session_key, None)
            _schedule_profile_update(
                session_key, user_name, store, target_user_id=user_id, delay=0.0
            )
    except asyncio.CancelledError:
        pass
    finally:
        current = asyncio.current_task()
        if user_profile_timers.get(session_key) is current:
            user_profile_timers.pop(session_key, None)
            _pending_profile_targets.pop(session_key, None)


def _schedule_debounced_profile_update(
    session_key: str, user_id: str, user_name: str, store: UserStore | None
) -> None:
    """reply 終了後、次の返信が無ければ一区切りとみなしてプロフィール更新を実行するタイマーを予約する。"""
    _cancel_profile_timer(session_key)
    history = user_memories.get(session_key)
    if store is None or not history:
        return
    upto = min(user_analyzed_upto.get(session_key, 0), len(history))
    if upto >= len(history):
        return
    _pending_profile_targets[session_key] = (user_id, user_name, store)
    user_profile_timers[session_key] = asyncio.create_task(
        _debounced_profile_update_worker(session_key, user_id, user_name, store)
    )


async def flush_pending_profile_updates(timeout: float = 5.0) -> None:
    """デバウンス待機中および実行中のプロフィール更新を即時フラッシュし、完了を待つ。"""
    pending = list(_pending_profile_targets.items())
    for session_key, (user_id, user_name, store) in pending:
        _cancel_profile_timer(session_key)
        lock = user_locks.setdefault(session_key, asyncio.Lock())
        if not lock.locked():
            async with lock:
                _schedule_profile_update(
                    session_key, user_name, store, target_user_id=user_id, delay=0.0
                )
        else:
            _schedule_profile_update(
                session_key, user_name, store, target_user_id=user_id, delay=0.0
            )

    tasks = [t for t in _active_profile_update_tasks if not t.done()]
    if tasks:
        _, pending_tasks = await asyncio.wait(tasks, timeout=timeout)
        for task in pending_tasks:
            task.cancel()


def clear_runtime_state() -> None:
    """インメモリ会話状態と待機中タイマーをすべて初期化する（主にテスト用）。"""
    for task in list(user_profile_timers.values()):
        if not task.done():
            task.cancel()
    for task in list(_active_profile_update_tasks):
        if not task.done():
            task.cancel()
    user_memories.clear()
    user_memory_audiences.clear()
    user_turns.clear()
    user_last_reactions.clear()
    user_analyzed_upto.clear()
    user_profile_timers.clear()
    _pending_profile_targets.clear()
    _active_profile_update_tasks.clear()
    user_profile_update_locks.clear()
    user_locks.clear()
    _session_order.clear()


async def run_llm(
    user_id: str,
    user_name: str,
    text: str,
    is_reply: bool = False,
    store: UserStore | None = None,
    image_urls: list[str] | None = None,
    has_sensitive_image: bool = False,
    intent_hint: str = "",
    audience: Audience | None = None,
    reply_context: str = "",
    user_intro_context: str = "",
    web_search_context: str = "",
    emoji_context: str = "",
    emoji_history_note: str = "",
    reaction_emoji_palette: str = "",
    image_retry_on_error: bool = False,
    web_search_executor: Callable[[str, str | None, str], Awaitable[tuple[str, bool]]] | None = None,
    web_search_hint: str = "",
    max_search_steps: int | None = None,
    thread_id: str | None = None,
) -> dict:
    """
    botから呼び出されるLLM実行関数。
    ユーザーIDと名前を受け取り、スレッド単位で会話履歴を管理し、行動アクションを含む辞書を返す。

    ``is_reply`` が True のときだけ同一スレッドの過去の会話履歴を引き継ぐ（スレッド継続）。
    False のときは新規の会話として対象セッションの履歴をリセットする。
    ``thread_id`` が指定されたときは ``(user_id, thread_id)`` 単位で独立した記憶・ターン数を管理する。

    ``audience`` は今回のノートの聴衆。履歴のうち、これより狭い聴衆に
    しか見えていなかった発言は LLM に渡さない。省略された場合は
    聴衆不明として扱い、public 以外の履歴を渡さない（fail-closed）。
    """
    global user_memories, user_locks

    current_audience = audience if audience is not None else _UNKNOWN_AUDIENCE
    session_key = make_session_key(user_id, thread_id)

    lock = user_locks.setdefault(session_key, asyncio.Lock())

    async with lock:
        _touch_and_evict_sessions(session_key, user_id, user_name, store)

        # 新規メンション（リプライではない）なら、未分析の前回会話を回収したうえで記憶を消去
        if not is_reply:
            _cancel_profile_timer(session_key)
            _schedule_profile_update(session_key, user_name, store, target_user_id=user_id)
            _reset_history(session_key)
            logger.debug("[%s] 新規メンションのため記憶をリセットしました (session=%s)", user_name, session_key)

        # LLMに「誰からのメッセージか」を意識させるために名前を差し込む
        display_text = text.strip() if text and text.strip() else ""
        if not display_text and image_urls:
            display_text = "（画像が送信されました）"

        base_prompt = f"[{user_name}さんからのメッセージ]\n{display_text}"
        current_prompt = base_prompt
        stored_prompt = base_prompt
        if image_urls:
            sensitive_suffix = (
                " (注: センシティブ指定されている画像です)"
                if has_sensitive_image
                else ""
            )
            current_prompt += f"\n[画像が添付されています]{sensitive_suffix}"
            stored_prompt += (
                "\n[このターンに画像が添付されていました（過去ターンの画像自体は再送されません）]"
                f"{sensitive_suffix}"
            )
        if emoji_history_note:
            stored_prompt += f"\n{emoji_history_note}"

        # 今回の聴衆にも見えていた履歴だけを使う
        visible_history = _visible_history(session_key, current_audience)

        # ターン数（往復回数）の計算（MAX_HISTORY で履歴を切り捨てても正しく進めるため専用カウンタを使う）
        current_turn = user_turns.get(session_key, 0) + 1

        # コスト爆発防止の安全弁（保険: MAX_TURNS往復を超えたら強制リアクション終了）
        if current_turn > MAX_TURNS:
            logger.info("[%s] 会話ターン数が安全上限(%d)に達したため、リアクションで会話を終了します", user_name, current_turn)
            _cancel_profile_timer(session_key)
            _schedule_profile_update(session_key, user_name, store, target_user_id=user_id)
            _reset_history(session_key)
            return {
                "action": "react",
                "reaction": "💤",
                "reply": "",
                "reason": "safety_turn_limit_reached",
            }

        # 履歴にはテキスト情報のみを保存（トークン肥大化と分析エラーを防ぐ）
        _append_turn(
            session_key,
            {"role": "user", "content": stored_prompt},
            current_audience,
        )
        messages_for_llm = visible_history + [{"role": "user", "content": current_prompt}]

        # ユーザープロフィールと親密度をストアから取得
        user_profile = ""
        intimacy = 0
        if store is not None:
            user_profile = store.get_profile(user_id)
            intimacy = store.get_intimacy(user_id)

        # 会話進行コンテキストの生成
        convo_context = f"現在この相手とのスレッドでのやりとりは {current_turn} ターン目です。"
        if not is_reply:
            convo_context += (
                " これは相手からの新規メンション（1ターン目の最初の呼びかけ）であり、"
                "あなたはまだ一度も返事をしていません。挨拶や短い言葉であっても、"
                "まずはリアクションだけで終わらせず言葉で返信（reply）してください。"
            )
        elif not visible_history and current_turn == 1:
            convo_context += (
                " これはこのスレッドでの最初のやり取り（1ターン目）であり、"
                "挨拶や短い返答であっても、まずはリアクションだけで終わらせず言葉で返信（reply）してください。"
            )
        else:
            last_reaction_entry = user_last_reactions.get(session_key)
            if last_reaction_entry is not None:
                last_label, last_aud = last_reaction_entry
                if last_label and last_aud.covers(current_audience):
                    convo_context += f" 直前の相手メッセージにあなたが付けたリアクションは {last_label} です。"
            if current_turn >= 4:
                convo_context += " 話題が一区切りついている場合は、無理に会話を続けず react（リアクションのみで終了）を選択してフェードアウトしてください。"

        try:
            search_history_blocks: list[str] = []
            if web_search_context:
                search_history_blocks.append(web_search_context)

            search_steps_used = 0
            empty_retried = False
            image_retried = False
            current_image_urls = image_urls
            max_steps = (
                config.WEB_SEARCH_MAX_STEPS
                if max_search_steps is None
                else max(0, max_search_steps)
            )
            can_search = web_search_executor is not None and max_steps > 0
            result: dict = {}

            while True:
                remaining = max(0, max_steps - search_steps_used)
                allow_search_now = can_search and remaining > 0
                combined_search_context = "\n\n".join(search_history_blocks)
                call_kwargs: dict = {
                    "user_profile": user_profile,
                    "intimacy": intimacy,
                    "image_urls": current_image_urls if search_steps_used == 0 else None,
                    "convo_context": convo_context,
                    "intent_hint": intent_hint,
                    "reply_context": reply_context,
                    "user_intro_context": user_intro_context,
                    "web_search_context": combined_search_context,
                }
                if emoji_context:
                    call_kwargs["emoji_context"] = emoji_context
                if reaction_emoji_palette:
                    call_kwargs["reaction_emoji_palette"] = reaction_emoji_palette
                if web_search_executor is not None or search_steps_used > 0:
                    call_kwargs.update(
                        allow_web_search=allow_search_now,
                        web_search_hint=web_search_hint if search_steps_used == 0 else "",
                        search_steps_remaining=remaining,
                        search_used=search_steps_used > 0,
                    )

                result = await openrouter.chat_with_history(
                    messages_for_llm,
                    **call_kwargs,
                )

                reason_str = str(result.get("reason") or "")
                if (
                    image_retry_on_error
                    and not image_retried
                    and current_image_urls
                    and search_steps_used == 0
                    and (reason_str == "empty_content" or reason_str.startswith("status_4"))
                ):
                    image_retried = True
                    current_image_urls = None
                    logger.warning(
                        "[%s] 絵文字画像付きLLM呼び出しが失敗(%s)したため、テキストのみで1回リトライします",
                        user_name,
                        reason_str,
                    )
                    continue

                if (
                    result.get("action") == "search"
                    and allow_search_now
                    and web_search_executor is not None
                ):
                    query = str(result.get("query") or "").strip()
                    if not query:
                        can_search = False
                        continue
                    time_range = result.get("time_range")
                    topic = str(result.get("topic") or "general")
                    search_steps_used += 1
                    logger.info(
                        "[%s] 自律Web検索を実行 (%d/%d): query=%r, time_range=%s, topic=%s",
                        user_name,
                        search_steps_used,
                        max_steps,
                        query,
                        time_range,
                        topic,
                    )
                    feedback_text, can_continue = await web_search_executor(
                        query, time_range, topic
                    )
                    if not can_continue:
                        can_search = False
                    search_history_blocks.append(
                        f"### 検索結果 ({search_steps_used}/{max_steps}回目)\n{feedback_text}"
                    )
                    continue

                if (
                    result.get("reason") == "empty_content"
                    and (search_steps_used > 0 or allow_search_now)
                    and not empty_retried
                ):
                    empty_retried = True
                    can_search = False
                    logger.warning(
                        "[%s] LLM応答が空だったため、回答専用モードで1回リトライします (search_steps_used=%d)",
                        user_name,
                        search_steps_used,
                    )
                    continue

                break

            if result.get("action") == "search":
                result = {
                    "action": "reply",
                    "reaction": "❓",
                    "reply": "いろいろ調べてみたんだけど、うまくまとめられなかったみたい……",
                    "reason": "search_step_limit_fallback",
                }

            if search_steps_used > 0:
                result = dict(result)
                result["used_web_search"] = True

            action = result.get("action", "reply")
            reply_text = result.get("reply", "")

            if action == "reply":
                _append_turn(
                    session_key,
                    {"role": "assistant", "content": reply_text},
                    current_audience,
                )
                user_turns[session_key] = current_turn
                # 記憶が上限を超えたら、古いものから忘れる
                _truncate_history(session_key)
                _schedule_debounced_profile_update(session_key, user_id, user_name, store)
            elif action in ("react", "none"):
                # 会話がフェードアウト（終了）したため、タイマーを止めて未分析分を即座に更新
                _cancel_profile_timer(session_key)
                _schedule_profile_update(
                    session_key,
                    user_name,
                    store,
                    user_profile,
                    intimacy,
                    target_user_id=user_id,
                )
                # 会話終了につきメモリをクリア
                _reset_history(session_key)

            return result
        except Exception:
            logger.error("[%s] LLM処理中に予期しないエラーが発生しました", user_name, exc_info=True)
            if user_memories.get(session_key):
                _drop_last_turn(session_key)
            return {
                "action": "reply",
                "reaction": "⚠️",
                "reply": "ごめん、いまちょっと調子が悪いみたい……少し時間をおいてまた話しかけてね",
                "reason": "run_llm_exception",
            }
