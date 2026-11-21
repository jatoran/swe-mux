import { t } from './localization/index.ts'
// `resets_at` is a provider instant the daemon captured and stores, so every
// countdown here is aged on the daemon's clock (`serverNow`) rather than the
// browser's. A remote client a minute out of step would otherwise report a quota
// window as reset while the daemon still holds it throttled.
import { serverNow } from './serverClock.ts'

export type QuotaWindowDisplay={used_percent:number;resets_at?:number|null}
/** A window a report-only provider reports beyond its session/weekly pair: agy's limits for
 *  the Claude and GPT models it serves, and for Gemini 4 Argon. `group` is the provider's own
 *  name for the models the window covers, shown as it arrives. */
export type QuotaExtraWindowDisplay=QuotaWindowDisplay&{key:string;group:string;window?:string|null;window_minutes?:number|null}
export type QuotaAccountDisplay={quota?:{status:string;error?:string|null;session?:QuotaWindowDisplay|null;weekly?:QuotaWindowDisplay|null;fable?:QuotaWindowDisplay|null;extra_windows?:QuotaExtraWindowDisplay[]|null;primary_group?:string|null}|null}

export const percent=(window?:QuotaWindowDisplay|null)=>window?`${Math.round(window.used_percent)}%`:'—'

export const accountAbbreviation=(label:string)=>[...label.trim()].slice(0,4).join('').toUpperCase()||'—'

export const formatResetRemaining=(resetsAt?:number|null,nowSeconds=serverNow())=>{
  if(!resetsAt)return ''
  const seconds=Math.max(0,Math.ceil(resetsAt-nowSeconds))
  if(seconds<60)return t("providerAccountDisplay.bc5702638a")
  const minutes=Math.ceil(seconds/60),days=Math.floor(minutes/1440),hours=Math.floor((minutes%1440)/60)
  if(days)return t("providerAccountDisplay.b615c165b8", { value1: days, value2: hours?`${hours}h`:'' })
  const mins=minutes%60
  return hours?t("providerAccountDisplay.85de4e3387", { value1: hours, value2: mins?`${mins}m`:'' }):t("providerAccountDisplay.10767db0b0", { value1: minutes })
}

export const quotaWindowSummary=(window?:QuotaWindowDisplay|null,nowSeconds=serverNow())=>window?`${percent(window)}${window.resets_at?` ${formatResetRemaining(window.resets_at,nowSeconds)}`:''}`:'—'
export const quotaSummary=(account?:QuotaAccountDisplay,nowSeconds=serverNow())=>account?.quota?.status==='error'?t("providerAccountDisplay.ba691ba042"):`${quotaWindowSummary(account?.quota?.session,nowSeconds)} - ${quotaWindowSummary(account?.quota?.weekly,nowSeconds)}${account?.quota?.fable?t("providerAccountDisplay.fa8e41ad44", { value1: percent(account.quota.fable) }):''}`

export type ProviderQuotaWindows={session:QuotaWindowDisplay|null;weekly:QuotaWindowDisplay|null;fable:QuotaWindowDisplay|null}

/** A window the provider actually reported a number for; anything else reads as absent. */
const readableWindow=(window?:QuotaWindowDisplay|null)=>
  window&&typeof window.used_percent==='number'?window:null

/** Every quota window of each active account, keyed by provider.
 *
 * A failed poll invalidates the whole account rather than the one window that
 * errored, so all three come back null instead of showing a stale mix that reads
 * as current.
 */
export function providerQuotaWindows(
  accounts:Array<{provider:string;id:string}&QuotaAccountDisplay>,
  selected:Record<string,string|null>,
):Record<string,ProviderQuotaWindows>{
  const result:Record<string,ProviderQuotaWindows>={}
  for(const account of accounts){
    if(selected[account.provider]!==account.id)continue
    const quota=account.quota?.status==='error'?null:account.quota
    result[account.provider]={
      session:readableWindow(quota?.session),
      weekly:readableWindow(quota?.weekly),
      fable:readableWindow(quota?.fable),
    }
  }
  return result
}

/** Shared severity band so every condensed indicator colours the same way. */
/** A sign-in the daemon is running, or how the last one ended. */
export type LoginDisplay={provider:string;state:'running'|'succeeded'|'failed';started_at:number;finished_at?:number|null;account_id?:string|null;label?:string|null;error?:string|null;replacing?:string|null}
export type LoginMap=Record<string,LoginDisplay|null>

