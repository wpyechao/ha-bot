import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"
DEFAULT_WEIXIN_STATE_DIR = BASE_DIR / "state" / "weixin"
REQUIRED_KEYS = (
    "HA_URL",
    "HA_TOKEN",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
)


@dataclass(frozen=True)
class Config:
    ha_url: str
    ha_token: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    weixin_state_dir: str

    @property
    def mcp_url(self) -> str:
        return self.ha_url.rstrip("/") + "/mcp_server/sse"


def load_env(path: Path | None = None) -> None:
    env_path = path or ENV_PATH
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def resolve_weixin_state_dir() -> Path:
    raw = os.environ.get("WEIXIN_STATE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return DEFAULT_WEIXIN_STATE_DIR


def load_config(env_path: Path | None = None) -> Config:
    load_env(env_path)
    values = {key: os.environ.get(key, "").strip() for key in REQUIRED_KEYS}
    missing = [key for key in REQUIRED_KEYS if not values[key]]
    if missing:
        raise SystemExit("missing config: " + ", ".join(missing))
    return Config(
        ha_url=values["HA_URL"],
        ha_token=values["HA_TOKEN"],
        llm_base_url=values["LLM_BASE_URL"],
        llm_api_key=values["LLM_API_KEY"],
        llm_model=values["LLM_MODEL"],
        weixin_state_dir=str(resolve_weixin_state_dir()),
    )
