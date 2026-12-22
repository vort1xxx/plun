import textwrap
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from uuid import UUID
from html import escape
from core import module_updates as updates

from core.modules import Module, get_module_by_uuid

from .. import callback_datas as calls


def module_page_text(module_uuid: UUID):
    module: Module = get_module_by_uuid(module_uuid)
    if not module: 
        raise Exception("Не удалось найти модуль")
    
    txt = textwrap.dedent(f"""
        <b>📄🔌 Страница модуля</b>

        <b>Модуль</b> <code>{module.meta.name}</code>:          
        ・ UUID: <b>{module.uuid}</b>
        ・ Версия: <b>{module.meta.version}</b>
        ・ Описание: <blockquote>{module.meta.description}</blockquote>

        🔌 <b>Состояние:</b> {'🟢 Включен' if module.enabled else '🔴 Выключен'}
    """)
    repo = updates.source_for(updates.ROOT, module._dir_name)
    if repo:
        pref = updates.preferences(updates.ROOT, module._dir_name)
        result = updates.status(updates.ROOT, module._dir_name)
        active = pref["enabled"] and pref.get("repo") == repo
        txt += f"\n🔄 <b>Автообновление:</b> {'включено' if active else 'выключено'}\n"
        txt += f"Источник: <a href=\"https://github.com/{escape(repo)}\">{escape(repo)}</a>\n"
        if result.get("installed"):
            txt += "Установленная сборка: " + escape(str(result["installed"])) + "\n"
        if result.get("latest"):
            txt += "Доступная сборка: " + escape(str(result["latest"])) + "\n"
        if result.get("message"):
            txt += escape(str(result["message"])) + "\n"
        txt += "Изменения применяются при следующей проверке обновлятора (до 5 минут)."
    return txt


def module_page_kb(module_uuid: UUID, page: int = 0):
    module: Module = get_module_by_uuid(module_uuid)
    if not module: 
        raise Exception("Не удалось найти модуль")
    
    rows = [
        [InlineKeyboardButton(text="🔴 Выключить модуль" if module.enabled else "🟢 Включить модуль", callback_data="switch_module_enabled")],
        [InlineKeyboardButton(text="♻️ Перезагрузить", callback_data="reload_module")],
        [InlineKeyboardButton(text="🗑 Удалить модуль", callback_data=f"moddelete:{module.uuid}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=calls.ModulesPagination(page=page).pack())]
    ]
    repo = updates.source_for(updates.ROOT, module._dir_name)
    if repo:
        pref = updates.preferences(updates.ROOT, module._dir_name)
        active = pref["enabled"] and pref.get("repo") == repo
        rows[2:2] = [
            [InlineKeyboardButton(text="⏸ Автообновление: вкл" if active else "▶️ Автообновление: выкл",
                                  callback_data=f"modupd:{'off' if active else 'on'}:{module.uuid}")],
            [InlineKeyboardButton(text="🔎 Проверить", callback_data=f"modupd:check:{module.uuid}"),
             InlineKeyboardButton(text="⬇️ Обновить", callback_data=f"modupd:install:{module.uuid}")],
        ]
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return kb


def module_page_float_text(placeholder: str):
    txt = textwrap.dedent(f"""
        <b>🔧 Управление модулем</b>
        \n{placeholder}
    """)
    return txt