export const loginOf=(login:LoginMap|undefined|null,provider:string):LoginDisplay|null=>login?.[provider]||null
/** Whether anything is in flight, which is what tightens the accounts poll. A `succeeded`
 *  or `failed` entry is a result to read, not something to keep asking about. */
export const loginRunning=(login?:LoginMap|null):boolean=>Object.values(login||{}).some(entry=>entry?.state==='running')
/** What "sign in" will actually run on the daemon host, for the control's tooltip.
 *
 *  Read from the accounts payload rather than compiled in here. The daemon builds it from
 *  the *configured* executable and the provider profile's own login argv, so a browser copy
 *  would be a second version of a daemon-owned fact - and would still have named the default
 *  CLI on an install that pointed `harness_exe` somewhere else. A daemon that does not
 *  report one gets a tooltip that describes the action instead of naming a command it
 *  cannot vouch for. */
export const loginCommand=(commands:Record<string,string>|undefined|null,provider:string):string=>commands?.[provider]||''
export const signInTitle=(commands:Record<string,string>|undefined|null,provider:string):string=>{
  const command=loginCommand(commands,provider)
  return command
    ?t("providerAccountDisplay.5eb99d1c32", { value1: command })
    :t("providerAccountDisplay.4d57a39dba", { value1: provider })
}

export type UsageBand='unknown'|'ok'|'warn'|'critical'
export const usageBand=(percent?:number|null):UsageBand=>
  typeof percent!=='number'?'unknown':percent>=90?'critical':percent>=75?'warn':'ok'

/** Band the number the surface actually prints, not the one behind it.
 *
 * Every condensed indicator rounds before showing, so banding the raw value paints a
 * chip that reads `90` in the warn colour whenever the truth is 89.6 — the colour then
 * contradicts the digits beside it, and 90 is exactly where a user starts watching. */
export const shownUsageBand=(percent?:number|null):UsageBand=>
  usageBand(typeof percent==='number'?Math.round(percent):percent)

export type QuotaGridSegment={key:'session'|'weekly'|'fable';heading:string;text:string;band:UsageBand}

/** The shared desktop/mobile grid: reset or Fable heading, then usage percentage.
 *
 * Only windows the provider reports get columns. The visible percentage signs make
 * every value self-describing, so an unavailable session window does not need a dash
 * placeholder before the weekly value.
 */
export function quotaGridSegments(windows?:ProviderQuotaWindows|null,nowSeconds=serverNow()):QuotaGridSegment[]{
  const slots:Array<{key:QuotaGridSegment['key'];window:QuotaWindowDisplay|null}>=[
    {key:'session',window:windows?.session||null},
    {key:'weekly',window:windows?.weekly||null},
  ]
  if(windows?.fable)slots.push({key:'fable',window:windows.fable})
  return slots.filter((slot):slot is {key:QuotaGridSegment['key'];window:QuotaWindowDisplay}=>!!slot.window).map(slot=>({
    key:slot.key,
    heading:slot.key==='fable'?t("providerAccountDisplay.6489664b94"):formatResetRemaining(slot.window?.resets_at,nowSeconds)||'—',
    text:percent(slot.window),
    band:shownUsageBand(slot.window?.used_percent),
  }))
}

export type QuotaRowCell={key:QuotaGridSegment['key'];percent:string;reset:string;qualifier:'/5h'|'/7d'|'fable'}

/** Whether any account in a provider's list reports a Fable window.
 *
 * The section's columns are decided once, for every row in it, rather than per account:
 * a provider that never reports Fable should not carry an empty third column, and a
 * provider that does must carry it on every row - including the accounts that happen to
 * have no reading - or the column stops being a column. */
export const hasFableWindow=(accounts:QuotaAccountDisplay[]):boolean=>
  accounts.some(account=>account.quota?.status!=='error'&&!!account.quota?.fable)

