import json
import logging
import time
from decimal import Decimal, InvalidOperation
from threading import Event, Lock, Thread
from urllib.parse import urlsplit

import requests

from playerokapi.enums import ItemStatuses, PriorityTypes
from settings import Settings as MainSettings

from . import storage as storage_module
from .logic import active_window, next_check, item_sequence, money, position_requires_bump, parse_window
from .meta import NAME
from .storage import LOCK, get_config, get_state, save_state

logger = logging.getLogger(NAME)
ACTIVE = Event()
_thread = None
_thread_lock = Lock()
_tick_lock = Lock()
HOLDBOOST_GROUP_ID = "holdboost-auto"
HOLDBOOST_DEFAULT_SCHEDULE = {
    "enabled": False, "window_start": "19:00", "window_end": "22:00",
    "check_interval_seconds": 600, "position": 20,
}
HOLDBOOST_RESULTS = {
    "hb_no_key": "не настроен API-ключ HoldBoost",
    "hb_no_price": "не удалось получить свежую цену HoldBoost",
    "hb_api_error": "не удалось проверить баланс или наличие HoldBoost",
    "hb_low_stock": "на HoldBoost недостаточно бустов на нужный срок",
    "hb_low_balance": "на API-балансе HoldBoost не хватает на закупку",
    "hb_bad_lot": "проверьте количество и срок в привязке HoldBoost",
    "raised": "товар поднят",
    "position_ok": "позиция подходит",
    "unknown_position": "позиция в API Playerok неизвестна",
    "default_priority": "обычный приоритет — пропущен",
    "no_priority": "нет доступного платного поднятия",
    "check_error": "не удалось проверить товар",
    "inactive": "товар не опубликован",
    "not_owned": "товар не найден или не принадлежит аккаунту",
    "uncertain": "результат поднятия неясен: проверьте списание",
}


def builtin_enabled():
    return (MainSettings.get("config") or {}).get("playerok", {}).get("auto_bump_items", {}).get("enabled", False)


def runtime_status(plbot, now=None):
    config = get_config()
    if not config['enabled']:
        return "Поднятие по группам выключено в настройках."
    if not ACTIVE.is_set():
        return "Ожидание запуска планировщика групп."
    if builtin_enabled():
        return "Работа приостановлена: включено обычное автоподнятие."
    if plbot is None or getattr(plbot, 'account', None) is None:
        return "Ожидание запуска аккаунта Playerok."
    if not _thread or not _thread.is_alive():
        return "Планировщик не запущен. Перезапустите бот."
    if not config['groups']:
        return "Групп нет. Создайте группу и привяжите товары ссылками."
    groups = [g for g in config['groups'] if g['enabled'] and g['items']]
    if not groups:
        return "Нет включённых групп с привязанными товарами."
    timestamp = time.time() if now is None else now
    if not any(active_window(timestamp, g) for g in groups):
        if not any(next_check(timestamp, g) is not None for g in groups):
            return "В расписании всех включённых групп выключены все дни."
        return "Ожидание заданного времени проверки по Калининграду."
    return "Планировщик работает. Результаты проверок — в разделе «Товары и статус»."


def group_current(gid, item_id, manual=False):
    if not ACTIVE.is_set():
        return None
    if gid == HOLDBOOST_GROUP_ID:
        group = holdboost_auto_group()
        return group if not manual and group and any(row["id"] == item_id for row in group["items"]) else None
    config = get_config()
    if (not manual and not config["enabled"]) or builtin_enabled():
        return None
    if not manual and holdboost_claims_item(item_id):
        return None
    return next((g for g in config["groups"] if g["id"] == gid and (manual or g["enabled"]) and any(i["id"] == item_id for i in g["items"])), None)


def record(item_id, **values):
    with LOCK:
        state = get_state()
        state["items"].setdefault(item_id, {}).update(values)
        save_state(state)


def holdboost_configuration():
    # Keep one source of truth for the API key and fulfillment bindings.
    try:
        from modules.holdboost_module.settings import Settings
        return Settings.get("config") or {}
    except (ImportError, OSError):
        return {}


def holdboost_settings():
    return holdboost_configuration().get("holdboost", {})


def holdboost_selected(config):
    schedule = config.get("bump_schedule")
    if not isinstance(schedule, dict) or schedule.get("enabled") is not True:
        return {}
    mappings = config.get("boost_mappings")
    if not isinstance(mappings, list):
        return {}
    selected = {}
    for row in mappings:
        if isinstance(row, dict) and row.get("guard_bump") is True and row.get("item_id"):
            item_id = str(row["item_id"])
            # Duplicate rows are an ambiguous fulfillment configuration. Fail closed.
            selected[item_id] = row if item_id not in selected else {}
    return selected


