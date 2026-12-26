import logging

import requests

LOG = logging.getLogger("ha-bot.ha")

AREA_TEMPLATE = (
    "{% for s in states %}{{ s.entity_id }}={{ area_name(s.entity_id) or '' }}\n{% endfor %}"
)


class HaRestError(RuntimeError):
    pass


class HomeAssistantREST:
    def __init__(self, base_url, token, timeout=10):
        self.base_url = str(base_url).rstrip("/")
        self.token = str(token)
        self.timeout = timeout

    def _headers(self):
        return {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
        }

    def _request(self, method, path, **kwargs):
        try:
            response = requests.request(
                method,
                self.base_url + path,
                headers=self._headers(),
                timeout=self.timeout,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise HaRestError("HA REST 请求失败：" + str(exc)[:160]) from exc
        if response.status_code >= 400:
            raise HaRestError(
                "HA REST HTTP %d：%s"
                % (response.status_code, (response.text or "")[:200])
            )
        return response

    def fetch_states(self):
        data = self._request("GET", "/api/states").json()
        if not isinstance(data, list):
            raise HaRestError("HA states 返回格式异常")
        return data

    def fetch_areas(self):
        response = self._request(
            "POST",
            "/api/template",
            json={"template": AREA_TEMPLATE},
        )
        areas = {}
        for line in (response.text or "").splitlines():
            if "=" not in line:
                continue
            entity_id, area = line.split("=", 1)
            entity_id = entity_id.strip()
            if entity_id:
                areas[entity_id] = area.strip()
        return areas

    def fetch_snapshot(self):
        states = self.fetch_states()
        try:
            areas = self.fetch_areas()
        except HaRestError as exc:
            LOG.warning("fetch area map failed: %s", exc)
            areas = {}
        return build_entities(states, areas)

    def call_service(self, domain, service, data):
        response = self._request(
            "POST",
            "/api/services/%s/%s" % (domain, service),
            json=data,
        )
        try:
            return response.json()
        except ValueError:
            return {}


def build_entities(states, areas):
    entities = []
    for state in states:
        if not isinstance(state, dict):
            continue
        entity_id = str(state.get("entity_id") or "").strip()
        if not entity_id or "." not in entity_id:
            continue
        attrs = state.get("attributes")
        if not isinstance(attrs, dict):
            attrs = {}
        entities.append(
            {
                "entity_id": entity_id,
                "domain": entity_id.split(".", 1)[0],
                "name": str(attrs.get("friendly_name") or entity_id.split(".", 1)[1]),
                "area": str(areas.get(entity_id) or ""),
                "state": state.get("state"),
                "attributes": attrs,
            }
        )
    return entities
