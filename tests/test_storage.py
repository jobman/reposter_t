from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetFile
from aiogram.types import FSInputFile

from reposter_bot.database import Database, MediaRecord
from reposter_bot.publisher import Publisher
from reposter_bot.storage import cache_media, cleanup_published, download_media
from reposter_bot.suggestions import download_suggestion_media
from reposter_bot.workers import cleanup_local_media


async def test_cached_media_survives_retry_and_is_deleted_after_success(tmp_path):
    db = Database(tmp_path / "queue.db")
    await db.open()
    try:
        item_id, _ = await db.add_single(1, 1, "photo", "original")
        bot = AsyncMock()
        bot.get_file.return_value = SimpleNamespace(file_path="photos/file_0", file_size=4)
        bot.download_file.side_effect = lambda *args, destination, **kw: destination.write_bytes(
            b"data"
        )
        connection = db._connection()
        await cache_media(connection, bot, tmp_path, 1, "original", "photo")
        await connection.commit()
        assert await db.media_counts() == (1, 1)
        item = await db.claim_next_item()
        upload = Publisher._media_value(item.media[0])
        assert isinstance(upload, FSInputFile)
        await db.mark_publish_failed(item_id, "Temporary failure")
        await cleanup_published(connection)
        assert upload.path.read_bytes() == b"data"
        item = await db.claim_next_item()
        await db.mark_published(item.id)
        cleanup_local_media(item)
        assert not upload.path.exists()
        await cleanup_published(connection)
        assert Publisher._media_value(item.media[0]) == "original"
    finally:
        await db.close()


async def test_incomplete_download_is_never_published(tmp_path):
    bot = AsyncMock()
    bot.get_file.return_value = SimpleNamespace(file_path="video/file_1", file_size=100)
    bot.download_file.side_effect = lambda *args, destination, **kw: destination.write_bytes(
        b"partial"
    )
    with pytest.raises(ValueError, match="Incomplete"):
        await download_media(bot, "id", tmp_path, "1", "video")
    assert not list(tmp_path.iterdir())


async def test_large_video_keeps_telegram_id_in_mixed_album(tmp_path):
    bot = AsyncMock()
    bot.get_file.side_effect = [
        TelegramBadRequest(method=GetFile(file_id="large"), message="file is too big"),
        SimpleNamespace(file_path="photos/file_0", file_size=4),
    ]
    bot.download_file.side_effect = lambda *args, destination, **kw: destination.write_bytes(
        b"data"
    )
    suggestion = SimpleNamespace(
        id=1, media=(MediaRecord("video", "large"), MediaRecord("photo", "small"))
    )
    media = await download_suggestion_media(bot, suggestion, tmp_path)
    assert Publisher._media_value(media[0]) == "large"
    assert isinstance(Publisher._media_value(media[1]), FSInputFile)
    bot.download_file.assert_awaited_once()
