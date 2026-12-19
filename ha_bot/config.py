import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"
REQUIRED_KEYS = (
    "DINGTALK_CLIENT_ID",
    "DINGTALK_CLIENT_SECRET",
    "HA_URL",
    "HA_TOKEN",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
)
FALSE_VALUES = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class Config:
    dingtalk_client_id: str
    dingtalk_client_secret: str
    ha_url: str
    ha_token: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    allowed_staff_ids: frozenset[str]
    ai_card_enabled: bool = True
    ai_card_template_id: str = ""
    ai_card_content_key: str = ""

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


def parse_bool(raw: str, default: bool) -> bool:
    value = str(raw or "").strip().lower()
    if not value:
        return default
    return value not in FALSE_VALUES


def load_config(env_path: Path | None = None) -> Config:
    load_env(env_path)
    values = {key: os.environ.get(key, "").strip() for key in REQUIRED_KEYS}
    missing = [key for key in REQUIRED_KEYS if not values[key]]
    if missing:
        raise SystemExit("missing config: " + ", ".join(missing))
    allowed_staff_ids = {
        item.strip()
        for item in os.environ.get("ALLOWED_STAFF_IDS", "").split(",")
        if item.strip()
    }
    return Config(
        dingtalk_client_id=values["DINGTALK_CLIENT_ID"],
        dingtalk_client_secret=values["DINGTALK_CLIENT_SECRET"],
        ha_url=values["HA_URL"],
        ha_token=values["HA_TOKEN"],
        llm_base_url=values["LLM_BASE_URL"],
        llm_api_key=values["LLM_API_KEY"],
        llm_model=values["LLM_MODEL"],
        allowed_staff_ids=frozenset(allowed_staff_ids),
        ai_card_enabled=parse_bool(os.environ.get("AI_CARD_ENABLED", ""), True),
        ai_card_template_id=os.environ.get("AI_CARD_TEMPLATE_ID", "").strip(),
        ai_card_content_key=os.environ.get("AI_CARD_CONTENT_KEY", "").strip(),
    )
