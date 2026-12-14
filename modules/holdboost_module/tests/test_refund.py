import sys
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / "plbot" / "handlers.py"


def load_handlers():
    config = {"playerok": {"log_states": False, "auto_complete_deal": True},
              "holdboost": {"poll_attempts": 1, "poll_seconds": 0},
              "boost_mappings": [{"item_id": "item", "amount": 2}]}
    status = NS(PAID=0, PENDING=1, ROLLED_BACK=5, SENT=2)
    dependencies = {
        "requests": Mock(), "colorama": Mock(),
        "playerokapi.enums": NS(ItemDealStatuses=status),
        "playerokapi.listener.events": Mock(),
        "settings": Mock(), "tgbot.telegrambot": Mock(),
        "hb.data": NS(Data=NS(get=lambda key: {}, set=Mock())),
        "hb.meta": NS(NAME="test_holdboost", PREFIX="HB"),
        "hb.settings": NS(Settings=NS(get=lambda key: config), DATA=[], boost_months=lambda row: 1),
    }
    spec = spec_from_file_location("hb.plbot.handlers", SOURCE)
    handlers = module_from_spec(spec)
    with patch.dict(sys.modules, dependencies):
        spec.loader.exec_module(handlers)
    return handlers


class RefundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.h = load_handlers()
        self.bot = Mock()
        self.bot.account.get_deal.return_value = NS(status=self.h.ItemDealStatuses.PAID)
        self.event = NS(chat=NS(id=1), deal=NS(id="a", item=NS(id="item", name="BOOST"), user=None),
                        message=NS(user=NS(id=2), text="discord.gg/example"))
        self.h.deals["a"] = dict(chat_id=1, status="WAIT_INVITE", amount=2, invite="discord.gg/example")
        self.h.create_holdboost_order = Mock(return_value={"success": True, "data": {"id": "order"}})

    async def test_refund_is_terminal_even_after_duplicate_payment(self):
        await self.h.on_deal_rolled_back(self.bot, self.event)
        self.assertFalse(self.h.set_deal_state("a", status="PROCESSING"))
        await self.h.on_new_deal(self.bot, self.event)
        await self.h.on_new_message(self.bot, self.event)
        self.bot.send_message.assert_not_called()
        self.bot.account.get_deal.assert_not_called()
        self.assertEqual(self.h.deals["a"]["status"], "ROLLED_BACK")
        self.h.data.set.assert_called_once()

    async def test_missed_refund_does_not_consume_new_order(self):
        self.h.deals["b"] = self.h.deals["a"].copy()
        self.bot.account.get_deal.side_effect = [NS(status=5), NS(status=0)]
        with patch.object(self.h, "Thread") as thread:
            await self.h.on_new_message(self.bot, self.event)
            thread.return_value.start.assert_called_once()
            self.assertEqual(thread.call_args.kwargs["args"][1], "b")
        self.assertEqual(self.h.deals["a"]["status"], "ROLLED_BACK")

    async def test_refund_before_prompt(self):
        self.h.deals.clear()
        async def refund(delay):
            await self.h.on_deal_rolled_back(self.bot, self.event)
        with patch.object(self.h.asyncio, "sleep", refund):
            await self.h.on_new_deal(self.bot, self.event)
        self.bot.send_message.assert_not_called()

    async def test_refund_before_post(self):
        self.h.deals["a"]["status"] = "PROCESSING"
        self.bot.send_message.side_effect = lambda *args: self.h.set_deal_state("a", status="ROLLED_BACK")
        self.h.process_confirmed_deal(self.bot, "a")
        self.h.create_holdboost_order.assert_not_called()

    async def test_refund_during_poll(self):
        self.h.deals["a"]["status"] = "PROCESSING"
        def poll(order):
            self.h.set_deal_state("a", status="ROLLED_BACK")
            return {"success": True, "data": {"status": "COMPLETED", "boosts_done": 2}}
        self.h.get_holdboost_order = poll
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_not_called()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertEqual(self.h.deals["a"]["status"], "ROLLED_BACK")

    async def test_paid_order_completes(self):
        self.h.deals["a"]["status"] = "PROCESSING"
        self.h.get_holdboost_order = Mock(return_value={
            "success": True, "data": {"status": "COMPLETED", "boosts_done": 2}})
        self.h.process_confirmed_deal(self.bot, "a")
        self.bot.account.update_deal.assert_called_once()
        self.assertEqual(self.h.deals["a"]["status"], "DONE")
