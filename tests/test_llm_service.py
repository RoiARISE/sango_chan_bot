"""Unit tests for the conversation memory in ``src.services.llm``.

``run_llm`` keeps per-user history in module globals, so every test starts from a
clean slate. The OpenRouter call is replaced with an ``AsyncMock``: no test
touches the network.
"""

from __future__ import annotations

import asyncio
from unittest import mock

import pytest

import src.services.llm as llm
from src.utils import Audience


@pytest.fixture(autouse=True)
def clean_memory():
    llm.clear_runtime_state()
    yield
    llm.clear_runtime_state()


async def test_new_mention_resets_history_and_records_reply(store):
    llm.user_memories["user-1"] = [{"role": "user", "content": "前の会話"}]
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "やあ", "reason": ""}
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        result = await llm.run_llm("user-1", "みー", "こんにちは", store=store)

    assert result["reply"] == "やあ"
    history = llm.user_memories["user-1"]
    assert [message["role"] for message in history] == ["user", "assistant"]
    assert "[みーさんからのメッセージ]\nこんにちは" in history[0]["content"]
    assert history[1]["content"] == "やあ"


async def test_reply_keeps_existing_history():
    llm.user_memories["user-1"] = [
        {"role": "user", "content": "前の質問"},
        {"role": "assistant", "content": "前の返事"},
    ]
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "続き", "reason": ""}
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        await llm.run_llm("user-1", "みー", "続きの話", is_reply=True)

    history = llm.user_memories["user-1"]
    assert history[0]["content"] == "前の質問"
    assert history[-1] == {"role": "assistant", "content": "続き"}


async def test_history_is_truncated_to_max_history():
    llm.user_memories["user-1"] = [
        {"role": "user", "content": f"過去{i}"} for i in range(llm.MAX_HISTORY)
    ]
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "最新", "reason": ""}
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        await llm.run_llm("user-1", "みー", "新しい話", is_reply=True)

    history = llm.user_memories["user-1"]
    assert len(history) == llm.MAX_HISTORY
    assert history[-1] == {"role": "assistant", "content": "最新"}


async def test_turn_limit_ends_with_a_reaction(store):
    store.set_profile("user-1", "猫が好き", "みー")
    store.change_intimacy("user-1", 1, "みー")
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "返事", "reason": ""}
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        for turn in range(1, 9):
            result = await llm.run_llm(
                "user-1",
                "みー",
                f"メッセージ{turn}",
                is_reply=(turn > 1),
                store=store,
                audience=Audience("public"),
            )
            assert result["action"] == "reply"

        result = await llm.run_llm(
            "user-1",
            "みー",
            "まだ話す？",
            is_reply=True,
            store=store,
            audience=Audience("public"),
        )
        await asyncio.sleep(0)

    assert result == {
        "action": "react",
        "reaction": "💤",
        "reply": "",
        "reason": "safety_turn_limit_reached",
    }
    assert chat.await_count == 8
    update.assert_awaited_once()
    uid, uname, history_arg, prof_arg, intimacy_arg, store_arg = update.await_args.args
    assert (uid, uname, prof_arg, intimacy_arg, store_arg) == ("user-1", "みー", "猫が好き", 1, store)
    assert len(history_arg) == llm.MAX_HISTORY
    assert llm.user_memories["user-1"] == []
    assert llm.user_turns["user-1"] == 0
    # 8往復目は convo_context に「8 ターン目」と伝わっていることも確認
    assert "8 ターン目" in chat.await_args_list[-1].kwargs["convo_context"]


async def test_new_mention_resets_turn_counter_after_long_conversation():
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "返事", "reason": ""}
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        for turn in range(1, 9):
            await llm.run_llm("user-1", "みー", f"m{turn}", is_reply=(turn > 1))

        assert llm.user_turns["user-1"] == 8

        # 新規メンションなら1ターン目からやり直せる
        result = await llm.run_llm("user-1", "みー", "別の話", is_reply=False)

    assert result["action"] == "reply"
    assert llm.user_turns["user-1"] == 1
    assert "1 ターン目" in chat.await_args_list[-1].kwargs["convo_context"]


