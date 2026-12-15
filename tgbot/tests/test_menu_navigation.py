"""Exercise Telegram navigation without a running bot or network calls."""
import asyncio
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.filters import Command
from aiogram.client.session.base import BaseSession
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import DeleteMessage, EditMessageReplyMarkup, EditMessageText, SendMessage, SendPhoto
from aiogram.types import CallbackQuery, Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup, ReplyParameters, Update, User

spec = importlib.util.spec_from_file_location("menu_navigation", Path(__file__).parents[1] / "menu_navigation.py")
navigation = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = navigation
spec.loader.exec_module(navigation)

KEYBOARD = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Назад", callback_data="menu")]])


def message(mid=10, bot=False):
    return Message(message_id=mid, date=1, chat=Chat(id=1, type="private"),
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

    async def test_start_sends_fresh_menu_and_removes_previous(self):
        first = await self.screen()
        async def handler(event, data):
            await navigation.new_main_menu(self.state, self.bot)
            return await self.call(SendMessage(chat_id=1, text="Home", reply_markup=KEYBOARD))
        result = await self.nav.handle_update(handler, message(), {"state": self.state})
        self.assertEqual([type(req) for req in self.requests], [SendMessage, DeleteMessage, SendMessage])
        self.assertEqual(self.requests[1].message_id, first.message_id)
        self.assertNotEqual(first.message_id, result.message_id)
        self.assertEqual(self.state.data["accent_message_id"], result.message_id)
        await self.screen()
        self.assertEqual(self.requests[-1].message_id, result.message_id)

    async def test_start_continues_if_old_menu_cannot_be_deleted(self):
        await self.screen()
        self.fail_delete = True
        async def handler(event, data):
            await navigation.new_main_menu(self.state, self.bot)
            return await self.call(SendMessage(chat_id=1, text="Home", reply_markup=KEYBOARD))
        result = await self.nav.handle_update(handler, message(), {"state": self.state})
        self.assertEqual([type(req) for req in self.requests[-3:]], [DeleteMessage, EditMessageReplyMarkup, SendMessage])
        self.assertEqual(self.state.data["accent_message_id"], result.message_id)

    async def test_removed_commands_are_blocked_with_bot_mentions_and_arguments(self):
        handler = AsyncMock()
        for command in navigation.REMOVED_COMMANDS:
            for text in (f"/{command}", f"/{command.upper()}@TestBot value"):
                event = message().model_copy(update={"text": text})
                await self.nav.handle_update(handler, event, {"state": self.state})
        handler.assert_not_awaited()
        for text in ("/start", "/holdboost", "обычный текст"):
            await self.nav.handle_update(handler, message().model_copy(update={"text": text}), {"state": self.state})
        self.assertEqual(handler.await_count, 3)

    async def test_settings_text_is_deleted_after_dispatch_but_other_messages_stay(self):
        from aiogram import F
        from aiogram.filters import StateFilter

        owner = self
        class FakeSession(BaseSession):
            async def close(self): pass
            async def make_request(self, bot, method, timeout=None):
                return await owner.request(bot, method)
            async def stream_content(self, *args, **kwargs): yield b""

        session = FakeSession()
        bot = Bot(token="123456:fake", session=session)
        session.middleware(self.nav)
        dp = Dispatcher()
        dp.message.outer_middleware(self.nav)
        flows = ("Setup:name", "Setup:edit", "Setup:links",
                 "HoldBoostSetup:boost_amount", "SettingsStates:waiting_for_user_agent")
        handled = []

        @dp.message(StateFilter(*flows), F.text)
        async def handler(message, state):
            handled.append(message.text)
            await state.clear()
            await message.answer("Подсказка")

        state = dp.fsm.get_context(bot=bot, chat_id=1, user_id=1)
        for i, flow in enumerate(flows, start=30):
            with self.subTest(flow=flow):
                self.requests.clear()
                await state.set_state(flow)
                await dp.feed_update(bot, Update(update_id=i, message=message(i)))
                self.assertEqual([type(req) for req in self.requests], [SendMessage, DeleteMessage])
                self.assertEqual(self.requests[-1].message_id, i)
                self.assertIsNone(await state.get_state())
        self.assertEqual(handled, ["Menu"] * len(flows))
        self.requests.clear()
        for i, flow in enumerate((None, "ActionsStates:waiting_for_chat_answer_message",
                                  "SettingsStates:unhandled"), start=45):
            await state.set_state(flow)
            await dp.feed_update(bot, Update(update_id=i, message=message(i)))
        self.assertEqual(self.requests, [])
        self.fail_delete = True
        await state.set_state(flows[0])
        await dp.feed_update(bot, Update(update_id=60, message=message(60)))
        self.assertIsNone(await state.get_state())
        self.assertEqual([type(req) for req in self.requests], [SendMessage, DeleteMessage])

    async def test_start_and_bottom_keyboard_interrupt_module_text_input(self):
        owner = self
        class FakeSession(BaseSession):
            async def close(self): pass
            async def make_request(self, bot, method, timeout=None):
                return await owner.request(bot, method)
            async def stream_content(self, *args, **kwargs): yield b""

        session = FakeSession()
        bot = Bot(token="123456:fake", session=session)
        dp = Dispatcher()
        dp.message.outer_middleware(self.nav)
        session.middleware(self.nav)
        source = Path(__file__).parents[1] / "handlers/commands.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        names = {"handler_start", "open_holdboost", "open_shortcut"}
        handlers = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
        for handler in handlers:
            handler.decorator_list = []
        async def show(state, message, text, reply_markup):
            return await message.answer(text, reply_markup=reply_markup)
        namespace = {"types": types, "FSMContext": object,
                     "sett": SimpleNamespace(get=lambda name: {"telegram": {"bot": {"signed_users": [1]}}}),
                     "templ": SimpleNamespace(menu_text=lambda: "Home", menu_kb=lambda: KEYBOARD),
                     "new_main_menu": navigation.new_main_menu, "throw_float_message": show,
                     "show_shortcut_keyboard": navigation.show_shortcut_keyboard,
                     "BUMP_GROUPS_SHORTCUT": navigation.BUMP_GROUPS_SHORTCUT, "UNHANDLED": UNHANDLED,
                     "TelegramAPIError": TelegramAPIError, "do_auth": AsyncMock()}
        exec(compile(ast.Module(body=handlers, type_ignores=[]), str(source), "exec"), namespace)
        commands = Router()
        commands.message.register(namespace["handler_start"], Command("start"))
        commands.message.register(namespace["open_shortcut"], F.chat.type == "private",
                                  F.text.in_(navigation.MENU_SHORTCUTS))
        module = Router()
        module_input = AsyncMock()
        async def accept_text(message):
            await module_input(message)
        module.message.register(accept_text)
        hb = Router()
        async def holdboost(message, state):
            assert message.from_user.id == 1
            assert await state.get_state() is None
            await message.answer("HoldBoost", reply_markup=KEYBOARD)
        hb.message.register(holdboost, Command("holdboost"))
        async def show_groups(message):
            await message.answer("Bump groups", reply_markup=KEYBOARD)
        registry = ModuleType("core.modules")
        registry.get_modules = lambda: [SimpleNamespace(_dir_name="holdboost_module", telegram_bot_routers=[hb])]
        group_menu = ModuleType("core.autobump_groups.menu")
        group_menu.show_main = show_groups
        dp.include_routers(commands, module)
        state = dp.fsm.get_context(bot=bot, chat_id=1, user_id=1)
        self.nav.menus[(1, None)] = message(7, bot=True)
        await state.set_state("HoldBoostSetup:msg_text")
        try:
            start = message().model_copy(update={"text": "/start"})
            await dp.feed_update(bot, Update(update_id=1, message=start))
            module_input.assert_not_awaited()
            self.assertIsNone(await state.get_state())
            self.assertEqual([type(req) for req in self.requests], [DeleteMessage, SendMessage, SendMessage])
            kb = self.requests[1].reply_markup
            self.assertIsInstance(kb, ReplyKeyboardMarkup)
            self.assertTrue(kb.is_persistent)
            self.assertEqual([key.text for key in kb.keyboard[0]],
                             [navigation.HOLDBOOST_SHORTCUT, navigation.BUMP_GROUPS_SHORTCUT])
            self.assertIsInstance(self.requests[2].reply_markup, InlineKeyboardMarkup)

            with patch.dict(sys.modules, {"core.modules": registry, "core.autobump_groups.menu": group_menu}):
                for mid, (label, title) in enumerate(zip(kb.keyboard[0], ("HoldBoost", "Bump groups")), 20):
                    await state.set_state("HoldBoostSetup:msg_text")
                    event = message(mid).model_copy(update={"text": label.text})
                    await dp.feed_update(bot, Update(update_id=mid, message=event))
                    edit, remove = self.requests[-2:]
                    self.assertIsInstance(edit, EditMessageText)
                    self.assertEqual(edit.text, title)
                    self.assertIsInstance(remove, DeleteMessage)
                    self.assertEqual(remove.message_id, mid)
                    self.assertIsNone(await state.get_state())
                anonymous = message(22).model_copy(update={
                    "text": navigation.HOLDBOOST_SHORTCUT,
                    "from_user": User(id=2, is_bot=False, first_name="Other"),
                })
                await dp.feed_update(bot, Update(update_id=22, message=anonymous))
                namespace["do_auth"].assert_awaited_once()
                self.assertEqual(len([req for req in self.requests if isinstance(req, EditMessageText)]), 2)
                module_input.assert_not_awaited()
        finally:
            await dp.storage.close()
            await session.close()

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

    async def test_busy_chat_acknowledges_callbacks_without_queuing_actions(self):
        started = asyncio.Event()
        release = asyncio.Event()
        executed = []

        async def slow_action(event, data):
            started.set()
            await release.wait()
            executed.append(event.id)

        event = CallbackQuery(id="active", from_user=message().from_user, chat_instance="chat",
                              message=message(7, bot=True), data="bg:raise:123")
        first = asyncio.create_task(self.nav.handle_update(slow_action, event, {"state": self.state}))
        try:
            await started.wait()
            repeat = event.model_copy(update={"id": "repeat"})
            with patch.object(CallbackQuery, "answer", new_callable=AsyncMock) as answer:
                await asyncio.wait_for(self.nav.handle_update(slow_action, repeat, {"state": self.state}), 1)
                answer.assert_awaited_once()
        finally:
            release.set()
            await first
        self.assertEqual(executed, ["active"])

    async def test_reply_to_notification_does_not_replace_active_menu(self):
        active = await self.screen()
        async def handler(event, data):
            return await self.call(SendMessage(chat_id=1, text="Result", reply_markup=KEYBOARD,
                                               reply_parameters=ReplyParameters(message_id=7)))
        await self.nav.handle_update(handler, message(), {"state": self.state})
        self.assertEqual([type(req) for req in self.requests], [SendMessage, SendMessage])
        self.assertEqual(self.state.data["accent_message_id"], active.message_id)

    async def test_group_result_does_not_replace_menu_opened_during_work(self):
        finished = asyncio.Event()
        notice = AsyncMock()
        render = AsyncMock()

        async def run(progress):
            await finished.wait()
            await navigation.render_after_background_work(progress, render, "Готово")

        async def handler(event, data):
            progress = await self.call(SendMessage(chat_id=1, text="Поднимаю…", reply_markup=KEYBOARD))
            return asyncio.create_task(run(progress))

        task = await self.nav.handle_update(handler, message(), {"state": self.state})
        await self.screen()
        with patch.object(Message, "answer", notice):
            finished.set()
            await task
        self.assertIsInstance(self.requests[-1], EditMessageText)
        render.assert_not_awaited()
        notice.assert_awaited_once_with("Готово", parse_mode=None)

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
        path = Path(__file__).parents[2] / "core/autobump_groups/menu.py"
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

    async def test_group_menus_expose_actions_and_move_options_into_settings(self):
        group = dict(id="group", name="Test", enabled=True, items=[], window_start="18:00",
                     window_end="20:00", position=5, check_interval_seconds=30)
        path = Path(__file__).parents[2] / "core/autobump_groups/menu.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.name in {"b", "kb", "find_group", "show_main", "show_group", "show_group_settings"}]
        namespace = {"InlineKeyboardButton": InlineKeyboardButton, "InlineKeyboardMarkup": InlineKeyboardMarkup,
                     "get_config": lambda: {"enabled": True, "groups": [group]}, "escape": str,
                     "period_label": str, "calls": SimpleNamespace(MenuNavigation=lambda **kw:
                         SimpleNamespace(pack=lambda: "home"))}
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), namespace)
        source = SimpleNamespace(answer=AsyncMock())
        def actions():
            return {button.callback_data for row in source.answer.call_args.kwargs["reply_markup"].inline_keyboard for button in row}
        await namespace["show_main"](source)
        self.assertEqual(actions(), {"bg:toggle", "bg:groups:0", "bg:settings", "home"})
        await namespace["show_group"](source, "group")
        self.assertEqual(actions(), {"bg:gt:group", "bg:add:group", "bg:raise:group", "bg:settings:group", "bg:groups:0"})
        self.assertNotIn("Частота", source.answer.call_args.args[0])
        await namespace["show_group_settings"](source, "group")
        self.assertIn("bg:edit:group:window", actions())
        self.assertIn("bg:edit:group:position", actions())
        self.assertIn("bg:group:group", actions())


if __name__ == "__main__":
    unittest.main()
