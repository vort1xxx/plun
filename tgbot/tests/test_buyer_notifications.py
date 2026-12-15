"""Check notification filters without Playerok, Telegram or module credentials."""
import ast
from html import escape
import importlib.util
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("buyer_notifications", ROOT / "plbot/notification_filter.py")
filters = importlib.util.module_from_spec(spec)
spec.loader.exec_module(filters)


def sale(deal_id="sale", status="PAID", direction="OUT", buyer="buyer", date="2026-12-08T10:00:00Z"):
    return NS(id=deal_id, status=NS(name=status), direction=NS(name=direction),
              user=NS(id=buyer), created_at=date)


def event(text="https://discord.gg/server", mid="first", deals=None, chat="chat"):
    return NS(chat=NS(id=chat, deals=deals), message=NS(
        id=mid, text=text, created_at="2026-12-08T10:01:00Z", deal=None, images=[],
        user=NS(id="buyer", username="Buyer")))


class BuyerNotificationsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.saved = {}
        self.save = Mock(side_effect=lambda state: self.saved.update(state))
        self.filter = filters.BuyerNotificationFilter({}, self.save)
        self.account = NS(id="seller", support_chat_id="support", system_chat_id="system",
                          get_chat=Mock(return_value=NS(deals=[])), profile=NS())

    async def suppress(self, message, orders=None):
        return await self.filter.should_suppress(message, self.account, orders or {})

    async def test_commands_and_ordinary_messages_do_not_request_playerok(self):
        for text in ("!test", "  !Seller args", "!https://discord.gg/server"):
            self.assertTrue(await self.suppress(event(text)))
        for text in (None, "Привет", "сообщение !test", "https://example.com", "discord.com/channels/123"):
            self.assertFalse(await self.suppress(event(text)))
        self.account.get_chat.assert_not_called()
        self.save.assert_not_called()

    async def test_only_first_invite_is_hidden_and_replays_stay_hidden(self):
        first = event(deals=[sale()])
        self.assertTrue(await self.suppress(first))
        self.assertTrue(await self.suppress(first))
        self.assertFalse(await self.suppress(event(mid="second", deals=[sale()])))
        self.save.assert_called_once()
        self.account.get_chat.assert_not_called()

    async def test_persisted_markers_survive_restart_and_each_purchase_has_own_marker(self):
        self.assertTrue(await self.suppress(event(deals=[sale()])))
        self.filter = filters.BuyerNotificationFilter(dict(self.saved), self.save)
        self.assertFalse(await self.suppress(event(mid="second", deals=[sale()])))
        new_sale = sale("new-sale", date="2026-12-08T10:00:30Z")
        self.assertTrue(await self.suppress(event(mid="third", deals=[sale(), new_sale])))
        self.assertEqual(self.saved, {"sale": "first", "new-sale": "third"})

    async def test_other_buyer_own_purchase_refund_and_future_purchase_are_not_filtered(self):
        for deal in (sale(direction="IN"), sale(buyer="another"), sale(status="ROLLED_BACK"),
                     sale(date="2026-12-08T10:02:00Z")):
            self.assertFalse(await self.suppress(event(deals=[deal])))
        self.save.assert_not_called()

    async def test_purchase_metadata_in_cache_does_not_need_extra_request(self):
        orders = {"cached": dict(chat_id="chat", buyer_id="buyer", status="SENT",
                                 date="2026-12-08T10:02:00Z", purchased_at="2026-12-08T10:00:00Z")}
        self.assertTrue(await self.suppress(event(), orders))
        self.account.get_chat.assert_not_called()
        self.assertFalse(await self.suppress(event(chat="other"), orders))

    async def test_live_refund_overrides_cached_paid_status(self):
        orders = {"sale": dict(chat_id="chat", buyer_id="buyer", status="PAID", date="2026-12-08T10:00:00Z")}
        self.assertFalse(await self.suppress(event(deals=[sale(status="ROLLED_BACK")]), orders))

    async def test_missing_purchase_metadata_is_loaded_once_for_invite(self):
        self.account.get_chat.return_value = NS(deals=[sale()])
        self.assertTrue(await self.suppress(event()))
        self.account.get_chat.assert_called_once_with("chat")

    async def test_api_failure_does_not_drop_message(self):
        self.account.get_chat.side_effect = RuntimeError("offline")
        with self.assertLogs("universal.playerok", level="WARNING"):
            self.assertFalse(await self.suppress(event()))
        self.save.assert_not_called()

    async def test_discord_domains_and_embedded_invites(self):
        for text in ("discord.gg/server", "Ссылка https://discord.com/invite/Test-123",
                     "https://www.discordapp.com/invite/Test", "DISCORD.GG/server"):
            self.filter.state.clear()
            self.assertTrue(await self.suppress(event(text, deals=[sale()])))
        for text in ("https://notdiscord.gg/server", "https://example.com/discord.gg/server"):
            self.assertFalse(await self.suppress(event(text, deals=[sale()])))

    def handler(self):
        tree = ast.parse((ROOT / "plbot/playerokbot.py").read_text(encoding="utf-8"))
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PlayerokBot")
        fn = next(node for node in cls.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_on_new_message")
        ns = {"NewMessageEvent": object, "escape": escape,
              "is_bang_command": filters.is_bang_command,
              "log_text": lambda *args: "\n".join(args), "log_new_mess_kb": Mock(),
              "msg_account": Mock(), "msg_user_from_chat": Mock(), "msg_chat": Mock()}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "playerokbot.py", "exec"), ns)
        return ns[fn.name]

    def bot(self):
        return NS(account=self.account, notification_filter=self.filter, cached_orders={},
                  config={"playerok": {"notifications": {"enabled": True, "events": {
                      "new_user_message": True, "new_system_message": True}}}},
                  initialized_users=[], custom_commands={"!test": ["Ответ"]},
                  log_new_message=Mock(), log_to_tg=Mock(), send_message=Mock(),
                  _format_msg_text=Mock(return_value="Ответ"))

    async def test_first_custom_command_runs_but_is_not_forwarded(self):
        bot = self.bot()
        await self.handler()(bot, event("!TEST"))
        bot.log_to_tg.assert_not_called()
        bot.send_message.assert_called_once_with("chat", "Ответ")
        self.assertIn("buyer", bot.initialized_users)

    async def test_link_filter_preserves_following_messages_and_html_text(self):
        bot = self.bot()
        handler = self.handler()
        await handler(bot, event(deals=[sale()]))
        bot.log_to_tg.assert_not_called()
        await handler(bot, event(mid="second", deals=[sale()]))
        bot.log_to_tg.assert_called_once()
        await handler(bot, event("<текст> & ответ"))
        self.assertIn("&lt;текст&gt; &amp; ответ", bot.log_to_tg.call_args.args[0])

    async def test_commands_in_support_and_system_chats_are_not_forwarded(self):
        for chat in ("support", "system"):
            with self.subTest(chat=chat):
                bot = self.bot()
                await self.handler()(bot, event("  !test", chat=chat))
                bot.log_to_tg.assert_not_called()
                bot.send_message.assert_not_called()

    async def test_ordinary_support_and_system_messages_are_still_forwarded(self):
        for chat in ("support", "system"):
            with self.subTest(chat=chat):
                bot = self.bot()
                await self.handler()(bot, event("Уточнение по !test", chat=chat))
                bot.log_to_tg.assert_called_once()
                bot.send_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()
