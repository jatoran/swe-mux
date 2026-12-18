import { isComposingKey } from './inputComposition.ts'
import { catalogRevision, rich, t, locale as uiLocale } from './localization/index.ts'
import { createPortal } from 'preact/compat'
import { useEffect, useMemo, useRef, useState } from 'preact/hooks'
import { api } from './api'
import { alertPreferences, setAlertPreferencesFor } from './alertPrefs'
import { currentProfile } from './deviceSettings'
import { setSoundPreferences, soundPreferences } from './sessionSounds'
import { setNoticeHidden, useNoticePreferences } from './noticePrefs'
import { accountAbbreviation, accountPopoverStyle, accountsInUse, allProviders, extraWindowGroups, extraWindowSummary, formatResetRemaining, hasFableWindow, isReportOnly, inactiveAccounts, inactiveCountLabel, loginOf, loginRunning, signInTitle, percent, providerQuotaWindows, quotaGridSegments, quotaRowCells, quotaSummary, quotaWindowSummary, shownUsageBand, spawnedSessionCount, strandedNoticeKey, strandedSessionNotice, strandedSessionRows, strandedSessionSummary, switcherAccounts, visibleProviders, type LoginDisplay, type QuotaExtraWindowDisplay, type QuotaWindowDisplay, type SessionCountsDisplay, type StrandedSessions } from './providerAccountDisplay'
import { serverNow } from './serverClock.ts'
import { emitTutorialAction } from './tutorial'
// Provider marks live in `harnessIcons.tsx`, which every surface naming a harness reads. This
// module used to own them, which is how the two harnesses that have provider accounts came to
// be the only two with a drawing at all.
import { harnessMark } from './harnessIcons'
import { Fragment } from 'preact'
import { harnessDisplayName } from './harnessRegistry'
import { RefreshIcon } from './railIcons'
import type { QuotaWindowSources } from './usageAnalytics'

export type ProviderName=string
type QuotaWindow={used_percent:number;window_minutes:number;resets_at?:number|null;sources?:QuotaWindowSources|null}
type AccountQuota={session?:QuotaWindow|null;weekly?:QuotaWindow|null;fable?:QuotaWindow|null;extra_windows?:QuotaExtraWindowDisplay[]|null;primary_group?:string|null;status:string;error?:string|null;refreshed_at?:number;attempted_at?:number;source?:string;plan?:string|null}
type IdentitySource='token'|'cli'|'file'
type AccountConflict={kind:'duplicate_account';provider_account_id:string;primary_id:string;is_primary:boolean;account_ids:string[]}
type MatchHint={account_id:string;label?:string|null;reason:string}
/** `label` is what every surface prints: the account's `alias` when one is set, else its
 *  email (or organization). The daemon derives it, so no client composes the fallback. */
export type ProviderAccount={id:string;provider:ProviderName;label:string;alias?:string|null;email?:string|null;organization?:string|null;provider_account_id?:string|null;identity_source?:IdentitySource|null;identity_verified_at?:number|null;created_at:number;updated_at:number;quota?:AccountQuota|null;conflict?:AccountConflict|null
  /** Set aside in Settings: kept whole, not polled, folded out of every list. Never the
   *  live login - the daemon restores an inactive account that becomes it. */
  inactive?:boolean;inactive_at?:number|null
  /** The live login of a provider mux reads and never manages (agy). It is listed so its
   *  quota is drawn where every other account's is, and offered none of the verbs. */
  report_only?:boolean;plan?:string|null}
/** An account that was removed while its quota history stayed on file: the name that
 *  history is shown under, and nothing a login could be rebuilt from. */
export type RemovedProviderAccount={id:string;provider:ProviderName;label?:string|null;email?:string|null;organization?:string|null;provider_account_id?:string|null;removed_at?:number|null}
type CurrentProviderAccount={state:'saved'|'external'|'signed_out'|'unreadable'|'reported';account_id:string|null;detail?:string|null;email?:string|null;organization?:string|null;provider_account_id?:string|null;identity_source?:IdentitySource|null;match_hint?:MatchHint|null}
type ResetEvidence={id:string;provider:ProviderName;account_id:string;window:string;before_value:number;after_value:number;confirmed_at?:number}
/** Every unreviewed confirmed reset, not just the newest: one provider rollover lands on
 *  every account of that provider, and triaging them one at a time was N alerts per fact. */
type ResetAlert={count:number;items:ResetEvidence[]}
type ResetResolution='seen'|'manual_usage'|'discarded'
type ResetReview={items:ResetEvidence[];reset_alert:ResetAlert}
/** A sign-in the daemon is running, or how the last one ended. It lives on the server
 *  because the thing it describes is a provider CLI the daemon owns for up to five
 *  minutes: the tab that started it may close, reload, or be a phone, and every other
 *  client should still see the same one. */
type LoginState=LoginDisplay
/** Live sessions grouped by the account they were **spawned under**, counted by the
 *  daemon. Not "sessions using this account": mux stamps what it had selected when the
 *  process started, and cannot see a `/login` typed inside a pane. */
type AccountSessionCounts=SessionCountsDisplay
export type ProviderAccountsStatus={providers:ProviderName[];reported_providers?:ProviderName[];selected:Record<ProviderName,string|null>;current:Record<ProviderName,CurrentProviderAccount>;accounts:ProviderAccount[];removed_accounts?:RemovedProviderAccount[];poll_minutes:number;stale_minutes:number;refreshing:boolean;reset_alert?:ResetAlert;login?:Record<ProviderName,LoginState|null>;login_commands?:Record<ProviderName,string>;switch_reaches_live?:Record<ProviderName,boolean>;sessions?:AccountSessionCounts}

