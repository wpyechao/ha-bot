import asyncio
import logging
import sys

from .agent import HomeAssistantAgent
from .config import Config, load_config
from .llm import LLMClient
from .mcp_client import HomeAssistantMCP
from .wecom import WeComHomeAssistantBot

LOG = logging.getLogger("ha-bot")


def build_agent(config: Config) -> HomeAssistantAgent:
    mcp = HomeAssistantMCP(config.mcp_url, config.ha_token)
    llm = LLMClient(config.llm_base_url, config.llm_api_key, config.llm_model)
    return HomeAssistantAgent(mcp, llm)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load_config()
    agent = build_agent(config)
    if "--check" in sys.argv[1:]:
        asyncio.run(agent.self_check())
        return
    bot = WeComHomeAssistantBot(config, agent)
    LOG.info(
        "starting WeCom MCP bot mcp=%s access=enterprise_visibility",
        config.mcp_url,
    )
    bot.run_forever()
