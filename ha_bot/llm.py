import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass

import requests

LOG = logging.getLogger("ha-bot.llm")


class LLMError(Exception):
    pass


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[dict]
    elapsed: float
    finish_reason: str | None
    usage: dict


def content_to_text(value):
    if value is None:
        return ""
    if isinstance(value, list):
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in value
        )
    return str(value)


def usage_summary(usage):
    usage = usage or {}
    return {
        "prompt": usage.get("prompt_tokens"),
        "completion": usage.get("completion_tokens"),
    }


def normalize_tool_calls(raw_calls):
    calls = []
    for call in raw_calls or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        raw_arguments = function.get("arguments")
        if isinstance(raw_arguments, str):
            argument_text = raw_arguments
        else:
            argument_text = json.dumps(raw_arguments or {}, ensure_ascii=False)
        calls.append(
            {
                "id": str(call.get("id") or ""),
                "type": str(call.get("type") or "function"),
                "function": {
                    "name": str(function.get("name") or ""),
                    "arguments": argument_text,
                },
            }
        )
    return calls


def iter_sse_payloads(response):
    pending = []
    for raw_line in response.iter_lines(chunk_size=512, decode_unicode=False):
        if raw_line is None:
            continue
        if isinstance(raw_line, bytes):
            line = raw_line.decode("utf-8", errors="replace")
        else:
            line = str(raw_line)
        if line == "":
            if pending:
                yield "\n".join(pending)
                pending.clear()
            continue
        if line.startswith(":"):
            continue
        field, separator, value = line.partition(":")
        if not separator or field != "data":
            continue
        if value.startswith(" "):
            value = value[1:]
        if pending:
            candidate = "\n".join(pending)
            if candidate.strip() == "[DONE]":
                yield candidate
                pending.clear()
            else:
                try:
                    json.loads(candidate)
                except json.JSONDecodeError:
                    pending.append(value)
                    continue
                yield candidate
                pending.clear()
        pending.append(value)
    if pending:
        yield "\n".join(pending)


class LLMClient:
    def __init__(self, base_url, api_key, model):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.sessions = {}
        self.sessions_lock = threading.Lock()

    def session_id(self, conversation_key):
        with self.sessions_lock:
            if conversation_key not in self.sessions:
                self.sessions[conversation_key] = str(
                    uuid.uuid5(uuid.NAMESPACE_URL, "dingtalk-ha-bot:" + str(conversation_key))
                )
            return self.sessions[conversation_key]

    def stream_chat(
        self,
        conversation_key,
        messages,
        tools=None,
        on_content_delta=None,
        temperature=0.2,
        max_tokens=1200,
    ):
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
            "User-Agent": "dingtalk-ha-bot/1.0",
            "x-opencode-session": self.session_id(conversation_key),
        }
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
            payload["reasoning_effort"] = "low"
        started = time.monotonic()
        try:
            response = requests.post(
                self.base_url + "/chat/completions",
                headers=headers,
                json=payload,
                timeout=(10, 60),
                stream=True,
            )
        except requests.RequestException as exc:
            raise LLMError(f"LLM 请求失败: {exc}") from exc
        try:
            if response.status_code >= 400:
                raise LLMError(f"LLM HTTP {response.status_code}: {response.text[:300]}")
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in content_type:
                return self._parse_json_response(response, started, on_content_delta)
            return self._read_stream_response(response, started, on_content_delta)
        finally:
            response.close()

    def _parse_json_response(self, response, started, on_content_delta):
        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice["message"]
            if not isinstance(message, dict):
                raise TypeError("message 不是对象")
            content = content_to_text(message.get("content")).strip()
            tool_calls = normalize_tool_calls(message.get("tool_calls"))
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"LLM 响应解析失败: {exc}") from exc
        if content and not tool_calls and on_content_delta is not None:
            self._emit_content(on_content_delta, content)
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            elapsed=time.monotonic() - started,
            finish_reason=choice.get("finish_reason"),
            usage=usage_summary(data.get("usage")),
        )

    def _read_stream_response(self, response, started, on_content_delta):
        content_parts = []
        tool_buffers = {}
        finish_reason = None
        usage = {}
        saw_payload = False
        saw_done = False
        try:
            for payload in iter_sse_payloads(response):
                data = payload.strip()
                if not data:
                    continue
                if data == "[DONE]":
                    saw_done = True
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    LOG.warning("ignoring malformed llm stream chunk: %s", data[:120])
                    continue
                if not isinstance(chunk, dict):
                    continue
                saw_payload = True
                if chunk.get("error"):
                    raise LLMError("LLM 流返回错误：" + str(chunk["error"])[:300])
                if isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                if not isinstance(choice, dict):
                    continue
                if choice.get("finish_reason"):
                    finish_reason = str(choice.get("finish_reason"))
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    continue
                piece = delta.get("content")
                if isinstance(piece, list):
                    piece = content_to_text(piece)
                if piece:
                    content_parts.append(str(piece))
                    if on_content_delta is not None and not tool_buffers:
                        self._emit_content(on_content_delta, "".join(content_parts))
                for call_delta in delta.get("tool_calls") or []:
                    self._merge_tool_call_delta(tool_buffers, call_delta)
        except requests.RequestException as exc:
            raise LLMError(f"LLM 流读取失败: {exc}") from exc
        if not saw_payload and not saw_done and not content_parts and not tool_buffers:
            raise LLMError("LLM 流意外结束")
        tool_calls = [tool_buffers[index] for index in sorted(tool_buffers)]
        return LLMResponse(
            content="".join(content_parts).strip(),
            tool_calls=tool_calls,
            elapsed=time.monotonic() - started,
            finish_reason=finish_reason,
            usage=usage_summary(usage),
        )

    @staticmethod
    def _merge_tool_call_delta(tool_buffers, call_delta):
        if not isinstance(call_delta, dict):
            return
        index = call_delta.get("index", 0)
        if not isinstance(index, int):
            index = 0
        buffer = tool_buffers.setdefault(
            index,
            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
        )
        call_id = call_delta.get("id")
        if call_id:
            buffer["id"] = str(call_id)
        call_type = call_delta.get("type")
        if call_type:
            buffer["type"] = str(call_type)
        function = call_delta.get("function")
        if not isinstance(function, dict):
            return
        name = function.get("name")
        if name:
            name = str(name)
            current = buffer["function"]["name"]
            if not current:
                buffer["function"]["name"] = name
            elif current == name or current.endswith(name):
                pass
            elif not name.startswith(current):
                buffer["function"]["name"] = current + name
        arguments = function.get("arguments")
        if arguments is not None:
            if isinstance(arguments, str):
                buffer["function"]["arguments"] += arguments
            else:
                buffer["function"]["arguments"] += json.dumps(arguments, ensure_ascii=False)

    @staticmethod
    def _emit_content(callback, text):
        try:
            callback(text)
        except Exception:
            LOG.exception("llm content callback failed")
