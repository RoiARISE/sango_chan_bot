"""Behavioural tests for ``src.handlers.mention.MentionHandler``.

The handler is the largest piece of the bot. The tests drive each command with a
recording Misskey double and check the note parameters that actually leave the
process: reply target, visibility, content warning hand-off, text shaping and
who is allowed to run each command.
"""

from __future__ import annotations

import asyncio
from unittest import mock

import pytest

import fakes
import src.handlers.mention as mention


# ---------------------------------------------------------------------------
# reply parameter construction
# ---------------------------------------------------------------------------


def test_reply_kwargs_copies_note_id_and_visibility(handler):
    note = fakes.note(nid="n1", visibility="public")
    params = handler._get_reply_kwargs(note, "やあ")

    assert params["text"] == "やあ"
    assert params["reply_id"] == "n1"
    assert params["visibility"] == "public"
    assert "visible_user_ids" not in params


def test_reply_kwargs_narrows_followers_to_the_author(handler):
    note = fakes.note(nid="n1", user_id="author", visibility="followers")
    params = handler._get_reply_kwargs(note, "やあ")

    assert params["visibility"] == "specified"
    assert params["visible_user_ids"] == ["author"]


def test_reply_kwargs_falls_back_for_blank_text(handler):
    params = handler._get_reply_kwargs(fakes.note(), "   ")
    assert params["text"] == "……？"


def test_reply_kwargs_truncates_long_text(handler):
    params = handler._get_reply_kwargs(fakes.note(), "あ" * 3500)

    assert len(params["text"]) == 3000
    assert params["text"].endswith("（※文字数制限のため途中までを表示しています）")


def test_reply_kwargs_keeps_text_at_the_limit(handler):
    text = "あ" * 3000
    assert handler._get_reply_kwargs(fakes.note(), text)["text"] == text


def test_specified_visibility_builds_visible_user_ids_without_bot(handler):
    note = fakes.note(
        nid="n1",
        user_id="author",
        visibility="specified",
        visibleUserIds=["author", "bot-id", "other"],
    )
    params = handler._get_reply_kwargs(note, "ひみつ")

    assert params["visibility"] == "specified"
    assert set(params["visible_user_ids"]) == {"author", "other"}


def test_specified_visibility_uses_user_object_when_user_id_missing(handler):
    note = fakes.note(nid="n1", user_id="author", visibility="specified")
    note.pop("userId")
    note["visibleUserIds"] = ["bot-id"]

    params = handler._get_reply_kwargs(note, "ひみつ")
    assert set(params["visible_user_ids"]) == {"author"}


async def test_send_reply_passes_params_to_notes_create(handler, msk):
    await handler._send_reply(fakes.note(nid="n1"), "やあ")

    assert msk.calls[-1] == (
        "notes_create",
        {"text": "やあ", "reply_id": "n1", "visibility": "public"},
    )


