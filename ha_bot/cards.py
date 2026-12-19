import logging
import threading
import time

DEFAULT_CARD_TITLE = "HA 管家"
DEFAULT_STREAM_INTERVAL = 0.18


class NullReplyUI:
    def set_status(self, text):
        return None

    def stream_text(self, text):
        return None

    def finish(self, text):
        return False


class AICardReply:
    def __init__(
        self,
        handler,
        incoming_message,
        title=DEFAULT_CARD_TITLE,
        logger=None,
        stream_interval=DEFAULT_STREAM_INTERVAL,
    ):
        self.handler = handler
        self.incoming_message = incoming_message
        self.title = title
        self.logger = logger or logging.getLogger("ha-bot.cards")
        self.stream_interval = stream_interval
        self.card = None
        self.started = False
        self.failed = False
        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._latest_text = None
        self._last_sent_text = None
        self._last_sent_at = 0.0
        self._closed = False
        self._worker = None

    def start(self):
        if self.started:
            return True
        try:
            card = self.handler.ai_markdown_card_start(
                self.incoming_message,
                title=self.title,
            )
        except Exception:
            self.logger.exception("ai card start failed")
            self.failed = True
            return False
        card_id = str(getattr(card, "card_instance_id", "") or "")
        if card is None or not card_id:
            self.logger.warning("ai card was not created; falling back to text reply")
            self.failed = True
            return False
        self.card = card
        self.started = True
        self._worker = threading.Thread(
            target=self._pump,
            name="ha-bot-card",
            daemon=True,
        )
        self._worker.start()
        self.logger.info("ai card started")
        return True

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
                if self._closed:
                    return
                text = self._latest_text
                if text is None or text == self._last_sent_text:
                    wait_for = 0.25
                    text = None
                else:
                    remaining = self.stream_interval - (time.monotonic() - self._last_sent_at)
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
                self.card.ai_streaming(text, append=False)
            except Exception:
                self.logger.exception("ai card streaming failed; will keep final reply")

    def finish(self, text):
        body = str(text or "").strip() or "我这边暂时没有回复内容。"
        if not self.started or self.failed:
            return False
        with self._lock:
            self._closed = True
            self._wakeup.set()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
            if worker.is_alive():
                self.logger.warning("ai card worker still busy; finalizing anyway")
        try:
            self.card.ai_finish(body)
            self.logger.info("ai card finished chars=%d", len(body))
            return True
        except Exception:
            self.logger.exception("ai card finish failed")
            self.failed = True
            return False
