import json
import uuid
import time
import traceback
from datetime import datetime, timezone
from logging import getLogger
from typing import Generator
from threading import Thread, Lock, RLock
from queue import Queue
from threading import Event as ThreadingEvent
from collections import deque

import websocket

from ..account import Account
from ..types import (
    ChatMessage, 
    Chat,
    ItemDeal
)
from ..enums import ChatTypes
from ..parser import (
    chat, 
    chat_message
)
from ..misc import QUERIES
from .events import *


logger = getLogger("playerokapi.listener")


class EventListener:
    """
    Слушатель событий с Playerok.com.

    :param account: Объект аккаунта.
    :type account: `playerokapi.account.Account`
    """

    def __init__(self, account: Account):
        self.account: Account = account

        self.chat_subscriptions = {}
        self.review_check_deals = []
        self.review_deal_times = {}
        self.chats = []
        self.processed_deals = []
        self.active_deals = {} # chat_id: [(deal_id, last_status, status_date), ...]
        self.last_st_deal_times = {}
        self.ws = None
        self.q = None

        self.processed_msgs = deque(maxlen=300)
        self.started_at = datetime.now(timezone.utc)

        self._possible_new_chat = ThreadingEvent()
        self._last_chats_check = 0

        self._state_lock = RLock()
        self._send_lock = Lock()

        self.ws_workers = 12
        self._ws_queue = Queue()
        self._ws_workers_started = False

    def _parse_iso(self, iso_dt: str):
        if iso_dt.endswith("Z"):
            iso_dt = iso_dt[:-1] + "+00:00"
        return datetime.fromisoformat(iso_dt)

    def _get_actual_message(
        self, message_id: str, chat_id: str
    ) -> ChatMessage:
        for _ in range(3):
            time.sleep(6)
            
            try: msg_list = self.account.get_chat_messages(chat_id, count=12)
            except: return
            
            try: return [msg for msg in msg_list.messages if msg.id == message_id][0]
            except: pass

    def _get_actual_deal( # получает свежие данные о сделки, ибо в новом ивенте она приходит устаревшая
        self, deal_id: str
    ) -> ItemDeal:
        for _ in range(3):
            try: return self.account.get_deal(deal_id)
            except: pass
            
            time.sleep(3)

    def _get_message_deal(self, message: ChatMessage, original_message: ChatMessage) -> ItemDeal | None:
        # Message history and WebSocket payloads may contain different deal fields.
        deal = getattr(message, "deal", None)
        if not getattr(deal, "id", None):
            deal = getattr(original_message, "deal", None)
        if not getattr(deal, "id", None):
            logger.warning("Системное сообщение %s не содержит сделки; событие пропущено",
                           original_message.id)
            return None
        return self._get_actual_deal(deal.id) or deal

    def _set_active_deal(
        self, chat: Chat, deal: ItemDeal, status_date: datetime
    ):
        with self._state_lock:
            if chat.id not in self.active_deals:
                self.active_deals[chat.id] = []

            try: deal_tuple = [tuple for tuple in self.active_deals[chat.id] if deal.id in tuple][0]
            except: deal_tuple = ()

            if not deal_tuple:
                self.active_deals[chat.id].append((deal.id, deal.status, status_date))
            else:
                indx = self.active_deals[chat.id].index(deal_tuple)
                self.active_deals[chat.id][indx] = (deal.id, deal.status, status_date)

    def _is_msg_processed(
        self, message_id: str
    ):
        with self._state_lock:
            return any((
                msg for msg, _ in self.processed_msgs
                if msg.id == message_id
            ))
    
    def _parse_message_events(
        self, message: ChatMessage, chat: Chat
    ) -> list[
        NewMessageEvent
        | NewDealEvent
        | ItemPaidEvent
        | ItemSentEvent
        | DealConfirmedEvent
        | DealRolledBackEvent
        | DealHasProblemEvent
        | DealProblemResolvedEvent
        | DealStatusChangedEvent
    ]:
        if not message or not message.text:
            return []
        
        if message.text == "{{ITEM_PAID}}":
            actual_msg = self._get_actual_message(message.id, chat.id) or message
            actual_deal = self._get_message_deal(actual_msg, message)
            if actual_deal is None:
                return []
            
            if actual_msg and actual_deal:
                deal_id = actual_deal.id
                #status_date = self._parse_iso(actual_msg.created_at)
                #self._set_active_deal(chat, actual_deal, status_date)
                with self._state_lock:
                    if deal_id not in self.review_check_deals:
                        self.review_check_deals.append(deal_id)
                    if deal_id not in self.processed_deals:
                        self.processed_deals.append(deal_id)
                    else:
                        return []
                return [
                    NewDealEvent(actual_deal, chat),
                    ItemPaidEvent(actual_deal, chat)
                ]
        
        elif message.text == "{{ITEM_SENT}}":
            actual_msg = message
            if not getattr(message.deal, "id", None):
                actual_msg = self._get_actual_message(message.id, chat.id) or message
            actual_deal = self._get_message_deal(actual_msg, message)
            if actual_deal is None:
                return []
            if not getattr(actual_deal.item, "id", None) or (
                not actual_deal.direction and not getattr(actual_deal.user, "id", None)
            ):
                logger.warning("deal_sent: неполные данные сделки %s в сообщении %s", actual_deal.id, message.id)
                return []
            return [
                ItemSentEvent(actual_deal, chat),
                DealStatusChangedEvent(actual_deal, chat)
            ]
        
        elif message.text.startswith("{{DEAL_CONFIRMED") and message.text.endswith("}}"): # DEAL_CONFIRMED, DEAL_CONFIRMED_AUTOMATICALLY
            actual_msg = self._get_actual_message(message.id, chat.id) or message
            actual_deal = self._get_message_deal(actual_msg, message)
            if actual_deal is None:
                return []
            
            if actual_msg and actual_deal:
                #status_date = self._parse_iso(actual_msg.created_at)
                #self._set_active_deal(chat, actual_deal, status_date)
                return [
                    DealConfirmedEvent(actual_deal, chat),
                    DealStatusChangedEvent(actual_deal, chat),
                ]
        
        elif message.text == "{{DEAL_ROLLED_BACK}}":
            actual_msg = self._get_actual_message(message.id, chat.id) or message
            actual_deal = self._get_message_deal(actual_msg, message)
            if actual_deal is None:
                return []
            
            if actual_msg and actual_deal:
                #status_date = self._parse_iso(actual_msg.created_at)
                #self._set_active_deal(chat, actual_deal, status_date)
                return [
                    DealRolledBackEvent(actual_deal, chat),
                    DealStatusChangedEvent(actual_deal, chat),
                ]
        
        elif message.text == "{{DEAL_HAS_PROBLEM}}":
            actual_msg = self._get_actual_message(message.id, chat.id) or message
            actual_deal = self._get_message_deal(actual_msg, message)
            if actual_deal is None:
                return []
            
            if actual_msg and actual_deal:
                #status_date = self._parse_iso(actual_msg.created_at)
                #self._set_active_deal(chat, actual_deal, status_date)
                return [
                    DealHasProblemEvent(actual_deal, chat),
                    DealStatusChangedEvent(actual_deal, chat),
                ]
        
        elif message.text == "{{DEAL_PROBLEM_RESOLVED}}":
            actual_msg = self._get_actual_message(message.id, chat.id) or message
            actual_deal = self._get_message_deal(actual_msg, message)
            if actual_deal is None:
                return []
            
            if actual_msg and actual_deal:
                #status_date = self._parse_iso(actual_msg.created_at)
                #self._set_active_deal(chat, actual_deal, status_date)
                return [
                    DealProblemResolvedEvent(actual_deal, chat),
                    DealStatusChangedEvent(actual_deal, chat),
                ]
        
        return [NewMessageEvent(message, chat)]
    
    def _send_connection_init(self):
        with self._send_lock:
            self.ws.send(json.dumps({
                "type": "connection_init",
                "payload": {
                    "x-gql-op": "ws-subscription",
                    "x-gql-path": "/chats/[id]",
                    "x-timezone-offset": -180
                }
            }))

    def _subscribe_chat_updated(self):
        with self._send_lock:
            self.ws.send(json.dumps({
                "id": str(uuid.uuid4()),
                "type": "subscribe",
                "payload": {
                    "extensions": {},
                    "operationName": "chatUpdated",
                    "query": QUERIES.get("chatUpdated"),
                    "variables": {
                        "filter": {
                            "userId": self.account.id
                        },
                        "showForbiddenImage": True
                    }
                },
            }))

    def _subscribe_chat_marked_as_read(self):
        with self._send_lock:
            self.ws.send(json.dumps({
                "id": str(uuid.uuid4()),
                "type": "subscribe",
                "payload": {
                    "extensions": {},
                    "operationName": "chatMarkedAsRead",
                    "query": QUERIES.get("chatMarkedAsRead"),
                    "variables": {
                        "filter": {
                            "userId": self.account.id
                        },
                        "showForbiddenImage": True
                    }
                }
            }))

    def _subscribe_user_updated(self):
        with self._send_lock:
            self.ws.send(json.dumps({
                "id": str(uuid.uuid4()),
                "type": "subscribe",
                "payload": {
                    "extensions": {},
                    "operationName": "userUpdated",
                    "query": QUERIES.get("userUpdated"),
                    "variables": {
                        "userId": self.account.id
                    }
                }
            }))

    def _subscribe_chat_message_created(self, chat_id):
        _uuid = str(uuid.uuid4())
        with self._state_lock:
            if chat_id in self.chat_subscriptions.values():
                return
            self.chat_subscriptions[_uuid] = chat_id
        try:
            with self._send_lock:
                self.ws.send(json.dumps({
                    "id": _uuid,
                    "type": "subscribe",
                    "payload": {
                        "extensions": {},
                        "operationName": "chatMessageCreated",
                        "query": QUERIES.get("chatMessageCreated"),
                        "variables": {
                            "filter": {"chatId": chat_id}
                        }
                    }
                }))
        except Exception:
            with self._state_lock:
                self.chat_subscriptions.pop(_uuid, None)
            raise
    
    def _proccess_new_chat_message(self, chat, message):
        if not message or not message.id:
            return []

        with self._state_lock:
            is_new_chat = chat.id not in [chat_.id for chat_ in self.chats]

            if is_new_chat:
                self.chats.append(chat)
            else:
                for old_chat in list(self.chats):
                    if old_chat.id == chat.id:
                        self.chats.remove(old_chat)
                        self.chats.append(chat)
                        break

            if self._is_msg_processed(message.id):
                return []

        events = self._parse_message_events(message, chat)
        if not events:
            return []
        # A partial notification and a complete copy can arrive on different workers.
        with self._state_lock:
            if self._is_msg_processed(message.id):
                return []
            self.processed_msgs.append((message, chat.id))
        return events

    def _process_chats_last_messages(self, chats):
        now = datetime.now(timezone.utc)

        with self._state_lock:
            for chat in chats:
                msg = chat.last_message
                if (
                    msg
                    and (now - self._parse_iso(msg.created_at).astimezone(timezone.utc)).total_seconds() > 90
                    and not self._is_msg_processed(msg.id)
                ):
                    self.processed_msgs.append((msg, chat.id))
    
    def proccess_ws_message(self, msg):
        try:
            try: msg_data = json.loads(msg)
            except json.JSONDecodeError: return
            
            logger.debug(f"WS -> {msg_data}")
            
            if msg_data["type"] == "connection_ack":
                with self._state_lock:
                    self.chat_subscriptions.clear()
                self._subscribe_chat_updated()
                self._subscribe_user_updated()

                with self._state_lock:
                    chats_snapshot = list(self.chats)
                for chat_ in chats_snapshot:
                    self._subscribe_chat_message_created(chat_.id)
            else:
                payload_data = (msg_data.get("payload") or {}).get("data") or {}
                
                if "userUpdated" in payload_data:
                    unread_chats = payload_data["userUpdated"].get("unreadChatsCounter", 0)
                    if unread_chats > 0:
                        self._possible_new_chat.set()

                if "chatUpdated" in payload_data:
                    _chat = chat(payload_data["chatUpdated"])
                    if _chat is None:
                        return
                    _message = _chat.last_message
                    with self._state_lock:
                        known_chat = next(
                            (chat_ for chat_ in self.chats if chat_.id == _chat.id),
                            None,
                        )
                        current_chat = known_chat or _chat
                        current_chat.last_message = _message
                        if not known_chat:
                            self.chats.append(current_chat)
                    if not known_chat:
                        self.q.put(ChatInitializedEvent(current_chat))
                    try:
                        self._subscribe_chat_message_created(current_chat.id)
                    except Exception as exc:
                        logger.warning("Не удалось подписаться на сообщения чата %s (%s)",
                                       current_chat.id, type(exc).__name__)
                    for event in self._proccess_new_chat_message(current_chat, _message):
                        self.q.put(event)

                if "chatMessageCreated" in payload_data:
                    chat_id = self.chat_subscriptions.get(msg_data["id"])
                    with self._state_lock:
                        _chat = next((chat_ for chat_ in self.chats if chat_.id == chat_id), None)
                    if _chat is None:
                        logger.debug(f"Чат {chat_id} ещё не в self.chats — пропуск chatMessageCreated")
                        return
                    _message = chat_message(payload_data["chatMessageCreated"])

                    events = self._proccess_new_chat_message(_chat, _message)
                    for event in events:
                        # yield event
                        self.q.put(event)
        except Exception:
            logger.debug(f"Ошибка обработки сообщения в WebSocket`е: {traceback.format_exc()}")

    def _ws_worker(self):
        while True:
            msg = self._ws_queue.get()
            try:
                self.proccess_ws_message(msg)
            except Exception:
                logger.debug(f"Ошибка обработки сообщения в WebSocket`е: {traceback.format_exc()}")

    def _start_ws_workers(self):
        with self._state_lock:
            if self._ws_workers_started:
                return
            self._ws_workers_started = True
        for _ in range(self.ws_workers):
            Thread(target=self._ws_worker, daemon=True).start()

    def listen_new_messages(self):
        headers = {
            "accept-encoding": "gzip, deflate, br, zstd",
            "accept-language": "ru,en;q=0.9",
            "cache-control": "no-cache",
            "connection": "Upgrade",
            "origin": "https://playerok.com",
            "pragma": "no-cache",
            "sec-websocket-extensions": "permessage-deflate; client_max_window_bits",
            "cookie": "; ".join([f"{k}={v}" for k, v in self.account.cookies.items()]),
            "user-agent": self.account.user_agent
        }

        proxy_host, proxy_port, proxy_auth = None, None, None
        
        if self.account.proxy:
            if "@" in self.account.proxy:
                proxy_host, proxy_port = self.account.proxy.split("@")[1].split(":")
                proxy_username, proxy_password = self.account.proxy.split("@")[0].split(":")
                proxy_auth = (proxy_username, proxy_password)
            else:
                proxy_host, proxy_port = self.account.proxy.split(":")

        # try:
        #     ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        #     ssl_context.check_hostname = True
        #     ssl_context.verify_mode = ssl.CERT_NONE
        #     ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        #     ssl_context.maximum_version = ssl.TLSVersion.TLSv1_3
        #     ssl_context.load_verify_locations(certifi.where())
        # except:
        #     ssl_context = None

        try: self.chats = self.account.get_chats(count=24).chats # инициализация первых 24 чатов
        except: self.chats = []

        self._process_chats_last_messages(self.chats)

        with self._state_lock:
            chats_snapshot = list(self.chats)
        for chat_ in chats_snapshot:
            yield ChatInitializedEvent(chat_)

        self._start_ws_workers()

        while True:
            try:
                self.ws = websocket.WebSocket(
                    sslopt={"ca_certs": self.account._tmp_cert_path}
                )
                self.ws.connect(
                    url="wss://ws.playerok.com/graphql",
                    header=[f"{k}: {v}" for k, v in headers.items()],
                    subprotocols=["graphql-transport-ws"],
                    http_proxy_host=proxy_host,
                    http_proxy_port=proxy_port,
                    http_proxy_auth=proxy_auth
                )
                self._send_connection_init()          

                while True:
                    msg = self.ws.recv()
                    self._ws_queue.put(msg)
            except websocket._exceptions.WebSocketException:
                time.sleep(3)
                pass

    def _should_check_review_deal(self, deal_id, delay=30, max_tries=30) -> bool:
        with self._state_lock:
            now = time.time()
            info = self.review_deal_times.get(deal_id, {"last": 0, "tries": 0})

            last_time = info["last"]
            tries = info["tries"]

            if now - last_time > delay:
                self.review_deal_times[deal_id] = {
                    "last": now,
                    "tries": tries+1
                }
                return True
            elif tries >= max_tries:
                if deal_id in self.review_check_deals:
                    self.review_check_deals.remove(deal_id)
                del self.review_deal_times[deal_id]

            return False
    
    def listen_new_reviews(self):
        while True:
            for deal_id in list(self.review_check_deals):
                try:
                    if not self._should_check_review_deal(deal_id):
                        continue
                    
                    try: deal = self.account.get_deal(deal_id)
                    except: continue
                    
                    if deal.review:
                        with self._state_lock:
                            if deal_id in self.review_check_deals:
                                self.review_check_deals.remove(deal_id)

                        try:
                            with self._state_lock:
                                deal.chat = [chat_ for chat_ in self.chats if chat_.id == deal.chat.id][0]
                        except:
                            try: deal.chat = self.account.get_chat(deal.chat.id)
                            except: pass
                        
                        yield NewReviewEvent(deal, deal.chat)
                except:
                    logger.debug(f"Ошибка проверки новых отзывов в сделке {deal_id}: {traceback.format_exc()}")
            time.sleep(1)

    def _wait_for_check_new_chats(self, delay=10):
        sleep_time = delay - (time.time() - self._last_chats_check)
        if sleep_time > 0: 
            time.sleep(sleep_time)

    def _recover_chat_deal_events(self, chat, now):
        # A buyer's next message may already have replaced ITEM_SENT as lastMessage.
        last = chat.last_message
        messages = {last.id: last}
        try:
            history = self.account.get_chat_messages(chat.id, count=12)
            for msg in history.messages:
                if msg.id != last.id or not getattr(last.deal, "id", None):
                    messages[msg.id] = msg
        except Exception as exc:
            logger.debug("Не удалось получить историю чата %s (%s)", chat.id, type(exc).__name__)

        recent = []
        for msg in messages.values():
            if msg.text not in ("{{ITEM_PAID}}", "{{ITEM_SENT}}") or not msg.created_at:
                continue
            created = self._parse_iso(msg.created_at).astimezone(timezone.utc)
            if (now - created).total_seconds() > 90:
                continue
            if msg.text == "{{ITEM_SENT}}" and created < self.started_at:
                continue
            recent.append((created, msg))
        for _, msg in sorted(recent, key=lambda entry: entry[0]):
            yield from self._proccess_new_chat_message(chat, msg)

    def listen_new_deals(self):
        while True:
            try:
                by_event = self._possible_new_chat.wait(timeout=15)
                if by_event:
                    self._possible_new_chat.clear()
                    self._wait_for_check_new_chats()

                possible_chats = []
                now = datetime.now(timezone.utc)

                for _ in range(3):
                    try:
                        if by_event:
                            time.sleep(8) # плеерок может не сразу отобразить актуальные чаты
                        
                        chats = self.account.get_chats(count=15, type=ChatTypes.PM).chats
                        for chat in chats:
                            last_msg = chat.last_message
                            if not last_msg:
                                continue
                            if (now - self._parse_iso(last_msg.created_at).astimezone(timezone.utc)).total_seconds() <= 90:
                                possible_chats.append(chat)

                        if possible_chats:
                            break # если найдены чаты с возможными новыми сделками - останавливаем цикл

                        if not by_event:
                            time.sleep(8)
                    except:
                        pass

                for chat in possible_chats:
                    try:
                        time.sleep(1)
                        yield from self._recover_chat_deal_events(chat, now)
                    except:
                        logger.debug(f"Ошибка получения истории сообщений нового чата {chat.id}: {traceback.format_exc()}")
            except websocket._exceptions.WebSocketException:
                pass
            except:
                logger.debug(f"Ошибка проверки новых сделок: {traceback.format_exc()}")
            
            self._last_chats_check = time.time()

    def listen_deal_statuses(self): # слушает изменения статусов во всех активных сделках
        while True: # TODO: Доработать, проверить ещё раз на баги 
            for chat_id, deals in list(self.active_deals.items()):
                for _ in range(3):
                    try: 
                        msg_list = self.account.get_chat_messages(chat_id, 24)
                        messages = sorted(
                            msg_list.messages, 
                            key=lambda x: self._parse_iso(x.created_at)
                        )
                        break
                    except: 
                        time.sleep(6)
                
                for deal_id, last_status, status_date in deals:
                    try:
                        status_msgs = [
                            msg for msg in messages 
                            if self._parse_iso(msg.created_at) 
                            >= status_date and msg.deal.status
                        ]

                        for msg in status_msgs:
                            msg_date = self._parse_iso(msg.created_at)
                            if msg.deal.status == last_status and msg_date == status_date:
                                continue
                            
                            try: chat = self.account.get_chat(chat_id)
                            except: continue
                            
                            events = self._parse_message_events(msg, chat)
                            for event in events:
                                yield event

                            self._set_active_deal(chat, msg.deal, msg_date)
                    except:
                        logger.debug(f"Ошибка проверки статусов в сделке {deal_id}: {traceback.format_exc()}")
                    time.sleep(8)
            time.sleep(1)

    def listen(
        self, 
        get_new_message_events: bool = True,
        get_new_review_events: bool = True
    ) -> Generator[
        ChatInitializedEvent
        | NewMessageEvent
        | NewDealEvent
        | NewReviewEvent
        | ItemPaidEvent
        | ItemSentEvent
        | DealConfirmedEvent
        | DealRolledBackEvent
        | DealHasProblemEvent
        | DealProblemResolvedEvent
        | DealStatusChangedEvent,
        None,
        None
    ]:
        if not any((get_new_review_events, get_new_message_events)):
            return
        
        self.q = Queue()

        def run(gen):
            for event in gen:
                self.q.put(event)

        if get_new_message_events:
            Thread(target=run, args=(self.listen_new_messages(),), daemon=True).start()
            Thread(target=run, args=(self.listen_new_deals(),), daemon=True).start()
            #Thread(target=run, args=(self.listen_deal_statuses(),), daemon=True).start()
        
        if get_new_review_events:
            Thread(target=run, args=(self.listen_new_reviews(),), daemon=True).start()

        while True:
            yield self.q.get()
