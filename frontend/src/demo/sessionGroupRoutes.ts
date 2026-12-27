import type { SessionGroupRecord, SessionGroupsDocument } from '../sessionGroups.ts'
import { apply, demoId, project, session } from './store.ts'

/**
 * The demo daemon's half of session groups: the five edits a person can make, over the same
 * document the real one keeps. Who may move what is the daemon's rule and not repeated here,
 * because the demo has no agent to refuse.
 */

type Body = {
  name?: string; session_ids?: string[]; group_id?: string | null
  group_ids?: string[]
}
type Edit = (groups: SessionGroupRecord[], places: Record<string, { group?: string }>, groupId: string, body: Body) => SessionGroupRecord[]

const answer = (edit: Edit) => (match: RegExpMatchArray, raw: unknown): unknown => {
  const projectId = decodeURIComponent(match[1])
  const current: SessionGroupsDocument = project(projectId)?.session_groups ?? {}
  const places = structuredClone(current.sessions ?? {})
  const edited = edit([...(current.groups ?? [])], places, decodeURIComponent(match[2] ?? ''), (raw ?? {}) as Body)
  const used = new Set(Object.values(places).map(place => place.group))
  const session_groups: SessionGroupsDocument = { groups: edited.filter(group => used.has(group.id)), sessions: places }
  apply({ kind: 'project-patch', id: projectId, patch: { session_groups } })
  return { project_id: projectId, session_groups }
}

const place = (places: Record<string, { group?: string }>, ids: string[], group: string) => {
  for (const id of ids) places[id] = { group }
}

/**
 * What the daemon does by itself once one session has two live workers: files them together
 * under the name of the session that started them, which stays outside the group.
 * The group carries no name of its own, so it follows its owner's.
 */
export function gatherWorkers(owner: string, workers: readonly string[]): void {
  const projectId = session(owner)?.project_id
  if (!projectId || workers.length < 2) return
  const current: SessionGroupsDocument = project(projectId)?.session_groups ?? {}
  const places = structuredClone(current.sessions ?? {})
  const existing = current.groups?.find(group => group.origin === 'auto' && group.owner === owner)
  const group: SessionGroupRecord = existing ?? { id: demoId('g'), origin: 'auto', owner }
  place(places, [...workers], group.id)
  const groups = existing ? current.groups : [...(current.groups ?? []), group]
  apply({ kind: 'project-patch', id: projectId, patch: { session_groups: { groups, sessions: places } } })
}

export const sessionGroupRoutes = [
  {
    method: 'POST', pattern: /^\/api\/projects\/([^/]+)\/session-groups$/,
    handler: answer((groups, places, _id, body) => {
      const id = demoId('g')
      place(places, body.session_ids ?? [], id)
      return [...groups, { id, name: body.name ?? '', origin: 'user' }]
    }),
  },
  {
    method: 'PUT', pattern: /^\/api\/projects\/([^/]+)\/session-groups\/members$/,
    handler: answer((groups, places, _id, body) => {
      place(places, body.session_ids ?? [], body.group_id ?? '')
      return groups
    }),
  },
  {
    method: 'PUT', pattern: /^\/api\/projects\/([^/]+)\/session-groups\/order$/,
    handler: answer((groups, _places, _id, body) => {
      const order = body.group_ids ?? []
      return groups.sort((left, right) => order.indexOf(left.id) - order.indexOf(right.id))
    }),
  },
  {
    method: 'PATCH', pattern: /^\/api\/projects\/([^/]+)\/session-groups\/([^/]+)$/,
    handler: answer((groups, _places, id, body) =>
      groups.map(group => group.id === id ? { ...group, name: body.name ?? '' } : group)),
  },
  {
    method: 'DELETE', pattern: /^\/api\/projects\/([^/]+)\/session-groups\/([^/]+)$/,
    handler: answer((groups, places, id) => {
      place(places, Object.keys(places).filter(session => places[session].group === id), '')
      return groups.filter(group => group.id !== id)
    }),
  },
]