async def test_send_reply_reraises_api_errors(handler, msk):
    msk.notes_create = mock.Mock(side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        await handler._send_reply(fakes.note(), "やあ")


# ---------------------------------------------------------------------------
# follow / unfollow commands
# ---------------------------------------------------------------------------


async def test_follow_request_replies_when_relation_lookup_fails(handler, msk):
    msk.users_show = mock.Mock(side_effect=RuntimeError("down"))

    await handler._handle_follow_request(fakes.note(text="@bot フォローして"))

    assert "調子が悪い" in msk.created_notes()[-1]["text"]


async def test_follow_request_rejects_user_who_does_not_follow(handler, msk):
    msk.relation = {"isFollowed": False, "isFollowing": False}

    await handler._handle_follow_request(fakes.note(text="@bot フォローして"))

    assert msk.created_notes()[-1]["text"] == "……だれ？"


async def test_follow_request_reports_existing_follow(handler, msk):
    msk.relation = {"isFollowed": True, "isFollowing": True}

    await handler._handle_follow_request(
        fakes.note(user_id="user-1", text="@bot フォローして")
    )

    assert "もうフォローしてるよー" in msk.created_notes()[-1]["text"]


async def test_follow_request_narrows_followers_to_the_author(handler, msk):
    msk.relation = {"isFollowed": True, "isFollowing": True}

    await handler._handle_follow_request(fakes.note(
        nid="n1", user_id="author", text="@bot フォローして", visibility="followers"
    ))

    reply = msk.created_notes()[-1]
    assert reply["visibility"] == "specified"
    assert reply["visible_user_ids"] == ["author"]


async def test_follow_request_specified_reply_keeps_recipients_without_bot(handler, msk):
    msk.relation = {"isFollowed": True, "isFollowing": True}

    await handler._handle_follow_request(fakes.note(
        nid="n1",
        user_id="author",
        text="@bot フォローして",
        visibility="specified",
        visibleUserIds=["author", "bot-id", "other"],
    ))

    reply = msk.created_notes()[-1]
    assert reply["visibility"] == "specified"
    assert set(reply["visible_user_ids"]) == {"author", "other"}


async def test_follow_request_follows_back_and_registers_user(handler, msk, store):
    msk.relation = {"isFollowed": True, "isFollowing": False}

    await handler._handle_follow_request(
        fakes.note(user_id="user-1", text="@bot フォローして", name="みー")
    )

    assert ("following_create", {"user_id": "user-1"}) in msk.calls
    assert store.get("user-1") is not None
    reply = msk.created_notes()[-1]
    assert "フォローバックしたよ" in reply["text"]
    assert "@user_user-1" in reply["text"]
    assert reply["reply_id"] == "note-1"


async def test_follow_request_reports_follow_failure(handler, msk):
    msk.relation = {"isFollowed": True, "isFollowing": False}
    msk.following_create = mock.Mock(side_effect=RuntimeError("boom"))

    await handler._handle_follow_request(fakes.note(text="@bot フォローして"))

    assert "うまくいかなかった" in msk.created_notes()[-1]["text"]


async def test_unfollow_request_replies_when_relation_lookup_fails(handler, msk):
    msk.users_show = mock.Mock(side_effect=RuntimeError("down"))

    await handler._handle_unfollow_request(fakes.note(text="@bot フォロー解除して"))

    assert "調子が悪い" in msk.created_notes()[-1]["text"]


async def test_unfollow_request_when_not_following(handler, msk):
    msk.relation = {"isFollowing": False}

    await handler._handle_unfollow_request(fakes.note(text="@bot フォロー解除して"))

    assert "もともとフォローしてないよー" in msk.created_notes()[-1]["text"]


async def test_unfollow_request_unfollows_and_forgets_user(handler, msk, store):
    msk.relation = {"isFollowing": True}
    store.ensure_user("user-1", "user_1")

    with mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler._handle_unfollow_request(fakes.note(text="@bot フォロー解除して"))

    assert ("following_delete", {"user_id": "user-1"}) in msk.calls
    assert store.get("user-1") is None
    assert "さよなら" in msk.created_notes()[0]["text"]


async def test_unfollow_request_reports_delete_failure(handler, msk):
    msk.relation = {"isFollowing": True}
    msk.following_delete = mock.Mock(side_effect=RuntimeError("boom"))

    with mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler._handle_unfollow_request(fakes.note(text="@bot フォロー解除して"))

    assert "うまくいかなかった" in msk.created_notes()[-1]["text"]


# ---------------------------------------------------------------------------
# cleanup command
# ---------------------------------------------------------------------------


async def test_cleanup_is_admin_only(handler, msk):
    await handler._handle_cleanup_command(fakes.note(user_id="user-1", text="@bot クリーンアップ"))

    assert "この機能は使える人が限られてる" in msk.created_notes()[-1]["text"]


async def test_cleanup_reports_callback_counts(msk, store):
    callback = mock.AsyncMock(return_value=(5, 2))
    handler = mention.MentionHandler(msk, store, "admin-id", cleanup_callback=callback)

    await handler._handle_cleanup_command(
        fakes.note(user_id="admin-id", text="@bot クリーンアップ")
    )

    callback.assert_awaited_once()
    texts = [params["text"] for params in msk.created_notes()]
    assert any("検証対象: 5人" in text and "削除/解除対象: 2人" in text for text in texts)


async def test_cleanup_reports_callback_failure(msk, store):
    callback = mock.AsyncMock(side_effect=RuntimeError("boom"))
    handler = mention.MentionHandler(msk, store, "admin-id", cleanup_callback=callback)

    await handler._handle_cleanup_command(
        fakes.note(user_id="admin-id", text="@bot クリーンアップ")
    )

    assert "クリーンアップ中にエラー" in msk.created_notes()[-1]["text"]


async def test_cleanup_without_callback(handler, msk):
    await handler._handle_cleanup_command(
        fakes.note(user_id="admin-id", text="@bot クリーンアップ")
    )

    assert "正しく設定されていない" in msk.created_notes()[-1]["text"]


# ---------------------------------------------------------------------------
# nickname commands
# ---------------------------------------------------------------------------


async def test_nickname_set_stores_sanitized_name(handler, msk, store):
    await handler._handle_nickname_set(fakes.note(user_id="user-1", text="@bot みーって呼んで"))

    assert store.get("user-1")["nickname"] == "みー"
    assert "これからはみーさんって呼ぶね" in msk.created_notes()[-1]["text"]


async def test_nickname_set_sanitizes_dangerous_input(handler, msk, store):
    payload = "$[x2] #tag"
    await handler._handle_nickname_set(
        fakes.note(user_id="user-1", text=f"@bot {payload}って呼んで")
    )

    stored = store.get("user-1")["nickname"]
    for marker in ("$[", "#tag"):
        assert marker not in stored


async def test_nickname_set_rejects_missing_name(handler, msk):
    await handler._handle_nickname_set(fakes.note(text="@bot って呼んで"))

    assert "うまく聞き取れなかった" in msk.created_notes()[-1]["text"]


async def test_nickname_set_rejects_too_long_name(handler, msk):
    await handler._handle_nickname_set(
        fakes.note(text="@bot " + "あ" * 11 + "って呼んで")
    )

    assert "長いかも" in msk.created_notes()[-1]["text"]


async def test_nickname_set_rejects_invalid_name(handler, msk):
    with mock.patch.object(mention.utils, "validate_nickname", return_value=False):
        await handler._handle_nickname_set(fakes.note(text="@bot みーって呼んで"))

    assert "だめかも" in msk.created_notes()[-1]["text"]


async def test_nickname_clear_resets_and_reports_names(handler, msk, store):
    store.set_nickname("user-1", "みー", "user_1")

    await handler._handle_nickname_clear(fakes.note(user_id="user-1", text="@bot 呼び名を忘れて"))

    assert store.get("user-1")["nickname"] == ""
    text = msk.created_notes()[-1]["text"]
    assert "「みー」" in text
    assert "user_1さん" in text


async def test_nickname_clear_works_when_profile_lookup_fails(handler, msk, store):
    store.set_nickname("user-1", "みー", "user_1")
    msk.users_show = mock.Mock(side_effect=RuntimeError("down"))

    await handler._handle_nickname_clear(fakes.note(user_id="user-1", text="@bot 呼び名を忘れて"))

    assert "user_user-1さん" in msk.created_notes()[-1]["text"]


async def test_nickname_clear_without_registration(handler, msk):
    await handler._handle_nickname_clear(fakes.note(user_id="user-1", text="@bot 呼び名を忘れて"))

    assert "もともと特別な呼び名" in msk.created_notes()[-1]["text"]


# ---------------------------------------------------------------------------
# speedtest command
# ---------------------------------------------------------------------------


async def test_speedtest_is_admin_only(handler, msk):
    await handler._handle_speedtest(fakes.note(user_id="user-1", text="@bot 回線速度を計測して"))

    assert "この機能は使える人が限られてる" in msk.created_notes()[-1]["text"]
    assert not any(name == "notes_create" and "計測" in params["text"]
                   for name, params in msk.calls)


async def test_speedtest_public_result_is_a_renote(handler, msk):
    result = "計測かんりょー。下り1.00Mbps、上り1.00Mbps、ping値1.00msだったよ。"

    with mock.patch.object(mention.speedtest, "run_speedtest", mock.AsyncMock(return_value=result)), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler._handle_speedtest(
            fakes.note(nid="cmd", user_id="admin-id", text="@bot 回線速度を計測して")
        )

    first, last = msk.created_notes()[0], msk.created_notes()[-1]
    assert first["reply_id"] == "cmd"
    assert first["visibility"] == "public"
    assert last["text"] == result
    assert last["renote_id"] == "cmd"
    assert last["visibility"] == "public"


async def test_speedtest_non_public_result_is_a_reply(handler, msk):
    result = "計測かんりょー。"

    with mock.patch.object(mention.speedtest, "run_speedtest", mock.AsyncMock(return_value=result)), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler._handle_speedtest(
            fakes.note(
                nid="cmd",
                user_id="admin-id",
                text="@bot 回線速度を計測して",
                visibility="specified",
                visibleUserIds=["admin-id"],
            )
        )

    last = msk.created_notes()[-1]
    assert last["reply_id"] == "cmd"
    assert last["visibility"] == "specified"


async def test_speedtest_timeout_is_reported(handler, msk):
    async def timing_out():
        await asyncio.sleep(0)
        raise asyncio.TimeoutError

    with mock.patch.object(mention.speedtest, "run_speedtest", timing_out), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler._handle_speedtest(
            fakes.note(user_id="admin-id", text="@bot 回線速度を計測して")
        )

    assert "1分経っても終わらない" in msk.created_notes()[-1]["text"]


async def test_speedtest_error_result_is_reported(handler, msk):
    result = "ごめん、計測中にエラーが起きちゃったみたい……"

    with mock.patch.object(mention.speedtest, "run_speedtest", mock.AsyncMock(return_value=result)), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler._handle_speedtest(
            fakes.note(user_id="admin-id", text="@bot 回線速度を計測して")
        )

    assert "何かがおかしいかも" in msk.created_notes()[-1]["text"]


async def test_speedtest_non_public_long_result_is_truncated(handler, msk):
    result = "あ" * 3500

    with mock.patch.object(mention.speedtest, "run_speedtest", mock.AsyncMock(return_value=result)), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler._handle_speedtest(
            fakes.note(
                nid="cmd",
                user_id="admin-id",
                text="@bot 回線速度を計測して",
                visibility="specified",
                visibleUserIds=["admin-id"],
            )
        )

    sent = msk.created_notes()[-1]["text"]
    assert len(sent) == 3000
    assert sent.endswith("（※文字数制限のため途中までを表示しています）")


# ---------------------------------------------------------------------------
# todo reminders
# ---------------------------------------------------------------------------


async def test_todo_registers_reaction_and_cleans_up_on_stop(handler, msk):
    async def immediate(_awaitable, timeout=None):
        _awaitable.close()
        return None

    note = fakes.note(nid="todo-1", user_id="user-1", text="@bot todo 牛乳を買う")

    with mock.patch.object(mention.asyncio, "wait_for", immediate), \
         mock.patch.object(mention.random, "randint", lambda a, b: 1):
        await handler._handle_todo(note)

    assert ("notes_reactions_create", {"note_id": "todo-1", "reaction": "👍"}) in msk.calls
    assert handler._todo_stop_events == {}


async def test_todo_reminder_uses_admin_specific_text(handler, msk):
    calls = {"n": 0}

    async def one_reminder(_awaitable, timeout=None):
        calls["n"] += 1
        _awaitable.close()
        if calls["n"] == 1:
            raise asyncio.TimeoutError
        return None

    note = fakes.note(nid="todo-1", user_id="admin-id", text="@bot todo 牛乳を買う")

    with mock.patch.object(mention.asyncio, "wait_for", one_reminder), \
         mock.patch.object(mention.random, "randint", lambda a, b: 1):
        await handler._handle_todo(note)

    reminder = msk.created_notes()[0]
    assert reminder["text"] == "ロイちゃん、これやった？"
    assert reminder["reply_id"] == "todo-1"


async def test_todo_owner_can_stop_reminder(handler, msk):
    event = asyncio.Event()
    event.owner_id = "user-1"
    handler._todo_stop_events["reminder-1"] = event

    await handler.handle(
        fakes.note(
            nid="reply-1",
            user_id="user-1",
            text="@bot やった",
            replyId="reminder-1",
        )
    )

    assert event.is_set()
    assert "お疲れさま" in msk.created_notes()[-1]["text"]


async def test_todo_stop_without_reply_target_is_ignored(handler, msk):
    await handler.handle(fakes.note(user_id="user-1", text="@bot やった"))
    assert not msk.created_notes()


# ---------------------------------------------------------------------------
# images and conversation scope
# ---------------------------------------------------------------------------


def test_extract_images_marks_sensitive_images(handler):
    note = fakes.note(
        files=[
            {"type": "image/png", "url": "https://media.example/a.png", "isSensitive": True},
            {"type": "text/plain", "url": "https://media.example/b.txt"},
            {"type": "image/jpeg"},
        ]
    )
    urls, sensitive = handler._extract_images_from_note(note)
    assert urls == ["https://media.example/a.png"]
    assert sensitive is True


def test_extract_images_without_images(handler):
    assert handler._extract_images_from_note(fakes.note()) == ([], False)
    assert handler._extract_images_from_note(fakes.note(files=[])) == ([], False)


async def test_fetch_parent_images_reads_reply_target(handler, msk):
    msk.parent_note = {
        "visibility": "public",
        "files": [{"type": "image/png", "url": "https://media.example/a.png"}],
    }
    urls, sensitive = await handler._fetch_parent_images("parent-1")

    assert urls == ["https://media.example/a.png"]
    assert sensitive is False
    assert ("notes_show", {"note_id": "parent-1"}) in msk.calls


async def test_fetch_parent_images_returns_empty_on_error(handler, msk):
    msk.notes_show = mock.Mock(side_effect=RuntimeError("down"))
    assert await handler._fetch_parent_images("parent-1") == ([], False)


async def test_is_reply_to_me_uses_embedded_parent(handler):
    note = fakes.note(replyId="parent-1", reply={"userId": "bot-id"})
    assert await handler._is_reply_to_me(note) is True

    note = fakes.note(replyId="parent-1", reply={"userId": "other"})
    assert await handler._is_reply_to_me(note) is False


async def test_is_reply_to_me_fetches_parent_when_missing(handler, msk):
    msk.parent_note = {"userId": "bot-id"}
    assert await handler._is_reply_to_me(fakes.note(replyId="parent-1")) is True

    msk.parent_note = {"userId": "other"}
    assert await handler._is_reply_to_me(fakes.note(replyId="parent-1")) is False


async def test_is_reply_to_me_handles_missing_target(handler, msk):
    assert await handler._is_reply_to_me(fakes.note()) is False

    msk.notes_show = mock.Mock(side_effect=RuntimeError("down"))
    assert await handler._is_reply_to_me(fakes.note(replyId="parent-1")) is False


async def test_is_reply_to_me_without_bot_id(handler, store):
    old_id = store._my_id
    store._my_id = None
    try:
        note = fakes.note(replyId="parent-1", reply={"userId": "bot-id"})
        assert await handler._is_reply_to_me(note) is False
    finally:
        store._my_id = old_id


def _llm_reply() -> dict:
    return {"action": "reply", "reaction": "❤️", "reply": "やあ", "reason": ""}


@pytest.mark.parametrize("visibility", ["followers", "specified"])
async def test_reply_to_third_party_private_note_skips_context_and_parent_images(
    handler, msk, visibility
):
    """第三者の非公開ノートへの返信ではスレッドを継続せず、親文脈も親画像も取得しない（Issue #37 / #35 案4）。"""
    run_llm = mock.AsyncMock(return_value=_llm_reply())
    validate_images = mock.AsyncMock(return_value=["https://media.example/parent.png"])
    note = fakes.note(
        nid="n1",
        text="@bot これどう思う？",
        replyId="parent-1",
        reply={"userId": "other", "visibility": visibility},
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm), \
         mock.patch.object(mention.image_utils, "validate_image_urls", validate_images):
        await handler._handle_llm(note)
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["is_reply"] is False
    assert run_llm.await_args.kwargs["image_urls"] is None
    assert run_llm.await_args.kwargs["reply_context"] == ""
    assert not any(name == "notes_show" for name, _ in msk.calls)
    validate_images.assert_not_awaited()


@pytest.mark.parametrize("visibility", ["public", "home"])
async def test_reply_to_third_party_public_note_passes_reply_context_and_parent_image(
    handler, msk, visibility
):
    """第三者の公開(public/home)ノートへの返信では新規会話としつつ、単発参考コンテキストと親画像を渡す（Issue #35 案4）。"""
    msk.relation["description"] = ""
    msk.parent_note = {
        "id": "parent-1",
        "userId": "other",
        "user": {"id": "other", "username": "alice", "name": "アリス"},
        "visibility": visibility,
        "text": "すごくきれいな夕焼けだよ！",
        "files": [{"type": "image/png", "url": "https://media.example/sunset.png"}],
    }
    run_llm = mock.AsyncMock(return_value=_llm_reply())
    validate_images = mock.AsyncMock(return_value=["https://media.example/sunset.png"])
    note = fakes.note(
        nid="n1",
        text="@bot これどう思う？",
        replyId="parent-1",
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm), \
         mock.patch.object(mention.image_utils, "validate_image_urls", validate_images):
        await handler._handle_llm(note)
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["is_reply"] is False
    assert run_llm.await_args.kwargs["image_urls"] == ["https://media.example/sunset.png"]
    assert "[アリス]: すごくきれいな夕焼けだよ！" in run_llm.await_args.kwargs["reply_context"]
    validate_images.assert_awaited_once_with(["https://media.example/sunset.png"])


async def test_reply_context_walks_up_to_max_depth_in_chronological_order(handler, msk):
    """最大5件まで親方向へ遡り、時系列順（古い→新しい）で reply_context を組み立てる。"""
    msk.relation["description"] = ""
    chain = {
        f"p{i}": {
            "id": f"p{i}",
            "userId": f"u{i}",
            "user": {"id": f"u{i}", "username": f"user{i}", "name": f"ユーザー{i}"},
            "visibility": "public",
            "text": f"発言{i}",
            "replyId": f"p{i + 1}" if i < 7 else None,
            "files": [],
        }
        for i in range(1, 8)
    }
    msk.notes_show = mock.Mock(side_effect=lambda note_id: dict(chain[note_id]))
    run_llm = mock.AsyncMock(return_value=_llm_reply())

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(nid="n1", text="@bot まとめお願い", replyId="p1"))
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    ctx = run_llm.await_args.kwargs["reply_context"]
    lines = ctx.splitlines()
    assert len(lines) == mention.MAX_REPLY_CONTEXT_DEPTH
    assert lines == [
        "[ユーザー5]: 発言5",
        "[ユーザー4]: 発言4",
        "[ユーザー3]: 発言3",
        "[ユーザー2]: 発言2",
        "[ユーザー1]: 発言1",
    ]
    assert "発言6" not in ctx
    assert "発言7" not in ctx