const providerEvent='swe-mux:provider-accounts-changed'
const notifyChanged=()=>window.dispatchEvent(new Event(providerEvent))
// A running sign-in is the one thing here that resolves on human time rather than on
// the poll's, so it gets its own cadence instead of leaving the outcome up to a minute
// stale. It reverts the moment nothing is running.
const LOGIN_POLL_MS=3_000
// The cadence for an install with no provider configured, where the only thing
// that can change this payload is a login run somewhere else entirely.
const IDLE_POLL_MS=300_000
const quotaTitle=(account?:ProviderAccount)=>{
  if(account?.quota?.error)return account.quota.error
  const main=t("ProviderAccounts.24d1860ff0", { value1: quotaWindowSummary(account?.quota?.session), value2: quotaWindowSummary(account?.quota?.weekly), value3: account?.quota?.fable?t("ProviderAccounts.bf150c9cda", { value1: percent(account.quota.fable) }):'' })
  // The provider's own group names, as it sent them: the main pair is its first group.
  const extra=extraWindowSummary(account)
  const group=account?.quota?.primary_group
  return [group?`${group} ${main}`:main,extra].filter(Boolean).join(' · ')
}
// A report-only provider has no saved slots to explain, only whether its own CLI is signed in.
const reportedDescription=(current:CurrentProviderAccount|undefined,provider:ProviderName)=>current?.state==='unreadable'?`${t("ProviderAccounts.reportedUnreadable", { provider: harnessDisplayName(provider) })}${current.detail?` (${current.detail})`:''}`:t("ProviderAccounts.reportedSignedOut", { provider: harnessDisplayName(provider) })
// The windows beyond the main pair, one line per group of models, under the account's row.
function ExtraWindows({account}:{account:ProviderAccount}) {
  const groups=extraWindowGroups(account)
  if(!groups.length)return null
  return <span class="quota-extra-list">{groups.map(group=><span class="quota-extra" key={group.group}><i class="quota-extra-group" title={group.group}>{group.group}</i>{group.cells.map(cell=><span class={`quota-extra-cell usage-${cell.band}`} key={cell.key}><b>{cell.percent}</b>{cell.reset && <i class="quota-reset">{cell.reset}</i>}<i class="quota-window-label">{cell.qualifier}</i></span>)}</span>)}</span>
}
// A reset still waiting for review may belong to an account that has since been removed:
// removal keeps the readings, so it keeps the name they are shown under too.
const resetAccountLabel=(status:ProviderAccountsStatus|null,accountId:string)=>status?.accounts.find(account=>account.id===accountId)?.label||status?.removed_accounts?.find(account=>account.id===accountId)?.label||accountId
const identityLabel=(current?:CurrentProviderAccount)=>current?.email||current?.organization||current?.provider_account_id||t("ProviderAccounts.23bd79386a")
const currentLabel=(current?:CurrentProviderAccount,account?:ProviderAccount)=>account?.label||(current?.state==='external'?identityLabel(current):current?.state==='unreadable'?t("ProviderAccounts.2c09857a88"):t("ProviderAccounts.67e877ee28"))
const currentSummary=(current?:CurrentProviderAccount,account?:ProviderAccount)=>account?quotaSummary(account):current?.state==='external'?t("ProviderAccounts.9c35a2d6ef"):current?.state==='unreadable'?t("ProviderAccounts.006b426548"):t("ProviderAccounts.a4cd589b30")
const currentDescription=(current?:CurrentProviderAccount,account?:ProviderAccount)=>account?t("ProviderAccounts.93f6448c76", { value1: account.label }):current?.state==='external'?t("ProviderAccounts.74a7503319", { value1: identityLabel(current) }):current?.state==='unreadable'?t("ProviderAccounts.3a1a72e09f"):t("ProviderAccounts.d0440fbec6")
// A name read from the provider CLI's cached profile is not proof of who the
// token belongs to, so an unverified match is offered as a relink, never applied.
const hintDescription=(current?:CurrentProviderAccount)=>current?.match_hint?t("ProviderAccounts.66909d0a14", { value1: current.match_hint.label, value2: current.match_hint.reason }):''
const conflictDescription=(account:ProviderAccount)=>account.conflict?account.conflict.is_primary?t("ProviderAccounts.23eb06cfef"):t("ProviderAccounts.a9ded39c99"):''
// Two states, so two words. This used to return three different strings for those two
// states, which read as three distinct conditions on a row that already carries a
// label, an identity and three quota figures. The sentence moved into the tooltip.
const identityNote=(account:ProviderAccount)=>account.identity_source==='token'?'verified':'unverified'
const identityTitle=(account:ProviderAccount)=>account.identity_source==='token'?t("ProviderAccounts.146dbd0b5d"):t("ProviderAccounts.0c9d48752d")
// Daemon clock: the refresh was stamped there, so ageing it locally would report
// a just-polled account as minutes stale on a client whose clock is behind.
const formatRefreshAge=(seconds?:number,nowSeconds=serverNow())=>{
  if(!seconds)return ''
  const delta=Math.max(0,Math.floor(nowSeconds-seconds))
  if(delta<60)return t("ProviderAccounts.ed5eb9a37e")
  const minutes=Math.floor(delta/60)
  if(minutes<60)return t("ProviderAccounts.10767db0b0", { value1: minutes })
  const hours=Math.floor(minutes/60)
  if(hours<24)return t("ProviderAccounts.9f42db020f", { value1: hours })
  return t("ProviderAccounts.eb20d8f12a", { value1: Math.floor(hours/24) })
}

// Every saved account's display name, by id, for surfaces that name an account without
// owning an accounts poll - the session rows, which say which account each session was
// spawned under. Published by whichever accounts surface loaded last, so a rename reaches
// the rows on the same response that confirmed it.
let accountLabelsValue:Record<string,string>={}
let accountLabelsKey=''
let accountLabelsLoaded=false
const accountLabelListeners=new Set<(labels:Record<string,string>)=>void>()
function publishAccountLabels(status:ProviderAccountsStatus|null){
  if(!status)return
  accountLabelsLoaded=true
  const next=Object.fromEntries(status.accounts.map(account=>[account.id,account.label]))
  const key=JSON.stringify(next)
  // Only a real change notifies: the poll returns an equal payload every minute, and the
  // rows memoise their tokens on this object's identity.
  if(key===accountLabelsKey)return
  accountLabelsKey=key
  accountLabelsValue=next
  for(const listener of accountLabelListeners)listener(next)
}

/** Saved account display names by id, kept current by the accounts surfaces. Fetches
 *  once itself if none of them has loaded yet, so a layout without an account switcher
 *  still names its rows. */
export function useAccountLabels():Record<string,string>{
  const [labels,setLabels]=useState(accountLabelsValue)
  useEffect(()=>{
    accountLabelListeners.add(setLabels)
    setLabels(accountLabelsValue)
    if(!accountLabelsLoaded)void api<ProviderAccountsStatus>('GET','/api/provider-accounts').then(publishAccountLabels).catch(()=>{})
    return()=>{accountLabelListeners.delete(setLabels)}
  },[])
  return labels
}

function useProviderAccounts(intervalMs=60_000,idleMs=intervalMs) {
  const [status,setStatus]=useState<ProviderAccountsStatus|null>(null)
  useEffect(()=>publishAccountLabels(status),[status])
  const [error,setError]=useState('')
  const load=()=>api<ProviderAccountsStatus>('GET','/api/provider-accounts').then(value=>{setStatus(value);setError('')}).catch(cause=>setError(cause instanceof Error?cause.message:String(cause)))
  // A sign-in running on the daemon is the only state here that a human is
  // actively waiting on, so it tightens the poll for as long as it lasts.
  const awaitingLogin=loginRunning(status?.login)
  // With no provider configured there is nothing on this payload that changes
  // except by an act somewhere else - a `claude login` in an outside terminal -
  // so the switcher slows down rather than stopping. Stopping would mean such a
  // login never appeared at all; a minute of extra latency on a surface that is
  // currently one dismissable invitation costs nothing. Opt-in, because Settings
  // → Accounts is where a login *is* being waited for.
  const idle=!!status&&!visibleProviders(status).length
  const period=awaitingLogin?LOGIN_POLL_MS:idle?idleMs:intervalMs
  useEffect(()=>{
    void load()
    // Skip while hidden and catch up on return, matching every other poll in the
    // app. Two or three of these mount at once (sidebar plus collapsed rail), so
    // a backgrounded tab was making several provider round-trips a minute for a
    // view nobody could see.
    const timer=window.setInterval(()=>{if(!document.hidden)void load()},period)
    const changed=()=>void load()
    const onVisible=()=>{if(!document.hidden)void load()}
    window.addEventListener(providerEvent,changed)
    document.addEventListener('visibilitychange',onVisible)
    return()=>{
      window.clearInterval(timer)
      window.removeEventListener(providerEvent,changed)
      document.removeEventListener('visibilitychange',onVisible)
    }
  },[period])
  return {status,setStatus,error,setError,load}
}

