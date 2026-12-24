from __future__ import annotations
from colorama import Fore
from aiogram import Bot, Dispatcher
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import BotCommand, InlineKeyboardMarkup
from aiogram.client.session.aiohttp import AiohttpSession

import asyncio
import textwrap
import logging

from settings import Settings as sett
from core.modules import get_modules
from core.vless import effective_proxy
from core.handlers import call_bot_event
from utils import normalize_custom_api_url

from . import router as main_router
from . import templates as templ
from .handlers.commands import router as commands_router
from .menu_navigation import MenuNavigation, REMOVED_COMMANDS


logger = logging.getLogger("universal.telegram")
CONNECT_TIMEOUT = 15
MAX_RECONNECT_DELAY = 30


def get_telegram_bot() -> TelegramBot | None:
    if hasattr(TelegramBot, "instance"):
        return getattr(TelegramBot, "instance")


def get_telegram_bot_loop() -> asyncio.AbstractEventLoop | None:
    if hasattr(get_telegram_bot(), "loop"):
        return getattr(get_telegram_bot(), "loop")


class TelegramBot:
    def __new__(cls, *args, **kwargs) -> TelegramBot:
        if not hasattr(cls, "instance"):
            cls.instance = super(TelegramBot, cls).__new__(cls)
        return getattr(cls, "instance")

    def __init__(self):
        logging.getLogger("aiogram.event").setLevel(logging.ERROR)
        logging.getLogger("aiogram.dispatcher").setLevel(logging.INFO)
        
        config = sett.get("config")
        self.token = config["telegram"]["api"]["token"]
        self.proxy = effective_proxy(config, "telegram")
        self.custom_api_url = config["telegram"]["api"]["custom_api_url"]

        if self.proxy:
            session = AiohttpSession(proxy=f"http://{self.proxy}")
        else:
            session = None

        self.bot = Bot(token=self.token, session=session)

        # Кастомный URL Telegram API — ставим на session.api,
        # т.к. Bot() в aiogram 3.30 не принимает server=
        if self.custom_api_url:
            self.custom_api_url = normalize_custom_api_url(self.custom_api_url)
            self.bot.session.api = TelegramAPIServer.from_base(self.custom_api_url)

        self.dp = Dispatcher()
        navigation = MenuNavigation()
        self.dp.message.outer_middleware(navigation)
        self.dp.callback_query.outer_middleware(navigation)
        self.bot.session.middleware(navigation)
        # /start must work even while a module is waiting for text or a file.
        self.dp.include_router(commands_router)
        from core.autobump_groups import get_router as get_bumpgroups_router
        self.dp.include_router(get_bumpgroups_router())
        from core.modules_menu import get_router as get_modules_menu_router
        self.dp.include_router(get_modules_menu_router())
        self.me = None

        for module in get_modules():
            for router in module.telegram_bot_routers:
                self.dp.include_router(router)
        self.dp.include_router(main_router)

    async def _set_main_menu(self):
        try:
            main_menu_commands = [
                BotCommand(command="start", description="🏠 Главное меню"),
                BotCommand(command="restart", description="🔄️ Перезагрузить")
            ]
            await self.bot.set_my_commands(main_menu_commands)
        except TelegramAPIError:
            pass

    async def _set_short_description(self):
        try:
            short_description = textwrap.dedent(f"""
                Playerok Universal — бесплатный бот-помощник для playerok.com
                
            """)
            await self.bot.set_my_short_description(short_description=short_description)
        except TelegramAPIError:
            pass

    async def _set_description(self):
        try:
            description = textwrap.dedent(f"""
                💙 𝐏𝐋𝐀𝐘𝐄𝐑𝐎𝐊 𝐔𝐍𝐈𝐕𝐄𝐑𝐒𝐀𝐋 💙
                                          
                🟢 Вечный онлайн
                ♻️ Авто-восстановление товаров
                ⬆️ Авто-поднятие товаров
                💸 Авто-вывод средств
                🚀 Авто-выдача товаров
                ❗ Кастомные команды
                💬 Вызов продавца
                👋 Приветственное сообщение
                📊 Подробная статистика
                📲 Управление в Telegram
                🔔 Уведомления о событиях
                🖌️ Кастомизация
                🔌 Плагины
                                        
                
            """)
            await self.bot.set_my_description(description=description)
        except TelegramAPIError:
            pass

    async def _configure_telegram(self, from_tg):
        try:
            if from_tg:
                await self.notify_bot_restarted()
            await self._set_main_menu()
            await self._set_short_description()
            await self._set_description()

            await call_bot_event("ON_TELEGRAM_BOT_INIT", [self])
            commands = await self.bot.get_my_commands()
            allowed = [command for command in commands if command.command not in REMOVED_COMMANDS]
            if allowed != commands:
                await self.bot.set_my_commands(allowed)
        except TelegramAPIError as exc:
            logger.warning("Не удалось завершить настройку меню Telegram: %s", type(exc).__name__)
        except Exception:
            logger.exception("Ошибка настройки меню Telegram после подключения")

    async def _connect(self):
        delay = 1
        while True:
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    self.me = await self.bot.me()
                    await self.bot.delete_webhook(drop_pending_updates=False)
                return
            except (TelegramAPIError, TimeoutError, OSError) as exc:
                wait = max(delay, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else delay
                logger.warning("Не удалось подключиться к Telegram (%s). Повтор через %s с.", type(exc).__name__, wait)
                await asyncio.sleep(wait)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)

    async def run_bot(self, from_tg=False):
        self.loop = asyncio.get_running_loop()
        configuration = None
        try:
            await self._connect()
            logger.info("Telegram бот @%s подключён. Начинаю приём обновлений.", self.me.username)
            configuration = asyncio.create_task(self._configure_telegram(from_tg))
            delay = 1
            while True:
                try:
                    await self.dp.start_polling(self.bot, handle_signals=False, close_bot_session=False)
                    return
                except Exception as exc:
                    wait = max(delay, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else delay
                    if isinstance(exc, (TelegramAPIError, TimeoutError, OSError)):
                        logger.warning("Приём обновлений Telegram прервался (%s). Повтор через %s с.", type(exc).__name__, wait)
                    else:
                        logger.exception("Ошибка приёма обновлений Telegram. Повтор через %s с.", wait)
                    await asyncio.sleep(wait)
                    delay = min(delay * 2, MAX_RECONNECT_DELAY)
        finally:
            if configuration is not None:
                if not configuration.done():
                    configuration.cancel()
                await asyncio.gather(configuration, return_exceptions=True)
            await self.bot.session.close()

    async def notify_bot_restarted(self):
        config = sett.get("config")
        for user_id in config["telegram"]["bot"]["signed_users"]:
            try:
                await self.bot.send_message(
                    chat_id=user_id,
                    text="✅ Бот был <b>успешно перезагружен</b>",
                    reply_markup=templ.destroy_kb(),
                    parse_mode="HTML"
                )
            except TelegramAPIError as exc:
                logger.warning("Не удалось отправить уведомление о перезапуске: %s", type(exc).__name__)

    async def call_seller(self, username: str, chat_id: int | str):
        config = sett.get("config")
        for user_id in config["telegram"]["bot"]["signed_users"]:
            await self.bot.send_message(
                chat_id=user_id, 
                text=templ.call_seller_text(username, chat_id),
                reply_markup=templ.call_seller_kb(chat_id),
                parse_mode="HTML"
            )
        
    async def log_event(self, text: str, kb: InlineKeyboardMarkup | None = None):
        config = sett.get("config")
        chat_id = config["playerok"]["notifications"]["chat_id"]
        if not chat_id:
            for user_id in config["telegram"]["bot"]["signed_users"]:
                await self.bot.send_message(
                    chat_id=user_id, 
                    text=text, 
                    reply_markup=kb, 
                    parse_mode="HTML"
                )
        else:
            await self.bot.send_message(
                chat_id=chat_id, 
                text=f'{text}\n<span class="tg-spoiler">Переключите чат логов на чат с ботом, чтобы отображалось меню с действиями</span>', 
                reply_markup=None, 
                parse_mode="HTML"
            )