def holdboost_claims_item(item_id):
    return str(item_id) in holdboost_selected(holdboost_configuration())


def holdboost_module_enabled():
    try:
        from modules.holdboost_module import get_module
        return getattr(get_module(), "enabled", False) is True
    except (ImportError, OSError):
        return False


def holdboost_auto_group():
    config = holdboost_configuration()
    selected = holdboost_selected(config)
    if not selected or not holdboost_module_enabled():
        return None
    schedule = {**HOLDBOOST_DEFAULT_SCHEDULE, **config["bump_schedule"]}
    start, end = schedule["window_start"], schedule["window_end"]
    interval, position = schedule["check_interval_seconds"], schedule["position"]
    if (not isinstance(start, str) or not isinstance(end, str)
            or type(interval) is not int or not 1 <= interval <= 2592000
            or type(position) is not int or not 1 <= position <= 100000):
        return None
    try:
        parse_window(f"{start} - {end}")
    except ValueError:
        return None
    return {
        "id": HOLDBOOST_GROUP_ID, "name": "HoldBoost", "enabled": True,
        "window_start": start, "window_end": end,
        "check_interval_seconds": interval, "position": position,
        "items": [
            {"id": item_id, "name": str(row.get("item_name") or item_id),
             "amount": row.get("amount"), "boost_months": row.get("boost_months", 1)}
            for item_id, row in selected.items()
        ],
    }


def holdboost_bump_status(item_id):
    try:
        path = storage_module.ROOT / "bot_data" / "autobump_groups" / "state.json"
        with LOCK, path.open(encoding="utf-8-sig") as file:
            item = json.load(file)["items"].get(str(item_id), {})
        if not isinstance(item, dict):
            return None
    except (ValueError, OSError, TypeError, KeyError, AttributeError):
        return None
    if item.get("group_id") != HOLDBOOST_GROUP_ID:
        return None
    result = item.get("result")
    if item.get("uncertain"):
        return HOLDBOOST_RESULTS["uncertain"]
    return item.get("holdboost_detail") or HOLDBOOST_RESULTS.get(result)


def holdboost_read(base, key, path):
    response = requests.get(
        base + path, headers={**({"X-API-Key": key} if key else {}), "Accept": "application/json"},
        timeout=(3, 5), allow_redirects=False,
    )
    if response.status_code != 200:
        raise ValueError("HoldBoost did not return HTTP 200")
    payload = response.json()
    for _ in range(3):
        if not isinstance(payload, dict) or payload.get("success") is False or payload.get("ok") is False or payload.get("error") or payload.get("errors"):
            raise ValueError("HoldBoost returned an invalid response")
        field = next((name for name in ("data", "result") if name in payload), None)
        if field is None:
            return payload
        payload = payload[field]
    raise ValueError("HoldBoost returned an invalid response envelope")


