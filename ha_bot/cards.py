import logging
import threading
import time
import uuid

import requests

DEFAULT_CARD_TEMPLATE_ID = "8aebdfb9-28f4-4a98-98f5-396c3dde41a0.schema"
DEFAULT_CARD_CONTENT_KEY = "content"
DEFAULT_API_ENDPOINT = "https://api.dingtalk.com"
DEFAULT_STREAM_INTERVAL = 0.18
DEFAULT_API_TIMEOUT = 15


class NullReplyUI:
    def set_status(self, text):
        return None

    def stream_text(self, text):
        return None

    def finish(self, text):
        return False


class DingTalkStreamingCard:
    def __init__(
        self,
        handler,
        incoming_message,
        template_id=DEFAULT_CARD_TEMPLATE_ID,
        content_key=DEFAULT_CARD_CONTENT_KEY,
        logger=None,
        endpoint=DEFAULT_API_ENDPOINT,
        timeout=DEFAULT_API_TIMEOUT,
    ):
        self.handler = handler
        self.incoming_message = incoming_message
        self.template_id = template_id or DEFAULT_CARD_TEMPLATE_ID
        self.content_key = content_key or DEFAULT_CARD_CONTENT_KEY
        self.logger = logger or logging.getLogger("ha-bot.cards")
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.card_instance_id = ""

    def start(self):
        token = self._access_token()
        if not token:
            return ""
        track_id = uuid.uuid4().hex
        create_body = {
            "cardTemplateId": self.template_id,
            "outTrackId": track_id,
            "cardData": {"cardParamMap": {self.content_key: ""}},
            "callbackType": "STREAM",
            "imGroupOpenSpaceModel": {"supportForward": False},
            "imRobotOpenSpaceModel": {"supportForward": False},
        }
        if not self._request("POST", "/v1.0/card/instances", token, create_body, "create card"):
            return ""
        delivery_body = self._delivery_body(track_id)
        if delivery_body is None:
            self.logger.warning("unsupported or incomplete card delivery target")
            return ""
        if not self._request(
            "POST",
            "/v1.0/card/instances/deliver",
            token,
            delivery_body,
            "deliver card",
        ):
            return ""
        self.card_instance_id = track_id
        return track_id

    def stream(self, text, finalize=False, is_error=False):
        if not self.card_instance_id:
            self.logger.warning("stream card failed: card not started")
            return False
        token = self._access_token()
        if not token:
            return False
        body = {
            "outTrackId": self.card_instance_id,
            "guid": str(uuid.uuid1()),
            "key": self.content_key,
            "content": str(text or ""),
            "isFull": True,
            "isFinalize": bool(finalize),
            "isError": bool(is_error),
        }
        return self._request("PUT", "/v1.0/card/streaming", token, body, "stream card")

    def _delivery_body(self, track_id):
        conversation_type = str(
            getattr(self.incoming_message, "conversation_type", "") or ""
        )
        if conversation_type == "2":
            conversation_id = str(
                getattr(self.incoming_message, "conversation_id", "") or ""
            )
            robot_code = self._robot_code()
            if not conversation_id or not robot_code:
                return None
            return {
                "outTrackId": track_id,
                "openSpaceId": "dtv1.card//IM_GROUP." + conversation_id,
                "userIdType": 1,
                "imGroupOpenDeliverModel": {"robotCode": robot_code},
            }
        staff_id = str(
            getattr(self.incoming_message, "sender_staff_id", "") or ""
        )
        if not staff_id:
            return None
        return {
            "outTrackId": track_id,
            "openSpaceId": "dtv1.card//IM_ROBOT." + staff_id,
            "userIdType": 1,
            "imRobotOpenDeliverModel": {"spaceType": "IM_ROBOT"},
        }

    def _robot_code(self):
        client = getattr(self.handler, "dingtalk_client", None)
        credential = getattr(client, "credential", None)
        return str(getattr(credential, "client_id", "") or "")

    def _access_token(self):
        client = getattr(self.handler, "dingtalk_client", None)
        if client is None:
            self.logger.warning("dingtalk client unavailable for card reply")
            return ""
        try:
            token = client.get_access_token()
        except Exception:
            self.logger.exception("get dingtalk access token failed")
            return ""
        if not token:
            self.logger.warning("dingtalk access token unavailable for card reply")
            return ""
        return str(token)

    def _headers(self, token):
        return {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "x-acs-dingtalk-access-token": token,
        }

    def _request(self, method, path, token, body, action):
        try:
            response = requests.request(
                method,
                self.endpoint + path,
                headers=self._headers(token),
                json=body,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            self.logger.warning("%s failed: %s", action, exc)
            return False
        if response.status_code >= 400:
            self.logger.warning(
                "%s failed status=%s body=%s",
                action,
                response.status_code,
                response.text[:300],
            )
            return False
        return True


class AICardReply:
    def __init__(
        self,
        handler,
        incoming_message,
        template_id=DEFAULT_CARD_TEMPLATE_ID,
        content_key=DEFAULT_CARD_CONTENT_KEY,
        logger=None,
        stream_interval=DEFAULT_STREAM_INTERVAL,
        transport_factory=None,
    ):
        self.handler = handler
        self.incoming_message = incoming_message
        self.template_id = template_id or DEFAULT_CARD_TEMPLATE_ID
        self.content_key = content_key or DEFAULT_CARD_CONTENT_KEY
        self.logger = logger or logging.getLogger("ha-bot.cards")
        self.stream_interval = stream_interval
        self._transport_factory = transport_factory
        self.transport = None
        self.started = False
        self.failed = False
        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._latest_text = None
        self._last_sent_text = None
        self._last_sent_at = 0.0
        self._closed = False
        self._final_text = None
        self._final_ok = False
        self._worker = None

    def start(self):
        if self.started:
            return True
        factory = self._transport_factory or self._default_transport
        try:
            transport = factory()
            card_id = str(transport.start() or "")
        except Exception:
            self.logger.exception("ai card start failed")
            self.failed = True
            return False
        if not card_id:
            self.logger.warning("ai card was not created; falling back to text reply")
            self.failed = True
            return False
        self.transport = transport
        self.started = True
        self._worker = threading.Thread(
            target=self._pump,
            name="ha-bot-card",
            daemon=True,
        )
        self._worker.start()
        self.logger.info("ai card started template=%s", self.template_id)
        self.set_status("正在处理…")
        return True

    def _default_transport(self):
        return DingTalkStreamingCard(
            self.handler,
            self.incoming_message,
            template_id=self.template_id,
            content_key=self.content_key,
            logger=self.logger,
        )

    def set_status(self, text):
        self._publish(str(text or "").strip())

    def stream_text(self, text):
        self._publish(str(text or ""))

    def _publish(self, text):
        if not self.started or self.failed:
            return
        with self._lock:
            if self._closed:
                return
            self._latest_text = text
            self._wakeup.set()

    def _pump(self):
        while True:
            with self._lock:
                if self._final_text is not None:
                    text = self._final_text
                    self._final_text = None
                    is_final = True
                    wait_for = 0.0
                elif self._closed:
                    return
                else:
                    is_final = False
                    text = self._latest_text
                    if text is None or text == self._last_sent_text:
                        wait_for = 0.25
                        text = None
                    else:
                        remaining = self.stream_interval - (
                            time.monotonic() - self._last_sent_at
                        )
                        if remaining > 0:
                            wait_for = remaining
                            text = None
                        else:
                            wait_for = 0.0
                            self._last_sent_at = time.monotonic()
                            self._last_sent_text = text
            if text is None:
                self._wakeup.wait(wait_for)
                self._wakeup.clear()
                continue
            try:
                ok = self.transport.stream(text, finalize=is_final)
            except Exception:
                self.logger.exception("ai card streaming failed; will keep final reply")
                ok = False
            if is_final:
                self._final_ok = bool(ok)
                if ok:
                    self.logger.info("ai card finished chars=%d", len(text))
                return

    def finish(self, text):
        body = str(text or "").strip() or "我这边暂时没有回复内容。"
        if not self.started or self.failed:
            return False
        with self._lock:
            if self._closed:
                return bool(self._final_ok)
            self._final_text = body
            self._closed = True
            self._wakeup.set()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=22.0)
            if worker.is_alive():
                self.logger.warning("ai card worker still busy; final reply not confirmed")
                return False
        return bool(self._final_ok)
