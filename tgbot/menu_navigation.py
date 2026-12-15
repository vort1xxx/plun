"""Keep one menu per chat across built-in screens and module handlers."""
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, replace
import logging
from time import monotonic

from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import (
    DeleteMessage, EditMessageMedia, EditMessageReplyMarkup, EditMessageText,
    SendMessage, SendPhoto,
)
from aiogram.types import (
    CallbackQuery, InaccessibleMessage, InlineKeyboardButton, InlineKeyboardMarkup,
    InputMediaPhoto, KeyboardButton, Message, ReplyKeyboardMarkup,
)

logger = logging.getLogger("universal.telegram.navigation")
_navigation = ContextVar("menu_navigation", default=None)
REMOVED_COMMANDS = frozenset({
    "modulesmenu", "bumpgroups", "reports", "profit", "profitreport", "deals",
    "deals_data", "deals_report", "boost", "holdboost_import",
})


SETTINGS_INPUT_GROUPS = frozenset({
    "SettingsStates", "MessagesStates", "RestoreItemsStates", "CompleteDealsStates",
    "BumpItemsStates", "CustomCommandsStates", "AutoDeliveriesStates",
    "DataReplacementStates", "SystemStates", "Setup", "HoldBoostSetup",
})
INPUT_MENU_COMMANDS = frozenset({"/start", "/restart", "/holdboost", "/twofa"})
HOLDBOOST_SHORTCUT = "🚀 HoldBoost"
BUMP_GROUPS_SHORTCUT = "⬆️ Группы поднятия"
MENU_SHORTCUTS = frozenset({HOLDBOOST_SHORTCUT, BUMP_GROUPS_SHORTCUT})


def is_settings_input(event, raw_state):
    if (not isinstance(event, Message) or not event.text or not event.from_user
            or event.from_user.is_bot or not raw_state or event.text in MENU_SHORTCUTS):
        return False
    group, separator, field = raw_state.rpartition(":")
    if not separator or group not in SETTINGS_INPUT_GROUPS:
        return False
    if group == "SystemStates" and field == "waiting_for_password":
        return False  # Login is not a settings edit.
    command = event.text.lstrip().split(maxsplit=1)
    return not command or command[0].split("@", 1)[0].lower() not in INPUT_MENU_COMMANDS


@dataclass
class Navigation:
    key: tuple
    message_id: int | None
    message: object
    state: object
    task: object
    modules_back: bool = False
    owner: object = None
    input_message_id: int | None = None
    input_deleted: bool = False


