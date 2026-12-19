import asyncio
import logging
import sys

import dingtalk_stream

from .agent import HomeAssistantAgent
from .config import Config, load_config
from .dingtalk import HomeAssistantBot
from .llm import LLMClient
from .mcp_client import HomeAssistantMCP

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
    bot = HomeAssistantBot(config, agent)
    credential = dingtalk_stream.Credential(
        config.dingtalk_client_id,
        config.dingtalk_client_secret,
    )
    client = dingtalk_stream.DingTalkStreamClient(credential)
    client.register_callback_handler(dingtalk_stream.ChatbotMessage.TOPIC, bot)
    LOG.info(
        "starting DingTalk MCP bot whitelist=%s mcp=%s ai_card=%s",
        sorted(config.allowed_staff_ids),
        config.mcp_url,
        config.ai_card_enabled,
    )
    client.start_forever()
