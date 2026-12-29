"""自鯖カスタム絵文字カタログと説明辞書（data/emoji_descriptions.json）の管理。

Misskey の公開エンドポイント ``POST /api/emojis`` を既存の httpx で取得し、
許可カテゴリ・許可リスト・説明辞書に基づくリアクション用パレット構築、
リアクション妥当性検証、およびカスタム絵文字単体〜短文の URL 解決を行う。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
import json
import logging
import os
import re
from time import monotonic

import httpx

from .. import config

logger = logging.getLogger(__name__)

EMOJI_API_TIMEOUT_SECONDS = 15.0
CUSTOM_EMOJI_TOKEN_RE = re.compile(r":([A-Za-z0-9_+-]+)(?:@([A-Za-z0-9.-]+))?:")
_LOCAL_REACTION_RE = re.compile(r"^:([A-Za-z0-9_+-]+):$")
_REMOTE_REACTION_RE = re.compile(r"^:[A-Za-z0-9_+-]+@[A-Za-z0-9.-]+:$")
_PUNCTUATION_AND_SPACE_RE = re.compile(r"[\s、。.,!?！？…・〜~～\-_（）()「」『』\[\]]+")


@dataclass(frozen=True)
class CustomEmoji:
    name: str
    category: str = ""
    aliases: tuple[str, ...] = ()
    url: str = ""


def is_supported_emoji_image_url(url: str) -> bool:
    """マルチモーダル LLM へ渡す対象として妥当な絵文字画像 URL かを判定する（SVG 除外）。"""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = httpx.URL(url.strip())
    except Exception:
        return False
    if parsed.scheme != "https" or not parsed.host:
        return False
    path_lower = (parsed.path or "").lower()
    if path_lower.endswith(".svg"):
        return False
    return True


def extract_custom_emoji_tokens(text: str) -> list[tuple[str, str | None]]:
    """テキストに含まれるカスタム絵文字（:name: / :name@host:）を出現順・重複排除で返す。"""
    seen: set[tuple[str, str | None]] = set()
    tokens: list[tuple[str, str | None]] = []
    for match in CUSTOM_EMOJI_TOKEN_RE.finditer(text or ""):
        name = match.group(1)
        host = match.group(2)
        key = (name, host)
        if key not in seen:
            seen.add(key)
            tokens.append(key)
    return tokens


def is_short_emoji_message(
    text: str,
    *,
    max_non_emoji_chars: int | None = None,
) -> bool:
    """カスタム絵文字を含み、絵文字以外の通常テキストが短いメッセージかを判定する。"""
    if not text or not CUSTOM_EMOJI_TOKEN_RE.search(text):
        return False
    limit = (
        config.CUSTOM_EMOJI_VISUAL_MAX_TEXT_CHARS
        if max_non_emoji_chars is None
        else max_non_emoji_chars
    )
    without_emojis = CUSTOM_EMOJI_TOKEN_RE.sub("", text)
    residual = _PUNCTUATION_AND_SPACE_RE.sub("", without_emojis)
    return len(residual) <= limit


class EmojiCatalog:
    """自鯖カスタム絵文字のインメモリキャッシュと説明辞書を管理する。"""

    def __init__(
        self,
        *,
        instance_url: str | None = None,
        descriptions_file: str | None = None,
        ttl_seconds: float | None = None,
    ) -> None:
        self._instance_url = instance_url
        self._descriptions_file = descriptions_file
        self._ttl_seconds = ttl_seconds
        self._emojis: dict[str, CustomEmoji] = {}
        self._descriptions: dict[str, str] = {}
        self._descriptions_loaded = False
        self._loaded_at: float | None = None
        self._lock = asyncio.Lock()

    def _get_instance_url(self) -> str:
        return self._instance_url if self._instance_url is not None else config.INSTANCE_URL

    def _get_descriptions_file(self) -> str:
        return (
            self._descriptions_file
            if self._descriptions_file is not None
            else config.CUSTOM_EMOJI_DESCRIPTIONS_FILE
        )

    def _get_ttl_seconds(self) -> float:
        return (
            self._ttl_seconds
            if self._ttl_seconds is not None
            else config.CUSTOM_EMOJI_CATALOG_TTL_SECONDS
        )

    @property
    def emoji_count(self) -> int:
        return len(self._emojis)

    @property
    def description_count(self) -> int:
        return len(self._descriptions)

    def get(self, name: str) -> CustomEmoji | None:
        return self._emojis.get(name)

    def get_description(self, name: str) -> str:
        if not self._descriptions_loaded:
            self.load_descriptions()
        return self._descriptions.get(name, "")

    def set_description(self, name: str, description: str) -> None:
        if not self._descriptions_loaded:
            self.load_descriptions()
        cleaned = description.strip()
        if cleaned:
            self._descriptions[name] = cleaned

    def load_descriptions(self) -> dict[str, str]:
        """説明辞書 JSON を読み込む。未存在・破損時は空辞書として安全に扱う。"""
        path = self._get_descriptions_file()
        loaded: dict[str, str] = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for key, value in data.items():
                    if isinstance(key, str) and isinstance(value, str):
                        k = key.strip().strip(":")
                        v = value.strip()
                        if k and v:
                            loaded[k] = v
            else:
                logger.warning("絵文字説明辞書の形式が不正です（JSONオブジェクトではありません）: %s", path)
        except FileNotFoundError:
            pass
        except (OSError, json.JSONDecodeError):
            logger.warning("絵文字説明辞書の読み込みに失敗しました: %s", path, exc_info=True)

        self._descriptions = loaded
        self._descriptions_loaded = True
        return dict(self._descriptions)

    def save_descriptions(self) -> None:
        """説明辞書 JSON を原子的に保存する。"""
        path = self._get_descriptions_file()
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(self._descriptions, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp_path, path)

    async def refresh(self) -> bool:
        """POST /api/emojis から自鯖のカスタム絵文字一覧を取得・更新する。"""
        instance = self._get_instance_url().strip()
        if not instance:
            return False

        url = f"https://{instance}/api/emojis"
        async with httpx.AsyncClient() as client:
            try:
                response = await client.post(
                    url=url,
                    json={},
                    timeout=EMOJI_API_TIMEOUT_SECONDS,
                )
            except Exception as e:
                logger.warning(
                    "カスタム絵文字一覧の取得に失敗しました: url=%s, error=%s",
                    url,
                    type(e).__name__,
                )
                return False

        if not response.is_success:
            logger.warning(
                "カスタム絵文字一覧の取得が失敗ステータスを返しました: status=%s",
                response.status_code,
            )
            return False

        try:
            body = response.json()
        except Exception:
            logger.warning("カスタム絵文字一覧のJSONパースに失敗しました", exc_info=True)
            return False

        raw_emojis = body.get("emojis") if isinstance(body, dict) else None
        if not isinstance(raw_emojis, list):
            logger.warning("カスタム絵文字一覧レスポンスに emojis リストがありません")
            return False

        parsed: dict[str, CustomEmoji] = {}
        for item in raw_emojis:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            category = str(item.get("category") or "").strip()
            raw_aliases = item.get("aliases") or []
            aliases = (
                tuple(str(a).strip() for a in raw_aliases if isinstance(a, str) and a.strip())
                if isinstance(raw_aliases, list)
                else ()
            )
            emoji_url = str(item.get("url") or "").strip()
            parsed[name] = CustomEmoji(
                name=name,
                category=category,
                aliases=aliases,
                url=emoji_url,
            )

        self._emojis = parsed
        self._loaded_at = monotonic()
        if not self._descriptions_loaded:
            self.load_descriptions()
        logger.info("カスタム絵文字カタログを更新しました: %d件", len(parsed))
        return True

    async def ensure_loaded(self) -> None:
        """未ロードまたは TTL 経過時のみカタログを更新する。"""
        async with self._lock:
            if not self._descriptions_loaded:
                self.load_descriptions()
            if (
                self._loaded_at is None
                or (monotonic() - self._loaded_at) >= self._get_ttl_seconds()
            ):
                await self.refresh()

    def category_counts(self) -> list[tuple[str, int]]:
        """カテゴリ別の登録件数を件数降順で返す。"""
        counter = Counter(
            emoji.category if emoji.category else "未分類"
            for emoji in self._emojis.values()
        )
        return sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))

    def get_palette_emojis(self) -> list[CustomEmoji]:
        """許可リスト・許可カテゴリ・説明辞書に基づき、上限件数内のパレット絵文字一覧を返す。"""
        if not self._descriptions_loaded:
            self.load_descriptions()
        if not self._emojis:
            return []

        max_count = config.CUSTOM_EMOJI_PALETTE_MAX
        selected: list[CustomEmoji] = []
        seen: set[str] = set()

        def _add(emoji: CustomEmoji | None) -> None:
            if emoji is None or emoji.name in seen or len(selected) >= max_count:
                return
            seen.add(emoji.name)
            selected.append(emoji)

        # 1. 明示的な許可リスト（最優先）
        for raw_name in config.CUSTOM_EMOJI_ALLOWLIST:
            name = raw_name.strip().strip(":")
            _add(self._emojis.get(name))

        # 2. 許可カテゴリ
        allowed_categories = set(config.CUSTOM_EMOJI_CATEGORIES)
        if allowed_categories:
            for emoji in self._emojis.values():
                cat_label = emoji.category if emoji.category else "未分類"
                if emoji.category in allowed_categories or cat_label in allowed_categories:
                    _add(emoji)

        # 3. 説明辞書に手動またはスキャン済みで登録されている自鯖実在絵文字
        for name in self._descriptions:
            _add(self._emojis.get(name))

        return selected

    def build_reaction_palette_text(self) -> str:
        """LLM システムプロンプトへ渡すリアクション用絵文字パレットテキストを組み立てる。"""
        palette = self.get_palette_emojis()
        if not palette:
            return ""

        lines: list[str] = []
        for emoji in palette:
            desc = self._descriptions.get(emoji.name, "")
            if desc:
                lines.append(f"- :{emoji.name}: — {desc}")
            elif emoji.aliases:
                aliases_str = ", ".join(emoji.aliases[:5])
                lines.append(f"- :{emoji.name}: (別名: {aliases_str})")
            else:
                lines.append(f"- :{emoji.name}:")
        return "\n".join(lines)

    def sanitize_reaction(self, reaction: str | None, *, fallback: str = "❤️") -> str:
        """リアクション文字列を検証し、存在しない自鯖絵文字やリモート絵文字を安全にフォールバックする。"""
        if not reaction or not isinstance(reaction, str):
            return fallback
        cleaned = reaction.strip()
        if not cleaned:
            return fallback

        # リモート絵文字は Misskey リアクション不可のためフォールバック
        if _REMOTE_REACTION_RE.match(cleaned):
            return fallback

        local_match = _LOCAL_REACTION_RE.match(cleaned)
        if local_match:
            name = local_match.group(1)
            if name in self._emojis:
                return cleaned
            logger.info("カタログに存在しないカスタム絵文字リアクションをフォールバックします: %s", cleaned)
            return fallback

        return cleaned

    def resolve_emoji_media(
        self,
        note: dict,
        tokens: list[tuple[str, str | None]],
        *,
        max_count: int | None = None,
    ) -> tuple[list[str], list[dict]]:
        """カスタム絵文字トークンから画像URLリスト（SVG除外）とテキスト補助メタ情報を返す。"""
        if not self._descriptions_loaded:
            self.load_descriptions()

        limit = (
            config.CUSTOM_EMOJI_VISUAL_MAX_IMAGES
            if max_count is None
            else max_count
        )
        note_emojis = note.get("emojis") if isinstance(note.get("emojis"), dict) else {}

        image_urls: list[str] = []
        metadata: list[dict] = []

        for name, host in tokens[:limit]:
            token_str = f":{name}@{host}:" if host else f":{name}:"
            lookup_key = f"{name}@{host}" if host else name
            url = ""
            if isinstance(note_emojis.get(lookup_key), str):
                url = note_emojis[lookup_key].strip()
            elif not host and isinstance(note_emojis.get(name), str):
                url = note_emojis[name].strip()

            catalog_entry = None if host else self._emojis.get(name)
            if not url and catalog_entry is not None:
                url = catalog_entry.url

            has_image = False
            if url and is_supported_emoji_image_url(url):
                image_urls.append(url)
                has_image = True

            desc = "" if host else self._descriptions.get(name, "")
            aliases = catalog_entry.aliases if catalog_entry is not None else ()
            metadata.append(
                {
                    "token": token_str,
                    "name": name,
                    "description": desc,
                    "aliases": aliases,
                    "has_image": has_image,
                }
            )

        return image_urls, metadata

    @staticmethod
    def build_emoji_context(
        metadata: list[dict],
        *,
        has_attached_images: bool,
    ) -> str:
        """受信したカスタム絵文字の補助コンテキストを組み立てる。"""
        if not metadata:
            return ""

        lines: list[str] = []
        if has_attached_images:
            lines.append(
                "相手が送ったカスタム絵文字の画像が添付されています。"
                "絵文字の名前と実際の絵柄・ニュアンスが一致しない場合があるため、"
                "名前を鵜呑みにせず必ず添付された絵文字画像そのものの見た目・表情・文字を優先して解釈してください。"
            )
        else:
            lines.append("相手のメッセージにカスタム絵文字が含まれています（画像は取得できませんでした）。")

        for item in metadata:
            parts = [item["token"]]
            if item.get("description"):
                parts.append(f"説明: {item['description']}")
            elif item.get("aliases"):
                parts.append(f"参考別名: {', '.join(item['aliases'][:5])}")
            lines.append("- " + " / ".join(parts))

        return "\n".join(lines)
