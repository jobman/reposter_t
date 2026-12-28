from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramServerError,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from reposter_bot.config import Settings
from reposter_bot.database import Database, MediaRecord, Suggestion
from reposter_bot.filters import BotIdFilter
from reposter_bot.storage import FileTooLarge, download_media
from reposter_bot.workers import resolve_target_chat_id

logger = logging.getLogger(__name__)


def source_from_start(args: str | None) -> str:
    return "mo" if args == "mo" else "toy"


def channel_name(destination: str) -> str:
    return "Таверна МО" if destination == "mo" else "Его Игрушка"


def channel_link(settings: Settings, destination: str) -> str:
    url = settings.mo_channel_url if destination == "mo" else settings.join_url
    return f'<a href="{escape(url, quote=True)}">{channel_name(destination)}</a>'


def approval_text(settings: Settings, suggestion_id: int, destination: str) -> str:
    return (
        f"✅ Ваше предложение #{suggestion_id} одобрено и добавлено в очередь.\n"
        f"Пост будет размещён в канале «{channel_link(settings, destination)}»."
    )


def destination_keyboard(suggestion_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Его Игрушка", callback_data=f"suggest:publish:toy:{suggestion_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="✅ Таверна МО", callback_data=f"suggest:publish:mo:{suggestion_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Decline", callback_data=f"suggest:decline:{suggestion_id}"
                )
            ],
            [reply_button(suggestion_id)],
        ]
    )


def reply_button(suggestion_id: int) -> InlineKeyboardButton:
    return InlineKeyboardButton(text="💬 Ответить", callback_data=f"suggest:reply:{suggestion_id}")


def reply_keyboard(suggestion_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[reply_button(suggestion_id)]])


def cleanup_downloads(downloaded: list[MediaRecord], target_dir: Path) -> None:
    for media in downloaded:
        if media.local_path:
            Path(media.local_path).unlink(missing_ok=True)
    try:
        target_dir.rmdir()
    except OSError:
        pass


def review_keyboard(suggestion_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Approve", callback_data=f"suggest:approve:{suggestion_id}"
                ),
                InlineKeyboardButton(
                    text="❌ Decline", callback_data=f"suggest:decline:{suggestion_id}"
                ),
            ],
            [reply_button(suggestion_id)],
        ]
    )


def extract_media(message: Message) -> MediaRecord | None:
    if message.photo:
        return MediaRecord(kind="photo", file_id=message.photo[-1].file_id)
    if message.video:
        return MediaRecord(kind="video", file_id=message.video.file_id)
    if message.animation:
        return MediaRecord(kind="animation", file_id=message.animation.file_id)
    if message.document:
        return MediaRecord(kind="document", file_id=message.document.file_id)
    if message.audio:
        return MediaRecord(kind="audio", file_id=message.audio.file_id)
    return None


def review_text(suggestion: Suggestion) -> str:
    author = escape(suggestion.submitter_name)
    username = (
        f" (@{escape(suggestion.submitter_username)})" if suggestion.submitter_username else ""
    )
    return (
        f"Предложение #{suggestion.id}\n"
        f'<a href="tg://user?id={suggestion.submitter_user_id}">{author}</a>{username}\n'
        f"User ID: <code>{suggestion.submitter_user_id}</code>\n"
        f"Источник обращения: {channel_name(suggestion.source_channel)}"
    )


async def send_suggestion_for_review(
    database: Database, settings: Settings, bot: Bot, suggestion_id: int
) -> None:
    suggestion = await database.get_suggestion(suggestion_id)
    if suggestion is None or suggestion.status != "pending":
        return
    await bot.copy_messages(
        chat_id=settings.suggestion_admin_id,
        from_chat_id=suggestion.submitter_chat_id,
        message_ids=list(suggestion.source_message_ids),
    )
    control = await bot.send_message(
        chat_id=settings.suggestion_admin_id,
        text=review_text(suggestion),
        reply_markup=review_keyboard(suggestion.id),
    )
    await database.set_suggestion_review_message(suggestion.id, control.message_id)