async def test_concurrent_new_mention_during_turn_8_resets_inside_lock():
    turn8_entered = asyncio.Event()
    release_turn8 = asyncio.Event()

    async def fake_chat(messages, **kwargs):
        if "m8" in messages[-1]["content"]:
            turn8_entered.set()
            await release_turn8.wait()
            return {"action": "reply", "reaction": "❤️", "reply": "8回目の返事", "reason": ""}
        return {"action": "reply", "reaction": "❤️", "reply": "新しい返事", "reason": ""}

    chat = mock.AsyncMock(side_effect=fake_chat)

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        for turn in range(1, 8):
            await llm.run_llm("user-1", "みー", f"m{turn}", is_reply=(turn > 1))

        task8 = asyncio.create_task(llm.run_llm("user-1", "みー", "m8", is_reply=True))
        await turn8_entered.wait()

        task_new = asyncio.create_task(llm.run_llm("user-1", "みー", "別の話", is_reply=False))
        await asyncio.sleep(0)

        release_turn8.set()
        res8, res_new = await asyncio.gather(task8, task_new)

    assert res8["action"] == "reply"
    assert res_new["action"] == "reply"
    assert res_new["reply"] == "新しい返事"
    assert llm.user_turns["user-1"] == 1
    assert len(llm.user_memories["user-1"]) == 2
    assert "別の話" in llm.user_memories["user-1"][0]["content"]
    assert llm.user_memories["user-1"][1]["content"] == "新しい返事"


