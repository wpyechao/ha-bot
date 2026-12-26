import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests

from .agent import NullReplyUI
from .policy import HELP_TEXT

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.4.10"
ILINK_APP_ID = "bot"
CLIENT_VERSION = (2 << 16) | (4 << 8) | 10
BOT_TYPE = "3"
BASE_INFO = {"channel_version": CHANNEL_VERSION, "bot_agent": "OpenClaw"}

MAX_REPLY_CHARS = 3500
MAX_SEEN_MESSAGES = 300
DEFAULT_LONG_POLL_MS = 35_000
API_TIMEOUT = (10, 15)
CONFIG_TIMEOUT = (5, 10)
QR_POLL_TIMEOUT = (10, 40)
LOGIN_WAIT_SECONDS = 480
MAX_QR_REFRESH = 3
STALE_TOKEN_ERRCODE = -14
STALE_TOKEN_PAUSE_SECONDS = 3600
MAX_CONSECUTIVE_FAILURES = 3
RETRY_DELAY_SECONDS = 2
BACKOFF_DELAY_SECONDS = 30
TYPING_KEEPALIVE_SECONDS = 5
SCAN_INTERVAL_SECONDS = 10
ACK_DELAY_SECONDS = 3.0
COMPLEX_ACK_DELAY_SECONDS = 0.8
ACK_PHRASES = (
    "我看下，稍等",
    "稍等，我瞅一眼",
    "我瞧瞧，马上",
    "等下，我看看",
    "我瞅一眼，稍等哈",
    "稍等，我在弄",
)


def _is_complex_request(text):
    body = str(text or "")
    if any(word in body for word in ("然后", "再帮", "同时", "并且", "顺便", "接着")):
        return True
    device_words = (
        "空调",
        "循环扇",
        "风扇",
        "窗帘",
        "灯",
        "电视",
        "音箱",
        "扫地机",
        "插座",
        "场景",
        "脚本",
    )
    if sum(1 for word in device_words if word in body) >= 2:
        return True
    action_words = (
        "打开",
        "关闭",
        "开一下",
        "关一下",
        "调到",
        "设到",
        "切换",
        "启动",
        "停止",
        "模式",
        "档位",
        "摇头",
        "摆风",
    )
    return sum(1 for word in action_words if word in body) >= 3


def clip_reply(text):
    body = str(text or "").strip()
    if not body:
        body = "我这边暂时没有回复内容。"
    if len(body) > MAX_REPLY_CHARS:
        body = body[:MAX_REPLY_CHARS] + "…"
    return body


def _short_id(value):
    return hashlib.sha1(str(value).encode("utf-8")).hexdigest()[:8]


class WeixinAPIError(RuntimeError):
    pass


