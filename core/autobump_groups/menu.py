import asyncio
from datetime import datetime
from hashlib import sha256
from html import escape
from io import BytesIO
import json
import logging
import time
from uuid import uuid4
from urllib.parse import urlparse

from aiogram import F, Router, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from settings import Settings as MainSettings
from tgbot.helpful import do_auth
from tgbot.menu_navigation import render_after_background_work
from tgbot import callback_datas as calls
from plbot.playerokbot import get_playerok_bot

from .logic import (
    CatalogPositions, LOCAL_TZ, WEEKDAY_KEYS, WEEKDAYS, next_check, parse_window, parse_period, period_label, window_for_day,
)
from .storage import LOCK, get_config, get_state, save_config, save_state
from .worker import builtin_enabled, runtime_status, raise_group

router = Router()
logger = logging.getLogger("bumpgroups")
_manual_running = {}
_position_running = set()
_position_cache = {}
_POSITION_CACHE_SECONDS = 120
_POSITION_CLICK_COOLDOWN = 15
_POSITION_LOOKUP_SECONDS = 65



class Setup(StatesGroup):
    name = State()
    edit = State()
    links = State()
    import_config = State()


def signed(user_id):
    users = (MainSettings.get("config") or {}).get("telegram", {}).get("bot", {}).get("signed_users", [])
    return any(str(user_id) == str(user) for user in users)


async def auth_message(message, state):
    if message.from_user and signed(message.from_user.id):
        return True
    await state.clear()
    await do_auth(message, state)
    return False


async def auth_callback(callback):
    if signed(callback.from_user.id):
        await callback.answer()
        return True
    await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    return False


def b(text, action):
    return [InlineKeyboardButton(text=text, callback_data="bg:" + action)]


def kb(rows):
    buttons = [button for row in rows for button in row]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[i:i + 2] for i in range(0, len(buttons), 2)])


async def show_prompt(message, text, back="menu"):
    return await message.answer(text, reply_markup=kb([b("⬅️ Назад", back)]))


def item_token(item):
    return sha256(item["id"].encode()).hexdigest()[:12]


def find_group(config, gid):
    return next((g for g in config["groups"] if g["id"] == gid), None)


async def show_main(message, note=""):
    config = get_config()
    text = ("⬆️ <b>Группы поднятия</b>\n\n"
            f"{'Включены' if config['enabled'] else 'Выключены'} · групп: {len(config['groups'])}")
    if note:
        text += "\n\n" + escape(note)
    await message.answer(text, parse_mode="HTML", reply_markup=kb([
        b("⏸ Выключить" if config["enabled"] else "▶️ Включить", "toggle"),
        b("📂 Мои группы", "groups:0"),
        b("⚙️ Настройки", "settings"),
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data=calls.MenuNavigation(to="default").pack())],
    ]))


async def show_group(message, gid, note=""):
    group = find_group(get_config(), gid)
    if group is None:
        return await show_main(message, "Группа уже удалена.")
    text = (f"📂 <b>{escape(group['name'])}</b>\n\n"
            f"{'Включена' if group['enabled'] else 'На паузе'} · товаров: {len(group['items'])}")
    if note:
        text += "\n\n" + escape(note)
    await message.answer(text, parse_mode="HTML", reply_markup=kb([
        b("⏸ Пауза" if group["enabled"] else "▶️ Включить", "gt:" + gid),
        b("➕ Привязать товары", "add:" + gid),
        b("⬆️ Поднять товары", "raise:" + gid),
        b("⚙️ Настройки", "settings:" + gid), b("⬅️ Назад", "groups:0"),
    ]))