/** One account's quota windows as aligned cells rather than as a sentence.
 *
 * `quotaSummary` joins the same three figures with separators, which reads fine for one
 * account and stops reading at all for several: `5% 4h3m - 63% 3d1h` and
 * `71% 22m - 100% 6d23h` are different lengths, so stacked in the switcher no two
 * percentages sit above each other and the eye cannot compare the thing the list exists
 * to compare. The cells are fixed-order and fixed-width, so every row's 5h figure is in
 * the 5h column.
 *
 * A window the account has no reading for still gets its cell: a row that omitted it
 * would shift every column after it, which is the defect rather than a smaller version
 * of it. */
export function quotaRowCells(account:QuotaAccountDisplay|undefined,fable:boolean,nowSeconds=serverNow()):QuotaRowCell[]{
  // An errored poll invalidates the whole account, the same rule `providerQuotaWindows`
  // applies: a stale mix of one good window and two missing ones reads as current.
  const quota=account?.quota?.status==='error'?null:account?.quota
  const cell=(key:QuotaRowCell['key'],window?:QuotaWindowDisplay|null):QuotaRowCell=>({
    key,
    percent:percent(readableWindow(window)),
    // Fable reports no reset instant of its own; the weekly window beside it is the one
    // that rolls over, and printing that time twice would claim two clocks.
    reset:key==='fable'?'':formatResetRemaining(window?.resets_at,nowSeconds),
    qualifier:key==='session'?'/5h':key==='weekly'?'/7d':'fable',
  })
  const cells=[cell('session',quota?.session),cell('weekly',quota?.weekly)]
  if(fable)cells.push(cell('fable',quota?.fable))
  return cells
}

/** The auth states that mean a credential for this provider exists on the daemon host.
 *
 *  `unreadable` belongs here: a credential file that exists and cannot be parsed is a
 *  problem to report, not an absence to hide. `signed_out` is the only state that
 *  describes nothing being there. */
const PRESENT_AUTH_STATES=new Set(['saved','external','unreadable','reported'])

export type ProviderVisibilityStatus={
  providers?:readonly string[]
  /** Providers whose quota the daemon reads without managing their login (agy). */
  reported_providers?:readonly string[]
  accounts?:readonly {provider:string;inactive?:boolean|null}[]
  current?:Record<string,{state?:string}|null|undefined>
}

/** An account as the lists that fold inactive ones away read it.
 *
 *  `inactive` is the operator having set the account aside in Settings -> Accounts. It
 *  is not "not selected": a saved account that is not the live login is still polled,
 *  listed and offered. An inactive one keeps its login and all of its history and is
 *  drawn only inside a folded group until it is restored. The daemon never reports the
 *  live login as inactive. */
export type AccountActivityDisplay={id:string;inactive?:boolean|null}

/** The accounts a list draws front and centre. */
export const accountsInUse=<T extends AccountActivityDisplay>(accounts:readonly T[]):T[]=>
  accounts.filter(account=>!account.inactive)

/** The accounts a list folds away. */
export const inactiveAccounts=<T extends AccountActivityDisplay>(accounts:readonly T[]):T[]=>
  accounts.filter(account=>!!account.inactive)

/** The switcher's rows: every account in use, plus an inactive one that live sessions
 *  were spawned under.
 *
 *  The second half is the same promise the session count makes. A CLI that keeps the
 *  login it started with goes on spending an account after it is set aside, and a row
 *  that vanished would hide the only place that says so. It leaves the switcher when
 *  its last session ends. */
export const switcherAccounts=<T extends AccountActivityDisplay>(
  accounts:readonly T[],
  counts:SessionCountsDisplay|null|undefined,
):T[]=>accounts.filter(account=>!account.inactive||spawnedSessionCount(counts,account.id)>0)

/** "2 inactive accounts", the summary line of every folded group. */
export const inactiveCountLabel=(count:number):string=>
  t("providerAccountDisplay.inactiveCount", { count: count, one: (count===1) ? 'yes' : 'no' })

/** The providers the status block has something true to say about.
 *
 *  `providers` is the inventory of what mux *can* manage, and it is two entries on
 *  every install from the first launch - so a machine that has never signed in to
 *  either drew two rows reporting "signed out", plus two `—` chips on the rail and two
 *  more on the phone's toolbar, for a feature the user may never adopt. A provider
 *  earns its row once a credential for it exists on the daemon host: a saved slot, or
 *  a live login in the CLI's own auth file.
 *
 *  Deliberately derived rather than remembered. Nothing is stored, nothing has to be
 *  re-enabled, and signing in to one provider brings back that provider's row and not
 *  the other's. The full inventory stays in the payload, because Settings and the
 *  popover both have to offer a sign-in for a provider that has none.
 *
 *  An inactive saved slot does not count: it was set aside so that it stops being drawn,
 *  and a provider whose only accounts are inactive and which has no live login has
 *  nothing here to report. */