class MenuNavigation(BaseMiddleware, BaseRequestMiddleware):
    def __init__(self):
        self.menus = {}
        self.shortcut_messages = {}
        self.locks = {}

    async def __call__(self, handler, event, data):
        # Both dispatcher middleware and session middleware use this signature.
        if isinstance(data, dict):
            return await self.handle_update(handler, event, data)
        return await self.handle_request(handler, event, data)

    async def handle_update(self, handler, event, data):
        if isinstance(event, CallbackQuery) and (event.data or "").startswith(("reports:", "profitreport:", "dealsreport:")):
            await self.answer_safely(event, "Отчёты отключены. Откройте главное меню через /start.")
            return None
        message = event.message if isinstance(event, CallbackQuery) else event
        if isinstance(message, InaccessibleMessage):
            await self.answer_safely(event, "Сообщение недоступно. Откройте меню через /start.")
            return None
        if not message or not getattr(message, "chat", None):
            return await handler(event, data)
        if not isinstance(event, CallbackQuery):
            command = (getattr(message, "text", None) or "").split(maxsplit=1)
            if command and command[0].startswith("/") and command[0][1:].split("@", 1)[0].lower() in REMOVED_COMMANDS:
                return None
        key = (message.chat.id, getattr(message, "message_thread_id", None))
        started = monotonic()
        lock = self.locks.setdefault(key, asyncio.Lock())
        if isinstance(event, CallbackQuery) and lock.locked():
            await self.answer_safely(event, "Предыдущее действие ещё выполняется. Нажмите снова через несколько секунд.")
            return None
        async with lock:
            acquired = monotonic()
            state = data.get("state")
            stored = await state.get_data() if state else {}
            previous = self.menus.get(key)
            message_id = previous.message_id if previous else stored.get("accent_message_id")
            if not message_id and isinstance(event, CallbackQuery) and getattr(message, "reply_markup", None):
                message_id = message.message_id
            current = Navigation(key, message_id, previous or message, state, asyncio.current_task(),
                                 isinstance(event, CallbackQuery) and (event.data or "").startswith("mm:open:"), self)
            if is_settings_input(event, data.get("raw_state")):
                current.input_message_id = message.message_id
            token = _navigation.set(current)
            try:
                result = await handler(event, data)
                if isinstance(event, CallbackQuery) and result is UNHANDLED:
                    await self.answer_safely(event, "Эта кнопка устарела. Откройте меню через /start.")
                    return None
                if (result is not UNHANDLED and current.input_message_id is not None
                        and not current.input_deleted and (bot := data.get("bot")) is not None):
                    try:
                        await bot(DeleteMessage(chat_id=message.chat.id, message_id=current.input_message_id))
                    except TelegramAPIError:
                        logger.debug("Не удалось удалить сообщение с вводом настроек")
                return result
            except Exception:
                if not isinstance(event, CallbackQuery):
                    raise
                logger.exception("Ошибка кнопки Telegram (%s)", (event.data or "").split(":", 1)[0])
                await self.answer_safely(event, "Не удалось выполнить действие. Подробности в журнале бота.")
            finally:
                try:
                    if state and current.message_id:
                        await state.update_data(accent_message_id=current.message_id)
                finally:
                    _navigation.reset(token)
                    elapsed = monotonic() - acquired
                    waiting = acquired - started
                    if isinstance(event, CallbackQuery) and elapsed + waiting >= 3:
                        logger.info("Медленная кнопка Telegram (%s): ожидание %.1f с, выполнение %.1f с",
                                    (event.data or "").split(":", 1)[0], waiting, elapsed)

    @staticmethod
    async def answer_safely(event, text):
        try:
            await event.answer(text)
        except TelegramAPIError:
            logger.debug("Не удалось ответить на нажатие кнопки Telegram", exc_info=True)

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
            if result and method.message_id == current.input_message_id:
                current.input_deleted = True
            if method.message_id == current.message_id:
                self.menus.pop(current.key, None)
                current.message_id = None
                if current.state:
                    await current.state.update_data(accent_message_id=None)
            return result

        sending = isinstance(method, (SendMessage, SendPhoto))
        editing = isinstance(method, (EditMessageText, EditMessageMedia))
        markup = getattr(method, "reply_markup", None)
        if sending and (getattr(method, "reply_parameters", None) or getattr(method, "reply_to_message_id", None)):
            return await make_request(bot, method)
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


async def show_shortcut_keyboard(message):
    if message.chat.type != "private":
        return
    # Telegram requires a separate SendMessage for a reply keyboard: the
    # editable dashboard still has its own inline keyboard.
    sent = await message.answer(
        "Быстрые разделы",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=HOLDBOOST_SHORTCUT), KeyboardButton(text=BUMP_GROUPS_SHORTCUT)]],
            resize_keyboard=True,
            is_persistent=True,
        ),
    )
    current = _navigation.get()
    if current is None:
        return
    messages = current.owner.shortcut_messages
    previous = messages.get(current.key)
    messages[current.key] = sent.message_id
    if previous and previous != sent.message_id:
        try:
            await message.bot(DeleteMessage(chat_id=message.chat.id, message_id=previous))
        except TelegramAPIError:
            logger.debug("Не удалось удалить старое сообщение с быстрыми разделами")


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


async def render_after_background_work(progress, render, notification):
    """Refresh a progress screen only while it is still the active menu."""
    current = _navigation.get()
    if current is None:
        return await render(progress)
    owner = current.owner
    async with owner.locks[current.key]:
        if owner.menus.get(current.key) is progress:
            token = _navigation.set(replace(current, task=asyncio.current_task()))
            try:
                return await render(progress)
            finally:
                _navigation.reset(token)
    return await progress.answer(notification, parse_mode=None)
