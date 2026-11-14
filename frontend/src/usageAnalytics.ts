import { t } from './localization/index.ts'
import type { ProviderAccount, RemovedProviderAccount } from './ProviderAccounts'
import { accountsInUse, inactiveAccounts } from './providerAccountDisplay.ts'
import { serverNow } from './serverClock.ts'

export type CostMethod = 'source_estimate'|'proportional'|'unavailable'|'mixed'

export type UsageRow = {
  date?:string
  month?:string
  session_id?:string
  model?:string
  source_id?:string
  input_tokens:number
  output_tokens:number
  cache_creation_tokens:number
  cache_read_tokens:number
  total_tokens:number
  cost_usd:number
  cost_is_estimate?:boolean
  cost_method?:CostMethod
}

export type UsageSource = {
  source_id:string
  source_label:string
  collector_id:string
  daily:UsageRow[]
  monthly:UsageRow[]
  sessions:UsageRow[]
  models:UsageRow[]
  model_daily?:UsageRow[]
  totals:UsageRow
  provenance?:{adapter?:string;package?:string;command?:string[]}
}

export type QuotaWindow = {used_percent:number;resets_at?:number}|null
export type QuotaRawPoint = {
  id:number
  provider:string
  account_id:string
  provider_account_uuid?:string|null
  sampled_at:number
  status:string
  session?:QuotaWindow
  weekly?:QuotaWindow
  freshness:string
  raw_precision:number
  error?:string|null
  active:boolean
}
export type QuotaDailyPoint = {
  provider:string
  account_id:string
  provider_account_uuid?:string|null
  day:string
  samples:number
  errors:number
  session_min?:number|null
  session_max?:number|null
  session_first?:number|null
  session_last?:number|null
  weekly_min?:number|null
  weekly_max?:number|null
  weekly_first?:number|null
  weekly_last?:number|null
}
export type ResetEvent = {
  id:string
  provider:string
  account_id:string
  window:'session'|'weekly'
  before_value:number
  after_value:number
  expected_reset_at?:number|null
  observed_at:number
  classification:'scheduled'|'unexpected'|'uncertain'
  confidence:string
  confirmed:number
  suppression_reason?:string|null
  confirmed_at?:number|null
  review_status?:'seen'|'manual_usage'|'discarded'|null
  reviewed_at?:number|null
}
/** Where a window's rise came from (`quota_usage.py`); values are percentage points. */
export type QuotaUsageSource = 'swe_mux'|'outside'|'elsewhere'|'uncertain'
export type QuotaUsageParts = {rise:number|null;reset?:boolean}&Record<QuotaUsageSource,number>
export type QuotaUsageBilling = 'selected'|'not_selected'|'switched'|'uncertain'|'per_session'
/** Where an account reading's current window usage came from (`quota_usage._window_sources`).
 *  The parts and `untracked` - usage from before attribution covered the window - sum to the
 *  reading; `since` is when the window began, observed when `reset_seen`. */
export type QuotaWindowSources = Record<QuotaUsageSource|'untracked',number>&{since:number;reset_seen:boolean}
/** One quota interval: two consecutive readings of one account. */
export type QuotaUsageInterval = {
  sample_id:number
  provider:string
  account_id:string
  provider_account_uuid?:string|null
  start:number
  end:number
  billing:QuotaUsageBilling
  requests:number
  runs:number
  cost_usd:number
  session:QuotaUsageParts
  weekly:QuotaUsageParts
  /** The Fable weekly limit, split by the Fable requests alone. Absent from a daemon
   *  that predates it; a row from before it was attributed carries a null rise. */
  fable?:QuotaUsageParts
}
/** The intervals that ended on one UTC day, summed. */
export type QuotaUsageDay = {
  day:string
  requests:number
  cost_usd:number
  session:QuotaUsageParts
  weekly:QuotaUsageParts
  fable?:QuotaUsageParts
}
export type QuotaSeries = {
  provider:string
  account_id:string
  provider_account_uuid?:string|null
  identity:'verified'|'legacy_unverified'
  points:Array<QuotaRawPoint|QuotaDailyPoint>
  /** Only intervals that rose; absent from a daemon older than the attribution. */
  usage?:Array<QuotaUsageInterval|QuotaUsageDay>
}
export type QuotaSeriesStatus = {
  schema_version:number
  interpretation:'quota_utilization_not_token_usage'
  resolution:'raw'|'daily'
  since?:number|null
  until?:number|null
  series:QuotaSeries[]
  resets:ResetEvent[]
}

const numericFields = [
  'input_tokens',
  'output_tokens',
  'cache_creation_tokens',
  'cache_read_tokens',
  'total_tokens',
  'cost_usd',
] as const

function mergedCostMethod(rows:UsageRow[]):CostMethod {
  const methods = new Set(rows.map(row=>row.cost_method||'unavailable'))
  return methods.size===1?[...methods][0]:'mixed'
}

export function sumUsageRows(rows:UsageRow[]):UsageRow {
  const result:UsageRow = {
    input_tokens:0,
    output_tokens:0,
    cache_creation_tokens:0,
    cache_read_tokens:0,
    total_tokens:0,
    cost_usd:0,
    cost_is_estimate:true,
    cost_method:mergedCostMethod(rows),
  }
  for(const row of rows)for(const field of numericFields)result[field]+=Number(row[field]||0)
  return result
}