async def test_llm_error_does_not_increment_turn_counter():
    chat = mock.AsyncMock(
        side_effect=[
            {"action": "reply", "reaction": "❤️", "reply": "1回目", "reason": ""},
            RuntimeError("upstream down"),
            {"action": "reply", "reaction": "❤️", "reply": "リトライ成功", "reason": ""},
        ]
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        await llm.run_llm("user-1", "みー", "こんにちは", is_reply=False)
        assert llm.user_turns["user-1"] == 1

        err_result = await llm.run_llm("user-1", "みー", "失敗する話", is_reply=True)
        assert err_result["reason"] == "run_llm_exception"
        assert llm.user_turns["user-1"] == 1

        ok_result = await llm.run_llm("user-1", "みー", "リトライ", is_reply=True)
        assert ok_result["action"] == "reply"
        assert llm.user_turns["user-1"] == 2


@pytest.mark.parametrize("action", ["react", "none"])
async def test_fade_out_clears_history_and_updates_profile(action, store):
    llm.user_memories["user-1"] = [{"role": "user", "content": "こんにちは"}]
    llm.user_memory_audiences["user-1"] = [Audience("public")]
    chat = mock.AsyncMock(
        return_value={"action": action, "reaction": "👍", "reply": "", "reason": "done"}
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        result = await llm.run_llm(
            "user-1", "みー", "うん", is_reply=True, store=store, audience=Audience("public")
        )
        await asyncio.sleep(0)

    assert result["action"] == action
    assert llm.user_memories["user-1"] == []
    update.assert_awaited_once()


async def test_llm_errors_remove_the_pending_user_message():
    chat = mock.AsyncMock(side_effect=RuntimeError("upstream down"))

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        result = await llm.run_llm("user-1", "みー", "こんにちは")

    assert result["reason"] == "run_llm_exception"
    assert "upstream down" not in result["reply"]
    assert "調子が悪い" in result["reply"]
    assert llm.user_memories["user-1"] == []


async def test_empty_text_with_image_gets_a_placeholder():
    llm.user_memories["user-1"] = []
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "かわいい", "reason": ""}
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        await llm.run_llm(
            "user-1",
            "みー",
            "",
            image_urls=["https://media.example/a.png"],
            has_sensitive_image=True,
        )

    prompt = chat.await_args.args[0][0]["content"]
    assert "（画像が送信されました）" in prompt
    assert "センシティブ" in prompt


async def test_profile_update_writes_description_and_intimacy(store):
    analysis = mock.AsyncMock(return_value={"description": "チョコ好き", "intimacy_change": 2})

    with mock.patch.object(llm.asyncio, "sleep", mock.AsyncMock()), \
         mock.patch.object(llm.openrouter, "analyze_user_interaction", analysis):
        await llm._update_user_profile_in_background(
            "user-1", "みー", [{"role": "user", "content": "こんにちは"}], "", 0, store
        )

    assert store.get_profile("user-1") == "チョコ好き"
    assert store.get_intimacy("user-1") == 2


async def test_profile_update_ignores_empty_description(store):
    analysis = mock.AsyncMock(return_value={"description": "", "intimacy_change": 0})

    with mock.patch.object(llm.asyncio, "sleep", mock.AsyncMock()), \
         mock.patch.object(llm.openrouter, "analyze_user_interaction", analysis):
        await llm._update_user_profile_in_background(
            "user-1", "みー", [], "既存", 0, store
        )

    assert store.get_profile("user-1") == ""


async def test_profile_update_swallows_errors(store):
    analysis = mock.AsyncMock(side_effect=RuntimeError("analysis down"))

    with mock.patch.object(llm.asyncio, "sleep", mock.AsyncMock()), \
         mock.patch.object(llm.openrouter, "analyze_user_interaction", analysis):
        await llm._update_user_profile_in_background(
            "user-1", "みー", [], "", 0, store
        )

    assert store.get_profile("user-1") == ""


async def test_reply_session_updates_profile_after_debounce_delay(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "それはいいね", "reason": ""}
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 0.01), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        result = await llm.run_llm(
            "user-1",
            "みー",
            "猫が好きなんです",
            is_reply=False,
            store=store,
            audience=Audience("public"),
        )
        assert result["action"] == "reply"
        update.assert_not_awaited()

        await asyncio.sleep(0.04)

    update.assert_awaited_once()
    uid, uname, history_arg, _, _, store_arg = update.await_args.args
    assert (uid, uname, store_arg) == ("user-1", "みー", store)
    assert [m["role"] for m in history_arg] == ["user", "assistant"]
    assert "猫が好きなんです" in history_arg[0]["content"]
    assert history_arg[1]["content"] == "それはいいね"
    assert update.await_args.kwargs["delay"] == 0.0
    # スレッド継続のため履歴自体は残しつつ、分析済み位置が進んでいること
    assert len(llm.user_memories["user-1"]) == 2
    assert llm.user_analyzed_upto["user-1"] == 2


async def test_consecutive_replies_debounce_and_analyze_once(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "なるほど", "reason": ""}
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 0.03), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        await llm.run_llm(
            "user-1", "みー", "話1", is_reply=False, store=store, audience=Audience("public")
        )
        await asyncio.sleep(0.01)
        await llm.run_llm(
            "user-1", "みー", "話2", is_reply=True, store=store, audience=Audience("public")
        )
        await asyncio.sleep(0.06)

    update.assert_awaited_once()
    history_arg = update.await_args.args[2]
    assert len(history_arg) == 4
    assert "話1" in history_arg[0]["content"]
    assert "話2" in history_arg[2]["content"]


async def test_resuming_thread_after_debounce_only_analyzes_new_turns(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "返事", "reason": ""}
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 0.01), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        await llm.run_llm(
            "user-1", "みー", "古い話", is_reply=False, store=store, audience=Audience("public")
        )
        await asyncio.sleep(0.04)
        assert update.await_count == 1

        await llm.run_llm(
            "user-1", "みー", "新しい話", is_reply=True, store=store, audience=Audience("public")
        )
        await asyncio.sleep(0.04)

    assert update.await_count == 2
    second_history = update.await_args_list[1].args[2]
    assert len(second_history) == 2
    assert "新しい話" in second_history[0]["content"]
    assert all("古い話" not in m["content"] for m in second_history)