async def suggestion_review_worker(database: Database, settings: Settings, bot: Bot) -> None:
    while True:
        try:
            cutoff = datetime.now(UTC) - timedelta(seconds=2)
            await database.finalize_suggestion_albums(cutoff)
            for suggestion_id in await database.pending_unreviewed_suggestions():
                try:
                    await send_suggestion_for_review(database, settings, bot, suggestion_id)
                except Exception:
                    logger.exception("Failed to send suggestion %s for review", suggestion_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Suggestion review worker failed")
        await asyncio.sleep(1)


async def download_suggestion_media(
    bot: Bot, suggestion: Suggestion, media_root: Path
) -> tuple[MediaRecord, ...]:
    if not suggestion.media:
        return ()
    target_dir = media_root / str(suggestion.id)
    target_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[MediaRecord] = []
    try:
        for position, media in enumerate(suggestion.media):
            try:
                destination = await download_media(
                    bot, media.file_id, target_dir, f"{position:02d}", media.kind
                )
            except FileTooLarge:
                downloaded.append(media)
                continue
            downloaded.append(
                MediaRecord(
                    kind=media.kind,
                    file_id="",
                    local_path=str(destination.resolve()),
                )
            )
    except Exception:
        await asyncio.to_thread(cleanup_downloads, downloaded, target_dir)
        raise
    if not any(media.local_path for media in downloaded):
        await asyncio.to_thread(cleanup_downloads, [], target_dir)
    return tuple(downloaded)


def build_suggestion_router(database: Database, settings: Settings, bot_id: int) -> Router:
    router = Router(name="suggestions")
    router.message.filter(BotIdFilter(bot_id))
    router.callback_query.filter(BotIdFilter(bot_id))

    @router.channel_post(BotIdFilter(bot_id), F.chat.id == settings.mo_chat_id)
    @router.edited_channel_post(BotIdFilter(bot_id), F.chat.id == settings.mo_chat_id)
    async def archive_mo_post(message: Message) -> None:
        await database.save_channel_message(
            message.chat.id, message.message_id, message.model_dump_json(exclude_none=True)
        )

    @router.message(Command("start"), F.chat.type == "private")
    async def start(message: Message, command: CommandObject) -> None:
        if message.from_user:
            # Every /start resets attribution, including a plain start after /start mo.
            await database.set_setting(
                f"suggestion_source:{message.from_user.id}", source_from_start(command.args)
            )
        if message.from_user and message.from_user.id == settings.suggestion_admin_id:
            await message.answer(
                "Вы администратор предложки. Новые материалы появятся здесь с кнопками "
                "✅ Approve (с выбором канала), ❌ Decline и 💬 Ответить. "
                "Для старых предложений: /reply ID."
            )
            return
        await message.answer(
            "Отправьте сюда текст, фото, видео, GIF или альбом. "
            "После проверки администратором материал может попасть в канал."
        )

    async def prompt_for_reply(bot: Bot, suggestion: Suggestion) -> None:
        prompt = await bot.send_message(
            settings.suggestion_admin_id,
            f"💬 Ответ автору предложения #{suggestion.id}: "
            f"{escape(suggestion.submitter_name)}.\n"
            "Ответьте на это сообщение текстом — бот отправит его пользователю. "
            "Статус предложения не изменится. Для отмены ответьте /cancel.",
            reply_markup=ForceReply(selective=True, input_field_placeholder="Ответ пользователю"),
        )
        await database.create_reply_prompt(suggestion.id, prompt.message_id)

    @router.callback_query(
        F.from_user.id == settings.suggestion_admin_id,
        F.message.chat.id == settings.suggestion_admin_id,
        F.data.startswith("suggest:reply:"),
    )
    async def reply_to_author(callback: CallbackQuery, bot: Bot) -> None:
        raw_id = (callback.data or "").rsplit(":", maxsplit=1)[-1]
        suggestion = await database.get_suggestion(int(raw_id)) if raw_id.isdigit() else None
        if suggestion is None:
            await callback.answer("Предложение не найдено.", show_alert=True)
            return
        await callback.answer()
        await prompt_for_reply(bot, suggestion)

    @router.message(
        Command("reply"),
        F.from_user.id == settings.suggestion_admin_id,
        F.chat.id == settings.suggestion_admin_id,
    )
    async def reply_command(message: Message, command: CommandObject, bot: Bot) -> None:
        raw_id = (command.args or "").strip()
        if not raw_id.isdigit():
            await message.answer("Формат: /reply ID предложения")
            return
        suggestion = await database.get_suggestion(int(raw_id))
        if suggestion is None:
            await message.answer("Предложение не найдено.")
            return
        await prompt_for_reply(bot, suggestion)

    async def deliver_admin_reply(message: Message, bot: Bot, prompt_id: int) -> bool:
        prompt = await database.get_reply_prompt(prompt_id)
        if prompt is None:
            return False
        if prompt.status != "pending":
            await message.answer(
                "Этот запрос ответа уже использован или отправка ещё не подтверждена. "
                "Повторно сообщение не отправляю. Для нового ответа нажмите 💬 Ответить."
            )
            return True
        suggestion = await database.get_suggestion(prompt.suggestion_id)
        if suggestion is None:
            await message.answer("Предложение не найдено.")
            return True
        text = (message.text or "").strip()
        if not text:
            await message.answer("Ответ не может быть пустым.")
            return True
        outgoing = f"💬 Ответ администратора по предложению #{suggestion.id}:\n\n{text}"
        if len(outgoing.encode("utf-16-le")) // 2 > 4096:
            await message.answer(
                "Ответ слишком длинный. Сократите текст и ответьте на тот же запрос."
            )
            return True
        if not await database.claim_reply_prompt(prompt_id, message.message_id):
            await message.answer("Этот ответ уже обрабатывается; повторно не отправляю.")
            return True
        if text == "/cancel":
            await database.finish_reply_prompt(prompt_id, "cancelled")
            await message.answer("Отправка ответа отменена. Статус предложения не изменён.")
            return True
        try:
            delivered = await bot.send_message(
                suggestion.submitter_chat_id,
                outgoing,
                parse_mode=None,
                disable_web_page_preview=True,
            )
        except (TelegramNetworkError, TelegramServerError, TimeoutError):
            await database.finish_reply_prompt(prompt_id, "unknown")
            logger.warning("Unconfirmed reply delivery for suggestion %s", suggestion.id)
            await message.answer(
                "Telegram не подтвердил доставку ответа. Он мог быть отправлен, "
                "поэтому автоматически не повторяю. Статус предложения не изменён."
            )
            return True
        except TelegramAPIError:
            await database.finish_reply_prompt(prompt_id, "pending")
            await message.answer(
                "Telegram отклонил отправку ответа (возможно, пользователь заблокировал бота). "
                "Статус предложения не изменён. Можно повторить ответ на тот же запрос."
            )
            return True
        await database.finish_reply_prompt(prompt_id, "sent", delivered.message_id)
        await message.answer(f"✅ Ответ автору предложения #{suggestion.id} отправлен.")
        return True

    @router.callback_query(
        F.from_user.id == settings.suggestion_admin_id,
        F.data.startswith("suggest:approve:"),
    )
    async def choose_destination(callback: CallbackQuery, bot: Bot) -> None:
        suggestion_id = int((callback.data or "").rsplit(":", maxsplit=1)[-1])
        suggestion = await database.get_suggestion(suggestion_id)
        if suggestion is None or suggestion.status != "pending":
            await callback.answer("Это предложение уже обработано.", show_alert=True)
            return
        await callback.answer("Выберите канал публикации")
        if suggestion.review_message_id:
            await bot.edit_message_text(
                chat_id=settings.suggestion_admin_id,
                message_id=suggestion.review_message_id,
                text=f"{review_text(suggestion)}\n\nКуда опубликовать?",
                reply_markup=destination_keyboard(suggestion.id),
            )

    @router.callback_query(
        F.from_user.id == settings.suggestion_admin_id,
        F.data.startswith("suggest:publish:"),
    )
    async def approve(callback: CallbackQuery, bot: Bot) -> None:
        parts = (callback.data or "").split(":")
        if len(parts) != 4 or parts[2] not in {"toy", "mo"} or not parts[3].isdigit():
            await callback.answer("Неизвестный канал.", show_alert=True)
            return
        destination, suggestion_id = parts[2], int(parts[3])
        if destination == "mo" and settings.mo_chat_id is None:
            await callback.answer("Канал Таверна МО пока не настроен.", show_alert=True)
            return
        if not await database.begin_suggestion_approval(suggestion_id):
            await callback.answer("Это предложение уже обработано.", show_alert=True)
            return
        await callback.answer("Добавляю в очередь…")
        suggestion = await database.get_suggestion(suggestion_id)
        if suggestion is None:
            return
        local_media: tuple[MediaRecord, ...] = ()
        try:
            if suggestion.review_message_id:
                await bot.edit_message_reply_markup(
                    chat_id=settings.suggestion_admin_id,
                    message_id=suggestion.review_message_id,
                    reply_markup=None,
                )
            local_media = await download_suggestion_media(
                bot, suggestion, settings.suggestion_media_path
            )
            if destination == "toy" and any(media.file_id for media in local_media):
                target = await resolve_target_chat_id(database, settings)
                try:
                    member = await bot.get_chat_member(target, bot.id) if target else None
                except (TelegramBadRequest, TelegramForbiddenError):
                    member = None
                if not getattr(member, "can_post_messages", False):
                    raise ValueError(
                        "Файл больше 20 МБ. Для прямого репоста в «Его Игрушка» "
                        "добавьте бота предложки администратором с правом публикации "
                        "и повторите одобрение."
                    )
            queue_item_id = await database.enqueue_approved_suggestion(
                suggestion.id, local_media, destination
            )
        except Exception as exc:
            logger.warning(
                "Approval failed for suggestion %s: %s", suggestion.id, type(exc).__name__
            )
            if local_media:
                await asyncio.to_thread(
                    cleanup_downloads,
                    list(local_media),
                    settings.suggestion_media_path / str(suggestion.id),
                )
            await database.reset_suggestion_pending(suggestion.id)
            if suggestion.review_message_id:
                await bot.edit_message_reply_markup(
                    chat_id=settings.suggestion_admin_id,
                    message_id=suggestion.review_message_id,
                    reply_markup=destination_keyboard(suggestion.id),
                )
            error = (
                str(exc) if isinstance(exc, ValueError) else "Ошибка скачивания. Повторите попытку."
            )
            await bot.send_message(
                settings.suggestion_admin_id,
                f"Не удалось добавить предложение #{suggestion.id}: {escape(error)}",
            )
            return

        if suggestion.review_message_id:
            await bot.edit_message_text(
                chat_id=settings.suggestion_admin_id,
                message_id=suggestion.review_message_id,
                text=(
                    f"✅ Approved #{suggestion.id}\n"
                    f"Канал: {channel_link(settings, destination)}\n"
                    f"Источник обращения: {channel_name(suggestion.source_channel)}\n"
                    f"Добавлено в очередь: #{queue_item_id}"
                ),
                reply_markup=reply_keyboard(suggestion.id),
            )
        try:
            await bot.send_message(
                suggestion.submitter_chat_id,
                approval_text(settings, suggestion.id, destination),
                disable_web_page_preview=True,
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            logger.info("Submitter blocked the bot for suggestion %s", suggestion.id)

    @router.callback_query(
        F.from_user.id == settings.suggestion_admin_id,
        F.data.startswith("suggest:decline:"),
    )
    async def decline(callback: CallbackQuery, bot: Bot) -> None:
        suggestion_id = int((callback.data or "").rsplit(":", maxsplit=1)[-1])
        if not await database.begin_suggestion_decline(suggestion_id):
            await callback.answer("Это предложение уже обработано.", show_alert=True)
            return
        suggestion = await database.get_suggestion(suggestion_id)
        if suggestion is None:
            return
        await callback.answer("Укажите причину отказа")
        if suggestion.review_message_id:
            await bot.edit_message_reply_markup(
                chat_id=settings.suggestion_admin_id,
                message_id=suggestion.review_message_id,
                reply_markup=None,
            )
        prompt = await bot.send_message(
            settings.suggestion_admin_id,
            f"Почему отклонено предложение #{suggestion.id}? Ответьте на это сообщение.",
            reply_markup=ForceReply(selective=True, input_field_placeholder="Причина отказа"),
        )
        await database.set_suggestion_reason_prompt(suggestion.id, prompt.message_id)

    @router.message(
        F.from_user.id == settings.suggestion_admin_id,
        F.chat.id == settings.suggestion_admin_id,
        F.reply_to_message,
        F.text,
    )
    async def admin_reply(message: Message, bot: Bot) -> None:
        if message.reply_to_message is None or message.text is None:
            return
        if await deliver_admin_reply(message, bot, message.reply_to_message.message_id):
            return
        suggestion = await database.suggestion_awaiting_prompt(message.reply_to_message.message_id)
        if suggestion is None:
            await message.answer("Запрос не найден. Используйте 💬 Ответить или ❌ Decline.")
            return
        reason = message.text.strip()
        if not reason:
            await message.answer("Причина не может быть пустой.")
            return
        if not await database.mark_suggestion_declined(suggestion.id, reason):
            await message.answer("Предложение уже обработано.")
            return
        if suggestion.review_message_id:
            await bot.edit_message_text(
                chat_id=settings.suggestion_admin_id,
                message_id=suggestion.review_message_id,
                text=f"❌ Declined #{suggestion.id}\nПричина: {escape(reason)}",
                reply_markup=reply_keyboard(suggestion.id),
            )
        await message.answer(f"Причина для #{suggestion.id} сохранена.")
        try:
            await bot.send_message(
                suggestion.submitter_chat_id,
                f"❌ Ваше предложение #{suggestion.id} отклонено.\nПричина: {escape(reason)}",
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            logger.info("Submitter blocked the bot for suggestion %s", suggestion.id)

    @router.message(F.from_user.id == settings.suggestion_admin_id)
    async def admin_message(message: Message) -> None:
        await message.answer(
            "Используйте кнопки под предложениями. Для ответа пользователю — 💬 Ответить "
            "или /reply ID, затем ответьте текстом на запрос бота."
        )

    @router.message(F.chat.type == "private")
    async def submit(message: Message) -> None:
        if message.from_user is None or message.from_user.is_bot:
            return
        media = extract_media(message)
        source_text = message.caption or message.text
        if media is None and not source_text:
            await message.answer(
                "Поддерживаются текст, фото, видео, GIF, документы, аудио и альбомы."
            )
            return
        user = message.from_user
        if message.media_group_id and media is not None:
            suggestion_id, created = await database.add_suggestion_album_part(
                submitter_user_id=user.id,
                submitter_chat_id=message.chat.id,
                submitter_username=user.username,
                submitter_name=user.full_name,
                source_message_id=message.message_id,
                source_text=source_text,
                media_group_id=message.media_group_id,
                media=media,
            )
            if created:
                await message.answer(
                    f"Альбом принят как предложение #{suggestion_id} и отправляется на проверку."
                )
            return
        suggestion_id = await database.create_suggestion(
            submitter_user_id=user.id,
            submitter_chat_id=message.chat.id,
            submitter_username=user.username,
            submitter_name=user.full_name,
            source_message_id=message.message_id,
            source_text=source_text,
            media=media,
        )
        await message.answer(f"Предложение #{suggestion_id} принято и отправлено администратору.")

    return router
