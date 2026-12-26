import asyncio
import json
import logging
import threading
import uuid
from collections import deque

from .llm import LLMClient
from .mcp_client import HomeAssistantMCP
from .policy import (
    ALLOWED_MCP_TOOLS,
    SYSTEM_PROMPT,
    parse_arguments,
    truncate_text,
    validate_tool_call,
)

HISTORY_MAX_MESSAGES = 10
HISTORY_ITEM_MAX_CHARS = 300
MAX_TOOL_ROUNDS = 8
MAX_TOOL_CALLS = 6
TOOL_RESULT_MAX_CHARS = 8000
TOOL_LOOP_FALLBACK_TEXT = "这一步有点绕，我先停下来了，你把要求说直白点。"

TOOL_STATUS_TEXTS = {
    "homeassistant__GetLiveContext": "正在查设备状态…",
    "homeassistant__search_actions": "正在确认能怎么操作…",
    "homeassistant__call_action": "正在操作设备…",
    "search__search": "正在找设备…",
    "llm__GetDateTime": "正在看时间…",
    "intent__HassTurnOn": "正在打开设备…",
    "intent__HassTurnOff": "正在关闭设备…",
    "intent__HassSetPosition": "正在调设备位置…",
    "intent__HassStopMoving": "正在让设备停下…",
    "climate__HassClimateSetTemperature": "正在调空调温度…",
    "light__HassLightSet": "正在调灯光…",
    "fan__HassFanSetSpeed": "正在调风速…",
    "media_player__HassMediaUnpause": "正在继续播放…",
    "media_player__HassMediaPause": "正在暂停播放…",
    "media_player__HassMediaNext": "正在切下一首…",
    "media_player__HassMediaPrevious": "正在切上一首…",
    "media_player__HassSetVolume": "正在调音量…",
    "media_player__HassSetVolumeRelative": "正在调音量…",
    "media_player__HassMediaPlayerMute": "正在静音…",
    "media_player__HassMediaPlayerUnmute": "正在取消静音…",
    "vacuum__HassVacuumStart": "正在启动扫地机…",
    "vacuum__HassVacuumReturnToBase": "正在让扫地机回充…",
    "vacuum__HassVacuumCleanArea": "正在让扫地机清扫…",
}

CALL_ACTION_STATUS_TEXTS = {
    "set_temperature": "正在调温度…",
    "set_hvac_mode": "正在切换空调模式…",
    "set_fan_mode": "正在调空调风速…",
    "set_swing_mode": "正在调扫风…",
    "set_humidity": "正在调湿度…",
    "set_percentage": "正在调档位…",
    "set_operation_mode": "正在切换模式…",
    "set_preset_mode": "正在切换模式…",
    "open_cover": "正在打开窗帘…",
    "close_cover": "正在关窗帘…",
    "set_cover_position": "正在调窗帘位置…",
    "stop_cover": "正在让窗帘停下…",
    "toggle": "正在操作设备…",
    "turn_on": "正在打开设备…",
    "turn_off": "正在关闭设备…",
    "lock": "正在上锁…",
    "unlock": "正在解锁…",
    "media_play": "正在播放…",
    "media_pause": "正在暂停播放…",
    "set_volume_level": "正在调音量…",
    "play_media": "正在播放…",
    "select_source": "正在切输入源…",
    "start": "正在启动设备…",
    "stop": "正在停止设备…",
    "pause": "正在暂停设备…",
    "return_to_base": "正在让设备回充…",
    "locate": "正在找设备…",
}


def tool_status_text(name, arguments):
    if name == "homeassistant__call_action":
        action = str((arguments or {}).get("action") or "")
        service = action.split(".", 1)[1] if "." in action else ""
        return CALL_ACTION_STATUS_TEXTS.get(
            service,
            TOOL_STATUS_TEXTS["homeassistant__call_action"],
        )
    return TOOL_STATUS_TEXTS.get(name, "正在操作设备…")


class NullReplyUI:
    def set_status(self, text):
        return None

    def stream_text(self, text):
        return None

    def finish(self, text):
        return False


