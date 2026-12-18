import { isEnded } from './endedSessions.ts'
import { terminalIds, type PaneLayout } from './layout.ts'
import { sidebarSessionOrder, type DrawnSessionGroup } from './sessionGroups.ts'
import type { Project, Session } from './types.ts'

export type VoiceSessionAddress={projectNumber:number;sessionNumber:number}

export type VoiceNavigationIndex={
  projects:Project[]
  projectNumberById:Map<string,number>
  sessionsByProject:Map<string,Session[]>
  sessionAddressById:Map<string,VoiceSessionAddress>
}

/**
 * Build the spoken navigation index from the same ordering the sidebar renders.
 * Pending optimistic rows are not addressable because their ids and placement are not final.
 * Ended sessions number after every live one, where the sidebar's rolled-up row holds them, so
 * an ending never renumbers the live session drawn above it out of step with the screen.
 */
export function buildVoiceNavigationIndex(
  projects:Project[],
  sessions:Session[],
  layoutFor:(project:Project)=>PaneLayout,
  groupsFor:(project:Project)=>readonly DrawnSessionGroup[]=()=>[],
):VoiceNavigationIndex{
  const projectNumberById=new Map(projects.map((project,index)=>[project.id,index+1]))
  const sessionsByProject=new Map<string,Session[]>()
  const sessionAddressById=new Map<string,VoiceSessionAddress>()
  for(const [projectIndex,project] of projects.entries()){
    const ordered=sidebarSessionOrder(
      sessions.filter(session=>session.project_id===project.id&&!session.pending),
      terminalIds(layoutFor(project)),
      groupsFor(project),
    )
    sessionsByProject.set(project.id,ordered)
    ordered.forEach((session,sessionIndex)=>sessionAddressById.set(session.id,{
      projectNumber:projectIndex+1,
      sessionNumber:sessionIndex+1,
    }))
  }
  return{projects:[...projects],projectNumberById,sessionsByProject,sessionAddressById}
}

export function projectAtVoiceNumber(index:VoiceNavigationIndex,number:number):Project|null{
  return Number.isInteger(number)&&number>0?index.projects[number-1]||null:null
}

export function sessionAtVoiceNumber(
  index:VoiceNavigationIndex,projectId:string,number:number,
):Session|null{
  return Number.isInteger(number)&&number>0?index.sessionsByProject.get(projectId)?.[number-1]||null:null
}

/** Resolve a neighboring live session from the canonical rendered order without wrapping.
 *  Ended sessions are stepped over, and so are `hidden` ones in a folded session group: their
 *  rows are out of sight, so landing on one would look like the workspace jumping somewhere
 *  the sidebar does not show. */
export function adjacentVoiceSession(
  index:VoiceNavigationIndex,
  projectId:string,
  sessionId:string,
  direction:-1|1,
  hidden:ReadonlySet<string>=new Set(),
):Session|null{
  const ordered=index.sessionsByProject.get(projectId)||[]
  const current=ordered.findIndex(session=>session.id===sessionId)
  if(current<0)return null
  for(let index=current+direction;index>=0&&index<ordered.length;index+=direction){
    if(!isEnded(ordered[index])&&!hidden.has(ordered[index].id))return ordered[index]
  }
  return null
}
