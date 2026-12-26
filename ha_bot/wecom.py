import asyncio
import logging
import time
from collections import deque

from wecom_aibot_sdk import WSClient, WSClientOptions, generate_req_id

from .policy import HELP_TEXT

MAX_REPLY_CHARS = 3500
MAX_SEEN_MESSAGES = 300
DEFAULT_STREAM_INTERVAL = 0.25
AUTH_TIMEOUT_SECONDS = 20


def clip_reply(text):
    body = str(text or "").strip()
    if not body:
        body = "我这边暂时没有回复内容。"
    if len(body) > MAX_REPLY_CHARS:
        body = body[:MAX_REPLY_CHARS] + "…"
    return body


class _SDKLogger:
    def __init__(self, logger):
        self._logger = logger

    def debug(self, message, *args):
        self._logger.debug(message, *args)

    def info(self, message, *args):
        self._logger.info(message, *args)

    def warn(self, message, *args):
        self._logger.warning(message, *args)

    def error(self, message, *args):
        self._logger.error(message, *args)


class WeComReplyUI:
    def __init__(
        self,
        client,
        frame,
        chatid,
        logger=None,
        stream_interval=DEFAULT_STREAM_INTERVAL,
    ):
        self.client = client
        self.frame = frame
        self.chatid = chatid
        self.logger = logger or logging.getLogger("ha-bot.wecom")
        self.stream_interval = stream_interval
        self.stream_id = generate_req_id("stream")
        self._loop = asyncio.get_running_loop()
        self._wakeup = asyncio.Event()
        self._latest_text = ""
        self._last_sent_text = None
        self._last_sent_at = 0.0
        self._final_text = None
        self._closed = False
        self._streaming = True
        self._delivered = False
        self._task = None

    async def start(self, status):
        self._task = asyncio.create_task(self._pump())
        ok = await self._try_stream(status, finish=False)
        if ok:
            self._last_sent_text = status
            self._last_sent_at = time.monotonic()
        else:
            self._streaming = False
        return self

    def set_status(self, text):
        self._publish(str(text or "").strip())

    def stream_text(self, text):
        self._publish(str(text or ""))

    def _publish(self, text):
        if self._closed:
            return
        try:
            self._loop.call_soon_threadsafe(self._publish_on_loop, text)
        except RuntimeError:
            pass

    def _publish_on_loop(self, text):
        if self._closed:
            return
        self._latest_text = text
        self._wakeup.set()

    async def _try_stream(self, text, finish):
        try:
            await self.client.reply_stream(
                self.frame,
                self.stream_id,
                text,
                finish=finish,
            )
            return True
        except Exception:
            self.logger.exception("wecom stream reply failed finish=%s", finish)
            return False

    async def _pump(self):
        while True:
            await self._wakeup.wait()
            self._wakeup.clear()
            if self._closed:
                break
            if not self._streaming:
                continue
            text = self._latest_text
            if not text or text == self._last_sent_text:
                continue
            remaining = self.stream_interval - (
                time.monotonic() - self._last_sent_at
            )
            if remaining > 0:
                await asyncio.sleep(remaining)
                if self._closed:
                    break
                text = self._latest_text
                if not text or text == self._last_sent_text:
                    continue
            ok = await self._try_stream(text, finish=False)
            if not ok:
                self._streaming = False
                continue
            self._last_sent_text = text
            self._last_sent_at = time.monotonic()
        if self._final_text is not None:
            await self._send_final(self._final_text)

    async def _send_final(self, text):
        if self._streaming:
            ok = await self._try_stream(text, finish=True)
            if ok:
                self._delivered = True
                self.logger.info("wecom stream finished chars=%d", len(text))
                return
        try:
            await self.client.send_message(
                self.chatid,
                {
                    "msgtype": "markdown",
                    "markdown": {"content": text},
                },
            )
            self._delivered = True
            self.logger.info("wecom final fallback sent chars=%d", len(text))
        except Exception:
            self.logger.exception("wecom final fallback failed")

    async def finish(self, text):
        if self._closed:
            if self._task is not None:
                await self._task
            return self._delivered
        self._final_text = clip_reply(text)
        self._closed = True
        self._wakeup.set()
        if self._task is not None:
            await self._task
        else:
            await self._send_final(self._final_text)
        return self._delivered


