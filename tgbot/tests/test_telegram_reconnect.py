"""Exercise the Telegram run loop without connecting to Telegram or Playerok."""
import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call

from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import DeleteWebhook, GetMe


def telegram_loop(retry_sleep):
    source = Path(__file__).parents[1] / "telegrambot.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    telegram = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "TelegramBot")
    methods = [node for node in telegram.body if isinstance(node, ast.AsyncFunctionDef)
               and node.name in {"_connect", "run_bot"}]
    runtime = SimpleNamespace(timeout=asyncio.timeout, sleep=retry_sleep,
                              get_running_loop=asyncio.get_running_loop, create_task=asyncio.create_task,
                              gather=asyncio.gather)
    namespace = dict(asyncio=runtime, CONNECT_TIMEOUT=0.05, MAX_RECONNECT_DELAY=30,
                     TelegramAPIError=TelegramAPIError, TelegramRetryAfter=TelegramRetryAfter,
                     logger=logging.getLogger("telegram.reconnect.test"))
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(source), "exec"), namespace)
    return type("TelegramLoop", (), {method.name: namespace[method.name] for method in methods})()


class ReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_retries_bot_lookup_and_webhook_without_dropping_updates(self):
        sleep = AsyncMock()
        telegram = telegram_loop(sleep)
        me = SimpleNamespace(username="test")
        telegram.bot = SimpleNamespace(
            me=AsyncMock(side_effect=[TelegramNetworkError(GetMe(), "offline"), me, me]),
            delete_webhook=AsyncMock(side_effect=[TelegramRetryAfter(DeleteWebhook(), "limited", 9), True]),
        )
        with self.assertLogs("telegram.reconnect.test", "WARNING"):
            await telegram._connect()
        self.assertIs(telegram.me, me)
        self.assertEqual(sleep.await_args_list, [call(1), call(9)])
        self.assertEqual(telegram.bot.delete_webhook.await_args_list, [call(drop_pending_updates=False)] * 2)

    async def test_polling_recovers_without_repeating_webhook_or_waiting_for_settings(self):
        sleep = AsyncMock()
        telegram = telegram_loop(sleep)
        configured = asyncio.Event()
        cancelled = asyncio.Event()

        async def configure(from_tg):
            configured.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async def poll(*args, **kwargs):
            await configured.wait()
            if telegram.dp.start_polling.await_count == 1:
                raise OSError("connection reset")

        telegram._configure_telegram = AsyncMock(side_effect=configure)
        telegram.bot = SimpleNamespace(me=AsyncMock(return_value=SimpleNamespace(username="test")),
                                       delete_webhook=AsyncMock(), session=SimpleNamespace(close=AsyncMock()))
        telegram.dp = SimpleNamespace(start_polling=AsyncMock(side_effect=poll))
        with self.assertLogs("telegram.reconnect.test", "WARNING"):
            await asyncio.wait_for(telegram.run_bot(from_tg=True), 1)
        telegram.bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)
        telegram._configure_telegram.assert_awaited_once_with(True)
        sleep.assert_awaited_once_with(1)
        self.assertEqual(telegram.dp.start_polling.await_count, 2)
        self.assertTrue(cancelled.is_set())
        telegram.bot.session.close.assert_awaited_once()
