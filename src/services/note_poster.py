import asyncio
import logging

from misskey import Misskey

from .. import utils

logger = logging.getLogger(__name__)

MAX_NOTE_TEXT_CHARS = 3000
TRUNCATION_NOTICE = "\n\n（※文字数制限のため途中までを表示しています）"


class NotePoster:
    """notes_create の引数組み立て・送信を 1 箇所に集約する。"""

    def __init__(self, msk: Misskey, my_id: str | None = None):
        self._msk = msk
        self._my_id = my_id if my_id is not None else getattr(msk, "my_id", None)

    @staticmethod
    def _prepare_text(
        text: str,
        *,
        blank_fallback: bool,
        truncate: bool,
    ) -> str:
        clean_text = text if (text and str(text).strip()) else "……？" if blank_fallback else text
        if truncate and len(clean_text) > MAX_NOTE_TEXT_CHARS:
            allowed_len = MAX_NOTE_TEXT_CHARS - len(TRUNCATION_NOTICE)
            clean_text = clean_text[:allowed_len] + TRUNCATION_NOTICE
            logger.warning(
                "ノートテキストが文字数上限(%d)を超えたため切り詰めました (元: %d文字)",
                MAX_NOTE_TEXT_CHARS,
                len(text),
            )
        return clean_text

    def _audience_params(self, note: dict) -> dict:
        visibility, forced = utils.reply_audience(note)
        params: dict = {"visibility": visibility}
        if visibility == "specified":
            audience = utils.Audience.from_note(note, self._my_id)
            recipients = set(audience.recipients)
            if forced:
                recipients.update(forced)
            params["visible_user_ids"] = sorted(recipients)
        elif forced is not None:
            params["visible_user_ids"] = forced
        return params

    @staticmethod
    def _apply_overrides(
        params: dict,
        overrides: dict,
        *,
        inherit_cw: object = None,
    ) -> dict:
        overrides = dict(overrides)
        visible_overridden = "visible_user_ids" in overrides

        if "cw" in overrides:
            cw = overrides.pop("cw")
            if cw is not None:
                params["cw"] = cw
        elif inherit_cw:
            params["cw"] = inherit_cw

        if visible_overridden:
            visible_user_ids = overrides.pop("visible_user_ids")
            if visible_user_ids is None:
                params.pop("visible_user_ids", None)
            else:
                params["visible_user_ids"] = visible_user_ids

        params.update(overrides)

        if overrides.get("visibility", params.get("visibility")) != "specified":
            if not visible_overridden:
                params.pop("visible_user_ids", None)
        return params

    def build_reply_params(
        self,
        note: dict,
        text: str,
        *,
        truncate: bool = True,
        **overrides,
    ) -> dict:
        params: dict = {
            "text": self._prepare_text(text, blank_fallback=True, truncate=truncate),
            "reply_id": note["id"],
            **self._audience_params(note),
        }
        return self._apply_overrides(params, overrides, inherit_cw=note.get("cw"))

    def build_standalone_params(
        self,
        text: str,
        *,
        truncate: bool = True,
        **overrides,
    ) -> dict:
        params: dict = {
            "text": self._prepare_text(text, blank_fallback=False, truncate=truncate),
            "visibility": "public",
        }
        return self._apply_overrides(params, overrides)

    def build_renote_params(
        self,
        note: dict,
        text: str,
        *,
        truncate: bool = True,
        **overrides,
    ) -> dict:
        params: dict = {
            "text": self._prepare_text(text, blank_fallback=False, truncate=truncate),
            "renote_id": note["id"],
            **self._audience_params(note),
        }
        return self._apply_overrides(params, overrides)

    async def reply(self, note: dict, text: str, **overrides) -> dict:
        params = self.build_reply_params(note, text, **overrides)
        return await self._create(params)

    async def standalone(self, text: str, **overrides) -> dict:
        params = self.build_standalone_params(text, **overrides)
        return await self._create(params)

    async def renote(self, note: dict, text: str, **overrides) -> dict:
        params = self.build_renote_params(note, text, **overrides)
        return await self._create(params)

    async def _create(self, params: dict) -> dict:
        text = params.get("text", "")
        logger.info(
            "ノート送信: text=%r (長さ: %d), reply_id=%s, renote_id=%s, visibility=%s, visible_user_ids=%s",
            text[:30] + "..." if len(text) > 30 else text,
            len(text),
            params.get("reply_id"),
            params.get("renote_id"),
            params.get("visibility"),
            params.get("visible_user_ids"),
        )
        try:
            return await asyncio.to_thread(self._msk.notes_create, **params)
        except Exception as e:
            logger.error("notes_create 失敗: params=%s, error=%s", params, e, exc_info=True)
            raise
