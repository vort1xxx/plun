from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from copy import copy
import logging
import time as clock

from playerokapi.enums import ItemDealDirections

logger = logging.getLogger("dealsreport.daily")
REPORT_TZ = timezone(timedelta(hours=2), "Kaliningrad")
MAX_PAGES = 1000
REPORT_TIMEOUT = 120


def as_datetime(value):
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str) and ("T" in value or " " in value):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(REPORT_TZ)


def local_day(value):
    parsed = as_datetime(value)
    return parsed.date() if parsed else None


def amount(value):
    if value is None or isinstance(value, bool):
        raise ValueError("Сумма отсутствует")
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError("Некорректная сумма")
        return result
    except InvalidOperation:
        raise ValueError("Некорректная сумма") from None


def enum_name(value):
    return getattr(value, "name", str(value or ""))


def purchase_datetime(deal):
    created = as_datetime(getattr(deal, "created_at", None))
    if created:
        return created
    paid_dates = [as_datetime(getattr(entry, "created_at", None))
                  for entry in (getattr(deal, "logs", None) or [])
                  if enum_name(getattr(entry, "event", None)) == "PAID"]
    paid_dates = [value for value in paid_dates if value is not None]
    if paid_dates:
        return min(paid_dates)
    return as_datetime(getattr(getattr(deal, "transaction", None), "created_at", None))


def all_pages(fetch, field, deadline=None, **kwargs):
    records, seen_ids, seen_cursors = [], set(), set()
    cursor = None
    for _ in range(MAX_PAGES):
        if deadline is not None and clock.monotonic() >= deadline:
            raise TimeoutError("Превышено время сбора отчёта")
        page = fetch(count=24, after_cursor=cursor, **kwargs)
        rows = getattr(page, field, None)
        if not isinstance(rows, list):
            raise ValueError("API не вернул список записей")
        for row in rows:
            rid = str(getattr(row, "id", "") or "")
            if not rid:
                raise ValueError("API не вернул ID записи")
            if rid not in seen_ids:
                records.append(row)
                seen_ids.add(rid)
        info = getattr(page, "page_info", None)
        if info is None:
            if rows:
                raise ValueError("API не вернул информацию о страницах")
            return records
        if not info.has_next_page:
            return records
        cursor = info.end_cursor
        if not cursor or cursor in seen_cursors:
            raise ValueError("API не вернул новый курсор; история неполная")
        seen_cursors.add(cursor)
        clock.sleep(0.2)
    raise ValueError("Превышен лимит страниц; история неполная")


def build_report(day, deals, transactions, balance, captured_at=None, *, unlinked_sales=()):
    count = 0
    sales = confirmed = expenses = Decimal("0")
    missing_sales = missing_expenses = missing_sale_dates = 0
    sales_from_transactions = 0
    for deal in deals:
        status = enum_name(getattr(deal, "status", None))
        if status == "ROLLED_BACK":
            continue
        purchased = purchase_datetime(deal)
        created = purchased.date() if purchased else None
        completed = local_day(getattr(deal, "completed_at", None))
        is_confirmed = status in {"CONFIRMED", "CONFIRMED_AUTOMATICALLY"}
        try:
            price = amount(getattr(getattr(deal, "item", None), "price", None))
        except ValueError:
            price = None

        if created == day:
            count += 1
            if price is None:
                missing_sales += 1
            else:
                sales += price
        elif created is None:
            missing_sale_dates += 1

        if is_confirmed and completed == day and price is not None:
            confirmed += price
    for transaction in unlinked_sales:
        count += 1
        try:
            sales += amount(getattr(transaction, "value", None))
        except ValueError:
            missing_sales += 1
        else:
            sales_from_transactions += 1
    for transaction in transactions:
        if local_day(getattr(transaction, "created_at", None)) != day:
            continue
        if enum_name(getattr(transaction, "operation", None)) not in {"ITEM_PREMIUM_PRIORITY", "ITEM_DEFAULT_PRIORITY"}:
            continue
        if enum_name(getattr(transaction, "status", None)) != "CONFIRMED":
            continue
        try:
            cost = abs(amount(getattr(transaction, "value", None)))
            fee = amount(getattr(transaction, "fee", 0) or 0)
            expenses += cost + abs(fee)
        except ValueError:
            missing_expenses += 1
    frozen = amount(getattr(balance, "frozen", None))
    pending = amount(getattr(balance, "pending_income", None))
    warnings = []
    if missing_sales or missing_expenses:
        warnings.append(f"Не переданы суммы: сделок — {missing_sales}, продвижений — {missing_expenses}. Суммы неполные.")
    if missing_sale_dates:
        warnings.append(f"У {missing_sale_dates} сделок не передана дата покупки; они не включены в отчёт.")
    return dict(day=day.isoformat(), count=count, sales=str(sales), confirmed=str(confirmed),
                frozen=str(frozen), pending=str(pending), expenses=str(expenses), profit=str(sales - expenses),
                sales_from_transactions=sales_from_transactions, missing_sales=missing_sales,
                captured_at=(captured_at or datetime.now(REPORT_TZ)).isoformat(), warnings=warnings)


