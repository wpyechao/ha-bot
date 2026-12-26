import asyncio
import json
from contextlib import asynccontextmanager

import requests
from mcp import ClientSession
from mcp.client.sse import sse_client

from .policy import build_openai_tools


def mcp_result_text(result):
    parts = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text is not None:
            parts.append(str(text))
            continue
        structured = getattr(item, "data", None)
        if structured is not None:
            parts.append(json.dumps(structured, ensure_ascii=False, default=str))
            continue
        parts.append(str(item))
    text = "\n".join(part for part in parts if part)
    if not text:
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            text = json.dumps(structured, ensure_ascii=False, default=str)
    if getattr(result, "is_error", False):
        text = "ERROR: " + (text or "MCP 工具返回错误")
    return text or "(工具返回空结果)"


class HomeAssistantMCP:
    def __init__(self, url, token):
        self.url = url
        self.token = token

    def _ha_base_url(self):
        suffix = "/mcp_server/sse"
        if self.url.endswith(suffix):
            return self.url[: -len(suffix)].rstrip("/")
        return self.url.rstrip("/")

    async def check_entity_targets(self, arguments):
        if not isinstance(arguments, dict):
            return None
        target = arguments.get("target")
        if not isinstance(target, dict):
            return None
        raw_ids = target.get("entity_id")
        if isinstance(raw_ids, str):
            entity_ids = [raw_ids]
        elif isinstance(raw_ids, list):
            entity_ids = raw_ids
        else:
            return None
        for raw in entity_ids:
            entity_id = str(raw or "").strip()
            if not entity_id:
                continue

            def _exists(eid=entity_id):
                try:
                    response = requests.get(
                        self._ha_base_url() + "/api/states/" + eid,
                        headers={"Authorization": "Bearer " + self.token},
                        timeout=8,
                    )
                except requests.RequestException:
                    return True
                return response.status_code != 404

            if not await asyncio.to_thread(_exists):
                return (
                    "ERROR: entity_id 不存在：%s。"
                    "先用 search__search(query=设备名, type=entity) 查真实 entity_id 并照抄，不要自己拼。"
                    % entity_id
                )
        return None

    @asynccontextmanager
    async def session(self):
        headers = {"Authorization": "Bearer " + self.token}
        async with sse_client(
            self.url,
            headers=headers,
            timeout=15,
            sse_read_timeout=300,
        ) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                yield session

    async def list_tools(self, session):
        result = await session.list_tools()
        mcp_tools = {tool.name: tool for tool in result.tools}
        openai_tools = build_openai_tools(mcp_tools)
        return mcp_tools, openai_tools

    async def call_tool(self, session, name, arguments, timeout=45):
        if name == "homeassistant__call_action":
            entity_error = await self.check_entity_targets(arguments)
            if entity_error:
                return entity_error
        result = await asyncio.wait_for(
            session.call_tool(name, arguments=arguments),
            timeout=timeout,
        )
        return mcp_result_text(result)