@pytest.mark.parametrize(
    "grandparent_override",
    [
        {"visibility": "followers"},
        {"visibility": "specified", "visibleUserIds": ["u2"]},
        {"cw": "ネタバレ"},
    ],
)
async def test_reply_context_stops_before_restricted_or_cw_ancestor(
    handler, msk, grandparent_override
):
    """遡り途中で followers / specified / CW に当たったら、その手前で打ち切る。"""
    msk.relation["description"] = ""
    gp = {
        "id": "p2",
        "userId": "u2",
        "user": {"id": "u2", "username": "u2", "name": "祖父"},
        "visibility": "public",
        "text": "見えてはいけない発言",
        "replyId": "p3",
        "files": [],
    }
    gp.update(grandparent_override)
    chain = {
        "p1": {
            "id": "p1",
            "userId": "u1",
            "user": {"id": "u1", "username": "u1", "name": "親"},
            "visibility": "public",
            "text": "公開の親発言",
            "replyId": "p2",
            "files": [],
        },
        "p2": gp,
        "p3": {
            "id": "p3",
            "userId": "u3",
            "user": {"id": "u3", "username": "u3", "name": "曾祖父"},
            "visibility": "public",
            "text": "さらに上の発言",
            "replyId": None,
            "files": [],
        },
    }
    msk.notes_show = mock.Mock(side_effect=lambda note_id: dict(chain[note_id]))
    run_llm = mock.AsyncMock(return_value=_llm_reply())

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(nid="n1", text="@bot どう思う？", replyId="p1"))
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    ctx = run_llm.await_args.kwargs["reply_context"]
    assert ctx == "[親]: 公開の親発言"
    assert "見えてはいけない発言" not in ctx
    assert "さらに上の発言" not in ctx


async def test_reply_context_stops_before_nobot_or_profile_error(handler, msk):
    """第三者が #nobot またはプロフィール取得失敗のとき手前で打ち切り、画像も取得しない。"""
    msk.parent_note = {
        "id": "parent-1",
        "userId": "other",
        "user": {"id": "other", "username": "nb", "name": "拒否さん"},
        "visibility": "public",
        "text": "読まれたくない話",
        "files": [{"type": "image/png", "url": "https://media.example/secret.png"}],
    }
    msk.relation["description"] = "bot禁止 #nobot"
    run_llm = mock.AsyncMock(return_value=_llm_reply())
    validate_images = mock.AsyncMock(return_value=["https://media.example/secret.png"])

    with mock.patch.object(mention.llm, "run_llm", run_llm), \
         mock.patch.object(mention.image_utils, "validate_image_urls", validate_images):
        await handler._handle_llm(fakes.note(nid="n1", text="@bot みて", replyId="parent-1"))
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["reply_context"] == ""
    assert run_llm.await_args.kwargs["image_urls"] is None
    validate_images.assert_not_awaited()

    # 別ユーザーで users_show が失敗した場合も fail-closed
    msk.parent_note["userId"] = "other-2"
    msk.parent_note["user"] = {"id": "other-2", "username": "err", "name": "エラーさん"}
    run_llm.reset_mock()
    with mock.patch.object(msk, "users_show", side_effect=RuntimeError("down")), \
         mock.patch.object(mention.llm, "run_llm", run_llm), \
         mock.patch.object(mention.image_utils, "validate_image_urls", validate_images):
        await handler._handle_llm(fakes.note(nid="n2", text="@bot みて", replyId="parent-1"))
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["reply_context"] == ""
    assert run_llm.await_args.kwargs["image_urls"] is None
    validate_images.assert_not_awaited()


async def test_direct_attachment_takes_priority_over_third_party_parent_image(handler, msk):
    """メンションに直接添付画像がある場合はそれを優先しつつ、親テキスト文脈は渡す。"""
    msk.relation["description"] = ""
    msk.parent_note = {
        "id": "parent-1",
        "userId": "other",
        "user": {"id": "other", "username": "alice", "name": "アリス"},
        "visibility": "public",
        "text": "親のテキスト",
        "files": [{"type": "image/png", "url": "https://media.example/parent.png"}],
    }
    run_llm = mock.AsyncMock(return_value=_llm_reply())
    validate_images = mock.AsyncMock(return_value=["https://media.example/direct.png"])

    with mock.patch.object(mention.llm, "run_llm", run_llm), \
         mock.patch.object(mention.image_utils, "validate_image_urls", validate_images):
        await handler._handle_llm(
            fakes.note(nid="n1", text="@bot こっちも見て", replyId="parent-1"),
            direct_images=["https://media.example/direct.png"],
        )
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    validate_images.assert_awaited_once_with(["https://media.example/direct.png"])
    assert run_llm.await_args.kwargs["image_urls"] == ["https://media.example/direct.png"]
    assert "[アリス]: 親のテキスト" in run_llm.await_args.kwargs["reply_context"]


async def test_reply_to_bot_continues_conversation_with_parent_images(handler, msk):
    """bot 自身のノートへの返信ではスレッドを継続し、親画像も取得する（Issue #37）。"""
    msk.parent_note = {
        "userId": "bot-id",
        "visibility": "public",
        "files": [{"type": "image/png", "url": "https://media.example/parent.png"}],
    }
    run_llm = mock.AsyncMock(return_value=_llm_reply())
    validate_images = mock.AsyncMock(return_value=["https://media.example/parent.png"])
    note = fakes.note(
        nid="n1",
        text="@bot これどう思う？",
        replyId="parent-1",
        reply={"userId": "bot-id"},
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm), \
         mock.patch.object(mention.image_utils, "validate_image_urls", validate_images):
        await handler._handle_llm(note)
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["is_reply"] is True
    assert run_llm.await_args.kwargs["image_urls"] == ["https://media.example/parent.png"]
    assert ("notes_show", {"note_id": "parent-1"}) in msk.calls
    validate_images.assert_awaited_once_with(["https://media.example/parent.png"])


async def test_reply_to_bot_fetches_the_parent_note_once(handler, msk):
    msk.parent_note = {"userId": "bot-id", "visibility": "public", "files": []}
    run_llm = mock.AsyncMock(return_value=_llm_reply())

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(
            fakes.note(nid="n1", text="@bot これどう思う？", replyId="parent-1")
        )
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["is_reply"] is True
    assert sum(1 for name, _ in msk.calls if name == "notes_show") == 1


async def test_reply_parent_fetch_failure_does_not_continue_conversation(handler, msk):
    """親ノートを取得できないときは fail-closed で新規会話として扱う（Issue #37）。"""
    msk.notes_show = mock.Mock(side_effect=RuntimeError("down"))
    run_llm = mock.AsyncMock(return_value=_llm_reply())
    validate_images = mock.AsyncMock(return_value=["https://media.example/parent.png"])

    with mock.patch.object(mention.llm, "run_llm", run_llm), \
         mock.patch.object(mention.image_utils, "validate_image_urls", validate_images):
        await handler._handle_llm(
            fakes.note(nid="n1", text="@bot これどう思う？", replyId="parent-1")
        )
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["is_reply"] is False
    assert run_llm.await_args.kwargs["image_urls"] is None
    validate_images.assert_not_awaited()


async def test_new_mention_without_reply_starts_new_conversation(handler, msk):
    run_llm = mock.AsyncMock(return_value=_llm_reply())
    validate_images = mock.AsyncMock(return_value=["https://media.example/parent.png"])

    with mock.patch.object(mention.llm, "run_llm", run_llm), \
         mock.patch.object(mention.image_utils, "validate_image_urls", validate_images):
        await handler._handle_llm(fakes.note(nid="n1", text="@bot こんにちは"))
        assert await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["is_reply"] is False
    assert not any(name == "notes_show" for name, _ in msk.calls)
    validate_images.assert_not_awaited()


# ---------------------------------------------------------------------------
# LLM actions
# ---------------------------------------------------------------------------


async def test_llm_reply_posts_reply_and_clears_thinking_reaction(handler, msk):
    result = {"action": "reply", "reaction": "❤️", "reply": "やあ", "reason": ""}

    with mock.patch.object(mention.llm, "run_llm", mock.AsyncMock(return_value=result)):
        await handler._handle_llm(fakes.note(nid="n1", text="@bot こんにちは"))
        assert await fakes.wait_until(lambda: bool(msk.created_notes()))

    assert msk.created_notes()[-1]["text"] == "やあ"
    assert ("notes_reactions_create", {"note_id": "n1", "reaction": "💭"}) in msk.calls
    assert ("notes_reactions_delete", {"note_id": "n1"}) in msk.calls
    assert ("notes_reactions_create", {"note_id": "n1", "reaction": "❤️"}) in msk.calls