export type ModelPeriodRow = UsageRow&{period:string;source_id:string;model:string}

export function modelPeriodRows(
  sources:UsageSource[],
  visibleDates:Set<string>,
  resolution:'daily'|'monthly',
):ModelPeriodRow[] {
  const grouped = new Map<string,{period:string;source_id:string;model:string;rows:UsageRow[]}>()
  for(const source of sources){
    for(const row of source.model_daily||[]){
      if(!row.date||!visibleDates.has(row.date))continue
      const period = resolution==='daily'?row.date:row.date.slice(0,7)
      const model = row.model||'unknown'
      const key = `${period}\0${source.source_id}\0${model}`
      const group = grouped.get(key)||{period,source_id:source.source_id,model,rows:[]}
      group.rows.push(row)
      grouped.set(key,group)
    }
  }
  return [...grouped.values()].map(group=>({
    ...sumUsageRows(group.rows),
    period:group.period,
    source_id:group.source_id,
    model:group.model,
  })).sort((a,b)=>b.period.localeCompare(a.period)||a.source_id.localeCompare(b.source_id)||a.model.localeCompare(b.model))
}

/** An account's name and, when it differs, its email - for a surface that shows the provider
 *  as a mark beside it rather than in words. */
export function accountNameLabel(account:Pick<ProviderAccount,'label'|'email'>):string {
  const detail = account.email&&account.email!==account.label?` · ${account.email}`:''
  return t("usageAnalytics.8e4f34140b", { label: account.label, detail: detail })
}

/** The same name with its provider in words, for text that cannot carry a mark: a select
 *  option, a tooltip, an accessible name. */
export function accountDisplayLabel(account:Pick<ProviderAccount,'label'|'email'|'provider'>):string {
  return t("usageAnalytics.88b4e65526", { value1: accountNameLabel(account), provider: account.provider })
}

/** An account quota history can be filed under: a saved one, or the name a removed one
 *  left behind (`removed_accounts` on the accounts payload). */
export type NamedQuotaAccount = ProviderAccount&{removed?:boolean}

/** Every account the quota views may have to name, in the order a filter lists them:
 *  the ones in use, the ones set aside, then the removed ones whose readings stayed.
 *
 *  A removed account has no login and no card. It is here so that the readings taken
 *  while it was saved still say whose they were instead of printing a slot id. */
export function namedQuotaAccounts(saved:readonly ProviderAccount[],removed:readonly RemovedProviderAccount[]):NamedQuotaAccount[] {
  const known=new Set(saved.map(account=>account.id))
  return [
    ...accountsInUse(saved),
    ...inactiveAccounts(saved),
    ...removed.filter(entry=>!known.has(entry.id)).map(entry=>({
      id:entry.id,
      provider:entry.provider,
      label:t("usageAnalytics.removedAccount", { name: entry.label||entry.email||entry.id.slice(0,8) }),
      email:entry.email,
      created_at:0,
      updated_at:entry.removed_at||0,
      removed:true,
    })),
  ]
}

/** A filter option's text, which is the one place an inactive account is marked: its
 *  own readings are named plainly, and only the list of choices says which accounts are
 *  not in the default view. */
export function accountFilterLabel(account:NamedQuotaAccount):string {
  const label=accountDisplayLabel(account)
  return account.inactive?t("usageAnalytics.inactiveAccount", { name: label }):label
}

/** The accounts the quota views leave out until one is chosen by name: set aside, or
 *  removed. A series filed under an id nobody can name is not one of them - it is drawn,
 *  as it always was, because hiding it would hide readings with no way to ask for them. */
export const foldedQuotaAccountIds=(accounts:readonly NamedQuotaAccount[]):Set<string>=>
  new Set(accounts.filter(account=>account.inactive||account.removed).map(account=>account.id))

export function quotaSeriesPath(options:{
  provider?:string
  account?:string
  range:'7'|'30'|'90'|'all'
  resolution:'raw'|'daily'
  now?:number
}):string {
  const query = new URLSearchParams({resolution:options.resolution})
  if(options.provider)query.set('provider',options.provider)
  if(options.account)query.set('account',options.account)
  if(options.range!=='all'){
    // Daemon clock: this bounds a query against telemetry the daemon stamped, so
    // a browser out of step silently asks for a window that misses the newest
    // samples (or runs past the end and returns short).
    const now = options.now??serverNow()
    query.set('since',String(Math.floor(now-Number(options.range)*86400)))
    query.set('until',String(Math.floor(now)))
  }
  return `/api/telemetry/quota-series?${query}`
}

export function quotaPointTime(point:QuotaRawPoint|QuotaDailyPoint):number {
  return 'sampled_at' in point?point.sampled_at:Date.parse(`${point.day}T00:00:00Z`)/1000
}

export function quotaPointValue(
  point:QuotaRawPoint|QuotaDailyPoint,
  window:'session'|'weekly',
):number|null {
  if('sampled_at' in point)return point[window]?.used_percent??null
  return point[`${window}_last`]??null
}