/** Start a sign-in, or end one. Shared because both surfaces own the same two verbs:
 *  the popover so a first account can be added without finding Settings at all, and
 *  Settings for the re-authenticate path. Neither waits for the provider CLI - the
 *  request returns as soon as the daemon has the run, and progress arrives through the
 *  ordinary accounts poll. */
function useProviderLogin(
  setStatus:(value:ProviderAccountsStatus)=>void,
  setError:(value:string)=>void,
) {
  const [busy,setBusy]=useState('')
  const call=async(key:string,path:string,body?:unknown)=>{
    setBusy(key);setError('')
    try{setStatus(await api<ProviderAccountsStatus>('POST',path,body||{}));notifyChanged()}
    catch(cause){setError(cause instanceof Error?cause.message:String(cause))}
    finally{setBusy('')}
  }
  return {
    busy,
    startLogin:(provider:ProviderName,replaceId?:string)=>void call(`login-${provider}`,`/api/provider-accounts/${provider}/login`,replaceId?{replace_id:replaceId}:{}),
    dismissLogin:(provider:ProviderName)=>void call(`login-dismiss-${provider}`,`/api/provider-accounts/${provider}/login/dismiss`),
  }
}

/** The whole of a sign-in's visible life: running, succeeded, or failed with the reason.
 *  A failure has no other home - the request that started it returned long ago - so it
 *  stays until somebody dismisses it. */
function LoginProgress({login,busy,onDismiss}:{login:LoginState|null;busy:boolean;onDismiss:()=>void}) {
  if(!login)return null
  const running=login.state==='running'
  // A `div`, not a `p`: the popover styles every direct `p` child of a section as muted
  // 8px marginalia, which is the opposite of what the one thing you are waiting on wants.
  return <div class={`account-login ${login.state}`} role={login.state==='failed'?'alert':'status'}>
    <strong>{running ? t("ProviderAccounts.c21e4b6981", { provider: login.provider }) : login.state==='succeeded' ? t("ProviderAccounts.1dd1b033cc", { value1: login.label?` as ${login.label}`:'' }) : t("ProviderAccounts.4763ed8d0a", { provider: login.provider })}</strong>
    <small>{running ? t("ProviderAccounts.9b5c580009") : login.state==='failed' ? login.error || t("ProviderAccounts.7cb13fcefb") : t("ProviderAccounts.f76ebd19ef")}</small>
    <button disabled={busy} onClick={onDismiss}>{running ? t("ProviderAccounts.2374d91794") : t("ProviderAccounts.5880072b27")}</button>
  </div>
}

/** The stranded-session notices dismissed for now, by `strandedNoticeKey`. Module-level
 *  rather than component state because the page can hold more than one switcher (the
 *  sidebar's and the phone toolbar's draw the same rows), and a notice dismissed in one
 *  must not still be waiting in the other. It lasts until the page reloads or the login
 *  stops being stranded, whichever is first: `AccountSwitcher` prunes a key whose row
 *  has gone, so sessions stranded on the same login *again* are a new notice. "Never
 *  show this again" is the persistent one, and lives in `noticePrefs`. */
const dismissedStranded=new Set<string>()

/** One alert: a single collapsed line naming the count and the login, and the whole
 *  explanation behind a chevron. The sentence is the same on every switch and an
 *  operator who has read it once wants the number, so the line carries what changes
 *  and the expansion what does not. The checkbox arms the dismissal rather than acting
 *  on its own, so ticking it never makes the thing you are reading vanish under you. */
function StrandedNotice({row,cli,onDismiss}:{row:StrandedSessions;cli:string;onDismiss:(neverAgain:boolean)=>void}) {
  const [expanded,setExpanded]=useState(false)
  const [neverAgain,setNeverAgain]=useState(false)
  return <div class="account-session-notice">
    <button type="button" class="account-session-notice-summary" aria-expanded={expanded} onClick={()=>setExpanded(value=>!value)}><i class="account-session-notice-chevron" aria-hidden="true">{expanded ? '▾' : '▸'}</i><span>{strandedSessionSummary(row)}</span></button>
    {expanded && <div class="account-session-notice-body">
      <p>{strandedSessionNotice(row,cli)}</p>
      <div class="account-session-notice-actions">
        <label>{rich("ProviderAccounts.fa25202774", { value1: <input type="checkbox" checked={neverAgain} onChange={event=>setNeverAgain(event.currentTarget.checked)}/> })}</label>
        <button type="button" onClick={()=>onDismiss(neverAgain)}>{t("ProviderAccounts.5880072b27")}</button>
      </div>
    </div>}
  </div>
}

