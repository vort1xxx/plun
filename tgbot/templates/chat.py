import textwrap
import pytz
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from datetime import datetime, timedelta
from html import escape

from playerokapi.types import Chat, ChatMessage, UserTypes
from playerokapi.enums import ChatTypes, ItemDealStatuses

from .. import callback_datas as calls


def chat_title(chat: Chat | None, account_id):
    if chat is None:
        return "Диалог"
    if chat.type == ChatTypes.PM:
        user = next((u for u in chat.users or [] if u.id != account_id), None)
        username = getattr(user, "username", None)
        return f"👤 {escape(username[:100])}" if username else "Диалог"
    if chat.type == ChatTypes.NOTIFICATIONS:
        return "🔔 Уведомления"
    if chat.type == ChatTypes.SUPPORT:
        return "🛡️ Поддержка"
    return "Диалог"


def chat_text(chat: Chat, msgs: list[ChatMessage]):
    from plbot.playerokbot import get_playerok_bot as plbot
    acc = plbot().account
    chat_name = chat_title(chat, acc.id)

    shown = []
    for msg in msgs:
        if msg.user and msg.user.username:
            username = escape(msg.user.username[:100])
            if msg.user.role == UserTypes.USER:
                username = f"👤 {username}"
            if msg.user.id == acc.id:
                username = username + " (Вы)"
        else:
            username = chat_name

        if msg:
            msg_text = ""
            if msg.deal:
                if msg.deal.has_problem:
                    msg_text = f'<a href="https://playerok.com/deal/{msg.deal.id}"><i>*Покупатель сообщил о проблеме*</i></a>'
                elif msg.deal.status == ItemDealStatuses.PAID:
                    msg_text = f'<a href="https://playerok.com/deal/{msg.deal.id}"><i>*Сделка оплачена*</i></a>'
                elif msg.deal.status == ItemDealStatuses.PENDING:
                    msg_text = f'<a href="https://playerok.com/deal/{msg.deal.id}"><i>*Товар в ожидании*</i></a>'
                elif msg.deal.status == ItemDealStatuses.SENT:
                    msg_text = f'<a href="https://playerok.com/deal/{msg.deal.id}"><i>*Продавец подтвердил сделку*</i></a>'
                elif msg.deal.status == ItemDealStatuses.CONFIRMED:
                    msg_text = f'<a href="https://playerok.com/deal/{msg.deal.id}"><i>*Покупатель подтвердил выполнение*</i></a>'
                elif msg.deal.status == ItemDealStatuses.CONFIRMED_AUTOMATICALLY:
                    msg_text = f'<a href="https://playerok.com/deal/{msg.deal.id}"><i>*Выполнение подтверждение автоматически*</i></a>'
                elif msg.deal.status == ItemDealStatuses.ROLLED_BACK:
                    msg_text = f'<a href="https://playerok.com/deal/{msg.deal.id}"><i>*Оформлен возврат*</i></a>'
            elif msg.text:
                msg_text = escape(msg.text[:600] + ("…" if len(msg.text) > 600 else ""))
            elif not msg.images:
                msg_text = "<i>*Без сообщения*</i>"
            
            if msg.images:
                imgs = []
                for i, file in enumerate(msg.images, start=1):
                    imgs.append(f'<a href="{escape(file.url, quote=True)}">*Изображение {i}*</a>')
                msg_text = ", ".join(imgs) + ((" " + msg_text) if msg_text else "")

            msg_date = "??:??:??"
            if msg.created_at:
                tz = pytz.timezone("Europe/Moscow")
                dt = datetime.fromisoformat(msg.created_at).astimezone(tz)
                strf = "%H:%M:%S" if datetime.now(tz) - dt <= timedelta(days=1) else "%d.%m %H:%M:%S"
                msg_date = dt.strftime(strf)

            is_read = " ・ Не прочитано" if not msg.is_read else ""
        else:
            msg_date = "??.??.??"
            is_read = ""
            msg_text = "<i>*Без сообщения*</i>"

        shown.append(f"<b>{username}:</b> <i>{msg_date}{is_read}</i> <blockquote>{msg_text}</blockquote>\n\n")

    header = f"<b>💬 {chat_name}</b>\n\n"
    while shown and len(header) + sum(map(len, shown)) > 4000:
        shown.pop(0)
    return header + ("".join(shown) or ("Откройте чат на сайте для просмотра сообщений." if msgs else "Сообщений пока нет."))


def chat_kb(chat: Chat, last_page=0):
    rows = [
        [
        InlineKeyboardButton(text="✏️ Ответить", callback_data="enter_chat_answer_message"),
        InlineKeyboardButton(text="⚡ Быстрый ответ", callback_data=calls.SelFastReplyPagination(id=chat.id, page=last_page).pack()),
        ],
        [InlineKeyboardButton(text="💬 Открыть на сайте", url=f"https://playerok.com/chats/{chat.id}")],
        [
        InlineKeyboardButton(text="⬅️ Назад", callback_data=calls.ChatsPagination(page=last_page).pack()),
        InlineKeyboardButton(text="🔄️ Обновить", callback_data=calls.ChatPage(id=chat.id).pack())
        ]
    ]

    unread = chat.unread_messages_counter
    if unread > 0:
        rows.insert(1, [InlineKeyboardButton(text=f"👁️ Прочитать ({unread} сообщений)", callback_data="mark_chat_as_read")])

    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return kb


def chat_float_text(chat: Chat | None, placeholder):
    from plbot.playerokbot import get_playerok_bot as plbot
    account = getattr(plbot(), "account", None)
    chat_name = chat_title(chat, getattr(account, "id", None))
        
    txt = textwrap.dedent(f"""
        <b>💬 {chat_name}</b>
        \n{placeholder}
    """)
    return txt
