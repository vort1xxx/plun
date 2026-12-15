"""Exercise the Telegram setup flow against the real dispatcher without network calls."""
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from test_twofa import PACKAGE, ROOT, SECRET, load, storage

try:
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.base import BaseSession
    from aiogram.methods import DeleteMessage, EditMessageText, SendMessage
    from aiogram.types import CallbackQuery, Chat, Message, Update, User
except ImportError:
    BaseSession = object


class Session(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(message_id=getattr(method, "message_id", None) or 100, date=1,
                           chat=Chat(id=1, type="private"), text=method.text,
                           reply_markup=method.reply_markup)
        return True

    async def stream_content(self, *args, **kwargs):
        yield b""


@unittest.skipIf(BaseSession is object, "aiogram is not installed")
class SetupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)

        def module(name, **values):
            result = ModuleType(name)
            result.__dict__.update(values)
            return result

        overrides = {
            "settings": module("settings", Settings=SimpleNamespace()),
            "tgbot.helpful": module("tgbot.helpful", do_auth=AsyncMock()),
            "plbot.playerokbot": module("plbot.playerokbot", get_playerok_bot=lambda: None),
            PACKAGE + ".tgbot": module(PACKAGE + ".tgbot", __path__=[str(ROOT / "tgbot")]),
        }
        with patch.dict(sys.modules, overrides):
            self.ui = load("tgbot.handlers", "tgbot/handlers.py")

        nav_path = ROOT.parents[1] / "tgbot" / "menu_navigation.py"
        spec = importlib.util.spec_from_file_location("twofa_test_nav", nav_path)
        nav = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = nav
        spec.loader.exec_module(nav)

        def start_patch(*args, **kwargs):
            manager = patch.object(*args, **kwargs)
            manager.start()
            self.addCleanup(manager.stop)

        start_patch(storage, "ROOT", Path(temp.name))
        start_patch(self.ui, "authorized", return_value=True)
        start_patch(self.ui, "resolve_item", new=AsyncMock(return_value=SimpleNamespace(id="one", name="Item")))
        self.session = Session()
        self.bot = Bot(token="123456:fake", session=self.session)
        self.dp = Dispatcher()
        middleware = nav.MenuNavigation()
        self.session.middleware(middleware)
        self.dp.message.outer_middleware(middleware)
        self.dp.callback_query.outer_middleware(middleware)
        self.dp.include_router(self.ui.router)
        self.user = User(id=1, first_name="Admin", is_bot=False)
        self.state = self.dp.fsm.get_context(bot=self.bot, chat_id=1, user_id=1)

    async def click(self, action):
        screen = Message(message_id=100, date=1, chat=Chat(id=1, type="private"),
                         reply_markup=self.ui.keyboard(self.ui.get_config()))
        query = CallbackQuery(id=action, from_user=self.user, chat_instance="1",
                              data="twofa:" + action, message=screen)
        await self.dp.feed_update(self.bot, Update(update_id=1, callback_query=query))

    async def send(self, text, mid):
        message = Message(message_id=mid, date=1, chat=Chat(id=1, type="private"),
                          from_user=self.user, text=text)
        await self.dp.feed_update(self.bot, Update(update_id=mid, message=message))

    async def test_wizard_edits_one_message_and_deletes_each_input_without_asking_hours(self):
        await self.click("add")
        for mid, text in enumerate(("item-url", "Account", SECRET), start=2):
            await self.send(text, mid)
        edits = [action for action in self.session.calls if isinstance(action, EditMessageText)]
        self.assertEqual([action.message_id for action in edits], [100] * 4)
        self.assertFalse(any(isinstance(action, SendMessage) for action in self.session.calls))
        self.assertEqual([a.message_id for a in self.session.calls if isinstance(a, DeleteMessage)], [2, 3, 4])
        self.assertNotIn(SECRET, "\\n".join(action.text for action in edits))
        self.assertEqual(self.ui.get_config()["mappings"][0]["access_hours"], 0)
        self.assertIsNone(await self.state.get_state())

    async def test_edit_by_button_preserves_secret_and_expiration(self):
        self.ui.save_config({"mappings": [{"item_id": "one", "item_name": "Item", "secret": SECRET,
                                          "label": "Before", "access_hours": 20}]})
        await self.click("list")
        item = self.session.calls[-1].reply_markup.inline_keyboard[0][0]
        self.assertTrue(item.callback_data.startswith("twofa:edit:"))
        await self.click(item.callback_data.removeprefix("twofa:"))
        await self.send("After", 2)
        await self.send("-", 3)
        row = self.ui.get_config()["mappings"][0]
        self.assertEqual((row["label"], row["secret"], row["access_hours"]), ("After", SECRET, 20))
        self.assertIn("Привязка обновлена", self.session.calls[-1].text)