async def test_llm_react_only_adds_reaction(handler, msk):
    result = {"action": "react", "reaction": "👍", "reply": "", "reason": "done"}

    with mock.patch.object(mention.llm, "run_llm", mock.AsyncMock(return_value=result)):
        await handler._handle_llm(fakes.note(nid="n1", text="@bot うん"))
        assert await fakes.wait_until(
            lambda: ("notes_reactions_create", {"note_id": "n1", "reaction": "👍"}) in msk.calls
        )

    assert not msk.created_notes()


async def test_llm_none_does_not_post(handler, msk):
    result = {"action": "none", "reaction": "❤️", "reply": "", "reason": "seen"}

    with mock.patch.object(mention.llm, "run_llm", mock.AsyncMock(return_value=result)):
        await handler._handle_llm(fakes.note(nid="n1", text="@bot そう"))
        assert await fakes.wait_until(
            lambda: ("notes_reactions_delete", {"note_id": "n1"}) in msk.calls
        )

    assert not msk.created_notes()


# ---------------------------------------------------------------------------
# command intents and dice
# ---------------------------------------------------------------------------


async def test_intent_greeting_uses_fixed_reply_when_llm_is_disabled(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", False)
    run_llm = mock.AsyncMock()

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot こんにちは"))

    run_llm.assert_not_awaited()
    assert msk.created_notes()[-1]["text"] == "こんにちは、どうしたの？"


async def test_intent_greeting_passes_hint_to_llm_and_forces_reply(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "やあ", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot こんにちは"))
        assert await fakes.wait_until(lambda: bool(msk.created_notes()))

    kwargs = run_llm.await_args.kwargs
    assert "挨拶" in kwargs["intent_hint"]
    assert msk.created_notes()[-1]["text"] == "やあ"


async def test_intent_reply_is_sent_when_llm_tries_to_react(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock(
        return_value={"action": "react", "reaction": "❤️", "reply": "", "reason": "done"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot こんにちは"))
        assert await fakes.wait_until(lambda: bool(msk.created_notes()))

    assert msk.created_notes()[-1]["text"] == "こんにちは、どうしたの？"


async def test_fixed_intent_sangochaan_does_not_call_llm(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock()

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot さんごちゃーん"))

    run_llm.assert_not_awaited()
    assert msk.created_notes()[-1]["text"] == "は〜い"


async def test_fixed_intent_nyaan_does_not_call_llm(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock()

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot にゃーん"))

    run_llm.assert_not_awaited()
    assert msk.created_notes()[-1]["text"] == "にゃ〜ん"


async def test_nadenade_hint_says_sango_is_petted(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "えへへ", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot なでなで"))
        assert await fakes.wait_until(lambda: bool(msk.created_notes()))

    hint = run_llm.await_args.kwargs["intent_hint"]
    assert "さんご" in hint
    assert "撫でられ" in hint


async def test_fixed_intent_ping_does_not_call_llm(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock()

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot ping"))

    run_llm.assert_not_awaited()
    assert msk.created_notes()[-1]["text"] == "pong？"


async def test_fixed_intent_ping_accepts_trailing_punctuation(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock()

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot ping!!!"))

    run_llm.assert_not_awaited()
    assert msk.created_notes()[-1]["text"] == "pong？"


async def test_ping_inside_english_word_goes_to_llm(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "LLMの返信", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot wrapping"))
        assert await fakes.wait_until(lambda: bool(msk.created_notes()))

    run_llm.assert_awaited_once()
    assert msk.created_notes()[-1]["text"] == "LLMの返信"


async def test_reply_only_intent_is_ignored_without_a_reply(handler, msk):
    await handler.handle(fakes.note(text="@bot ちくわ大明神"))
    assert not msk.created_notes()

    await handler.handle(fakes.note(text="@bot ちくわ大明神", replyId="parent"))
    assert msk.created_notes()[-1]["text"] == "…なに？"


async def test_chikuwa_question_goes_to_llm(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "LLMの返信", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot ちくわ大明神って何？"))
        assert await fakes.wait_until(lambda: bool(msk.created_notes()))

    run_llm.assert_awaited_once()
    assert msk.created_notes()[-1]["text"] == "LLMの返信"


async def test_time_intent_injects_the_current_time(handler, msk, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "12:34:56", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(fakes.note(text="@bot 今何時"))
        assert await fakes.wait_until(lambda: bool(msk.created_notes()))

    assert "現在時刻" in run_llm.await_args.kwargs["intent_hint"]


async def test_dice_replies_with_single_roll(handler, msk):
    with mock.patch.object(mention.responses, "roll_dice", return_value=[4]):
        await handler._handle_dice(fakes.note(text="1d6"))

    assert msk.created_notes()[-1]["text"] == "@user_user-1 4 だよ"


async def test_dice_replies_with_multiple_rolls(handler, msk):
    with mock.patch.object(mention.responses, "roll_dice", return_value=[1, 2, 3]):
        await handler._handle_dice(fakes.note(text="3d6"))

    assert msk.created_notes()[-1]["text"] == "@user_user-1 1, 2, 3 だよ"


async def test_dice_rejects_invalid_roll(handler, msk):
    with mock.patch.object(mention.responses, "roll_dice", return_value=None):
        await handler._handle_dice(fakes.note(text="0d6"))

    assert msk.created_notes()[-1]["text"] == "……うーん？"


async def test_dice_without_match_does_nothing(handler, msk):
    await handler._handle_dice(fakes.note(text="さいころ"))
    assert not msk.created_notes()


# ---------------------------------------------------------------------------
# handle() gating
# ---------------------------------------------------------------------------


async def test_handle_ignores_non_mutual_followers(handler, msk):
    msk.relation = {"isFollowing": False, "isFollowed": True}

    await handler.handle(fakes.note(user_id="user-1", text="@bot こんにちは"))

    assert not msk.created_notes()


async def test_handle_processes_admin_without_relation_check(handler, msk):
    msk.users_show = mock.Mock(side_effect=AssertionError("should not be called"))

    await handler.handle(fakes.note(user_id="admin-id", text="@bot クリーンアップ"))

    assert "正しく設定されていない" in msk.created_notes()[-1]["text"]


async def test_handle_stops_when_relation_lookup_fails(handler, msk):
    msk.users_show = mock.Mock(side_effect=RuntimeError("down"))

    await handler.handle(fakes.note(user_id="user-1", text="@bot こんにちは"))

    assert not msk.created_notes()


# ---------------------------------------------------------------------------
# FF user introduction (Issue #35 item 3)
# ---------------------------------------------------------------------------


async def test_user_intro_disabled_by_default_skips_lookup(handler, msk, store, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "FF_USER_INTRO_ENABLE", False)
    store.ensure_user("u-bob", "bob", "ボブ")

    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "ふーん", "reason": "ok"}
    )
    msk.users_show = mock.Mock(side_effect=AssertionError("users_show must not be called"))

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text="@sango ボブさんってどんな人？"))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["user_intro_context"] == ""


async def test_user_intro_by_mention_passes_public_bio_pinned_and_description(
    msk, store, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "FF_USER_INTRO_ENABLE", True)

    store.ensure_user("u-bob", "bob", "ボブ")
    store.set_nickname("u-bob", "ひみつのあだ名", "bob")
    store.set_profile("u-bob", "コーヒーとカメラが好きな穏やかな人", "bob")
    store.change_intimacy("u-bob", 88, "bob")

    bob_profile = {
        "id": "u-bob",
        "username": "bob",
        "name": "ボブ",
        "description": "写真撮ってます @friend よろしく",
        "isFollowing": True,
        "isFollowed": True,
        "pinnedNotes": [
            {
                "id": "p1",
                "userId": "u-bob",
                "visibility": "public",
                "text": "フィルムカメラが趣味です @other",
                "cw": None,
                "files": [],
            }
        ],
    }
    users_show = mock.Mock(return_value=bob_profile)
    msk.users_show = users_show

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={
            "action": "reply",
            "reaction": "❤️",
            "reply": "@bob さんは写真が好きな人だよ",
            "reason": "intro",
        }
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(
            fakes.note(user_id="user-1", text="@sango @bob@remote.example ってどんな人？")
        )
        await fakes.wait_until(lambda: len(msk.created_notes()) == 1)

    users_show.assert_called_once_with(username="bob", host="remote.example")
    ctx = run_llm.await_args.kwargs["user_intro_context"]
    assert "FF内の別ユーザー" in ctx
    assert "ボブ" in ctx
    assert "写真撮ってます @\u200bfriend よろしく" in ctx
    assert "コーヒーとカメラが好きな穏やかな人" in ctx
    assert "フィルムカメラが趣味です @\u200bother" in ctx
    # 親密度と登録あだ名は絶対に含めない
    assert "88" not in ctx
    assert "ひみつのあだ名" not in ctx

    # 返信本文の @ メンションも無害化される
    sent_text = msk.created_notes()[-1]["text"]
    assert "@\u200bbob" in sent_text
    assert "@bob" not in sent_text


async def test_user_intro_filters_pinned_notes_strictly(msk, store, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "FF_USER_INTRO_ENABLE", True)

    long_text = "あ" * 300
    profile = {
        "id": "u-bob",
        "username": "bob",
        "name": "ボブ",
        "description": "bio",
        "isFollowing": True,
        "isFollowed": True,
        "pinnedNotes": [
            {"id": "skip-home", "userId": "u-bob", "visibility": "home", "text": "ホーム限定"},
            {"id": "skip-flw", "userId": "u-bob", "visibility": "followers", "text": "フォロワー限定"},
            {"id": "skip-spec", "userId": "u-bob", "visibility": "specified", "text": "ダイレクト"},
            {"id": "skip-cw", "userId": "u-bob", "visibility": "public", "cw": "ネタバレ", "text": "CW本文"},
            {"id": "skip-sens-note", "userId": "u-bob", "visibility": "public", "isSensitive": True, "text": "センシティブ投稿"},
            {
                "id": "skip-sens-file",
                "userId": "u-bob",
                "visibility": "public",
                "text": "センシティブ画像付き",
                "files": [{"type": "image/png", "isSensitive": True}],
            },
            {"id": "skip-reply", "userId": "u-bob", "visibility": "public", "replyId": "n0", "text": "リプライ"},
            {"id": "skip-renote", "userId": "u-bob", "visibility": "public", "renoteId": "n1", "text": "引用"},
            {"id": "skip-other", "userId": "someone-else", "visibility": "public", "text": "他人のノート"},
            {"id": "skip-empty", "userId": "u-bob", "visibility": "public", "text": "   "},
            {"id": "ok-1", "userId": "u-bob", "visibility": "public", "text": "公開ピン1 @mention"},
            {"id": "ok-2", "userId": "u-bob", "visibility": "public", "text": long_text},
            {"id": "ok-3", "userId": "u-bob", "visibility": "public", "text": "公開ピン3"},
            {"id": "ok-4-over-limit", "userId": "u-bob", "visibility": "public", "text": "4件目は入らない"},
        ],
    }
    msk.users_show = mock.Mock(return_value=profile)
    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "紹介だよ", "reason": "intro"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text="@sango @bob のこと教えて"))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    ctx = run_llm.await_args.kwargs["user_intro_context"]
    assert "公開ピン1 @\u200bmention" in ctx
    assert ("あ" * 250 + "…") in ctx
    assert "公開ピン3" in ctx
    for forbidden in (
        "ホーム限定",
        "フォロワー限定",
        "ダイレクト",
        "CW本文",
        "センシティブ投稿",
        "センシティブ画像付き",
        "リプライ",
        "引用",
        "他人のノート",
        "4件目は入らない",
    ):
        assert forbidden not in ctx


async def test_user_intro_resolves_by_display_name_and_nickname_with_honorific(
    msk, store, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "FF_USER_INTRO_ENABLE", True)

    store.ensure_user("u-alice", "alice", "アリス")
    store.set_nickname("u-alice", "ありちゃん", "alice")
    store.set_profile("u-alice", "紅茶が大好き", "alice")

    alice_profile = {
        "id": "u-alice",
        "username": "alice",
        "name": "アリス",
        "description": "紅茶派",
        "isFollowing": True,
        "isFollowed": True,
    }
    users_show = mock.Mock(return_value=alice_profile)
    msk.users_show = users_show

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "紅茶が好きな人だよ", "reason": "intro"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text="@sango ありちゃんのこと教えて"))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    users_show.assert_called_once_with(user_id="u-alice")
    ctx = run_llm.await_args.kwargs["user_intro_context"]
    assert "公開表示名: アリス" in ctx
    assert "紅茶派" in ctx
    assert "紅茶が大好き" in ctx
    assert "ありちゃん" not in ctx


@pytest.mark.parametrize(
    "scenario,query_text,users_show_mock",
    [
        (
            "non_ff_one_way",
            "@sango @stranger ってどんな人？",
            mock.Mock(
                return_value={
                    "id": "u-stranger",
                    "username": "stranger",
                    "name": "部外者",
                    "description": "秘密のbio",
                    "isFollowing": True,
                    "isFollowed": False,
                    "pinnedNotes": [{"id": "p", "userId": "u-stranger", "visibility": "public", "text": "秘密ピン"}],
                }
            ),
        ),
        (
            "nobot_user",
            "@sango @quiet ってどんな人？",
            mock.Mock(
                return_value={
                    "id": "u-quiet",
                    "username": "quiet",
                    "name": "静かな人",
                    "description": "よろしく #nobot",
                    "isFollowing": True,
                    "isFollowed": True,
                    "pinnedNotes": [{"id": "p", "userId": "u-quiet", "visibility": "public", "text": "見せないピン"}],
                }
            ),
        ),
        (
            "unknown_name",
            "@sango 知らない人ってどんな人？",
            mock.Mock(side_effect=AssertionError("should not call users_show")),
        ),
        (
            "api_error",
            "@sango @broken ってどんな人？",
            mock.Mock(side_effect=RuntimeError("api down")),
        ),
    ],
)
async def test_user_intro_hides_reason_for_non_ff_nobot_missing_and_api_error(
    msk, store, monkeypatch, scenario, query_text, users_show_mock
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "FF_USER_INTRO_ENABLE", True)
    msk.users_show = users_show_mock

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "よく知らないんだ", "reason": "not_found"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text=query_text))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    ctx = run_llm.await_args.kwargs["user_intro_context"]
    assert ctx == mention._USER_INTRO_NOT_FOUND_CONTEXT
    assert "秘密" not in ctx
    assert "見せない" not in ctx
    assert "nobot" not in ctx.lower()


async def test_user_intro_ambiguous_name_requests_clarification(msk, store, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "FF_USER_INTRO_ENABLE", True)

    store.ensure_user("u-a", "alice_a", "たろう")
    store.ensure_user("u-b", "alice_b", "たろう")
    msk.users_show = mock.Mock(side_effect=AssertionError("users_show must not be called"))

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "どっちのたろうさん？", "reason": "ambiguous"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text="@sango たろうさんってどんな人？"))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["user_intro_context"] == mention._USER_INTRO_AMBIGUOUS_CONTEXT


async def test_user_intro_self_request_is_allowed(msk, store, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "FF_USER_INTRO_ENABLE", True)

    store.set_profile("user-1", "夜更かししがち", "user_1")
    msk.users_show = mock.Mock(
        return_value={
            "id": "user-1",
            "username": "user_1",
            "name": "みー",
            "description": "ゲーム好き",
            "isFollowing": True,
            "isFollowed": True,
        }
    )
    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "夜更かししがちだよね", "reason": "self"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text="@sango わたしのこと教えて"))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    ctx = run_llm.await_args.kwargs["user_intro_context"]
    assert "質問者本人" in ctx
    assert "ゲーム好き" in ctx
    assert "夜更かししがち" in ctx


