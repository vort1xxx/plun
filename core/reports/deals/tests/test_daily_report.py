import ast
from concurrent.futures import Future
from copy import copy, deepcopy
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import logging
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]


def extract(path, namespace):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)


ns = dict(date=date, datetime=datetime, time=time, timedelta=timedelta, timezone=timezone,
          copy=copy,
          Decimal=Decimal, InvalidOperation=InvalidOperation, REPORT_TZ=timezone(timedelta(hours=2)),
          MAX_PAGES=1000, REPORT_TIMEOUT=120, logger=logging.getLogger('test'),
          ItemDealDirections=SimpleNamespace(OUT='OUT'),
          clock=SimpleNamespace(sleep=Mock(), monotonic=lambda: 0))
extract("daily_report.py", ns)


def deal(did, created, completed=None, status="PAID", price=100):
    return SimpleNamespace(id=did, created_at=created, completed_at=completed, status=status,
                           item=SimpleNamespace(price=price))


def sale(did='sale', status='PENDING', operation='SELL'):
    return SimpleNamespace(id='tx-' + did, created_at='2026-10-09T12:00:00Z', operation=operation,
                           status=status, props=SimpleNamespace(deal_id=did))


def account_for(transactions, details):
    return SimpleNamespace(get_deals=Mock(side_effect=AssertionError('Full history must not be fetched')),
                           get_deal=Mock(side_effect=lambda did: details[did]),
                           get_transactions=Mock(return_value=SimpleNamespace(transactions=transactions,
                               page_info=SimpleNamespace(has_next_page=False))),
                           profile=SimpleNamespace(balance=SimpleNamespace(frozen=0, pending_income=0)))


