import asyncio
import threading
import time
from collections import deque

import dingtalk_stream
import requests

from .agent import HomeAssistantAgent
from .cards import (
    DEFAULT_CARD_CONTENT_KEY,
    DEFAULT_CARD_TEMPLATE_ID,
    AICardReply,
    NullReplyUI,
)
from .config import Config
from .policy import HELP_TEXT

MAX_REPLY_CHARS = 3500


def clip_reply(text):
    body = str(text or "").strip()
    if not body:
        body = "我这边暂时没有回复内容。"
    if len(body) > MAX_REPLY_CHARS:
        body = body[:MAX_REPLY_CHARS] + "…"
    return body


class HomeAssistantBot(dingtalk_stream.ChatbotHandler):
    def __init__(self, config: Config, agent: HomeAssistantAgent):
        super().__init__()
        self.config = config
        self.agent = agent
        self.allowed_staff_ids = config.allowed_staff_ids
        self.locks = {}
        self.locks_guard = threading.Lock()
        self.seen_order = deque()
        self.seen_set = set()
        self.seen_guard = threading.Lock()
        self.background_tasks = set()

    async def process(self, callback):
        try:
            incoming_message = dingtalk_stream.ChatbotMessage.from_dict(callback.data)
            text = ""
            if incoming_message.message_type == "text" and incoming_message.text is not None:
                text = str(incoming_message.text.content or "").strip()
            task = asyncio.create_task(
                asyncio.to_thread(self.handle_incoming, incoming_message, text)
            )
            self.background_tasks.add(task)
            task.add_done_callback(self.background_tasks.discard)
            return dingtalk_stream.AckMessage.STATUS_OK, "OK"
        except Exception:
            self.logger.exception("failed to accept message")
            return dingtalk_stream.AckMessage.STATUS_SYSTEM_EXCEPTION, "error"

    def is_duplicate(self, message_id):
        if not message_id:
            return False
        with self.seen_guard:
            if message_id in self.seen_set:
                return True
            self.seen_set.add(message_id)
            self.seen_order.append(message_id)
            if len(self.seen_order) > 300:
                old = self.seen_order.popleft()
                self.seen_set.discard(old)
            return False

    def get_conversation_lock(self, conversation_id):
        with self.locks_guard:
            if conversation_id not in self.locks:
                self.locks[conversation_id] = threading.Lock()
            return self.locks[conversation_id]

    def open_card(self, incoming_message):
        if not self.config.ai_card_enabled:
            return None
        card = AICardReply(
            self,
            incoming_message,
            template_id=self.config.ai_card_template_id or DEFAULT_CARD_TEMPLATE_ID,
            content_key=self.config.ai_card_content_key or DEFAULT_CARD_CONTENT_KEY,
            logger=self.logger,
        )
        if card.start():
            return card
        return None

    def send_reply(self, text, incoming_message):
        body = clip_reply(text)
        webhook = incoming_message.session_webhook
        if not webhook:
            self.logger.error("missing sessionWebhook, reply dropped")
            return
        try:
            response = requests.post(
                webhook,
                headers={"Content-Type": "application/json"},
                json={"msgtype": "text", "text": {"content": body}},
                timeout=15,
            )
            if response.status_code >= 400:
                self.logger.error(
                    "reply failed status=%s body=%s",
                    response.status_code,
                    response.text[:300],
                )
            else:
                self.logger.info(
                    "reply sent chars=%d status=%s",
                    len(body),
                    response.status_code,
                )
        except requests.RequestException:
            self.logger.exception("reply request failed")

    def handle_incoming(self, incoming_message, text):
        staff_id = str(incoming_message.sender_staff_id or "")
        sender_id = str(incoming_message.sender_id or "")
        nick = str(incoming_message.sender_nick or "")
        conversation_id = str(
            incoming_message.conversation_id or staff_id or sender_id or "default"
        )
        message_id = str(incoming_message.message_id or "")

        if self.is_duplicate(message_id):
            self.logger.info("duplicate message ignored id=%s", message_id)
            return
        if (
            self.allowed_staff_ids
            and staff_id not in self.allowed_staff_ids
            and sender_id not in self.allowed_staff_ids
        ):
            self.logger.warning(
                "blocked staff=%s sender=%s nick=%s text=%s",
                staff_id,
                sender_id,
                nick,
                text[:100],
            )
            self.send_reply(
                "你不在白名单里，暂时不能用。staffId：" + (staff_id or sender_id),
                incoming_message,
            )
            return

        self.logger.info(
            "incoming staff=%s sender=%s nick=%s conversation=%s text=%s",
            staff_id,
            sender_id,
            nick,
            conversation_id,
            text[:200],
        )
        if not text:
            self.send_reply(
                "我现在只认文字，发句话试试，比如：客厅空调开到26度。",
                incoming_message,
            )
            return

        command = text.strip().lower().strip("?？!！。.,，~～ ")
        if command in ("/id", "我是谁", "whoami", "id") or command.startswith("我是谁"):
            self.send_reply(
                "staffId："
                + (staff_id or "无")
                + "\n昵称："
                + (nick or "无")
                + "\n会话ID："
                + conversation_id,
                incoming_message,
            )
            return
        if command in ("帮助", "/help", "help", "怎么用"):
            self.send_reply(HELP_TEXT, incoming_message)
            return

        conversation_lock = self.get_conversation_lock(conversation_id)
        with conversation_lock:
            started = time.monotonic()
            card = self.open_card(incoming_message)
            ui = card if card is not None else NullReplyUI()
            try:
                reply = asyncio.run(
                    self.agent.handle_message(conversation_id, text, ui)
                )
            except Exception as exc:
                self.logger.exception("handle message failed")
                reply = "哎，出错了：" + str(exc)[:250]
            reply = clip_reply(reply)
            delivered = card.finish(reply) if card is not None else False
            if not delivered:
                self.send_reply(reply, incoming_message)
            self.logger.info(
                "final reply elapsed=%.2fs text=%s",
                time.monotonic() - started,
                reply[:300].replace("\n", " "),
            )