class HomeAssistantAgent:
    def __init__(self, mcp: HomeAssistantMCP, llm: LLMClient, logger=None):
        self.mcp = mcp
        self.llm = llm
        self.logger = logger or logging.getLogger("ha-bot.agent")
        self._histories = {}
        self._histories_lock = threading.Lock()

    def _build_messages(self, conversation_id, text):
        with self._histories_lock:
            history = self._histories.setdefault(
                conversation_id,
                deque(maxlen=HISTORY_MAX_MESSAGES),
            )
            previous = list(history)
        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            *previous,
            {"role": "user", "content": text},
        ]

    def _remember(self, conversation_id, user_text, final_reply):
        with self._histories_lock:
            history = self._histories.setdefault(
                conversation_id,
                deque(maxlen=HISTORY_MAX_MESSAGES),
            )
            history.append(
                {"role": "user", "content": user_text[:HISTORY_ITEM_MAX_CHARS]}
            )
            history.append(
                {"role": "assistant", "content": final_reply[:HISTORY_ITEM_MAX_CHARS]}
            )

    async def handle_message(self, conversation_id, text, ui=None):
        ui = ui or NullReplyUI()
        messages = self._build_messages(conversation_id, text)
        async with self.mcp.session() as session:
            mcp_tools, openai_tools = await self.mcp.list_tools(session)
            self.logger.info(
                "mcp connected tools=%d allowed=%d",
                len(mcp_tools),
                len(openai_tools),
            )
            final_reply = await self.run_tool_loop(
                session,
                conversation_id,
                messages,
                openai_tools,
                set(mcp_tools.keys()),
                MAX_TOOL_ROUNDS,
                ui=ui,
            )
        final_reply = str(final_reply or "").strip() or "刚才脑子空白了，再说一遍？"
        if not final_reply.startswith("脑子卡了一下：") and (
            final_reply != TOOL_LOOP_FALLBACK_TEXT
        ):
            self._remember(conversation_id, text, final_reply)
        return final_reply

    async def run_tool_loop(
        self,
        session,
        conversation_id,
        messages,
        openai_tools,
        available_tools,
        max_rounds,
        ui=None,
    ):
        ui = ui or NullReplyUI()
        total_calls = 0
        executed_any_round = False
        for round_index in range(max_rounds):
            def on_content_delta(cumulative_text):
                ui.stream_text(cumulative_text)

            try:
                response = await asyncio.to_thread(
                    self.llm.stream_chat,
                    conversation_id,
                    messages,
                    openai_tools,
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
            executed_any = False
            for call in clean_calls:
                total_calls += 1
                name = call["function"]["name"]
                raw_arguments = call["function"]["arguments"]
                if total_calls > MAX_TOOL_CALLS:
                    tool_text = "ERROR: 本轮工具调用次数超过上限"
                else:
                    arguments, parse_error = parse_arguments(raw_arguments)
                    if parse_error:
                        tool_text = "ERROR: " + parse_error
                    else:
                        allowed, reason = validate_tool_call(name, arguments)
                        if not allowed:
                            tool_text = "ERROR: 工具调用被安全策略拒绝：" + reason
                        elif name not in available_tools:
                            tool_text = "ERROR: 服务端没有这个工具：" + name
                        else:
                            ui.set_status(tool_status_text(name, arguments))
                            executed_any = True
                            try:
                                tool_text = await self.mcp.call_tool(
                                    session,
                                    name,
                                    arguments,
                                )
                            except Exception as exc:
                                self.logger.warning(
                                    "mcp tool failed name=%s error=%r",
                                    name,
                                    exc,
                                )
                                tool_text = "ERROR: MCP 工具调用失败：" + str(exc)[:200]
                tool_text = truncate_text(tool_text, TOOL_RESULT_MAX_CHARS)
                self.logger.info(
                    "mcp tool name=%s args=%s result=%s",
                    name,
                    raw_arguments[:500],
                    tool_text[:300].replace("\n", " "),
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": tool_text,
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
        print("opening MCP:", self.mcp.url)
        async with self.mcp.session() as session:
            mcp_tools, openai_tools = await self.mcp.list_tools(session)
            missing = sorted(ALLOWED_MCP_TOOLS - set(mcp_tools.keys()))
            print(
                "MCP OK: available=%d allowed=%d missing=%s"
                % (len(mcp_tools), len(openai_tools), missing)
            )
            context_text = await self.mcp.call_tool(
                session,
                "homeassistant__GetLiveContext",
                {"domain": "climate"},
            )
            print(
                "LIVE CONTEXT:",
                truncate_text(context_text, 600).replace("\n", " "),
            )
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "柜机空调现在开着吗？先用工具查一下再回答。"},
            ]
            final_reply = await self.run_tool_loop(
                session,
                "self-check",
                messages,
                openai_tools,
                set(mcp_tools.keys()),
                MAX_TOOL_ROUNDS,
                ui=NullReplyUI(),
            )
            print("LLM TOOL LOOP:", truncate_text(final_reply, 600))
