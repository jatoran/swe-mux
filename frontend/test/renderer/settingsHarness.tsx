// The real Settings panel over a stubbed daemon, at whatever viewport the spec sets.
//
// What this exists to prove is geometry the unit tests structurally cannot see: at the
// mobile breakpoint the header has to stay one row (that is the vertical space the change
// was for), and the section list has to become a drawer that is genuinely off screen when
// closed and covers nothing but the content when open. Both are CSS, and both were
// previously a rail nobody could assert on.
//
// The panel's open state is owned here exactly as `App` owns it, so the harness exercises
// the same prop contract the shell does rather than a private one.
import { installTestChinese } from './localizationFixture'
import { render } from 'preact'
import { useState } from 'preact/hooks'
import { Settings, harvestedSettingsSearch } from '../../src/Settings'
import { auditSettingsAliases } from '../../src/settingsSearchAliases'
import type { SettingsSearchEntry } from '../../src/settingsSearch'
import type { FirewallStatus, RemoteStatus } from '../../src/remoteConnection'
import type { WslBridgeStatus } from '../../src/wslBridge'
import { SETTINGS_CONFIG_FIXTURE } from './settingsConfigFixture'
import { loadSettings } from '../../src/deviceSettings'
import '../../src/deviceMode'
import '../../src/style.css'

/**
 * `GET /api/keybindings`, in the shape the daemon has served since keymap presets
 * landed - a rule LIST plus a preset catalogue, not the old `bindings` map.
 *
 * The stale shape was not merely out of date, it was actively hiding a defect:
 * with no `policy.wm_reserved` the browser probe rendered nothing, the shortcuts
 * page was left with two headings instead of three, and its section happened to
 * take the right slug. The blank Keyboard-shortcuts page that shipped was
 * therefore invisible to the one spec that walks every page. Keep this in step
 * with `routes/keybindings`.
 */
const KEYBINDINGS = {
  preset: 'swemux',
  presets: [
    { id: 'swemux', title: 'swe-mux', description: 'The default.', leader: 'ctrl+shift+space', prefix: '', prefix_alternates: [], warning: '', bindings: 2 },
    { id: 'tmux', title: 'tmux', description: 'The tmux prefix.', leader: 'ctrl+shift+space', prefix: 'ctrl+b', prefix_alternates: ['ctrl+a'], warning: 'C-b belongs to tmux itself inside a pane.', bindings: 2 },
  ],
  host: 'browser',
  platform: 'win',
  rules: [
    { keys: 'ctrl+shift+space space', command: 'palette.open' },
    { keys: 'ctrl+shift+b', command: 'sidebar.toggle' },
  ],
  resolved: {
    'ctrl+shift+space space': [{ command: 'palette.open', when: '' }],
    'ctrl+shift+b': [{ command: 'sidebar.toggle', when: '' }],
  },
  prefixes: [],
  labels: {},
  undeliverable: [],
  contested: [],
  commands: [
    { id: 'palette.open', label: 'Open command palette', category: 'view' },
    { id: 'sidebar.toggle', label: 'Toggle navigation sidebar', category: 'view' },
  ],
  groups: [{ category: 'view', key: 'v', title: 'Views' }],
  when_flags: ['terminalFocused', 'overlayOpen'],
  policy: {
    hosts: ['browser', 'desktop'], platforms: ['win', 'mac', 'linux'], max_sequence: 3,
    browser_unreachable: ['ctrl+n'], browser_contested: { 'ctrl+f': 'find in page' },
    wm_reserved: { win: { 'alt+tab': 'switch windows' }, mac: {}, linux: {} },
    application_reserved: ['ctrl+0'], terminal_reserved: { 'ctrl+c': 'interrupt' },
    rules: ['Use Ctrl, Alt, or Meta plus a non-modifier key.'],
  },
  rejected: {},
}

/**
 * A cached OpenRouter catalog, shaped exactly as `OpenRouterClient.models()` emits it.
 *
 * Every awkward row the real catalog contains is represented, because the picker's
 * layout is only interesting where the data is: a sub-cent price beside a
 * double-digit one (the columns have to line up), a free model, an entry whose
 * pricing OpenRouter did not report (which must not read as free), an auto-router
 * whose price is negative, and an id long enough to need the ellipsis.
 */