@pytest.mark.parametrize(
    "text",
    [
        "@sango さんごってどんな人？",
        "@sango 今日の天気について教えて",
        "@sango Pythonについて教えて",
        "@sango @sango ってどんな人？",
    ],
)
async def test_user_intro_ignores_bot_self_and_generic_terms(msk, store, monkeypatch, text):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "FF_USER_INTRO_ENABLE", True)
    msk.users_show = mock.Mock(side_effect=AssertionError("users_show must not be called"))

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "うーん", "reason": "normal"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text=text))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["user_intro_context"] == ""


# ---------------------------------------------------------------------------
# Web search (Issue #35 item 2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "enable,api_key",
    [
        (False, "tvly-key"),
        (True, ""),
    ],
)
async def test_web_search_disabled_or_missing_key_skips_search(
    msk, store, monkeypatch, enable, api_key
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "WEB_SEARCH_ENABLE", enable)
    monkeypatch.setattr(mention.config, "TAVILY_API_KEY", api_key)

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    search_mock = mock.AsyncMock(side_effect=AssertionError("search_web must not be called"))
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "うーん", "reason": "ok"}
    )

    with mock.patch.object(mention.web_search, "search_web", search_mock), \
         mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text="@sango 検索: Python 3.14"))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["web_search_executor"] is None
    assert run_llm.await_args.kwargs["web_search_hint"] == ""


@pytest.mark.parametrize(
    "text,expected_query",
    [
        ("@sango 検索: Python 3.14", "Python 3.14"),
        ("@sango 検索：東京の天気", "東京の天気"),
        ("@sango /search Misskey 最新版", "Misskey 最新版"),
        ("@sango 今日の天気 検索", "今日の天気"),
        ("@sango Python 3.14　検索？", "Python 3.14"),
        ("@sango 東京の天気について調べて", "東京の天気"),
        ("@sango ラーメンを検索して！", "ラーメン"),
        ("@sango Python 3.14を調べてほしい", "Python 3.14"),
    ],
)
async def test_web_search_triggers_pass_hint_and_executor_and_sanitize_reply(
    msk, store, monkeypatch, text, expected_query
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "WEB_SEARCH_ENABLE", True)
    monkeypatch.setattr(mention.config, "TAVILY_API_KEY", "tvly-test")

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={
            "action": "reply",
            "reaction": "🔍",
            "reply": "調べたよ、@someone 新しいリリースが出てるみたい",
            "reason": "search",
            "used_web_search": True,
        }
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text=text))
        await fakes.wait_until(lambda: len(msk.created_notes()) == 1)

    assert run_llm.await_args.kwargs["web_search_hint"] == expected_query
    assert callable(run_llm.await_args.kwargs["web_search_executor"])

    sent_text = msk.created_notes()[-1]["text"]
    assert "@\u200bsomeone" in sent_text
    assert "@someone" not in sent_text


async def test_web_search_empty_command_asks_for_query_without_calling_api_or_llm(
    msk, store, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "WEB_SEARCH_ENABLE", True)
    monkeypatch.setattr(mention.config, "TAVILY_API_KEY", "tvly-test")

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    search_mock = mock.AsyncMock(side_effect=AssertionError("search_web must not be called"))
    run_llm = mock.AsyncMock(side_effect=AssertionError("run_llm must not be called"))

    with mock.patch.object(mention.web_search, "search_web", search_mock), \
         mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text="@sango 検索:"))
        await fakes.wait_until(lambda: len(msk.created_notes()) == 1)

    assert msk.created_notes()[-1]["text"] == mention._WEB_SEARCH_EMPTY_QUERY_REPLY


async def test_web_search_ignores_demonstrative_only_hint_and_allows_autonomous_chat(
    msk, store, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "WEB_SEARCH_ENABLE", True)
    monkeypatch.setattr(mention.config, "TAVILY_API_KEY", "tvly-test")

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "どれのこと？", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text="@sango これ調べて"))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["web_search_hint"] == ""
    assert callable(run_llm.await_args.kwargs["web_search_executor"])