export function visibleProviders(status?:ProviderVisibilityStatus|null):string[]{
  const saved=new Set((status?.accounts||[]).filter(account=>!account.inactive).map(account=>account.provider))
  return allProviders(status).filter(provider=>
    saved.has(provider)||PRESENT_AUTH_STATES.has(String(status?.current?.[provider]?.state||'')))
}

/** Every provider a surface may draw: the managed ones, then the report-only ones.
 *
 *  Two lists on the payload because they are offered different things. `providers` is what
 *  mux can sign in to and switch between; `reported_providers` is what it only reads, and a
 *  surface that offered a sign-in or a switch for one of those would be offering a verb the
 *  daemon refuses. The sections that draw both read this; the verbs read `providers`. */
export function allProviders(status?:Pick<ProviderVisibilityStatus,'providers'|'reported_providers'>|null):string[]{
  return [...(status?.providers||[]),...(status?.reported_providers||[]).filter(provider=>!(status?.providers||[]).includes(provider))]
}

/** Whether `provider` is one the daemon reads and never manages. */
export const isReportOnly=(status:Pick<ProviderVisibilityStatus,'reported_providers'>|null|undefined,provider:string):boolean=>
  !!status?.reported_providers?.includes(provider)

export type ExtraWindowCell={key:string;percent:string;reset:string;qualifier:string;band:UsageBand}
export type ExtraWindowGroup={group:string;cells:ExtraWindowCell[]}

const extraQualifier=(window:QuotaExtraWindowDisplay)=>
  window.window==='5h'||window.window_minutes===300?'/5h':window.window==='weekly'||window.window_minutes===10080?'/7d':window.window?`/${window.window}`:''

/** A report-only account's extra windows, grouped by the models they cover.
 *
 *  Grouped in the order the provider listed its groups, each group's windows shortest
 *  first so they read in the order the main row does (`/5h` before `/7d`). An errored
 *  poll has no windows to show, by the same rule as `quotaRowCells`. */
export function extraWindowGroups(account:QuotaAccountDisplay|undefined,nowSeconds=serverNow()):ExtraWindowGroup[]{
  if(account?.quota?.status==='error')return []
  const groups:ExtraWindowGroup[]=[]
  const windows=[...(account?.quota?.extra_windows||[])].filter(window=>typeof window?.used_percent==='number')
  const order=new Map<string,number>()
  windows.forEach(window=>{if(!order.has(window.group))order.set(window.group,order.size)})
  windows.sort((left,right)=>(order.get(left.group)!-order.get(right.group)!)||((left.window_minutes??Infinity)-(right.window_minutes??Infinity)))
  for(const window of windows){
    let group=groups.find(item=>item.group===window.group)
    if(!group){group={group:window.group,cells:[]};groups.push(group)}
    group.cells.push({key:window.key,percent:percent(window),reset:formatResetRemaining(window.resets_at,nowSeconds),qualifier:extraQualifier(window),band:shownUsageBand(window.used_percent)})
  }
  return groups
}

/** The extra windows as one line per group, for a tooltip or an accessible name. */
export const extraWindowSummary=(account:QuotaAccountDisplay|undefined,nowSeconds=serverNow()):string=>
  extraWindowGroups(account,nowSeconds).map(group=>`${group.group} ${group.cells.map(cell=>`${cell.percent}${cell.qualifier}`).join(' ')}`).join(' · ')

/** Live sessions per account, as the daemon counts them (`session_counts`). */
export type SessionCountsDisplay={
  by_account?:Record<string,number>
  unsaved?:Record<string,number>
  unattributed?:Record<string,number>
}

export const spawnedSessionCount=(counts:SessionCountsDisplay|null|undefined,accountId:string):number=>
  counts?.by_account?.[accountId]||0

export type StrandedSessions={label:string;count:number}

