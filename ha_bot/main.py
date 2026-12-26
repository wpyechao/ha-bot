import asyncio
import logging
import sys

from .agent import HomeAssistantAgent
from .config import Config, load_config, load_env, resolve_weixin_state_dir
from .ha_rest import HomeAssistantREST
from .llm import LLMClient
from .memory import MemoryStore, default_memory_path
from .tools import HomeTools
from .weixin import login_with_qr, run_weixin_workers

LOG = logging.getLogger("ha-bot")


def build_agent(config: Config, memory=None) -> HomeAssistantAgent:
    rest = HomeAssistantREST(config.ha_url, config.ha_token)
    tools = HomeTools(rest, memory=memory or MemoryStore(None))
    llm = LLMClient(config.llm_base_url, config.llm_api_key, config.llm_model)
    return HomeAssistantAgent(tools, llm, memory=tools.memory)


async def run_services(config: Config, agent: HomeAssistantAgent) -> None:
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        run_weixin_workers(config.weixin_state_dir, agent, stop_event),
        name="weixin-manager",
    )
    try:
        await task
    finally:
        stop_event.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    args = set(sys.argv[1:])
    if "--weixin-login" in args:
        load_env()
        account = login_with_qr(resolve_weixin_state_dir())
        raise SystemExit(0 if account is not None else 1)
    config = load_config()
    if "--check" in args:
        agent = build_agent(config, memory=MemoryStore(None))
        asyncio.run(agent.self_check())
        return
    memory_path = default_memory_path(config.weixin_state_dir)
    memory = MemoryStore(memory_path)
    agent = build_agent(config, memory=memory)
    LOG.info(
        "starting HA bot ha=%s weixin_state=%s memory=%s",
        config.ha_url,
        config.weixin_state_dir,
        memory_path,
    )
    try:
        asyncio.run(run_services(config, agent))
    except KeyboardInterrupt:
        pass