const MODEL_CATALOG = [
  { id: 'deepseek/deepseek-v4-flash', name: 'DeepSeek: DeepSeek V4 Flash', context_length: 1_000_000, prompt_price: 0.00000008, completion_price: 0.0000003 },
  { id: 'openai/gpt-5.6-luna', name: 'OpenAI: GPT-5.6 Luna', context_length: 400_000, prompt_price: 0.00000005, completion_price: 0.0000004 },
  { id: 'openai/gpt-5.6-terra', name: 'OpenAI: GPT-5.6 Terra', context_length: 400_000, prompt_price: 0.00000125, completion_price: 0.00001 },
  { id: 'anthropic/claude-sonnet-5', name: 'Anthropic: Claude Sonnet 5', context_length: 200_000, prompt_price: 0.000003, completion_price: 0.000015 },
  { id: 'meta-llama/llama-4-scout:free', name: 'Meta: Llama 4 Scout (free)', context_length: 128_000, prompt_price: 0, completion_price: 0 },
  { id: 'openrouter/auto', name: 'OpenRouter: Auto Router', context_length: 2_000_000, prompt_price: -1, completion_price: -1 },
  { id: 'somevendor/model-without-published-pricing', name: 'SomeVendor: Model Without Published Pricing', context_length: 0, prompt_price: null, completion_price: null },
  { id: 'averylongvendorname/an-extremely-long-model-identifier-preview-2026-08-01', name: 'AVeryLongVendorName: An Extremely Long Model Identifier Preview', context_length: 32_768, prompt_price: 0.000000015, completion_price: 0.00000009 },
]

const PROVIDER = {
  secret: { configured: true, source: 'stored', persistent: true },
  models: { models: MODEL_CATALOG, fetched_at: 1_770_000_000, stale: false },
  origin: 'https://openrouter.ai/api/v1',
  cheap_model: 'deepseek/deepseek-v4-flash',
  standard_model: 'anthropic/claude-sonnet-5',
  provider: 'openrouter',
  providers: [{
    id:'openrouter',label:'OpenRouter',active:true,origin:'https://openrouter.ai/api/v1',
    model:'deepseek/deepseek-v4-flash',requires_verification:false,cache_policy:'by_model',
    secret:{configured:true,source:'stored',persistent:true},
    verification:{provider:'openrouter',verified:true,stale:false,verified_at:1_770_000_000,
      base_url:'https://openrouter.ai/api/v1',model:'deepseek/deepseek-v4-flash',
      resolved_model:'deepseek/deepseek-v4-flash',sample:'ok',latency_ms:100,
      capabilities:{catalog:'annotated',reports_cost:true,reports_cache:true}},
    readiness:{ready:true,provider:'openrouter',code:'ready',reason:'Ready.',reports_cost:true},
  }],
  llm:{ready:true,provider:'openrouter',code:'ready',reason:'Ready.',reports_cost:true},
}

const BUNDLE = {
  // The routed pair is set and the two overrides are not, so the routing summary has
  // both a configured row and an inherited one to distinguish.
  config: {
    ...SETTINGS_CONFIG_FIXTURE,
    openrouter_cheap_model: 'deepseek/deepseek-v4-flash',
    openrouter_standard_model: 'anthropic/claude-sonnet-5',
  },
  keybindings: KEYBINDINGS,
  profiles: { profiles: [], detected: [] },
  projects: [],
  automation: null,
  provider: PROVIDER,
  usage: null,
  errors: {},
}