class DailyTests(unittest.TestCase):
    def test_requested_daily_report_format(self):
        report = dict(day="2026-11-17", count=4, sales="324", expenses="114", warnings=[])
        self.assertEqual(ns["format_report"](report), (
            "📊 Ежедневный отчёт Playerok за 17.11.2026\n"
            "🕒 Калининград\n\n"
            "Сумма сделок: 324,00 ₽\n"
            "Затраты на платное продвижение: 114,00 ₽"
        ))

    def test_missing_list_dates_are_loaded_from_paid_logs(self):
        detail = deal('sale', None, completed='2026-10-10T12:00:00Z', status='CONFIRMED', price='324.00')
        detail.logs = [SimpleNamespace(event='PAID', created_at='2026-10-08T22:30:00Z'),
                       SimpleNamespace(event='DEAL_CONFIRMED', created_at='2026-10-10T12:00:00Z')]
        account = account_for([sale()], {'sale': detail})
        report = ns['fetch_report'](account, date(2026, 10, 9))
        self.assertEqual((report['count'], report['sales'], report['warnings']), (1, '324.00', []))
        account.get_deal.assert_called_once_with('sale')
        self.assertIsNone(detail.created_at)

    def test_payment_log_precedes_later_transaction_date(self):
        sale = deal('sale', None)
        sale.logs = [SimpleNamespace(event='PAID', created_at='2026-10-09T12:00:00Z')]
        sale.transaction = SimpleNamespace(created_at='2026-10-10T12:00:00Z')
        report = ns['build_report'](date(2026, 10, 9), [sale], [], SimpleNamespace(frozen=0, pending_income=0))
        self.assertEqual(report['sales'], '100')

    def test_no_links_in_either_api_response_uses_day_transactions(self):
        from playerokapi.parser import transaction, item_deal
        payload = dict(operation='SELL', status='PENDING', createdAt='2026-10-09T12:00:00Z')
        tx = transaction(dict(payload, id='tx-1', value='280.50', fee=20))
        promotion = transaction(dict(payload, id='promo', operation='ITEM_PREMIUM_PRIORITY',
                                     status='CONFIRMED', value=10, fee=2))
        refund = transaction(dict(payload, id='refund', status='ROLLED_BACK', value=700))
        next_day = transaction(dict(payload, id='next-day', createdAt='2026-10-09T22:00:00Z', value=900))
        summary = item_deal(dict(id='deal-1', status='SENT', direction='OUT'))
        account = account_for([tx, tx, promotion, refund, next_day], {})
        account.get_deals = Mock(return_value=SimpleNamespace(deals=[summary], page_info=SimpleNamespace(has_next_page=False)))
        report = ns['fetch_report'](account, date(2026, 10, 9))
        self.assertEqual((report['sales'], report['expenses'], report['count']), ('280.50', '12', 1))
        self.assertIn('Сумма сделок: 280,50 ₽ (по операциям Playerok)', ns['format_report'](report))
        account.get_deal.assert_not_called()

    def test_unavailable_deal_details_uses_transaction_amount(self):
        tx = sale()
        tx.value = 80
        account = account_for([tx], {})
        account.get_deal.side_effect = TimeoutError()
        report = ns['fetch_report'](account, date(2026, 10, 9))
        self.assertEqual((report['sales'], report['sales_from_transactions']), ('80', 1))

    def test_missing_transaction_amount_is_not_displayed_as_zero(self):
        tx = sale(did='')
        account = account_for([tx], {})
        account.get_deals = Mock(return_value=SimpleNamespace(deals=[], page_info=SimpleNamespace(has_next_page=False)))
        report = ns['fetch_report'](account, date(2026, 10, 9))
        self.assertIn('Сумма сделок: нет данных о суммах', ns['format_report'](report))

    def test_sale_without_props_is_matched_to_deal_by_transaction_id(self):
        from playerokapi.parser import transaction, item_deal
        tx = transaction(dict(id='tx-1', operation='SELL', status='PENDING',
                              createdAt='2026-10-09T12:00:00Z', value=280, fee=20))
        summary = item_deal(dict(id='deal-1', status='SENT', direction='OUT',
                                transaction=dict(id='tx-1'),
                                item=dict(__typename='MyItemProfile', id='item-1', price=300)))
        old = deal('old', None, price=999)
        old.transaction = SimpleNamespace(id='tx-old')
        account = account_for([tx], {})
        account.get_deals = Mock(side_effect=[
            SimpleNamespace(deals=[old], page_info=SimpleNamespace(has_next_page=True, end_cursor='next')),
            SimpleNamespace(deals=[summary], page_info=SimpleNamespace(has_next_page=False))])
        report = ns['fetch_report'](account, date(2026, 10, 9))
        self.assertEqual((report['sales'], report['count'], report['warnings']), ('300', 1, []))
        account.get_deal.assert_not_called()
        self.assertIsNone(summary.created_at)

    def test_missing_price_in_reverse_match_loads_only_matching_deal(self):
        tx = sale()
        tx.props = SimpleNamespace(deal_id=None)
        summary = deal('sale', None, price=None)
        summary.transaction = SimpleNamespace(id=tx.id)
        account = account_for([tx], {'sale': deal('sale', None, price=324)})
        account.get_deals = Mock(return_value=SimpleNamespace(deals=[summary], page_info=SimpleNamespace(has_next_page=False)))
        self.assertEqual(ns['fetch_report'](account, date(2026, 10, 9))['sales'], '324')
        account.get_deal.assert_called_once_with('sale')

    def test_only_day_sales_are_fetched_once_including_pending(self):
        transactions = [sale(), sale(), sale('failed', status='FAILED'), sale('buy', operation='BUY'),
                        sale('refunded', status='ROLLED_BACK')]
        account = account_for(transactions, {'sale': deal('sale', None, price=324)})
        report = ns['fetch_report'](account, date(2026, 10, 9))
        self.assertEqual(report['sales'], '324')
        account.get_deal.assert_called_once_with('sale')
        account.get_deals.assert_not_called()

    def test_day_without_sales_does_not_fetch_deals(self):
        account = account_for([], {})
        self.assertEqual(ns['fetch_report'](account, date(2026, 10, 9))['sales'], '0')
        account.get_deal.assert_not_called()

    def test_six_metrics_and_confirmation_day(self):
        sales = [deal("a", "2026-10-09T10:00:00Z", "2026-10-09T12:00:00Z", "CONFIRMED", 100),
                 deal("b", "2026-10-09T11:00:00Z", price=200),
                 deal("old", "2026-10-08T10:00:00Z", "2026-10-09T12:00:00Z", "CONFIRMED", 50),
                 deal("refund", "2026-10-09T10:00:00Z", status="ROLLED_BACK", price=999),
                 deal("no-time", None, price=999)]
        transactions = [SimpleNamespace(created_at="2026-10-09T10:00:00Z", operation="ITEM_PREMIUM_PRIORITY", status="CONFIRMED", value=-20),
                        SimpleNamespace(created_at="2026-10-09T10:00:00Z", operation="WITHDRAW", status="CONFIRMED", value=1000),
                        SimpleNamespace(created_at="2026-10-09T10:00:00Z", operation="ITEM_PREMIUM_PRIORITY", status="FAILED", value=999)]
        report = ns["build_report"](date(2026, 10, 9), sales, transactions, SimpleNamespace(frozen=77, pending_income=88))
        self.assertEqual((report["count"], report["sales"], report["confirmed"], report["expenses"], report["profit"], report["frozen"], report["pending"]), (2, "300", "150", "20", "280", "77", "88"))

    def test_local_midnight_boundaries(self):
        self.assertEqual(ns["local_day"]("2026-10-08T22:00:00Z"), date(2026, 10, 9))
        self.assertEqual(ns["local_day"]("2026-10-09T21:59:59Z"), date(2026, 10, 9))
        self.assertEqual(ns["local_day"]("2026-10-09T22:00:00Z"), date(2026, 10, 10))
        self.assertIsNone(ns["local_day"]("2026-10-09"))

    def test_decimal_arithmetic(self):
        report = ns["build_report"](date(2026, 10, 9), [deal("a", "2026-10-09T10:00:00Z", price="0.10"), deal("b", "2026-10-09T10:00:00Z", price="0.20")], [], SimpleNamespace(frozen=0, pending_income=0))
        self.assertEqual(report["sales"], "0.30")

    def test_promotion_fee_is_included(self):
        tx = SimpleNamespace(created_at="2026-10-09T10:00:00Z", operation="ITEM_PREMIUM_PRIORITY", status="CONFIRMED", value=20, fee=2)
        report = ns["build_report"](date(2026, 10, 9), [], [tx], SimpleNamespace(frozen=0, pending_income=0))
        self.assertEqual(report["expenses"], "22")

    def test_missing_amounts_are_warned(self):
        report = ns["build_report"](date(2026, 10, 9), [deal("a", "2026-10-09T10:00:00Z", price=None)], [], SimpleNamespace(frozen=0, pending_income=0))
        self.assertTrue(report["warnings"])
        with self.assertRaises(ValueError):
            ns["build_report"](date(2026, 10, 9), [], [], SimpleNamespace(frozen=None, pending_income=0))

    def test_pagination_deduplicates_and_rejects_incomplete(self):
        fetch = Mock(side_effect=[SimpleNamespace(deals=[SimpleNamespace(id="a")], page_info=SimpleNamespace(has_next_page=True, end_cursor="c")), SimpleNamespace(deals=[SimpleNamespace(id="a"), SimpleNamespace(id="b")], page_info=SimpleNamespace(has_next_page=False))])
        self.assertEqual(len(ns["all_pages"](fetch, "deals")), 2)
        fetch = Mock(return_value=SimpleNamespace(deals=[SimpleNamespace(id="a")], page_info=SimpleNamespace(has_next_page=True, end_cursor="c")))
        with self.assertRaises(ValueError):
            ns["all_pages"](fetch, "deals")

    def test_schedule_is_20_kaliningrad(self):
        scheduler = dict(REPORT_TZ=ns["REPORT_TZ"], timedelta=timedelta, datetime=datetime)
        extract("daily_scheduler.py", scheduler)
        self.assertIsNone(scheduler["due_day"](datetime(2026, 10, 10, 17, 59, tzinfo=timezone.utc)))
        self.assertEqual(scheduler["due_day"](datetime(2026, 10, 10, 18, 0, tzinfo=timezone.utc)), date(2026, 10, 9))

    def test_delivery_receipts_and_pending_send(self):
        state = {"reports": {}, "sent": {}}
        def save(name, value):
            state.clear()
            state.update(deepcopy(value))
        future = Future()
        future.set_result(None)
        active = Event()
        active.set()
        thread_send = Mock(return_value=future)
        scheduler = dict(REPORT_TZ=ns["REPORT_TZ"], timedelta=timedelta, datetime=datetime, ACTIVE=active,
            _report_lock=Lock(), _inflight={}, logger=logging.getLogger("test"),
            MainSettings=SimpleNamespace(get=lambda _: {"telegram": {"bot": {"signed_users": [1]}}}),
            Data=SimpleNamespace(get=lambda _: deepcopy(state), set=save),
            get_playerok_bot=lambda: SimpleNamespace(account="account"),
            get_telegram_bot=lambda: SimpleNamespace(bot=SimpleNamespace(send_message=Mock(return_value="send"))),
            get_telegram_bot_loop=lambda: SimpleNamespace(is_running=lambda: True),
            asyncio=SimpleNamespace(run_coroutine_threadsafe=thread_send),
            fetch_report=Mock(return_value={"day": "2026-10-09"}), format_report=lambda _: "report")
        extract("daily_scheduler.py", scheduler)
        now = datetime(2026, 10, 10, 20, tzinfo=ns["REPORT_TZ"])
        scheduler["deliver_daily"](now)
        scheduler["deliver_daily"](now)
        thread_send.assert_called_once()
        self.assertEqual(state["sent"]["2026-10-09"], ["1"])
        self.assertIn("2026-10-09", state["reports"])
        state["sent"]["2026-10-09"] = []
        pending = Future()
        scheduler["_inflight"][("2026-10-09", "1")] = pending
        scheduler["deliver_daily"](now)
        thread_send.assert_called_once()
        pending.set_result(None)
        scheduler["deliver_daily"](now)
        self.assertEqual(state["sent"]["2026-10-09"], ["1"])


if __name__ == "__main__":
    unittest.main()
