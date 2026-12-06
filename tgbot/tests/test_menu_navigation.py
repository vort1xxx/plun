"""Exercise Telegram navigation without a running bot or network calls."""
import asyncio
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage, EditMessageReplyMarkup, EditMessageText, SendMessage, SendPhoto
from aiogram.types import CallbackQuery, Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update, User

spec = importlib.util.spec_from_file_location("menu_navigation", Path(__file__).parents[1] / "menu_navigation.py")
navigation = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = navigation
spec.loader.exec_module(navigation)

KEYBOARD = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Назад", callback_data="menu")]])


def message(mid=10, bot=False):
    return Message(message_id=mid, date=0, chat=Chat(id=1, type="private"),
                   from_user=User(id=99 if bot else 1, is_bot=bot, first_name="User"),
                   text="Menu", reply_markup=KEYBOARD if bot else None)


class State:
    def __init__(self):
        self.data = {}

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)


class NavigationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.nav = navigation.MenuNavigation()
        self.state = State()
        self.requests = []
        self.fail_edit = False
        self.fail_delete = False
        self.bot = AsyncMock(side_effect=self.call)

    async def call(self, method):
        return await self.nav.handle_request(self.request, self.bot, method)

    async def request(self, bot, method):
        self.requests.append(method)
        if isinstance(method, EditMessageText):
            if self.fail_edit:
                raise TelegramBadRequest(method=method, message=self.fail_edit)
            return message(method.message_id, bot=True)
        if isinstance(method, DeleteMessage) and self.fail_delete:
            raise TelegramBadRequest(method=method, message="message can't be deleted")
        if isinstance(method, SendMessage):
            return message(100 + len(self.requests), bot=True)
        return True

    async def screen(self, event=None, clear=False):
        async def handler(event, data):
            if clear:
                self.state.data.clear()
            return await self.call(SendMessage(chat_id=1, text="Menu", reply_markup=KEYBOARD))
        return await self.nav.handle_update(handler, event or message(), {"state": self.state})

    async def test_repeated_commands_and_module_screens_edit_single_menu_after_state_clear(self):
        first = await self.screen()
        for _ in range(5):
            await self.screen(clear=True)
        self.assertEqual(sum(isinstance(req, SendMessage) for req in self.requests), 1)
        self.assertEqual(self.state.data["accent_message_id"], first.message_id)
        self.assertTrue(all(req.message_id == first.message_id for req in self.requests[1:]))

    async def test_callback_recovers_menu_after_restart_without_sending(self):
        event = CallbackQuery(id="callback", from_user=message().from_user,
                              chat_instance="chat", message=message(7, bot=True), data="menu")
        await self.screen(event)
        self.assertIsInstance(self.requests[0], EditMessageText)
        self.assertEqual(self.state.data["accent_message_id"], 7)

    async def test_uneditable_menu_is_deleted_before_new_send(self):
        await self.screen()
        self.fail_edit = "message can't be edited"
        result = await self.screen()
        self.assertEqual([type(req) for req in self.requests[-3:]], [EditMessageText, DeleteMessage, SendMessage])
        self.assertEqual(self.state.data["accent_message_id"], result.message_id)

    async def test_failed_delete_disables_old_buttons_and_continues(self):
        await self.screen()
        self.fail_edit = "message to edit not found"
        self.fail_delete = True
        await self.screen()
        self.assertEqual([type(req) for req in self.requests[-3:]], [DeleteMessage, EditMessageReplyMarkup, SendMessage])

    async def test_unchanged_menu_keeps_id_and_does_not_send(self):
        first = await self.screen()
        self.fail_edit = "message is not modified"
        result = await self.screen(clear=True)
        self.assertEqual(result.message_id, first.message_id)
        self.assertEqual(self.state.data["accent_message_id"], first.message_id)
        self.assertEqual(sum(isinstance(req, SendMessage) for req in self.requests), 1)

    async def test_invalid_markup_does_not_replace_menu(self):
        await self.screen()
        self.fail_edit = "can't parse entities"
        with self.assertRaises(TelegramBadRequest):
            await self.screen()
        self.assertFalse(any(isinstance(req, DeleteMessage) for req in self.requests))

    async def test_background_notification_keeps_its_own_message(self):
        await self.screen()
        async def handler(event, data):
            await asyncio.create_task(self.call(SendMessage(chat_id=1, text="Notification", reply_markup=KEYBOARD)))
        await self.nav.handle_update(handler, message(), {"state": self.state})
        self.assertIsInstance(self.requests[-1], SendMessage)

    async def test_concurrent_commands_share_one_menu(self):
        await asyncio.gather(self.screen(), self.screen())
        self.assertEqual([type(req) for req in self.requests], [SendMessage, EditMessageText])

    async def test_module_return_button_is_part_of_menu(self):
        event = CallbackQuery(id="callback", from_user=message().from_user, chat_instance="chat",
                              message=message(7, bot=True), data="mm:open:module")
        await self.screen(event)
        markup = self.requests[0].reply_markup
        self.assertEqual(markup.inline_keyboard[-1][0].callback_data, "mm:list:0")

    async def test_photo_to_text_replaces_uneditable_menu(self):
        await self.screen()
        self.fail_edit = "there is no text in the message to edit"
        await self.screen()
        self.assertEqual([type(req) for req in self.requests[-3:]], [EditMessageText, DeleteMessage, SendMessage])

    async def test_deletion_and_keyboard_removal_both_fail_without_stopping_navigation(self):
        await self.screen()
        self.fail_edit = "message can't be edited"
        async def fail_cleanup(method):
            raise TelegramBadRequest(method=method, message="message can't be edited")
        self.bot.side_effect = fail_cleanup
        result = await self.screen()
        self.assertEqual(result.message_id, self.state.data["accent_message_id"])

    async def test_real_dispatcher_and_session_chain_for_commands_and_home_callback(self):
        owner = self
        class FakeSession(BaseSession):
            async def close(self):
                pass

            async def make_request(self, bot, method, timeout=None):
                return await owner.request(bot, method)

            async def stream_content(self, *args, **kwargs):
                yield b""

        session = FakeSession()
        bot = Bot(token="123456:fake", session=session)
        dp = Dispatcher()
        dp.message.outer_middleware(self.nav)
        dp.callback_query.outer_middleware(self.nav)
        session.middleware(self.nav)

        async def handler(event, state):
            await state.clear()
            source = event.message if isinstance(event, CallbackQuery) else event
            await source.answer("Menu", reply_markup=KEYBOARD)

        dp.message.register(handler)
        dp.callback_query.register(handler)
        try:
            await dp.feed_update(bot, Update(update_id=1, message=message()))
            current_id = self.requests[0]
            self.assertIsInstance(current_id, SendMessage)
            for index in range(2, 5):
                await dp.feed_update(bot, Update(update_id=index, message=message(index)))
            menu_id = self.requests[-1].message_id
            callback = CallbackQuery(id="home", from_user=message().from_user, chat_instance="chat",
                                     message=message(menu_id, bot=True), data="home")
            await dp.feed_update(bot, Update(update_id=5, callback_query=callback))
            self.assertEqual(sum(isinstance(req, SendMessage) for req in self.requests), 1)
            self.assertEqual(self.requests[-1].message_id, menu_id)
        finally:
            await dp.storage.close()
            await session.close()

    async def test_module_command_forwarding_keeps_edited_menu(self):
        tree = ast.parse((Path(__file__).parents[1] / "helpful.py").read_text(encoding="utf-8"))
        functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.name in {"throw_float_message", "need_new_message", "get_accent_message_id"}]
        edited = message(7, bot=True)
        fake_bot = SimpleNamespace(id=99, delete_message=AsyncMock())
        namespace = {"__package__": "navigation_test", "FSMContext": object, "Message": Message,
                     "CallbackQuery": CallbackQuery, "InlineKeyboardMarkup": InlineKeyboardMarkup,
                     "TelegramBadRequest": TelegramBadRequest,
                     "try_edit_message": AsyncMock(return_value=edited), "send_new_message": AsyncMock()}
        exec(compile(ast.Module(body=functions, type_ignores=[]), "helpful.py", "exec"), namespace)
        self.state.data["accent_message_id"] = 7
        forwarded = edited.model_copy(update={"from_user": message().from_user, "text": "/module"})
        telegram = SimpleNamespace(get_telegram_bot=lambda: SimpleNamespace(bot=fake_bot))
        with patch.dict(sys.modules, {"navigation_test.telegrambot": telegram}):
            await namespace["throw_float_message"](self.state, forwarded, "Module", KEYBOARD)
        fake_bot.delete_message.assert_not_awaited()
        namespace["send_new_message"].assert_not_awaited()

    async def test_bumpgroup_prompts_and_errors_reuse_active_menu(self):
        await self.screen()
        original_id = self.state.data["accent_message_id"]
        for folder in ("core", "modules"):
            path = Path(__file__).parents[2] / folder / "autobump_groups/menu.py"
            tree = ast.parse(path.read_text(encoding="utf-8"))
            functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and node.name in {"b", "kb", "show_prompt"}]
            namespace = {"InlineKeyboardButton": InlineKeyboardButton, "InlineKeyboardMarkup": InlineKeyboardMarkup}
            exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), namespace)
            async def answer(text, **kwargs):
                return await self.call(SendMessage(chat_id=1, text=text, **kwargs))
            async def handler(event, data):
                self.state.data.clear()
                await namespace["show_prompt"](SimpleNamespace(answer=answer), "Введите время", "group:example")
                await namespace["show_prompt"](SimpleNamespace(answer=answer), "Неверное время", "group:example")
            await self.nav.handle_update(handler, message(), {"state": self.state})
        self.assertEqual(sum(isinstance(req, SendMessage) for req in self.requests), 1)
        self.assertEqual(self.state.data["accent_message_id"], original_id)
        for request in self.requests[1:]:
            self.assertEqual(request.message_id, original_id)
            self.assertEqual(request.reply_markup.inline_keyboard[0][0].callback_data, "bg:group:example")

    async def test_background_report_does_not_overwrite_menu_opened_later(self):
        progress = SimpleNamespace(message_id=1, edit_text=AsyncMock())
        key = (1, None)
        self.nav.menus[key] = progress
        self.nav.locks[key] = asyncio.Lock()
        current = navigation.Navigation(key, 1, progress, self.state, asyncio.current_task(), owner=self.nav)
        token = navigation._navigation.set(current)
        try:
            self.nav.menus[key] = message(1, bot=True)
            result = await navigation.update_menu_after_work(progress, 'report', KEYBOARD)
            self.assertIsNone(result)
            progress.edit_text.assert_not_awaited()
            self.nav.menus[key] = progress
            progress.edit_text.return_value = message(1, bot=True)
            await navigation.update_menu_after_work(progress, 'report', KEYBOARD)
            progress.edit_text.assert_awaited_once()
        finally:
            navigation._navigation.reset(token)


if __name__ == "__main__":
    unittest.main()
