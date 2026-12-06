import ast
import asyncio
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock


class DailyJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.fetches = 0
        async def work(*args):
            self.fetches += 1
            self.started.set()
            await self.release.wait()
            return {'sales': '324'}
        self.ns = dict(asyncio=NS(create_task=asyncio.create_task, to_thread=work,
                                 wait_for=asyncio.wait_for, shield=asyncio.shield),
                       datetime=datetime, timedelta=timedelta, DAILY_TZ=timezone.utc,
                       REPORT_TIMEOUT=10, _daily_jobs={}, logger=logging.getLogger('test'),
                       get_playerok_bot=lambda: NS(account='account'), fetch_report=Mock(),
                       format_report=lambda report: report['sales'], history_keyboard=lambda: 'keyboard',
                       update_menu_after_work=AsyncMock())
        source = Path(__file__).parents[1] / 'tgbot/handlers.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        nodes = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                 and n.name in {'show_daily_report', 'build_daily_report'}]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), self.ns)
        self.message = NS(chat=NS(id=1), message_thread_id=None,
                          answer=AsyncMock(side_effect=[NS(message_id=1), NS(message_id=2)]))

    async def test_handler_returns_and_repeated_click_joins_running_job(self):
        await self.ns['show_daily_report'](self.message)
        await self.started.wait()
        await self.ns['show_daily_report'](self.message)
        self.assertEqual(self.fetches, 1)
        job = self.ns['_daily_jobs'][(1, None)]
        self.assertEqual(job['message'].message_id, 2)
        self.release.set()
        await job['task']
        self.ns['update_menu_after_work'].assert_awaited_once_with(job['message'], '324', 'keyboard')
        self.assertEqual(self.ns['_daily_jobs'], {})

    async def test_timeout_is_displayed_and_does_not_start_duplicate_worker(self):
        self.ns['REPORT_TIMEOUT'] = 0.001
        await self.ns['show_daily_report'](self.message)
        await self.started.wait()
        await asyncio.sleep(0.02)
        self.assertIn('2 минуты', self.ns['update_menu_after_work'].call_args.args[1])
        job = self.ns['_daily_jobs'][(1, None)]
        await self.ns['show_daily_report'](self.message)
        self.assertEqual(self.fetches, 1)
        self.assertIn('2 минуты', self.message.answer.call_args.args[0])
        self.release.set()
        await job['task']
        self.assertFalse(self.ns['_daily_jobs'])
