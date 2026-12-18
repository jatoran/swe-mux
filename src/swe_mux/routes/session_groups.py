"""A person's edits to a Project's session groups (`session_groups.py`).

Every route here records the placement as the person's, which no agent may then undo, so each
refuses a call from an agent's own pane; agents have `set_session_group` instead. Each answers
with the Project's whole groups document, because one edit can drop a group it emptied.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web

from .. import app_keys as keys
from ..http_support import json_response
from ..session_groups import GroupRefused, SessionGroups
from ..ui_messages import ui_message
from .support import refuse_agent_session_caller

_STATUS = {
    "unknown_project": 404,
    "unknown_group": 404,
    "unknown_session": 404,
    "order_conflict": 409,
}


def _strings(body: dict[str, Any], key: str) -> list[str]:
    value = body.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError({key: ui_message("session_groups.ids_required")})
    return value


async def _edit(request: web.Request, operation: str) -> web.Response:
    refuse_agent_session_caller(request, operation="changing session groups over HTTP")
    groups: SessionGroups = request.app[keys.SESSION_GROUPS]
    project_id = request.match_info["project_id"]
    group_id = request.match_info.get("group_id", "")
    body = await request.json() if request.can_read_body else {}
    try:
        if operation == "create":
            await groups.create(project_id, body.get("name"), _strings(body, "session_ids"))
        elif operation == "rename":
            await groups.rename(project_id, group_id, body.get("name"))
        elif operation == "break_up":
            await groups.break_up(project_id, group_id)
        elif operation == "move":
            await groups.move(
                project_id, _strings(body, "session_ids"), str(body.get("group_id") or "")
            )
        else:
            await groups.reorder(
                project_id, _strings(body, "group_ids"), _strings(body, "expected_order")
            )
    except GroupRefused as refusal:
        return json_response(
            {"error": str(refusal), "code": refusal.code}, _STATUS.get(refusal.code, 400)
        )
    project = request.app[keys.PROJECTS].projects[project_id]
    return json_response({"project_id": project_id, "session_groups": project.session_groups})


async def create_session_group(request: web.Request) -> web.Response:
    return await _edit(request, "create")


async def rename_session_group(request: web.Request) -> web.Response:
    return await _edit(request, "rename")


async def break_up_session_group(request: web.Request) -> web.Response:
    return await _edit(request, "break_up")


async def move_sessions_to_group(request: web.Request) -> web.Response:
    return await _edit(request, "move")


async def reorder_session_groups(request: web.Request) -> web.Response:
    return await _edit(request, "reorder")


_BASE = "/api/projects/{project_id}/session-groups"

ROUTES: tuple[web.RouteDef, ...] = (
    web.post(_BASE, create_session_group),
    web.put(f"{_BASE}/order", reorder_session_groups),
    web.put(f"{_BASE}/members", move_sessions_to_group),
    web.patch(f"{_BASE}/{{group_id}}", rename_session_group),
    web.delete(f"{_BASE}/{{group_id}}", break_up_session_group),
)
