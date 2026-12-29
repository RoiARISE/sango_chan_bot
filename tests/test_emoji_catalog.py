"""Unit tests for ``src.services.emoji_catalog``."""

from __future__ import annotations

from contextlib import contextmanager
from unittest import mock

import pytest

from src.services import emoji_catalog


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

    with mock.patch.object(emoji_catalog.httpx, "AsyncClient", side_effect=factory):
        yield


def _sample_emojis_payload():
    return {
        "emojis": [
            {
                "name": "blob_03",
                "category": "ねこ",
                "aliases": ["cat", "blanket"],
                "url": "https://cdn.example/blob_03.webp",
            },
            {
                "name": "good_01",
                "category": "感情",
                "aliases": ["ok", "nice"],
                "url": "https://cdn.example/good_01.png",
            },
            {
                "name": "vector_icon",
                "category": "感情",
                "aliases": [],
                "url": "https://cdn.example/vector.svg",
            },
            {
                "name": "misc_1",
                "category": None,
                "aliases": [],
                "url": "https://cdn.example/misc_1.png",
            },
        ]
    }


async def test_catalog_refresh_ttl_and_error_keeps_previous_cache(tmp_path, monkeypatch):
    now = 100.0
    monkeypatch.setattr(emoji_catalog, "monotonic", lambda: now)

    catalog = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
        ttl_seconds=60.0,
    )

    with install_client(response=FakeResponse(body=_sample_emojis_payload())):
        await catalog.ensure_loaded()
        assert catalog.emoji_count == 4
        assert len(FakeAsyncClient.instances) == 1
        assert FakeAsyncClient.instances[0].request["url"] == "https://3.5mbps.net/api/emojis"

        # TTL 内は再取得しない
        now = 130.0
        await catalog.ensure_loaded()
        assert len(FakeAsyncClient.instances) == 1

    # TTL 経過後の失敗では既存キャッシュを失わない
    now = 200.0
    with install_client(error=RuntimeError("network down")):
        await catalog.ensure_loaded()
    assert catalog.emoji_count == 4
    assert catalog.get("blob_03") is not None


async def test_descriptions_roundtrip_and_corrupt_json_fallback(tmp_path):
    desc_path = tmp_path / "emoji_descriptions.json"
    catalog = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(desc_path),
    )

    catalog.set_description("blob_03", "布団にくるまって震える猫")
    catalog.save_descriptions()

    reloaded = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(desc_path),
    )
    assert reloaded.get_description("blob_03") == "布団にくるまって震える猫"

    # 破損 JSON でも例外を投げず空辞書扱い
    desc_path.write_text("{broken json", encoding="utf-8")
    assert reloaded.load_descriptions() == {}


async def test_palette_filtering_priority_limit_and_empty_default(tmp_path, monkeypatch):
    catalog = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
    )
    with install_client(response=FakeResponse(body=_sample_emojis_payload())):
        await catalog.refresh()

    # 未指定＋辞書空なら安全側でパレット空
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_ALLOWLIST", ())
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_CATEGORIES", ())
    assert catalog.get_palette_emojis() == []
    assert catalog.build_reaction_palette_text() == ""

    # allowlist > categories > 手動辞書 の優先順＋上限適用
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_ALLOWLIST", ("misc_1",))
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_CATEGORIES", ("感情",))
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_PALETTE_MAX", 3)
    catalog.set_description("blob_03", "布団にくるまる猫")
    catalog.set_description("good_01", "サムズアップ")

    palette = catalog.get_palette_emojis()
    assert [e.name for e in palette] == ["misc_1", "good_01", "vector_icon"]

    text = catalog.build_reaction_palette_text()
    assert "- :good_01: — サムズアップ" in text
    assert "- :misc_1:" in text


async def test_sanitize_reaction_allows_only_existing_local_or_unicode(tmp_path):
    catalog = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
    )
    with install_client(response=FakeResponse(body=_sample_emojis_payload())):
        await catalog.refresh()

    assert catalog.sanitize_reaction(":blob_03:") == ":blob_03:"
    assert catalog.sanitize_reaction(":nonexistent:") == "❤️"
    assert catalog.sanitize_reaction(":blob_03@remote.example:") == "❤️"
    assert catalog.sanitize_reaction("🎉") == "🎉"
    assert catalog.sanitize_reaction("") == "❤️"


