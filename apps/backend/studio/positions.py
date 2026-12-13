"""Resolve project bindings from the same fixed positions the workbench manages."""

from uuid import UUID

import httpx
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from contracts.agent_management_v1 import POSITIONS


REQUIRED = tuple(role for role in POSITIONS if role != "sound_director")


def production_agents():
    url, token = settings.AGENT_SERVICE_URL, settings.AGENT_MANAGEMENT_TOKEN
    if not url or not token:
        raise ImproperlyConfigured("请配置 Agent 服务地址与管理令牌。")
    try:
        response = httpx.get(
            f"{url.rstrip('/')}/internal/v1/manage/agents", params={"limit": 50},
            headers={"Authorization": f"Bearer {token}"}, timeout=5, trust_env=False,
        )
        response.raise_for_status()
        items = response.json()["items"]
        agents = {item["role"]: item for item in items}
        ids = {role: str(UUID(item["id"])) for role, item in agents.items()}
        if len(agents) != len(items) or agents.keys() != POSITIONS.keys() or len(set(ids.values())) != len(ids):
            raise ValueError
        missing = [
            POSITIONS[role] for role in REQUIRED
            if agents[role]["status"] != "started" or not agents[role]["modelId"]
        ]
    except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ImproperlyConfigured("无法读取固定岗位，请检查 Agent 服务版本、连接与管理令牌。") from exc
    if missing:
        raise ImproperlyConfigured("请在 Agent 管理中配置模型并启动以下岗位：" + "、".join(missing))
    return {role: ids[role] for role in REQUIRED}
