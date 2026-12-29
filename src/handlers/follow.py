import logging

from misskey import Misskey

from ..services.note_poster import NotePoster
from ..stores.user_store import UserStore
from ..utils import create_mention_string

logger = logging.getLogger(__name__)


class FollowHandler:
    def __init__(self, msk: Misskey, store: UserStore):
        self._msk = msk
        self._store = store
        self._note_poster = NotePoster(msk, my_id=getattr(store, "_my_id", None))

    async def handle(self, user: dict) -> None:
        """フォローされたときの処理"""
        mention = create_mention_string(user)
        await self._note_poster.standalone(
            f"フォローありがとうございます、{mention}さん\n「フォローして」とメンションしながら投稿すると、フォローバックするよ",
            truncate=False,
        )
        logger.info("フォローされました: %s", mention)