def test_token_extraction_short_message_check_and_svg_exclusion(tmp_path):
    assert emoji_catalog.extract_custom_emoji_tokens(
        ":blob_03: :wave@remote.example: :blob_03:"
    ) == [("blob_03", None), ("wave", "remote.example")]

    assert emoji_catalog.is_short_emoji_message(":blob_03:") is True
    assert emoji_catalog.is_short_emoji_message("おつかれ :blob_03:！") is True
    assert emoji_catalog.is_short_emoji_message("あ" * 50 + " :blob_03:") is True
    assert emoji_catalog.is_short_emoji_message("あ" * 51 + " :blob_03:") is False
    assert emoji_catalog.is_short_emoji_message("普通の文章") is False

    catalog = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
    )
    catalog._emojis = {
        "blob_03": emoji_catalog.CustomEmoji("blob_03", "ねこ", ("cat",), "https://cdn.example/blob_03.webp"),
        "vector_icon": emoji_catalog.CustomEmoji("vector_icon", "感情", (), "https://cdn.example/vector.svg"),
    }
    catalog.set_description("blob_03", "布団にくるまる猫")

    note = {"emojis": {"wave@remote.example": "https://remote.example/wave.png"}}
    urls, meta = catalog.resolve_emoji_media(
        note,
        [("blob_03", None), ("vector_icon", None), ("wave", "remote.example")],
        max_count=2,
    )
    # max_count=2 なので先頭2件が対象。2件目は .svg なので URL 除外される
    assert urls == ["https://cdn.example/blob_03.webp"]
    assert len(meta) == 2
    assert meta[0]["has_image"] is True
    assert meta[1]["has_image"] is False

    ctx = catalog.build_emoji_context(meta, has_attached_images=True)
    assert "画像そのものの見た目・表情・文字を優先" in ctx
    assert "布団にくるまる猫" in ctx


