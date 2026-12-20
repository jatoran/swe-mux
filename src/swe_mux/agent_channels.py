"""Opt-in project channels with an ordered log and one cursor per conversation."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from typing import Any

from .config import agent_message_bounds
from .project_scope import record_scope
from .prompt_queue import QueueError

log = logging.getLogger("swe_mux.agent_channels")


def channel_operation(
    db: sqlite3.Connection,
    *,
    project: str,
    channel: str,
    sid: str,
    run: str,
    action: str,
    mode: str,
    body: str,
    mentions: list[str],
    reply: int | None,
    budget: int,
    thread_limit: int,
    live: dict[str, str],
) -> dict[str, Any]:
    now = time.time()
    key = (project, channel)
    members = {
        r["session"]: dict(r)
        for r in db.execute("SELECT * FROM inbox_members WHERE project=? AND channel=?", key)
        if live.get(r["session"]) == r["run"]
    }
    me = members.get(sid)
    if action == "join":
        if not me and len(members) >= 32:
            raise QueueError("channel_full", "a channel holds up to 32 runs")
        if (
            not me
            and db.execute(
                "SELECT count(*) FROM inbox_members WHERE session=? AND run=?",
                (sid, run),
            ).fetchone()[0]
            >= 32
        ):
            raise QueueError("channel_limit", "leave a channel before joining another")
        last = db.execute(
            "SELECT COALESCE(MAX(id),0) FROM inbox_posts WHERE project=? AND channel=?",
            key,
        ).fetchone()[0]
        db.execute(
            "INSERT OR REPLACE INTO inbox_members VALUES(?,?,?,?,?,?,?)",
            (*key, sid, run, mode, me["cursor"] if me else last, now),
        )
        return {"mode": mode, "members": sorted(set(members) | {sid})}
    if not me:
        raise QueueError("not_joined", "join the channel in this run first", status=403)
    if action == "leave":
        db.execute(
            "DELETE FROM inbox_members WHERE project=? AND channel=? AND session=?", (*key, sid)
        )
        return {"left": True}
    if action == "read":
        posts = [
            dict(row)
            for row in db.execute(
                "SELECT id,session,body,mentions,reply_to,created FROM inbox_posts"
                " WHERE project=? AND channel=? AND id>? ORDER BY id LIMIT 21",
                (*key, me["cursor"]),
            )
        ]
        page = posts[:20]
        for post in page:
            post["mentions"] = json.loads(post["mentions"])
        cursor = page[-1]["id"] if page else me["cursor"]
        db.execute(
            "UPDATE inbox_members SET cursor=?, updated=?"
            " WHERE project=? AND channel=? AND session=?",
            (cursor, now, *key, sid),
        )
        return {
            "messages": page,
            "more": len(posts) > len(page),
            "cursor": cursor,
            "members": sorted(members),
            "mode": me["mode"],
        }
    if not set(mentions) <= members.keys():
        raise QueueError("unknown_member", "mention only active members by session id")
    if (
        reply is not None
        and not db.execute(
            "SELECT 1 FROM inbox_posts WHERE project=? AND channel=? AND id=?",
            (*key, reply),
        ).fetchone()
    ):
        raise QueueError("unknown_post", "reply_to must name a post in this channel")
    used = db.execute(
        "SELECT COUNT(*) FROM inbox_posts WHERE session=? AND created>?",
        (sid, now - 3600),
    ).fetchone()[0]
    total = db.execute(
        "SELECT COUNT(*) FROM inbox_posts WHERE project=? AND channel=? AND created>?",
        (*key, now - 3600),
    ).fetchone()[0]
    if used >= budget or total >= thread_limit:
        raise QueueError("channel_budget", "hourly posting limit reached", status=429)
    post_id = db.execute(
        "INSERT INTO inbox_posts(project,channel,session,run,body,mentions,reply_to,created)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (*key, sid, run, body, json.dumps(mentions), reply, now),
    ).lastrowid
    return {
        "post_id": post_id,
        "recipients": {
            member: info["run"]
            for member, info in members.items()
            if member != sid
            and (info["mode"] == "all" or (info["mode"] == "mentions" and member in mentions))
        },
    }


async def channel_call(service: Any, caller: Any, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", ""))
    channel = str(args.get("channel", ""))
    mode = str(args.get("mode", "mentions"))
    body = str(args.get("body", "")).strip()
    mentions = args.get("mentions", [])
    reply = args.get("reply_to")
    if not service.config.agent_messaging_enabled:
        raise QueueError("agent_messaging_disabled", "agent messaging disabled", status=403)
    if (
        action not in {"join", "leave", "read", "post"}
        or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", channel)
        or mode not in {"mentions", "all", "quiet"}
        or not isinstance(mentions, list)
        or len(mentions) > 32
        or not all(isinstance(m, str) for m in mentions)
        or (reply is not None and type(reply) is not int)
        or (
            action == "post"
            and not 0 < len(body) <= min(2000, service.config.agent_message_max_chars - 128)
        )
    ):
        raise QueueError("invalid_channel", "invalid channel operation or post size", status=400)
    project, scope = record_scope(caller.record)
    sid, run = caller.record.id, caller.record.agent_run_id
    live = {
        s.record.id: s.record.agent_run_id
        for s in service.sessions.sessions.values()
        if s.record.state not in {"exited", "crashed"}
        and s.record.agent_run_id
        and (
            record_scope(s.record)[0] == project
            if project
            else record_scope(s.record) == ("", scope)
        )
    }
    if not (project or scope) or not run or live.get(sid) != run:
        raise QueueError("missing_scope", "a live project conversation is required")
    bounds = agent_message_bounds(service.config)
    result = await service.queue.store.channel(
        project=f"p:{project}" if project else f"s:{scope}",
        channel=channel,
        sid=sid,
        run=run,
        action=action,
        mode=mode,
        body=body,
        mentions=mentions,
        reply=reply,
        budget=bounds.hourly_budget,
        thread_limit=bounds.max_thread_turns,
        live=live,
    )
    log.info(
        "channel action=%s name=%s caller=%s run=%s post=%s cursor=%s",
        action,
        channel,
        sid,
        run,
        result.get("post_id"),
        result.get("cursor"),
    )
    if action == "post":
        deliveries = {}
        for target, expected in result.pop("recipients").items():
            try:
                sent = await service.notify(
                    caller,
                    target=target,
                    body=f"[#{channel} · {result['post_id']}] {body}",
                    correlation_id=f"channel:{result['post_id']}:{target}",
                    priority="normal" if target in mentions else "fyi",
                    expected_run=expected,
                    envelope="compact",
                )
                deliveries[target] = sent["state"]
            except QueueError as exc:
                deliveries[target] = exc.code
                log.info(
                    "channel post=%s target=%s refused=%s", result["post_id"], target, exc.code
                )
        result["notifications"] = deliveries
    return {"channel": channel, **result}