// Everything the panel asks for on open. Unlisted paths answer `{}` rather than failing,
// so a new fetch added to a tab degrades to an empty section instead of a blank harness.
//
// The three status payloads are typed against the real ones rather than sketched: all three
// had drifted onto invented field names (`urls`, `rules`, `distributions` for `tailnet_urls`,
// `firewall_rule`, `distros`), and the first of those threw on every visit to the Remote tab -
// `remote?.tailnet_urls.map` guards the fetch failing, not the payload lying. Nothing noticed,
// because no spec opened that tab until one started opening all seventeen.
const REMOTE: RemoteStatus = {
  mode: 'loopback', listen_url: 'http://127.0.0.1:8765', available: false,
  serve_configured: false, serve_url: null, funnel_detected: false,
  setup_command: 'tailscale serve', diagnostic: '',
  tailnet_enabled: false, tailnet_ip: null, tailnet_urls: [], direct_available: false,
  mobile_voice_configured: false, mobile_voice_url: null, mobile_voice_https_port: 443,
  connection_state: 'not_installed', device_name: null,
  connection_command: null, connection_detail: '',
}
const FIREWALL: FirewallStatus = { supported: false, detail: '' }
const WSL: WslBridgeStatus = { supported: false, enabled: false, distros: [] }
const EDGE_CATALOG = {status:'ready',fetched_at:1_770_000_000,error:null,
  package_version:'7.2.8',stale:false,selected:'en-US-JennyNeural',selected_present:true,
  voices:[
    {id:'en-GB-SoniaNeural',locale:'en-GB',gender:'Female',name:'Sonia',status:'GA',codec:'audio/mpeg',categories:['General'],personalities:['Friendly']},
    {id:'en-US-JennyNeural',locale:'en-US',gender:'Female',name:'Jenny',status:'GA',codec:'audio/mpeg',categories:['General'],personalities:['Friendly']},
  ]}
const EDGE_PROVIDER = {
  id:'edge',available:false,integration:'unknown',diagnostic:'check integration',python:'',
  package_version:null,tested_version:false,last_probe_at:null,risk_acknowledged:false,
  retry_after:null,using_managed:false,catalog:EDGE_CATALOG,
  managed:{status:'not_installed',phase:null,error:null,version:null,
    python:'C:/Users/test/.mux/integrations/edge-tts/current/Scripts/python.exe',
    requirement:'edge-tts==7.2.8',uv_available:true,installed_at:null,updated_at:null},
}

if(new URLSearchParams(location.search).has('localization')){
  installTestChinese()
  BUNDLE.config.ui_language = sessionStorage.getItem('localization-harness-language') || ''
}
const RESPONSES: Record<string, unknown> = {
  '/api/settings/bundle': BUNDLE,
  '/api/keybindings': KEYBINDINGS,
  '/api/projects': [
    {id:'p3',name:'Zulu'},
    {id:'p1',name:'Alpha'},
    {id:'p2',name:'Beta'},
  ],
    '/api/plugins': {
      execution_enabled:true,
      host_capabilities:['plugin.actions.v1','plugin.panes.v1'],
      development_root:'C:/Users/Test/swe-mux-plugins',
      plugins:[
      {
        id:'example.switchboard',name:'Session Switchboard',version:'0.2.0',enabled:true,
        lifecycle:'enabled',source_kind:'link',source_ref:'C:/plugins/switchboard',requested_ref:'',selected_ref:'',resolved_ref:'',
          diagnostic:'',approval_current:true,config_dir:'C:/config/switchboard',state_dir:'C:/state/switchboard',
          running_panes:[{session_id:'plugin-pane',project_id:'p2',pane_id:'switchboard',placement:'split'}],update_check:null,staged_update:null,
        manifest:{id:'example.switchboard',name:'Session Switchboard',version:'0.2.0',
          description:'Compact Project session navigator.',author:'Example',license:'MIT',homepage:'',
          permissions:['sessions.read'],requires:['plugin.panes.v1'],runtime_requirements:['python>=3.10'],
          actions:[],events:[],startup:[],link_handlers:[],panes:[{id:'switchboard',title:'Session switchboard',
            description:'Open session switchboard',placement:'split',contexts:['project'],
            command:{command:['python','switchboard.py'],cwd:'.',timeout_seconds:60}}]},
      },
      {
        id:'example.health',name:'Worktree Health',version:'0.2.0',enabled:false,
        lifecycle:'disabled',source_kind:'managed',source_ref:'owner/health',requested_ref:'latest',selected_ref:'v1.0.0',resolved_ref:'abc',
          diagnostic:'',approval_current:true,config_dir:'C:/config/health',state_dir:'C:/state/health',
          running_panes:[],update_check:{status:'staged',checked_at:1,current_ref:'abc',available_ref:'def',channel:'latest'},
          staged_update:{version:'0.3.0',current_version:'0.2.0',selected_ref:'v0.3.0',resolved_ref:'def',permissions_added:['sessions.read'],permissions_removed:[],capabilities_added:[],capabilities_removed:[],authority_changed:true,diagnostic:'',created_at:1},
        manifest:{id:'example.health',name:'Worktree Health',version:'0.2.0',description:'Project worktree health.',
          author:'Example',license:'MIT',homepage:'',permissions:['projects.read'],requires:['plugin.panes.v1'],
          runtime_requirements:['python>=3.10'],actions:[],events:[],startup:[],link_handlers:[],panes:[]},
      },
      ],
    },
    '/api/plugins/development': {
      root:'C:/Users/Test/swe-mux-plugins',exists:true,truncated:false,diagnostic:'',
      candidates:[{path:'C:/Users/Test/swe-mux-plugins/local-tool',id:'example.local',name:'Local Tool',version:'0.1.0',description:'Local development plugin.',diagnostic:'',linked:false,conflict:false}],
    },
  '/api/remote/status': REMOTE,
  '/api/remote/firewall': FIREWALL,
  '/api/wsl/bridge': WSL,
  '/api/diagnostics/prerequisites': { prerequisites: [] },
  '/api/voice': null,
  '/api/voice/providers/edge': EDGE_PROVIDER,
  '/api/voice/providers/edge/install': {...EDGE_PROVIDER,started:true,
    managed:{...EDGE_PROVIDER.managed,status:'installing',phase:'creating_environment'}},
  '/api/voice/stt-latency': null,
  // Save is one request now, and its answer carries both halves plus what committed.
  '/api/settings/apply': {
    config: { ...BUNDLE.config, hot_applied: [], restart_required: [] },
    keybindings: KEYBINDINGS,
    committed: ['config', 'keybindings'],
  },
  '/api/config/reset': SETTINGS_CONFIG_FIXTURE,
}