export function AccountSwitcher({variant='full',placement,onManage,onViewUsage,promptDismissed,promptSuppressed,onDismissPrompt}:{
  // `variant` picks the trigger; `placement` is independent because the collapsed
  // desktop rail wants a condensed trigger with an upward-opening popover.
  variant?:'full'|'compact'|'rail';placement?:'up'|'down';onManage:()=>void
  // The footer's middle destination. Quota percentages answer "how much is left"; the
  // agents segment of Usage answers "where did it go", which is the question this popover
  // reliably provokes and had no way to follow.
  onViewUsage:()=>void
  // The empty-state invitation, which belongs to the expanded sidebar alone and
  // is therefore the host's to persist: it is machine config, not this
  // component's state. `promptSuppressed` is the first-run surfaces asking for
  // the floor - a tour whose account step is already on screen does not want a
  // second invitation competing with it.
  promptDismissed?:boolean;promptSuppressed?:boolean;onDismissPrompt?:()=>void
}) {
  const compact=variant!=='full'
  const {status,setStatus,error,setError}=useProviderAccounts(60_000,IDLE_POLL_MS)
  const {busy:loginBusy,startLogin,dismissLogin}=useProviderLogin(setStatus,setError)
  const [open,setOpen]=useState(false)
  const [ownBusy,setOwnBusy]=useState('')
  const busy=ownBusy||loginBusy
  const setBusy=setOwnBusy
  const [resetSound,setResetSound]=useState(()=>alertPreferences().enabled&&soundPreferences().enabled&&soundPreferences().events.reset)
  const root=useRef<HTMLDivElement>(null)
  const popover=useRef<HTMLDivElement>(null)
  const [popoverStyle,setPopoverStyle]=useState<Record<string,string>>({})
  // Two lists on purpose. `providers` is everything mux can manage and is what the
  // popover offers a sign-in for; `visible` is the subset a credential exists for,
  // and is what the status block, the rail and the phone's toolbar draw.
  const providers=status?.providers||[]
  const visible=useMemo(()=>visibleProviders(status), [status, uiLocale.value, catalogRevision.value])
  const selected=(provider:ProviderName)=>status?.accounts.find(account=>account.id===status.selected[provider])
  // Unread is now purely the server's unreviewed set. It used to be a localStorage
  // marker, which is why dismissing at the desk left the same alert waiting on the phone.
  const resetItems=status?.reset_alert?.items||[]
  const resetProviders=useMemo(()=>[...new Set(resetItems.map(item=>item.provider))], [resetItems, uiLocale.value, catalogRevision.value])
  const resetUnread=resetItems.length>0
  // Which stranded-session notices to draw: not the ones hidden for good (server-side,
  // every device), and not the ones dismissed for now (this page, every switcher on it).
  const strandedHidden=useNoticePreferences().hidden.includes('stranded-sessions')
  const [,noticesChanged]=useState(0)
  const strandedNotices=(provider:ProviderName)=>strandedHidden?[]:strandedSessionRows(status,provider).filter(row=>!dismissedStranded.has(strandedNoticeKey(provider,row)))
  const dismissStranded=(provider:ProviderName,row:StrandedSessions,neverAgain:boolean)=>{
    dismissedStranded.add(strandedNoticeKey(provider,row))
    if(neverAgain)void setNoticeHidden('stranded-sessions',true)
    noticesChanged(value=>value+1)
  }
  // A dismissal names a login, and it ends when that login stops being stranded: the
  // next time a switch leaves sessions on it there is a new fact to read. Pruned
  // against the payload rather than kept forever, and only once one has arrived.
  useEffect(()=>{
    if(!status)return
    const live=new Set(providers.flatMap(provider=>strandedSessionRows(status,provider).map(row=>strandedNoticeKey(provider,row))))
    for(const key of dismissedStranded)if(!live.has(key))dismissedStranded.delete(key)
  },[status])
  const toggleResetSound=()=>setResetSound(value=>{const next=!value,prefs=soundPreferences();if(next){const alerts=alertPreferences();setAlertPreferencesFor(currentProfile(),{...alerts,enabled:true})}setSoundPreferences({...prefs,enabled:next||prefs.enabled,events:{...prefs.events,reset:next}});return next})
  // One click resolves a provider's whole group: three accounts observing one rollover is
  // one judgement, not three. Two providers are two, because a person resets one at a time
  // and the other may be a detection error.
  const reviewResets=async(provider:ProviderName,resolution:ResetResolution)=>{
    const ids=resetItems.filter(item=>item.provider===provider).map(item=>item.id)
    if(!ids.length)return
    setBusy(`reset-${provider}-${resolution}`);setError('')
    try{
      const result=await api<ResetReview>('POST','/api/telemetry/quota-resets/review',{ids,resolution})
      setStatus(current=>current?{...current,reset_alert:result.reset_alert}:current)
      notifyChanged()
    }catch(cause){setError(cause instanceof Error?cause.message:String(cause))}
    finally{setBusy('')}
  }
  // Switching is never gated on live sessions: they re-read the shared
  // credential file and follow the switch, and the daemon defends it against a
  // straggling rotation from the outgoing login.
  const choose=async(account:ProviderAccount)=>{
    setBusy(account.id);setError('')
    try{const next=await api<ProviderAccountsStatus>('POST',`/api/provider-accounts/${account.provider}/${account.id}/select`,{});setStatus(next);notifyChanged()}
    catch(cause){setError(cause instanceof Error?cause.message:String(cause))}
    finally{setBusy('')}
  }
  const refresh=async()=>{
    setBusy('refresh');setError('')
    try{const next=await api<ProviderAccountsStatus>('POST','/api/provider-accounts/refresh',{});setStatus(next);notifyChanged()}
    catch(cause){setError(cause instanceof Error?cause.message:String(cause))}
    finally{setBusy('')}
  }
  const opensDown=placement?placement==='down':compact
  const position=()=>{const rect=root.current?.getBoundingClientRect();if(rect)setPopoverStyle(accountPopoverStyle(rect,opensDown,{width:window.innerWidth,height:window.innerHeight}))}
  const toggle=()=>{if(!open)position();setOpen(value=>!value)}
  const show=()=>{position();setOpen(true)}
  useEffect(()=>{
    if(!open)return
    position()
    const reposition=()=>position()
    // A click outside closes it, but not while a request this popover started is
    // still out: a switch or a dismissal that lands on an unmounted popover takes
    // its error with it, and the click that closed it is usually the impatient
    // second one.
    const dismiss=(event:PointerEvent)=>{const target=event.target as Node;if(busy)return;if(!root.current?.contains(target)&&!popover.current?.contains(target))setOpen(false)}
    const key=(event:KeyboardEvent)=>{
      if (isComposingKey(event)) return
if(event.key==='Escape'&&!busy)setOpen(false)}
    window.addEventListener('resize',reposition);window.addEventListener('scroll',reposition,true);window.addEventListener('pointerdown',dismiss);window.addEventListener('keydown',key)
    return()=>{window.removeEventListener('resize',reposition);window.removeEventListener('scroll',reposition,true);window.removeEventListener('pointerdown',dismiss);window.removeEventListener('keydown',key)}
  },[open,opensDown,busy])
  // Whether any section draws a Fable column. Decided for the whole popover, not per section,
  // because it picks the column tier every row is laid out in - and a tier chosen per section
  // would put Codex's 5h and weekly columns at different offsets from Claude's. An attribute
  // rather than a class, so the root's `class` stays the literal the UI-scale contract reads.
  // Only the rows the popover draws decide it: an inactive account folded out of the list
  // must not reserve a column no visible row fills.
  const popoverFable=hasFableWindow(switcherAccounts(status?.accounts||[],status?.sessions))
  const popup=open&&<div ref={popover} class="account-popover ui-portal" data-fable={popoverFable?'':undefined} style={popoverStyle} role="dialog" aria-label={t("ProviderAccounts.db7c1980b7")}>
      <header><div><strong>{t("ProviderAccounts.6816496965")}</strong><span>{t("ProviderAccounts.8ba9e3a952")}</span></div><button aria-label={t("ProviderAccounts.8028d6b795")} onClick={()=>setOpen(false)}>×</button></header>
      {allProviders(status).map(provider=>{const current=status?.current[provider];const active=selected(provider);const login=loginOf(status?.login,provider);const owned=status?.accounts.filter(account=>account.provider===provider)||[];const reportOnly=isReportOnly(status,provider);
        // Inactive accounts are folded out of the switcher, which is a list of what can
        // be chosen right now; Settings holds them. One that still has live sessions
        // spawned under it stays, because its count is the only place that says so.
        const saved=switcherAccounts(owned,status?.sessions);const setAside=owned.length-saved.length
        // Decided once per provider, then handed to every row, so the columns are the
        // section's rather than each account's. See `hasFableWindow`.
        const sectionFable=hasFableWindow(saved)
        return <section>
        {/* Sign-in lives here, not only in Settings. With nothing saved this popover
            used to print "No saved accounts" and offer a `manage…` button, which is
            the one screen a new install always lands on and the one with no way
            forward on it. */}
        {/* A report-only provider signs in through its own CLI, so its heading carries
            what it is rather than a sign-in the daemon would refuse. */}
        <div class="account-section-head"><h4>{provider}</h4>{reportOnly ? <span class="account-report-only" title={t("ProviderAccounts.reportOnlyTitle", { provider: harnessDisplayName(provider) })}>{t("ProviderAccounts.reportOnly")}</span> : <button class="account-signin" disabled={!!busy||login?.state==='running'} title={signInTitle(status?.login_commands,provider)} onClick={()=>startLogin(provider)}>{t("ProviderAccounts.78e84a7b05")}</button>}</div>
        {reportOnly ? current?.state!=='reported' && <p class={`account-current-notice ${current?.state||'signed_out'}`}>{reportedDescription(current,provider)}</p> : current?.state!=='saved' && <p class={`account-current-notice ${current?.state||'signed_out'}`}>{currentDescription(current,active)}{current?.match_hint ? t("ProviderAccounts.50843318c9", { value1: hintDescription(current) }) : ''}</p>}
        <LoginProgress login={login} busy={!!busy} onDismiss={()=>dismissLogin(provider)}/>
        {saved.map(account=>{
          // Sessions this account was selected for when they started. Deliberately not
          // "sessions using it": mux cannot see a `/login` typed inside a pane, and a
          // CLI already running holds the credential it read at startup. It joins the
          // accessible name because `aria-label` replaces the row's content outright,
          // so a badge left out of it is a badge no screen reader can reach.
          // The badge sits on the name line, just left of the refresh age: both are facts
          // about the account rather than about one quota window, and the quota line
          // below needs the row's whole width for its columns.
          // `data-provider-account` carries the account's id. The only other handle on
          // one row is the `active` class, which is exactly what choosing it changes - so
          // anything selecting on that (the site demo's walkthrough switches accounts and
          // switches back) would be naming a moving target.
          const spawned=spawnedSessionCount(status?.sessions,account.id)
          const spawnedTitle=t("ProviderAccounts.db17cf0732", { value1: spawned, value2: (spawned===1) ? 'yes' : 'no' })
          const state=account.conflict&&!account.conflict.is_primary?t("ProviderAccounts.0d2d061b91"):quotaTitle(account)
          const content=<><span>{status?.selected[provider]===account.id ? '◆' : '◇'}</span><strong>{account.label}</strong>{spawned>0 && <i class="account-session-count" aria-hidden="true" title={spawnedTitle}>{spawned}×</i>}{account.quota?.refreshed_at ? <i class="account-refresh-age" title={t("ProviderAccounts.989e9f6579", { value1: new Date(account.quota.refreshed_at*1000).toLocaleString(uiLocale.value) })}>{formatRefreshAge(account.quota.refreshed_at)}</i> : null}<small>{account.conflict&&!account.conflict.is_primary ? t("ProviderAccounts.522c07870a") : <span class={`quota-row${sectionFable?' has-fable':''}`}>
          {account.quota?.status==='error' ? <em class="quota-row-note">{t("ProviderAccounts.ba691ba042")}</em> : quotaRowCells(account,sectionFable).map((cell,index)=><span class={`quota-cell quota-cell-${cell.key}`} key={cell.key}>{index>0 && <i class="quota-separator" aria-hidden="true"></i>}<b>{cell.percent}</b>{' '}{cell.reset && <i class="quota-reset">{cell.reset}</i>}<i class="quota-window-label">{cell.qualifier}</i></span>)}
        </span>}<ExtraWindows account={account}/></small></>
          // The live login of a provider mux only reads: the same row, with nothing to
          // press, because choosing it is the switch the daemon refuses.
          if(account.report_only)return <div class="account-row active report-only" role="group" data-provider-account={account.id} aria-label={t("ProviderAccounts.74a206b8c2", { label: account.plan?`${account.label} (${account.plan})`:account.label, state: state, value3: '' })} title={account.plan?`${account.plan} · ${quotaTitle(account)}`:quotaTitle(account)}>{content}</div>
          return <button class={`${status?.selected[provider]===account.id?'active':''} ${account.conflict&&!account.conflict.is_primary?'conflicted':''}`} disabled={!!busy} data-provider-account={account.id} onClick={()=>void choose(account)} aria-label={t("ProviderAccounts.74a206b8c2", { label: account.label, state: state, value3: spawned?`; ${spawnedTitle}`:'' })} title={account.conflict ? conflictDescription(account) : quotaTitle(account)}>{content}</button>
        })}
        {!owned.length&&!login&&!reportOnly && <button class="account-empty-cta" disabled={!!busy} onClick={()=>startLogin(provider)}>{rich("ProviderAccounts.ee7d58b623", { value1: <strong>{rich("ProviderAccounts.d0673dd167", { provider: provider })}</strong> })}</button>}
        {/* Folded away is not gone, so the popover says how many and where they are.
            The empty-state invitation above is for a provider with nothing saved at
            all; accounts that exist and are set aside are not that. */}
        {setAside>0 && <p class="account-inactive-note">{t("ProviderAccounts.inactiveHidden", { count: setAside, one: (setAside===1) ? 'yes' : 'no' })}</p>}
        {/* The point of the counts. A switch reaches the next process, not the ones
            already running, so this names the logins still being spent. One collapsed
            line each, expanding to the whole sentence on a click rather than in a
            tooltip: this popover is the phone's account surface too, and a phone cannot
            hover. Keyed by login and position, because two accounts may carry the same
            label. */}
        {/* Only for a provider whose CLI keeps the login it started with (the daemon
            says which: `switch_reaches_live`). Where the CLI follows the switch nothing
            is drawn - the count on the row is the whole story there. */}
        {strandedNotices(provider).map((row,index)=><StrandedNotice key={`${strandedNoticeKey(provider,row)}-${index}`} row={row} cli={harnessDisplayName(provider)} onDismiss={neverAgain=>dismissStranded(provider,row,neverAgain)}/>)}
      </section>})}
      {error && <p class="account-error" role="alert">{error}</p>}
      {resetUnread && <section class="account-reset-alert">
        <h4 data-heading-message="ProviderAccounts.102b4f57eb">{t("ProviderAccounts.102b4f57eb")}</h4>
        {resetProviders.map(provider=>{
          const items=resetItems.filter(item=>item.provider===provider),many=items.length>1
          // The alert carries at most a hundred rows, so only a lone provider's count can be
          // larger than the rows sent.
          const count=resetProviders.length===1?status?.reset_alert?.count??items.length:items.length
          return <Fragment key={provider}>
            <p>{count===1 ? t("ProviderAccounts.2b1924c73c") : t("ProviderAccounts.c969fe0eec", { value1: count })}</p>
            <ul>{items.map(item=><li key={item.id}><strong>{harnessDisplayName(item.provider)} {item.window}</strong> · {resetAccountLabel(status,item.account_id)} · {item.before_value}% → {item.after_value}%</li>)}</ul>
            <div>
              <button disabled={!!busy} onClick={()=>void reviewResets(provider,'manual_usage')}>{busy===`reset-${provider}-manual_usage` ? t("ProviderAccounts.3511b39559") : many ? t("ProviderAccounts.resetsManual") : t("ProviderAccounts.resetManual")}</button>
              <button class="danger" disabled={!!busy} onClick={()=>void reviewResets(provider,'discarded')}>{busy===`reset-${provider}-discarded` ? t("ProviderAccounts.0cd6a8d83d") : many ? t("ProviderAccounts.3a2f44c210") : t("ProviderAccounts.fe89a74ade")}</button>
              <button disabled={!!busy} onClick={()=>void reviewResets(provider,'seen')}>{busy===`reset-${provider}-seen` ? t("ProviderAccounts.3511b39559") : t("ProviderAccounts.ef09cf5e20")}</button>
            </div>
          </Fragment>
        })}
        <div><button disabled={!!busy} onClick={toggleResetSound}>{resetSound ? t("ProviderAccounts.f16bbe2061") : t("ProviderAccounts.fc5a690e4e")}</button></div>
      </section>}
      {/* Refresh is an icon because it is the only footer control that acts on this popover
          rather than leaving it, and the two that leave read better as words. Its label is on
          `aria-label`/`title`, so the spinning state stays a state rather than a relabelling. */}
      <footer><button class={`account-refresh${busy==='refresh'?' spinning':''}`} disabled={!!busy} aria-busy={busy==='refresh'?'true':undefined} aria-label={t("ProviderAccounts.e58a0c28fd")} title={busy==='refresh' ? t("ProviderAccounts.4c0fd75c4b") : t("ProviderAccounts.902bfeca5c")} onClick={()=>void refresh()}><RefreshIcon/></button><button onClick={()=>{setOpen(false);onViewUsage()}}>{t("ProviderAccounts.2b82a05c64")}</button><button onClick={()=>{setOpen(false);onManage()}}>{t("ProviderAccounts.6e1eade910")}</button></footer>
    </div>
  const quotas=providerQuotaWindows(status?.accounts||[],status?.selected||{})
  const weeklyTitle=(provider:ProviderName)=>{
    const window=quotas[provider]?.weekly
    if(!window)return t("ProviderAccounts.648d5f10be", { provider: provider })
    const remaining=formatResetRemaining(window.resets_at)
    return t("ProviderAccounts.9126c76bbf", { provider: provider, value2: Math.round(window.used_percent), value3: remaining?t("ProviderAccounts.a5da22527d", { value1: remaining }):'' })
  }
  // The tooltip is also the chip's accessible name, so it expands the compact visual grid
  // into named windows and reset relationships for screen readers.
  const toolbarTitle=(provider:ProviderName)=>{
    const windows=quotas[provider]
    if(!windows)return t("ProviderAccounts.7181d835f0", { provider: provider })
    const part=(label:string,window:QuotaWindowDisplay|null)=>{
      if(!window)return t("ProviderAccounts.a29ee3edad", { value1: label })
      const remaining=formatResetRemaining(window.resets_at)
      return `${label} ${Math.round(window.used_percent)}% used${remaining?t("ProviderAccounts.9208262a7e", { value1: remaining }):''}`
    }
    const parts=[part('5h',windows.session),part('weekly',windows.weekly)]
    if(windows.fable)parts.push(part('fable',windows.fable))
    return t("ProviderAccounts.8748aef225", { provider: provider, value2: parts.join(' · ') })
  }
  const quotaGrid=(provider:ProviderName)=>{
    const account=selected(provider)
    const current=status?.current[provider]
    const segments=quotaGridSegments(quotas[provider])
    return <span class={`quota-grid quota-grid-${segments.length}`}>
      <span class="quota-grid-column quota-grid-identity">
        <i class={`provider-glyph ${provider}`} aria-hidden="true">{harnessMark(provider)}</i>
        <strong class="quota-account" title={currentLabel(current,account)}>{accountAbbreviation(currentLabel(current,account))}</strong>
      </span>
      {segments.map(segment=><span class="quota-grid-column quota-grid-metric" key={segment.key}>
        <small>{segment.heading}</small>
        <i class={`quota-window usage-${segment.band}`}>{segment.text}</i>
      </span>)}
    </span>
  }
  // One square per provider: the glyph above a single weekly percentage. Both condensed
  // surfaces — the collapsed sidebar rail and the mobile toolbar — wear it, and it is banded by
  // the number it prints rather than by its hottest window, or the digits would recolour to
  // contradict themselves. The caller supplies the tooltip because it is also the accessible
  // name, and the toolbar names every window there even though it draws only one.
  const quotaChip=(provider:ProviderName,title:string)=>{
    const weekly=quotas[provider]?.weekly||null
    return <button key={provider} class={`rail-quota usage-${shownUsageBand(weekly?.used_percent)} ${resetProviders.includes(provider)?'quota-reset-unread':''}`} aria-label={title} aria-expanded={open} title={title} onClick={toggle}>
      <span class={`provider-glyph ${provider}`} aria-hidden="true">{harnessMark(provider)}</span><strong>{weekly ? t("ProviderAccounts.6a53a571fa", { value1: Math.round(weekly.used_percent) }) : '—'}</strong>
    </button>
  }
  // The expanded sidebar carries the invitation for all three surfaces: the 40px rail
  // and the phone's 44px toolbar have no room for a call to action, and a chip reading
  // `—` for a provider this machine has never signed in to is the thing being removed.
  // Held until the first payload lands, too, or a fresh load flashes the invitation at
  // an install that has two accounts.
  const invite=!compact&&!!status&&!visible.length&&!promptDismissed&&!promptSuppressed
  // Nothing to draw and nothing to invite with. `open` keeps the root mounted while
  // the popover is up, so nothing can yank its anchor away mid-request - including
  // the switch that removes the last saved account.
  if(!visible.length&&!invite&&!open)return null
  return <div ref={root} class={`account-switcher ${compact?'compact':''} ${variant==='rail'?'rail':''}`}>
    {variant==='rail' ? visible.map(provider=>quotaChip(provider,weeklyTitle(provider))) : variant==='compact' ? visible.map(provider=>quotaChip(provider,toolbarTitle(provider))) : invite ? <div class="account-prompt">
      <div><strong>{t("ProviderAccounts.a701acdcc0")}</strong><small>{t("ProviderAccounts.b0450ee867")}</small></div>
      <div class="account-prompt-actions">
        <button type="button" class="primary" aria-expanded={open} onClick={show}>{t("ProviderAccounts.4b097a1bb0")}</button>
        <button type="button" title={t("ProviderAccounts.f3edcda12b")} onClick={()=>onDismissPrompt?.()}>{t("ProviderAccounts.1f5bb9791a")}</button>
      </div>
    </div> : <div class="account-summary">
      {visible.map(provider=>{const account=selected(provider);const current=status?.current[provider];const state=account?account.quota?.status||'pending':current?.state||'loading';return <button class={account?'tracked':current?.state==='external'?'external':'untracked'} aria-label={t("ProviderAccounts.d021094ae4", { provider: provider, value2: currentLabel(current,account), value3: currentSummary(current,account), state: state })} aria-expanded={open} onClick={toggle} title={t("ProviderAccounts.f107670b0c", { provider: provider, value2: account?quotaTitle(account):currentDescription(current,account) })}>{quotaGrid(provider)}{state!=='ready' && <em>{state}</em>}</button>})}
      {resetUnread && <button class="quota-reset-indicator" title={t("ProviderAccounts.a43831952e")} onClick={show}><span>{t("ProviderAccounts.7ef2fad58d")}</span><strong>{resetItems.length>1 ? t("ProviderAccounts.611017bdbe", { length: resetItems.length }) : t("ProviderAccounts.ca5b19ebc6")}</strong><small>{resetProviders.join(' · ')}</small></button>}
    </div>}
    {popup && createPortal(popup,document.body)}
  </div>
}