async def test_autonomous_web_search_end_to_end_multi_step_and_rate_limits(
    msk, store, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "WEB_SEARCH_ENABLE", True)
    monkeypatch.setattr(mention.config, "TAVILY_API_KEY", "tvly-test")
    monkeypatch.setattr(mention.config, "WEB_SEARCH_USER_COOLDOWN_SECONDS", 60.0)
    monkeypatch.setattr(mention.config, "WEB_SEARCH_DAILY_LIMIT", 2)
    monkeypatch.setattr(mention.config, "WEB_SEARCH_MAX_STEPS", 3)

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    mention.llm.clear_runtime_state()

    # 1) 検索不要な通常会話では Tavily API もクールダウンも消費しない
    casual_chat = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "やっほー", "reason": "chat"}
    )
    with mock.patch.object(
        mention.web_search, "search_web", mock.AsyncMock(side_effect=AssertionError("must not search"))
    ), mock.patch.object(mention.llm.openrouter, "chat_with_history", casual_chat):
        await handler._handle_llm(fakes.note(nid="n0", user_id="user-1", text="@sango おはよう"))
        await fakes.wait_until(lambda: len(msk.created_notes()) == 1)

    assert await handler._web_search_limiter.check_cooldown("user-1") is False

    # 2) 通常会話（コマンドなし）でも自律的に2回追い検索し、同一リクエスト内はクールダウンで止まらない
    autonomous_chat = mock.AsyncMock(
        side_effect=[
            {"action": "search", "query": "Claude 最新 2026", "time_range": "month", "topic": "general", "reason": "1st"},
            {"action": "search", "query": "Claude release Dec 2026", "time_range": "week", "topic": "news", "reason": "2nd"},
            {"action": "reply", "reaction": "🔍", "reply": "@someone 最新版が出てるよ", "reason": "done"},
        ]
    )
    search_mock = mock.AsyncMock(
        side_effect=[
            [mention.web_search.SearchResult(title="古い記事", content="2月の話", published_date="2026-02-01")],
            [mention.web_search.SearchResult(title="最新記事", content="12月の新モデル", published_date="2026-12-28")],
        ]
    )
    with mock.patch.object(mention.web_search, "search_web", search_mock), \
         mock.patch.object(mention.llm.openrouter, "chat_with_history", autonomous_chat):
        await handler._handle_llm(fakes.note(nid="n1", user_id="user-1", text="@sango Claudeの最新モデルってどうなってる？"))
        await fakes.wait_until(lambda: len(msk.created_notes()) == 2)

    assert search_mock.await_count == 2
    assert "@\u200bsomeone" in msk.created_notes()[-1]["text"]

    # 3) リクエスト終了後、同一ユーザーの明示的検索依頼はクールダウンで即座に止まる
    with mock.patch.object(
        mention.llm, "run_llm", mock.AsyncMock(side_effect=AssertionError("must not call llm"))
    ):
        await handler._handle_llm(fakes.note(nid="n2", user_id="user-1", text="@sango 検索: Rust"))
        await fakes.wait_until(lambda: len(msk.created_notes()) == 3)

    assert msk.created_notes()[-1]["text"] == mention._WEB_SEARCH_COOLDOWN_REPLY

    # 4) 別ユーザーは全体日次上限（2回消費済み）で即座に止まる
    with mock.patch.object(
        mention.llm, "run_llm", mock.AsyncMock(side_effect=AssertionError("must not call llm"))
    ):
        await handler._handle_llm(fakes.note(nid="n3", user_id="user-2", text="@sango Go 検索"))
        await fakes.wait_until(lambda: len(msk.created_notes()) == 4)

    assert msk.created_notes()[-1]["text"] == mention._WEB_SEARCH_DAILY_LIMIT_REPLY

    # 5) 管理者は上限・クールダウン対象外で検索できる
    admin_chat = mock.AsyncMock(
        side_effect=[
            {"action": "search", "query": "Go 1.26", "time_range": "month", "topic": "general", "reason": "admin"},
            {"action": "reply", "reaction": "🔍", "reply": "調べたよ", "reason": "ok"},
        ]
    )
    admin_search = mock.AsyncMock(
        return_value=[mention.web_search.SearchResult(title="Go", content="リリース情報")]
    )
    with mock.patch.object(mention.web_search, "search_web", admin_search), \
         mock.patch.object(mention.llm.openrouter, "chat_with_history", admin_chat):
        await handler._handle_llm(fakes.note(nid="n4", user_id="admin-id", text="@sango Go 検索"))
        await fakes.wait_until(lambda: len(msk.created_notes()) == 5)

    assert admin_search.await_count == 1
    assert msk.created_notes()[-1]["text"] == "調べたよ"


# ---------------------------------------------------------------------------
# Custom emoji visual recognition & reactions
# ---------------------------------------------------------------------------


def _make_emoji_catalog(tmp_path):
    from src.services.emoji_catalog import CustomEmoji, EmojiCatalog

    catalog = EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
        ttl_seconds=3600.0,
    )
    catalog._emojis = {
        "blob_03": CustomEmoji("blob_03", "ねこ", ("cat",), "https://cdn.example/blob_03.webp"),
        "good_01": CustomEmoji("good_01", "感情", ("nice",), "https://cdn.example/good_01.png"),
        "vec": CustomEmoji("vec", "感情", (), "https://cdn.example/vec.svg"),
    }
    catalog._loaded_at = 1e12  # ensure_loaded で外部通信しない
    catalog.set_description("blob_03", "布団にくるまる猫")
    catalog.save_descriptions()
    return catalog


async def test_custom_emoji_disabled_skips_visual_and_palette(msk, store, tmp_path, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ENABLE", False)
    catalog = _make_emoji_catalog(tmp_path)

    handler = mention.MentionHandler(
        msk, store, admin_id="admin-id", my_username="sango", emoji_catalog=catalog
    )
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "ふーん", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(fakes.note(user_id="user-1", text="@sango :blob_03:"))
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    assert run_llm.await_args.kwargs["image_urls"] is None
    assert run_llm.await_args.kwargs["emoji_context"] == ""
    assert run_llm.await_args.kwargs["reaction_emoji_palette"] == ""


async def test_custom_emoji_short_message_passes_image_and_sanitizes_reaction(
    msk, store, tmp_path, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ALLOWLIST", ("blob_03", "good_01"))
    catalog = _make_emoji_catalog(tmp_path)

    handler = mention.MentionHandler(
        msk, store, admin_id="admin-id", my_username="sango", emoji_catalog=catalog
    )
    prepare = mock.AsyncMock(
        side_effect=lambda u: mention.image_utils.PreparedEmojiImage(image_url=u, is_animated=False)
    )
    run_llm = mock.AsyncMock(
        side_effect=[
            {"action": "reply", "reaction": ":blob_03:", "reply": "かわいいね", "reason": "ok"},
            {"action": "reply", "reaction": ":hallucinated:", "reply": "えへへ", "reason": "ok"},
        ]
    )

    with mock.patch.object(mention.image_utils, "prepare_emoji_image", prepare), \
         mock.patch.object(mention.llm, "run_llm", run_llm):
        # 1) ローカル＋リモートカスタム絵文字単体 → 画像2枚＋実在カスタム絵文字リアクション
        await handler._handle_llm(
            fakes.note(
                nid="e1",
                user_id="user-1",
                text="@sango :blob_03: :wave@remote.example:",
                emojis={"wave@remote.example": "https://remote.example/wave.png"},
            )
        )
        await fakes.wait_until(lambda: len(msk.created_notes()) == 1)

        # 2) LLM が存在しない :hallucinated: を返したら ❤️ にフォールバック
        await handler._handle_llm(
            fakes.note(nid="e2", user_id="user-1", text="@sango " + "あ" * 55 + " :blob_03:")
        )
        await fakes.wait_until(lambda: len(msk.created_notes()) == 2)

    first_kwargs = run_llm.await_args_list[0].kwargs
    assert first_kwargs["image_urls"] == [
        "https://cdn.example/blob_03.webp",
        "https://remote.example/wave.png",
    ]
    assert first_kwargs["image_retry_on_error"] is True
    assert "画像そのものの見た目・表情・文字を優先" in first_kwargs["emoji_context"]
    assert "- :blob_03: — 布団にくるまる猫" in first_kwargs["reaction_emoji_palette"]

    # 2通目は50文字超の長文なので絵文字画像認識を発動しないが、学習済み辞書説明はテキスト補助として渡す
    second_kwargs = run_llm.await_args_list[1].kwargs
    assert second_kwargs["image_urls"] is None
    assert second_kwargs["image_retry_on_error"] is False
    assert "画像は添付されていません" in second_kwargs["emoji_context"]
    assert "布団にくるまる猫" in second_kwargs["emoji_context"]
    assert ":blob_03:=布団にくるまる猫" in second_kwargs["emoji_history_note"]

    reactions = [
        params["reaction"]
        for name, params in msk.calls
        if name == "notes_reactions_create" and params["reaction"] != "💭"
    ]
    assert reactions == [":blob_03:", "❤️"]


async def test_emoji_admin_commands_gate_and_scan_flow(msk, store, tmp_path, monkeypatch):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_CATEGORIES", ("ねこ", "感情"))
    catalog = _make_emoji_catalog(tmp_path)
    catalog.refresh = mock.AsyncMock(return_value=True)

    handler = mention.MentionHandler(
        msk, store, admin_id="admin-id", my_username="sango", emoji_catalog=catalog
    )

    # 非管理者は拒否
    await handler.handle(fakes.note(nid="c0", user_id="user-1", text="@sango 絵文字カテゴリ一覧"))
    assert "限られてるんだ" in msk.created_notes()[-1]["text"]

    # 管理者: カテゴリ一覧
    await handler.handle(fakes.note(nid="c1", user_id="admin-id", text="@sango 絵文字カテゴリ一覧"))
    cat_reply = msk.created_notes()[-1]["text"]
    assert "合計 3件" in cat_reply
    assert "感情: 2件" in cat_reply
    assert "ねこ: 1件" in cat_reply

    # 管理者: 同期
    await handler.handle(fakes.note(nid="c2", user_id="admin-id", text="@sango 絵文字同期"))
    assert "同期したよ" in msk.created_notes()[-1]["text"]

    # 管理者: スキャン（blob_03は既存スキップ、good_01は新規学習、vecはSVGで失敗・非対応）
    entry_mock = mock.AsyncMock(
        return_value={"description": "サムズアップする手（了解の時）", "tags": ["了解"], "reaction_ready": True}
    )
    prepare_static = mock.AsyncMock(
        side_effect=lambda u, **kw: mention.image_utils.PreparedEmojiImage(image_url=u, is_animated=False)
    )
    with mock.patch.object(mention.image_utils, "prepare_emoji_image", prepare_static), \
         mock.patch.object(mention.openrouter, "describe_custom_emoji_entry", entry_mock), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler.handle(fakes.note(nid="c3", user_id="admin-id", text="@sango 絵文字スキャン"))

    scan_reply = msk.created_notes()[-1]["text"]
    assert "新規学習: 1件 / 既存スキップ: 1件 / 失敗・非対応: 1件" in scan_reply
    assert catalog.get_description("good_01") == "サムズアップする手（了解の時）"
    # 既存の手動説明は上書きされない
    assert catalog.get_description("blob_03") == "布団にくるまる猫"
    assert (tmp_path / "emoji_descriptions.json").exists()

    # 強制スキャン時は既存説明も再生成される（2枚なのでバッチAPIが使われる）
    force_batch_mock = mock.AsyncMock(
        return_value={
            "blob_03": {"description": "再生成された説明", "tags": ["ねこ"], "reaction_ready": True},
            "good_01": {"description": "再生成2", "tags": ["了解"], "reaction_ready": True},
        }
    )
    with mock.patch.object(mention.image_utils, "prepare_emoji_image", prepare_static), \
         mock.patch.object(mention.openrouter, "describe_custom_emojis_batch", force_batch_mock), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler.handle(fakes.note(nid="c4", user_id="admin-id", text="@sango 絵文字スキャン 強制"))
    assert "新規学習: 2件 / 既存スキップ: 0件 / 失敗・非対応: 1件" in msk.created_notes()[-1]["text"]
    assert catalog.get_description("blob_03") == "再生成された説明"


async def test_emoji_scan_all_batches_saves_incrementally_and_falls_back_on_error(
    msk, store, tmp_path, monkeypatch
):
    from src.services.emoji_catalog import CustomEmoji, EmojiCatalog

    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_CATEGORIES", ())
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ALLOWLIST", ())
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_SCAN_BATCH_SIZE", 2)

    catalog = EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
    )
    catalog._emojis = {
        "e1": CustomEmoji("e1", "", (), "https://cdn.example/e1.png"),
        "e2": CustomEmoji("e2", "", (), "https://cdn.example/e2.png"),
        "e3": CustomEmoji("e3", "", (), "https://cdn.example/e3.png"),
        "e4_bad": CustomEmoji("e4_bad", "", (), "https://cdn.example/e4.gif"),
    }
    catalog.refresh = mock.AsyncMock(return_value=True)

    handler = mention.MentionHandler(
        msk, store, admin_id="admin-id", my_username="sango", emoji_catalog=catalog
    )

    # 1バッチ目(e1, e2)は成功、2バッチ目(e3, e4_bad)はバッチ失敗→1枚ずつフォールバックでe3のみ救済
    batch_mock = mock.AsyncMock(
        side_effect=[
            {
                "e1": {"description": "絵文字1", "tags": ["嬉しい"], "reaction_ready": True},
                "e2": {"description": "絵文字2", "tags": ["眠い"], "reaction_ready": True},
            },
            None,
        ]
    )
    entry_mock = mock.AsyncMock(
        side_effect=[
            {"description": "絵文字3", "tags": ["了解"], "reaction_ready": True},
            None,
        ]
    )
    save_spy = mock.Mock(wraps=catalog.save_descriptions)
    catalog.save_descriptions = save_spy

    prepare_static = mock.AsyncMock(
        side_effect=lambda u, **kw: mention.image_utils.PreparedEmojiImage(image_url=u, is_animated=False)
    )
    with mock.patch.object(mention.image_utils, "prepare_emoji_image", prepare_static), \
         mock.patch.object(mention.openrouter, "describe_custom_emojis_batch", batch_mock), \
         mock.patch.object(mention.openrouter, "describe_custom_emoji_entry", entry_mock), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler.handle(fakes.note(nid="all-1", user_id="admin-id", text="@sango 絵文字スキャン 全件"))

    assert "新規学習: 3件 / 既存スキップ: 0件 / 失敗・非対応: 1件" in msk.created_notes()[-1]["text"]
    # 2バッチそれぞれで途中保存される
    assert save_spy.call_count == 2
    assert catalog.get_description("e1") == "絵文字1"
    assert catalog.get_description("e3") == "絵文字3"
    assert catalog.get_description("e4_bad") == ""


async def test_emoji_scan_all_skips_sensitive_emojis_without_sending_to_llm(
    msk, store, tmp_path, monkeypatch
):
    from src.services.emoji_catalog import CustomEmoji, EmojiCatalog

    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_CATEGORIES", ())
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ALLOWLIST", ())

    catalog = EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
    )
    catalog._emojis = {
        "safe_1": CustomEmoji("safe_1", "", (), "https://cdn.example/safe_1.png", is_sensitive=False),
        "nsfw_1": CustomEmoji("nsfw_1", "", (), "https://cdn.example/nsfw_1.png", is_sensitive=True),
    }
    catalog.refresh = mock.AsyncMock(return_value=True)

    handler = mention.MentionHandler(
        msk, store, admin_id="admin-id", my_username="sango", emoji_catalog=catalog
    )
    prepare_mock = mock.AsyncMock(
        side_effect=lambda u, **kw: mention.image_utils.PreparedEmojiImage(image_url=u, is_animated=False)
    )
    entry_mock = mock.AsyncMock(
        return_value={"description": "安全な絵文字", "tags": ["嬉しい"], "reaction_ready": True}
    )

    with mock.patch.object(mention.image_utils, "prepare_emoji_image", prepare_mock), \
         mock.patch.object(mention.openrouter, "describe_custom_emoji_entry", entry_mock), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler.handle(fakes.note(nid="sens-1", user_id="admin-id", text="@sango 絵文字スキャン 全件 強制"))

    # センシティブ絵文字は画像URL検証にもLLMにも渡されない
    prepare_mock.assert_awaited_once()
    assert prepare_mock.await_args.args == ("https://cdn.example/safe_1.png",)
    entry_mock.assert_awaited_once()
    assert entry_mock.await_args.args[0] == "safe_1"
    assert catalog.get_description("safe_1") == "安全な絵文字"
    assert catalog.get_description("nsfw_1") == ""
    assert "新規学習: 1件 / 既存スキップ: 0件 / センシティブ除外: 1件 / 失敗・非対応: 0件" in msk.created_notes()[-1]["text"]