async def show_group_settings(message, gid, note=""):
    group = find_group(get_config(), gid)
    if group is None:
        return await show_main(message, "Группа уже удалена.")
    text = (f"⚙️ <b>{escape(group['name'])}</b>\n\n"
            f"Общее время: {group['window_start']}–{group['window_end']} (Калининград)\n"
            f"Отдельно настроено дней: {len(group.get('weekday_windows', {}))}\n"
            f"Частота проверок: {period_label(group['check_interval_seconds'])}\n"
            f"Поднимать при позиции больше {group['position']}")
    if note:
        text += "\n\n" + escape(note)
    await message.answer(text, parse_mode="HTML", reply_markup=kb([
        b("✏️ Название", f"edit:{gid}:name"), b("🕒 Общее время", f"edit:{gid}:window"),
        b("📅 Время по дням", f"days:{gid}"),
        b("🔄 Частота проверок", f"edit:{gid}:check_interval_seconds"),
        b("📍 Порог позиции", f"edit:{gid}:position"),
        b("📦 Товары и статус", f"items:{gid}:0"),
        b("🗑 Удалить группу", "delete:" + gid), b("⬅️ Назад", "group:" + gid),
    ]))


async def show_weekdays(message, gid, note=""):
    group = find_group(get_config(), gid)
    if group is None:
        return await show_main(message, "Группа уже удалена.")
    text = [f"📅 <b>{escape(group['name'])}: время по дням</b> (Калининград)",
            "Нажмите день, чтобы задать время, выключить его или вернуть общее время."]
    rows = []
    for day, name in zip(WEEKDAY_KEYS, WEEKDAYS):
        window = window_for_day(group, day)
        label = "–".join(window) if window is not None else "выключено"
        if day not in group.get("weekday_windows", {}):
            label += " (общее)"
        text.append(f"{name}: {label}")
        rows.append(b(("⏸ " if window is None else "") + name, f"day:{gid}:{day}"))
    if note:
        text.append(escape(note))
    rows.append(b("⬅️ Назад", f"settings:{gid}"))
    return await message.answer("\n".join(text), parse_mode="HTML", reply_markup=kb(rows))


