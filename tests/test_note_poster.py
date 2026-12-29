"""Unit tests for ``src.services.note_poster.NotePoster``."""

from __future__ import annotations

from unittest import mock

import pytest

import fakes
from src.services.note_poster import (
    MAX_NOTE_TEXT_CHARS,
    TRUNCATION_NOTICE,
    NotePoster,
)


def _poster(msk=None) -> tuple[NotePoster, fakes.FakeMisskey]:
    msk = msk or fakes.FakeMisskey()
    return NotePoster(msk, my_id=msk.my_id), msk


@pytest.mark.parametrize(
    ("visibility", "extra", "expected_visibility", "expected_visible"),
    [
        ("public", {}, "public", None),
        ("home", {}, "home", None),
        ("followers", {}, "specified", ["author"]),
        (
            "specified",
            {"visibleUserIds": ["author", "bot-id", "other"]},
            "specified",
            ["author", "other"],
        ),
        (
            "specified",
            {"visibleUserIds": ["bot-id"]},
            "specified",
            ["author"],
        ),
    ],
)
@pytest.mark.parametrize(
    ("cw", "expected_cw"),
    [
        (None, None),
        ("ネタバレを含みます", "ネタバレを含みます"),
        ("", None),
    ],
)
async def test_reply_params_table(
    visibility,
    extra,
    expected_visibility,
    expected_visible,
    cw,
    expected_cw,
):
    poster, msk = _poster()
    note = fakes.note(
        nid="n1",
        user_id="author",
        visibility=visibility,
        **extra,
    )
    if cw is not None:
        note["cw"] = cw

    result = await poster.reply(note, "やあ")

    expected = {
        "text": "やあ",
        "reply_id": "n1",
        "visibility": expected_visibility,
    }
    if expected_visible is not None:
        expected["visible_user_ids"] = expected_visible
    if expected_cw:
        expected["cw"] = expected_cw
    assert msk.calls[-1] == ("notes_create", expected)
    assert result == {"createdNote": {"id": "created-1"}}


async def test_reply_uses_user_object_when_user_id_is_missing():
    poster, msk = _poster()
    note = fakes.note(nid="n1", user_id="author", visibility="specified")
    note.pop("userId")
    note["visibleUserIds"] = ["bot-id"]

    await poster.reply(note, "ひみつ")

    assert msk.created_notes()[-1]["visible_user_ids"] == ["author"]


async def test_reply_cw_override_distinguishes_unset_and_none():
    poster, msk = _poster()
    cw_note = fakes.note(nid="n1", cw="親のCW")
    plain_note = fakes.note(nid="n2")

    await poster.reply(cw_note, "継承")
    await poster.reply(cw_note, "明示なし", cw=None)
    await poster.reply(cw_note, "差し替え", cw="子のCW")
    await poster.reply(plain_note, "追加", cw="新しいCW")

    created = msk.created_notes()
    assert created[0]["cw"] == "親のCW"
    assert "cw" not in created[1]
    assert created[2]["cw"] == "子のCW"
    assert created[3]["cw"] == "新しいCW"


async def test_reply_overrides_visible_user_ids():
    poster, msk = _poster()
    note = fakes.note(
        nid="n1",
        user_id="author",
        visibility="specified",
        visibleUserIds=["author", "other"],
    )

    await poster.reply(note, "上書き", visible_user_ids=["other"])
    await poster.reply(note, "消す", visible_user_ids=None)

    created = msk.created_notes()
    assert created[0]["visible_user_ids"] == ["other"]
    assert "visible_user_ids" not in created[1]


async def test_reply_falls_back_for_blank_text():
    poster, msk = _poster()

    await poster.reply(fakes.note(), "   ")

    assert msk.created_notes()[-1]["text"] == "……？"


async def test_reply_truncates_long_text():
    poster, msk = _poster()

    await poster.reply(fakes.note(), "あ" * 3500)

    text = msk.created_notes()[-1]["text"]
    assert len(text) == MAX_NOTE_TEXT_CHARS
    assert text.endswith(TRUNCATION_NOTICE)


async def test_reply_keeps_text_at_the_limit():
    poster, msk = _poster()
    text = "あ" * MAX_NOTE_TEXT_CHARS

    await poster.reply(fakes.note(), text)

    assert msk.created_notes()[-1]["text"] == text


async def test_standalone_defaults_to_public():
    poster, msk = _poster()

    result = await poster.standalone("つぶやき")

    assert msk.calls[-1] == (
        "notes_create",
        {"text": "つぶやき", "visibility": "public"},
    )
    assert result == {"createdNote": {"id": "created-1"}}


async def test_standalone_accepts_visibility_and_cw_overrides():
    poster, msk = _poster()

    await poster.standalone(
        "ひみつ",
        visibility="specified",
        visible_user_ids=["user-1"],
        cw="秘密",
    )

    assert msk.created_notes()[-1] == {
        "text": "ひみつ",
        "visibility": "specified",
        "visible_user_ids": ["user-1"],
        "cw": "秘密",
    }


async def test_renote_does_not_inherit_cw_and_has_no_reply_id():
    poster, msk = _poster()
    note = fakes.note(nid="n1", user_id="author", cw="親のCW")

    await poster.renote(note, "引用")

    assert msk.created_notes()[-1] == {
        "text": "引用",
        "renote_id": "n1",
        "visibility": "public",
    }


async def test_renote_uses_audience_and_specified_recipients():
    poster, msk = _poster()
    note = fakes.note(
        nid="n1",
        user_id="author",
        visibility="specified",
        visibleUserIds=["author", "bot-id"],
    )

    await poster.renote(note, "引用")

    assert msk.created_notes()[-1] == {
        "text": "引用",
        "renote_id": "n1",
        "visibility": "specified",
        "visible_user_ids": ["author"],
    }


async def test_standalone_and_renote_truncate_long_text():
    poster, msk = _poster()
    text = "あ" * 3500

    await poster.standalone(text)
    await poster.renote(fakes.note(), text)

    for created in msk.created_notes():
        assert len(created["text"]) == MAX_NOTE_TEXT_CHARS
        assert created["text"].endswith(TRUNCATION_NOTICE)


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("reply", (fakes.note(), "やあ")),
        ("standalone", ("やあ",)),
        ("renote", (fakes.note(), "やあ")),
    ],
)
async def test_create_reraises_api_errors(method, args):
    poster, msk = _poster()
    msk.notes_create = mock.Mock(side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        await getattr(poster, method)(*args)


def test_poster_falls_back_to_msk_my_id():
    msk = fakes.FakeMisskey()
    poster = NotePoster(msk)
    note = fakes.note(
        user_id="author",
        visibility="specified",
        visibleUserIds=["author", "bot-id"],
    )

    params = poster.build_reply_params(note, "ひみつ")

    assert params["visible_user_ids"] == ["author"]
