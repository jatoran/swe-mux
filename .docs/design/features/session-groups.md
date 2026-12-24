# Session groups

A session group is a named, foldable set of one Project's sessions in the sidebar.
It exists because one agent can start many others, and their rows then bury the session a person is actually talking to.

It is not a *Group*, which holds Projects (`projects.md`), and not a tabbed pane, which holds terminals on screen (`workspace-layout.md`).
Every label, route, setting and tool says "session group" for that reason.

## Invariants

- **A person's placement is final.**
  Every membership records who made it: `user`, `agent` or `auto`.
  Nothing an agent or the daemon does moves a session a person placed, and a session a person took *out* of a group counts as placed.
- **A group changes only where a row is listed.**
  It never touches the pane tree, so grouping a session neither moves its tab nor changes what is on screen, and it gives nobody any authority over the session.
- **Groups are flat.**
  There is no group inside a group: a worker started by a grouped session joins that same group.
- **A group lasts as long as its sessions do.**
  It is drawn while one of them is live.
  An ended session is listed in the Project's `Ended (N)` row and keeps its membership, so resuming it returns it and brings the group back.
  Once the last member has been removed from the sidebar, the group is gone.
- **Groups belong to one Project** and are shared by every device.
  Only whether a group is folded is per device.

## How a session gets into a group

| Who | How | Recorded as |
| --- | --- | --- |
| A person | dragging the row onto a group, or the session menu's Session group list | `user` |
| An agent | `set_session_group`, or `group` on `request_spawn` | `agent` |
| A schedule | its `group`, when a spawn's run starts (`scheduled-runs.md`, "Schedule groups") | its author: `user` for a person's schedule, `agent` for an agent's |
| swe-mux | the second live worker one session starts | `auto` |

### Workers are grouped for the session that started them

When a session has two live workers that are in no group, swe-mux puts both in a group named after it, and later workers join them.
One helper beside its parent reads fine on its own, so a single worker stays loose.

- **The session that started them stays outside.**
  It is the one a person talks to, and folding the group must not fold it away.
- **The name follows the owner's** until somebody renames the group, because a session's title usually arrives after its first workers do.
  The last name is kept for an owner that has since been removed.
- **Breaking the group up is remembered.**
  That session's later workers are not gathered again.
- `session_group_workers` (Settings, Prompt queue, Agent actuation; on by default) turns the behaviour off.
  Existing groups stay, and a group named in a spawn is still used.

A spawn a person has to approve is filed when it is approved, under the session that asked for it.
A branch a person opens joins the group of the session it was branched from.
A restart, a resume, or any other replacement keeps the place, the group and the workers of the session it replaces.

Filing a session is never allowed to fail the spawn it belongs to: a failure is logged as `session_group_spawn_failed` and the session starts loose.

## What an agent may do

`set_session_group(group, session_id?)` moves the caller, or a session the caller started.
Any other session is refused as `not_yours`, and one a person placed as `placed_by_user`.
A name is matched whatever its capitals, and a group that was renamed is still found by the name the agent first gave it, so an agent does not recreate what a person renamed.
`list_sessions` and `get_session` carry `group` for a session that is in one, and `list_sessions` searches it.

There is no per-Project grant, because a group acts on no session and reaches no Project but its own.

## The sidebar

- Groups sit between the Project's loose sessions and its `Ended (N)` row.
  A small list icon, label, rule and count distinguish each group from the larger folder heading that starts a Project.
  A bracket runs from the label to the last session without taking width from the rows, so grouped and loose session titles line up.
  Narrow sidebars give long group labels up to two lines.
- **Only the arrow at the right folds a group.**
  The rest of the heading is what moves the group and opens its menu: drag on desktop, hold then drag on touch.
- **A folded heading answers for what it hides**, with the live count, the strongest state (needs a person, then working, then idle) and the unread ring a folded Group of Projects uses.
  It takes the selection highlight while the session on screen is inside it.
- Dropping a session on a group's heading or rows puts it in.
  Dragging it out among the loose rows takes it out and places it there.
  Groups are ordered only against each other, because a place between two loose sessions would be a place in the tab order.
- The heading's menu renames, folds and breaks up the group.
  Breaking up confirms nothing: the sessions and their tabs stay.
- Next and previous session step over a folded group unless the current session is in it.
- The header's fold-everything control folds Projects and Groups and leaves session groups as they were.
- The sidebar filter draws groups open and matches a group's name for the sessions in it.
  The count reflects the sessions shown and the fold arrow disappears until the filter clears.

## Contract

```text
POST   /projects/{project_id}/session-groups             {name, session_ids}
PATCH  /projects/{project_id}/session-groups/{group_id}  {name}
DELETE /projects/{project_id}/session-groups/{group_id}
PUT    /projects/{project_id}/session-groups/members     {session_ids, group_id}
PUT    /projects/{project_id}/session-groups/order       {group_ids, expected_order}
```

Each answers `{project_id, session_groups}`, the Project's whole document, and Project payloads carry the same `session_groups`.
`group_id: null` takes the sessions out of their groups.
They are a person's acts, so a request from an agent's own pane is refused; an agent has the tool.

```text
session_groups: {
  groups:   [{id, name, label, origin, owner, asked}]
  sessions: {session_id: {parent, group, by, auto_off, at}}
}
```

- `name` is empty while the group goes by its owner's name, and `label` is the last copy of that name.
- `parent` is the session that started this one, kept whether or not it is in a group.
- `auto_off` marks a session whose workers are no longer gathered.

Every change emits `session_groups_changed {project_id, action, by, group_id, group_name, session_ids}` and writes a log line of the same name.

| Refusal | Status | When |
| --- | --- | --- |
| `unknown_project`, `unknown_group`, `unknown_session` | 404 | it has gone, usually because another device acted first |
| `order_conflict` | 409 | the order changed since it was read |
| `invalid_order` | 400 | the new order leaves a group out or names one twice |
| `invalid_name` | 400 | empty, longer than 60 characters, or not printable |
| `no_sessions` | 400 | a group has to start with at least one session |

## Key files

- `src/swe_mux/session_groups.py`
- `src/swe_mux/routes/session_groups.py`
- `frontend/src/sessionGroups.ts`
- `frontend/src/App.tsx` (`sessionGroupBlock`, `beginSessionGroupDrag`, `editSessionGroups`)
