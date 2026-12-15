"""Offline Telegram routing checks for the HoldBoost menus."""
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.base import BaseSession
    from aiogram.methods import AnswerCallbackQuery
    from aiogram.types import CallbackQuery, Chat, Message, Update, User
except ImportError:
    BaseSession = object


ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "modules" / "holdboost_module"


def module(name, **values):
    result = ModuleType(name)
    result.__dict__.update(values)
    return result


def load(name, file):
    spec = spec_from_file_location(name, file)
    result = module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


class Session(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        return Message(message_id=100, date=1, chat=Chat(id=1, type="private"),
                       text=method.text, reply_markup=method.reply_markup)

    async def stream_content(self, *args, **kwargs):
        yield b""


@unittest.skipIf(BaseSession is object, "aiogram is not installed")
class HoldBoostMenuTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = {
            "config": {"holdboost": {"api_key": "test-key-not-real", "preset_id": "legacy"},
                       "playerok": {"auto_complete_deal": True}, "boost_mappings": []},
            "messages": {},
        }
        registry = SimpleNamespace(get=lambda key: deepcopy(self.data[key]), set=self.set_config)
        calls = load("hb_offline_calls", ROOT / "tgbot" / "callback_datas" / "__init__.py")
        fake_tgbot = module("tgbot", callback_datas=calls)
        fake_root = module("hb_menus", __path__=[str(MODULE)])
        overrides = {
            "hb_menus": fake_root,
            "hb_menus.tgbot": module("hb_menus.tgbot", __path__=[str(MODULE / "tgbot")]),
            "hb_menus.meta": module("hb_menus.meta", NAME="holdboost"),
            "hb_menus.settings": module("hb_menus.settings", Settings=registry, boost_months=lambda row: 1),
            "hb_menus.module_logging": module("hb_menus.module_logging", get_log_bytes=lambda: b""),
            "settings": module("settings", Settings=SimpleNamespace(
                get=lambda key: {"telegram": {"bot": {"signed_users": [1]}}})),
            "tgbot": fake_tgbot,
            "tgbot.helpful": module("tgbot.helpful", do_auth=AsyncMock()),
            "plbot.playerokbot": module("plbot.playerokbot", get_playerok_bot=lambda: None),
        }
        with patch.dict(sys.modules, overrides):
            self.ui = load("hb_menus.tgbot.handlers", MODULE / "tgbot" / "handlers.py")
            self.main = load("tgbot.templates.hb_test_template", ROOT / "tgbot" / "templates" / "menu.py")

        self.session = Session()
        self.bot = Bot(token="123456:fake", session=self.session)
        self.dp = Dispatcher()
        self.dp.include_router(self.ui.router)

    def set_config(self, key, value):
        self.data[key] = deepcopy(value)

    async def click(self, action, user=1):
        message = Message(message_id=100, date=1, chat=Chat(id=1, type="private"))
        query = CallbackQuery(id=action, from_user=User(id=user, first_name="Admin", is_bot=False),
                              chat_instance="1", data=action, message=message)
        await self.dp.feed_update(self.bot, Update(update_id=1, callback_query=query))
        return self.session.calls[-1]

    def actions(self, response):
        return [b.callback_data for row in response.reply_markup.inline_keyboard for b in row]

    async def test_shortcuts_at_bottom_and_menu_routes_to_settings(self):
        menu = self.main.menu_kb().inline_keyboard
        self.assertEqual([b.callback_data for b in menu[-1]], ["holdboost:menu", "bg:menu"])
        self.assertEqual(sum(b.callback_data == "bg:menu" for row in menu for b in row), 1)
        home = await self.click(menu[-1][0].callback_data)
        self.assertEqual(self.actions(home), [
            "holdboost:add", "holdboost:list", "holdboost:settings", "mennav:default",
        ])
        settings = await self.click("holdboost:settings")
        self.assertEqual(self.actions(settings), [
            "holdboost:msgs", "holdboost:autodone", "holdboost:api_key",
            "holdboost:service", "holdboost:menu",
        ])
        self.assertNotIn("preset", home.text.lower() + settings.text.lower())
        for action in ("holdboost:msgs", "holdboost:api_key", "holdboost:service"):
            response = await self.click(action)
            self.assertIn("holdboost:settings", self.actions(response))
        self.assertEqual(self.data["config"]["holdboost"]["preset_id"], "legacy")

    async def test_auto_complete_returns_to_settings_and_is_admin_only(self):
        denied = await self.click("holdboost:autodone", user=2)
        self.assertIsInstance(denied, AnswerCallbackQuery)
        self.assertTrue(self.data["config"]["playerok"]["auto_complete_deal"])
        settings = await self.click("holdboost:autodone")
        self.assertFalse(self.data["config"]["playerok"]["auto_complete_deal"])
        self.assertIn("выкл", settings.reply_markup.inline_keyboard[1][0].text)
        self.assertIn("holdboost:settings", self.actions(await self.click("holdboost:service")))