def fetch_report(account, day):
    deadline = clock.monotonic() + REPORT_TIMEOUT
    start = datetime.combine(day, time.min, REPORT_TZ).astimezone(timezone.utc).replace(tzinfo=None)
    end = datetime.combine(day + timedelta(days=1), time.min, REPORT_TZ).astimezone(timezone.utc).replace(tzinfo=None)
    transactions = all_pages(account.get_transactions, "transactions", deadline=deadline, from_date=start, to_date=end)
    logger.info("Отчёт за %s: загружено операций за день=%s", day, len(transactions))
    sales = [transaction for transaction in transactions
             if enum_name(getattr(transaction, "operation", None)) == "SELL"
             and enum_name(getattr(transaction, "status", None)) in {"PENDING", "PROCESSING", "CONFIRMED"}
             and local_day(getattr(transaction, "created_at", None)) == day]
    transaction_deals = {}
    if any(not getattr(getattr(transaction, "props", None), "deal_id", None) for transaction in sales):
        # Some accounts get neither props.dealId nor deal.transaction.id.
        # Limit the optional search so the transaction totals can still be displayed.
        try:
            summaries = all_pages(account.get_deals, "deals", deadline=min(deadline, clock.monotonic() + 20),
                                  direction=ItemDealDirections.OUT)
        except Exception as exc:
            logger.info("Отчёт за %s: список сделок недоступен (%s)", day, type(exc).__name__)
            summaries = []
        for summary in summaries:
            transaction_id = getattr(getattr(summary, "transaction", None), "id", None)
            if transaction_id:
                transaction_deals[str(transaction_id)] = summary
        logger.info("Отчёт за %s: связей сделок с транзакциями=%s", day, len(transaction_deals))
    deals, unlinked_sales, seen = [], [], set()
    for transaction in sales:
        summary = transaction_deals.get(str(transaction.id))
        deal_id = (getattr(getattr(transaction, "props", None), "deal_id", None)
                   or getattr(summary, "id", None))
        if not deal_id:
            unlinked_sales.append(transaction)
            continue
        if deal_id in seen:
            continue
        seen.add(deal_id)
        detail = summary
        if enum_name(getattr(detail, "status", None)) == "ROLLED_BACK":
            continue
        if (detail is None or getattr(getattr(detail, "item", None), "price", None) is None) and clock.monotonic() < deadline:
            try:
                detail = account.get_deal(deal_id)
            except Exception as exc:
                logger.info("Отчёт за %s: подробности сделки %s недоступны (%s)",
                            day, deal_id, type(exc).__name__)
            clock.sleep(0.2)
        if detail is None or str(getattr(detail, "id", "")) != str(deal_id):
            unlinked_sales.append(transaction)
            continue
        if enum_name(getattr(detail, "status", None)) == "ROLLED_BACK":
            continue
        if getattr(getattr(detail, "item", None), "price", None) is None:
            purchased = purchase_datetime(detail)
            if purchased is None or purchased.date() == day:
                unlinked_sales.append(transaction)
            continue
        detail = copy(detail)
        if purchase_datetime(detail) is None:
            detail.created_at = transaction.created_at
        deals.append(detail)
    logger.info("Отчёт за %s: операций=%s, связанных продаж=%s, продаж по транзакциям=%s",
                day, len(transactions), len(deals), len(unlinked_sales))
    balance = getattr(getattr(account, "profile", None), "balance", None)
    if balance is None:
        raise ValueError("API не передал баланс профиля")
    return build_report(day, deals, transactions, balance, unlinked_sales=unlinked_sales)


def rub(value):
    return f"{Decimal(value):,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def format_report(report):
    day = date.fromisoformat(report["day"]).strftime("%d.%m.%Y")
    sales = rub(report["sales"])
    if report.get("missing_sales", 0) and report["missing_sales"] == report["count"]:
        sales = "нет данных о суммах"
    elif report.get("sales_from_transactions"):
        if report["sales_from_transactions"] == report["count"]:
            sales += " (по операциям Playerok)"
        else:
            sales += " (часть сумм по операциям Playerok)"
    text = (f"📊 Ежедневный отчёт Playerok за {day}\n🕒 Калининград\n\n"
            f"Сумма сделок: {sales}\n"
            f"Затраты на платное продвижение: {rub(report['expenses'])}")
    if report["warnings"]:
        text += "\n\n⚠️ " + "\n".join(report["warnings"])
    return text