/**
 * Failures a spec can ask for, by query string: `?fail=reset` or `?fail=apply`.
 *
 * Both are destructive-path failures the panel used to swallow — a rejected reset was an
 * unhandled rejection with no visible trace, and a rejected save claimed nothing had been
 * changed regardless of what the daemon said. A spec cannot assert on either without the
 * daemon being able to say no.
 */
const FAILURES: Record<string, { path: string; status: number; body: unknown }> = {
  reset: {
    path: '/api/config/reset',
    status: 500,
    body: { error: 'the configuration directory is read-only' },
  },
  apply: {
    path: '/api/settings/apply',
    status: 409,
    body: { error: 'configuration changed externally', revision: 99, committed: [] },
  },
}

declare global {
  interface Window {
    /** Every request the panel made, in order, for asserting what a click did not send. */
    settingsCalls: Array<{ method: string; path: string; body?:unknown; gesture?:string|null }>
    /**
     * The panel-wide search index as harvested so far, and the alias audit run against it.
     * Complete only once every tab has been on screen, which is why `harvested` is here.
     */
    settingsSearchAudit: () => { harvested: string[]; entries: SettingsSearchEntry[]; problems: string[] }
  }
}
window.settingsCalls = []
window.settingsSearchAudit = () => {
  const { harvested, entries } = harvestedSettingsSearch()
  return { harvested, entries, problems: auditSettingsAliases(undefined, entries) }
}
// Persist the fake device settings across reloads, as the daemon does.
const deviceSettings=JSON.parse(sessionStorage.getItem('settings-harness-profiles')||'{"desktop":{},"mobile":{}}') as Record<string,Record<string,unknown>>

/**
 * `/api/provider-accounts`, stateful for the two things a PATCH can carry: a rename and
 * setting an account aside. The daemon derives `label` from `alias` (else the email) and
 * treats the two fields independently, and the harness mirrors both rules so a spec can
 * assert what the panel draws after the response, not only what it sent.
 */
