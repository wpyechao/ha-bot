import json
import os
import threading
from pathlib import Path

HISTORY_MAX_MESSAGES = 10
HISTORY_ITEM_MAX_CHARS = 300
SUMMARY_MAX_CHARS = 600
MAX_ALIASES = 200


def default_memory_path(weixin_state_dir):
    return Path(weixin_state_dir).expanduser().resolve().parent / "memory.json"


class MemoryStore:
    def __init__(self, path=None):
        self.path = Path(path).expanduser() if path else None
        self._lock = threading.RLock()
        self._data = self._load()

    @staticmethod
    def _empty():
        return {"aliases": {}, "preferences": {}, "conversations": {}}

    def _load(self):
        if self.path and self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = self._empty()
                    for key in ("aliases", "preferences", "conversations"):
                        if isinstance(raw.get(key), dict):
                            data[key] = raw[key]
                    return data
            except Exception:
                pass
        return self._empty()

    def _save_locked(self):
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    def get_aliases(self):
        with self._lock:
            return dict(self._data["aliases"])

    def set_alias(self, alias, entity_id):
        alias = str(alias or "").strip().lower()
        entity_id = str(entity_id or "").strip()
        if not alias or not entity_id:
            return
        with self._lock:
            aliases = self._data["aliases"]
            if aliases.get(alias) == entity_id:
                return
            aliases[alias] = entity_id
            while len(aliases) > MAX_ALIASES:
                aliases.pop(next(iter(aliases)))
            self._save_locked()

    def get_preferences(self):
        with self._lock:
            return {
                eid: dict(pref)
                for eid, pref in self._data["preferences"].items()
                if isinstance(pref, dict)
            }

    def get_preference(self, entity_id):
        with self._lock:
            pref = self._data["preferences"].get(entity_id)
            return dict(pref) if isinstance(pref, dict) else {}

    def update_preference(self, entity_id, **fields):
        entity_id = str(entity_id or "").strip()
        clean = {k: v for k, v in fields.items() if v not in (None, "")}
        if not entity_id or not clean:
            return
        with self._lock:
            pref = self._data["preferences"].setdefault(entity_id, {})
            if not isinstance(pref, dict):
                pref = {}
                self._data["preferences"][entity_id] = pref
            pref.update(clean)
            self._save_locked()

    def get_conversation(self, conversation_id):
        with self._lock:
            conv = self._data["conversations"].get(conversation_id)
            if not isinstance(conv, dict):
                return [], ""
            messages = [
                dict(item)
                for item in (conv.get("messages") or [])
                if isinstance(item, dict)
            ]
            return messages, str(conv.get("summary") or "")

    def append_turn(self, conversation_id, user_text, assistant_text):
        with self._lock:
            conv = self._data["conversations"].setdefault(
                conversation_id, {"messages": [], "summary": ""}
            )
            if not isinstance(conv, dict):
                conv = {"messages": [], "summary": ""}
                self._data["conversations"][conversation_id] = conv
            messages = [
                dict(item)
                for item in (conv.get("messages") or [])
                if isinstance(item, dict)
            ]
            messages.append(
                {
                    "role": "user",
                    "content": str(user_text)[:HISTORY_ITEM_MAX_CHARS],
                }
            )
            messages.append(
                {
                    "role": "assistant",
                    "content": str(assistant_text)[:HISTORY_ITEM_MAX_CHARS],
                }
            )
            if len(messages) > HISTORY_MAX_MESSAGES:
                overflow = messages[:-HISTORY_MAX_MESSAGES]
                messages = messages[-HISTORY_MAX_MESSAGES:]
                lines = []
                for item in overflow:
                    speaker = "用户" if item.get("role") == "user" else "管家"
                    lines.append(
                        "%s：%s" % (speaker, str(item.get("content") or "")[:60])
                    )
                summary = "；".join(
                    part
                    for part in (str(conv.get("summary") or ""), "；".join(lines))
                    if part
                )
                conv["summary"] = summary[-SUMMARY_MAX_CHARS:]
            conv["messages"] = messages
            self._save_locked()