async def test_new_mention_flushes_pending_reply_session_before_reset(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "やあ", "reason": ""}
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 60.0), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        await llm.run_llm(
            "user-1", "みー", "前の会話", is_reply=False, store=store, audience=Audience("public")
        )
        update.assert_not_awaited()

        await llm.run_llm(
            "user-1", "みー", "別の新しい話", is_reply=False, store=store, audience=Audience("public")
        )
        await asyncio.sleep(0)

    update.assert_awaited_once()
    flushed_history = update.await_args.args[2]
    assert len(flushed_history) == 2
    assert "前の会話" in flushed_history[0]["content"]
    assert len(llm.user_memories["user-1"]) == 2
    assert "別の新しい話" in llm.user_memories["user-1"][0]["content"]
    assert llm.user_turns["user-1"] == 1
    assert llm.user_analyzed_upto["user-1"] == 0


async def test_fade_out_after_reply_cancels_debounce_timer_without_double_update(store):
    chat = mock.AsyncMock(
        side_effect=[
            {"action": "reply", "reaction": "❤️", "reply": "続き", "reason": ""},
            {"action": "react", "reaction": "👍", "reply": "", "reason": "done"},
        ]
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 0.01), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        await llm.run_llm(
            "user-1", "みー", "最初の話", is_reply=False, store=store, audience=Audience("public")
        )
        await llm.run_llm(
            "user-1", "みー", "ありがとう", is_reply=True, store=store, audience=Audience("public")
        )
        await asyncio.sleep(0.04)

    update.assert_awaited_once()
    history_arg = update.await_args.args[2]
    assert len(history_arg) == 3
    assert "最初の話" in history_arg[0]["content"]
    assert "ありがとう" in history_arg[2]["content"]


async def test_overlapping_background_updates_run_serially_with_fresh_store_state(store):
    seen_profiles: list[tuple[str, int]] = []
    first_started = asyncio.Event()

    async def fake_analyze(history, current_profile, current_intimacy, user_name):
        seen_profiles.append((current_profile, current_intimacy))
        if len(seen_profiles) == 1:
            first_started.set()
            await asyncio.sleep(0.02)
            return {"description": "一次情報", "intimacy_change": 1}
        return {"description": f"{current_profile}＋二次情報", "intimacy_change": 0}

    with mock.patch.object(llm.openrouter, "analyze_user_interaction", side_effect=fake_analyze):
        llm._append_turn("user-1", {"role": "user", "content": "話1"}, Audience("public"))
        t1 = llm._schedule_profile_update("user-1", "みー", store, delay=0.0)
        await first_started.wait()

        llm._append_turn("user-1", {"role": "user", "content": "話2"}, Audience("public"))
        t2 = llm._schedule_profile_update("user-1", "みー", store, delay=0.0)
        await asyncio.gather(t1, t2)

    assert seen_profiles == [("", 0), ("一次情報", 1)]
    assert store.get_profile("user-1") == "一次情報＋二次情報"
    assert store.get_intimacy("user-1") == 1


async def test_flush_pending_profile_updates_runs_waiting_timers_on_shutdown(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "おはよう", "reason": ""}
    )
    analysis = mock.AsyncMock(return_value={"description": "朝型", "intimacy_change": 1})

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 60.0), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm.openrouter, "analyze_user_interaction", analysis):
        await llm.run_llm(
            "user-1", "みー", "おはよう！", is_reply=False, store=store, audience=Audience("public")
        )
        assert "user-1" in llm.user_profile_timers
        assert store.get_profile("user-1") == ""

        await llm.flush_pending_profile_updates(timeout=1.0)

    analysis.assert_awaited_once()
    assert store.get_profile("user-1") == "朝型"
    assert store.get_intimacy("user-1") == 1
    assert "user-1" not in llm.user_profile_timers


async def test_new_mention_convo_context_encourages_reply():
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "💤", "reply": "おやすみー", "reason": "greeting"}
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        await llm.run_llm("user-1", "みー", "おやすみ", is_reply=False)

    convo_context = chat.await_args.kwargs["convo_context"]
    assert "1 ターン目" in convo_context
    assert "新規メンション" in convo_context
    assert "言葉で返信（reply）" in convo_context
    assert "フェードアウト" not in convo_context