async def test_reply_context_includes_my_reaction_with_emoji_description(
    msk, store, tmp_path, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ENABLE", True)
    catalog = _make_emoji_catalog(tmp_path)

    msk.parent_note = {
        "id": "p1",
        "text": "んーそっかぁ",
        "visibility": "home",
        "userId": "user-1",
        "user": {"id": "user-1", "username": "alice", "name": "アリス"},
        "myReaction": ":blob_03:",
    }

    handler = mention.MentionHandler(
        msk, store, admin_id="admin-id", my_username="sango", emoji_catalog=catalog
    )
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "猫の絵文字をつけたよ", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(
            fakes.note(
                nid="c1",
                user_id="user-1",
                text="@sango なんでその絵文字を選んだ？",
                replyId="p1",
                visibility="home",
            )
        )
        await fakes.wait_until(lambda: len(msk.created_notes()) == 1)

    reply_ctx = run_llm.await_args.kwargs["reply_context"]
    assert "[さんごのリアクション: :blob_03:（布団にくるまる猫）]" in reply_ctx


async def test_emoji_sync_prunes_newly_sensitive_descriptions(msk, store, tmp_path, monkeypatch):
    from src.services.emoji_catalog import CustomEmoji, EmojiCatalog

    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ENABLE", True)
    catalog = EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
    )
    catalog.set_description("safe_1", "安全", tags=["安全"], reaction_ready=True)
    catalog.set_description("turned_nsfw", "以前は安全だった", tags=["ネタ"], reaction_ready=True)
    catalog.set_description("removed_from_server", "消された絵文字", tags=["旧"], reaction_ready=True)
    catalog.save_descriptions()

    async def fake_refresh():
        catalog._emojis = {
            "safe_1": CustomEmoji("safe_1", "", (), "https://cdn.example/safe_1.png", is_sensitive=False),
            "turned_nsfw": CustomEmoji("turned_nsfw", "", (), "https://cdn.example/nsfw.png", is_sensitive=True),
        }
        return True

    catalog.refresh = mock.AsyncMock(side_effect=fake_refresh)
    handler = mention.MentionHandler(
        msk, store, admin_id="admin-id", my_username="sango", emoji_catalog=catalog
    )

    await handler.handle(fakes.note(nid="sync-1", user_id="admin-id", text="@sango 絵文字同期"))

    assert catalog.get_description("turned_nsfw") == ""
    assert catalog.get_description("removed_from_server") == ""
    assert catalog.get_description("safe_1") == "安全"
    assert "センシティブ辞書削除: 1件" in msk.created_notes()[-1]["text"]
    assert "削除済み絵文字整理: 1件" in msk.created_notes()[-1]["text"]


async def test_emoji_scan_animated_only_overwrites_animated_with_contact_sheet(
    msk, store, tmp_path, monkeypatch
):
    from src.services.emoji_catalog import CustomEmoji, EmojiCatalog
    from src.services.image_utils import PreparedEmojiImage

    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ENABLE", True)

    catalog = EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
    )
    catalog._emojis = {
        "static_cat": CustomEmoji("static_cat", "", (), "https://cdn.example/static.png"),
        "ablob_mimic": CustomEmoji("ablob_mimic", "", (), "https://cdn.example/mimic.gif"),
    }
    catalog.set_description("static_cat", "静止画の猫", tags=["猫"], reaction_ready=True)
    catalog.set_description("ablob_mimic", "旧: ちょこんと座る猫", tags=["猫"], reaction_ready=True)
    catalog.save_descriptions()
    catalog.refresh = mock.AsyncMock(return_value=True)

    async def fake_prepare(url: str, **kw):
        if "mimic" in url:
            return PreparedEmojiImage(
                image_url="data:image/png;base64,AAA",
                is_animated=True,
                frame_count=27,
                total_duration_ms=3780,
                sampled_frames=4,
                animation_note="アニメーション絵文字の4コマ展開（左→右に時間経過、全27フレーム・1ループ約3.8秒）",
            )
        return PreparedEmojiImage(image_url=url, is_animated=False)

    entry_mock = mock.AsyncMock(
        return_value={
            "description": "猫から牙をむくミミックに豹変するアニメ",
            "tags": ["ネタ", "驚き", "ミミック"],
            "reaction_ready": False,
        }
    )
    handler = mention.MentionHandler(
        msk, store, admin_id="admin-id", my_username="sango", emoji_catalog=catalog
    )

    with mock.patch.object(mention.image_utils, "prepare_emoji_image", mock.AsyncMock(side_effect=fake_prepare)), \
         mock.patch.object(mention.openrouter, "describe_custom_emoji_entry", entry_mock), \
         mock.patch.object(mention.asyncio, "sleep", mock.AsyncMock()):
        await handler.handle(fakes.note(nid="anim-1", user_id="admin-id", text="@sango 絵文字スキャン アニメ"))

    # 静止画はスキップされ、アニメ絵文字だけコマ送り画像＋注釈付きで上書きされる
    entry_mock.assert_awaited_once()
    assert entry_mock.await_args.args == ("ablob_mimic", "data:image/png;base64,AAA")
    assert "4コマ展開" in entry_mock.await_args.kwargs["animation_note"]
    assert catalog.get_description("static_cat") == "静止画の猫"
    assert catalog.get_description("ablob_mimic") == "猫から牙をむくミミックに豹変するアニメ"
    assert "新規学習: 1件 / 既存スキップ: 1件 / 失敗・非対応: 0件" in msk.created_notes()[-1]["text"]