def holdboost_number(value, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError("HoldBoost number is missing")
    number = Decimal(str(value))
    if not number.is_finite() or number < 0 or (integer and number != number.to_integral_value()):
        raise ValueError("HoldBoost number is invalid")
    return number


def holdboost_skip_reason():
    """Return a skip reason unless the API funds and both stock counts pass."""
    try:
        config = holdboost_settings()
        key = str(config.get("api_key") or "").strip()
        if not key:
            return "holdboost_no_key"
        base = str(config.get("base_url") or "").strip().rstrip("/")
        url = urlsplit(base)
        if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment:
            raise ValueError("Invalid HoldBoost API address")
        profile = holdboost_read(base, key, "/v1/external/profile")
        # apiBalance is spendable by API keys; the site's general balance can be higher.
        if holdboost_number(profile.get("apiBalance")) < 100:
            return "holdboost_balance"
        stock = holdboost_read(base, key, "/v1/external/stock")
        month1 = holdboost_number(stock.get("month1"), integer=True)
        month3 = holdboost_number(stock.get("month3"), integer=True)
        if min(month1, month3) < 20:
            return "holdboost_stock"
        return None
    except (requests.RequestException, ValueError, InvalidOperation, OSError, TypeError, AttributeError, ImportError) as exc:
        # Never log credentials, request details, or the API response body.
        logger.warning("Поднятие пропущено: проверка HoldBoost не удалась (%s)", type(exc).__name__)
        return "holdboost_unavailable"


def holdboost_lot_check(row, planned):
    """Quote current supplier cost without buying. The local budget is per pass only."""
    amount = row.get("amount")
    term = str(row.get("boost_months", 1))
    if type(amount) is not int or not 1 <= amount <= 100000 or term not in ("1", "3"):
        return "hb_bad_lot", None, None
    field = f"month{term}"
    try:
        config = holdboost_settings()
        key = str(config.get("api_key") or "").strip()
        if not key:
            return "hb_no_key", None, None
        base = str(config.get("base_url") or "").strip().rstrip("/")
        url = urlsplit(base)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.query or url.fragment or url.path):
            raise ValueError("Invalid HoldBoost API address")
        profile = holdboost_read(base, key, "/v1/external/profile")
        balance = holdboost_number(profile.get("apiBalance")) - planned.get("funds", Decimal(0))
        stock = holdboost_read(base, key, "/v1/external/stock")
        available = max(Decimal(0), holdboost_number(stock.get(field), integer=True) - planned.get(field, 0))
    except (requests.RequestException, ValueError, InvalidOperation, OSError, TypeError, AttributeError) as exc:
        logger.warning("HoldBoost: проверка наличия/баланса не удалась (%s)", type(exc).__name__)
        return "hb_api_error", None, None
    if available < amount:
        return "hb_low_stock", f"HoldBoost: нужно {amount} на {term} мес., доступно {available:.0f}", None
    try:
        # The public quote does not need, and must not receive, the purchasing key.
        prices = holdboost_read(base, None, "/v1/boosts/prices")
        raw = prices.get(field)
        if type(raw) not in (int, float, Decimal):
            raise ValueError("HoldBoost price must be numeric")
        price = holdboost_number(raw)
        if price <= 0 or price > 1000000:
            raise ValueError("HoldBoost price invalid")
        cost = price * amount
    except (requests.RequestException, ValueError, InvalidOperation, OSError, TypeError, AttributeError) as exc:
        logger.warning("HoldBoost: не получена свежая цена (%s)", type(exc).__name__)
        return "hb_no_price", None, None
    if balance < cost:
        return "hb_low_balance", f"HoldBoost: нужно {cost:f} ₽, доступно {max(balance, Decimal(0)):f} ₽", None
    return None, None, (field, amount, cost)


def process_item(account, group, row, now=None, manual=False, planned=None):
    clock = time.time if now is None else lambda: now
    timestamp = clock()
    window = active_window(timestamp, group)
    if window is None and not manual:
        return
    item_id = row["id"]
    signature = ''
    if window:
        common = {key: group[key] for key in ("window_start", "window_end")}
        parts = (group['id'], group['window_start'], group['window_end'],
                 group['check_interval_seconds'], group['position'], window[0])
        if group.get("weekday_windows") and window != active_window(timestamp, common):
            parts += (window[1],)
        signature = str(parts)
    with LOCK:
        state = get_state()
        previous = state["items"].get(item_id, {})
        if previous.get("uncertain"):
            return
        if previous.get("schedule") != signature:
            previous = {**previous, "schedule": signature, "group_id": group["id"], "item_name": row["name"], "next_at": timestamp, "result": "scheduled"}
            state["items"][item_id] = previous
            save_state(state)
        if not manual and (previous.get("next_at") or 0) > timestamp:
            return
        # Save the next deadline before any remote call; restarting cannot
        # make an overdue item repeatedly buy the same priority.
        deadline = min(timestamp + group['check_interval_seconds'], window[1]) if window else timestamp
        previous.update(next_at=next_check(deadline, group), last_check=timestamp,
                        result="checking", position=None, position_source=None, holdboost_detail=None)
        state["items"][item_id] = previous
        save_state(state)
    item = account.get_item(id=item_id)
    if getattr(item, "id", None) != item_id or str(getattr(getattr(item, "user", None), "id", "")) != str(account.id):
        record(item_id, result="not_owned")
        return
    if item.status != ItemStatuses.APPROVED:
        record(item_id, result="inactive")
        return
    if not manual and getattr(item, "priority", PriorityTypes.DEFAULT) == PriorityTypes.DEFAULT:
        record(item_id, result="default_priority")
        return
    position = None if manual else item_sequence(item)
    source = "api_sequence" if position is not None else None
    record(item_id, position=position, position_source=source)
    needed = position_requires_bump(position, group["position"])
    if not manual and needed is not True:
        record(item_id, result="unknown_position" if needed is None else "position_ok", position=position)
        return
    if not manual and active_window(clock(), group) != window:
        record(item_id, result="outside_window", position=position)
        return
    time.sleep(1)
    statuses = account.get_item_priority_statuses(item_id, item.raw_price)
    status = next((status for status in statuses if status.type == PriorityTypes.PREMIUM or money(status.price) > 0), None)
    if status is None:
        record(item_id, result="no_priority", position=position)
        return
    time.sleep(1)
    # This gate only covers scheduled raises, and runs before any paid request.
    reservation = None
    if group["id"] == HOLDBOOST_GROUP_ID and not manual:
        planned = {} if planned is None else planned
        reason, detail, reservation = holdboost_lot_check(row, planned)
        if reason is not None:
            record(item_id, result=reason, error="", holdboost_detail=detail)
            return
    elif not manual and "boost" in group["name"].casefold():
        reason = holdboost_skip_reason()
        if reason is not None:
            record(item_id, result=reason, error="")
            return
    with LOCK:
        current = group_current(group["id"], item_id, manual)
        if current is None or current != group:
            record(item_id, result="settings_changed")
            return
        if not manual and active_window(clock(), group) != window:
            record(item_id, result="outside_window", position=position)
            return
        record(item_id, uncertain=True, result="attempting", attempted_at=clock(), quoted_price=str(status.price), position=position)
    if reservation:
        field, amount, cost = reservation
        planned["funds"] = planned.get("funds", Decimal(0)) + cost
        planned[field] = planned.get(field, 0) + amount
    try:
        account.increase_item_priority_status(item_id, status.id)
    except Exception as exc:
        # A timeout may follow a successful charge. Keep the item paused until
        # the seller explicitly checks and clears this state from the menu.
        record(item_id, uncertain=True, result="uncertain", error=type(exc).__name__)
        logger.error("Неопределённый результат поднятия: item=%s error=%s", item_id, type(exc).__name__)
        return
    record(item_id, uncertain=False, result="raised", last_success=clock(), error="")
    logger.info("Товар поднят: group=%s item=%s price=%s", group["id"], item_id, status.price)


