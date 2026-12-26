import asyncio
import json
import logging
import time
from datetime import datetime

from .ha_rest import HaRestError, build_entities
from .memory import MemoryStore
from .policy import validate_action_call

LOG = logging.getLogger("ha-bot.tools")

CORE_LIST_DOMAINS = [
    "climate",
    "light",
    "cover",
    "fan",
    "media_player",
    "vacuum",
    "script",
    "scene",
]
LISTABLE_DOMAINS = set(CORE_LIST_DOMAINS) | {
    "switch",
    "input_boolean",
    "humidifier",
    "water_heater",
    "lock",
}
STATUS_LIST_DOMAINS = {
    "sensor",
    "binary_sensor",
    "event",
    "select",
    "number",
}
QUERY_LISTABLE_DOMAINS = LISTABLE_DOMAINS | STATUS_LIST_DOMAINS
ONOFF_DOMAINS = {
    "climate",
    "light",
    "switch",
    "fan",
    "input_boolean",
    "media_player",
    "humidifier",
    "water_heater",
}
DOMAIN_SYNONYMS = {
    "空调": "climate",
    "暖气": "climate",
    "冷气": "climate",
    "灯": "light",
    "灯光": "light",
    "照明": "light",
    "窗帘": "cover",
    "帘子": "cover",
    "风扇": "fan",
    "电扇": "fan",
    "电视": "media_player",
    "音箱": "media_player",
    "音响": "media_player",
    "扫地机": "vacuum",
    "扫地机器人": "vacuum",
    "脚本": "script",
    "场景": "scene",
    "插座": "switch",
    "开关": "switch",
    "门锁": "lock",
}
AREA_ALIASES = {
    "主卧": ("主卧", "卧室", "主人房"),
    "客厅": ("客厅", "大厅", "起居室"),
    "书房": ("书房",),
    "厨房": ("厨房",),
    "卫生间": ("卫生间", "厕所", "洗手间", "浴室"),
}
CATEGORY_ALIASES = {
    "ac": ("空调", "冷气", "暖气"),
    "fan": ("风扇", "循环扇", "电扇", "扇"),
    "curtain": ("窗帘", "纱帘", "布帘", "帘子"),
    "light": ("灯", "灯光", "照明"),
    "tv": ("电视", "音箱", "音响"),
    "vacuum": ("扫地机", "扫地机器人", "扫地"),
    "lock": ("门锁",),
}
DOMAIN_ORDER = {
    d: i
    for i, d in enumerate(
        [
            "climate",
            "light",
            "cover",
            "fan",
            "media_player",
            "vacuum",
            "switch",
            "input_boolean",
            "humidifier",
            "water_heater",
            "script",
            "scene",
        ]
    )
}

TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "list_devices",
            "description": "列出家里设备：真实 entity_id、名称、区域、当前状态、合法模式/能力枚举。不传参数只列常用可控设备；按口语关键词查设备或状态传感器（门锁、温度、电量等）请带 query，查开关类配件请带 area/query/domain。",
            "parameters": {
                "type": "object",
                "properties": {
                    "area": {"type": "string", "description": "按区域过滤，如 客厅、主卧、厨房"},
                    "domain": {
                        "type": "string",
                        "description": "按设备域过滤：climate/light/cover/fan/media_player/vacuum/switch/script/scene/input_boolean/humidifier/water_heater/sensor/binary_sensor/event/select/number",
                    },
                    "query": {"type": "string", "description": "口语关键词，如 空调、循环扇、电视、换气"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_state",
            "description": "查设备实时状态与详细属性，支持所有 HA 域（含 sensor/event：门锁状态、温度、电量、事件等；也含温度、模式、档位、摇头、亮度、位置、音量、上次记忆偏好）。name 可填口语名（如 客厅空调、循环扇、门锁），也可用 entity_id/area/domain。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "口语名或名称关键词"},
                    "entity_id": {"type": "string", "description": "已知实体 id，如 climate.xun_huan_shan"},
                    "area": {"type": "string"},
                    "domain": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_climate",
            "description": "设置空调/循环扇等 climate 设备：模式、档位、摇头、温度可一次传多个字段，只传要改的。注意：设备关着时只传 temperature/fan_mode/swing_mode 不会开机，要开机请传 hvac_mode（如 heat/cool）或同轮再调 turn_on_off(on=true)。entity_id 或 name/area 二选一；明确设备时直接传 name/area，不用先 list_devices。枚举值可传常用口语/英文，工具会按设备真实能力校验。会回读真实状态确认；切模式导致设备重置档位/摇头时，会先切模式再补设用户要的档位/摇头。",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string", "description": "已知 climate 实体 id；不知道就传 name/area"},
                    "name": {"type": "string", "description": "口语名，如 客厅空调、卧室空调、循环扇"},
                    "area": {"type": "string", "description": "区域，如 客厅、卧室（可映射到主卧）"},
                    "hvac_mode": {"type": "string", "description": "目标模式，必须在设备 hvac_modes 里，如 heat/cool/off"},
                    "fan_mode": {"type": "string", "description": "档位，必须在设备 fan_modes 里，如 low/medium/high"},
                    "swing_mode": {"type": "string", "description": "摇头，必须在设备 swing_modes 里，如 off/vertical/horizontal/both 或设备自定义值"},
                    "temperature": {"type": "number", "description": "目标温度（°C），在设备 min_temp~max_temp 范围内"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "turn_on_off",
            "description": "开关设备（空调、灯、开关、风扇、插座、电视等）。明确要开关时直接传 name/area 或 entity_id 调用，不用先 get_state；工具会解析并回读确认。匹配多台会返回 ASK 让你反问。",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string"},
                    "name": {"type": "string", "description": "口语名或设备名，如 客厅空调、循环扇"},
                    "area": {"type": "string"},
                    "domain": {"type": "string"},
                    "on": {"type": "boolean", "description": "true=开，false=关"},
                },
                "required": ["on"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_device",
            "description": "控制非 climate 的其他设备能力：灯亮度/颜色(light.turn_on，data 如 {\"brightness_pct\":50})、窗帘(cover.open_cover/close_cover/set_cover_position，data 如 {\"position\":50})、风扇(fan.set_percentage，data 如 {\"percentage\":50})、电视音箱(media_player.media_play/media_pause/media_next_track/volume_set，data 如 {\"volume_level\":0.5})、扫地机(vacuum.start/return_to_base)、脚本/场景(script.turn_on/scene.turn_on)。entity_id 或 name/area 二选一；不确定 entity_id 直接传 name/area 让工具解析。action 必须在白名单内；data 只放该服务参数。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "domain.service，如 light.turn_on、cover.set_cover_position"},
                    "entity_id": {"type": "string", "description": "已知目标实体 id；不知道就传 name/area"},
                    "name": {"type": "string", "description": "口语名，如 客厅布帘、客厅灯"},
                    "area": {"type": "string", "description": "区域，如 客厅、书房"},
                    "data": {"type": "object", "description": "服务参数对象，如 {\"brightness_pct\": 50} 或 {\"position\": 50}"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_time",
            "description": "获取当前日期、星期和时间。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

TOOL_NAMES = {spec["function"]["name"] for spec in TOOL_SPECS}
CONTROL_TOOLS = {"set_climate", "turn_on_off", "control_device"}
NOISE_ENTITY_MARKERS = ("_segment_", "_indicator_light")
NOISE_NAME_MARKERS = ("segment", "指示灯")
NOISE_QUERY_MARKERS = ("segment", "分段", "指示灯")
STATUS_NAME_HINTS = ("工作状态", "状态", "status", "state")
STATUS_QUERY_WORDS = (
    "门锁",
    "锁",
    "电量",
    "温度",
    "湿度",
    "状态",
    "传感器",
    "事件",
    "开锁",
    "反锁",
    "敲门",
)
SWING_GROUPS = {
    "horizontal": ("horizontal", "left_right", "lr", "左右", "左右摆风", "左右扫风", "水平"),
    "vertical": ("vertical", "up_down", "ud", "上下", "上下摆风", "上下扫风", "垂直"),
    "both": (
        "both",
        "full_swing",
        "full",
        "all",
        "上下左右",
        "全摆",
        "全向",
        "垂直和水平",
    ),
}
SWING_PREFERENCE = {
    "horizontal": ("horizontal", "left_right", "lr"),
    "vertical": ("vertical", "up_down", "ud"),
    "both": ("both", "full_swing", "full", "all"),
}
LOCK_EXPLICIT_WORDS = (
    "锁门",
    "上锁",
    "开锁",
    "解锁",
    "开门",
    "打开门",
    "打开门锁",
    "把门锁打开",
    "把门锁关上",
    "把门锁上",
    "关闭门锁",
    "门锁打开",
    "门锁关掉",
    "关掉门锁",
    "门锁上",
    "锁上",
)
HVAC_ALIASES = {
    "cool": ("cool", "制冷", "冷风", "冷气"),
    "heat": ("heat", "制热", "暖风", "暖气"),
    "off": ("off", "关", "关闭", "关机"),
    "auto": ("auto", "自动"),
    "dry": ("dry", "除湿", "抽湿"),
    "fan_only": ("fan_only", "送风", "通风"),
}
FAN_ALIASES = {
    "low": ("low", "低", "低档", "低速"),
    "medium": ("medium", "中", "中档", "中速"),
    "high": ("high", "高", "高档", "高速"),
    "auto": ("auto", "自动"),
    "medium low": ("medium low", "中低", "中低档"),
    "medium high": ("medium high", "中高", "中高档"),
}


def _clean_opt(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _canonical_area(value):
    text = str(value or "").strip().lower()
    if not text:
        return ""
    for canonical, aliases in AREA_ALIASES.items():
        if canonical.lower() in text or any(alias in text for alias in aliases):
            return canonical
    return text


def _query_areas(text):
    q = str(text or "").strip().lower()
    if not q:
        return set()
    return {
        canonical
        for canonical, aliases in AREA_ALIASES.items()
        if canonical.lower() in q or any(alias in q for alias in aliases)
    }


def _query_categories(text):
    q = str(text or "").strip().lower()
    if not q:
        return set()
    return {
        category
        for category, aliases in CATEGORY_ALIASES.items()
        if any(alias in q for alias in aliases)
    }


def _query_allows_status(text):
    q = str(text or "").strip().lower()
    return any(word in q for word in STATUS_QUERY_WORDS)


def _entity_categories(ent):
    text = (
        str(ent.get("name") or "") + " " + str(ent.get("entity_id") or "")
    ).lower()
    return {
        category
        for category, aliases in CATEGORY_ALIASES.items()
        if any(alias in text for alias in aliases)
    }


def _resolve_swing_mode(requested, modes):
    requested = str(requested or "").strip().lower()
    normalized_modes = {str(mode).strip().lower(): str(mode) for mode in modes}
    if not requested:
        return None
    if requested in normalized_modes:
        return normalized_modes[requested]
    group = None
    for name, aliases in SWING_GROUPS.items():
        if requested in aliases or requested == name:
            group = name
            break
    if group is None:
        return None
    for preferred in SWING_PREFERENCE[group]:
        if preferred in normalized_modes:
            return normalized_modes[preferred]
    if "full_swing" in normalized_modes:
        return normalized_modes["full_swing"]
    if "both" in normalized_modes:
        return normalized_modes["both"]
    return None


def _resolve_mode(requested, modes, alias_groups):
    requested = str(requested or "").strip().lower()
    normalized_modes = {str(mode).strip().lower(): str(mode) for mode in modes}
    if not requested:
        return None
    if requested in normalized_modes:
        return normalized_modes[requested]
    for canonical, aliases in alias_groups.items():
        if requested in aliases or requested == canonical:
            if canonical in normalized_modes:
                return normalized_modes[canonical]
            for alias in aliases:
                if alias in normalized_modes:
                    return normalized_modes[alias]
    return None


def _explicit_lock_command(text):
    body = str(text or "")
    return any(word in body for word in LOCK_EXPLICIT_WORDS)


def _is_noise_entity(ent):
    entity_id = str(ent.get("entity_id") or "").lower()
    name = str(ent.get("name") or "").lower()
    return any(marker in entity_id for marker in NOISE_ENTITY_MARKERS) or any(
        marker in name for marker in NOISE_NAME_MARKERS
    )


def _query_wants_noise(query):
    q = str(query or "").strip().lower()
    return any(marker in q for marker in NOISE_QUERY_MARKERS)


def _climate_caps(attrs):
    parts = []
    modes = attrs.get("hvac_modes")
    if isinstance(modes, list) and modes:
        parts.append("模式[" + "/".join(str(x) for x in modes) + "]")
    fan_modes = attrs.get("fan_modes")
    if isinstance(fan_modes, list) and fan_modes:
        parts.append("档位[" + "/".join(str(x) for x in fan_modes) + "]")
    swing_modes = attrs.get("swing_modes")
    if isinstance(swing_modes, list) and swing_modes:
        parts.append("摇头[" + "/".join(str(x) for x in swing_modes) + "]")
    min_temp = attrs.get("min_temp")
    max_temp = attrs.get("max_temp")
    if min_temp is not None and max_temp is not None:
        try:
            parts.append("温度%.0f~%.0f°C" % (float(min_temp), float(max_temp)))
        except (TypeError, ValueError):
            pass
    return " ".join(parts)


def _state_line(ent, include_caps=True):
    attrs = ent.get("attributes") or {}
    domain = ent["domain"]
    bits = ["状态=%s" % ent.get("state")]
    if domain == "climate":
        if attrs.get("hvac_mode") is not None:
            bits.append("hvac_mode=%s" % attrs.get("hvac_mode"))
        if attrs.get("fan_mode") is not None:
            bits.append("fan_mode=%s" % attrs.get("fan_mode"))
        if attrs.get("swing_mode") is not None:
            bits.append("swing_mode=%s" % attrs.get("swing_mode"))
        if attrs.get("temperature") is not None:
            bits.append("目标温度=%s°C" % attrs.get("temperature"))
        if attrs.get("current_temperature") is not None:
            bits.append("当前温度=%s°C" % attrs.get("current_temperature"))
        if include_caps:
            caps = _climate_caps(attrs)
            if caps:
                bits.append(caps)
    elif domain == "light":
        if attrs.get("brightness") is not None:
            bits.append("brightness=%s" % attrs.get("brightness"))
        if attrs.get("color_mode"):
            bits.append("color_mode=%s" % attrs.get("color_mode"))
    elif domain == "cover":
        if attrs.get("current_position") is not None:
            bits.append("位置=%s%%" % attrs.get("current_position"))
    elif domain == "fan":
        if attrs.get("percentage") is not None:
            bits.append("风速=%s%%" % attrs.get("percentage"))
        if isinstance(attrs.get("preset_modes"), list) and attrs.get("preset_modes"):
            bits.append("预设[" + "/".join(str(x) for x in attrs["preset_modes"]) + "]")
    elif domain == "media_player":
        if attrs.get("volume_level") is not None:
            bits.append("音量=%s" % attrs.get("volume_level"))
        if attrs.get("media_title"):
            bits.append("播放=%s" % attrs.get("media_title"))
    elif domain == "vacuum":
        if attrs.get("battery_level") is not None:
            bits.append("电量=%s%%" % attrs.get("battery_level"))
    elif domain == "sensor":
        unit = attrs.get("unit_of_measurement")
        if unit:
            bits.append("单位=%s" % unit)
        options = attrs.get("options")
        if isinstance(options, list) and options:
            bits.append("可选[" + "/".join(str(x) for x in options) + "]")
        device_class = attrs.get("device_class")
        if device_class:
            bits.append("类型=%s" % device_class)
    elif domain == "binary_sensor":
        device_class = attrs.get("device_class")
        if device_class:
            bits.append("类型=%s" % device_class)
    elif domain == "event":
        event_type = attrs.get("event_type")
        if event_type:
            bits.append("事件=%s" % event_type)
        event_types = attrs.get("event_types")
        if isinstance(event_types, list) and event_types:
            bits.append("可触发[" + "/".join(str(x) for x in event_types) + "]")
    elif domain == "select":
        options = attrs.get("options")
        if isinstance(options, list) and options:
            bits.append("可选[" + "/".join(str(x) for x in options) + "]")
    elif domain == "number":
        minimum = attrs.get("min")
        maximum = attrs.get("max")
        if minimum is not None and maximum is not None:
            bits.append("范围%s~%s" % (minimum, maximum))
        unit = attrs.get("unit_of_measurement")
        if unit:
            bits.append("单位=%s" % unit)
    return "，".join(bits)


class HomeTools:
    def __init__(self, rest, memory=None, dry_run=False):
        self.rest = rest
        self.memory = memory or MemoryStore(None)
        self.dry_run = bool(dry_run)
        self._entities = []
        self._by_id = {}
        self._loaded = False

    def clone(self):
        return HomeTools(
            self.rest,
            memory=self.memory,
            dry_run=self.dry_run,
        )

    def _set_entities(self, entities):
        self._entities = entities
        self._by_id = {ent["entity_id"]: ent for ent in entities}
        self._loaded = True

    async def refresh(self):
        if self._loaded:
            return
        entities = await asyncio.to_thread(self.rest.fetch_snapshot)
        self._set_entities(entities)

    async def reload_states(self):
        if self.dry_run:
            return
        areas = {ent["entity_id"]: ent.get("area", "") for ent in self._entities}
        states = await asyncio.to_thread(self.rest.fetch_states)
        self._set_entities(build_entities(states, areas))

    @staticmethod
    def _normalize_query(text):
        q = str(text or "").strip().lower()
        for word in ("那个", "那台", "一下", "的"):
            q = q.replace(word, "")
        return q

    def _score_entity(self, ent, query):
        q = self._normalize_query(query)
        if not q:
            return 0
        name = str(ent.get("name") or "").lower()
        entity_id = ent["entity_id"].lower()
        if q == entity_id or q == name:
            return 150
        score = 0
        if q in name:
            score += 70
        elif name and name in q:
            score += 60
        if q in entity_id:
            score += 40
        mapped = {d for key, d in DOMAIN_SYNONYMS.items() if key in q}
        if ent["domain"] in mapped:
            score += 35
        q_areas = _query_areas(q)
        ent_area = _canonical_area(ent.get("area"))
        q_cats = _query_categories(q)
        ent_cats = _entity_categories(ent)
        ac_accessory_conflict = q_cats == {"fan"} and "ac" in ent_cats
        if ent_area and ent_area in q_areas:
            score += 40
            remainder = q
            for alias in AREA_ALIASES.get(ent_area, ()):
                remainder = remainder.replace(alias, "", 1)
            remainder = remainder.strip()
            if remainder and not ac_accessory_conflict:
                if remainder in name:
                    score += 45
                remainder_mapped = {
                    d for key, d in DOMAIN_SYNONYMS.items() if key in remainder
                }
                if ent["domain"] in remainder_mapped:
                    score += 25
        if q_cats & ent_cats and not ac_accessory_conflict:
            score += 55
        status_text = name + " " + entity_id
        if any(hint in status_text for hint in STATUS_NAME_HINTS):
            score += 12
        return score

    def _match_entities(self, query=None, area=None, domain=None):
        aliases = self.memory.get_aliases()
        raw_query = str(query or "").strip()
        q_norm = self._normalize_query(raw_query)
        pinned = aliases.get(q_norm) if q_norm else None
        area_q = _canonical_area(area)
        domain_q = str(domain or "").strip().lower()
        mentioned_areas = _query_areas(q_norm) if q_norm else set()
        scored = []
        for ent in self._entities:
            if domain_q and ent["domain"] != domain_q:
                continue
            ent_area = _canonical_area(ent.get("area"))
            if area_q and ent_area != area_q:
                continue
            if q_norm:
                if pinned and pinned == ent["entity_id"]:
                    scored.append((300, ent))
                    continue
                if mentioned_areas and ent_area and ent_area not in mentioned_areas:
                    continue
                score = self._score_entity(ent, raw_query)
                if score <= 0:
                    continue
                scored.append((score, ent))
            else:
                scored.append((0, ent))
        scored.sort(
            key=lambda item: (
                -item[0],
                DOMAIN_ORDER.get(item[1]["domain"], 99),
                item[1].get("area") or "",
                item[1].get("name") or "",
            )
        )
        return scored

    def _maybe_learn_alias(self, name, scored):
        raw = str(name or "").strip()
        if not raw or not scored:
            return
        top = scored[0][0]
        candidates = [ent for score, ent in scored if score == top]
        if len(candidates) != 1:
            return
        ent = candidates[0]
        low = raw.lower()
        if low in (ent["name"].lower(), ent["entity_id"].lower()):
            return
        self.memory.set_alias(raw, ent["entity_id"])

    def _resolve_one(self, entity_id=None, name=None, area=None, domain=None):
        if entity_id:
            ent = self._by_id.get(str(entity_id).strip())
            if not ent:
                return "none", "没找到实体 %s，先用 list_devices 查真实 entity_id。"
            return "one", ent
        scored = self._match_entities(
            query=(name or "").strip() or None,
            area=(area or "").strip() or None,
            domain=(domain or "").strip().lower() or None,
        )
        if not scored:
            return "none", "没找到匹配设备。"
        top = scored[0][0]
        candidates = [ent for score, ent in scored if score == top]
        if len(candidates) > 1:
            preview = "、".join(
                "%s（%s%s）"
                % (
                    ent["entity_id"],
                    ent["name"],
                    "，" + ent["area"] if ent.get("area") else "",
                )
                for ent in candidates[:5]
            )
            return "ask", "匹配到多台设备：%s。请指定区域或说清哪台。" % preview
        ent = candidates[0]
        self._maybe_learn_alias(name, scored)
        return "one", ent

    async def list_devices(self, area=None, domain=None, query=None):
        await self.refresh()
        domain_q = str(domain or "").strip().lower()
        area_q = str(area or "").strip().lower()
        query_raw = str(query or "").strip()
        if domain_q and domain_q not in QUERY_LISTABLE_DOMAINS:
            return "ERROR: 不支持按 domain=%s 列设备，可用：%s" % (
                domain_q,
                "/".join(sorted(QUERY_LISTABLE_DOMAINS)),
            )
        if domain_q:
            allowed_domains = {domain_q}
        elif query_raw:
            allowed_domains = (
                set(QUERY_LISTABLE_DOMAINS)
                if _query_allows_status(query_raw)
                else set(LISTABLE_DOMAINS)
            )
        elif area_q:
            allowed_domains = set(LISTABLE_DOMAINS)
        else:
            allowed_domains = set(CORE_LIST_DOMAINS)
        scored = self._match_entities(
            query=query_raw or None,
            area=area_q or None,
            domain=domain_q or None,
        )
        rows = [
            (score, ent)
            for score, ent in scored
            if ent["domain"] in allowed_domains
        ]
        if not _query_wants_noise(query_raw):
            rows = [
                (score, ent)
                for score, ent in rows
                if not _is_noise_entity(ent)
            ]
        if not rows:
            return "没找到匹配设备；可换 area/domain/query 再试，或先用 list_devices() 看常用设备。"
        total = len(rows)
        limit = 15 if query_raw else 30
        head = "共 %d 台匹配" % total
        if total > limit:
            head += "（只列前 %d 台，可用 area/domain/query 缩小范围）" % limit
        alias_rev = {}
        for alias, entity_id in self.memory.get_aliases().items():
            alias_rev.setdefault(entity_id, []).append(alias)
        lines = [head + "："]
        for _, ent in rows[:limit]:
            line = "- %s | %s | 区域:%s | %s" % (
                ent["entity_id"],
                ent["name"],
                ent.get("area") or "未分配",
                _state_line(ent),
            )
            if ent["entity_id"] in alias_rev:
                line += " | 别名:" + "/".join(alias_rev[ent["entity_id"]][:3])
            lines.append(line)
        return "\n".join(lines)

    async def get_state(self, name=None, entity_id=None, area=None, domain=None):
        await self.refresh()
        entity_id = str(entity_id or "").strip()
        name = str(name or "").strip()
        area = str(area or "").strip()
        domain = str(domain or "").strip().lower()
        if entity_id:
            ent = self._by_id.get(entity_id)
            if not ent:
                return "ERROR: 没找到实体 %s，先用 list_devices 查真实 entity_id。" % entity_id
            targets = [ent]
        elif name or area or domain:
            scored = self._match_entities(
                query=name or None,
                area=area or None,
                domain=domain or None,
            )
            if scored and scored[0][0] > 0:
                top_score = scored[0][0]
                scored = [
                    (score, ent)
                    for score, ent in scored
                    if score >= top_score * 0.8
                ]
            targets = [ent for _, ent in scored[:10]]
            if not targets:
                return "没找到匹配设备。可用 list_devices 看能控设备。"
            if name:
                self._maybe_learn_alias(name, scored)
        else:
            return "ERROR: 请至少给 name、entity_id、area、domain 之一。"
        lines = ["共 %d 台匹配：" % len(targets)]
        for ent in targets:
            lines.append(
                "- %s | %s | 区域:%s"
                % (ent["entity_id"], ent["name"], ent.get("area") or "未分配")
            )
            lines.append("  " + _state_line(ent, include_caps=True))
            pref = self.memory.get_preference(ent["entity_id"])
            if pref:
                lines.append(
                    "  记忆偏好："
                    + "，".join("%s=%s" % (k, v) for k, v in pref.items())
                )
        return "\n".join(lines)

    async def _call_service(self, domain, service, data):
        LOG.info(
            "service %s.%s data=%s",
            domain,
            service,
            json.dumps(data, ensure_ascii=False, default=str)[:300],
        )
        if self.dry_run:
            return self._simulate_service(domain, service, data)
        return await asyncio.to_thread(self.rest.call_service, domain, service, data)

    def _simulate_service(self, domain, service, data):
        data = data if isinstance(data, dict) else {}
        entity_id = data.get("entity_id")
        ent = self._by_id.get(entity_id) if isinstance(entity_id, str) else None
        if not ent:
            return {}
        attrs = ent["attributes"]
        if domain == "climate":
            if service == "set_hvac_mode":
                new_mode = str(data.get("hvac_mode") or "")
                if new_mode == "off":
                    ent["state"] = "off"
                else:
                    if str(ent.get("state") or "").lower() != new_mode.lower():
                        if isinstance(attrs.get("fan_modes"), list) and attrs["fan_modes"]:
                            attrs["fan_mode"] = (
                                "high" if "high" in attrs["fan_modes"] else attrs["fan_modes"][0]
                            )
                        if isinstance(attrs.get("swing_modes"), list) and attrs["swing_modes"]:
                            attrs["swing_mode"] = (
                                "off" if "off" in attrs["swing_modes"] else attrs["swing_modes"][0]
                            )
                    ent["state"] = new_mode
            elif service == "set_fan_mode":
                attrs["fan_mode"] = data.get("fan_mode")
            elif service == "set_swing_mode":
                attrs["swing_mode"] = data.get("swing_mode")
            elif service == "set_temperature":
                attrs["temperature"] = data.get("temperature")
            elif service == "turn_off":
                ent["state"] = "off"
            elif service == "turn_on":
                if str(ent.get("state") or "").lower() == "off":
                    modes = attrs.get("hvac_modes") or []
                    ent["state"] = "heat" if "heat" in modes else "on"
        elif domain == "light":
            if service == "turn_on":
                ent["state"] = "on"
                if data.get("brightness_pct") is not None:
                    try:
                        attrs["brightness"] = int(round(float(data["brightness_pct"]) * 2.55))
                    except (TypeError, ValueError):
                        pass
            elif service == "turn_off":
                ent["state"] = "off"
        elif domain in ("switch", "fan", "input_boolean", "humidifier", "water_heater"):
            if service == "turn_on":
                ent["state"] = "on"
            elif service == "turn_off":
                ent["state"] = "off"
            elif domain == "fan" and service == "set_percentage":
                attrs["percentage"] = data.get("percentage")
        elif domain == "cover":
            if service == "open_cover":
                ent["state"] = "open"
                attrs["current_position"] = 100
            elif service == "close_cover":
                ent["state"] = "closed"
                attrs["current_position"] = 0
            elif service == "set_cover_position":
                attrs["current_position"] = data.get("position")
        elif domain == "media_player":
            if service == "turn_on":
                ent["state"] = "idle"
            elif service == "turn_off":
                ent["state"] = "off"
            elif service == "media_play":
                ent["state"] = "playing"
            elif service == "media_pause":
                ent["state"] = "paused"
            elif service == "volume_set":
                attrs["volume_level"] = data.get("volume_level")
        elif domain == "vacuum":
            if service == "start":
                ent["state"] = "cleaning"
            elif service == "return_to_base":
                ent["state"] = "returning"
        return {}

    async def _wait_until(self, entity_id, predicate, timeout=1.6, interval=0.35):
        deadline = time.monotonic() + timeout
        ent = None
        while True:
            await self.reload_states()
            ent = self._by_id.get(entity_id)
            if ent is not None and predicate(ent):
                return ent
            if time.monotonic() >= deadline:
                return ent
            await asyncio.sleep(interval)

    @staticmethod
    def _climate_mismatches(ent, hvac_mode, fan_mode, swing_mode, temperature):
        mismatches = []
        if hvac_mode and str(ent.get("state") or "").lower() != str(hvac_mode).lower():
            mismatches.append("hvac_mode")
        attrs = ent.get("attributes") or {}
        if fan_mode and str(attrs.get("fan_mode")) != str(fan_mode):
            mismatches.append("fan_mode")
        if swing_mode and str(attrs.get("swing_mode")) != str(swing_mode):
            mismatches.append("swing_mode")
        if temperature is not None:
            try:
                if abs(float(attrs.get("temperature")) - float(temperature)) > 0.01:
                    mismatches.append("temperature")
            except (TypeError, ValueError):
                mismatches.append("temperature")
        return mismatches

    async def set_climate(
        self,
        entity_id=None,
        hvac_mode=None,
        fan_mode=None,
        swing_mode=None,
        temperature=None,
        name=None,
        area=None,
    ):
        await self.refresh()
        entity_id = str(entity_id or "").strip()
        if entity_id:
            ent = self._by_id.get(entity_id)
            if not ent:
                return (
                    "ERROR: 没找到实体 %s，可用 name/area 重新解析或先 list_devices。"
                    % entity_id
                )
        else:
            if not str(name or "").strip() and not str(area or "").strip():
                return "ERROR: 需要 entity_id，或传 name/area 让我解析。"
            status, payload = self._resolve_one(
                name=name,
                area=area,
                domain="climate",
            )
            if status == "none":
                return "ERROR: " + payload
            if status == "ask":
                return "ASK: " + payload
            ent = payload
            entity_id = ent["entity_id"]
        if ent["domain"] != "climate":
            return "ERROR: %s 是 %s 域不是 climate，不能用 set_climate。" % (
                entity_id,
                ent["domain"],
            )
        attrs = ent["attributes"]
        hvac = _clean_opt(hvac_mode)
        fan = _clean_opt(fan_mode)
        swing = _clean_opt(swing_mode)
        temp = None
        if temperature not in (None, ""):
            try:
                temp = float(temperature)
            except (TypeError, ValueError):
                return "ERROR: temperature 必须是数字。"
        hvac_modes = [str(x) for x in (attrs.get("hvac_modes") or [])]
        fan_modes = [str(x) for x in (attrs.get("fan_modes") or [])]
        swing_modes = [str(x) for x in (attrs.get("swing_modes") or [])]
        errors = []
        if hvac and hvac_modes and hvac not in hvac_modes:
            resolved = _resolve_mode(hvac, hvac_modes, HVAC_ALIASES)
            if resolved:
                hvac = resolved
            else:
                errors.append(
                    "hvac_mode=%s 不合法，可选：%s" % (hvac, "/".join(hvac_modes))
                )
        if fan and fan_modes and fan not in fan_modes:
            resolved = _resolve_mode(fan, fan_modes, FAN_ALIASES)
            if resolved:
                fan = resolved
            else:
                errors.append(
                    "fan_mode=%s 不合法，可选：%s" % (fan, "/".join(fan_modes))
                )
        if swing and swing_modes and swing not in swing_modes:
            resolved = _resolve_swing_mode(swing, swing_modes)
            if resolved:
                swing = resolved
            else:
                errors.append(
                    "swing_mode=%s 不合法，可选：%s" % (swing, "/".join(swing_modes))
                )
        if temp is not None:
            min_t = attrs.get("min_temp")
            max_t = attrs.get("max_temp")
            try:
                if min_t is not None and temp < float(min_t):
                    errors.append("temperature=%s 低于下限 %s" % (temp, min_t))
                if max_t is not None and temp > float(max_t):
                    errors.append("temperature=%s 高于上限 %s" % (temp, max_t))
            except (TypeError, ValueError):
                pass
        if errors:
            return "ERROR: " + "；".join(errors)
        if not any([hvac, fan, swing, temp is not None]):
            return "ERROR: 至少传 hvac_mode、fan_mode、swing_mode、temperature 之一。"

        if hvac == "off":
            fan = None
            swing = None
            temp = None
        before_state = str(ent.get("state") or "").lower()
        before_on = before_state not in ("off", "unknown", "unavailable")
        prev_fan = attrs.get("fan_mode") if fan_modes else None
        prev_swing = attrs.get("swing_mode") if swing_modes else None
        if hvac == "off":
            target_fan = None
            target_swing = None
        else:
            target_fan = fan or (prev_fan if before_on else None)
            target_swing = swing or (prev_swing if before_on else None)
        target_hvac = hvac
        target_temp = temp

        try:
            if hvac:
                await self._call_service(
                    "climate", "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": hvac}
                )
                if hvac != "off":
                    await self._wait_until(
                        entity_id,
                        lambda e: str(e.get("state") or "").lower() == hvac.lower(),
                        timeout=1.2,
                        interval=0.25,
                    )
            if target_fan:
                await self._call_service(
                    "climate",
                    "set_fan_mode",
                    {"entity_id": entity_id, "fan_mode": target_fan},
                )
            if target_swing:
                await self._call_service(
                    "climate",
                    "set_swing_mode",
                    {"entity_id": entity_id, "swing_mode": target_swing},
                )
            if target_temp is not None:
                await self._call_service(
                    "climate",
                    "set_temperature",
                    {"entity_id": entity_id, "temperature": target_temp},
                )
            ent = await self._wait_until(
                entity_id,
                lambda e: not self._climate_mismatches(
                    e, target_hvac, target_fan, target_swing, target_temp
                ),
                timeout=1.5,
            )
        except HaRestError as exc:
            return "ERROR: 执行失败：" + str(exc)

        mismatches = self._climate_mismatches(
            ent, target_hvac, target_fan, target_swing, target_temp
        )
        if mismatches:
            return (
                "WARN: 指令已发送但回读不符（%s 未达预期）；%s 实际：%s。"
                "别当成已成功，照实告诉用户。"
                % ("、".join(mismatches), ent["name"], _state_line(ent, include_caps=False))
            )
        final_attrs = ent.get("attributes") or {}
        final_state = str(ent.get("state") or "").lower()
        if str(hvac or "").lower() != "off" and final_state in (
            "off",
            "unknown",
            "unavailable",
            "",
        ):
            return (
                "OK: %s（%s）参数已设置，但设备现在是关闭状态（本次没有开机）：%s。"
                "要开机请再调 turn_on_off(on=true)，别当成已开机。"
                % (ent["name"], entity_id, _state_line(ent, include_caps=False))
            )
        if final_state not in (
            "off",
            "unknown",
            "unavailable",
            "",
        ):
            prefs = {"hvac_mode": ent.get("state")}
            for key in ("fan_mode", "swing_mode", "temperature"):
                value = final_attrs.get(key)
                if value is not None:
                    prefs[key] = value
            self.memory.update_preference(entity_id, **prefs)
        return "OK: %s（%s）已生效并回读确认：%s" % (
            ent["name"],
            entity_id,
            _state_line(ent, include_caps=False),
        )

    async def turn_on_off(self, on, entity_id=None, name=None, area=None, domain=None):
        await self.refresh()
        if not isinstance(on, bool):
            if str(on).strip().lower() in ("true", "1", "yes"):
                on = True
            elif str(on).strip().lower() in ("false", "0", "no"):
                on = False
            else:
                return "ERROR: on 必须是 true/false。"
        status, payload = self._resolve_one(
            entity_id=entity_id, name=name, area=area, domain=domain
        )
        if status == "none":
            return "ERROR: " + payload
        if status == "ask":
            return "ASK: " + payload
        ent = payload
        entity_id = ent["entity_id"]
        dom = ent["domain"]
        if dom not in ONOFF_DOMAINS:
            return "ERROR: %s（%s 域）不支持直接开关，用 control_device 调对应服务。" % (
                entity_id,
                dom,
            )
        if str(ent.get("state") or "").lower() == "unavailable":
            return "ERROR: %s 当前不可用（unavailable），可能离线。" % entity_id
        service = "turn_on" if on else "turn_off"
        try:
            await self._call_service(dom, service, {"entity_id": entity_id})
            def matched(e):
                state = str(e.get("state") or "").lower()
                if on:
                    return state not in ("off", "unknown", "unavailable", "")
                return state == "off"
            ent2 = await self._wait_until(entity_id, matched, timeout=1.6)
        except HaRestError as exc:
            return "ERROR: 执行失败：" + str(exc)
        if ent2 is not None and matched(ent2):
            action_text = "打开" if on else "关闭"
            return "OK: %s（%s）已%s并回读确认：%s" % (
                ent2["name"],
                entity_id,
                action_text,
                _state_line(ent2, include_caps=False),
            )
        actual = _state_line(ent2, include_caps=False) if ent2 else "读不到状态"
        return (
            "WARN: 已发送%s指令，但回读状态未变：%s（%s）。设备可能没响应，别当成已成功。"
            % ("打开" if on else "关闭", actual, entity_id)
        )

    async def control_device(
        self,
        action,
        entity_id=None,
        data=None,
        user_text="",
        name=None,
        area=None,
    ):
        action = str(action or "").strip()
        entity_id = str(entity_id or "").strip()
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return "ERROR: data 必须是对象。"
        ok, reason = validate_action_call(action, data)
        if not ok:
            return "ERROR: " + reason
        domain, service = action.split(".", 1)
        if domain == "climate":
            return "ERROR: climate 设备请用 set_climate（支持回读和档位/摇头保护）。"
        if domain == "lock" and not _explicit_lock_command(user_text):
            return (
                "ERROR: 门锁默认只能查询；用户没有明确说锁门/开门，不能操作门锁。"
            )
        await self.refresh()
        if entity_id:
            ent = self._by_id.get(entity_id)
            if not ent:
                return (
                    "ERROR: 没找到实体 %s，可用 name/area 重新解析或先 list_devices。"
                    % entity_id
                )
        else:
            if not str(name or "").strip() and not str(area or "").strip():
                return "ERROR: 需要 entity_id，或传 name/area 让我解析。"
            status, payload = self._resolve_one(
                name=name,
                area=area,
                domain=domain,
            )
            if status == "none":
                return "ERROR: " + payload
            if status == "ask":
                return "ASK: " + payload
            ent = payload
            entity_id = ent["entity_id"]
        if ent["domain"] != domain:
            return "ERROR: %s 属于 %s 域，不能用 %s。" % (entity_id, ent["domain"], action)
        payload = dict(data)
        payload["entity_id"] = entity_id
        before = (ent.get("state"), json.dumps(ent.get("attributes") or {}, sort_keys=True, default=str))
        try:
            await self._call_service(domain, service, payload)
            if domain in ("script", "scene"):
                return "OK: 已执行 %s -> %s（%s）" % (action, ent["name"], entity_id)
            def changed(e):
                after = (
                    e.get("state"),
                    json.dumps(e.get("attributes") or {}, sort_keys=True, default=str),
                )
                return after != before
            ent2 = await self._wait_until(entity_id, changed, timeout=1.4)
        except HaRestError as exc:
            return "ERROR: 执行失败：" + str(exc)
        after = (
            ent2.get("state"),
            json.dumps(ent2.get("attributes") or {}, sort_keys=True, default=str),
        ) if ent2 else None
        if ent2 is not None and after != before:
            prefs = {
                key: value
                for key, value in payload.items()
                if key != "entity_id" and value not in (None, "")
            }
            if prefs:
                self.memory.update_preference(entity_id, **prefs)
            return "OK: 已执行 %s；%s 当前：%s" % (
                action,
                ent2["name"],
                _state_line(ent2, include_caps=False),
            )
        actual = _state_line(ent2, include_caps=False) if ent2 else "读不到状态"
        return (
            "WARN: 已发送 %s，但 %s 状态没变化：%s。"
            "如果本来就该没变化可照实说明，别硬说成功。"
            % (action, entity_id, actual)
        )

    async def get_time(self):
        now = datetime.now()
        weekdays = "一二三四五六日"
        return "现在是 %s，星期%s。" % (
            now.strftime("%Y-%m-%d %H:%M"),
            weekdays[now.weekday()],
        )

    async def execute(self, name, arguments, user_text=""):
        args = arguments if isinstance(arguments, dict) else {}
        try:
            if name == "list_devices":
                return await self.list_devices(
                    area=args.get("area"), domain=args.get("domain"), query=args.get("query")
                )
            if name == "get_state":
                return await self.get_state(
                    name=args.get("name"),
                    entity_id=args.get("entity_id"),
                    area=args.get("area"),
                    domain=args.get("domain"),
                )
            if name == "set_climate":
                return await self.set_climate(
                    entity_id=args.get("entity_id"),
                    hvac_mode=args.get("hvac_mode"),
                    fan_mode=args.get("fan_mode"),
                    swing_mode=args.get("swing_mode"),
                    temperature=args.get("temperature"),
                    name=args.get("name"),
                    area=args.get("area"),
                )
            if name == "turn_on_off":
                return await self.turn_on_off(
                    on=args.get("on"),
                    entity_id=args.get("entity_id"),
                    name=args.get("name"),
                    area=args.get("area"),
                    domain=args.get("domain"),
                )
            if name == "control_device":
                return await self.control_device(
                    action=args.get("action"),
                    entity_id=args.get("entity_id"),
                    data=args.get("data"),
                    user_text=user_text,
                    name=args.get("name"),
                    area=args.get("area"),
                )
            if name == "get_time":
                return await self.get_time()
            return "ERROR: 没有这个工具：" + str(name)
        except HaRestError as exc:
            return "ERROR: " + str(exc)
        except Exception as exc:
            LOG.exception("tool %s failed", name)
            return "ERROR: 工具执行异常：" + str(exc)[:200]