async def test_short_animated_emoji_mention_attaches_contact_sheet_and_animation_note(
    msk, store, tmp_path, monkeypatch
):
    from src.services.image_utils import PreparedEmojiImage

    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "CUSTOM_EMOJI_ENABLE", True)
    catalog = _make_emoji_catalog(tmp_path)

    prepared = PreparedEmojiImage(
        image_url="data:image/png;base64,FASTBEAR",
        is_animated=True,
        frame_count=12,
        total_duration_ms=240,
        sampled_frames=4,
        animation_note="アニメーション絵文字の4コマ展開（左→右に時間経過、全12フレーム・1ループ約0.24秒・高速ループ）",
    )
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": ":blob_03:", "reply": "すごく速く動いてるね", "reason": "ok"}
    )
    handler = mention.MentionHandler(
        msk, store, admin_id="admin-id", my_username="sango", emoji_catalog=catalog
    )

    with mock.patch.object(mention.image_utils, "prepare_emoji_image", mock.AsyncMock(return_value=prepared)), \
         mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler._handle_llm(
            fakes.note(nid="anim-m1", user_id="user-1", text="@sango :blob_03: 動いてる？")
        )
        await fakes.wait_until(lambda: len(msk.created_notes()) == 1)

    kwargs = run_llm.await_args.kwargs
    assert kwargs["image_urls"] == ["data:image/png;base64,FASTBEAR"]
    assert "高速ループ" in kwargs["emoji_context"]


async def test_casual_chat_does_not_hijack_follow_unfollow_nickname_or_dice(
    msk, store, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    store.ensure_user("user-1", "alice", "アリス")
    store.set_nickname("user-1", "ありす", "alice")

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "❤️", "reply": "なるほどね", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        for idx, body in enumerate([
            "@sango 友達にフォロー解除してって言われたんだよね",
            "@sango フォローしてくれてありがとう！",
            "@sango 妹をみーって呼んでるの？",
            "@sango R2D2ってかわいいよね",
            "@sango https://example.com/1d6 見てみて",
        ]):
            await handler.handle(fakes.note(nid=f"safe-{idx}", user_id="user-1", text=body))
        await fakes.wait_until(lambda: run_llm.await_count == 5)

    # フォロー解除もニックネーム上書きもダイス誤爆も起きていない
    assert all(name != "following_delete" for name, _ in msk.calls)
    assert store.get("user-1")["nickname"] == "ありす"


async def test_greeting_plus_search_reaches_llm_without_intent_lockout(
    msk, store, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    monkeypatch.setattr(mention.config, "WEB_SEARCH_ENABLE", True)
    monkeypatch.setattr(mention.config, "TAVILY_API_KEY", "test-key")

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(
        return_value={"action": "reply", "reaction": "🔍", "reply": "調べたよ", "reason": "ok"}
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm):
        await handler.handle(
            fakes.note(nid="gs-1", user_id="user-1", text="@sango こんにちは、今日の天気調べて")
        )
        await fakes.wait_until(lambda: run_llm.await_count == 1)

    kwargs = run_llm.await_args.kwargs
    assert kwargs["intent_hint"] == ""
    assert kwargs["web_search_executor"] is not None


async def test_todo_uppercase_done_synonyms_and_quiet_hours(msk, store):
    from datetime import datetime

    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")

    # 深夜 04:00 に当たる遅延は 08:00〜08:15 へ繰り延べられる
    now_2am = datetime(2027, 1, 2, 2, 0, 0)
    with mock.patch.object(mention.random, "randint", return_value=300):
        shifted = mention._compute_todo_delay(now=now_2am, raw_delay=7200)
    # 02:00 + 6h05m = 08:05 -> 21900秒
    assert shifted == 6 * 3600 + 300

    # 昼間 12:00 + 1時間 = 13:00 はそのまま
    now_noon = datetime(2027, 1, 2, 12, 0, 0)
    assert mention._compute_todo_delay(now=now_noon, raw_delay=3600) == 3600

    # 大文字 TODO: で起動する
    async def immediate(_awaitable, timeout=None):
        _awaitable.close()
        return None

    with mock.patch.object(mention.asyncio, "wait_for", immediate), \
         mock.patch.object(mention, "_compute_todo_delay", return_value=1):
        await handler.handle(fakes.note(nid="t-upper", user_id="user-1", text="@sango TODO: 牛乳を買う"))
    assert ("notes_reactions_create", {"note_id": "t-upper", "reaction": "👍"}) in msk.calls

    # 「終わった」「完了」でも停止できる
    event = mention.asyncio.Event()
    event.owner_id = "user-1"
    handler._todo_stop_events["rem-2"] = event
    await handler.handle(
        fakes.note(nid="done-2", user_id="user-1", text="@sango 終わったよ！", replyId="rem-2")
    )
    assert event.is_set()
    assert "お疲れさま" in msk.created_notes()[-1]["text"]


async def test_self_reply_cache_miss_hydrates_parent_context_and_tracks_thread(
    msk, store, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")

    # 1) 時報などの自己単独ノートへの返信（キャッシュミス）→ 親文脈が復元される
    msk.parent_note = {
        "id": "signal-19",
        "userId": msk.my_id,
        "user": {"id": msk.my_id, "username": "sango", "name": "さんご"},
        "visibility": "public",
        "text": "もうすぐ夜ごはんの時間だね。何が食べたいとか、ある？",
    }
    chat = mock.AsyncMock(
        side_effect=[
            {"action": "reply", "reaction": "🍛", "reply": "カレーいいね！", "reason": "ok"},
            {"action": "reply", "reaction": "❤️", "reply": "甘口が好きなんだ", "reason": "ok"},
        ]
    )
    orig_create = msk.notes_create
    created_ids = ["sango-reply-1", "sango-reply-2"]

    def fake_create(**kwargs):
        orig_create(**kwargs)
        nid = created_ids.pop(0)
        return {"createdNote": {"id": nid}}

    msk.notes_create = fake_create

    with mock.patch.object(mention.llm.openrouter, "chat_with_history", chat):
        await handler._handle_llm(
            fakes.note(nid="u1", user_id="user-1", text="@sango カレー！", replyId="signal-19")
        )
        await fakes.wait_until(lambda: chat.await_count == 1)

        # 2) 続けて sango-reply-1 に返信 → 同一スレッドのキャッシュヒットで履歴継続（reply_context 再取得なし）
        msk.parent_note = {
            "id": "sango-reply-1",
            "userId": msk.my_id,
            "user": {"id": msk.my_id, "username": "sango", "name": "さんご"},
            "visibility": "public",
            "text": "カレーいいね！",
        }
        await handler._handle_llm(
            fakes.note(nid="u2", user_id="user-1", text="@sango 甘口派なんだよね", replyId="sango-reply-1")
        )
        await fakes.wait_until(lambda: chat.await_count == 2)

    first_kwargs = chat.await_args_list[0].kwargs
    assert "[さんご]: もうすぐ夜ごはんの時間だね。何が食べたいとか、ある？" in first_kwargs["reply_context"]
    assert "言葉で返信" in first_kwargs["convo_context"]

    second_msgs = chat.await_args_list[1].args[0]
    second_kwargs = chat.await_args_list[1].kwargs
    assert any("カレー！" in m["content"] for m in second_msgs)
    assert second_kwargs["reply_context"] == ""


async def test_quote_renote_passes_public_context_and_blocks_private_cw_nobot(
    msk, store, monkeypatch
):
    monkeypatch.setattr(mention.config, "LLM_ENABLE", True)
    handler = mention.MentionHandler(msk, store, admin_id="admin-id", my_username="sango")
    run_llm = mock.AsyncMock(return_value=_llm_reply())
    validate = mock.AsyncMock(return_value=["https://media.example/rainbow.png"])

    # 1) 公開引用リノート（本文＋画像あり）
    public_rn = fakes.note(
        nid="q1",
        user_id="user-1",
        text="@sango これ見て！",
        renoteId="orig-1",
        renote={
            "id": "orig-1",
            "userId": "other-1",
            "user": {"id": "other-1", "username": "alice", "name": "アリス", "description": ""},
            "visibility": "public",
            "text": "きれいな虹が出たよ！",
            "files": [{"type": "image/png", "url": "https://media.example/rainbow.png"}],
        },
    )
    # 2) 非公開(followers)引用リノート → 遮断
    private_rn = fakes.note(
        nid="q2",
        user_id="user-1",
        text="@sango これ見て！",
        renoteId="orig-2",
        renote={
            "id": "orig-2",
            "userId": "other-1",
            "user": {"id": "other-1", "username": "alice", "name": "アリス", "description": ""},
            "visibility": "followers",
            "text": "フォロワー限定の秘密",
        },
    )
    # 3) CW付き引用リノート（呼び出し側にCWなし）→ 遮断
    cw_rn = fakes.note(
        nid="q3",
        user_id="user-1",
        text="@sango これ見て！",
        renoteId="orig-3",
        renote={
            "id": "orig-3",
            "userId": "other-1",
            "user": {"id": "other-1", "username": "alice", "name": "アリス", "description": ""},
            "visibility": "public",
            "cw": "ネタバレ",
            "text": "犯人は〇〇",
        },
    )
    # 4) #nobot ユーザーの引用リノート → 遮断
    nobot_rn = fakes.note(
        nid="q4",
        user_id="user-1",
        text="@sango これ見て！",
        renoteId="orig-4",
        renote={
            "id": "orig-4",
            "userId": "other-nobot",
            "user": {"id": "other-nobot", "username": "quiet", "name": "静か", "description": "#nobot"},
            "visibility": "public",
            "text": "触らないでね",
        },
    )

    with mock.patch.object(mention.llm, "run_llm", run_llm), \
         mock.patch.object(mention.image_utils, "validate_image_urls", validate):
        for n in (public_rn, private_rn, cw_rn, nobot_rn):
            await handler._handle_llm(n)
        await fakes.wait_until(lambda: run_llm.await_count == 4)

    first = run_llm.await_args_list[0].kwargs
    assert "[引用元ノート (アリス)]: きれいな虹が出たよ！" in first["reply_context"]
    assert first["image_urls"] == ["https://media.example/rainbow.png"]

    for idx in (1, 2, 3):
        kw = run_llm.await_args_list[idx].kwargs
        assert kw["reply_context"] == ""
        assert kw["image_urls"] is None
