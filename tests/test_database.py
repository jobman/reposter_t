import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from reposter_bot.database import Database, MediaRecord


@pytest.mark.asyncio
async def test_open_migrates_legacy_queue_schema(tmp_path) -> None:
    path = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE queue_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_chat_id INTEGER NOT NULL,
            source_message_id INTEGER,
            media_group_id TEXT,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            published_at TEXT
        );
        CREATE TABLE queue_media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL REFERENCES queue_items(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            kind TEXT NOT NULL,
            file_id TEXT NOT NULL,
            UNIQUE(item_id, position)
        );
        """
    )
    connection.close()

    database = Database(path)
    await database.open()
    try:
        db = database._connection()
        queue_item_columns = {
            row["name"]
            for row in await (await db.execute("PRAGMA table_info(queue_items)")).fetchall()
        }
        queue_media_columns = {
            row["name"]
            for row in await (await db.execute("PRAGMA table_info(queue_media)")).fetchall()
        }
        assert {"is_suggestion", "text_content", "destination"} <= queue_item_columns
        assert "local_path" in queue_media_columns
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_single_media_queue_and_deduplication(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        item_id, created = await database.add_single(1, 10, "photo", "file-a")
        duplicate_id, duplicate_created = await database.add_single(1, 10, "photo", "file-a")
        assert created is True
        assert duplicate_created is False
        assert duplicate_id == item_id
        assert await database.queue_count() == 1

        item = await database.claim_next_item()
        assert item is not None
        assert item.id == item_id
        assert item.media[0].file_id == "file-a"
        await database.mark_published(item.id)
        assert await database.queue_count() == 0
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_album_is_finalized_as_one_queue_item(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        await database.add_album_part(1, 20, "group", 7, "photo", "one")
        await database.add_album_part(1, 21, "group", 7, "video", "two")
        finalized = await database.finalize_pending_albums(datetime.now(UTC) + timedelta(seconds=1))
        assert len(finalized) == 1
        assert finalized[0][2] == 2
        item = await database.claim_next_item()
        assert item is not None
        assert [media.file_id for media in item.media] == ["one", "two"]
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_approved_text_suggestion_enters_shared_queue(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        suggestion_id = await database.create_suggestion(
            submitter_user_id=42,
            submitter_chat_id=42,
            submitter_username="author",
            submitter_name="Author",
            source_message_id=100,
            source_text="Предложенный текст",
            media=None,
        )
        assert await database.begin_suggestion_approval(suggestion_id) is True
        queue_item_id = await database.enqueue_approved_suggestion(suggestion_id, ())

        item = await database.claim_next_item()
        assert item is not None
        assert item.id == queue_item_id
        assert item.is_suggestion is True
        assert item.text_content == "Предложенный текст"
        assert item.media == ()
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_approved_suggestion_has_priority_over_existing_regular_item(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        regular_item_id, _ = await database.add_single(1, 10, "photo", "regular")
        suggestion_id = await database.create_suggestion(
            submitter_user_id=42,
            submitter_chat_id=42,
            submitter_username=None,
            submitter_name="Author",
            source_message_id=100,
            source_text="Приоритетное предложение",
            media=None,
        )
        await database.begin_suggestion_approval(suggestion_id)
        suggestion_item_id = await database.enqueue_approved_suggestion(suggestion_id, ())

        first = await database.claim_next_item()
        assert first is not None
        assert first.id == suggestion_item_id
        assert first.is_suggestion is True
        await database.mark_published(first.id)

        second = await database.claim_next_item()
        assert second is not None
        assert second.id == regular_item_id
        assert second.is_suggestion is False
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_decline_reason_is_bound_to_force_reply_prompt(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        suggestion_id = await database.create_suggestion(
            submitter_user_id=42,
            submitter_chat_id=42,
            submitter_username=None,
            submitter_name="Author",
            source_message_id=101,
            source_text=None,
            media=MediaRecord(kind="photo", file_id="photo-id"),
        )
        assert await database.begin_suggestion_decline(suggestion_id) is True
        await database.set_suggestion_reason_prompt(suggestion_id, 555)
        suggestion = await database.suggestion_awaiting_prompt(555)
        assert suggestion is not None
        assert suggestion.id == suggestion_id
        assert await database.mark_suggestion_declined(suggestion_id, "Не подходит") is True
        assert await database.suggestion_awaiting_prompt(555) is None
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_channel_queues_are_isolated_and_legacy_items_remain_toy(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        regular_id, _ = await database.add_single(1, 10, "photo", "regular")
        suggestion_id = await database.create_suggestion(
            submitter_user_id=42,
            submitter_chat_id=42,
            submitter_username=None,
            submitter_name="Author",
            source_message_id=100,
            source_text="MO",
            media=None,
        )
        await database.begin_suggestion_approval(suggestion_id)
        mo_id = await database.enqueue_approved_suggestion(suggestion_id, (), "mo")
        assert await database.queue_count() == 2
        assert await database.queue_count("toy") == 1
        assert await database.queue_count("mo") == 1
        toy = await database.claim_next_item()
        mo = await database.claim_next_item("mo")
        assert toy.id == regular_id and toy.destination == "toy"
        assert mo.id == mo_id and mo.destination == "mo"
        assert await database.claim_next_item("mo") is None
        row = await (
            await database._connection().execute(
                "SELECT destination FROM suggestions WHERE id = ?", (suggestion_id,)
            )
        ).fetchone()
        assert row["destination"] == "mo"
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_source_is_snapshot_and_plain_start_resets_it(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        kwargs = dict(
            submitter_user_id=42,
            submitter_chat_id=42,
            submitter_username=None,
            submitter_name="Author",
            source_message_id=100,
            source_text="Text",
            media=None,
        )
        first = await database.create_suggestion(**kwargs)
        await database.set_setting("suggestion_source:42", "mo")
        second = await database.create_suggestion(**kwargs)
        await database.set_setting("suggestion_source:42", "toy")
        third = await database.create_suggestion(**kwargs)
        assert (await database.get_suggestion(first)).source_channel == "toy"
        assert (await database.get_suggestion(second)).source_channel == "mo"
        assert (await database.get_suggestion(third)).source_channel == "toy"
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_album_preserves_source_from_first_part(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        kwargs = dict(
            submitter_user_id=42,
            submitter_chat_id=42,
            submitter_username=None,
            submitter_name="Author",
            source_text=None,
            media_group_id="album",
            media=MediaRecord(kind="photo", file_id="photo"),
        )
        await database.set_setting("suggestion_source:42", "mo")
        suggestion_id, created = await database.add_suggestion_album_part(
            source_message_id=100, **kwargs
        )
        await database.set_setting("suggestion_source:42", "toy")
        same_id, duplicate = await database.add_suggestion_album_part(
            source_message_id=101, **kwargs
        )
        assert created and not duplicate and same_id == suggestion_id
        suggestion = await database.get_suggestion(suggestion_id)
        assert suggestion.source_channel == "mo"
        assert len(suggestion.media) == 2
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_reopen_migrates_old_suggestions_without_changing_queue(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    item_id, _ = await database.add_single(1, 10, "photo", "existing")
    suggestion_id = await database.create_suggestion(
        submitter_user_id=42,
        submitter_chat_id=42,
        submitter_username=None,
        submitter_name="Author",
        source_message_id=100,
        source_text="Text",
        media=None,
    )
    await database.close()
    with sqlite3.connect(database.path) as connection:
        connection.execute("ALTER TABLE queue_items DROP COLUMN destination")
        connection.execute("ALTER TABLE suggestions DROP COLUMN destination")
        connection.execute("ALTER TABLE suggestions DROP COLUMN source_channel")
    await database.open()
    try:
        assert (await database.get_suggestion(suggestion_id)).source_channel == "toy"
        item = await database.claim_next_item("toy")
        assert item.id == item_id and item.destination == "toy"
        assert await database.claim_next_item("mo") is None
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_regular_queue_is_random_not_fifo_and_does_not_repeat(tmp_path) -> None:
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        ids = [(await database.add_single(1, i, "photo", str(i)))[0] for i in range(3)]
        # Controlled SQLite random() makes this test deterministic, never probabilistic.
        values = iter([30, 20, 10])
        await database._connection().create_function("random", 0, lambda: next(values))
        last = await database.claim_next_item()
        assert last.id == ids[2]
        await database.mark_published(last.id)
        values = iter([20, 10])
        middle = await database.claim_next_item()
        assert middle.id == ids[1]
        values = iter([1])
        first = await database.claim_next_item()
        assert first.id == ids[0]
        assert await database.claim_next_item() is None
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["toy", "mo"])
async def test_suggestions_remain_fifo_with_five_regular_posts_between(tmp_path, destination):
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        for i in range(6):
            await database.add_single(1, i, "photo", str(i))
        queued = []
        for i in range(2):
            suggestion_id = await database.create_suggestion(
                submitter_user_id=42,
                submitter_chat_id=42,
                submitter_username=None,
                submitter_name="Author",
                source_message_id=100 + i,
                source_text="Text",
                media=None,
            )
            await database.begin_suggestion_approval(suggestion_id)
            queued.append(
                await database.enqueue_approved_suggestion(suggestion_id, (), destination)
            )
        # Extreme random values cannot override the preferred post type.
        await database._connection().create_function("random", 0, lambda: -(2**63))
        first = await database.claim_next_item(destination)
        assert first.id == queued[0] and first.is_suggestion
        await database.mark_published(first.id)
        if destination == "toy":
            failed = await database.claim_next_item(destination)
            assert not failed.is_suggestion
            await database.mark_publish_failed(failed.id, "Temporary error")
            for index in range(5):
                item = await database.claim_next_item(destination)
                assert not item.is_suggestion
                await database.mark_published(item.id)
                if index == 1:
                    # The interval survives a service restart.
                    await database.close()
                    await database.open()
        second = await database.claim_next_item(destination)
        assert second.id == queued[1] and second.is_suggestion
        await database.mark_published(second.id)
        if destination == "mo":
            assert await database.claim_next_item("mo") is None
            assert await database.queue_count("toy") == 6
        else:
            assert not (await database.claim_next_item()).is_suggestion
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_reply_claim_is_atomic_and_survives_restart(tmp_path):
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        suggestion_id = await database.create_suggestion(
            submitter_user_id=42,
            submitter_chat_id=42,
            submitter_username=None,
            submitter_name="Author",
            source_message_id=100,
            source_text="Text",
            media=None,
        )
        await database.create_reply_prompt(suggestion_id, 555)
        await database.close()
        await database.open()
        assert (await database.get_reply_prompt(555)).suggestion_id == suggestion_id
        claims = await asyncio.gather(
            database.claim_reply_prompt(555, 1001), database.claim_reply_prompt(555, 1002)
        )
        assert sum(claims) == 1
        await database.finish_reply_prompt(555, "sent", 777)
        await database.close()
        await database.open()
        assert (await database.get_reply_prompt(555)).status == "sent"
        assert not await database.claim_reply_prompt(555, 1003)
        assert (await database.get_suggestion(suggestion_id)).status == "pending"
        assert await database.queue_count() == 0
    finally:
        await database.close()
