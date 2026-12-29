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
import random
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
    is_sensitive: bool = False


@dataclass(frozen=True)
class EmojiDescription:
    description: str
    tags: tuple[str, ...] = ()
    reaction_ready: bool = True


_CONTEXT_KEYWORD_TO_TAGS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("ありがとう", "感謝", "助か", "ありがと"), ("感謝", "ありがとう", "嬉しい", "お礼")),
    (("おやすみ", "眠い", "ねむい", "寝る", "ねる", "うとうと"), ("眠い", "おやすみ", "寝る", "睡眠")),
    (("おはよう", "おはよ", "朝"), ("おはよう", "挨拶", "朝")),
    (("おめでとう", "祝", "すごい", "えらい", "やった", "成功", "最高"), ("お祝い", "すごい", "嬉しい", "拍手", "褒める")),
    (("草", "笑", "わろ", "面白", "おもしろ", "うける"), ("草", "笑い", "面白い", "ネタ")),
    (("つらい", "疲れ", "しんど", "大変", "悲しい", "泣"), ("つらい", "疲れ", "悲しい", "慰め", "応援", "癒し")),
    (("ご飯", "ごはん", "食べ", "おいし", "美味", "お腹", "腹減", "ラーメン", "カレー", "コーヒー", "お茶"), ("食べ物", "おいしい", "飲み物", "ごはん")),
    (("了解", "わかった", "ok", "オッケー", "おけ", "承知"), ("了解", "OK", "サムズアップ", "承認")),
    (("えっ", "まじ", "マジ", "驚", "びっくり", "うそ", "嘘"), ("驚き", "びっくり", "衝撃")),
    (("がんば", "頑張", "応援", "ファイト"), ("応援", "頑張る", "ファイト")),
    (("ねこ", "猫", "にゃ", "かわい", "可愛"), ("ねこ", "猫", "かわいい", "癒し")),
    (("寒い", "さむい", "暑い", "あつい", "天気", "雨", "雪", "晴れ"), ("寒い", "暑い", "天気")),
)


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
        self._descriptions: dict[str, EmojiDescription] = {}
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

    def get_all_emojis(self, *, include_sensitive: bool = False) -> list[CustomEmoji]:
        if include_sensitive:
            return list(self._emojis.values())
        return [emoji for emoji in self._emojis.values() if not emoji.is_sensitive]

    def get_description_entry(self, name: str) -> EmojiDescription | None:
        if not self._descriptions_loaded:
            self.load_descriptions()
        return self._descriptions.get(name)

    def get_description(self, name: str) -> str:
        entry = self.get_description_entry(name)
        return entry.description if entry is not None else ""

    def set_description(
        self,
        name: str,
        description: str,
        *,
        tags: tuple[str, ...] | list[str] = (),
        reaction_ready: bool = True,
    ) -> None:
        if not self._descriptions_loaded:
            self.load_descriptions()
        cleaned = description.strip()
        if not cleaned:
            return
        cleaned_tags = tuple(
            str(t).strip() for t in tags if isinstance(t, str) and str(t).strip()
        )[:5]
        self._descriptions[name] = EmojiDescription(
            description=cleaned,
            tags=cleaned_tags,
            reaction_ready=bool(reaction_ready),
        )

    def load_descriptions(self) -> dict[str, EmojiDescription]:
        """説明辞書 JSON を読み込む（V1 文字列形式と V2 構造化形式の両方に対応）。"""
        path = self._get_descriptions_file()
        loaded: dict[str, EmojiDescription] = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for key, value in data.items():
                    if not isinstance(key, str):
                        continue
                    k = key.strip().strip(":")
                    if not k:
                        continue
                    if isinstance(value, str):
                        v = value.strip()
                        if v:
                            loaded[k] = EmojiDescription(
                                description=v,
                                tags=(),
                                reaction_ready=True,
                            )
                    elif isinstance(value, dict):
                        desc = str(value.get("description") or "").strip()
                        if not desc:
                            continue
                        raw_tags = value.get("tags") or []
                        tags = (
                            tuple(
                                str(t).strip()
                                for t in raw_tags
                                if isinstance(t, str) and str(t).strip()
                            )[:5]
                            if isinstance(raw_tags, list)
                            else ()
                        )
                        reaction_ready = value.get("reaction_ready", True) is not False
                        loaded[k] = EmojiDescription(
                            description=desc,
                            tags=tags,
                            reaction_ready=reaction_ready,
                        )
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
        """説明辞書 JSON を V2 構造化形式で原子的に保存する。"""
        path = self._get_descriptions_file()
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        serialized = {
            name: {
                "description": entry.description,
                "tags": list(entry.tags),
                "reaction_ready": entry.reaction_ready,
            }
            for name, entry in self._descriptions.items()
        }
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(serialized, f, ensure_ascii=False, indent=2, sort_keys=True)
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
            is_sensitive = bool(item.get("isSensitive", False))
            parsed[name] = CustomEmoji(
                name=name,
                category=category,
                aliases=aliases,
                url=emoji_url,
                is_sensitive=is_sensitive,
            )

        self._emojis = parsed
        self._loaded_at = monotonic()
        if not self._descriptions_loaded:
            self.load_descriptions()
        sensitive_count = sum(1 for e in parsed.values() if e.is_sensitive)
        logger.info(
            "カスタム絵文字カタログを更新しました: %d件（センシティブ除外対象: %d件）",
            len(parsed),
            sensitive_count,
        )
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

    def _collect_candidate_pool(
        self,
    ) -> tuple[list[CustomEmoji], list[CustomEmoji], list[CustomEmoji]]:
        """(allowlist 優先枠, カテゴリ指定枠, 辞書のみ枠) を重複排除して返す。"""
        allowlist_items: list[CustomEmoji] = []
        category_items: list[CustomEmoji] = []
        dict_only_items: list[CustomEmoji] = []
        seen: set[str] = set()

        for raw_name in config.CUSTOM_EMOJI_ALLOWLIST:
            name = raw_name.strip().strip(":")
            emoji = self._emojis.get(name)
            if emoji is not None and not emoji.is_sensitive and emoji.name not in seen:
                seen.add(emoji.name)
                allowlist_items.append(emoji)

        allowed_categories = set(config.CUSTOM_EMOJI_CATEGORIES)
        if allowed_categories:
            for emoji in self._emojis.values():
                if emoji.is_sensitive or emoji.name in seen:
                    continue
                cat_label = emoji.category if emoji.category else "未分類"
                if emoji.category in allowed_categories or cat_label in allowed_categories:
                    seen.add(emoji.name)
                    category_items.append(emoji)

        for name in self._descriptions:
            emoji = self._emojis.get(name)
            if emoji is not None and not emoji.is_sensitive and emoji.name not in seen:
                seen.add(emoji.name)
                dict_only_items.append(emoji)

        return allowlist_items, category_items, dict_only_items

    def _score_emoji_for_query(self, emoji: CustomEmoji, query_text: str) -> tuple[int, int]:
        """文脈テキストとの一致スコアと reaction_ready 優先度（1/0）を返す。"""
        entry = self._descriptions.get(emoji.name)
        is_ready = 1 if (entry is None or entry.reaction_ready) else 0
        if not query_text:
            return 0, is_ready

        query_lower = query_text.lower()
        score = 0

        inferred_tags: set[str] = set()
        for keywords, mapped_tags in _CONTEXT_KEYWORD_TO_TAGS:
            if any(kw in query_text or kw in query_lower for kw in keywords):
                inferred_tags.update(mapped_tags)

        if entry is not None:
            desc_lower = entry.description.lower()
            for tag in entry.tags:
                tag_lower = tag.lower()
                if tag in query_text or tag_lower in query_lower:
                    score += 5
                elif tag in inferred_tags:
                    score += 3
            if inferred_tags and any(t in entry.description for t in inferred_tags):
                score += 3
            if len(query_text) >= 2 and query_lower in desc_lower:
                score += 2

        if emoji.name.lower() in query_lower:
            score += 2
        for alias in emoji.aliases:
            if len(alias) >= 2 and alias.lower() in query_lower:
                score += 2
                break

        return score, is_ready

    def get_palette_emojis(self, query_text: str = "") -> list[CustomEmoji]:
        """許可リスト・文脈マッチ枠・カテゴリ/定番枠に基づき、上限件数内のパレット絵文字一覧を返す。"""
        if not self._descriptions_loaded:
            self.load_descriptions()
        if not self._emojis:
            return []

        max_count = config.CUSTOM_EMOJI_PALETTE_MAX
        context_max = min(config.CUSTOM_EMOJI_PALETTE_CONTEXT_MAX, max_count)
        allowlist_items, category_items, dict_only_items = self._collect_candidate_pool()
        pool_items = category_items + dict_only_items

        if not allowlist_items and not pool_items:
            return []

        selected: list[CustomEmoji] = list(allowlist_items[:max_count])
        selected_names = {e.name for e in selected}

        if len(selected) >= max_count:
            return selected

        # 文脈マッチ枠（query_text がある場合、スコア > 0 の上位を最大 context_max 件採用）
        cleaned_query = (query_text or "").strip()
        if cleaned_query and pool_items:
            scored: list[tuple[int, int, int, CustomEmoji]] = []
            for idx, emoji in enumerate(pool_items):
                score, is_ready = self._score_emoji_for_query(emoji, cleaned_query)
                if score > 0:
                    scored.append((score, is_ready, -idx, emoji))
            scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
            context_room = min(context_max, max_count - len(selected))
            for _, _, _, emoji in scored[:context_room]:
                if emoji.name not in selected_names:
                    selected.append(emoji)
                    selected_names.add(emoji.name)

        def _fill_from(candidates: list[CustomEmoji], *, sample_when_over: bool) -> None:
            remaining_slots = max_count - len(selected)
            if remaining_slots <= 0:
                return
            unselected = [e for e in candidates if e.name not in selected_names]
            if not unselected:
                return
            ready = [
                e for e in unselected
                if (self._descriptions.get(e.name) is None or self._descriptions[e.name].reaction_ready)
            ]
            other = [
                e for e in unselected
                if (self._descriptions.get(e.name) is not None and not self._descriptions[e.name].reaction_ready)
            ]
            for group in (ready, other):
                remaining_slots = max_count - len(selected)
                if remaining_slots <= 0 or not group:
                    continue
                chosen = (
                    random.sample(group, remaining_slots)
                    if (sample_when_over and len(group) > remaining_slots)
                    else group[:remaining_slots]
                )
                for emoji in chosen:
                    selected.append(emoji)
                    selected_names.add(emoji.name)

        # カテゴリ明示指定分を優先しつつ、大規模な辞書のみ枠はサンプリングでバランスよく補完
        _fill_from(category_items, sample_when_over=bool(cleaned_query))
        _fill_from(dict_only_items, sample_when_over=True)

        return selected

    def build_reaction_palette_text(self, query_text: str = "") -> str:
        """LLM システムプロンプトへ渡すリアクション用絵文字パレットテキストを組み立てる。"""
        palette = self.get_palette_emojis(query_text=query_text)
        if not palette:
            return ""

        lines: list[str] = []
        for emoji in palette:
            entry = self._descriptions.get(emoji.name)
            if entry is not None:
                tag_suffix = f" [{', '.join(entry.tags)}]" if entry.tags else ""
                lines.append(f"- :{emoji.name}: — {entry.description}{tag_suffix}")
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
            emoji = self._emojis.get(name)
            if emoji is not None:
                if emoji.is_sensitive:
                    logger.info(
                        "センシティブ指定のカスタム絵文字リアクションをフォールバックします: %s",
                        cleaned,
                    )
                    return fallback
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
            catalog_entry = None if host else self._emojis.get(name)
            if catalog_entry is not None and catalog_entry.is_sensitive:
                metadata.append(
                    {
                        "token": token_str,
                        "name": name,
                        "description": "",
                        "aliases": (),
                        "has_image": False,
                        "is_sensitive": True,
                    }
                )
                continue

            url = ""
            if isinstance(note_emojis.get(lookup_key), str):
                url = note_emojis[lookup_key].strip()
            elif not host and isinstance(note_emojis.get(name), str):
                url = note_emojis[name].strip()

            if not url and catalog_entry is not None:
                url = catalog_entry.url

            has_image = False
            if url and is_supported_emoji_image_url(url):
                image_urls.append(url)
                has_image = True

            entry = None if host else self._descriptions.get(name)
            desc = entry.description if entry is not None else ""
            aliases = catalog_entry.aliases if catalog_entry is not None else ()
            metadata.append(
                {
                    "token": token_str,
                    "name": name,
                    "description": desc,
                    "aliases": aliases,
                    "has_image": has_image,
                    "is_sensitive": False,
                }
            )

        return image_urls, metadata

    def prune_sensitive_descriptions(self) -> int:
        """カタログ上で isSensitive になった絵文字の説明を辞書から削除し、削除件数を返す。"""
        sensitive_pruned, _ = self.prune_stale_descriptions(remove_missing=False)
        return sensitive_pruned

    def prune_stale_descriptions(self, *, remove_missing: bool = True) -> tuple[int, int]:
        """センシティブ指定およびサーバーから削除済みの絵文字を辞書から整理する。

        ``remove_missing=True`` でもカタログが空のときは誤消去防止のため未存在削除を行わない。
        戻り値は ``(センシティブ削除件数, 削除済み絵文字整理件数)``。
        """
        if not self._descriptions_loaded:
            self.load_descriptions()
        sensitive_remove: list[str] = []
        missing_remove: list[str] = []
        can_remove_missing = remove_missing and bool(self._emojis)

        for name in list(self._descriptions):
            emoji = self._emojis.get(name)
            if emoji is None:
                if can_remove_missing:
                    missing_remove.append(name)
            elif emoji.is_sensitive:
                sensitive_remove.append(name)

        for name in sensitive_remove:
            del self._descriptions[name]
        for name in missing_remove:
            del self._descriptions[name]
        return len(sensitive_remove), len(missing_remove)

    def format_reaction_for_context(self, reaction: str) -> str:
        """リアクション文字列に自鯖カスタム絵文字の説明（非センシティブ）があれば添えて返す。"""
        cleaned = (reaction or "").strip()
        if not cleaned:
            return ""
        local_match = _LOCAL_REACTION_RE.match(cleaned)
        if not local_match:
            return cleaned
        name = local_match.group(1)
        emoji = self._emojis.get(name)
        if emoji is not None and emoji.is_sensitive:
            return f"{cleaned}（センシティブ指定絵文字）"
        entry = self.get_description_entry(name)
        if entry is not None and entry.description:
            return f"{cleaned}（{entry.description}）"
        return cleaned

    @staticmethod
    def build_emoji_history_note(metadata: list[dict]) -> str:
        """会話履歴テキストへ残すカスタム絵文字の簡潔な1行メモを組み立てる。"""
        parts: list[str] = []
        for item in metadata:
            if item.get("is_sensitive"):
                continue
            desc = (item.get("description") or "").strip()
            if desc:
                parts.append(f"{item['token']}={desc}")
        if not parts:
            return ""
        return f"[カスタム絵文字の参考説明: {' / '.join(parts)}]"

    @staticmethod
    def build_emoji_context(
        metadata: list[dict],
        *,
        has_attached_images: bool,
        images_requested: bool = True,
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
        elif not images_requested:
            lines.append("相手のメッセージに含まれるカスタム絵文字の参考情報です（画像は添付されていません）。")
        else:
            lines.append("相手のメッセージにカスタム絵文字が含まれています（画像は取得できませんでした）。")

        for item in metadata:
            parts = [item["token"]]
            if item.get("is_sensitive"):
                parts.append("センシティブ指定のため画像は読み込んでいません")
            else:
                if item.get("animation_note"):
                    parts.append(item["animation_note"])
                if item.get("description"):
                    parts.append(f"説明: {item['description']}")
                elif item.get("aliases"):
                    parts.append(f"参考別名: {', '.join(item['aliases'][:5])}")
            lines.append("- " + " / ".join(parts))

        return "\n".join(lines)
