import asyncio
import json
import logging
import uuid

from .llm import LLMClient
from .memory import MemoryStore
from .policy import SYSTEM_PROMPT, parse_arguments, truncate_text
from .tools import CONTROL_TOOLS, TOOL_NAMES, TOOL_SPECS, HomeTools

MAX_TOOL_ROUNDS = 8
MAX_TOOL_CALLS = 8
TOOL_RESULT_MAX_CHARS = 8000
TOOL_LOOP_FALLBACK_TEXT = "这一步有点绕，我先停下来了，你把要求说直白点。"

TOOL_STATUS_TEXTS = {
    "list_devices": "正在翻设备清单…",
    "get_state": "正在查设备状态…",
    "set_climate": "正在调空调…",
    "turn_on_off": "正在开关设备…",
    "control_device": "正在控制设备…",
    "get_time": "正在看时间…",
}


def tool_status_text(name, arguments):
    if name == "set_climate" and isinstance(arguments, dict):
        if arguments.get("hvac_mode") == "off":
            return "正在关空调…"
    return TOOL_STATUS_TEXTS.get(name, "正在处理…")


class NullReplyUI:
    def set_status(self, text):
        pass

    def stream_text(self, text):
        pass

    def finish(self, text):
        pass


def _merge_key(name, arguments):
    if name == "set_climate":
        entity_id = str(arguments.get("entity_id") or "").strip()
        if entity_id:
            return (name, "entity_id", entity_id)
        device_name = str(arguments.get("name") or "").strip().lower()
        area = str(arguments.get("area") or "").strip().lower()
        if device_name or area:
            return (name, "selector", device_name, area)
        return None
    if name == "turn_on_off":
        entity_id = str(arguments.get("entity_id") or "").strip()
        if entity_id:
            return (name, "entity_id", entity_id)
        device_name = str(arguments.get("name") or "").strip().lower()
        area = str(arguments.get("area") or "").strip().lower()
        domain = str(arguments.get("domain") or "").strip().lower()
        if device_name or area or domain:
            return (name, "selector", device_name, area, domain)
        return None
    if name == "control_device":
        action = str(arguments.get("action") or "").strip().lower()
        entity_id = str(arguments.get("entity_id") or "").strip()
        if not action:
            return None
        if entity_id:
            return (name, action, "entity_id", entity_id)
        device_name = str(arguments.get("name") or "").strip().lower()
        area = str(arguments.get("area") or "").strip().lower()
        if device_name or area:
            return (name, action, "selector", device_name, area)
        return None
    return None


def _merge_arguments(name, previous, current):
    merged = dict(previous)
    merged.update(current)
    if name == "set_climate" and str(merged.get("hvac_mode") or "").lower() == "off":
        cleared = dict(merged)
        for key in ("fan_mode", "swing_mode", "temperature"):
            cleared.pop(key, None)
        return cleared
    if name == "control_device":
        old_data = previous.get("data")
        new_data = current.get("data")
        if isinstance(old_data, dict) or isinstance(new_data, dict):
            merged_data = {}
            if isinstance(old_data, dict):
                merged_data.update(old_data)
            if isinstance(new_data, dict):
                merged_data.update(new_data)
            merged["data"] = merged_data
    return merged


def _coalesce_tool_calls(clean_calls, readonly):
    groups = []
    by_key = {}
    for call in clean_calls:
        name = call["function"]["name"]
        raw_arguments = call["function"]["arguments"]
        call_id = call["id"]
        arguments, parse_error = parse_arguments(raw_arguments)
        pre_error = ""
        if parse_error:
            pre_error = "ERROR: " + parse_error
        elif name not in TOOL_NAMES:
            pre_error = "ERROR: 没有这个工具：" + name
        elif readonly and name in CONTROL_TOOLS:
            pre_error = "ERROR: --check 只读模式不允许控制设备"
        if pre_error:
            groups.append(
                {
                    "name": name,
                    "arguments": arguments if isinstance(arguments, dict) else {},
                    "call_ids": [call_id],
                    "pre_error": pre_error,
                }
            )
            continue
        key = _merge_key(name, arguments)
        if key is not None and key in by_key:
            group = by_key[key]
            group["arguments"] = _merge_arguments(
                name,
                group["arguments"],
                arguments,
            )
            group["call_ids"].append(call_id)
            continue
        group = {
            "name": name,
            "arguments": arguments,
            "call_ids": [call_id],
            "pre_error": "",
        }
        groups.append(group)
        if key is not None:
            by_key[key] = group
    return groups