class WeComHomeAssistantBot:
    def __init__(self, config, agent, client=None, logger=None):
        self.config = config
        self.agent = agent
        self.logger = logger or logging.getLogger("ha-bot.wecom")
        self._locks = {}
        self._seen_order = deque()
        self._seen_set = set()
        self._authenticated = None
        self._stop_event = None
        if client is None:
            options = WSClientOptions(
                bot_id=config.wecom_bot_id,
                secret=config.wecom_bot_secret,
                max_reconnect_attempts=-1,
                logger=_SDKLogger(self.logger),
            )
            client = WSClient(options)
        self.client = client
        self.client.on("message.text", self.handle_text)
        self.client.on("authenticated", self.handle_authenticated)
        self.client.on("event.disconnected_event", self.handle_kicked)

    async def handle_authenticated(self, frame):
        self.logger.info("wecom long connection authenticated")
        if self._authenticated is not None:
            self._authenticated.set()

    async def handle_kicked(self, frame):
        self.logger.warning("wecom bot was replaced by another connection")
        if self._stop_event is not None:
            self._stop_event.set()

    def run_forever(self):
        asyncio.run(self._run())

    async def _run(self):
        self._authenticated = asyncio.Event()
        self._stop_event = asyncio.Event()
        try:
            await self.client.connect_async()
            try:
                await asyncio.wait_for(
                    self._authenticated.wait(),
                    timeout=AUTH_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError as exc:
                raise RuntimeError("WeCom authentication timed out") from exc
            await self._stop_event.wait()
        finally:
            await self.client.disconnect()

    def is_duplicate(self, message_id):
        if not message_id:
            return False
        if message_id in self._seen_set:
            return True
        self._seen_set.add(message_id)
        self._seen_order.append(message_id)
        if len(self._seen_order) > MAX_SEEN_MESSAGES:
            old = self._seen_order.popleft()
            self._seen_set.discard(old)
        return False

    def get_conversation_lock(self, conversation_id):
        if conversation_id not in self._locks:
            self._locks[conversation_id] = asyncio.Lock()
        return self._locks[conversation_id]

    def identity_reply(self, userid):
        return "\n".join(
            [
                "userid：" + userid,
                "会话：企业微信单聊",
                "状态：可使用",
            ]
        )

    async def reply_text(self, frame, userid, text):
        body = clip_reply(text)
        try:
            await self.client.reply_stream(
                frame,
                generate_req_id("stream"),
                body,
                finish=True,
            )
            self.logger.info("wecom text reply sent chars=%d", len(body))
            return True
        except Exception:
            self.logger.exception("wecom text reply failed")
        try:
            await self.client.send_message(
                userid,
                {
                    "msgtype": "markdown",
                    "markdown": {"content": body},
                },
            )
            self.logger.info("wecom text fallback sent chars=%d", len(body))
            return True
        except Exception:
            self.logger.exception("wecom text fallback failed")
            return False

    async def handle_text(self, frame):
        body = frame.body if isinstance(frame.body, dict) else {}
        if str(body.get("msgtype") or "") != "text":
            return
        message_id = str(body.get("msgid") or "")
        if self.is_duplicate(message_id):
            self.logger.info("duplicate message ignored id=%s", message_id)
            return
        sender = body.get("from")
        userid = ""
        if isinstance(sender, dict):
            userid = str(sender.get("userid") or "")
        if not userid:
            userid = str(body.get("from_userid") or "")
        chattype = str(body.get("chattype") or "single").lower()
        if chattype != "single":
            self.logger.warning(
                "group message ignored userid=%s chatid=%s",
                userid,
                body.get("chatid") or "",
            )
            return
        if not userid:
            self.logger.warning("wecom message missing userid id=%s", message_id)
            return
        text_obj = body.get("text")
        text = ""
        if isinstance(text_obj, dict):
            text = str(text_obj.get("content") or "").strip()
        try:
            await self.handle_incoming(frame, userid, text)
        except Exception:
            self.logger.exception("failed to handle wecom message")
            await self.reply_text(frame, userid, "哎，处理消息时出错了。")

    async def handle_incoming(self, frame, userid, text):
        self.logger.info("incoming userid=%s text=%s", userid, text[:200])
        command = text.strip().lower().strip("?？!！。.,，~～ ")
        if (
            command in ("/id", "我是谁", "whoami", "id")
            or command.startswith("我是谁")
        ):
            await self.reply_text(frame, userid, self.identity_reply(userid))
            return
        if not text:
            await self.reply_text(
                frame,
                userid,
                "我现在只认文字，发句话试试，比如：客厅空调开到26度。",
            )
            return
        if command in ("帮助", "/help", "help", "怎么用"):
            await self.reply_text(frame, userid, HELP_TEXT)
            return
        conversation_id = "wecom:" + userid
        conversation_lock = self.get_conversation_lock(conversation_id)
        async with conversation_lock:
            started = time.monotonic()
            ui = WeComReplyUI(
                self.client,
                frame,
                userid,
                logger=self.logger,
            )
            await ui.start("正在处理…")
            try:
                reply = await self.agent.handle_message(
                    conversation_id,
                    text,
                    ui,
                )
            except Exception as exc:
                self.logger.exception("handle message failed")
                reply = "哎，出错了：" + str(exc)[:250]
            reply = clip_reply(reply)
            delivered = await ui.finish(reply)
            if not delivered:
                await self.reply_text(frame, userid, reply)
            self.logger.info(
                "final reply elapsed=%.2fs chars=%d text=%s",
                time.monotonic() - started,
                len(reply),
                reply[:300].replace("\n", " "),
            )