class WeixinClient:
    def __init__(self, base_url, token=None):
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.token = (token or "").strip()

    def _url(self, endpoint):
        return self.base_url + "/" + endpoint.lstrip("/")

    @staticmethod
    def _random_uin():
        raw = str(random.getrandbits(32)).encode("utf-8")
        return base64.b64encode(raw).decode("ascii")

    def _post(
        self,
        endpoint,
        payload,
        *,
        timeout=API_TIMEOUT,
        auth=True,
        include_base_info=True,
    ):
        body = dict(payload)
        if include_base_info:
            body["base_info"] = dict(BASE_INFO)
        headers = {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": self._random_uin(),
            "iLink-App-Id": ILINK_APP_ID,
            "iLink-App-ClientVersion": str(CLIENT_VERSION),
        }
        if auth and self.token:
            headers["Authorization"] = "Bearer " + self.token
        response = requests.post(
            self._url(endpoint),
            headers=headers,
            json=body,
            timeout=timeout,
        )
        if response.status_code < 200 or response.status_code >= 300:
            raise WeixinAPIError(
                "HTTP %d from %s" % (response.status_code, endpoint.split("?")[0])
            )
        return self._parse_json(response, endpoint)

    def _get(self, endpoint, *, params=None, timeout=QR_POLL_TIMEOUT):
        headers = {
            "iLink-App-Id": ILINK_APP_ID,
            "iLink-App-ClientVersion": str(CLIENT_VERSION),
        }
        response = requests.get(
            self._url(endpoint),
            headers=headers,
            params=params,
            timeout=timeout,
        )
        if response.status_code < 200 or response.status_code >= 300:
            raise WeixinAPIError(
                "HTTP %d from %s" % (response.status_code, endpoint.split("?")[0])
            )
        return self._parse_json(response, endpoint)

    @staticmethod
    def _parse_json(response, endpoint):
        text = response.text or ""
        if not text.strip():
            raise WeixinAPIError(
                "empty response body from " + endpoint.split("?")[0]
            )
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise WeixinAPIError(
                "invalid json from " + endpoint.split("?")[0]
            ) from exc
        if not isinstance(data, dict):
            raise WeixinAPIError(
                "unexpected response from " + endpoint.split("?")[0]
            )
        return data

    def get_updates(self, cursor, timeout_ms=DEFAULT_LONG_POLL_MS):
        read_timeout = max(float(timeout_ms) / 1000.0, 5.0) + 15.0
        try:
            return self._post(
                "ilink/bot/getupdates",
                {"get_updates_buf": cursor or ""},
                timeout=(10, read_timeout),
            )
        except requests.exceptions.ReadTimeout:
            return {"ret": 0, "msgs": [], "get_updates_buf": cursor or ""}

    def send_message(self, to_user_id, context_token, text, timeout=API_TIMEOUT):
        message = {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": "ha-bot-" + uuid.uuid4().hex,
            "message_type": 2,
            "message_state": 2,
            "item_list": [{"type": 1, "text_item": {"text": text}}],
        }
        if context_token:
            message["context_token"] = context_token
        response = self._post(
            "ilink/bot/sendmessage",
            {"msg": message},
            timeout=timeout,
        )
        ret = response.get("ret")
        if ret not in (None, 0):
            raise WeixinAPIError(
                "sendmessage ret=%s errmsg=%s" % (ret, response.get("errmsg") or "")
            )
        return response

    def get_config(self, user_id, context_token=None, timeout=CONFIG_TIMEOUT):
        payload = {"ilink_user_id": user_id}
        if context_token:
            payload["context_token"] = context_token
        return self._post("ilink/bot/getconfig", payload, timeout=timeout)

    def send_typing(self, user_id, typing_ticket, status, timeout=CONFIG_TIMEOUT):
        self._post(
            "ilink/bot/sendtyping",
            {
                "ilink_user_id": user_id,
                "typing_ticket": typing_ticket,
                "status": status,
            },
            timeout=timeout,
        )

    def notify(self, endpoint, timeout=CONFIG_TIMEOUT):
        return self._post(endpoint, {}, timeout=timeout)


def fetch_qr_code(local_tokens=None):
    client = WeixinClient(DEFAULT_BASE_URL)
    return client._post(
        "ilink/bot/get_bot_qrcode?bot_type=" + BOT_TYPE,
        {"local_token_list": list(local_tokens or [])[:10]},
        timeout=API_TIMEOUT,
        auth=False,
        include_base_info=False,
    )


def poll_qr_status(base_url, qrcode, verify_code=None):
    client = WeixinClient(base_url)
    params = {"qrcode": qrcode}
    if verify_code:
        params["verify_code"] = verify_code
    try:
        return client._get(
            "ilink/bot/get_qrcode_status",
            params=params,
            timeout=QR_POLL_TIMEOUT,
        )
    except (requests.exceptions.RequestException, WeixinAPIError):
        return {"status": "wait"}


@dataclass
class WeixinAccount:
    account_id: str
    bot_token: str
    base_url: str = DEFAULT_BASE_URL
    owner_user_id: str = ""
    get_updates_buf: str = ""
    saved_at: str = ""