def test_v1_and_v2_description_json_compatibility(tmp_path):
    import json

    desc_path = tmp_path / "emoji_descriptions.json"
    desc_path.write_text(
        json.dumps(
            {
                "legacy_emoji": "手書きのV1説明",
                "v2_emoji": {
                    "description": "眠そうな猫",
                    "tags": ["眠い", "おやすみ"],
                    "reaction_ready": False,
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    catalog = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(desc_path),
    )
    loaded = catalog.load_descriptions()
    assert loaded["legacy_emoji"].description == "手書きのV1説明"
    assert loaded["legacy_emoji"].reaction_ready is True
    assert loaded["v2_emoji"].description == "眠そうな猫"
    assert loaded["v2_emoji"].tags == ("眠い", "おやすみ")
    assert loaded["v2_emoji"].reaction_ready is False

    catalog.save_descriptions()
    reloaded = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(desc_path),
    )
    assert reloaded.get_description_entry("v2_emoji") == loaded["v2_emoji"]


def test_context_aware_palette_selects_matching_emojis_within_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_ALLOWLIST", ())
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_CATEGORIES", ())
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_PALETTE_MAX", 10)
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_PALETTE_CONTEXT_MAX", 5)

    catalog = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
    )
    catalog._emojis = {
        f"e{i}": emoji_catalog.CustomEmoji(f"e{i}", "", (), f"https://cdn.example/e{i}.png")
        for i in range(30)
    }
    for i in range(25):
        catalog.set_description(f"e{i}", f"普段用の絵文字{i}", tags=["日常"], reaction_ready=True)
    catalog.set_description("e25", "ぐっすり寝ている猫", tags=["眠い", "おやすみ"], reaction_ready=True)
    catalog.set_description("e26", "うとうとする絵文字", tags=["睡眠", "眠い"], reaction_ready=True)
    for i in range(27, 30):
        catalog.set_description(f"e{i}", f"内輪ネタ{i}", tags=["内輪"], reaction_ready=False)

    selected = catalog.get_palette_emojis(query_text="今日はすごく眠いからおやすみ")
    selected_names = [e.name for e in selected]

    assert len(selected_names) == 10
    assert "e25" in selected_names[:2]
    assert "e26" in selected_names[:2]
    # reaction_ready=True が十分あるため、内輪ネタ（False）は定番枠に混ざらない
    assert all(f"e{i}" not in selected_names for i in range(27, 30))

    palette_text = catalog.build_reaction_palette_text(query_text="眠いよ")
    assert "[眠い, おやすみ]" in palette_text


async def test_sensitive_custom_emojis_are_excluded_everywhere(tmp_path, monkeypatch):
    payload = {
        "emojis": [
            {
                "name": "safe_cat",
                "category": "ねこ",
                "aliases": ["cat"],
                "url": "https://cdn.example/safe_cat.png",
            },
            {
                "name": "nsfw_emoji",
                "category": "ねこ",
                "aliases": ["nsfw"],
                "url": "https://cdn.example/nsfw_emoji.png",
                "isSensitive": True,
            },
        ]
    }
    catalog = emoji_catalog.EmojiCatalog(
        instance_url="3.5mbps.net",
        descriptions_file=str(tmp_path / "emoji_descriptions.json"),
    )
    with install_client(response=FakeResponse(body=payload)):
        await catalog.refresh()

    assert catalog.get("nsfw_emoji").is_sensitive is True
    assert [e.name for e in catalog.get_all_emojis()] == ["safe_cat"]
    assert [e.name for e in catalog.get_all_emojis(include_sensitive=True)] == [
        "safe_cat",
        "nsfw_emoji",
    ]

    # allowlist・カテゴリ・説明辞書に入っていてもパレットから必ず除外される
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_ALLOWLIST", ("nsfw_emoji", "safe_cat"))
    monkeypatch.setattr(emoji_catalog.config, "CUSTOM_EMOJI_CATEGORIES", ("ねこ",))
    catalog.set_description("nsfw_emoji", "手書き説明", tags=["ねこ"], reaction_ready=True)
    assert [e.name for e in catalog.get_palette_emojis(query_text="ねこ")] == ["safe_cat"]

    # リアクション検証でもセンシティブ絵文字は ❤️ へフォールバックされる
    assert catalog.sanitize_reaction(":safe_cat:") == ":safe_cat:"
    assert catalog.sanitize_reaction(":nsfw_emoji:") == "❤️"

    # 受信時の画像 URL 解決でも LLM へ送信対象にしない
    urls, meta = catalog.resolve_emoji_media(
        {"emojis": {"nsfw_emoji": "https://cdn.example/nsfw_emoji.png"}},
        [("nsfw_emoji", None), ("safe_cat", None)],
        max_count=2,
    )
    assert urls == ["https://cdn.example/safe_cat.png"]
    assert meta[0]["is_sensitive"] is True
    assert meta[0]["has_image"] is False
    assert meta[0]["description"] == ""
    ctx = catalog.build_emoji_context(meta, has_attached_images=True)
    assert "センシティブ指定のため画像は読み込んでいません" in ctx

    # 辞書クリーンアップ・リアクション表記・履歴メモ
    catalog.set_description("safe_cat", "かわいい白猫", tags=["猫"], reaction_ready=True)
    assert catalog.format_reaction_for_context(":safe_cat:") == ":safe_cat:（かわいい白猫）"
    assert catalog.format_reaction_for_context(":nsfw_emoji:") == ":nsfw_emoji:（センシティブ指定絵文字）"
    assert catalog.format_reaction_for_context("👀") == "👀"

    history_note = catalog.build_emoji_history_note(
        [
            {"token": ":safe_cat:", "description": "かわいい白猫", "is_sensitive": False},
            {"token": ":nsfw_emoji:", "description": "秘密", "is_sensitive": True},
        ]
    )
    assert history_note == "[カスタム絵文字の参考説明: :safe_cat:=かわいい白猫]"

    pruned = catalog.prune_sensitive_descriptions()
    assert pruned == 1
    assert catalog.get_description("nsfw_emoji") == ""
    assert catalog.get_description("safe_cat") == "かわいい白猫"

    # サーバーから消えた絵文字の整理
    catalog.set_description("deleted_emoji", "消えた絵文字", tags=["旧"], reaction_ready=True)
    sens_cnt, missing_cnt = catalog.prune_stale_descriptions(remove_missing=True)
    assert (sens_cnt, missing_cnt) == (0, 1)
    assert catalog.get_description("deleted_emoji") == ""
    assert catalog.get_description("safe_cat") == "かわいい白猫"
