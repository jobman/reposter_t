import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from reposter_bot.config import Settings
from reposter_bot.database import Database
from reposter_bot.workers import scheduler_worker


async def test_each_channel_has_independent_slot_and_correct_publisher(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST_TOKEN")
    monkeypatch.setenv("TARGET_CHAT_ID", "-1001888226710")
    monkeypatch.setenv("MO_CHAT_ID", "-1003461265776")
    monkeypatch.setenv("POSTING_ENABLED", "true")
    settings = Settings.from_env()
    database = Database(tmp_path / "queue.sqlite3")
    await database.open()
    try:
        await database.set_setting("paused", "false")
        await database.add_single(1, 10, "photo", "existing")
        for index in range(2):
            suggestion_id = await database.create_suggestion(
                submitter_user_id=42,
                submitter_chat_id=42,
                submitter_username=None,
                submitter_name="Author",
                source_message_id=100 + index,
                source_text="MO",
                media=None,
            )
            await database.begin_suggestion_approval(suggestion_id)
            await database.enqueue_approved_suggestion(suggestion_id, (), "mo")
        now = datetime(2026, 10, 11, 19, 5, tzinfo=settings.timezone)
        toy_publisher, mo_publisher = AsyncMock(), AsyncMock()
        toy_publisher.publish.return_value = mo_publisher.publish.return_value = []
        # Stop each infinite worker after one iteration; no sleeps and no Telegram requests.
        with patch("reposter_bot.workers.asyncio.sleep", side_effect=asyncio.CancelledError):
            for destination, publisher in [("toy", toy_publisher), ("mo", mo_publisher)]:
                with pytest.raises(asyncio.CancelledError):
                    await scheduler_worker(
                        database,
                        settings,
                        publisher,
                        destination=destination,
                        now_factory=lambda: now,
                    )
            with pytest.raises(asyncio.CancelledError):
                await scheduler_worker(
                    database, settings, mo_publisher, destination="mo", now_factory=lambda: now
                )
        assert toy_publisher.publish.await_args.args[0] == settings.target_chat_id
        assert toy_publisher.publish.await_args.args[1].destination == "toy"
        assert mo_publisher.publish.await_args.args[0] == settings.mo_chat_id
        assert mo_publisher.publish.await_args.args[1].destination == "mo"
        assert mo_publisher.publish.await_count == 1
        assert await database.queue_count("toy") == 0
        assert await database.queue_count("mo") == 1
        rows = await (
            await database._connection().execute(
                "SELECT slot_key, status FROM schedule_runs ORDER BY slot_key"
            )
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["slot_key"] == "2026-10-11T19:00:00+03:00"
        assert rows[1]["slot_key"] == "mo:2026-10-11T19:00:00+03:00"
        assert all(row["status"] == "published" for row in rows)
    finally:
        await database.close()
