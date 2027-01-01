"""Unit tests for ``src.handlers.timeline.TimelineHandler``."""

from __future__ import annotations

from datetime import datetime
from unittest import mock

import pytest

import fakes
import src.handlers.timeline as timeline
from src.handlers.timeline import TimelineHandler
from src.stores.user_store import UserStore


def make_handler(msk, tmp_path) -> TimelineHandler:
    store = UserStore(str(tmp_path / "user_data.sqlite3"), msk, msk.my_id)
    store.load()
    return TimelineHandler(msk, store, msk.my_id)


async def test_timeline_ignores_empty_notes(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    await handler.handle(fakes.note(text=""))
    await handler.handle(fakes.note(text=None))
    assert not msk.created_notes()


async def test_timeline_ignores_renotes(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    await handler.handle(fakes.note(text="さんごちゃん", renoteId="original"))
    assert not msk.created_notes()


async def test_timeline_ignores_own_notes(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    await handler.handle(fakes.note(user_id=msk.my_id, text="さんごちゃん"))
    assert not msk.created_notes()


async def test_timeline_ignores_mentions(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    await handler.handle(fakes.note(text="さんごちゃん", mentions=[msk.my_id]))
    assert not msk.created_notes()


async def test_timeline_ignores_notes_without_keywords(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    await handler.handle(fakes.note(text="今日はいい天気だね"))
    assert not msk.created_notes()


async def test_timeline_may_answer_a_call(msk, tmp_path):
    handler = make_handler(msk, tmp_path)

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(nid="n1", user_id="user-1", text="ねえさんごちゃん"))

    reply = msk.created_notes()[-1]
    assert reply["text"] == "呼んだ？ user_user-1さん"
    assert reply["reply_id"] == "n1"
    assert reply["visibility"] == "public"


async def test_timeline_narrows_a_followers_reply_to_the_author(msk, tmp_path):
    handler = make_handler(msk, tmp_path)

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(
            nid="n1", user_id="author", text="ねえさんごちゃん", visibility="followers"
        ))

    reply = msk.created_notes()[-1]
    assert reply["visibility"] == "specified"
    assert reply["visible_user_ids"] == ["author"]


async def test_timeline_skips_cw_sensitive_and_reply_notes_for_call(msk, tmp_path):
    handler = make_handler(msk, tmp_path)

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(
            nid="n1", user_id="author", text="ねえさんごちゃん", cw="ネタバレ注意"
        ))
        await handler.handle(fakes.note(
            nid="n2", user_id="author", text="ねえさんごちゃん", replyId="other-note"
        ))
        await handler.handle(fakes.note(
            nid="n3",
            user_id="author",
            text="ねえさんごちゃん",
            files=[{"type": "image/png", "url": "https://cdn.example/a.png", "isSensitive": True}],
        ))

    assert not msk.created_notes()


async def test_timeline_ignores_nobot_users(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = "よろしくお願いします。 #nobot"

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(nid="n1", user_id="user-1", text="ねえさんごちゃん"))

    assert ("users_show", {"user_id": "user-1"}) in msk.calls
    assert not msk.created_notes()


async def test_timeline_accepts_fullwidth_and_case_insensitive_hashtag(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = "＃NoBot"

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(text="ねえさんごちゃん"))

    assert not msk.created_notes()


async def test_timeline_does_not_match_nobot_prefix_of_longer_hashtag(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = "#nobotです"

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(nid="n1", text="ねえさんごちゃん"))

    assert msk.created_notes()[-1]["reply_id"] == "n1"


async def test_timeline_ignores_plain_nobot_without_hash(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = "nobot"

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(nid="n1", text="ねえさんごちゃん"))

    assert msk.created_notes()[-1]["reply_id"] == "n1"


async def test_timeline_ignores_different_hashtag_with_nobot_prefix(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = "#nobotanical"

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(nid="n1", text="ねえさんごちゃん"))

    assert msk.created_notes()[-1]["reply_id"] == "n1"


async def test_timeline_skips_when_profile_cannot_be_fetched(msk, tmp_path):
    handler = make_handler(msk, tmp_path)

    with (
        mock.patch.object(timeline.random, "randint", return_value=1),
        mock.patch.object(msk, "users_show", side_effect=RuntimeError("boom")),
    ):
        await handler.handle(fakes.note(text="ねえさんごちゃん"))

    assert not msk.created_notes()


async def test_timeline_caches_nobot_check(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = "#nobot"

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(nid="n1", text="ねえさんごちゃん"))
        msk.relation["description"] = ""
        await handler.handle(fakes.note(nid="n2", text="ねえさんごちゃん"))

    assert sum(1 for name, _ in msk.calls if name == "users_show") == 1
    assert not msk.created_notes()


async def test_timeline_refreshes_nobot_cache_after_ttl(msk, tmp_path):
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = "#nobot"

    with (
        mock.patch.object(timeline.random, "randint", return_value=1),
        mock.patch.object(timeline, "monotonic", side_effect=[0.0, 601.0, 601.0]),
    ):
        await handler.handle(fakes.note(nid="n1", text="ねえさんごちゃん"))
        msk.relation["description"] = ""
        await handler.handle(fakes.note(nid="n2", text="ねえさんごちゃん"))

    assert sum(1 for name, _ in msk.calls if name == "users_show") == 2
    assert msk.created_notes()[-1]["reply_id"] == "n2"


async def test_timeline_retries_nobot_check_after_fetch_failure(msk, tmp_path):
    handler = make_handler(msk, tmp_path)

    with (
        mock.patch.object(timeline.random, "randint", return_value=1),
        mock.patch.object(msk, "users_show", side_effect=[RuntimeError("boom"), {"description": ""}]),
    ):
        await handler.handle(fakes.note(nid="n1", text="ねえさんごちゃん"))
        await handler.handle(fakes.note(nid="n2", text="ねえさんごちゃん"))

    assert msk.created_notes()[-1]["reply_id"] == "n2"


async def test_timeline_can_skip_a_call_randomly(msk, tmp_path):
    handler = make_handler(msk, tmp_path)

    with mock.patch.object(timeline.random, "randint", return_value=2):
        await handler.handle(fakes.note(text="ねえさんごちゃん"))

    assert not msk.created_notes()


async def test_timeline_requires_text_around_the_call(msk, tmp_path):
    handler = make_handler(msk, tmp_path)

    with mock.patch.object(timeline.random, "randint", return_value=1):
        await handler.handle(fakes.note(text="さんごちゃん"))

    assert not msk.created_notes()


# ---------------------------------------------------------------------------
# Timeline topic monologue (V1)
# ---------------------------------------------------------------------------


def _enable_monologue(monkeypatch):
    monkeypatch.setattr(timeline.config, "LLM_ENABLE", True)
    monkeypatch.setattr(timeline.config, "TIMELINE_MONOLOGUE_ENABLE", True)


def _fixed_time(hour: int) -> datetime:
    return datetime(2026, 12, 29, hour, 0, 0)


async def test_monologue_is_disabled_by_default(msk, tmp_path, monkeypatch):
    monkeypatch.setattr(timeline.config, "LLM_ENABLE", True)
    monkeypatch.setattr(timeline.config, "TIMELINE_MONOLOGUE_ENABLE", False)
    handler = make_handler(msk, tmp_path)
    gen = mock.AsyncMock()

    with mock.patch.object(timeline.openrouter, "generate_timeline_monologue", gen):
        for i in range(6):
            await handler.handle(
                fakes.note(nid=f"n{i}", user_id=f"u{i % 2}", text=f"今日はいい天気だね {i}")
            )

    gen.assert_not_awaited()
    assert not msk.created_notes()
    assert not any(name == "users_show" for name, _ in msk.calls)


@pytest.mark.parametrize(
    "extra",
    [
        {"visibility": "followers"},
        {"visibility": "specified", "visibleUserIds": ["u1"]},
        {"visibility": "unknown"},
        {"cw": "ネタバレ注意"},
        {"files": [{"type": "image/png", "isSensitive": True}]},
        {"replyId": "parent-1"},
        {"mentions": ["other-user"]},
        {"text": "短い"},
    ],
)
async def test_monologue_filters_ineligible_notes(msk, tmp_path, monkeypatch, extra):
    _enable_monologue(monkeypatch)
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = ""

    params = {"nid": "n1", "user_id": "u1", "text": "今日はラーメン食べたいな"}
    params.update(extra)
    await handler.handle(fakes.note(**params))

    assert len(handler._topic_buffer) == 0


async def test_monologue_filters_bot_and_nobot_and_profile_error(msk, tmp_path, monkeypatch):
    _enable_monologue(monkeypatch)
    handler = make_handler(msk, tmp_path)

    # isBot ユーザー
    bot_note = fakes.note(nid="b1", user_id="bot-other", text="時報をお知らせします！")
    bot_note["user"]["isBot"] = True
    await handler.handle(bot_note)
    assert len(handler._topic_buffer) == 0

    # #nobot ユーザー
    msk.relation["description"] = "よろしく #nobot"
    await handler.handle(fakes.note(nid="nb1", user_id="u-nobot", text="今日はいい天気だね"))
    assert len(handler._topic_buffer) == 0

    # プロフィール取得失敗（fail-closed）
    with mock.patch.object(msk, "users_show", side_effect=RuntimeError("api down")):
        await handler.handle(fakes.note(nid="err1", user_id="u-err", text="今日はいい天気だね"))
    assert len(handler._topic_buffer) == 0


async def test_monologue_posts_public_note_with_anonymized_public_and_home_snippets(
    msk, tmp_path, monkeypatch
):
    _enable_monologue(monkeypatch)
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = ""
    gen = mock.AsyncMock(
        return_value={
            "should_post": True,
            "text": "なんだかみんなお腹すいてるみたい……わたしも何か食べたいな",
            "reason": "food",
        }
    )

    notes = [
        fakes.note(nid="n1", user_id="alice", name="アリス", text="ラーメン食べたい https://example.com/a", visibility="public"),
        fakes.note(nid="n2", user_id="bob", name="ボブ", text="@charlie お昼ごはん何にしようかな", visibility="home"),
        fakes.note(nid="n3", user_id="alice", name="アリス", text="今日はカレーの気分なんだよね", visibility="public"),
        fakes.note(nid="n4", user_id="bob", name="ボブ", text="お腹すいたーそろそろ休憩したい", visibility="home"),
        fakes.note(nid="n5", user_id="alice", name="アリス", text="甘いスイーツも食べたいかも", visibility="public"),
    ]

    with (
        mock.patch.object(timeline.clock, "now", return_value=_fixed_time(12)),
        mock.patch.object(timeline.openrouter, "generate_timeline_monologue", gen),
    ):
        for note in notes:
            await handler.handle(note)

    gen.assert_awaited_once()
    snippets = gen.await_args.args[0]
    assert len(snippets) == 5
    joined = "\n".join(snippets)
    assert "アリス" not in joined
    assert "ボブ" not in joined
    assert "alice" not in joined
    assert "@charlie" not in joined
    assert "https://example.com/a" not in joined
    assert "ラーメン食べたい" in joined

    posted = msk.created_notes()
    assert len(posted) == 1
    assert posted[0] == {
        "text": "なんだかみんなお腹すいてるみたい……わたしも何か食べたいな",
        "visibility": "public",
    }
    assert len(handler._topic_buffer) == 0


async def test_monologue_requires_min_notes_and_distinct_authors(msk, tmp_path, monkeypatch):
    _enable_monologue(monkeypatch)
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = ""
    gen = mock.AsyncMock(return_value={"should_post": False, "text": "", "reason": "skip"})

    with (
        mock.patch.object(timeline.clock, "now", return_value=_fixed_time(14)),
        mock.patch.object(timeline.openrouter, "generate_timeline_monologue", gen),
    ):
        # 1人の連投5件だけでは発火しない
        for i in range(5):
            await handler.handle(fakes.note(nid=f"a{i}", user_id="solo", text=f"ひとりで連投してるよ {i}"))
        gen.assert_not_awaited()

        # 2人目が入って条件を満たすと初めて評価される
        await handler.handle(fakes.note(nid="b1", user_id="second", text="こっちも作業中だよー"))
        gen.assert_awaited_once()


@pytest.mark.parametrize(
    ("hour", "expected_calls"),
    [
        (2, 1),
        (3, 0),
        (5, 0),
        (7, 0),
        (8, 1),
    ],
)
async def test_monologue_respects_timesignal_quiet_hours(
    msk, tmp_path, monkeypatch, hour, expected_calls
):
    _enable_monologue(monkeypatch)
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = ""
    gen = mock.AsyncMock(return_value={"should_post": False, "text": "", "reason": "skip"})

    with (
        mock.patch.object(timeline.clock, "now", return_value=_fixed_time(hour)),
        mock.patch.object(timeline.openrouter, "generate_timeline_monologue", gen),
    ):
        for i in range(5):
            await handler.handle(
                fakes.note(nid=f"h{i}", user_id=f"u{i % 2}", text=f"時間帯テストの投稿だよ {i}")
            )

    assert gen.await_count == expected_calls


async def test_monologue_respects_eval_and_post_cooldowns(msk, tmp_path, monkeypatch):
    _enable_monologue(monkeypatch)
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = ""
    now_value = [1000.0]

    def fake_monotonic():
        return now_value[0]

    gen = mock.AsyncMock(
        side_effect=[
            {"should_post": False, "text": "", "reason": "nothing"},
            {"should_post": True, "text": "いい天気みたいだね〜", "reason": "weather"},
            {"should_post": True, "text": "また別の話題だね〜", "reason": "another"},
        ]
    )

    with (
        mock.patch.object(timeline, "monotonic", side_effect=fake_monotonic),
        mock.patch.object(timeline.clock, "now", return_value=_fixed_time(15)),
        mock.patch.object(timeline.openrouter, "generate_timeline_monologue", gen),
    ):
        # 5件たまって1回目の評価（沈黙）
        for i in range(5):
            await handler.handle(fakes.note(nid=f"c{i}", user_id=f"u{i % 2}", text=f"最初の話題だよ {i}"))
        assert gen.await_count == 1

        # 10分後は評価クールダウン（30分）内なので呼ばれない
        now_value[0] += 600.0
        await handler.handle(fakes.note(nid="c5", user_id="u1", text="すぐ次の投稿だよ"))
        assert gen.await_count == 1

        # 31分後は再評価されて投稿成功
        now_value[0] += 1300.0
        await handler.handle(fakes.note(nid="c6", user_id="u0", text="天気の話題がきたよ"))
        assert gen.await_count == 2
        assert len(msk.created_notes()) == 1

        # 投稿後2時間は投稿クールダウン（3時間）内なので5件溜まっても呼ばれない
        now_value[0] += 7200.0
        for i in range(5):
            await handler.handle(fakes.note(nid=f"d{i}", user_id=f"u{i % 2}", text=f"2時間後の話題だよ {i}"))
        assert gen.await_count == 2

        # 投稿から3時間超経過すれば再び評価・投稿される
        now_value[0] += 3700.0
        await handler.handle(fakes.note(nid="d5", user_id="u1", text="3時間後の話題だよ"))
        assert gen.await_count == 3
        assert len(msk.created_notes()) == 2


async def test_monologue_prunes_expired_buffer_entries(msk, tmp_path, monkeypatch):
    _enable_monologue(monkeypatch)
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = ""
    now_value = [1000.0]
    gen = mock.AsyncMock(return_value={"should_post": False, "text": "", "reason": "skip"})

    with (
        mock.patch.object(timeline, "monotonic", side_effect=lambda: now_value[0]),
        mock.patch.object(timeline.clock, "now", return_value=_fixed_time(16)),
        mock.patch.object(timeline.openrouter, "generate_timeline_monologue", gen),
    ):
        for i in range(4):
            await handler.handle(fakes.note(nid=f"old{i}", user_id=f"u{i % 2}", text=f"古い投稿だよ {i}"))

        # 2時間超経過で古い4件は失効する
        now_value[0] += 7201.0
        await handler.handle(fakes.note(nid="new1", user_id="u0", text="新しい投稿1だよ"))
        await handler.handle(fakes.note(nid="new2", user_id="u1", text="新しい投稿2だよ"))

    assert len(handler._topic_buffer) == 2
    gen.assert_not_awaited()


async def test_monologue_blocks_mentions_and_truncates_long_output(msk, tmp_path, monkeypatch):
    _enable_monologue(monkeypatch)
    handler = make_handler(msk, tmp_path)
    msk.relation["description"] = ""
    now_value = [1000.0]

    gen = mock.AsyncMock(
        side_effect=[
            {"should_post": True, "text": "@alice 元気そうだったね", "reason": "bad mention"},
            {"should_post": True, "text": "あ" * 400, "reason": "too long"},
        ]
    )

    with (
        mock.patch.object(timeline, "monotonic", side_effect=lambda: now_value[0]),
        mock.patch.object(timeline.clock, "now", return_value=_fixed_time(18)),
        mock.patch.object(timeline.openrouter, "generate_timeline_monologue", gen),
    ):
        for i in range(5):
            await handler.handle(fakes.note(nid=f"g{i}", user_id=f"u{i % 2}", text=f"ガードテスト投稿 {i}"))
        assert not msk.created_notes()

        now_value[0] += 1900.0
        await handler.handle(fakes.note(nid="g5", user_id="u1", text="次のガードテスト投稿"))

    posted = msk.created_notes()
    assert len(posted) == 1
    assert len(posted[0]["text"]) == timeline.MONOLOGUE_OUTPUT_MAX_CHARS