/**
 * The name an account goes by everywhere in the app. Empty means "use the email", which
 * is why the email is the placeholder rather than the value: a field pre-filled with the
 * address reads as a record of it, not as a name you are invited to change, and clearing
 * it has to be how the default comes back.
 *
 * Commits on Enter or on leaving the field. While an edit is unsaved, Escape puts back
 * what was saved instead of closing the panel - closing it with a half-typed name would
 * commit that name on the way out. `data-owns-escape` is how it claims the key: Settings
 * handles Escape in the capture phase, before the field could see it, and yields to a
 * target carrying the mark; the field then stops propagation so the app's bubble-phase
 * handler does not pop a level either. The mark is on only while there is something to
 * revert, so a second Escape closes the panel as usual. Keyed on the saved alias, so a
 * response that changed it resets the draft.
 */
function AccountAliasField({account,disabled,onCommit}:{account:ProviderAccount;disabled:boolean;onCommit:(alias:string)=>void}){
  const saved=account.alias||''
  const [draft,setDraft]=useState(saved)
  useEffect(()=>setDraft(saved),[saved])
  const dirty=draft!==saved
  const identity=account.email||account.organization||`${account.provider} account`
  return <label class="account-alias">
    <span>{t("ProviderAccounts.82a3537ff0")}</span>
    <input value={draft} placeholder={identity} maxLength={64} disabled={disabled} spellcheck={false} autocomplete="off"
      data-owns-escape={dirty?'':undefined}
      aria-label={t("ProviderAccounts.3a133954f5", { provider: account.provider, identity: identity })}
      title={t("ProviderAccounts.10180038d7")}
      onInput={event=>setDraft(event.currentTarget.value)}
      onKeyDown={event=>{
      if (isComposingKey(event)) return

        if(event.key==='Enter'){event.preventDefault();event.currentTarget.blur()}
        else if(event.key==='Escape'&&dirty){event.preventDefault();event.stopPropagation();setDraft(saved)}
      }}
      onBlur={()=>onCommit(draft)}/>
  </label>
}

