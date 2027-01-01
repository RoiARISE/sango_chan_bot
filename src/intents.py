"""メンション本文から読み取れる意図と、その扱いの対応表。

コマンドごとに定型文を返すのをやめ、キーワードを LLM への「意図のヒント」として
渡す。LLM が無効なときや返信を選ばなかったときは、同じ表の定型文にフォールバックする。
``fixed`` の意図（ping など）は LLM を使わず、常に定型文で即答する。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from . import config, responses, utils


@dataclass(frozen=True)
class Intent:
    keywords: tuple[str, ...]
    hint: str | Callable[[], str]
    fallback: str | Callable[[str], str]
    fixed: bool = False
    reply_only: bool = False
    word_boundary: bool = False
    command_only: bool = False

    def build_hint(self) -> str:
        """LLM に渡す意図の説明を組み立てる"""
        if callable(self.hint):
            return self.hint()
        return self.hint

    def render_fallback(self, display_name: str) -> str:
        """LLM を使えないときの定型文を組み立てる"""
        if callable(self.fallback):
            return self.fallback(display_name)
        return self.fallback


def _build_capabilities_hint() -> str:
    items = [
        "おしゃべりや雑談（画像やリプライ元の会話も読める）",
        "ダイスロール",
        "あだ名の記憶",
        "Todoリマインダー",
        "現在時刻の案内",
    ]
    if config.WEB_SEARCH_ENABLE and config.TAVILY_API_KEY:
        items.append("Web検索（最新情報や天気などの調べもの）")
    if config.FF_USER_INTRO_ENABLE:
        items.append("FF内の仲間の紹介")
    if config.CUSTOM_EMOJI_ENABLE:
        items.append("カスタム絵文字の理解とリアクション")
    return (
        f"さんごができる機能（{'、'.join(items)}）を聞かれている。"
        "キャラクター設定に沿って、できることを親切かつ可愛らしく紹介する"
        "（管理者専用コマンドは一般向けには案内しない）"
    )


def _build_capabilities_fallback(_name: str) -> str:
    lines = [
        "わたしができること、紹介するね",
        "",
        "・おしゃべりや雑談（画像やリプライ元の会話も見れるよ）",
        "・ダイスロール（「1d100」や「2d6」って言ってね）",
        "・あだ名の登録（「〇〇って呼んで」って言ってね）",
        "・Todoリマインダー（「todo: 〇〇」って言ってね）",
        "・今の時間（「今何時？」って聞いてね）",
    ]
    if config.WEB_SEARCH_ENABLE and config.TAVILY_API_KEY:
        lines.append("・Web検索（気になる最新情報や天気を調べられるよ）")
    if config.FF_USER_INTRO_ENABLE:
        lines.append("・お友達の紹介（FFの人の「〇〇ってどんな人？」に答えられるよ）")
    if config.CUSTOM_EMOJI_ENABLE:
        lines.append("・カスタム絵文字の理解とリアクション")
    lines.extend(["", "……こんな感じかな。気軽に話しかけてね"])
    return "\n".join(lines)


INTENTS: tuple[Intent, ...] = (
    Intent(
        ("はじめまして",),
        "初対面の挨拶をされた。親しみを込めて挨拶を返す",
        "はじめまして、わたしを見つけてくれてありがとう。これからよろしくね",
        command_only=True,
    ),
    Intent(
        ("こんにちは",),
        "挨拶をされた。自然に挨拶を返す",
        "こんにちは、どうしたの？",
        command_only=True,
    ),
    Intent(
        ("自己紹介", "あなたは？"),
        "さんご自身の自己紹介を求められている。キャラクター設定に沿って答え、相手のことも聞く",
        "わたしはここ「3.5Mbps.net」の看板娘、さんごです。……看板娘は自称だけどね\n"
        "あなたのことも、さんごに教えて欲しいな",
    ),
    Intent(
        (
            "何ができる",
            "なにができる",
            "できること",
            "機能教えて",
            "機能一覧",
            "ヘルプ",
        ),
        _build_capabilities_hint,
        _build_capabilities_fallback,
    ),
    Intent(
        ("よしよし", "なでなで"),
        "さんごが頭を撫でられている。照れながら応じる",
        "わたしの頭なんか撫でて、楽しい？ えっと、あなたが喜んでくれるなら、いいんだけど……",
    ),
    Intent(
        ("にゃーん",),
        "猫の鳴き声で話しかけられた。猫らしく返す",
        "にゃ〜ん",
        fixed=True,
        command_only=True,
    ),
    Intent(
        ("罵って",),
        "罵倒してほしいと頼まれている。キャラクターとして軽く罵倒して返す",
        lambda _name: responses.get_random_response("to_you_abuse"),
    ),
    Intent(
        ("さんごちゃん？",),
        "さんごを呼びかけられている。どうしたのか聞く",
        lambda name: f"どうしたの？ {name}さん",
        command_only=True,
    ),
    Intent(
        ("さんごちゃーん", "さんごちゃ〜ん"),
        "さんごを甘えた調子で呼ばれている。気の抜けた返事をする",
        "は〜い",
        fixed=True,
        command_only=True,
    ),
    Intent(
        ("今何時", "いまなんじ"),
        lambda: (
            "現在時刻を聞かれている。"
            f"いまは {responses.get_current_time_text()} です。"
            "この時刻をそのまま使って答えてください"
        ),
        lambda _name: responses.get_current_time_response(),
    ),
    Intent(
        ("ping",),
        "疎通確認をされている。短く返す",
        "pong？",
        fixed=True,
        word_boundary=True,
    ),
    Intent(
        ("ちくわ大明神",),
        "「ちくわ大明神」と言われた。意味がわからないので聞き返す",
        "…なに？",
        fixed=True,
        reply_only=True,
        command_only=True,
    ),
)


def find_intent(text: str) -> Intent | None:
    """本文に含まれる最初の意図を返す。該当がなければ None"""
    cleaned = utils.strip_mentions_and_llm_tag(text)
    for intent in INTENTS:
        for keyword in intent.keywords:
            if intent.command_only:
                if re.fullmatch(
                    rf"{re.escape(keyword)}[\s？?！!。、…~〜ー]*", cleaned, re.IGNORECASE
                ):
                    return intent
            elif intent.word_boundary:
                if re.search(rf"\b{re.escape(keyword)}\b", text, re.IGNORECASE):
                    return intent
            elif keyword in text:
                return intent
    return None