const ACCOUNT_EMAILS: Record<string, string> = { 'claude-work': 'work@example.com', 'claude-home': 'home@example.com' }
const accountAliases: Record<string, string | null> = { 'claude-work': 'Work', 'claude-home': null }
const accountInactive: Record<string, boolean> = {}
const providerAccounts = () => ({
  providers: ['claude', 'codex'],
  selected: { claude: 'claude-work', codex: null },
  current: {
    claude: { state: 'saved', account_id: 'claude-work', email: 'work@example.com' },
    codex: { state: 'signed_out', account_id: null },
  },
  accounts: Object.keys(ACCOUNT_EMAILS).map(id => ({
    id, provider: 'claude', alias: accountAliases[id], label: accountAliases[id] || ACCOUNT_EMAILS[id],
    email: ACCOUNT_EMAILS[id], identity_source: 'token', created_at: 1, updated_at: 1, quota: null, conflict: null,
    inactive: !!accountInactive[id], inactive_at: accountInactive[id] ? 1_700_000_000 : null,
  })),
  poll_minutes: 15, stale_minutes: 30, refreshing: false,
})

window.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
  const raw = typeof input === 'string' ? input : input instanceof URL ? input.pathname : input.url
  const path = raw.split('?')[0]
  let requestBody:unknown
  if(typeof init?.body==='string')try{requestBody=JSON.parse(init.body)}catch{requestBody=init.body}
  const gesture=new Headers(init?.headers).get('X-Mux-User-Gesture')
  window.settingsCalls.push({ method: (init?.method || 'GET').toUpperCase(), path, body:requestBody, gesture })
  const failure = FAILURES[new URLSearchParams(location.search).get('fail') || '']
  if (failure && failure.path === path) {
    return new Response(JSON.stringify(failure.body), {
      status: failure.status,
      headers: { 'Content-Type': 'application/json' },
    })
  }
  const renamed=path.match(/^\/api\/provider-accounts\/claude\/([^/]+)$/)?.[1]
  if(renamed&&init?.method==='PATCH'){
    const patch=requestBody as {alias?:string|null;inactive?:boolean}
    // Independent fields, as on the daemon: a body carrying only `inactive` leaves the
    // name alone.
    if('alias' in patch||typeof patch.inactive!=='boolean')accountAliases[renamed]=patch.alias||null
    if(typeof patch.inactive==='boolean')accountInactive[renamed]=patch.inactive
  }
  if(path==='/api/provider-accounts'||renamed){
    return new Response(JSON.stringify(providerAccounts()), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }
  const profile=path.match(/^\/api\/settings\/(desktop|mobile)$/)?.[1]
  if(profile&&init?.method==='PUT'){
    deviceSettings[profile]={...deviceSettings[profile],...requestBody as Record<string,unknown>}
    sessionStorage.setItem('settings-harness-profiles',JSON.stringify(deviceSettings))
  }
  if(path==='/api/config' && init?.method==='PATCH' && requestBody && typeof requestBody==='object' && 'ui_language' in requestBody){
    if(new URLSearchParams(location.search).get('fail')==='language')return new Response('{}',{status:503})
    const language=String(requestBody.ui_language)
    BUNDLE.config.ui_language=language
    BUNDLE.config.revision++
    sessionStorage.setItem('localization-harness-language',language)
    return new Response(JSON.stringify(BUNDLE.config),{status:200,headers:{'Content-Type':'application/json'}})
  }
  const body = path==='/api/settings'?{profiles:deviceSettings}:path in RESPONSES ? RESPONSES[path] : {}
  return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
}) as typeof fetch

document.body.style.margin = '0'
document.documentElement.style.setProperty('--ui-scale', '1')

function Host() {
  const [navOpen, setNavOpen] = useState(false)
  const params = new URLSearchParams(location.search)
  return <Settings
    activeUiScale={1}
    onUiScalePreview={() => 1}
    focusedProjectId="p2"
    navOpen={navOpen}
    onNavOpenChange={setNavOpen}
    onLaunchConfigurator={() => {}}
    initialSection={params.get('section')||undefined}
    initialSetting={params.get('setting')||undefined}
    onClose={() => {}}
  />
}

void loadSettings().then(()=>render(<Host />, document.querySelector('#root')!))
