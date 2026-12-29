"""Unit tests for ``src.stores.user_store.UserStore``.

The store owns a SQLite database: persistence, nickname sanitizing and the
one-increase-per-day intimacy rule. Each test uses a temporary database so
nothing touches the real data directory.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from src import clock
from src.stores.user_store import UserStore


def set_last_increment_date(store: UserStore, user_id: str, value: str) -> None:
    with store._lock:
        conn = store._require_conn()
        with conn:
            conn.execute(
                "UPDATE users SET last_intimacy_increment_date = ? WHERE id = ?",
                (value, user_id),
            )


class FakeMsk:
    """Minimal following API double for ``sync_followings``."""

    def __init__(self, pages=None):
        self.pages = pages if pages is not None else []
        self.calls = []

    def users_following(self, **kwargs):
        self.calls.append(dict(kwargs))
        if not self.pages:
            return []
        return self.pages.pop(0)


@pytest.fixture
def make_store(tmp_path):
    def factory(msk=None, filename="user_data.sqlite3", json_path=None):
        store = UserStore(
            str(tmp_path / filename),
            msk or FakeMsk(),
            "bot-id",
            json_path=str(tmp_path / json_path) if json_path else None,
        )
        store.load()
        return store

    return factory


def test_load_missing_file_starts_empty(make_store):
    store = make_store()
    assert store.get("user-1") is None
    assert store.user_ids() == []


def test_load_invalid_legacy_json_starts_empty(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    store = UserStore(str(path), FakeMsk(), "bot-id")
    store.load()
    assert store.user_ids() == []


def test_save_and_load_roundtrip(make_store, tmp_path):
    store = make_store()
    store.set_nickname("user-1", "みー", "user_1")
    store.close()

    reloaded = UserStore(str(tmp_path / "user_data.sqlite3"), FakeMsk(), "bot-id")
    reloaded.load()
    assert reloaded.get("user-1")["nickname"] == "みー"
    assert reloaded.get("user-1")["username"] == "user_1"


def test_ensure_user_is_idempotent(make_store):
    store = make_store()
    store.ensure_user("user-1", "user_1")
    store.set_nickname("user-1", "みー")
    store.ensure_user("user-1", "ignored")

    assert store.get("user-1")["nickname"] == "みー"
    assert store.get("user-1")["username"] == "user_1"


def test_set_and_clear_nickname(make_store):
    store = make_store()
    store.set_nickname("user-1", "みー", "user_1")
    assert store.get("user-1")["nickname"] == "みー"

    store.clear_nickname("user-1")
    assert store.get("user-1")["nickname"] == ""

    # Clearing an unknown user must not create a record.
    store.clear_nickname("missing")
    assert store.get("missing") is None


def test_remove_user(make_store):
    store = make_store()
    store.ensure_user("user-1", "user_1")
    store.remove_user("user-1")
    assert store.get("user-1") is None

    store.remove_user("missing")  # no-op


def test_display_name_prefers_nickname(make_store):
    store = make_store()
    store.set_nickname("user-1", "みー", "user_1")
    assert store.get_display_name("user-1", {"name": "表示名", "username": "user_1"}) == "みー"


def test_display_name_sanitizes_account_name(make_store):
    store = make_store()
    name = "@victim $[x2 あ] https://evil.example #tag"
    sanitized = store.get_display_name("user-1", {"name": name, "username": "user_1"})

    for marker in ("@victim", "$[", "://", "#tag"):
        assert marker not in sanitized


def test_display_name_falls_back_to_username(make_store):
    store = make_store()
    assert store.get_display_name("user-1", {"username": "user_1"}) == "user_1"
    assert store.get_display_name("user-1", {"name": "", "username": "user_1"}) == "user_1"


def test_display_name_falls_back_to_stored_username(make_store):
    store = make_store()
    store.ensure_user("user-1", "user_1")
    assert store.get_display_name("user-1") == "user_1"


def test_display_name_falls_back_to_user_id(make_store):
    store = make_store()
    assert store.get_display_name("user-1") == "user-1"


def test_profile_get_and_set(make_store):
    store = make_store()
    assert store.get_profile("user-1") == ""

    store.set_profile("user-1", "チョココーヒーが好き", "user_1")
    assert store.get_profile("user-1") == "チョココーヒーが好き"
    assert store.get("user-1")["username"] == "user_1"


def test_change_intimacy_clamps_to_range(make_store):
    store = make_store()
    assert store.change_intimacy("user-1", 500) == (100, True)
    assert store.change_intimacy("user-1", -500) == (-100, True)


def test_change_intimacy_zero_is_noop(make_store):
    store = make_store()
    value, applied = store.change_intimacy("user-1", 0)
    assert (value, applied) == (0, False)


def test_change_intimacy_decrease_is_unlimited(make_store):
    store = make_store()
    assert store.change_intimacy("user-1", -5) == (-5, True)
    assert store.change_intimacy("user-1", -5) == (-10, True)


def test_change_intimacy_increase_once_per_day(make_store):
    store = make_store()
    value, applied = store.change_intimacy("user-1", 3)
    assert (value, applied) == (3, True)

    # A second increase on the same day is ignored.
    assert store.change_intimacy("user-1", 3) == (3, False)


def test_change_intimacy_increases_again_on_the_next_day(make_store):
    store = make_store()
    store.change_intimacy("user-1", 1)
    yesterday = (clock.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    set_last_increment_date(store, "user-1", yesterday)

    assert store.change_intimacy("user-1", 2) == (3, True)


def test_change_intimacy_is_clamped(make_store):
    store = make_store()
    store.change_intimacy("user-1", 100)
    yesterday = (clock.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    set_last_increment_date(store, "user-1", yesterday)
    assert store.change_intimacy("user-1", 50) == (100, True)


def test_sync_followings_adds_missing_users_and_paginates(make_store):
    first_page = [{"followee": {"id": f"u{i}", "username": f"user{i}"}} for i in range(100)]
    second_page = [{"followee": {"id": "last", "username": "last_user"}}]
    msk = FakeMsk(pages=[first_page, second_page])
    store = make_store(msk)

    store.sync_followings()

    assert store.get("u0")["username"] == "user0"
    assert store.get("u99")["username"] == "user99"
    assert store.get("last")["username"] == "last_user"
    assert len(msk.calls) == 2
    assert msk.calls[0] == {"user_id": "bot-id", "limit": 100}
    assert msk.calls[1]["untilId"] == "u99"


def test_sync_followings_does_not_overwrite_existing_records(make_store):
    msk = FakeMsk(pages=[[{"followee": {"id": "u0", "username": "new"}}]])
    store = make_store(msk)
    store.set_nickname("u0", "みー", "old")

    store.sync_followings()

    assert store.get("u0")["nickname"] == "みー"
    assert store.get("u0")["username"] == "old"


def test_sync_followings_swallows_errors(make_store):
    class BrokenMsk:
        def users_following(self, **kwargs):
            raise RuntimeError("API down")

    store = make_store(BrokenMsk())
    store.sync_followings()  # must not raise
    assert store.user_ids() == []


def test_database_persists_utf8_values(make_store, tmp_path):
    store = make_store()
    store.set_nickname("user-1", "さんご", "user_1")
    store.close()

    reloaded = UserStore(str(tmp_path / "user_data.sqlite3"), FakeMsk(), "bot-id")
    reloaded.load()
    assert reloaded.get("user-1")["nickname"] == "さんご"


def test_migration_4_adds_display_name_to_existing_v3_database(tmp_path):
    import sqlite3

    db_path = tmp_path / "legacy_v3.sqlite3"
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                nickname TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                intimacy INTEGER NOT NULL DEFAULT 0,
                last_intimacy_increment_date TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.executemany(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            [
                (1, "create_users_table", "2026-01-01T00:00:00Z"),
                (2, "import_legacy_json", "2026-01-01T00:00:00Z"),
                (3, "sanitize_nicknames", "2026-01-01T00:00:00Z"),
            ],
        )
        conn.execute(
            "INSERT INTO users (id, username, nickname, description) VALUES (?, ?, ?, ?)",
            ("u1", "alice", "ありす", "紅茶が好き"),
        )
    conn.close()

    store = UserStore(str(db_path), FakeMsk(), "bot-id")
    store.load()
    record = store.get("u1")
    assert record["username"] == "alice"
    assert record["nickname"] == "ありす"
    assert record["description"] == "紅茶が好き"
    assert record["display_name"] == ""
    store.close()


def test_sync_followings_updates_display_name_without_overwriting_username(make_store):
    msk = FakeMsk(
        pages=[
            [
                {"followee": {"id": "u0", "username": "new_name", "name": "アリス"}},
                {"followee": {"id": "u1", "username": "bob", "name": "ボブ"}},
            ]
        ]
    )
    store = make_store(msk)
    store.set_nickname("u0", "みー", "old_name")

    store.sync_followings()

    assert store.get("u0")["username"] == "old_name"
    assert store.get("u0")["nickname"] == "みー"
    assert store.get("u0")["display_name"] == "アリス"
    assert store.get("u1")["username"] == "bob"
    assert store.get("u1")["display_name"] == "ボブ"


def test_find_users_by_query_priority_honorifics_and_ambiguity(make_store):
    store = make_store()
    store.ensure_user("u1", "alice", "アリス")
    store.set_nickname("u1", "ありちゃん", "alice")
    store.change_intimacy("u1", 50, "alice")

    store.ensure_user("u2", "bob", "同じ名前")
    store.ensure_user("u3", "carol", "同じ名前")
    # display_name が u1 の username と同じでも username 優先で u1 が返る
    store.ensure_user("u4", "dave", "alice")

    # username 完全一致（大文字小文字無視・優先順位1）
    by_username = store.find_users_by_query("ALICE")
    assert [u["id"] for u in by_username] == ["u1"]
    assert "intimacy" not in by_username[0]

    # display_name + 敬称除去
    by_display = store.find_users_by_query("アリスさん")
    assert [u["id"] for u in by_display] == ["u1"]

    # nickname + 引用符除去
    by_nick = store.find_users_by_query("「ありちゃん」")
    assert [u["id"] for u in by_nick] == ["u1"]

    # 同一優先順位で複数人一致したら全件返す
    ambiguous = store.find_users_by_query("同じ名前さん")
    assert [u["id"] for u in ambiguous] == ["u2", "u3"]

    assert store.find_users_by_query("存在しない人") == []