@router.callback_query(F.data.startswith("bg:days:"))
async def weekdays_menu(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    await state.clear()
    await show_weekdays(callback.message, callback.data.rsplit(":", 1)[1])


@router.callback_query(F.data.startswith("bg:day:"))
async def weekday_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    fields = callback.data.split(":")
    if len(fields) != 4 or fields[3] not in WEEKDAY_KEYS:
        return
    _, _, gid, day = fields
    if find_group(get_config(), gid) is None:
        await state.clear()
        return await show_main(callback.message, "Группа уже удалена.")
    await state.clear()
    await state.update_data(gid=gid, field="weekday_window", day=day)
    await state.set_state(Setup.edit)
    name = WEEKDAYS[int(day)]
    return await callback.message.answer(
        f"{name}: отправьте время, например 19:00 - 22:00, по Калининграду. "
        "Через полночь можно указать 22:00 - 02:00: окно начнётся в выбранный день.",
        reply_markup=kb([
            b("⏸ Выключить день", f"dayset:{gid}:{day}:off"),
            b("↩️ Общее время", f"dayset:{gid}:{day}:default"),
            b("⬅️ Назад", f"days:{gid}"),
        ]),
    )


def _set_weekday_mode(gid, day, mode):
    with LOCK:
        config = get_config()
        group = find_group(config, gid)
        if group is None:
            return False
        week = group.setdefault("weekday_windows", {})
        if mode == "off":
            week[day] = None
        else:
            week.pop(day, None)
        save_config(config)
        return True


@router.callback_query(F.data.startswith("bg:dayset:"))
async def weekday_mode(callback: types.CallbackQuery, state: FSMContext):
    from aiogram.exceptions import TelegramAPIError

    if not signed(callback.from_user.id):
        return await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    fields = callback.data.split(":")
    if len(fields) != 5 or fields[3] not in WEEKDAY_KEYS or fields[4] not in ("off", "default"):
        return await callback.answer("Откройте настройки дня заново.", show_alert=True)
    _, _, gid, day, mode = fields
    name = WEEKDAYS[int(day)]
    try:
        # A stale or slow Telegram acknowledgement must not prevent saving.
        saved = await asyncio.to_thread(_set_weekday_mode, gid, day, mode)
    except (OSError, ValueError):
        logger.exception("Не удалось сохранить режим дня для группы %s", gid)
        return await callback.answer("Настройка не сохранена. Проверьте журнал бота.", show_alert=True)
    await state.clear()
    note = (f"{name}: авто-поднятие выключено." if mode == "off"
            else f"{name}: используется общее время.")
    try:
        await callback.answer(note if saved else "Группа уже удалена.")
    except TelegramAPIError:
        logger.debug("Telegram не подтвердил нажатие кнопки расписания.")
    if not saved:
        return await show_main(callback.message, "Группа уже удалена.")
    return await show_weekdays(callback.message, gid, note)


@router.callback_query(F.data == "bg:settings")
async def settings_menu(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    await state.clear()
    text = "⚙️ <b>Настройки групп поднятия</b>\n\n" + escape(runtime_status(get_playerok_bot()))
    if builtin_enabled():
        text += "\nЧтобы запустить группы, отключите обычное автоподнятие в главном меню бота."
    await callback.message.answer(text, parse_mode="HTML", reply_markup=kb([
        b("💾 Сохранить", "save"), b("📤 Выгрузить конфиг", "export"),
        b("📥 Загрузить конфиг", "import"), b("🧾 Скачать журнал", "logs"),
        b("⬅️ Назад", "menu"),
    ]))


@router.callback_query(F.data.startswith("bg:settings:"))
async def group_settings(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    await state.clear()
    await show_group_settings(callback.message, callback.data.rsplit(":", 1)[1])


@router.callback_query(F.data.startswith("bg:raise:"))
async def manual_raise(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    gid = callback.data.rsplit(':', 1)[1]
    if gid in _manual_running:
        return await show_prompt(callback.message, "Поднятие этой группы уже выполняется.", "group:" + gid)
    bot = get_playerok_bot()
    if bot is None or getattr(bot, 'account', None) is None:
        return await show_prompt(callback.message, "Playerok-бот ещё не запущен.", "group:" + gid)
    _manual_running[gid] = None
    try:
        await state.clear()
        progress = await show_prompt(callback.message, "⬆️ Поднимаю товары группы…", "group:" + gid)
        _manual_running[gid] = asyncio.create_task(finish_manual_raise(progress, bot.account, gid))
    except BaseException:
        _manual_running.pop(gid, None)
        raise


async def finish_manual_raise(progress, account, gid):
    try:
        try:
            totals = await asyncio.to_thread(raise_group, account, gid)
        except Exception as exc:
            note = "Не удалось запустить поднятие: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        else:
            note = (f"✅ Поднято: {totals['raised']}\n"
                    f"Пропущено: {totals['skipped']}\n"
                    f"Ошибок: {totals['errors']}\n"
                    f"Требуют проверки списания: {totals['uncertain']}")
        await render_after_background_work(progress, lambda message: show_group(message, gid, note), note)
    except Exception:
        logger.exception("Не удалось показать результат поднятия группы %s", gid)
    finally:
        _manual_running.pop(gid, None)


@router.callback_query(F.data == "bg:menu")
async def menu(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    await state.clear()
    await show_main(callback.message)


@router.callback_query(F.data == "bg:toggle")
async def toggle(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    with LOCK:
        config = get_config()
        config["enabled"] = not config["enabled"]
        save_config(config)
    await show_main(callback.message)


@router.callback_query(F.data.startswith("bg:groups:"))
async def groups(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    await state.clear()
    try:
        page = max(0, int(callback.data.rsplit(":", 1)[1]))
    except ValueError:
        return
    all_groups = get_config()["groups"]
    rows = []
    for group in all_groups[page * 10:page * 10 + 10]:
        label = "по дням" if group.get("weekday_windows") else f"{group['window_start']}–{group['window_end']}"
        rows.append(b(f"{'▶️' if group['enabled'] else '⏸'} {group['name'][:24]} · {label}", "group:" + group["id"]))
    if page:
        rows.append(b("⬅️ Предыдущие", f"groups:{page-1}"))
    if len(all_groups) > (page + 1) * 10:
        rows.append(b("Следующие ➡️", f"groups:{page+1}"))
    rows += [b("➕ Создать группу", "create"), b("↩️ В меню", "menu")]
    await callback.message.answer("📂 Выберите группу" if all_groups else "Групп пока нет.", reply_markup=kb(rows))


@router.callback_query(F.data.startswith("bg:group:"))
async def group_menu(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    await state.clear()
    await show_group(callback.message, callback.data.rsplit(":", 1)[1])


@router.callback_query(F.data == "bg:create")
async def create(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    await state.clear()
    await state.set_state(Setup.name)
    await show_prompt(callback.message, "Введите название новой группы (до 80 символов).", "groups:0")


@router.message(Setup.name, F.text)
async def create_name(message: types.Message, state: FSMContext):
    if not await auth_message(message, state):
        return
    name = message.text.strip()
    if not 1 <= len(name) <= 80:
        return await show_prompt(message, "Название должно содержать 1–80 символов.", "groups:0")
    gid = uuid4().hex[:12]
    with LOCK:
        config = get_config()
        if len(config["groups"]) >= 100:
            return await show_prompt(message, "Достигнут лимит 100 групп.", "groups:0")
        config["groups"].append(dict(id=gid, name=name, enabled=False, window_start="18:00", window_end="20:00", check_interval_seconds=30, position=5, items=[]))
        save_config(config)
    await state.clear()
    await show_group(message, gid, "Группа создана на паузе. Настройте время, частоту проверок, порог позиции и товары, затем включите её.")


@router.callback_query(F.data.startswith("bg:gt:"))
async def group_toggle(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    gid = callback.data.rsplit(":", 1)[1]
    with LOCK:
        config = get_config()
        group = find_group(config, gid)
        if group:
            group["enabled"] = not group["enabled"]
            save_config(config)
    await show_group(callback.message, gid)


@router.callback_query(F.data.startswith("bg:edit:"))
async def edit_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    _, _, gid, field = callback.data.split(":")
    prompts = {"window": "Введите общее время для дней без отдельного расписания: 18:00 - 20:00 по Калининграду. Через полночь: 22:00 - 02:00. Весь день: 00:00 - 24:00.",
               "check_interval_seconds": "Введите интервал между проверками внутри окна: 30 сек, 5 мин, 1 ч. Число без единицы — минуты.",
               "position": "Введите порог позиции от 1 до 100000. Например 5: при позиции 6 товар поднимается, при позиции 5 или меньше — нет.",
               "name": "Введите новое название группы (до 80 символов)."}
    if field not in prompts or find_group(get_config(), gid) is None:
        return
    await state.clear()
    await state.update_data(gid=gid, field=field)
    await state.set_state(Setup.edit)
    await show_prompt(callback.message, prompts[field], "settings:" + gid)


@router.message(Setup.edit, F.text)
async def edit_value(message: types.Message, state: FSMContext):
    if not await auth_message(message, state):
        return
    data = await state.get_data()
    try:
        field, value = data["field"], message.text.strip()
        if field == "check_interval_seconds":
            value = parse_period(value)
        elif field in ("window", "weekday_window"):
            value = parse_window(value)
            if field == "weekday_window" and data.get("day") not in WEEKDAY_KEYS:
                raise ValueError("Откройте настройки этого дня заново.")
        elif field == "position":
            value = int(value)
            if not 1 <= value <= 100000:
                raise ValueError("Порог позиции: от 1 до 100000.")
        elif field == "name" and not 1 <= len(value) <= 80:
            raise ValueError("Название: 1–80 символов.")
        with LOCK:
            config = get_config()
            group = find_group(config, data["gid"])
            if group is None:
                await state.clear()
                return await show_main(message, "Группа удалена.")
            if field == "window":
                group['window_start'], group['window_end'] = value
            elif field == "weekday_window":
                group.setdefault("weekday_windows", {})[data["day"]] = " - ".join(value)
            elif field in ("name", "position", "check_interval_seconds"):
                group[field] = value
            else:
                raise ValueError("Эта настройка больше не используется. Откройте меню группы заново.")
            save_config(config)
    except (ValueError, KeyError) as exc:
        back = ("days:" if data.get("field") == "weekday_window" else "group:") + data["gid"] if data.get("gid") else "menu"
        return await show_prompt(message, str(exc) if str(exc) and "invalid literal" not in str(exc) else "Введите целое число.", back)
    await state.clear()
    if field == "weekday_window":
        return await show_weekdays(message, data["gid"], "Настройка сохранена.")
    await show_group_settings(message, data["gid"], "Настройка сохранена.")


async def resolve_item(link):
    uri = urlparse(link)
    if uri.scheme not in ("http", "https") or uri.hostname not in ("playerok.com", "www.playerok.com") or not uri.path.startswith("/products/"):
        return None
    slug = uri.path.rstrip("/").split("/")[-1]
    bot = get_playerok_bot()
    if bot is None or getattr(bot, "account", None) is None:
        return None
    try:
        item = await asyncio.to_thread(bot.account.get_item, slug=slug)
        if item is None or str(getattr(getattr(item, "user", None), "id", "")) != str(bot.account.id):
            return None
        return item
    except Exception:
        return None


@router.callback_query(F.data.startswith("bg:add:"))
async def links_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    gid = callback.data.rsplit(":", 1)[1]
    if find_group(get_config(), gid) is None:
        return
    await state.clear()
    await state.update_data(gid=gid)
    await state.set_state(Setup.links)
    await show_prompt(callback.message, "Пришлите ссылки на ваши товары Playerok: одну ссылку на строку, до 20 за сообщение. Товар из другой группы будет перенесён сюда.", "group:" + gid)


@router.message(Setup.links, F.text)
async def links_entered(message: types.Message, state: FSMContext):
    if not await auth_message(message, state):
        return
    links = list(dict.fromkeys(message.text.split()))
    gid = (await state.get_data()).get("gid")
    back = "group:" + gid if gid else "menu"
    if not 1 <= len(links) <= 20:
        return await show_prompt(message, "Пришлите от 1 до 20 ссылок.", back)
    found = []
    failures = 0
    for link in links:
        item = await resolve_item(link)
        if item is None:
            failures += 1
        elif not any(row["id"] == str(item.id) for row in found):
            found.append({"id": str(item.id), "name": str(item.name or item.id)})
    if not found:
        return await show_prompt(message, "Товары не найдены. Проверьте ссылки, владельца и запуск Playerok-бота.", back)
    with LOCK:
        config = get_config()
        group = find_group(config, gid)
        if group is None:
            await state.clear()
            return await show_main(message, "Группа удалена.")
        ids = {row["id"] for row in found}
        for other in config["groups"]:
            other["items"] = [row for row in other["items"] if row["id"] not in ids]
        group["items"].extend(found)
        try:
            save_config(config)
        except ValueError as exc:
            return await show_prompt(message, str(exc), back)
    await state.clear()
    await show_group(message, gid, f"Привязано товаров: {len(found)}. Не найдено ссылок: {failures}.")


RESULTS = {"default_priority": "обычный приоритет — пропущен, как в боте", "scheduled": "ожидает проверки", "checking": "проверяется", "raised": "поднят", "position_ok": "позиция подходит",
           "unknown_position": "позиция неизвестна", "no_priority": "нет доступного статуса поднятия", "outside_window": "время проверки закончилось", "inactive": "не опубликован",
           "not_owned": "не найден / другой владелец", "uncertain": "требуется проверить списание", "attempting": "запрос отправлен",
           "holdboost_no_key": "не настроен API-ключ HoldBoost",
           "holdboost_balance": "баланс HoldBoost для API ниже 100 ₽",
           "holdboost_stock": "на HoldBoost меньше 20 бустов хотя бы на один срок",
           "holdboost_unavailable": "не удалось проверить HoldBoost",
           "settings_changed": "настройки изменились", "check_error": "ошибка проверки"}


def _recent_positions(gid, page, now):
    result = _position_cache.get((gid, page))
    return result[1] if result and now - result[0] < _POSITION_CACHE_SECONDS else {}


def _lookup_menu_positions(account, visible_ids):
    """Only read rows, never mutate schedule, journal or payment state."""
    catalog = CatalogPositions(account)
    positions = {}
    deadline = time.monotonic() + _POSITION_LOOKUP_SECONDS
    for item_id in visible_ids:
        positions[item_id] = None
        if time.monotonic() >= deadline:
            continue
        try:
            item = account.get_item(id=item_id)
            if (getattr(item, "id", None) == item_id
                    and str(getattr(getattr(item, "user", None), "id", "")) == str(account.id)
                    and getattr(getattr(item, "status", None), "name", None) == "APPROVED"):
                positions[item_id] = catalog.display_position(item, deadline=deadline)
        except Exception as exc:
            logger.warning("Не удалось прочитать место товара %s: %s", item_id, type(exc).__name__)
    return positions


async def _finish_positions(progress, account, gid, page, visible_ids):
    key = gid, page
    try:
        measured = await asyncio.to_thread(_lookup_menu_positions, account, visible_ids)
        now = time.time()
        for k, (stamp, _) in list(_position_cache.items()):
            if now - stamp >= _POSITION_CACHE_SECONDS:
                _position_cache.pop(k, None)
        _position_cache[key] = (now, measured)
        count = sum(value is not None for value in measured.values())
        note = (f"Позиции найдены: {count} из {len(visible_ids)}. Проверка без поднятия."
                if count else "Не удалось подтвердить позиции в каталоге. Поднятия не было.")
        if any(isinstance(value, str) for value in measured.values()):
            note += " ≈ означает примерное место: Playerok вернул повторы."
        await render_after_background_work(progress, lambda msg: show_items(msg, gid, page, note), note)
    except Exception:
        logger.exception("Не удалось показать позиции группы %s", gid)
    finally:
        _position_running.discard(key)


@router.callback_query(F.data.startswith("bg:items:"))
@router.callback_query(F.data.startswith("bg:refreshpos:"))
async def items(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    try:
        _, command, gid, raw_page = callback.data.split(":")
        page = max(0, int(raw_page))
    except ValueError:
        return
    group = find_group(get_config(), gid)
    if group is None:
        return await show_main(callback.message, "Группа удалена.")
    visible_ids = [r["id"] for r in group["items"][page * 5:page * 5 + 5]]
    key = gid, page
    current = _position_cache.get(key)
    force = command == "refreshpos"
    now = time.time()
    state = get_state()["items"]
    has_missing = any(state.get(i, {}).get("position_source") != "catalog" for i in visible_ids)
    need = force or (has_missing and not _recent_positions(gid, page, now))
    bot = get_playerok_bot() if visible_ids and need else None
    account = getattr(bot, "account", None)
    if not visible_ids or not need or not account:
        return await show_items(callback.message, gid, page, "Playerok-бот ещё не подключён." if force and not account else "")
    if key in _position_running:
        # Leave this page's progress message in place while it is refreshed.
        return
    if _position_running:
        return await show_items(callback.message, gid, page, "Другая проверка уже идёт. Позиции можно обновить чуть позже.")
    if current and now - current[0] < _POSITION_CLICK_COOLDOWN:
        note = ("Позиции только что проверены." if any(v is not None for v in current[1].values()) else
                "Места не подтверждены. Повтори проверку через 15 секунд.")
        return await show_items(callback.message, gid, page, note)
    _position_running.add(key)
    try:
        progress = await show_items(callback.message, gid, page, "Проверяю позиции… Поднятия не будет.")
        asyncio.create_task(_finish_positions(progress, account, gid, page, visible_ids))
    except BaseException:
        _position_running.discard(key)
        raise


async def show_items(message, gid, page, note=""):
    config = get_config()
    group = find_group(config, gid)
    if group is None:
        return await show_main(message, "Группа удалена.")
    state = get_state()["items"]
    now = time.time()
    display_items = group["items"]
    lines, rows = ["📦 <b>Товары группы</b>"], []
    if note:
        lines.append(escape(note))
    recent = _recent_positions(gid, page, now)
    observed_at = _position_cache.get((gid, page), (0, {}))[0]
    for index, row in enumerate(display_items[page * 5:page * 5 + 5], page * 5 + 1):
        info = state.get(row["id"], {})
        # Old sequence and seller-only ranks are not market positions.
        position = info.get("position") if info.get("position_source") == "catalog" else None
        result = RESULTS.get(info.get("result"), "ещё не проверялся")
        if info.get("result") == "position_ok" and position is None:
            result = "ожидается проверка в каталоге"
        if info.get('result') == 'check_error':
            result += f" ({info.get('error', 'неизвестная ошибка')})"
        when = "поднятие по группам на паузе"
        if group["enabled"] and config["enabled"]:
            scheduled = next_check(max(now, info.get("next_at") or 0), group)
            when = ("в расписании нет включённых дней" if scheduled is None
                    else datetime.fromtimestamp(scheduled, LOCAL_TZ).strftime("%d.%m %H:%M:%S") + " (Калининград)")
        label = "место до поднятия" if position and info.get("result") == "raised" else "позиция"
        if row["id"] in recent and (info.get("last_check") or 0) <= observed_at:
            position = recent[row["id"]]
            label = "примерная позиция в каталоге" if isinstance(position, str) else "позиция в каталоге"
            if info.get("result") in (None, "position_ok", "unknown_position", "checking", "scheduled"):
                result = "проверено без поднятия" if position is not None else "место не подтверждено"
        lines.append(f"\n{index}. <b>{escape(row['name'][:100])}</b>\n{escape(result)}; {label}: {position or '—'}\nСледующая проверка: {when}")
        rows.append(b(f"🗑 Убрать товар {index}", f"remove:{gid}:{item_token(row)}"))
        if info.get("uncertain"):
            rows.append(b(f"⚠️ Проверил списание: товар {index}", f"reset:{gid}:{item_token(row)}"))
    if display_items[page * 5:page * 5 + 5]:
        rows.append(b("🔄 Обновить позиции", f"refreshpos:{gid}:{page}"))
    if page:
        rows.append(b("⬅️ Предыдущие", f"items:{gid}:{page-1}"))
    if len(display_items) > (page + 1) * 5:
        rows.append(b("Следующие ➡️", f"items:{gid}:{page+1}"))
    rows += [b("➕ Добавить товары", "add:" + gid), b("↩️ В группу", "group:" + gid)]
    return await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=kb(rows))


@router.callback_query(F.data.startswith("bg:remove:"))
async def remove_item(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    _, _, gid, token = callback.data.split(":")
    with LOCK:
        config = get_config()
        group = find_group(config, gid)
        if group:
            group["items"] = [row for row in group["items"] if item_token(row) != token]
            save_config(config)
    await show_group(callback.message, gid, "Товар убран из группы.")


@router.callback_query(F.data.startswith("bg:reset:"))
async def reset_prompt(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    _, _, gid, token = callback.data.split(":")
    await callback.message.answer("Проверьте историю списаний Playerok. Если прошлый запрос завершился неопределённо, повтор может ещё раз списать баланс. Возобновить плановые поднятия этого товара?", reply_markup=kb([b("Возобновить после проверки", f"resetok:{gid}:{token}"), b("↩️ Отмена", "group:" + gid)]))


@router.callback_query(F.data.startswith("bg:resetok:"))
async def reset(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    _, _, gid, token = callback.data.split(":")
    with LOCK:
        group = find_group(get_config(), gid)
        state = get_state()
        known = group["items"] if group else []
        row = next((row for row in known if item_token(row) == token), None) if group else None
        if row:
            state = get_state()
            info = state["items"].setdefault(row["id"], {})
            info.update(uncertain=False, schedule="", result="scheduled")
            save_state(state)
    await show_group(callback.message, gid, "Блокировка снята. Товар снова участвует в плановых проверках группы.")


@router.callback_query(F.data.startswith("bg:delete:"))
async def delete_prompt(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    gid = callback.data.rsplit(":", 1)[1]
    await callback.message.answer("Удалить группу со всеми привязками? Объявления на Playerok сохранятся.", reply_markup=kb([b("🗑 Удалить группу", "deleteok:" + gid), b("↩️ Отмена", "group:" + gid)]))


@router.callback_query(F.data.startswith("bg:deleteok:"))
async def delete_group(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    gid = callback.data.rsplit(":", 1)[1]
    with LOCK:
        config = get_config()
        config["groups"] = [group for group in config["groups"] if group["id"] != gid]
        save_config(config)
    await show_main(callback.message, "Группа удалена.")


@router.callback_query(F.data == "bg:save")
async def save(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    with LOCK:
        save_config(get_config())
    await show_main(callback.message, "Конфигурация сохранена. Изменения также сохраняются автоматически.")


@router.callback_query(F.data == "bg:export")
async def export(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    value = {"format": "bumpgroups", "version": 1, "config": get_config()}
    await callback.message.answer_document(BufferedInputFile(json.dumps(value, ensure_ascii=False, indent=2).encode(), filename="bumpgroups.json"))


@router.callback_query(F.data == "bg:import")
async def import_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not await auth_callback(callback):
        return
    await state.clear()
    await state.set_state(Setup.import_config)
    await show_prompt(callback.message, "Пришлите bumpgroups.json (до 1 МБ). Группы будут заменены; работа после импорта будет на паузе.")


@router.message(Setup.import_config, F.document)
async def import_file(message: types.Message, state: FSMContext):
    if not await auth_message(message, state):
        return
    if message.document.file_size and message.document.file_size > 1_000_000:
        return await show_prompt(message, "Максимальный размер — 1 МБ.")
    try:
        file = await message.bot.get_file(message.document.file_id)
        buffer = BytesIO()
        await message.bot.download_file(file.file_path, destination=buffer)
        if len(buffer.getvalue()) > 1_000_000:
            raise ValueError("Файл слишком большой.")
        payload = json.loads(buffer.getvalue().decode("utf-8-sig"))
        if not isinstance(payload, dict) or payload.get("format") != "bumpgroups" or payload.get("version") != 1 or not isinstance(payload.get("config"), dict):
            raise ValueError("Нужен конфиг bumpgroups версии 1.")
        payload["config"]["enabled"] = False
        save_config(payload["config"])
    except (ValueError, TypeError, OSError) as exc:
        return await show_prompt(message, "Не удалось импортировать конфиг: " + str(exc)[:200])
    await state.clear()
    await show_main(message, "Группы импортированы. Проверьте настройки и включите работу модуля.")


@router.callback_query(F.data == "bg:logs")
async def logs(callback: types.CallbackQuery):
    if not await auth_callback(callback):
        return
    from .module_logging import get_log_bytes
    await callback.message.answer_document(BufferedInputFile(get_log_bytes(), filename="bumpgroups.log"))