def safe_account_id(account_id):
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", str(account_id or "")).strip("-")
    return safe or "account"


def ensure_state_dir(state_dir):
    path = Path(state_dir)
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def load_accounts(state_dir):
    directory = Path(state_dir)
    if not directory.is_dir():
        return []
    logger = logging.getLogger("ha-bot.weixin")
    accounts = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("weixin skip unreadable account file=%s", path.name)
            continue
        if not isinstance(data, dict):
            continue
        token = str(data.get("bot_token") or "").strip()
        account_id = str(data.get("account_id") or "").strip()
        if not token or not account_id:
            continue
        base_url = str(data.get("base_url") or DEFAULT_BASE_URL).strip()
        accounts.append(
            WeixinAccount(
                account_id=account_id,
                bot_token=token,
                base_url=(base_url or DEFAULT_BASE_URL).rstrip("/"),
                owner_user_id=str(data.get("owner_user_id") or "").strip(),
                get_updates_buf=str(data.get("get_updates_buf") or ""),
                saved_at=str(data.get("saved_at") or ""),
            )
        )
    return accounts


def save_account(state_dir, account):
    directory = ensure_state_dir(state_dir)
    account.saved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload = {
        "account_id": account.account_id,
        "bot_token": account.bot_token,
        "base_url": account.base_url,
        "owner_user_id": account.owner_user_id,
        "get_updates_buf": account.get_updates_buf,
        "saved_at": account.saved_at,
    }
    path = directory / (safe_account_id(account.account_id) + ".json")
    temp = path.with_name(path.name + ".%d.tmp" % os.getpid())
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    try:
        os.chmod(temp, 0o600)
    except OSError:
        pass
    os.replace(temp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def remove_stale_accounts(state_dir, keep_account_id, owner_user_id):
    if not owner_user_id:
        return
    directory = Path(state_dir)
    for account in load_accounts(directory):
        if account.account_id == keep_account_id:
            continue
        if account.owner_user_id != owner_user_id:
            continue
        path = directory / (safe_account_id(account.account_id) + ".json")
        try:
            path.unlink()
        except OSError:
            pass


def _print_qr(content, output=print):
    output("用手机微信扫描以下二维码，以继续连接：")
    try:
        import qrcode

        code = qrcode.QRCode(border=1)
        code.add_data(content)
        code.make(fit=True)
        code.print_ascii(invert=True)
    except Exception:
        pass
    output("二维码内容：" + content)


def login_with_qr(
    state_dir,
    *,
    input_fn=input,
    output=print,
    sleep_fn=time.sleep,
    clock=time.monotonic,
):
    logger = logging.getLogger("ha-bot.weixin")
    ensure_state_dir(state_dir)
    local_tokens = [account.bot_token for account in load_accounts(state_dir)][-10:]
    try:
        qr = fetch_qr_code(local_tokens)
    except Exception as exc:
        output("获取二维码失败：" + str(exc)[:200])
        return None
    qrcode_value = str(qr.get("qrcode") or "")
    qr_content = str(qr.get("qrcode_img_content") or "")
    if not qrcode_value or not qr_content:
        output("获取二维码失败：返回内容不完整")
        return None
    _print_qr(qr_content, output)
    base_url = DEFAULT_BASE_URL
    pending_code = ""
    qr_refresh_count = 1
    scanned_printed = False
    deadline = clock() + LOGIN_WAIT_SECONDS
    while clock() < deadline:
        status_response = poll_qr_status(
            base_url,
            qrcode_value,
            pending_code or None,
        )
        status = str(status_response.get("status") or "wait")
        if "need_verifycode" in status:
            prompt = (
                "你输入的数字不匹配，请重新输入："
                if pending_code
                else "输入手机微信显示的数字，以继续连接："
            )
            try:
                pending_code = str(input_fn(prompt) or "").strip()
            except EOFError:
                output("需要输入配对码，但当前无法读取输入。")
                return None
            continue
        if status == "wait":
            sleep_fn(1)
            continue
        if status == "scaned":
            if pending_code:
                pending_code = ""
            if not scanned_printed:
                output("正在验证…")
                scanned_printed = True
            sleep_fn(1)
            continue
        if status in ("expired", "verify_code_blocked"):
            pending_code = ""
            if status == "verify_code_blocked":
                output("多次输入错误，二维码已失效。")
            qr_refresh_count += 1
            if qr_refresh_count > MAX_QR_REFRESH:
                output("二维码多次失效，连接流程已停止。请稍后再试。")
                return None
            output("二维码已过期，正在刷新…")
            local_tokens = [
                account.bot_token for account in load_accounts(state_dir)
            ][-10:]
            try:
                qr = fetch_qr_code(local_tokens)
            except Exception as exc:
                output("刷新二维码失败：" + str(exc)[:200])
                return None
            qrcode_value = str(qr.get("qrcode") or "")
            qr_content = str(qr.get("qrcode_img_content") or "")
            if not qrcode_value or not qr_content:
                output("刷新二维码失败：返回内容不完整")
                return None
            scanned_printed = False
            _print_qr(qr_content, output)
            sleep_fn(1)
            continue
        if status == "scaned_but_redirect":
            redirect_host = str(status_response.get("redirect_host") or "").strip()
            if redirect_host:
                if not redirect_host.startswith(
                    ("http://", "https://")
                ):
                    redirect_host = "https://" + redirect_host
                base_url = redirect_host.rstrip("/")
            sleep_fn(1)
            continue
        if status == "binded_redirect":
            output("这个微信 ClawBot 已经绑定过，无需重复连接。")
            return None
        if status == "confirmed":
            account_id = str(status_response.get("ilink_bot_id") or "").strip()
            bot_token = str(status_response.get("bot_token") or "").strip()
            owner_user_id = str(status_response.get("ilink_user_id") or "").strip()
            saved_base_url = (
                str(status_response.get("baseurl") or "").strip().rstrip("/")
            )
            if not account_id or not bot_token:
                output("登录失败：服务器没有返回完整凭证。")
                return None
            existing = {
                account.account_id: account
                for account in load_accounts(state_dir)
            }
            previous = existing.get(account_id)
            account = WeixinAccount(
                account_id=account_id,
                bot_token=bot_token,
                base_url=saved_base_url or DEFAULT_BASE_URL,
                owner_user_id=owner_user_id,
                get_updates_buf=previous.get_updates_buf if previous else "",
            )
            save_account(state_dir, account)
            remove_stale_accounts(state_dir, account.account_id, owner_user_id)
            output("连接成功，已保存微信账号：%s" % safe_account_id(account_id))
            logger.info("weixin login saved account=%s", safe_account_id(account_id))
            return account
        sleep_fn(1)
    output("登录超时，请重试。")
    return None


async def _sleep_or_stop(seconds, stop_event):
    if stop_event is None:
        await asyncio.sleep(seconds)
        return
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


class WeixinAccountWorker:
    def __init__(self, account, agent, state_dir, logger=None):
        self.account = account
        self.agent = agent
        self.state_dir = Path(state_dir)
        self.logger = logger or logging.getLogger("ha-bot.weixin")
        self.client = WeixinClient(account.base_url, account.bot_token)
        self.label = safe_account_id(account.account_id)
        self._seen_order = deque()
        self._seen_set = set()
        self._last_ack = ""

    def is_duplicate(self, message_id):
        if not message_id:
            return False
        if message_id in self._seen_set:
            return True
        self._seen_set.add(message_id)
        self._seen_order.append(message_id)
        if len(self._seen_order) > MAX_SEEN_MESSAGES:
            self._seen_set.discard(self._seen_order.popleft())
        return False

    async def run(self, stop_event=None):
        await self._notify("ilink/bot/msg/notifystart")
        next_timeout_ms = DEFAULT_LONG_POLL_MS
        failures = 0
        try:
            while not (stop_event and stop_event.is_set()):
                try:
                    response = await asyncio.to_thread(
                        self.client.get_updates,
                        self.account.get_updates_buf,
                        next_timeout_ms,
                    )
                except Exception as exc:
                    failures += 1
                    self.logger.warning(
                        "weixin getUpdates failed account=%s attempt=%d error=%s",
                        self.label,
                        failures,
                        type(exc).__name__,
                    )
                    if failures >= MAX_CONSECUTIVE_FAILURES:
                        failures = 0
                        await _sleep_or_stop(BACKOFF_DELAY_SECONDS, stop_event)
                    else:
                        await _sleep_or_stop(RETRY_DELAY_SECONDS, stop_event)
                    continue
                ret = response.get("ret")
                errcode = response.get("errcode")
                if ret not in (None, 0) or errcode not in (None, 0):
                    if ret == STALE_TOKEN_ERRCODE or errcode == STALE_TOKEN_ERRCODE:
                        self.logger.error(
                            "weixin token stale account=%s pause=%ds",
                            self.label,
                            STALE_TOKEN_PAUSE_SECONDS,
                        )
                        failures = 0
                        await _sleep_or_stop(
                            STALE_TOKEN_PAUSE_SECONDS,
                            stop_event,
                        )
                        continue
                    failures += 1
                    self.logger.warning(
                        "weixin getUpdates rejected account=%s ret=%s errcode=%s attempt=%d",
                        self.label,
                        ret,
                        errcode,
                        failures,
                    )
                    if failures >= MAX_CONSECUTIVE_FAILURES:
                        failures = 0
                        await _sleep_or_stop(BACKOFF_DELAY_SECONDS, stop_event)
                    else:
                        await _sleep_or_stop(RETRY_DELAY_SECONDS, stop_event)
                    continue
                failures = 0
                timeout_ms = response.get("longpolling_timeout_ms")
                if isinstance(timeout_ms, (int, float)) and timeout_ms > 0:
                    next_timeout_ms = int(timeout_ms)
                cursor = response.get("get_updates_buf")
                if (
                    isinstance(cursor, str)
                    and cursor
                    and cursor != self.account.get_updates_buf
                ):
                    self.account.get_updates_buf = cursor
                    await asyncio.to_thread(
                        save_account,
                        self.state_dir,
                        self.account,
                    )
                messages = response.get("msgs")
                if isinstance(messages, list):
                    for message in messages:
                        if not isinstance(message, dict):
                            continue
                        try:
                            await self.handle_message(message)
                        except Exception:
                            self.logger.exception(
                                "weixin failed to handle message account=%s",
                                self.label,
                            )
                        if stop_event and stop_event.is_set():
                            break
        finally:
            await self._notify("ilink/bot/msg/notifystop")

    async def _notify(self, endpoint):
        try:
            response = await asyncio.to_thread(self.client.notify, endpoint)
            ret = response.get("ret")
            if ret not in (None, 0):
                self.logger.warning(
                    "weixin notify rejected account=%s endpoint=%s ret=%s",
                    self.label,
                    endpoint.rsplit("/", 1)[-1],
                    ret,
                )
        except Exception as exc:
            self.logger.warning(
                "weixin notify failed account=%s endpoint=%s error=%s",
                self.label,
                endpoint.rsplit("/", 1)[-1],
                type(exc).__name__,
            )

    async def _send_typing(self, user_id, context_token, stop_typing):
        ticket = ""
        try:
            config = await asyncio.to_thread(
                self.client.get_config,
                user_id,
                context_token,
            )
            if config.get("ret") not in (None, 0):
                return
            ticket = str(config.get("typing_ticket") or "").strip()
            if not ticket:
                return
            while not stop_typing.is_set():
                await asyncio.to_thread(
                    self.client.send_typing,
                    user_id,
                    ticket,
                    1,
                )
                try:
                    await asyncio.wait_for(
                        stop_typing.wait(),
                        timeout=TYPING_KEEPALIVE_SECONDS,
                    )
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        finally:
            if ticket:
                try:
                    await asyncio.to_thread(
                        self.client.send_typing,
                        user_id,
                        ticket,
                        2,
                    )
                except Exception:
                    pass

    @staticmethod
    def _message_id(message):
        message_id = message.get("message_id")
        if message_id is not None and str(message_id).strip():
            return str(message_id).strip()
        items = message.get("item_list")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_id = item.get("msg_id")
                if item_id is not None and str(item_id).strip():
                    return str(item_id).strip()
        return ""

    @staticmethod
    def _extract_text(message):
        items = message.get("item_list")
        has_media = False
        if not isinstance(items, list):
            return "", False
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == 1:
                text_item = item.get("text_item")
                if isinstance(text_item, dict) and text_item.get("text") is not None:
                    return str(text_item.get("text")), has_media
            elif item_type == 3:
                voice_item = item.get("voice_item")
                if isinstance(voice_item, dict) and voice_item.get("text"):
                    return str(voice_item.get("text")), has_media
            elif item_type in (2, 4, 5):
                has_media = True
        return "", has_media

    def identity_reply(self):
        return "\n".join(
            [
                "会话：个人微信单聊",
                "绑定：仅绑定者本人可用",
                "状态：可使用",
            ]
        )

    async def reply_text(self, user_id, context_token, text):
        body = clip_reply(text)
        for attempt in (1, 2):
            try:
                await asyncio.to_thread(
                    self.client.send_message,
                    user_id,
                    context_token,
                    body,
                )
                self.logger.info(
                    "weixin text sent account=%s chars=%d attempt=%d",
                    self.label,
                    len(body),
                    attempt,
                )
                return True
            except Exception as exc:
                self.logger.warning(
                    "weixin send failed account=%s attempt=%d error=%s",
                    self.label,
                    attempt,
                    type(exc).__name__,
                )
                if attempt == 1:
                    await asyncio.sleep(1)
        return False

    async def _send_ack_after(self, delay, user_id, context_token, stop_ack):
        try:
            await asyncio.wait_for(stop_ack.wait(), timeout=delay)
            return
        except asyncio.TimeoutError:
            pass
        if stop_ack.is_set():
            return
        choices = [item for item in ACK_PHRASES if item != self._last_ack]
        phrase = random.choice(choices or list(ACK_PHRASES))
        self._last_ack = phrase
        try:
            await asyncio.to_thread(
                self.client.send_message,
                user_id,
                context_token,
                phrase,
                (5, 8),
            )
            self.logger.info(
                "weixin ack sent account=%s text=%s",
                self.label,
                phrase,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.warning(
                "weixin ack failed account=%s error=%s",
                self.label,
                type(exc).__name__,
            )

    async def handle_message(self, message):
        if message.get("group_id"):
            self.logger.info(
                "weixin group message ignored account=%s",
                self.label,
            )
            return
        message_type = message.get("message_type")
        if message_type is not None and message_type != 1:
            return
        user_id = str(message.get("from_user_id") or "").strip()
        if not user_id:
            self.logger.warning(
                "weixin message missing sender account=%s",
                self.label,
            )
            return
        if self.account.owner_user_id and user_id != self.account.owner_user_id:
            self.logger.info(
                "weixin unauthorized sender ignored account=%s user=#%s",
                self.label,
                _short_id(user_id),
            )
            return
        message_id = self._message_id(message)
        if self.is_duplicate(message_id):
            self.logger.debug(
                "weixin duplicate message ignored account=%s id=#%s",
                self.label,
                _short_id(message_id),
            )
            return
        text, _ = self._extract_text(message)
        context_token = str(message.get("context_token") or "")
        self.logger.info(
            "weixin incoming account=%s user=#%s text=%s",
            self.label,
            _short_id(user_id),
            text[:200],
        )
        stripped = text.strip()
        if not stripped:
            await self.reply_text(
                user_id,
                context_token,
                "我现在只认文字，发句话试试，比如：客厅空调开到26度。",
            )
            return
        command = stripped.lower().strip("?？!！。.,，~～ ")
        if command in ("/id", "我是谁", "whoami", "id") or command.startswith(
            "我是谁"
        ):
            await self.reply_text(user_id, context_token, self.identity_reply())
            return
        if command in ("帮助", "/help", "help", "怎么用"):
            await self.reply_text(user_id, context_token, HELP_TEXT)
            return
        conversation_id = "weixin:%s:%s" % (
            self.account.account_id,
            user_id,
        )
        started = time.monotonic()
        stop_typing = asyncio.Event()
        typing_task = asyncio.create_task(
            self._send_typing(user_id, context_token, stop_typing)
        )
        stop_ack = asyncio.Event()
        ack_delay = (
            COMPLEX_ACK_DELAY_SECONDS
            if _is_complex_request(stripped)
            else ACK_DELAY_SECONDS
        )
        ack_task = asyncio.create_task(
            self._send_ack_after(
                ack_delay,
                user_id,
                context_token,
                stop_ack,
            )
        )
        try:
            reply = await self.agent.handle_message(
                conversation_id,
                stripped,
                NullReplyUI(),
            )
        except Exception as exc:
            self.logger.exception(
                "weixin handle message failed account=%s",
                self.label,
            )
            reply = "哎，出错了：" + str(exc)[:250]
        finally:
            stop_typing.set()
            stop_ack.set()
            try:
                await asyncio.wait_for(
                    asyncio.shield(typing_task),
                    timeout=5,
                )
            except (asyncio.TimeoutError, asyncio.CancelledError):
                typing_task.cancel()
            except Exception:
                pass
            try:
                await asyncio.wait_for(
                    asyncio.shield(ack_task),
                    timeout=5,
                )
            except (asyncio.TimeoutError, asyncio.CancelledError):
                ack_task.cancel()
            except Exception:
                pass
        reply = clip_reply(reply)
        delivered = await self.reply_text(user_id, context_token, reply)
        self.logger.info(
            "weixin final reply account=%s elapsed=%.2fs chars=%d delivered=%s text=%s",
            self.label,
            time.monotonic() - started,
            len(reply),
            delivered,
            reply[:300].replace("\n", " "),
        )


async def run_weixin_workers(state_dir, agent, stop_event=None, logger=None):
    logger = logger or logging.getLogger("ha-bot.weixin")
    state_path = Path(state_dir)
    workers = {}
    logged_empty = False
    try:
        while not (stop_event and stop_event.is_set()):
            try:
                accounts = await asyncio.to_thread(load_accounts, state_path)
            except Exception:
                logger.exception("weixin failed to scan state dir")
                accounts = []
            if not accounts and not logged_empty:
                logger.info(
                    "weixin no bound accounts state_dir=%s; waiting for binding",
                    state_path,
                )
                logged_empty = True
            for account in accounts:
                if account.account_id in workers:
                    continue
                worker = WeixinAccountWorker(
                    account,
                    agent,
                    state_path,
                    logger=logger,
                )
                task = asyncio.create_task(
                    worker.run(stop_event),
                    name="weixin-" + worker.label,
                )
                workers[account.account_id] = (worker, task)
                logger.info("weixin worker started account=%s", worker.label)
            for account_id, (worker, task) in list(workers.items()):
                if not task.done():
                    continue
                workers.pop(account_id, None)
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None:
                    logger.error(
                        "weixin worker exited account=%s error=%r",
                        worker.label,
                        exc,
                    )
                else:
                    logger.warning(
                        "weixin worker exited account=%s",
                        worker.label,
                    )
            if stop_event and stop_event.is_set():
                break
            await _sleep_or_stop(SCAN_INTERVAL_SECONDS, stop_event)
    finally:
        tasks = [task for _, task in workers.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