def raise_group(account, gid, now=None):
    """Manual batch shares the scheduler lock and payment uncertainty guard."""
    if not _tick_lock.acquire(blocking=False):
        raise ValueError("Сейчас выполняется другая проверка или поднятие. Попробуйте позже.")
    try:
        if not ACTIVE.is_set():
            raise ValueError("Планировщик групп ещё не запущен.")
        if builtin_enabled():
            raise ValueError("Сначала отключите обычное автоподнятие бота.")
        group = next((g for g in get_config()['groups'] if g['id'] == gid), None)
        if group is None:
            raise ValueError("Группа удалена.")
        if not group['items']:
            raise ValueError("В группе нет привязанных товаров.")
        totals = dict(raised=0, skipped=0, errors=0, uncertain=0)
        for row in group['items']:
            if group_current(gid, row['id'], manual=True) != group:
                totals['skipped'] += 1
                continue
            try:
                process_item(account, group, row, now, manual=True)
                info = get_state()['items'].get(row['id'], {})
                if info.get('uncertain'):
                    totals['uncertain'] += 1
                elif info.get('result') == 'raised':
                    totals['raised'] += 1
                else:
                    totals['skipped'] += 1
            except Exception as exc:
                totals['errors'] += 1
                logger.error("Ошибка ручного поднятия: item=%s error=%s", row['id'], type(exc).__name__)
                try:
                    record(row['id'], result='check_error', error=type(exc).__name__)
                except (OSError, ValueError):
                    pass
        return totals
    finally:
        _tick_lock.release()


def tick(account, now=None):
    if not _tick_lock.acquire(blocking=False):
        return
    try:
        config = get_config()
        if not ACTIVE.is_set():
            return
        dedicated = holdboost_auto_group()
        groups = [dedicated] if dedicated else []
        if config["enabled"] and not builtin_enabled():
            groups.extend(config["groups"])
        planned = {}
        for group in groups:
            if not group["enabled"] or active_window(time.time() if now is None else now, group) is None:
                continue
            for row in group["items"]:
                if group_current(group["id"], row["id"]) is None:
                    # An item may belong to the separate HoldBoost schedule.
                    continue
                try:
                    if group["id"] == HOLDBOOST_GROUP_ID:
                        process_item(account, group, row, now, planned=planned)
                    else:
                        process_item(account, group, row, now)
                except Exception as exc:
                    try:
                        record(row['id'], result='check_error', error=type(exc).__name__)
                    except (OSError, ValueError):
                        pass
                    logger.error("Ошибка проверки товара: item=%s error=%s", row["id"], type(exc).__name__)
    finally:
        _tick_lock.release()


def start(plbot):
    global _thread
    with _thread_lock:
        if _thread and _thread.is_alive():
            return
        def run():
            while True:
                if ACTIVE.wait(5):
                    try:
                        account = getattr(plbot, "account", None)
                        if account is not None:
                            tick(account)
                    except Exception as exc:
                        logger.error("Ошибка планировщика: error=%s", type(exc).__name__)
                    time.sleep(1)
        _thread = Thread(target=run, daemon=True, name="bumpgroups")
        _thread.start()
