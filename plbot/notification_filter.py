"""Filter Telegram copies without interrupting Playerok order handlers."""
import asyncio
from datetime import datetime, timezone
import logging
import re
from threading import RLock


logger = logging.getLogger("universal.playerok")
DISCORD_INVITE = re.compile(
    r"(?<![\w./-])(?:https?://)?(?:www\.)?"
    r"(?:discord\.gg|discord(?:app)?\.com/invite)/[A-Za-z0-9-]+", re.I,
)
SALE_STATUSES = {"PAID", "PENDING", "SENT", "CONFIRMED", "CONFIRMED_AUTOMATICALLY"}


def timestamp(value):
    try:
        date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return date.replace(tzinfo=date.tzinfo or timezone.utc).timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0


def enum_name(value):
    return getattr(value, "name", value)


def is_bang_command(text):
    return (text or "").lstrip().startswith("!")


class BuyerNotificationFilter:
    def __init__(self, state, save):
        self.state = state if isinstance(state, dict) else {}
        self.save = save
        self.lock = RLock()

    def sales(self, event, orders, deals):
        buyer_id = str(event.message.user.id)
        chat_id = str(event.chat.id)
        records = {
            str(deal_id): {**record, "date": record.get("purchased_at") or record.get("date")}
            for deal_id, record in list((orders or {}).items())
            if isinstance(record, dict)
            if str(record.get("chat_id")) == chat_id and str(record.get("buyer_id")) == buyer_id
        }
        for deal in deals:
            if (not deal or not getattr(deal, "id", None)
                    or enum_name(getattr(deal, "direction", None)) != "OUT"
                    or str(getattr(getattr(deal, "user", None), "id", None)) != buyer_id):
                continue
            records[str(deal.id)] = {
                "status": enum_name(getattr(deal, "status", None)),
                "date": getattr(deal, "created_at", None),
            }
        message_time = timestamp(getattr(event.message, "created_at", None))
        return {
            deal_id: record for deal_id, record in records.items()
            if record.get("status") in SALE_STATUSES
            and (not message_time or timestamp(record.get("date")) <= message_time)
        }

    async def should_suppress(self, event, account, orders):
        text = event.message.text or ""
        if is_bang_command(text):
            return True
        if not DISCORD_INVITE.search(text):
            return False

        deals = [*(getattr(event.chat, "deals", None) or []), getattr(event.message, "deal", None)]
        sales = self.sales(event, orders, deals)
        if not sales:
            try:
                chat = await asyncio.to_thread(account.get_chat, event.chat.id)
                sales = self.sales(event, orders, [*deals, *(getattr(chat, "deals", None) or [])])
            except Exception:
                logger.warning("Не удалось проверить покупку для фильтра уведомлений", exc_info=True)
                return False
        if not sales or not getattr(event.message, "id", None):
            return False

        deal_id = max(sales, key=lambda key: timestamp(sales[key].get("date")))
        message_id = str(event.message.id)
        with self.lock:
            first_id = self.state.get(deal_id)
            if first_id is None:
                self.state[deal_id] = message_id
                self.save(self.state)
                return True
            return first_id == message_id