export function AccountSettings() {
  const {status,setStatus,error,setError}=useProviderAccounts(120_000)
  const {busy:loginBusy,startLogin,dismissLogin}=useProviderLogin(setStatus,setError)
  const [ownBusy,setBusy]=useState('')
  const busy=ownBusy||loginBusy
  const [message,setMessage]=useState('')
  const [confirmRemove,setConfirmRemove]=useState('')
  const providers=status?.providers||[]
  const grouped=useMemo(()=>Object.fromEntries(providers.map(provider=>[provider,status?.accounts.filter(account=>account.provider===provider)||[]])), [status, providers.join('\0'), uiLocale.value, catalogRevision.value])
  // The tour's account step waits for an account to actually exist. It used to fire on
  // the sign-in request returning, which was the same moment only while that request
  // blocked for the whole login; now the request returns as soon as the CLI is running,
  // so the gate follows the login to `succeeded` instead.
  const succeeded=providers.filter(provider=>loginOf(status?.login,provider)?.state==='succeeded').join('\0')
  useEffect(()=>{if(succeeded)emitTutorialAction({action:'account-saved'})},[succeeded])
  const strandedHidden=useNoticePreferences().hidden.includes('stranded-sessions')
  const mutate=async(key:string,method:string,path:string,body?:unknown,tutorialAction=false)=>{
    setBusy(key);setError('');setMessage('')
    try{const next=await api<ProviderAccountsStatus>(method,path,body);setStatus(next);notifyChanged();setMessage(t("ProviderAccounts.ac2e667ad2"));if(tutorialAction)emitTutorialAction({action:'account-saved'})}
    catch(cause){setError(cause instanceof Error?cause.message:String(cause))}
    finally{setBusy('')}
  }
  const selectAccount=async(account:ProviderAccount)=>{
    setBusy(account.id);setError('');setMessage('')
    try{const next=await api<ProviderAccountsStatus>('POST',`/api/provider-accounts/${account.provider}/${account.id}/select`,{});setStatus(next);notifyChanged();setMessage(t("ProviderAccounts.ac2e667ad2"))}
    catch(cause){setError(cause instanceof Error?cause.message:String(cause))}
    finally{setBusy('')}
  }
  // No label field on the way in: the daemon names a new slot from the identity it just
  // verified (email, then organization), and the list row below renames in place. The
  // input only ever made an optional step look like a required one.
  const capture=(provider:ProviderName)=>void mutate(`${provider}-capture`,'POST',`/api/provider-accounts/${provider}/capture`,{},true)
  const reauthenticate=(account:ProviderAccount)=>startLogin(account.provider,account.id)
  const rename=(account:ProviderAccount,alias:string)=>{
    const next=alias.trim()
    if(next===(account.alias||'').trim())return
    void mutate(account.id,'PATCH',`/api/provider-accounts/${account.provider}/${account.id}`,{alias:next||null})
  }
  const remove=(account:ProviderAccount)=>{if(confirmRemove!==account.id){setConfirmRemove(account.id);return}setConfirmRemove('');void mutate(account.id,'DELETE',`/api/provider-accounts/${account.provider}/${account.id}`)}
  const setInactive=(account:ProviderAccount,inactive:boolean)=>void mutate(account.id,'PATCH',`/api/provider-accounts/${account.provider}/${account.id}`,{inactive})
  // What `remove` takes and what it leaves, on the control, because the two-step confirm
  // says only that something is about to go. A duplicate slot is the one whose readings
  // go with it: they are the other slot's, filed a second time.
  const removeTitle=(account:ProviderAccount)=>account.conflict&&!account.conflict.is_primary?t("ProviderAccounts.removeDuplicateTitle"):t("ProviderAccounts.removeTitle")
  return <section data-tutorial="provider-accounts" class="account-settings"><div class="account-settings-head"><h3 data-heading-message="ProviderAccounts.a701acdcc0">{t("ProviderAccounts.a701acdcc0")}</h3><div class="account-actions">
      {/* One global control, once. `/verify` is a whole-install operation, so a copy of
          it under each provider heading was three buttons for one endpoint - and they
          shared a busy key, so pressing either read "verifying…" on both. */}
      <button disabled={!!busy} onClick={()=>void mutate('verify','POST','/api/provider-accounts/verify',{})}>{busy==='verify' ? t("ProviderAccounts.8073bb0cbb") : t("ProviderAccounts.07c50b743d")}</button>
      <button disabled={!!busy} onClick={()=>void mutate('refresh','POST','/api/provider-accounts/refresh',{})}>{busy==='refresh' ? t("ProviderAccounts.eb50add3d3") : t("ProviderAccounts.902bfeca5c")}</button>
    </div></div>
    {/* Policy that never changes is reference, not instruction, and it was the first
        thing on the panel every time. Folded away, it is still one click from the
        control it describes. */}
    <details class="account-explainer"><summary>{t("ProviderAccounts.758af4104e")}</summary><p>{t("ProviderAccounts.7b4e5e26e2")}</p><p>{rich("ProviderAccounts.1d5cc11250", { value1: <code>{t("ProviderAccounts.ae4267a01f")}</code> })}</p><p>{t("ProviderAccounts.1fce8bb8d1")}</p></details>
    {/* The undo for the switcher's "never show this again". A checkbox ticked in a
        popover that then vanishes needs a way back, and the setting is worth a line
        here in its own right: the count on each row is the fact, and this is only
        whether the popover also spells out what it means. */}
    <label class="check account-notice-pref"><span>{t("ProviderAccounts.bb30db325d")}</span><input type="checkbox" checked={!strandedHidden} onChange={event=>void setNoticeHidden('stranded-sessions',!event.currentTarget.checked)}/></label>
    {providers.map(provider=>{const current=status?.current[provider];const accounts=grouped[provider]||[];const active=accounts.find(account=>account.id===current?.account_id);const login=loginOf(status?.login,provider);return <div class="account-provider-settings"><header><div><strong>{provider.toUpperCase()}</strong><small>{rich("ProviderAccounts.5edbcadec8", { length: accounts.length, value2: status?.poll_minutes || 15 })}</small></div></header>
      {/* Only the states that need explaining, and that carry an action. While the live
          login is a saved account, this block restated the row already marked ◆ active
          two elements below it, in a second vocabulary. */}
      {current?.state!=='saved' && <div class={`account-current ${current?.state||'signed_out'}`}><span>{t("ProviderAccounts.fc3158d0a3")}</span><strong>{currentDescription(current,active)}</strong>{current?.match_hint && <p class="account-relink"><span>{hintDescription(current)}</span><button disabled={!!busy} onClick={()=>void mutate(`adopt-${provider}`,'POST',`/api/provider-accounts/${provider}/${current.match_hint!.account_id}/adopt`)}>{busy===`adopt-${provider}` ? t("ProviderAccounts.6e20cdcf68") : t("ProviderAccounts.6273706e4e", { label: current.match_hint.label })}</button></p>}</div>}
      <div data-tutorial="provider-account-actions" class="account-add"><button class="primary" disabled={!!busy||login?.state==='running'} title={signInTitle(status?.login_commands,provider)} onClick={()=>startLogin(provider)}>{t("ProviderAccounts.e5e76c0505")}</button><button class="account-add-secondary" disabled={!!busy} title={t("ProviderAccounts.3b1f2a60c4")} onClick={()=>capture(provider)}>{busy===`${provider}-capture` ? t("ProviderAccounts.945d2c0350") : t("ProviderAccounts.8708b44f82")}</button></div>
      <LoginProgress login={login} busy={!!busy} onDismiss={()=>dismissLogin(provider)}/>
      <div class="account-list">{accountsInUse(accounts).map(account=><article class={`${status?.selected[provider]===account.id?'active':''} ${account.conflict?'conflicted':''}`}><span class="account-state">{status?.selected[provider]===account.id ? t("ProviderAccounts.e2f78edc84") : t("ProviderAccounts.d738d5c011")}</span><AccountAliasField account={account} disabled={!!busy} onCommit={alias=>rename(account,alias)}/><small>{account.email||account.organization||account.provider_account_id || t("ProviderAccounts.d9fcd6a430")}<i class={`account-identity ${account.identity_source==='token'?'verified':'unverified'}`} title={identityTitle(account)}>{identityNote(account)}</i></small><div class="account-quota" title={quotaTitle(account)}><span>{rich("ProviderAccounts.005ed1b62b", { value1: <b>{percent(account.quota?.session)}</b> })}</span><span>{rich("ProviderAccounts.0b05fde91c", { value1: <b>{percent(account.quota?.weekly)}</b> })}</span>{account.quota?.fable && <span>{rich("ProviderAccounts.b2d041623e", { value1: <b>{percent(account.quota.fable)}</b> })}</span>}<em>{account.quota?.status || t("ProviderAccounts.62a2fed3d6")}{account.quota?.error ? t("ProviderAccounts.f3b99994b4", { error: account.quota.error }) : ''}</em></div><div class="account-actions"><button disabled={!!busy||status?.selected[provider]===account.id} onClick={()=>void selectAccount(account)}>{t("ProviderAccounts.a3b142af6e")}</button><button disabled={!!busy||login?.state==='running'} onClick={()=>reauthenticate(account)}>{t("ProviderAccounts.1bed446726")}</button>{/* The live login cannot be set aside: it is in use by definition, and the daemon refuses it. Said on the control rather than discovered as an error. */}<button disabled={!!busy||status?.selected[provider]===account.id} title={status?.selected[provider]===account.id ? t("ProviderAccounts.setInactiveLive") : t("ProviderAccounts.setInactiveTitle")} onClick={()=>setInactive(account,true)}>{t("ProviderAccounts.setInactive")}</button><button class={confirmRemove===account.id?'danger confirming':'danger'} disabled={!!busy} title={removeTitle(account)} onClick={()=>remove(account)}>{confirmRemove===account.id ? t("ProviderAccounts.c3c6cc93d2") : t("ProviderAccounts.7e5608ab61")}</button></div>{account.conflict && <p class="account-conflict" role="alert">{conflictDescription(account)}</p>}</article>)}{!accounts.length && <div class="account-empty">{rich("ProviderAccounts.6e29f485b0", { provider: provider })}</div>}</div>
      {/* Set aside, not removed: the login and every reading are still here, one click
          from coming back. Folded so the list above is the accounts in use, which is
          the reason an account is set aside in the first place. */}
      {inactiveAccounts(accounts).length>0 && <details class="account-inactive-group"><summary>{inactiveCountLabel(inactiveAccounts(accounts).length)}</summary><p>{t("ProviderAccounts.inactiveExplainer")}</p><div class="account-list">{inactiveAccounts(accounts).map(account=><article class="inactive"><span class="account-state">{t("ProviderAccounts.inactiveState")}</span><AccountAliasField account={account} disabled={!!busy} onCommit={alias=>rename(account,alias)}/><small>{account.email||account.organization||account.provider_account_id || t("ProviderAccounts.d9fcd6a430")}<i class={`account-identity ${account.identity_source==='token'?'verified':'unverified'}`} title={identityTitle(account)}>{identityNote(account)}</i></small><div class="account-quota"><em>{account.inactive_at ? t("ProviderAccounts.inactiveSince", { value1: new Date(account.inactive_at*1000).toLocaleDateString(uiLocale.value) }) : t("ProviderAccounts.inactiveNotPolled")}</em></div><div class="account-actions"><button disabled={!!busy} title={t("ProviderAccounts.restoreTitle")} onClick={()=>setInactive(account,false)}>{t("ProviderAccounts.restore")}</button><button class={confirmRemove===account.id?'danger confirming':'danger'} disabled={!!busy} title={removeTitle(account)} onClick={()=>remove(account)}>{confirmRemove===account.id ? t("ProviderAccounts.c3c6cc93d2") : t("ProviderAccounts.7e5608ab61")}</button></div></article>)}</div></details>}
    </div>})}
    {/* What mux reads and never manages: the live login, its plan and its quota, and no
        verb at all - signing in or out happens inside the CLI itself. */}
    {(status?.reported_providers||[]).map(provider=>{const current=status?.current[provider];const accounts=status?.accounts.filter(account=>account.provider===provider)||[];return <div class="account-provider-settings report-only" key={provider}><header><div><strong>{provider.toUpperCase()}</strong><small>{t("ProviderAccounts.reportedSettingsSummary", { provider: harnessDisplayName(provider), value1: status?.poll_minutes || 15 })}</small></div></header>
      {current?.state!=='reported' && <div class={`account-current ${current?.state||'signed_out'}`}><span>{t("ProviderAccounts.fc3158d0a3")}</span><strong>{reportedDescription(current,provider)}</strong></div>}
      <div class="account-list">{accounts.map(account=><article class="active report-only" key={account.id}><span class="account-state">{t("ProviderAccounts.e2f78edc84")}</span><strong class="account-report-label" title={account.label}>{account.label}</strong><small>{account.plan||''}</small><div class="account-quota" title={quotaTitle(account)}><span>{rich("ProviderAccounts.005ed1b62b", { value1: <b>{percent(account.quota?.session)}</b> })}</span><span>{rich("ProviderAccounts.0b05fde91c", { value1: <b>{percent(account.quota?.weekly)}</b> })}</span><ExtraWindows account={account}/><em>{account.quota?.status || t("ProviderAccounts.62a2fed3d6")}{account.quota?.error ? t("ProviderAccounts.f3b99994b4", { error: account.quota.error }) : ''}</em></div><div class="account-actions"><span class="account-report-only" title={t("ProviderAccounts.reportOnlyTitle", { provider: harnessDisplayName(provider) })}>{t("ProviderAccounts.reportOnly")}</span></div></article>)}</div>
    </div>})}
    {(error||message) && <p class={error?'settings-inline-error':''} role={error?'alert':'status'}>{error || message}</p>}
  </section>
}