async def test_reply_turn_4_convo_context_encourages_fadeout():
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "うん", "reason": "ok"}
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        for turn in range(1, 5):
            await llm.run_llm("user-1", "みー", f"話{turn}", is_reply=(turn > 1))

    convo_context = chat.await_args_list[-1].kwargs["convo_context"]
    assert "4 ターン目" in convo_context
    assert "フェードアウト" in convo_context
    assert "新規メンション" not in convo_context


async def test_reply_context_is_passed_without_polluting_history_or_profile(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "きれいだね", "reason": "ok"}
    )
    update = mock.AsyncMock()
    third_party_ctx = "[アリス]: 第三者の秘密じゃない公開発言"

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 0.01), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        await llm.run_llm(
            "user-1",
            "みー",
            "これどう思う？",
            is_reply=False,
            store=store,
            audience=Audience("public"),
            reply_context=third_party_ctx,
        )
        await asyncio.sleep(0.04)

    assert chat.await_args.kwargs["reply_context"] == third_party_ctx
    assert all(third_party_ctx not in m["content"] for m in llm.user_memories["user-1"])
    update.assert_awaited_once()
    analyzed_history = update.await_args.args[2]
    assert all("アリス" not in m["content"] for m in analyzed_history)


async def test_user_intro_context_is_passed_without_polluting_history_or_profile(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "紅茶が好きな人だよ", "reason": "intro"}
    )
    update = mock.AsyncMock()
    intro_ctx = "対象種別: FF内の別ユーザー\n公開表示名: アリス\nMisskeyプロフィール(bio): 紅茶派"

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 0.01), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        await llm.run_llm(
            "user-1",
            "みー",
            "アリスさんってどんな人？",
            is_reply=False,
            store=store,
            audience=Audience("public"),
            user_intro_context=intro_ctx,
        )
        await asyncio.sleep(0.04)

    assert chat.await_args.kwargs["user_intro_context"] == intro_ctx
    assert all(intro_ctx not in m["content"] for m in llm.user_memories["user-1"])
    assert all("紅茶派" not in m["content"] for m in llm.user_memories["user-1"])
    update.assert_awaited_once()
    analyzed_history = update.await_args.args[2]
    assert all("紅茶派" not in m["content"] for m in analyzed_history)


async def test_web_search_context_is_passed_without_polluting_history_or_profile(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "明日は晴れみたいだよ", "reason": "search"}
    )
    update = mock.AsyncMock()
    search_ctx = "検索クエリ: 明日の天気\n検索結果（抜粋・URL省略）:\n1. 気象情報: 関東は晴れマーク"

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 0.01), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        await llm.run_llm(
            "user-1",
            "みー",
            "明日の天気を調べて",
            is_reply=False,
            store=store,
            audience=Audience("public"),
            web_search_context=search_ctx,
        )
        await asyncio.sleep(0.04)

    assert chat.await_args.kwargs["web_search_context"] == search_ctx
    assert all(search_ctx not in m["content"] for m in llm.user_memories["user-1"])
    assert all("関東は晴れマーク" not in m["content"] for m in llm.user_memories["user-1"])
    update.assert_awaited_once()
    analyzed_history = update.await_args.args[2]
    assert all("関東は晴れマーク" not in m["content"] for m in analyzed_history)