/** Live sessions of a provider that were **not** started under the account selected
 *  right now.
 *
 *  What the number means depends on the provider's CLI, which is why `strandedSessionRows`
 *  takes that fact from the daemon rather than assuming it: one CLI re-reads its credential
 *  file and follows the switch on its next request, another keeps the login it read at
 *  startup and goes on spending the outgoing account until it is restarted. Only the second
 *  is worth a sentence. Named per account rather than totalled, because "3 elsewhere" does
 *  not say which login they started on.
 *
 *  Sessions started on a login mux had not saved are one unnamed row: there is no slot
 *  to name them by, and leaving them out would make the numbers not add up on exactly
 *  the install where this happens most. */
export function strandedSessions(
  status:{
    selected?:Record<string,string|null>
    accounts?:readonly {id:string;provider:string;label:string}[]
    sessions?:SessionCountsDisplay|null
  }|null|undefined,
  provider:string,
):StrandedSessions[]{
  const selected=status?.selected?.[provider]||null
  const rows=(status?.accounts||[])
    .filter(account=>account.provider===provider&&account.id!==selected)
    .map(account=>({label:account.label,count:spawnedSessionCount(status?.sessions,account.id)}))
    .filter(row=>row.count>0)
  const unsaved=status?.sessions?.unsaved?.[provider]||0
  if(unsaved)rows.push({get label() { return t("providerAccountDisplay.404e694b45") },count:unsaved})
  return rows
}

/** The sessions a switch actually left behind: only drawn for a provider whose CLI
 *  keeps the login it started with (`switch_reaches_live === false` on the accounts
 *  payload). Where the CLI follows the switch there is nothing to warn about, and a
 *  paragraph saying so under every count was noise the operator asked to have removed.
 *  A daemon predating the field is treated the same way: no claim is made. */
export const strandedSessionRows=(
  status:Parameters<typeof strandedSessions>[0]&{switch_reaches_live?:Record<string,boolean>}|null|undefined,
  provider:string,
):StrandedSessions[]=>status?.switch_reaches_live?.[provider]===false?strandedSessions(status,provider):[]

/** The whole explanation, drawn once the notice is expanded. */
export const strandedSessionNotice=(row:StrandedSessions,cli:string):string=>{
  const one=row.count===1
  return t("providerAccountDisplay.b0172ad65c", { value1: row.count, value2: (one) ? 'yes' : 'no', value3: row.label, value4: cli, value5: (one) ? 'yes' : 'no', value6: row.label })
}

/** The collapsed line: the count and the login, nothing about why. The explanation
 *  is the same sentence on every switch, and an operator who has read it once wants
 *  the number, so the line carries the part that changes and the expansion the part
 *  that does not. */
export const strandedSessionSummary=(row:StrandedSessions):string=>
  t("providerAccountDisplay.0631431934", { value1: row.count, value2: (row.count===1) ? 'yes' : 'no', value3: row.label })

/** What a dismissal names. The login rather than the count: a row whose count moved
 *  from 17 to 16 because one session was restarted is the notice the operator already
 *  read, not a new one. `\0` because a label may contain anything a provider puts in
 *  an email or an organisation name. */
export const strandedNoticeKey=(provider:string,row:StrandedSessions):string=>`${provider}\0${row.label}`

// A `chipUsageBand` once banded a chip by its *hottest* window so the border could escalate on
// a window the chip was not printing. It went out with the mobile toolbar's multi-window chip:
// every condensed indicator now draws exactly one number, and a border disagreeing with the
// digits beside it is the same contradiction `shownUsageBand` exists to prevent.

type PopoverRect={left:number;right:number;top:number;bottom:number}
export function anchoredPopoverStyle(rect:PopoverRect,compact:boolean,viewport:{width:number;height:number}):Record<string,string> {
  const width=Math.min(340,Math.max(240,viewport.width-16))
  const left=Math.max(8,Math.min(compact?rect.right-width:rect.left,viewport.width-width-8))
  if(compact)return {left:`${left}px`,top:`${Math.min(viewport.height-168,rect.bottom+4)}px`,width:`${width}px`,maxHeight:`${Math.max(160,viewport.height-rect.bottom-12)}px`}
  return {left:`${left}px`,bottom:`${Math.max(8,viewport.height-rect.top+4)}px`,width:`${width}px`,maxHeight:`${Math.max(160,rect.top-12)}px`}
}

export const accountPopoverStyle=anchoredPopoverStyle
