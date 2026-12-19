import asyncio
import json
from contextlib import asynccontextmanager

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
        result = await asyncio.wait_for(
            session.call_tool(name, arguments=arguments),
            timeout=timeout,
        )
        return mcp_result_text(result)
