import ast
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from core.withdrawal_threshold import (
    DEFAULT_THRESHOLD_RUB, MIN_THRESHOLD_RUB, can_auto_withdraw, parse_threshold_rub
)
from settings import CONFIG, restore_config


class ThresholdTests(TestCase):
    def test_strict_boundary(self):
        for value in (0, 1499, 1500):
            self.assertFalse(can_auto_withdraw(value, 1500))
        self.assertTrue(can_auto_withdraw(1500.01, 1500))

    def test_invalid_inputs(self):
        for value in ("0", "499", "500.01", "-800", "1000000000", "abc", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_threshold_rub(value)
        self.assertEqual(parse_threshold_rub(" 1500 "), 1500)

    def test_invalid_balances_fail_closed(self):
        for value in (None, True, "100000", float("inf"), float("nan")):
            self.assertFalse(can_auto_withdraw(value, 500))
        with self.assertRaises(ValueError):
            can_auto_withdraw(1000, -1)

    def test_old_config_keeps_previous_threshold_and_switch(self):
        original = {"playerok": {"auto_withdrawal": {"enabled": False, "interval": 3600}}}
        cfg = restore_config(original, CONFIG.default)["playerok"]["auto_withdrawal"]
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["interval"], 3600)
        self.assertEqual(cfg["threshold_rub"], 1000)

    def test_worker_does_not_issue_transaction_at_or_below_threshold(self):
        for amount in (999, 1000):
            with self.subTest(amount=amount):
                bot, request = self.fake_worker(amount, enabled=True)
                self.assertEqual(request(bot, automatic=True), (False, amount, None))
                bot.account.request_withdrawal.assert_not_called()

    def test_worker_respects_switch_and_only_limits_automatic_mode(self):
        bot, request = self.fake_worker(900, enabled=False)
        self.assertEqual(request(bot, automatic=True), (False, 0, None))
        bot.account.get.assert_not_called()
        self.assertEqual(request(bot), (True, 900, None))
        bot.account.request_withdrawal.assert_called_once()

    def test_worker_above_threshold_uses_existing_amount(self):
        bot, request = self.fake_worker(1250, enabled=True)
        self.assertEqual(request(bot, automatic=True), (True, 1250, None))
        self.assertEqual(bot.account.request_withdrawal.call_args.kwargs["value"], 1250)

    def test_worker_rechecks_switch_and_threshold_after_fetching_balance(self):
        for config_change in ({"enabled": False}, {"threshold_rub": 2000}):
            with self.subTest(config_change=config_change):
                bot, request = self.fake_worker(1250, enabled=True)
                def refresh():
                    bot.config["playerok"]["auto_withdrawal"].update(config_change)
                    return bot.account
                bot.account.get.side_effect = refresh
                self.assertEqual(request(bot, automatic=True), (False, 1250, None))
                bot.account.request_withdrawal.assert_not_called()

    def fake_worker(self, balance, enabled):
        # Load the actual method without creating a live bot or network client.
        source = Path(__file__).parents[2] / "plbot/playerokbot.py"
        tree = ast.parse(source.read_text())
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PlayerokBot")
        method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "request_withdrawal")
        ns = dict(
            DEFAULT_THRESHOLD_RUB=DEFAULT_THRESHOLD_RUB, MIN_THRESHOLD_RUB=MIN_THRESHOLD_RUB, can_auto_withdraw=can_auto_withdraw,
            datetime=datetime, sett=Mock(), logger=Mock(),
            Fore=SimpleNamespace(LIGHTWHITE_EX="", WHITE="", YELLOW="", LIGHTRED_EX=""),
            TransactionProviderIds=SimpleNamespace(SBP="SBP"),
        )
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), ns)
        account = Mock()
        account.get.return_value = account
        account.profile.balance.withdrawable = balance
        bot = SimpleNamespace(account=account, config={"playerok": {
            "auto_withdrawal": {"enabled": enabled, "threshold_rub": 1000, "credentials_type": "sbp",
                                "sbp_phone_number": "mock", "sbp_bank_id": "mock"},
            "notifications": {"enabled": False},
        }})
        ns["sett"].get.side_effect = lambda _name: bot.config
        return bot, ns["request_withdrawal"]