async def test_autonomous_web_search_loop_runs_followups_without_polluting_memory(store):
    chat = mock.AsyncMock(
        side_effect=[
            {
                "action": "search",
                "query": "Claude 最新 2026",
                "time_range": "month",
                "topic": "general",
                "reason": "initial",
            },
            {
                "action": "search",
                "query": "Claude release December 2026",
                "time_range": "week",
                "topic": "news",
                "reason": "refine",
            },
            {
                "action": "reply",
                "reaction": "🔍",
                "reply": "調べたよ、新しいモデルが出てるみたい",
                "reason": "done",
            },
        ]
    )
    executor = mock.AsyncMock(
        side_effect=[
            ("検索結果1: 2026年2月の古い記事スニペット", True),
            ("検索結果2: 2026年12月の最新公式スニペット", True),
        ]
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 0.01), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        result = await llm.run_llm(
            "user-1",
            "みー",
            "Claudeの最新モデルって？",
            is_reply=False,
            store=store,
            audience=Audience("public"),
            web_search_executor=executor,
            web_search_hint="Claudeの最新モデル",
            max_search_steps=3,
        )
        await asyncio.sleep(0.04)

    assert result["action"] == "reply"
    assert result["used_web_search"] is True
    assert executor.await_count == 2
    assert executor.await_args_list[0].args == ("Claude 最新 2026", "month", "general")
    assert executor.await_args_list[1].args == ("Claude release December 2026", "week", "news")

    # 1回目だけ hint を渡し、2回目以降は消去して無限強制検索を防ぐ
    assert chat.await_args_list[0].kwargs["web_search_hint"] == "Claudeの最新モデル"
    assert chat.await_args_list[0].kwargs["search_steps_remaining"] == 3
    assert chat.await_args_list[1].kwargs["web_search_hint"] == ""
    assert chat.await_args_list[1].kwargs["search_steps_remaining"] == 2
    assert chat.await_args_list[2].kwargs["search_used"] is True

    # 検索結果は会話 messages ではなく web_search_context（システムプロンプト側）に累積される
    assert "2026年2月の古い記事スニペット" in chat.await_args_list[1].kwargs["web_search_context"]
    assert "2026年12月の最新公式スニペット" in chat.await_args_list[2].kwargs["web_search_context"]
    for call in chat.await_args_list:
        passed_msgs = call.args[0]
        assert len(passed_msgs) == 1
        assert all("[Web検索を実行" not in m["content"] for m in passed_msgs)

    # 記憶にはユーザー発言と最終返信だけが残り、中間検索スニペットは混入しない
    mem_contents = [m["content"] for m in llm.user_memories["user-1"]]
    assert len(mem_contents) == 2
    assert all("古い記事スニペット" not in c and "最新公式スニペット" not in c for c in mem_contents)
    update.assert_awaited_once()
    analyzed = update.await_args.args[2]
    assert all("スニペット" not in m["content"] for m in analyzed)


async def test_autonomous_web_search_retries_once_on_empty_content(store):
    chat = mock.AsyncMock(
        side_effect=[
            {"action": "search", "query": "東京 天気 2026年12月29日", "time_range": "day", "topic": "general", "reason": "1"},
            {"action": "reply", "reaction": "❓", "reply": "うーん、うまく言葉が出てこなかったみたい……", "reason": "empty_content"},
            {"action": "reply", "reaction": "☀️", "reply": "今日の東京は晴れみたいだよ", "reason": "recovered"},
        ]
    )
    executor = mock.AsyncMock(return_value=("検索結果: 東京は晴れ", True))

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        result = await llm.run_llm(
            "user-1",
            "みー",
            "今日の東京の天気 検索",
            is_reply=False,
            store=store,
            audience=Audience("public"),
            web_search_executor=executor,
            max_search_steps=3,
        )

    assert executor.await_count == 1
    assert chat.await_count == 3
    # リトライ時は allow_web_search=False で検索結果を引き継いで最終回答を救済する
    assert chat.await_args_list[2].kwargs["allow_web_search"] is False
    assert "検索結果: 東京は晴れ" in chat.await_args_list[2].kwargs["web_search_context"]
    assert result["reply"] == "今日の東京は晴れみたいだよ"
    assert result["used_web_search"] is True


