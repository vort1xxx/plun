"""Keep one menu per chat across built-in screens and module handlers."""
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import logging

from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import (
    DeleteMessage, EditMessageMedia, EditMessageReplyMarkup, EditMessageText,
    SendMessage, SendPhoto,
)
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

logger = logging.getLogger("universal.telegram.navigation")
_navigation = ContextVar("menu_navigation", default=None)
REMOVED_COMMANDS = frozenset({
    "modulesmenu", "bumpgroups", "reports", "profit", "profitreport", "deals",
    "deals_data", "deals_report", "boost", "holdboost_import",
})


@dataclass
class Navigation:
    key: tuple
    message_id: int | None
    message: object
    state: object
    task: object
    modules_back: bool = False
    owner: object = None


class MenuNavigation(BaseMiddleware, BaseRequestMiddleware):
    def __init__(self):
        self.menus = {}
        self.locks = {}

    async def __call__(self, handler, event, data):
        # Both dispatcher middleware and session middleware use this signature.
        if isinstance(data, dict):
            return await self.handle_update(handler, event, data)
        return await self.handle_request(handler, event, data)

    async def handle_update(self, handler, event, data):
        if isinstance(event, CallbackQuery) and (event.data or "").startswith(("reports:", "profitreport:", "dealsreport:")):
            await event.answer("Отчёты отключены. Откройте главное меню: /start.")
            return None
        message = event.message if isinstance(event, CallbackQuery) else event
        if not message or not getattr(message, "chat", None):
            return await handler(event, data)
        if not isinstance(event, CallbackQuery):
            command = (getattr(message, "text", None) or "").split(maxsplit=1)
            if command and command[0].startswith("/") and command[0][1:].split("@", 1)[0].lower() in REMOVED_COMMANDS:
                return None
        key = (message.chat.id, getattr(message, "message_thread_id", None))
        async with self.locks.setdefault(key, asyncio.Lock()):
            state = data.get("state")
            stored = await state.get_data() if state else {}
            previous = self.menus.get(key)
            message_id = previous.message_id if previous else stored.get("accent_message_id")
            if not message_id and isinstance(event, CallbackQuery) and getattr(message, "reply_markup", None):
                message_id = message.message_id
            current = Navigation(key, message_id, previous or message, state, asyncio.current_task(),
                                 isinstance(event, CallbackQuery) and (event.data or "").startswith("mm:open:"), self)
            token = _navigation.set(current)
            try:
                return await handler(event, data)
            finally:
                try:
                    if state and current.message_id:
                        await state.update_data(accent_message_id=current.message_id)
                finally:
                    _navigation.reset(token)

    async def discard(self, bot, chat_id, message_id):
        try:
            await bot(DeleteMessage(chat_id=chat_id, message_id=message_id))
        except TelegramAPIError:
            # Old messages can outlive Telegram's deletion window. Disable buttons.
            try:
                await bot(EditMessageReplyMarkup(chat_id=chat_id, message_id=message_id, reply_markup=None))
            except TelegramAPIError:
                logger.debug("Не удалось убрать старое меню %s в чате %s", message_id, chat_id)

    async def handle_request(self, make_request, bot, method):
        current = _navigation.get()
        if (current is None or current.task is not asyncio.current_task()
                or getattr(method, "chat_id", None) != current.key[0]):
            return await make_request(bot, method)

        if isinstance(method, DeleteMessage):
            result = await make_request(bot, method)
            if method.message_id == current.message_id:
                self.menus.pop(current.key, None)
                current.message_id = None
                if current.state:
                    await current.state.update_data(accent_message_id=None)
            return result

        sending = isinstance(method, (SendMessage, SendPhoto))
        editing = isinstance(method, (EditMessageText, EditMessageMedia))
        markup = getattr(method, "reply_markup", None)
        if not ((sending and isinstance(markup, InlineKeyboardMarkup)) or
                (editing and (markup or method.message_id == current.message_id))):
            return await make_request(bot, method)
        if sending and getattr(method, "message_thread_id", None) != current.key[1]:
            return await make_request(bot, method)

        if current.modules_back and markup:
            rows = markup.inline_keyboard
            if not any(button.callback_data == "mm:list:0" for row in rows for button in row):
                markup = InlineKeyboardMarkup(inline_keyboard=[*rows, [
                    InlineKeyboardButton(text="🧩 Все модули", callback_data="mm:list:0")]])
                method = method.model_copy(update={"reply_markup": markup})

        target = current.message_id
        request = method
        if target and sending:
            if isinstance(method, SendMessage):
                request = EditMessageText(
                    chat_id=method.chat_id, message_id=target, text=method.text,
                    parse_mode=method.parse_mode, entities=method.entities,
                    link_preview_options=method.link_preview_options, reply_markup=markup,
                )
            else:
                request = EditMessageMedia(
                    chat_id=method.chat_id, message_id=target,
                    media=InputMediaPhoto(media=method.photo, caption=method.caption,
                                          parse_mode=method.parse_mode, caption_entities=method.caption_entities),
                    reply_markup=markup,
                )
        elif target and editing:
            request = method.model_copy(update={"message_id": target})

        try:
            result = await make_request(bot, request)
        except TelegramBadRequest as exc:
            error = exc.message.lower()
            if "message is not modified" in error:
                result = self.menus.get(current.key) or current.message.model_copy(
                    update={"message_id": target or getattr(method, "message_id", None)})
            elif any(reason in error for reason in (
                "message to edit not found", "message can't be edited", "message cannot be edited",
                "there is no text in the message", "there is no media in the message",
                "message is not a media message", "can't edit message media",
            )):
                if target:
                    await self.discard(bot, method.chat_id, target)
                if sending and getattr(method, "reply_to_message_id", None) == target:
                    method = method.model_copy(update={"reply_to_message_id": None, "reply_parameters": None})
                if editing:
                    if isinstance(method, EditMessageText):
                        method = SendMessage(chat_id=method.chat_id, text=method.text,
                                             parse_mode=method.parse_mode, entities=method.entities,
                                             link_preview_options=method.link_preview_options, reply_markup=markup,
                                             message_thread_id=current.key[1])
                    else:
                        media = method.media
                        method = SendPhoto(chat_id=method.chat_id, photo=media.media, caption=media.caption,
                                           parse_mode=media.parse_mode, caption_entities=media.caption_entities,
                                           reply_markup=markup, message_thread_id=current.key[1])
                result = await make_request(bot, method)
            else:
                raise

        if getattr(result, "message_id", None):
            current.message_id = result.message_id
            current.message = result
            self.menus[current.key] = result
            if current.state:
                await current.state.update_data(accent_message_id=result.message_id)
        return result


async def new_main_menu(state, bot):
    current = _navigation.get()
    if current is None:
        await state.update_data(accent_message_id=None)
        return
    if current.message_id:
        await current.owner.discard(bot, current.key[0], current.message_id)
    current.owner.menus.pop(current.key, None)
    current.message_id = None
    await state.update_data(accent_message_id=None)


async def update_menu_after_work(message, text, reply_markup):
    """Publish a background result only while its progress screen is still open."""
    current = _navigation.get()
    if current is None:
        return await message.edit_text(text, reply_markup=reply_markup)
    owner = current.owner
    async with owner.locks[current.key]:
        if owner.menus.get(current.key) is not message:
            return None
        try:
            result = await message.edit_text(text, reply_markup=reply_markup)
        except TelegramBadRequest as exc:
            if "message is not modified" in exc.message.lower():
                return message
            if not any(reason in exc.message.lower() for reason in (
                "message to edit not found", "message can't be edited", "message cannot be edited",
            )):
                raise
            await owner.discard(message.bot, message.chat.id, message.message_id)
            result = await message.answer(text, reply_markup=reply_markup)
        owner.menus[current.key] = result
        if current.state:
            await current.state.update_data(accent_message_id=result.message_id)
        return result