class HomeAssistantAgent:
    def __init__(self, tools: HomeTools, llm: LLMClient, memory=None, logger=None):
        self.tools = tools
        self.llm = llm
        self.memory = memory or tools.memory
        self.logger = logger or logging.getLogger("ha-bot.agent")

    def _build_messages(self, conversation_id, text):
        history, summary = self.memory.get_conversation(conversation_id)
        system_content = SYSTEM_PROMPT
        if summary:
            system_content += "\n更早对话摘要：" + summary
        return [
            {"role": "system", "content": system_content},
            *history,
            {"role": "user", "content": text},
        ]

    async def handle_message(self, conversation_id, text, ui=None):
        ui = ui or NullReplyUI()
        tools = self.tools.clone()
        messages = self._build_messages(conversation_id, text)
        final_reply = await self.run_tool_loop(
            conversation_id,
            messages,
            ui=ui,
            tools=tools,
            user_text=text,
        )
        final_reply = str(final_reply or "").strip() or "刚才脑子空白了，再说一遍？"
        if not final_reply.startswith("脑子卡了一下：") and (
            final_reply != TOOL_LOOP_FALLBACK_TEXT
        ):
            self.memory.append_turn(conversation_id, text, final_reply)
        return final_reply

    async def run_tool_loop(
        self,
        conversation_id,
        messages,
        ui=None,
        max_rounds=MAX_TOOL_ROUNDS,
        readonly=False,
        tools=None,
        user_text="",
    ):
        ui = ui or NullReplyUI()
        tools = tools or self.tools
        total_calls = 0
        executed_any_round = False
        seen_signatures = set()
        consecutive_errors = {}
        for round_index in range(max_rounds):
            def on_content_delta(cumulative_text):
                ui.stream_text(cumulative_text)

            try:
                response = await asyncio.to_thread(
                    self.llm.stream_chat,
                    conversation_id,
                    messages,
                    TOOL_SPECS,
                    on_content_delta=on_content_delta,
                )
            except Exception as exc:
                self.logger.exception("llm call failed round=%s", round_index)
                return "脑子卡了一下：" + str(exc)[:200]
            raw_tool_calls = response.tool_calls
            self.logger.info(
                "llm round=%d elapsed=%.2fs tool_calls=%d finish=%s usage=%s",
                round_index + 1,
                response.elapsed,
                len(raw_tool_calls),
                response.finish_reason,
                response.usage,
            )
            content = response.content
            if not raw_tool_calls:
                return content or "刚才脑子空白了，再说一遍？"
            clean_calls = []
            for call in raw_tool_calls:
                call_id = str(call.get("id") or ("call_" + uuid.uuid4().hex))
                function = call.get("function") or {}
                raw_arguments = function.get("arguments")
                if isinstance(raw_arguments, str):
                    argument_text = raw_arguments
                else:
                    argument_text = json.dumps(raw_arguments or {}, ensure_ascii=False)
                clean_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": str(function.get("name") or ""),
                            "arguments": argument_text,
                        },
                    }
                )
            if not clean_calls:
                return content or "刚才脑子空白了，再说一遍？"
            messages.append(
                {
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": clean_calls,
                }
            )
            groups = _coalesce_tool_calls(clean_calls, readonly)
            results = {}
            executed_any = False
            for group in groups:
                name = group["name"]
                arguments = group["arguments"]
                call_ids = group["call_ids"]
                total_calls += len(call_ids)
                if group["pre_error"]:
                    tool_text = group["pre_error"]
                elif total_calls > MAX_TOOL_CALLS:
                    tool_text = "ERROR: 本轮工具调用次数超过上限"
                else:
                    signature = name + "|" + json.dumps(
                        arguments,
                        sort_keys=True,
                        ensure_ascii=False,
                        default=str,
                    )
                    if signature in seen_signatures:
                        tool_text = (
                            "ERROR: 重复调用同一个工具和相同参数，不会有新结果；"
                            "请换方法或直接回复。"
                        )
                    elif consecutive_errors.get(name, 0) >= 2:
                        tool_text = (
                            "ERROR: 工具 %s 已连续失败 2 次，别再用了，"
                            "换方法或如实告诉用户。" % name
                        )
                    else:
                        seen_signatures.add(signature)
                        executed_any = True
                        ui.set_status(tool_status_text(name, arguments))
                        try:
                            tool_text = await tools.execute(
                                name,
                                arguments,
                                user_text=user_text,
                            )
                        except Exception as exc:
                            self.logger.warning(
                                "tool failed name=%s error=%r", name, exc
                            )
                            tool_text = "ERROR: 工具调用失败：" + str(exc)[:200]
                        if isinstance(tool_text, str) and tool_text.startswith("ERROR"):
                            consecutive_errors[name] = (
                                consecutive_errors.get(name, 0) + 1
                            )
                        else:
                            consecutive_errors[name] = 0
                tool_text = truncate_text(tool_text, TOOL_RESULT_MAX_CHARS)
                self.logger.info(
                    "tool name=%s args=%s result=%s",
                    name,
                    json.dumps(arguments, ensure_ascii=False, default=str)[:500],
                    str(tool_text)[:300].replace("\n", " "),
                )
                for call_id in call_ids:
                    results[call_id] = tool_text
            for call in clean_calls:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": results.get(call["id"], "ERROR: 工具未执行"),
                    }
                )
            if executed_any:
                ui.set_status("正在整理结果…")
                executed_any_round = True
        if executed_any_round:
            ui.set_status("正在整理结果…")
            try:
                response = await asyncio.to_thread(
                    self.llm.stream_chat,
                    conversation_id,
                    messages,
                    None,
                    on_content_delta=lambda cumulative_text: ui.stream_text(
                        cumulative_text
                    ),
                )
            except Exception as exc:
                self.logger.exception("llm final summary failed")
                return "脑子卡了一下：" + str(exc)[:200]
            self.logger.info(
                "llm final summary elapsed=%.2fs finish=%s usage=%s",
                response.elapsed,
                response.finish_reason,
                response.usage,
            )
            summary = str(response.content or "").strip()
            if summary:
                return summary
        return TOOL_LOOP_FALLBACK_TEXT

    async def self_check(self):
        print("HA REST:", self.tools.rest.base_url)
        devices = await self.tools.list_devices()
        print("DEVICES:")
        print("\n".join(devices.splitlines()[:8]))
        state_text = await self.tools.get_state(domain="climate")
        print("CLIMATE:")
        print(state_text)
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "现在客厅空调开着吗？查一下状态，只回答状态。",
            },
        ]
        reply = await self.run_tool_loop(
            "self-check",
            messages,
            readonly=True,
        )
        print("LLM TOOL LOOP:", reply)