async def test_emoji_context_not_saved_to_memory_and_retries_without_image_on_400(store):
    chat = mock.AsyncMock(
        side_effect=[
            {"action": "reply", "reaction": "⚠️", "reply": "何かがおかしいかも…", "reason": "status_400"},
            {"action": "reply", "reaction": ":blob_03:", "reply": "ふとんねこかわいいね", "reason": "recovered"},
        ]
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm, "PROFILE_UPDATE_DELAY", 0.01), \
         mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        result = await llm.run_llm(
            "user-1",
            "みー",
            ":blob_03:",
            is_reply=False,
            store=store,
            image_urls=["https://cdn.example/blob_03.gif"],
            audience=Audience("public"),
            emoji_context="絵文字秘密説明: 布団の猫",
            reaction_emoji_palette="- :blob_03: — 布団にくるまる猫",
            image_retry_on_error=True,
        )
        await asyncio.sleep(0.04)

    assert chat.await_count == 2
    assert chat.await_args_list[0].kwargs["image_urls"] == ["https://cdn.example/blob_03.gif"]
    assert chat.await_args_list[1].kwargs["image_urls"] is None
    assert chat.await_args_list[1].kwargs["emoji_context"] == "絵文字秘密説明: 布団の猫"
    assert result["reply"] == "ふとんねこかわいいね"

    # 絵文字補助コンテキスト・パレットは履歴やプロフィール分析に混入しない
    assert all("絵文字秘密説明" not in m["content"] for m in llm.user_memories["user-1"])
    update.assert_awaited_once()
    analyzed = update.await_args.args[2]
    assert all("絵文字秘密説明" not in m["content"] for m in analyzed)


async def test_autonomous_web_search_enforces_max_steps_and_disables_further_search(store):
    chat = mock.AsyncMock(
        side_effect=[
            {"action": "search", "query": "q1", "time_range": None, "topic": "general", "reason": "1"},
            {"action": "search", "query": "q2", "time_range": None, "topic": "general", "reason": "2"},
            {"action": "search", "query": "q3", "time_range": None, "topic": "general", "reason": "3"},
            {"action": "reply", "reaction": "❤️", "reply": "ここまでしかわからなかったよ", "reason": "final"},
        ]
    )
    executor = mock.AsyncMock(return_value=("結果", True))

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        result = await llm.run_llm(
            "user-1",
            "みー",
            "調べて",
            is_reply=False,
            store=store,
            audience=Audience("public"),
            web_search_executor=executor,
            max_search_steps=3,
        )

    assert executor.await_count == 3
    assert chat.await_count == 4
    # 4回目の呼び出しでは allow_web_search=False が強制される
    assert chat.await_args_list[3].kwargs["allow_web_search"] is False
    assert chat.await_args_list[3].kwargs["search_steps_remaining"] == 0
    assert result["reply"] == "ここまでしかわからなかったよ"


async def test_autonomous_web_search_idle_on_casual_chat(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "おはよう！", "reason": "chat"}
    )
    executor = mock.AsyncMock(side_effect=AssertionError("executor must not be called"))

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        result = await llm.run_llm(
            "user-1",
            "みー",
            "おはよう",
            is_reply=False,
            store=store,
            audience=Audience("public"),
            web_search_executor=executor,
        )

    assert result["reply"] == "おはよう！"
    assert not result.get("used_web_search")


