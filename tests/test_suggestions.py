from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User

from reposter_bot.config import Settings
from reposter_bot.database import Database, MediaRecord
from reposter_bot.suggestions import (
    approval_text,
    build_suggestion_router,
    destination_keyboard,
    review_text,
    source_from_start,
)


@pytest.fixture
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST_TOKEN")
    monkeypatch.setenv("MO_CHAT_ID", "-1003461265776")
    monkeypatch.setenv("SUGGESTION_MEDIA_PATH", str(tmp_path / "media"))
    return Settings.from_env()


@pytest_asyncio.fixture
async def database(tmp_path):
    db = Database(tmp_path / "queue.sqlite3")
    await db.open()
    try:
        yield db
    finally:
        await db.close()


@pytest_asyncio.fixture
async def client(database, settings):
    bot = Bot("987654:TEST_TOKEN")

    async def respond(bot, method, **kwargs):
        if isinstance(method, AnswerCallbackQuery):
            return True
        return Message(
            message_id=999,
            date=datetime.now(UTC),
            chat=Chat(id=method.chat_id, type="private"),
            text=getattr(method, "text", None),
        )

    bot.session.make_request = AsyncMock(side_effect=respond)
    dp = Dispatcher()
    dp.include_router(build_suggestion_router(database, settings, bot.id))
    try:
        yield bot, dp
    finally:
        await bot.session.close()


def user_message(text: str, message_id: int = 10) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=Chat(id=42, type="private"),
        from_user=User(id=42, is_bot=False, first_name="Author"),
        text=text,
    )


def moderation_callback(data: str, admin_id: int) -> CallbackQuery:
    return CallbackQuery(
        id="callback",
        chat_instance="private",
        from_user=User(id=admin_id, is_bot=False, first_name="Admin"),
        data=data,
        message=Message(
            message_id=555,
            date=datetime.now(UTC),
            chat=Chat(id=admin_id, type="private"),
            text="Review",
        ),
    )


@pytest.mark.parametrize("args, expected", [(None, "toy"), ("mo", "mo"), ("other", "toy")])
def test_start_source(args, expected):
    assert source_from_start(args) == expected


@pytest.mark.parametrize("destination", ["toy", "mo"])
def test_approval_contains_clickable_selected_channel(settings, destination):
    text = approval_text(settings, 1, destination)
    expected_url = settings.mo_channel_url if destination == "mo" else settings.join_url
    expected_name = "Таверна МО" if destination == "mo" else "Его Игрушка"
    assert f'<a href="{expected_url}">{expected_name}</a>' in text
    other_name = "Его Игрушка" if destination == "mo" else "Таверна МО"
    assert other_name not in text


def test_destination_buttons_have_unambiguous_callbacks():
    keyboard = destination_keyboard(123)
    assert [row[0].callback_data for row in keyboard.inline_keyboard] == [
        "suggest:publish:toy:123",
        "suggest:publish:mo:123",
        "suggest:decline:123",
    ]


async def test_start_mo_then_plain_start_resets_source(client, database):
    bot, dp = client
    for index, text in enumerate(["/start mo", "First", "/start", "Second"]):
        await dp.feed_update(bot, Update(update_id=index, message=user_message(text, index + 10)))
    first = await database.get_suggestion(1)
    second = await database.get_suggestion(2)
    assert first.source_channel == "mo"
    assert second.source_channel == "toy"
    assert "Источник обращения: Таверна МО" in review_text(first)
    assert "Источник обращения: Его Игрушка" in review_text(second)


