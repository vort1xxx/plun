"""Offline checks; no live bot or paid requests."""
import asyncio
from datetime import datetime
from enum import Enum
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "bumpgroups_offline"
package = ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package


def load(name, path):
    spec = importlib.util.spec_from_file_location(PACKAGE + "." + name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


logic = load("logic", "logic.py")
storage = load("storage", "storage.py")


class Status(Enum):
    APPROVED = 0
    SOLD = 1


class Priority(Enum):
    PREMIUM = 0
    DEFAULT = 1


enums = ModuleType("playerokapi.enums")
enums.ItemStatuses, enums.PriorityTypes = Status, Priority
settings = ModuleType("settings")
settings.Settings = Mock()
with patch.dict(sys.modules, {"playerokapi": ModuleType("playerokapi"), "playerokapi.enums": enums, "settings": settings}):
    worker = load("worker", "worker.py")


def ts(time, day=10):
    return datetime.fromisoformat(f"2026-10-{day:02d}T{time}").replace(tzinfo=logic.LOCAL_TZ).timestamp()


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / 'tests')
        self.addCleanup(self.temp.cleanup)
        override = patch.object(storage, "ROOT", Path(self.temp.name))
        override.start()
        self.addCleanup(override.stop)
        settings.Settings.get.return_value = {}
        worker.ACTIVE.set()
        self.addCleanup(worker.ACTIVE.clear)
        enabled_patch = patch.object(worker, "holdboost_module_enabled", return_value=True)
        enabled_patch.start()
        self.addCleanup(enabled_patch.stop)
        sleep_patch = patch.object(worker.time, "sleep")
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)
        self.group = dict(id="123456789abc", name="Steam", enabled=True,
                          window_start="18:00", window_end="20:00", check_interval_seconds=60,
                          position=5, items=[dict(id="item", name="Game")])
        self.config = dict(enabled=True, groups=[self.group])
        storage.save_config(self.config)
        self.account = Mock(id="seller")
        self.account.get_item.return_value = SimpleNamespace(id="item", name="Game", priority=Priority.PREMIUM,
            user=SimpleNamespace(id="seller"), status=Status.APPROVED, sequence=8, raw_price=100,
            category=SimpleNamespace(id="category"))
        self.account.get_item_priority_statuses.return_value = [SimpleNamespace(id="premium", type=Priority.PREMIUM, price=5)]

    def tick(self, time="18:00:00", day=10):
        worker.tick(self.account, ts(time, day))

    def dedicated(self, *rows, enabled=True):
        return {
            "holdboost": {"api_key": "test-key-not-real", "base_url": "https://api.holdboost.store"},
            "bump_schedule": {
                "enabled": enabled, "window_start": "18:00", "window_end": "20:00",
                "check_interval_seconds": 60, "position": 5,
            },
            "boost_mappings": [
                {"item_id": item, "item_name": item, "amount": amount,
                 "boost_months": term, "guard_bump": True}
                for item, amount, term in rows
            ],
        }

    def dedicated_api(self, balance, stock, price):
        def read(base, key, path):
            if path == "/v1/external/profile":
                self.assertEqual(key, "test-key-not-real")
                return {"apiBalance": balance, "balance": 10000}
            if path == "/v1/external/stock":
                self.assertEqual(key, "test-key-not-real")
                return stock
            if path == "/v1/boosts/prices":
                self.assertIsNone(key)
                if isinstance(price, Exception):
                    raise price
                return price
            self.fail(f"Unexpected endpoint: {path}")
        return patch.object(worker, "holdboost_read", side_effect=read)

    def test_dedicated_runs_without_any_group_or_builtin_schedule(self):
        storage.save_config({"enabled": False, "groups": []})
        cfg = self.dedicated(("item", 7, 1))
        with patch.object(worker, "holdboost_configuration", return_value=cfg), \
                self.dedicated_api(87.5, {"month1": 7}, {"month1": 12.5}) as api:
            self.tick("17:59:59")
            self.account.increase_item_priority_status.assert_not_called()
            self.tick()
            self.assertEqual(api.call_count, 3)
        self.account.increase_item_priority_status.assert_called_once_with("item", "premium")
        self.assertEqual(storage.get_state()["items"]["item"]["group_id"], worker.HOLDBOOST_GROUP_ID)
        self.assertEqual(worker.holdboost_bump_status("item"), "товар поднят")

    def test_enabled_dedicated_schedule_filters_same_item_from_old_group(self):
        cfg = self.dedicated(("item", 7, 1))
        cfg["bump_schedule"]["window_start"] = "19:00"
        with patch.object(worker, "holdboost_configuration", return_value=cfg), \
                self.dedicated_api(90, {"month1": 7}, {"month1": 12}):
            self.tick()
            self.account.get_item.assert_not_called()
            self.tick("19:00:00")
        self.account.increase_item_priority_status.assert_called_once()

    def test_dedicated_can_run_with_ordinary_scheduler_enabled(self):
        cfg = self.dedicated(("item", 7, 1))
        with patch.object(worker, "holdboost_configuration", return_value=cfg), \
                patch.object(worker, "builtin_enabled", return_value=True), \
                self.dedicated_api(90, {"month1": 7}, {"month1": 12}):
            self.assertTrue(worker.holdboost_claims_item("item"))
            self.assertFalse(worker.holdboost_claims_item("other"))
            self.tick()
        self.account.increase_item_priority_status.assert_called_once()

    def test_disabled_schedule_never_promotes_a_newly_selected_item(self):
        storage.save_config({"enabled": False, "groups": []})
        cfg = self.dedicated(("item", 7, 1), enabled=False)
        with patch.object(worker, "holdboost_configuration", return_value=cfg), \
                patch.object(worker, "holdboost_read") as api:
            self.assertFalse(worker.holdboost_claims_item("item"))
            self.tick()
            api.assert_not_called()
        self.account.increase_item_priority_status.assert_not_called()

    def test_disabled_module_cannot_charge_for_a_dedicated_lot(self):
        cfg = self.dedicated(("item", 7, 1))
        with patch.object(worker, "holdboost_configuration", return_value=cfg), \
                patch.object(worker, "holdboost_module_enabled", return_value=False), \
                patch.object(worker, "holdboost_read") as api:
            self.tick()
            api.assert_not_called()
        self.account.increase_item_priority_status.assert_not_called()

    def test_dedicated_uses_only_selected_term_and_fails_closed(self):
        cfg = self.dedicated(("item", 14, 3))
        cases = [
            (10000, {"month1": 999, "month3": 13}, {"month3": 30}, "hb_low_stock"),
            (419.99, {"month3": 14}, {"month3": 30}, "hb_low_balance"),
            (10000, {"month3": 14}, {"month1": 9}, "hb_no_price"),
            (10000, {"month3": 14}, {"month3": "30"}, "hb_no_price"),
            (10000, {"month3": 14}, {"month3": 0}, "hb_no_price"),
            (10000, {"month3": 14}, worker.requests.Timeout(), "hb_no_price"),
        ]
        with patch.object(worker, "holdboost_configuration", return_value=cfg):
            for i, (balance, stock, price, expected) in enumerate(cases):
                with self.subTest(expected=expected), self.dedicated_api(balance, stock, price):
                    self.tick(f"18:0{i}:00")
                    self.assertEqual(storage.get_state()["items"]["item"]["result"], expected)
                    self.account.increase_item_priority_status.assert_not_called()
            with self.dedicated_api(420, {"month3": 14}, {"month3": 30}):
                self.tick("18:06:00")
        self.account.increase_item_priority_status.assert_called_once()

    def test_dedicated_does_not_count_one_balance_for_two_lots(self):
        storage.save_config({"enabled": False, "groups": []})
        cfg = self.dedicated(("item", 7, 1), ("second", 7, 3))
        base = vars(self.account.get_item.return_value)
        self.account.get_item.side_effect = lambda *, id: SimpleNamespace(**{**base, "id": id})
        with patch.object(worker, "holdboost_configuration", return_value=cfg), \
                self.dedicated_api(210, {"month1": 7, "month3": 7}, {"month1": 12, "month3": 30}):
            self.tick()
        self.account.increase_item_priority_status.assert_called_once_with("item", "premium")
        self.assertEqual(storage.get_state()["items"]["second"]["result"], "hb_low_balance")

    def test_dedicated_does_not_count_one_stock_for_two_lots(self):
        storage.save_config({"enabled": False, "groups": []})
        cfg = self.dedicated(("item", 7, 1), ("second", 7, 1))
        base = vars(self.account.get_item.return_value)
        self.account.get_item.side_effect = lambda *, id: SimpleNamespace(**{**base, "id": id})
        with patch.object(worker, "holdboost_configuration", return_value=cfg), \
                self.dedicated_api(1000, {"month1": 13}, {"month1": 12}):
            self.tick()
        self.account.increase_item_priority_status.assert_called_once_with("item", "premium")
        self.assertIn("доступно 6", worker.holdboost_bump_status("second"))

    def test_period_parser(self):
        for text, seconds in (("30 сек", 30), ("30 мин", 1800), ("2 ч", 7200), ("1 д", 86400), ("15", 900)):
            self.assertEqual(logic.parse_period(text), seconds)
        for text in ("0", "-1", "31 д", "1.5 ч"):
            with self.assertRaises(ValueError):
                logic.parse_period(text)

    def test_window_validation(self):
        for value in ("18:00 - 20:00", "22:00–02:00", "00:00 - 24:00"):
            self.assertEqual(len(logic.parse_window(value)), 2)
        for value in ("18:00", "18:00 - 18:00", "25:00 - 20:00", "18:60 - 20:00", "24:00 - 02:00"):
            with self.assertRaises(ValueError):
                logic.parse_window(value)

    def test_first_check_at_window_start_and_interval(self):
        self.tick("17:59:59")
        self.account.get_item.assert_not_called()
        self.tick()
        self.account.increase_item_priority_status.assert_called_once_with("item", "premium")
        self.tick("18:00:59")
        self.account.increase_item_priority_status.assert_called_once()
        self.tick("18:01:00")
        self.assertEqual(self.account.increase_item_priority_status.call_count, 2)

    def setup_boost_group(self):
        self.group["name"] = "Discord BoOsT"
        storage.save_config(self.config)

    def holdboost_responses(self, get, balance=100, month1=20, month3=20):
        profile = Mock(status_code=200)
        # API funds are separate from regular site balance.
        profile.json.return_value = {"success": True, "data": {"apiBalance": balance, "balance": 500}}
        stock = Mock(status_code=200)
        stock.json.return_value = {"month1": month1, "month3": month3}
        get.side_effect = [profile, stock]
        return profile, stock

    def fake_holdboost_settings(self):
        return patch.object(worker, "holdboost_settings", return_value={
            "api_key": "test-key-not-real", "base_url": "https://api.holdboost.store",
        })

    def test_boost_autoraise_checks_api_funds_and_both_terms_at_inclusive_limits(self):
        self.setup_boost_group()
        with self.fake_holdboost_settings(), patch.object(worker.requests, "get") as get:
            self.holdboost_responses(get)
            def raise_after_reads(*args):
                self.assertEqual(get.call_count, 2)
            self.account.increase_item_priority_status.side_effect = raise_after_reads
            self.tick()
        self.assertEqual([call.args[0] for call in get.call_args_list], [
            "https://api.holdboost.store/v1/external/profile",
            "https://api.holdboost.store/v1/external/stock",
        ])
        for call in get.call_args_list:
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertEqual(call.kwargs["headers"]["X-API-Key"], "test-key-not-real")
        self.account.increase_item_priority_status.assert_called_once_with("item", "premium")
        self.assertEqual(storage.get_state()["items"]["item"]["result"], "raised")

    def test_boost_autoraise_skips_each_low_threshold_and_recovers_on_schedule(self):
        self.setup_boost_group()
        with self.fake_holdboost_settings(), patch.object(worker.requests, "get") as get:
            for index, (balance, m1, m3, reason) in enumerate((
                (99.99, 50, 50, "holdboost_balance"),
                (200, 19, 50, "holdboost_stock"),
                (200, 50, 19, "holdboost_stock"),
            )):
                with self.subTest(reason=reason, month1=m1, month3=m3):
                    self.holdboost_responses(get, balance, m1, m3)
                    self.tick(f"18:0{index}:00")
                    info = storage.get_state()["items"]["item"]
                    self.assertEqual(info["result"], reason)
                    self.assertFalse(info.get("uncertain", False))
                    self.account.increase_item_priority_status.assert_not_called()
            self.holdboost_responses(get)
            self.tick("18:03:00")
        self.account.increase_item_priority_status.assert_called_once()

    def test_boost_autoraise_fails_closed_for_invalid_fields_and_http_errors(self):
        self.setup_boost_group()
        with self.fake_holdboost_settings(), patch.object(worker.requests, "get") as get:
            cases = (
                ("missing API balance", lambda p, s: p.json.return_value["data"].pop("apiBalance")),
                ("provider error", lambda p, s: setattr(s, "status_code", 403)),
                ("malformed stock", lambda p, s: s.json.return_value.update(month3=True)),
                ("HTTP redirect", lambda p, s: setattr(p, "status_code", 307)),
                ("broken JSON", lambda p, s: setattr(s.json, "side_effect", ValueError())),
                ("timeout", lambda p, s: setattr(get, "side_effect", worker.requests.Timeout())),
            )
            for index, (label, corrupt) in enumerate(cases):
                with self.subTest(label=label):
                    corrupt(*self.holdboost_responses(get))
                    self.tick(f"18:0{index}:00")
                    self.assertEqual(storage.get_state()["items"]["item"]["result"], "holdboost_unavailable")
            self.account.increase_item_priority_status.assert_not_called()

    def test_missing_holdboost_key_skips_only_automatic_boost_group(self):
        with patch.object(worker, "holdboost_settings", return_value={}) as settings_read, \
                patch.object(worker.requests, "get") as get:
            self.tick()
            settings_read.assert_not_called()
            self.setup_boost_group()
            self.tick("18:01:00")
            self.assertEqual(storage.get_state()["items"]["item"]["result"], "holdboost_no_key")
            self.account.increase_item_priority_status.assert_called_once()
            self.assertEqual(worker.raise_group(self.account, self.group["id"], ts("18:02:00"))["raised"], 1)
            settings_read.assert_called_once()
            get.assert_not_called()


    def test_no_cooldown(self):
        self.config['groups'][0]['cooldown_seconds'] = 86400
        storage.save_config(self.config)
        self.assertNotIn('cooldown_seconds', storage.get_config()['groups'][0])
        self.tick()
        self.tick("18:01:00")
        self.assertEqual(self.account.increase_item_priority_status.call_count, 2)

    def test_outside_window_no_remote_calls(self):
        for time in ("00:00:00", "17:59:59", "20:00:00", "23:00:00"):
            self.tick(time)
        self.account.get_item.assert_not_called()
        self.account.increase_item_priority_status.assert_not_called()

    def test_position_comparison_is_strict(self):
        for position in (1, 5):
            self.account.get_item.return_value.sequence = position
            self.tick("18:00:00" if position == 1 else "18:01:00")
        self.account.increase_item_priority_status.assert_not_called()
        self.account.get_item.return_value.sequence = 6
        self.tick("18:02:00")
        self.account.increase_item_priority_status.assert_called_once()

    def test_unknown_or_invalid_position_is_skipped(self):
        self.account.get_item.return_value.priority_position = 10
        for offset, position in enumerate((None, 0, -1, "8", True)):
            self.account.get_item.return_value.sequence = position
            self.tick(f"18:0{offset}:00")
        self.account.increase_item_priority_status.assert_not_called()

    def test_missing_sequence_does_not_use_priority_or_catalog(self):
        item = self.account.get_item.return_value
        item.sequence = None
        item.priority_position = 999
        self.tick()
        info = storage.get_state()['items']['item']
        self.assertEqual(info['result'], 'unknown_position')
        self.assertIsNone(info['position'])
        self.account.get_items.assert_not_called()
        self.account.get_item_priority_statuses.assert_not_called()
        self.account.increase_item_priority_status.assert_not_called()

    def test_check_compares_sequence_and_does_not_query_catalog(self):
        item = self.account.get_item.return_value
        item.sequence, item.priority_position = 27, 1
        self.tick()
        self.account.get_item.assert_called_once_with(id='item')
        self.account.get_items.assert_not_called()
        self.account.increase_item_priority_status.assert_called_once_with('item', 'premium')
        info = storage.get_state()['items']['item']
        self.assertEqual(info['position'], 27)
        self.assertEqual(info['position_source'], 'api_sequence')

    def test_sequence_is_fetched_again_on_next_scheduled_check(self):
        item = self.account.get_item.return_value
        item.sequence, item.priority_position = 27, 10
        self.tick()
        self.assertEqual(storage.get_state()['items']['item']['position'], 27)
        self.account.increase_item_priority_status.reset_mock()
        item.sequence = 5
        self.tick('18:01:00')
        self.assertEqual(self.account.get_item.call_count, 2)
        self.assertEqual(storage.get_state()['items']['item']['position'], 5)
        self.assertEqual(storage.get_state()['items']['item']['result'], 'position_ok')
        self.account.increase_item_priority_status.assert_not_called()

    def test_mismatched_response_id_never_raises(self):
        self.account.get_item.return_value.id = "different"
        self.tick()
        self.assertEqual(storage.get_state()["items"]["item"]["result"], "not_owned")
        self.account.increase_item_priority_status.assert_not_called()

    def test_remote_check_error_shown_in_state(self):
        self.account.get_item.side_effect = ConnectionError()
        self.tick()
        info = storage.get_state()['items']['item']
        self.assertEqual((info['result'], info['error']), ('check_error', 'ConnectionError'))
        self.account.increase_item_priority_status.assert_not_called()

    def test_runtime_diagnostics(self):
        bot = SimpleNamespace(account=self.account)
        with patch.object(worker, '_thread', SimpleNamespace(is_alive=lambda: True)):
            self.assertIn('работает', worker.runtime_status(bot, ts('18:00:00')))
            self.assertIn('Ожидание', worker.runtime_status(bot, ts('17:00:00')))
            self.config['enabled'] = False
            storage.save_config(self.config)
            self.assertIn('выключен', worker.runtime_status(bot))
            self.config.update(enabled=True, groups=[])
            storage.save_config(self.config)
            self.assertIn('Групп нет', worker.runtime_status(bot))

    def test_new_zero_threshold_rejected(self):
        self.group['position'] = 0
        with self.assertRaises(ValueError):
            storage.save_config(self.config)

    def test_overnight_window(self):
        self.group.update(window_start="22:00", window_end="02:00")
        storage.save_config(self.config)
        self.tick("21:59:59")
        self.account.get_item.assert_not_called()
        self.tick("22:00:00")
        self.tick("01:00:00", day=11)
        self.tick("02:00:00", day=11)
        self.assertEqual(self.account.increase_item_priority_status.call_count, 2)
        self.assertEqual(logic.active_window(ts("01:00:00", 11), self.group)[0], ts("22:00:00"))

    def test_full_day_window(self):
        self.group.update(window_start="00:00", window_end="24:00")
        storage.save_config(self.config)
        self.tick("00:00:00")
        self.tick("23:59:59")
        self.assertEqual(self.account.increase_item_priority_status.call_count, 2)

    def test_weekday_windows_override_default_and_skip_disabled_days(self):
        # 10 October is Saturday; Sunday and Monday keep separate settings.
        self.group["weekday_windows"] = {"5": "13:00 - 14:00", "6": None}
        storage.save_config(self.config)
        self.tick("18:00:00", 10)
        self.tick("13:59:59", 11)
        self.account.get_item.assert_not_called()
        self.tick("13:00:00", 10)
        self.account.increase_item_priority_status.assert_called_once()
        self.assertEqual(storage.get_state()["items"]["item"]["next_at"], ts("13:01:00", 10))
        self.tick("14:00:00", 10)
        self.tick("18:00:00", 11)
        self.tick("17:59:59", 12)
        self.account.increase_item_priority_status.assert_called_once()
        self.assertEqual(logic.next_check(ts("14:00:00", 10), self.group), ts("18:00:00", 12))
        self.tick("18:00:00", 12)
        self.assertEqual(self.account.increase_item_priority_status.call_count, 2)

    def test_overnight_window_belongs_to_starting_day_and_next_window_takes_over(self):
        week = {"5": "22:00 - 03:00", "6": None}
        self.group["weekday_windows"] = week
        self.assertEqual(logic.active_window(ts("01:00:00", 11), self.group),
                         (ts("22:00:00", 10), ts("03:00:00", 11)))
        self.assertIsNone(logic.active_window(ts("03:00:00", 11), self.group))
        week["6"] = "01:00 - 02:00"
        old = (ts("22:00:00", 10), ts("01:00:00", 11))
        self.assertEqual(logic.active_window(ts("23:00:00", 10), self.group), old)
        self.assertEqual(logic.active_window(ts("00:50:00", 11), self.group), old)
        self.assertEqual(logic.active_window(ts("01:00:00", 11), self.group),
                         (ts("01:00:00", 11), ts("02:00:00", 11)))
        self.assertIsNone(logic.active_window(ts("02:00:00", 11), self.group))

    def test_weekday_config_roundtrip_and_all_days_off(self):
        week = dict.fromkeys(logic.WEEKDAY_KEYS)
        self.group["weekday_windows"] = week
        storage.save_config(self.config)
        restored = storage.get_config()["groups"][0]
        self.assertEqual(restored["weekday_windows"], week)
        self.assertIsNone(logic.next_check(ts("00:00:00"), restored))
        self.tick()
        self.account.get_item.assert_not_called()
        self.assertEqual(worker.raise_group(self.account, self.group["id"], ts("18:00:00"))["raised"], 1)
        self.assertIsNone(storage.get_state()["items"]["item"]["next_at"])
        for bad in ({"7": None}, {"0": True}, {"0": "00:00 - 00:00"}, None, []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                logic.validate_config({"groups": [dict(self.group, weekday_windows=bad)]})

    def test_only_enabled_day_is_found_in_the_following_week(self):
        self.group["weekday_windows"] = dict.fromkeys(logic.WEEKDAY_KEYS)
        self.group["weekday_windows"]["5"] = "13:00 - 14:00"
        self.assertEqual(logic.next_check(ts("14:00:00", 10), self.group), ts("13:00:00", 17))

    def test_editing_another_day_does_not_trigger_extra_paid_raise(self):
        self.tick()
        self.group["weekday_windows"] = {"6": "13:00 - 15:00"}
        storage.save_config(self.config)
        self.tick("18:00:10")
        self.account.increase_item_priority_status.assert_called_once()
        self.tick("18:01:00")
        self.assertEqual(self.account.increase_item_priority_status.call_count, 2)


    def test_next_window_starts_without_waiting_interval(self):
        self.group['check_interval_seconds'] = 7200
        storage.save_config(self.config)
        self.tick("19:59:50")
        self.assertEqual(storage.get_state()['items']['item']['next_at'], ts("18:00:00", 11))
        self.tick("18:00:00", 11)
        self.assertEqual(self.account.increase_item_priority_status.call_count, 2)

    def test_window_can_close_during_remote_call(self):
        clock = [ts("19:59:59")]
        def get_statuses(*args):
            clock[0] = ts("20:00:00")
            return [SimpleNamespace(id="premium", type=Priority.PREMIUM, price=5)]
        self.account.get_item_priority_statuses.side_effect = get_statuses
        with patch.object(worker.time, "time", side_effect=lambda: clock[0]):
            worker.tick(self.account)
        self.account.increase_item_priority_status.assert_not_called()
        self.assertEqual(storage.get_state()['items']['item']['result'], 'outside_window')

    def test_long_interval_still_starts_next_daily_window(self):
        self.group['check_interval_seconds'] = 7 * 86400
        storage.save_config(self.config)
        self.tick()
        self.assertEqual(storage.get_state()['items']['item']['next_at'], ts('18:00:00', 11))
        self.tick('18:00:00', 11)
        self.assertEqual(self.account.increase_item_priority_status.call_count, 2)

    def test_sold_or_foreign_item_is_skipped(self):
        self.account.get_item.return_value.status = Status.SOLD
        self.tick()
        self.account.get_item.return_value.status = Status.APPROVED
        self.account.get_item.return_value.user.id = "other"
        self.tick("18:01:00")
        self.account.increase_item_priority_status.assert_not_called()

    def test_uncertain_mutation_blocks_future_purchases(self):
        self.account.increase_item_priority_status.side_effect = TimeoutError()
        self.tick()
        self.tick("18:01:00")
        self.tick("18:00:00", 11)
        self.account.increase_item_priority_status.assert_called_once()
        self.assertTrue(storage.get_state()['items']['item']['uncertain'])

    def test_disk_failure_prevents_purchase(self):
        with patch.object(worker, 'save_state', side_effect=OSError("disk full")):
            self.tick()
        self.account.increase_item_priority_status.assert_not_called()

    def test_disabled_and_builtin_enabled_do_not_run(self):
        worker.ACTIVE.clear()
        self.tick()
        worker.ACTIVE.set()
        settings.Settings.get.return_value = {'playerok': {'auto_bump_items': {'enabled': True}}}
        self.tick()
        self.account.get_item.assert_not_called()

    def test_pause_during_remote_read_prevents_paid_request(self):
        self.account.get_item_priority_statuses.side_effect = lambda *args: (worker.ACTIVE.clear() or [SimpleNamespace(id="premium", type=Priority.PREMIUM, price=5)])
        self.tick()
        self.account.increase_item_priority_status.assert_not_called()

    def test_settings_change_during_read_prevents_purchase(self):
        def edit(*args):
            self.group['position'] = 20
            storage.save_config(self.config)
            return [SimpleNamespace(id="premium", type=Priority.PREMIUM, price=5)]
        self.account.get_item_priority_statuses.side_effect = edit
        self.tick()
        self.account.increase_item_priority_status.assert_not_called()

    def test_independent_group_windows_and_intervals(self):
        self.config['groups'].append(dict(self.group, id='abcdef123456', window_start='19:00', window_end='21:00', check_interval_seconds=120, items=[dict(id='second', name='Other')]))
        storage.save_config(self.config)
        self.tick()
        self.assertNotIn('second', storage.get_state()['items'])
        self.tick('19:00:00')
        self.assertEqual(storage.get_state()['items']['item']['next_at'], ts('19:01:00'))
        self.assertEqual(storage.get_state()['items']['second']['next_at'], ts('19:02:00'))

    def test_restart_does_not_repeat_or_catch_up_missed_checks(self):
        self.tick()
        self.tick('18:00:01')
        self.tick('19:00:00')
        self.assertEqual(self.account.increase_item_priority_status.call_count, 2)
        self.assertEqual(storage.get_state()['items']['item']['next_at'], ts('19:01:00'))

    def test_corrupt_state_not_overwritten(self):
        path = Path(self.temp.name) / 'bot_data' / 'autobump_groups' / 'state.json'
        path.parent.mkdir(parents=True)
        path.write_text('broken')
        self.tick()
        self.account.increase_item_priority_status.assert_not_called()
        self.assertEqual(path.read_text(), 'broken')

    def test_duplicate_item_across_groups_rejected(self):
        self.config['groups'].append(dict(self.group, id='abcdef123456'))
        with self.assertRaises(ValueError):
            storage.save_config(self.config)

    def test_default_priority_skipped_like_core_bot(self):
        self.account.get_item.return_value.priority = Priority.DEFAULT
        self.tick()
        self.account.increase_item_priority_status.assert_not_called()

    def test_plugin_settings_migrate_once(self):
        import json
        target = storage.ROOT / 'bot_settings/autobump_groups.json'
        target.unlink()
        legacy = storage.ROOT / 'modules/autobump_groups/module_settings/config.json'
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps(self.config), encoding='utf-8-sig')
        self.assertEqual(storage.get_config(), self.config)
        storage.save_config(dict(enabled=False, groups=[]))
        self.assertEqual(storage.get_config(), dict(enabled=False, groups=[]))
        self.assertEqual(json.loads(legacy.read_text(encoding='utf-8-sig')), self.config)

    def test_uncertain_payment_state_survives_migration(self):
        import json
        legacy = storage.ROOT / 'modules/autobump_groups/module_data/state.json'
        legacy.parent.mkdir(parents=True)
        state = {'items': {'item': {'uncertain': True, 'result': 'uncertain'}}}
        legacy.write_text(json.dumps(state), encoding='utf-8')
        self.assertEqual(storage.get_state(), state)
        self.tick()
        self.account.increase_item_priority_status.assert_not_called()

    def test_builtin_lifecycle_activates_scheduler(self):
        lifecycle = load('lifecycle', '__init__.py')
        lifecycle.__package__ = PACKAGE
        lifecycle.__spec__ = None
        worker.ACTIVE.clear()
        bot = SimpleNamespace(account=self.account)
        with patch.object(worker, 'start') as start, patch.dict(sys.modules, {PACKAGE + '.worker': worker}):
            asyncio.run(lifecycle.on_playerok_init(bot))
        self.assertTrue(worker.ACTIVE.is_set())
        start.assert_called_once_with(bot)

    def test_builtin_hooks_registered_once(self):
        lifecycle = load('lifecycle', '__init__.py')
        lifecycle.__package__ = PACKAGE
        lifecycle.__spec__ = None
        handler, configure = Mock(), Mock()
        overrides = {'core.handlers': SimpleNamespace(add_bot_event_handler=handler),
                     PACKAGE + '.module_logging': SimpleNamespace(configure_logging=configure)}
        with patch.dict(sys.modules, overrides):
            lifecycle.register()
            lifecycle.register()
        configure.assert_called_once()
        handler.assert_called_once_with('ON_PLAYEROK_BOT_INIT', lifecycle.on_playerok_init)

    def test_first_premium_or_paid_offer_used_without_price_limit(self):
        self.account.get_item_priority_statuses.return_value = [SimpleNamespace(id='paid', type=Priority.DEFAULT, price=100), SimpleNamespace(id='cheap', type=Priority.PREMIUM, price=2)]
        self.tick()
        self.account.increase_item_priority_status.assert_called_once_with('item', 'paid')

    def test_legacy_config_migration_removes_old_options(self):
        old = dict(self.group, interval_seconds=300, position=0, max_price='1', notify=True, mode='links', included=[], excluded=[], cooldown_seconds=60)
        old.pop('check_interval_seconds')
        old.pop('window_start')
        old.pop('window_end')
        migrated = logic.validate_config(dict(enabled=True, groups=[old]))['groups'][0]
        self.assertEqual((migrated['window_start'], migrated['window_end']), ('18:00', '20:00'))
        self.assertEqual(migrated['check_interval_seconds'], 300)
        self.assertEqual(migrated['position'], 1)
        for key in ('mode', 'included', 'excluded', 'notify', 'max_price', 'interval_seconds', 'cooldown_seconds'):
            self.assertNotIn(key, migrated)
        old['mode'] = 'all'
        self.assertFalse(logic.validate_config(dict(enabled=True, groups=[old]))['groups'][0]['enabled'])

    def test_menu_edits_time_and_frequency_and_uses_two_columns(self):
        class Filter:
            def __getattr__(self, name): return self
            def __eq__(self, value): return self
            def startswith(self, value): return self
        class Router:
            def __init__(self): self.handlers = []
            def message(self, *filters):
                def register(function):
                    self.handlers.append(function)
                    return function
                return register
            callback_query = message
        def module(name, **values):
            value = ModuleType(name)
            value.__dict__.update(values)
            return value
        async def finish_in_current_menu(progress, render, note):
            return await render(progress)
        overrides = {
            PACKAGE + '.worker': worker,
            'aiogram': module('aiogram', F=Filter(), Router=Router, types=SimpleNamespace(Message=object, CallbackQuery=object)),
            'aiogram.exceptions': module('aiogram.exceptions', TelegramAPIError=type('TelegramAPIError', (Exception,), {})),
            'aiogram.filters': module('aiogram.filters', Command=lambda name: name),
            'aiogram.fsm.context': module('aiogram.fsm.context', FSMContext=object),
            'aiogram.fsm.state': module('aiogram.fsm.state', State=object, StatesGroup=object),
            'aiogram.types': module('aiogram.types', BufferedInputFile=Mock(), InlineKeyboardButton=SimpleNamespace, InlineKeyboardMarkup=SimpleNamespace),
            'settings': settings,
            'tgbot': module('tgbot', callback_datas=SimpleNamespace(MenuNavigation=lambda **kw: SimpleNamespace(pack=lambda: 'menu:' + kw['to']))),
            'tgbot.helpful': module('tgbot.helpful', do_auth=AsyncMock()),
            'tgbot.menu_navigation': module('tgbot.menu_navigation', render_after_background_work=finish_in_current_menu),
            'plbot.playerokbot': module('plbot.playerokbot', get_playerok_bot=Mock()),
        }
        with patch.dict(sys.modules, overrides):
            menu = load('menu', 'menu.py')
            registered = {function.__name__ for function in menu.router.handlers}
            self.assertIn('manual_raise', registered)
            self.assertFalse({'mode_prompt', 'set_mode', 'notify_toggle'} & registered)
            settings.Settings.get.return_value = {'telegram': {'bot': {'signed_users': ['admin']}}}
            message = SimpleNamespace(text='22:00 - 02:00', from_user=SimpleNamespace(id='admin'), answer=AsyncMock())
            state = SimpleNamespace(get_data=AsyncMock(return_value=dict(gid=self.group['id'], field='window')), clear=AsyncMock())
            asyncio.run(menu.edit_value(message, state))
            group = storage.get_config()['groups'][0]
            self.assertEqual((group['window_start'], group['window_end']), ('22:00', '02:00'))
            message.text = '30 сек'
            state.get_data.return_value['field'] = 'check_interval_seconds'
            asyncio.run(menu.edit_value(message, state))
            self.assertEqual(storage.get_config()['groups'][0]['check_interval_seconds'], 30)
            rows = message.answer.call_args.kwargs['reply_markup'].inline_keyboard
            self.assertTrue(all(len(row) == 2 for row in rows[:-1]))
            for button in [b for row in rows for b in row]:
                self.assertLessEqual(len(button.callback_data.encode()), 64)
                self.assertFalse(any(key in button.callback_data for key in ('max_price', 'included', 'excluded', 'notify', 'mode', 'cooldown')))
            self.account.increase_item_priority_status.assert_not_called()

            callback = SimpleNamespace(
                data=f"bg:items:{self.group['id']}:0", from_user=SimpleNamespace(id='admin'),
                answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
            menu.get_playerok_bot.return_value = None
            for source, position, expected in (
                ('priority_position', 10, '—'), ('seller_listing', 1, '—'),
                ('sequence', 145, '—'),
                ('catalog', 145, '—'), ('api_sequence', 145, '145'),
            ):
                worker.record('item', position=position, position_source=source)
                asyncio.run(menu.items(callback))
                self.assertIn(f'позиция по API (sequence): {expected}\n', callback.message.answer.call_args.args[0])

            async def check_positions_from_menu():
                self.account.get_item.return_value.sequence = 275
                self.account.get_items.reset_mock()
                awaitable = []
                real_create = asyncio.create_task
                def collect_task(coro):
                    t = real_create(coro)
                    awaitable.append(t)
                    return t
                worker.record('item', position=27, position_source='sequence', result='position_ok', next_at=12345)
                before = storage.get_state()
                callback.message.answer.reset_mock()
                callback.message.answer.return_value = callback.message
                menu.get_playerok_bot.return_value = SimpleNamespace(account=self.account)
                callback.data = f'bg:items:{self.group["id"]}:0'
                with patch.object(menu.asyncio, "create_task", side_effect=collect_task):
                    await menu.items(callback)
                    self.assertIn("Проверяю позиции", callback.message.answer.call_args.args[0])
                    await asyncio.gather(*awaitable)
                self.assertIn("позиция по API (sequence): 275", callback.message.answer.call_args.args[0])
                self.account.get_items.assert_not_called()
                self.account.get_item.return_value.sequence = None
                menu._position_cache.clear()
                callback.data = f'bg:refreshpos:{self.group["id"]}:0'
                with patch.object(menu.asyncio, "create_task", side_effect=collect_task):
                    await menu.items(callback)
                    await asyncio.gather(*awaitable)
                self.assertIn("позиция по API (sequence): —", callback.message.answer.call_args.args[0])
                self.assertIn("API Playerok не вернул", callback.message.answer.call_args.args[0])
                self.assertEqual(storage.get_state(), before)
                self.account.increase_item_priority_status.assert_not_called()
                self.assertIn(f'bg:refreshpos:{self.group["id"]}:0', [
                    b.callback_data for row in callback.message.answer.call_args.kwargs['reply_markup'].inline_keyboard for b in row
                ])
            asyncio.run(check_positions_from_menu())

            asyncio.run(menu.show_main(callback.message))
            rows = callback.message.answer.call_args.kwargs['reply_markup'].inline_keyboard
            self.assertEqual([b.callback_data for row in rows for b in row], [
                'bg:toggle', 'bg:groups:0', 'bg:settings', 'menu:default',
            ])
            with patch.object(menu, 'runtime_status', return_value='Планировщик на паузе'), \
                    patch.object(menu, 'builtin_enabled', return_value=True):
                asyncio.run(menu.settings_menu(callback, state))
            rows = callback.message.answer.call_args.kwargs['reply_markup'].inline_keyboard
            self.assertNotIn('menu:bump', [b.callback_data for row in rows for b in row])
            self.assertIn('отключите обычное автоподнятие', callback.message.answer.call_args.args[0])

            # Day buttons support an independent window, off, and returning to the group default.
            state.set_state = AsyncMock()
            state.update_data = AsyncMock()
            callback.data = f'bg:days:{self.group["id"]}'
            asyncio.run(menu.weekdays_menu(callback, state))
            keyboard = callback.message.answer.call_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(len([b for row in keyboard for b in row if b.callback_data.startswith("bg:day:")]), 7)
            callback.data = f'bg:day:{self.group["id"]}:1'
            asyncio.run(menu.weekday_prompt(callback, state))
            values = state.update_data.call_args.kwargs
            self.assertEqual(values["day"], "1")
            state.get_data.return_value = values
            message.text = "19:00 - 22:00"
            asyncio.run(menu.edit_value(message, state))
            self.assertEqual(storage.get_config()["groups"][0]["weekday_windows"], {"1": message.text})
            self.assertIn("Вторник: 19:00–22:00", message.answer.call_args.args[0])
            callback.data = f'bg:dayset:{self.group["id"]}:3:off'
            # Tap a real weekday button action even when Telegram refuses to
            # acknowledge the callback. Saving and rendering must still finish.
            callback.answer.side_effect = overrides["aiogram.exceptions"].TelegramAPIError("query is too old")
            asyncio.run(menu.weekday_mode(callback, state))
            overrides_after = storage.get_config()["groups"][0]["weekday_windows"]
            self.assertEqual(overrides_after, {"1": message.text, "3": None})
            self.assertIn("Четверг: выключено", callback.message.answer.call_args.args[0])
            self.assertIn("⏸ Четверг", [button.text for row in
                callback.message.answer.call_args.kwargs["reply_markup"].inline_keyboard for button in row])
            callback.answer.side_effect = None
            callback.data = f'bg:dayset:{self.group["id"]}:3:default'
            asyncio.run(menu.weekday_mode(callback, state))
            self.assertEqual(storage.get_config()["groups"][0]["weekday_windows"], {"1": message.text})
            callback.data = f'bg:dayset:{self.group["id"]}:1:default'
            asyncio.run(menu.weekday_mode(callback, state))
            self.assertNotIn("weekday_windows", storage.get_config()["groups"][0])
            self.assertIn("Вторник: 22:00–02:00 (общее)", callback.message.answer.call_args.args[0])

            # Input screens and cancellation must stay in the same menu lifecycle.
            state.clear.reset_mock()
            state.set_state = AsyncMock()
            state.update_data = AsyncMock()
            callback.data = 'bg:create'
            asyncio.run(menu.create(callback, state))
            rows = callback.message.answer.call_args.kwargs['reply_markup'].inline_keyboard
            self.assertEqual(rows[0][0].callback_data, 'bg:groups:0')
            callback.data = 'bg:groups:0'
            asyncio.run(menu.groups(callback, state))
            rows = callback.message.answer.call_args.kwargs['reply_markup'].inline_keyboard
            self.assertIn('bg:create', [b.callback_data for row in rows for b in row])
            self.assertEqual(state.clear.await_count, 2)

            callback.data = f'bg:raise:{self.group["id"]}'
            callback.message.answer.reset_mock()
            callback.message.answer.return_value = callback.message
            totals = dict(raised=1, skipped=0, errors=0, uncertain=0)
            async def start_and_finish_raise():
                await menu.manual_raise(callback, state)
                self.assertEqual(callback.message.answer.await_count, 1)
                await menu._manual_running[self.group['id']]
            with patch.object(menu, 'raise_group', return_value=totals):
                asyncio.run(start_and_finish_raise())
            self.assertEqual(callback.message.answer.await_count, 2)
            self.assertIn('Поднято: 1', callback.message.answer.call_args.args[0])
            self.assertTrue(all('reply_markup' in call.kwargs for call in callback.message.answer.call_args_list))


    def test_manual_raise_ignores_pause_window_position_and_deadline(self):
        self.group['enabled'] = False
        self.config['enabled'] = False
        storage.save_config(self.config)
        worker.record('item', next_at=ts('18:00:00', 11))
        result = worker.raise_group(self.account, self.group['id'], ts('12:00:00'))
        self.account.increase_item_priority_status.assert_called_once()
        self.assertEqual(result, dict(raised=1, skipped=0, errors=0, uncertain=0))
        self.assertFalse(storage.get_config()['enabled'])
        self.assertFalse(storage.get_config()['groups'][0]['enabled'])

    def test_manual_raise_can_buy_priority_for_ordinary_item(self):
        self.account.get_item.return_value.priority = Priority.DEFAULT
        result = worker.raise_group(self.account, self.group['id'], ts('12:00:00'))
        self.assertEqual(result['raised'], 1)

    def test_manual_raise_respects_uncertain_payment(self):
        worker.record('item', uncertain=True, result='uncertain')
        result = worker.raise_group(self.account, self.group['id'], ts('12:00:00'))
        self.assertEqual(result['uncertain'], 1)
        self.account.get_item.assert_not_called()
        self.account.increase_item_priority_status.assert_not_called()

    def test_manual_raise_does_not_race_scheduler(self):
        worker._tick_lock.acquire()
        try:
            with self.assertRaises(ValueError):
                worker.raise_group(self.account, self.group['id'])
        finally:
            worker._tick_lock.release()
        self.account.increase_item_priority_status.assert_not_called()

    def test_manual_batch_reports_skips_and_continues_after_read_error(self):
        self.group['items'] += [dict(id='second', name='Second'), dict(id='third', name='Third')]
        storage.save_config(self.config)
        first = self.account.get_item.return_value
        second = SimpleNamespace(**(vars(first) | {"id": "second", "status": Status.SOLD}))
        third = SimpleNamespace(**(vars(first) | {"id": "third"}))
        self.account.get_item.side_effect = [ConnectionError(), second, third]
        result = worker.raise_group(self.account, self.group['id'], ts('12:00:00'))
        self.assertEqual(result, dict(raised=1, skipped=1, errors=1, uncertain=0))
        self.account.increase_item_priority_status.assert_called_once_with('third', 'premium')

    def test_manual_raise_timeout_is_not_retried(self):
        self.account.increase_item_priority_status.side_effect = TimeoutError()
        for _ in range(2):
            result = worker.raise_group(self.account, self.group['id'], ts('12:00:00'))
            self.assertEqual(result['uncertain'], 1)
        self.account.increase_item_priority_status.assert_called_once()

    def test_manual_raise_blocked_when_module_unloaded_or_builtin_enabled(self):
        worker.ACTIVE.clear()
        with self.assertRaises(ValueError):
            worker.raise_group(self.account, self.group['id'])
        worker.ACTIVE.set()
        settings.Settings.get.return_value = {'playerok': {'auto_bump_items': {'enabled': True}}}
        with self.assertRaises(ValueError):
            worker.raise_group(self.account, self.group['id'])
        self.account.get_item.assert_not_called()


if __name__ == '__main__':
    unittest.main()