async def test_image_turn_stores_past_tense_marker_emoji_note_and_last_reaction(store):
    chat = mock.AsyncMock(
        side_effect=[
            {"action": "reply", "reaction": ":polarbear:", "reply": "しろくまだね", "reason": "ok"},
            {"action": "reply", "reaction": "👀", "reply": "3Dの白いシロクマだったよ", "reason": "ok"},
            {"action": "reply", "reaction": "❤️", "reply": "こんにちは", "reason": "ok"},
        ]
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        await llm.run_llm(
            "user-1",
            "みー",
            ":polarbear:",
            is_reply=False,
            store=store,
            image_urls=["https://cdn.example/polarbear.png"],
            audience=Audience("home"),
            emoji_history_note="[カスタム絵文字の参考説明: :polarbear:=3D風の白いシロクマ]",
        )
        llm.record_last_reaction("user-1", ":polarbear:（3D風の白いシロクマ）", Audience("home"))

        # 2ターン目（継続リプライ）
        await llm.run_llm(
            "user-1",
            "みー",
            "どんなのが見えてるの？",
            is_reply=True,
            store=store,
            audience=Audience("home"),
        )

        # 3ターン目（新規メンションでリセットされる）
        await llm.run_llm(
            "user-1",
            "みー",
            "やあ",
            is_reply=False,
            store=store,
            audience=Audience("home"),
        )

    # 1ターン目の LLM 送信本文には現在形の画像添付マーカーが入る
    turn1_sent = chat.await_args_list[0].args[0][-1]["content"]
    assert "[画像が添付されています]" in turn1_sent

    # 2ターン目の履歴には過去形マーカー＋カスタム絵文字説明が残り、convo_context に直前リアクションが入る
    turn2_messages = chat.await_args_list[1].args[0]
    assert "過去ターンの画像自体は再送されません" in turn2_messages[0]["content"]
    assert "[カスタム絵文字の参考説明: :polarbear:=3D風の白いシロクマ]" in turn2_messages[0]["content"]
    assert "[画像が添付されています]" not in turn2_messages[0]["content"]
    assert "直前の相手メッセージにあなたが付けたリアクションは :polarbear:（3D風の白いシロクマ）" in chat.await_args_list[1].kwargs["convo_context"]

    # 新規メンションでは直前リアクションは引き継がない
    assert "直前の相手メッセージにあなたが付けたリアクション" not in chat.await_args_list[2].kwargs["convo_context"]


async def test_thread_scoped_sessions_isolate_history_and_turn_limits(store):
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "うんうん", "reason": "ok"}
    )

    with mock.patch.object(llm.openrouter, "chat_with_history", chat):
        # スレッドAで MAX_TURNS (8) 往復消費
        for i in range(llm.MAX_TURNS):
            await llm.run_llm(
                "user-1",
                "みー",
                f"スレッドAの話題{i}",
                is_reply=(i > 0),
                store=store,
                audience=Audience("public"),
                thread_id="thread-A",
            )

        # スレッドBでは1ターン目として独立開始し、スレッドAの履歴も混ざらない
        res_b = await llm.run_llm(
            "user-1",
            "みー",
            "スレッドBの新しい話",
            is_reply=True,
            store=store,
            audience=Audience("public"),
            thread_id="thread-B",
        )
        # スレッドAの9ターン目は上限でフェードアウト
        res_a9 = await llm.run_llm(
            "user-1",
            "みー",
            "まだ続けるよ",
            is_reply=True,
            store=store,
            audience=Audience("public"),
            thread_id="thread-A",
        )

    assert res_b["action"] == "reply"
    assert res_a9["reason"] == "safety_turn_limit_reached"
    b_call = chat.await_args_list[-1]
    assert len(b_call.args[0]) == 1
    assert "スレッドA" not in b_call.args[0][0]["content"]
    assert "1 ターン目" in b_call.kwargs["convo_context"]
    assert "言葉で返信" in b_call.kwargs["convo_context"]


async def test_thread_lru_evicts_oldest_session_and_flushes_profile(store, monkeypatch):
    monkeypatch.setattr(llm, "MAX_THREADS_PER_USER", 2)
    monkeypatch.setattr(llm, "PROFILE_UPDATE_DELAY", 60.0)
    chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "へー", "reason": "ok"}
    )
    update = mock.AsyncMock()

    with mock.patch.object(llm.openrouter, "chat_with_history", chat), \
         mock.patch.object(llm, "_update_user_profile_in_background", update):
        await llm.run_llm("user-1", "みー", "話題1", is_reply=False, store=store, audience=Audience("public"), thread_id="t1")
        await llm.run_llm("user-1", "みー", "話題2", is_reply=False, store=store, audience=Audience("public"), thread_id="t2")
        await llm.run_llm("user-1", "みー", "話題3", is_reply=False, store=store, audience=Audience("public"), thread_id="t3")
        await asyncio.sleep(0.02)

    assert not llm.has_session_history("user-1", "t1")
    assert llm.has_session_history("user-1", "t2")
    assert llm.has_session_history("user-1", "t3")
    update.assert_awaited_once()
    assert "話題1" in update.await_args.args[2][0]["content"]