@pytest.mark.parametrize("destination", ["toy", "mo"])
async def test_old_approve_opens_choice_then_selected_channel_is_enqueued(
    client, database, settings, destination
):
    bot, dp = client
    await database.set_setting("suggestion_source:42", "mo")
    suggestion_id = await database.create_suggestion(
        submitter_user_id=42,
        submitter_chat_id=42,
        submitter_username=None,
        submitter_name="Author",
        source_message_id=100,
        source_text="Proposed",
        media=None,
    )
    await database.set_suggestion_review_message(suggestion_id, 555)
    await dp.feed_update(
        bot,
        Update(
            update_id=1,
            callback_query=moderation_callback(
                f"suggest:approve:{suggestion_id}", settings.suggestion_admin_id
            ),
        ),
    )
    assert await database.queue_count() == 0
    assert (await database.get_suggestion(suggestion_id)).status == "pending"
    choice = bot.session.make_request.await_args.args[1]
    assert choice.reply_markup == destination_keyboard(suggestion_id)
    assert "Источник обращения: Таверна МО" in choice.text

    update = Update(
        update_id=2,
        callback_query=moderation_callback(
            f"suggest:publish:{destination}:{suggestion_id}", settings.suggestion_admin_id
        ),
    )
    await dp.feed_update(bot, update)
    assert await database.queue_count(destination) == 1
    assert (await database.get_suggestion(suggestion_id)).status == "approved"
    notice = bot.session.make_request.await_args.args[1]
    assert notice.chat_id == 42
    assert notice.text == approval_text(settings, suggestion_id, destination)
    # Repeated clicks must not enqueue or notify twice.
    await dp.feed_update(bot, update)
    assert await database.queue_count() == 1
    assert isinstance(bot.session.make_request.await_args.args[1], AnswerCallbackQuery)


async def test_non_admin_cannot_approve(client, database):
    bot, dp = client
    await dp.feed_update(
        bot, Update(update_id=1, callback_query=moderation_callback("suggest:publish:mo:1", 42))
    )
    assert await database.queue_count() == 0
    bot.session.make_request.assert_not_awaited()


async def test_unknown_destination_does_not_change_pending_suggestion(client, database, settings):
    bot, dp = client
    suggestion_id = await database.create_suggestion(
        submitter_user_id=42,
        submitter_chat_id=42,
        submitter_username=None,
        submitter_name="Author",
        source_message_id=100,
        source_text="Text",
        media=None,
    )
    await dp.feed_update(
        bot,
        Update(
            update_id=1,
            callback_query=moderation_callback(
                f"suggest:publish:unknown:{suggestion_id}", settings.suggestion_admin_id
            ),
        ),
    )
    assert (await database.get_suggestion(suggestion_id)).status == "pending"
    assert await database.queue_count() == 0


async def test_approved_media_keeps_destination_but_discards_original_caption(
    client, database, settings, monkeypatch, tmp_path
):
    bot, dp = client
    message = user_message("", 100).model_copy(
        update={
            "text": None,
            "caption": "Original caption must not be published",
            "photo": [
                PhotoSize(file_id="photo-id", file_unique_id="unique", width=100, height=100)
            ],
        }
    )
    await dp.feed_update(bot, Update(update_id=1, message=message))
    local_media = (MediaRecord(kind="photo", file_id="", local_path=str(tmp_path / "photo.jpg")),)
    download = AsyncMock(return_value=local_media)
    monkeypatch.setattr("reposter_bot.suggestions.download_suggestion_media", download)
    await dp.feed_update(
        bot,
        Update(
            update_id=2,
            callback_query=moderation_callback(
                "suggest:publish:mo:1", settings.suggestion_admin_id
            ),
        ),
    )
    download.assert_awaited_once()
    item = await database.claim_next_item("mo")
    assert item.is_suggestion and item.destination == "mo"
    assert item.media == local_media
    assert item.text_content is None


async def test_failed_download_keeps_suggestion_available_for_retry(
    client, database, settings, monkeypatch
):
    bot, dp = client
    suggestion_id = await database.create_suggestion(
        submitter_user_id=42,
        submitter_chat_id=42,
        submitter_username=None,
        submitter_name="Author",
        source_message_id=100,
        source_text=None,
        media=MediaRecord(kind="video", file_id="video"),
    )
    await database.set_suggestion_review_message(suggestion_id, 555)
    monkeypatch.setattr(
        "reposter_bot.suggestions.download_suggestion_media",
        AsyncMock(side_effect=ValueError("Download failed")),
    )
    await dp.feed_update(
        bot,
        Update(
            update_id=1,
            callback_query=moderation_callback(
                f"suggest:publish:mo:{suggestion_id}", settings.suggestion_admin_id
            ),
        ),
    )
    assert (await database.get_suggestion(suggestion_id)).status == "pending"
    assert await database.queue_count() == 0
    admin_error = bot.session.make_request.await_args.args[1]
    assert admin_error.chat_id == settings.suggestion_admin_id
    assert "Download failed" in admin_error.text
