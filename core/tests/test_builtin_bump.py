"""Checks of the ordinary position mode; no network or paid requests."""
import importlib
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

bot = importlib.import_module("plbot.playerokbot")


class OrdinaryBumpTests(unittest.TestCase):
    def setUp(self):
        self.item = SimpleNamespace(
            id="listing", name="Listing", slug="listing",
            status=bot.ItemStatuses.APPROVED, priority=bot.PriorityTypes.PREMIUM,
            user=SimpleNamespace(id="seller"), sequence=11, priority_position=1,
        )
        self.account = Mock(id="seller")
        self.account.get_item.return_value = self.item
        self.service = SimpleNamespace(
            config={"playerok": {"auto_bump_items": {"cooldown": 600}}},
            account=self.account, get_my_items=Mock(return_value=[self.item]),
            is_bump_item_matched=Mock(return_value=True), bump_lock=RLock(),
            item_positions={}, bumped_items={}, bump_item=Mock(return_value=True),
            _set_last_check_time=Mock(), _do_call_event=Mock(return_value=True),
            _clean_bumped_items=Mock(),
        )

    def check(self):
        with patch.object(bot, "get_current_bump_position", return_value=10), patch.object(bot.time, "sleep"):
            self.assertTrue(bot.PlayerokBot.check_items_positions(self.service)[0])
        self.account.get_items.assert_not_called()

    def test_uses_sequence_and_requires_two_checks_and_cooldown(self):
        self.check()
        self.assertEqual(self.service.item_positions["listing"]["position"], 11)
        self.service.bump_item.assert_not_called()
        self.service._do_call_event.return_value = False
        self.check()
        self.service._do_call_event.assert_called_with("", 600)
        self.service.bump_item.assert_not_called()
        self.service._do_call_event.return_value = True
        self.check()
        self.service.bump_item.assert_called_once_with(self.item, reason="sequence до поднятия: 11")
        self.assertNotIn("listing", self.service.item_positions)

    def test_missing_or_invalid_sequence_is_not_replaced_by_priority_position(self):
        self.check()
        for value in (None, 0, "11", True):
            with self.subTest(value=value):
                self.item.sequence = value
                self.item.priority_position = 999
                self.check()
                self.assertNotIn("listing", self.service.item_positions)
        self.service.bump_item.assert_not_called()

    def test_at_threshold_does_not_bump_and_resets_streak(self):
        self.check()
        self.item.sequence = 10
        self.check()
        self.assertEqual(self.service.item_positions["listing"]["streak"], 0)
        self.service.bump_item.assert_not_called()
