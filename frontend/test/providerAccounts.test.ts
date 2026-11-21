import assert from 'node:assert/strict'
import test from 'node:test'
import { accountAbbreviation, accountPopoverStyle, formatResetRemaining, hasFableWindow, loginCommand, loginOf, loginRunning, providerQuotaWindows, quotaGridSegments, quotaRowCells, quotaSummary, shownUsageBand, signInTitle, spawnedSessionCount, strandedNoticeKey, strandedSessionNotice, strandedSessionRows, strandedSessionSummary, strandedSessions, switcherAccounts, usageBand, visibleProviders, accountsInUse, inactiveAccounts, inactiveCountLabel, allProviders, isReportOnly, extraWindowGroups, extraWindowSummary } from '../src/providerAccountDisplay.ts'

test('quota windows come from the selected account of each provider, never another slot',()=>{
  const accounts=[
    {provider:'claude',id:'a',quota:{status:'ready',session:{used_percent:12},weekly:{used_percent:81},fable:{used_percent:95}}},
    {provider:'codex',id:'b',quota:{status:'ready',session:{used_percent:44},weekly:{used_percent:20}}},
    // Not the selected Claude account, so its exhausted window is irrelevant.
    {provider:'claude',id:'c',quota:{status:'ready',weekly:{used_percent:99}}},
  ]
  const quotas=providerQuotaWindows(accounts,{claude:'a',codex:'b'})
  assert.equal(quotas.claude?.session?.used_percent,12)
  assert.equal(quotas.claude?.weekly?.used_percent,81)
  assert.equal(quotas.claude?.fable?.used_percent,95)
  assert.equal(quotas.codex?.weekly?.used_percent,20)
  // The rail narrows this to weekly alone; nothing else on it may leak in.
  assert.equal(quotas.codex?.fable,null)
})

test('quota chips blank out unreadable or unselected accounts',()=>{
  const accounts=[
    {provider:'claude',id:'a',quota:{status:'error',weekly:{used_percent:99}}},
    {provider:'codex',id:'b',quota:{status:'ready',fable:{used_percent:7}}},
  ]
  const quotas=providerQuotaWindows(accounts,{claude:'a',codex:'b'})
  // One failed poll invalidates the whole account, not just the window that errored.
  assert.equal(quotas.claude?.weekly,null)
  // A provider reporting only fable has no weekly window to show.
  assert.equal(quotas.codex?.weekly,null)
  assert.equal(quotas.codex?.fable?.used_percent,7)
  assert.deepEqual(providerQuotaWindows(accounts,{claude:null,codex:null}),{})
})

test('the quota grid reads reset/percentage columns and omits windows the provider does not report',()=>{
  const now=2_000_000
  const accounts=[
    {provider:'claude',id:'a',quota:{status:'ready',session:{used_percent:89.6,resets_at:now+75*60},weekly:{used_percent:80,resets_at:now+5*86400+13*3600},fable:{used_percent:74}}},
    // Codex reports no 5-hour window today, so only its weekly value should render.
    {provider:'codex',id:'b',quota:{status:'ready',weekly:{used_percent:73.5}}},
  ]
  const quotas=providerQuotaWindows(accounts,{claude:'a',codex:'b'})
  assert.deepEqual(quotaGridSegments(quotas.claude,now).map(segment=>segment.heading),['1h15m','5d13h','Fable'])
  assert.deepEqual(quotaGridSegments(quotas.claude,now).map(segment=>segment.text),['90%','80%','74%'])
  assert.deepEqual(quotaGridSegments(quotas.codex,now).map(segment=>segment.text),['74%'])
  assert.deepEqual(quotaGridSegments(quotas.codex,now).map(segment=>segment.key),['weekly'])
  assert.deepEqual(quotaGridSegments(quotas.claude,now).map(segment=>segment.band),['critical','warn','ok'])
})

test('the expanded chip omits every window when the account poll errored',()=>{
  const accounts=[{provider:'claude',id:'a',quota:{status:'error',session:{used_percent:12},weekly:{used_percent:99}}}]
  const quotas=providerQuotaWindows(accounts,{claude:'a'})
  assert.deepEqual(quotaGridSegments(quotas.claude),[])
  assert.equal(shownUsageBand(quotas.claude?.weekly?.used_percent),'unknown')
  // An unselected or missing provider has no entry, and the chip degrades to the same reading.
  assert.deepEqual(quotaGridSegments(quotas.codex),[])
})

test('account abbreviations are trimmed, capped at four characters, and visible without a label',()=>{
  assert.equal(accountAbbreviation(' Personal '),'PERS')
  assert.equal(accountAbbreviation('work'),'WORK')
  assert.equal(accountAbbreviation(''),'—')
})

test('a condensed square bands on the weekly window it prints, not on a hotter one it hides',()=>{
  const accounts=[{provider:'claude',id:'a',quota:{status:'ready',session:{used_percent:93},weekly:{used_percent:20}}}]
  const quotas=providerQuotaWindows(accounts,{claude:'a'})
  assert.equal(shownUsageBand(quotas.claude?.weekly?.used_percent),'ok')
  // Every window still bands individually where all of them are drawn.
  assert.deepEqual(quotaGridSegments(quotas.claude).map(segment=>segment.band),['critical','ok'])
})

test('a band follows the digits the chip prints, not the value behind them',()=>{
  // 89.6 shows as `90`, so it must colour as 90 does. Banding the raw value put a critical
  // number in the warn colour at exactly the reading a user starts watching for.
  assert.equal(usageBand(89.6),'warn')
  assert.equal(shownUsageBand(89.6),'critical')
  assert.equal(shownUsageBand(74.4),'ok')
  assert.equal(shownUsageBand(74.5),'warn')
  assert.equal(shownUsageBand(undefined),'unknown')
})

test('usage bands escalate at the thresholds every condensed indicator shares',()=>{
  assert.equal(usageBand(0),'ok')
  assert.equal(usageBand(74.9),'ok')
  assert.equal(usageBand(75),'warn')
  assert.equal(usageBand(89.9),'warn')
  assert.equal(usageBand(90),'critical')
  assert.equal(usageBand(undefined),'unknown')
  assert.equal(usageBand(null),'unknown')
})

test('quota summaries include compact 5-hour and weekly reset countdowns',()=>{
  const now=2_000_000
  const account={quota:{status:'ready',session:{used_percent:5,resets_at:now+4*3600+3*60},weekly:{used_percent:63,resets_at:now+3*86400+3600},fable:{used_percent:30}}}
  assert.equal(formatResetRemaining(now+4*3600+3*60,now),'4h3m')
  assert.equal(formatResetRemaining(now+3*86400+3600,now),'3d1h')
  assert.equal(formatResetRemaining(now+5*3600,now),'5h')
  assert.equal(formatResetRemaining(now+7*86400,now),'7d')
  assert.equal(quotaSummary(account,now),'5% 4h3m - 63% 3d1h · 30% Fable')
})

test('every account of a provider emits the same quota cells, so the switcher reads as columns',()=>{
  const now=2_000_000
  const first={quota:{status:'ready',session:{used_percent:5,resets_at:now+4*3600+3*60},weekly:{used_percent:63,resets_at:now+3*86400+3600},fable:{used_percent:30}}}
  // Different lengths in every figure - which is the whole defect when these are joined
  // into a sentence and stacked.
  const second={quota:{status:'ready',session:{used_percent:100,resets_at:now+22*60},weekly:{used_percent:7,resets_at:now+6*86400+23*3600}}}
  assert.deepEqual(quotaRowCells(first,true,now),[
    {key:'session',percent:'5%',reset:'4h3m',qualifier:'/5h'},
    {key:'weekly',percent:'63%',reset:'3d1h',qualifier:'/7d'},
    // Fable reports no reset instant of its own; the weekly window beside it is what rolls over.
    {key:'fable',percent:'30%',reset:'',qualifier:'fable'},
  ])
  // The second account has no Fable reading at all, and still carries the column: a row
  // that omitted it would shift every column after it, which is the defect rather than a
  // smaller version of it.
  assert.deepEqual(quotaRowCells(second,true,now),[
    {key:'session',percent:'100%',reset:'22m',qualifier:'/5h'},
    {key:'weekly',percent:'7%',reset:'6d23h',qualifier:'/7d'},
    {key:'fable',percent:'—',reset:'',qualifier:'fable'},
  ])
  // A provider that never reports Fable gets two columns, not an empty third on every row.
  assert.deepEqual(quotaRowCells(second,false,now).map(cell=>cell.key),['session','weekly'])
})

test('a section carries the fable column when any of its accounts reports one',()=>{
  const withFable={quota:{status:'ready',weekly:{used_percent:9},fable:{used_percent:30}}}
  const without={quota:{status:'ready',weekly:{used_percent:9}}}
  assert.equal(hasFableWindow([without,withFable]),true)
  assert.equal(hasFableWindow([without]),false)
  assert.equal(hasFableWindow([]),false)
  // An errored poll invalidates the whole account, so it cannot be the reason a column exists.
  assert.equal(hasFableWindow([{quota:{status:'error',fable:{used_percent:30}}}]),false)
})

test('an errored poll empties every quota cell rather than showing a stale mix',()=>{
  const account={quota:{status:'error',error:'claude usage endpoint returned 500',session:{used_percent:12},weekly:{used_percent:99},fable:{used_percent:4}}}
  assert.deepEqual(quotaRowCells(account,true).map(cell=>cell.percent),['—','—','—'])
  assert.deepEqual(quotaRowCells(undefined,false).map(cell=>cell.percent),['—','—'])
})

test('only a running sign-in tightens the poll; a finished one is a result to read',()=>{
  const running={provider:'claude',state:'running',started_at:1} as const
  const failed={provider:'codex',state:'failed',started_at:1,error:'codex login timed out'} as const
  assert.equal(loginRunning({claude:running,codex:null}),true)
  // A `succeeded`/`failed` entry is an outcome sitting on screen, not something to keep
  // asking the daemon about - polling it at 3s would be a tighter cadence for less reason.
  assert.equal(loginRunning({claude:null,codex:failed}),false)
  assert.equal(loginRunning({}),false)
  assert.equal(loginRunning(undefined),false)
  assert.equal(loginRunning(null),false)
})

test('a provider with no sign-in reported reads as none rather than undefined',()=>{
  const running={provider:'claude',state:'running',started_at:1} as const
  assert.equal(loginOf({claude:running,codex:null},'claude'),running)
  assert.equal(loginOf({claude:running,codex:null},'codex'),null)
  // The map is absent entirely against a daemon older than this field.
  assert.equal(loginOf(undefined,'claude'),null)
  assert.equal(loginOf({},'pi'),null)
})

test('the sign-in tooltip names the command the daemon reported, never one compiled in here',()=>{
  // The daemon builds these from the *configured* executable, so an install that pointed
  // `harness_exe` elsewhere is described accurately rather than by the shipped default.
  const commands={claude:'D:\\tools\\claude.cmd auth login --claudeai',codex:'codex login'}
  assert.equal(loginCommand(commands,'claude'),'D:\\tools\\claude.cmd auth login --claudeai')
  assert.equal(
    signInTitle(commands,'codex'),
    'Runs codex login on the daemon host and saves the account it produces.',
  )
  // A daemon older than this field reports none. The control still says what it does; it
  // just does not name a command it cannot vouch for.
  assert.equal(loginCommand(undefined,'claude'),'')
  assert.equal(
    signInTitle(undefined,'claude'),
    "Runs claude's login on the daemon host and saves the account it produces.",
  )
})

test('account popovers escape a narrow sidebar and remain inside the viewport',()=>{
  const style=accountPopoverStyle({left:0,right:190,top:650,bottom:730},false,{width:1200,height:800})
  assert.equal(style.left,'8px')
  assert.equal(style.width,'340px')
  assert.equal(style.bottom,'154px')
  assert.equal(style.maxHeight,'638px')
})

test('a provider earns its row once a credential for it exists on this host',()=>{
  const providers=['claude','codex']
  // A fresh install: two providers in the inventory, nothing signed in to either.
  assert.deepEqual(visibleProviders({providers,accounts:[],current:{claude:{state:'signed_out'},codex:{state:'signed_out'}}}),[])
  // Adding one adds one. The other is still an absence, and still hidden.
  assert.deepEqual(visibleProviders({providers,accounts:[{provider:'claude'}],current:{claude:{state:'saved'},codex:{state:'signed_out'}}}),['claude'])
  // A login mux has not saved is still a credential on this host, and one whose
  // quota rows have something to say - including that they are unsaved.
  assert.deepEqual(visibleProviders({providers,accounts:[],current:{claude:{state:'signed_out'},codex:{state:'external'}}}),['codex'])
  // A credential that exists and cannot be read is a problem to report, not an
  // absence to hide.
  assert.deepEqual(visibleProviders({providers,accounts:[],current:{claude:{state:'unreadable'},codex:{state:'signed_out'}}}),['claude'])
  // Inventory order, not account order, so the row order never moves.
  assert.deepEqual(visibleProviders({providers,accounts:[{provider:'codex'},{provider:'claude'}],current:{}}),['claude','codex'])
  // Nothing to derive from yet is not the same as nothing to show; the caller
  // holds the invitation back until the first payload lands.
  assert.deepEqual(visibleProviders(null),[])
  assert.deepEqual(visibleProviders({}),[])
})

test('stranded sessions name the accounts a switch left behind, and only those',()=>{
  const accounts=[
    {id:'a',provider:'claude',label:'Personal'},
    {id:'b',provider:'claude',label:'Work'},
    {id:'c',provider:'codex',label:'Codex'},
  ]
  const status={
    selected:{claude:'a',codex:'c'},
    accounts,
    sessions:{by_account:{a:4,b:2,c:1},unsaved:{claude:1},unattributed:{codex:3}},
  }
  // The selected account's own sessions are not stranded; they are the point.
  const claude=strandedSessions(status,'claude')
  assert.deepEqual(claude,[{label:'Work',count:2},{label:'a login that is not saved here',count:1}])
  // A count of zero is not a row: an account nobody is running on says nothing.
  assert.deepEqual(strandedSessions(status,'codex'),[])
  // `unattributed` is deliberately not surfaced here - a session with no stamp
  // cannot be claimed for any account, including by omission.
  assert.equal(spawnedSessionCount(status.sessions,'b'),2)
  assert.equal(spawnedSessionCount(status.sessions,'nobody'),0)
  assert.equal(spawnedSessionCount(undefined,'a'),0)
  // A sentence is drawn only where the CLI keeps the login it started with, which the
  // daemon declares per provider. A CLI that follows the switch gets nothing - the
  // count on the row is the whole story - and so does a daemon predating the field.
  const codexKeeps={...status,switch_reaches_live:{claude:true,codex:false}}
  assert.deepEqual(strandedSessionRows(codexKeeps,'claude'),[])
  assert.deepEqual(strandedSessionRows({...codexKeeps,selected:{claude:'a',codex:'nobody'}},'codex'),[{label:'Codex',count:1}])
  assert.deepEqual(strandedSessionRows(status,'claude'),[])
  assert.equal(strandedSessionNotice(claude[0],'Codex'),'2 live sessions on Work. Codex reads its login at startup, so they keep spending Work until restarted.')
  assert.equal(strandedSessionNotice({label:'Work',count:1},'Codex'),'1 live session on Work. Codex reads its login at startup, so it keeps spending Work until restarted.')
  // The collapsed line carries the part that changes - the count and the login - and
  // leaves the explanation, which is the same on every switch, to the expansion.
  assert.equal(strandedSessionSummary(claude[0]),'2 live sessions still on Work')
  assert.equal(strandedSessionSummary({label:'Work',count:1}),'1 live session still on Work')
  // A dismissal names the login, not the count: one restarted session moving 17 to 16
  // is the notice already read, and the same label under another provider is not.
  assert.equal(strandedNoticeKey('codex',{label:'Work',count:17}),strandedNoticeKey('codex',{label:'Work',count:16}))
  assert.notEqual(strandedNoticeKey('codex',{label:'Work',count:1}),strandedNoticeKey('claude',{label:'Work',count:1}))
  assert.notEqual(strandedNoticeKey('codex',{label:'Work',count:1}),strandedNoticeKey('codex',{label:'Home',count:1}))
})

test('an inactive account is folded out of every list, and stays in the switcher only while sessions run on it',()=>{
  const accounts=[
    {id:'a',provider:'claude'},
    {id:'b',provider:'claude',inactive:true},
    {id:'c',provider:'codex',inactive:true},
    // A daemon predating the field reports nothing, which reads as in use.
    {id:'d',provider:'codex',inactive:null},
  ]
  assert.deepEqual(accountsInUse(accounts).map(account=>account.id),['a','d'])
  assert.deepEqual(inactiveAccounts(accounts).map(account=>account.id),['b','c'])
  // The switcher is a list of what can be chosen now, so the set-aside ones leave it...
  assert.deepEqual(switcherAccounts(accounts,null).map(account=>account.id),['a','d'])
  assert.deepEqual(switcherAccounts(accounts,{by_account:{a:2}}).map(account=>account.id),['a','d'])
  // ...except one that live sessions were spawned under: its count is the only place
  // that says a CLI is still spending it, and hiding the row would hide that.
  assert.deepEqual(switcherAccounts(accounts,{by_account:{c:1}}).map(account=>account.id),['a','c','d'])
  assert.equal(inactiveCountLabel(1),'1 inactive account')
  assert.equal(inactiveCountLabel(3),'3 inactive accounts')
})

test('a provider whose only saved accounts are inactive earns no row of its own',()=>{
  const providers=['claude','codex']
  // Set aside and signed out: nothing here is in use, so nothing is drawn for it.
  assert.deepEqual(visibleProviders({providers,accounts:[{provider:'codex',inactive:true}],current:{claude:{state:'signed_out'},codex:{state:'signed_out'}}}),[])
  // A live login is still a credential on this host, whatever the saved slots are marked.
  assert.deepEqual(visibleProviders({providers,accounts:[{provider:'codex',inactive:true}],current:{codex:{state:'external'}}}),['codex'])
  assert.deepEqual(visibleProviders({providers,accounts:[{provider:'codex',inactive:true},{provider:'codex'}],current:{}}),['codex'])
})

test('a report-only provider is drawn after the managed ones, and only while it is signed in',()=>{
  const status={providers:['claude','codex'],reported_providers:['agy']}
  assert.deepEqual(allProviders(status),['claude','codex','agy'])
  // A daemon that listed one in both would still draw it once.
  assert.deepEqual(allProviders({providers:['claude','agy'],reported_providers:['agy']}),['claude','agy'])
  assert.deepEqual(allProviders({providers:['claude']}),['claude'])
  assert.deepEqual(visibleProviders({...status,accounts:[],current:{agy:{state:'reported'}}}),['agy'])
  assert.deepEqual(visibleProviders({...status,accounts:[],current:{agy:{state:'signed_out'}}}),[])
  // A login agy stored and mux cannot read is a problem to show, not an absence to hide.
  assert.deepEqual(visibleProviders({...status,accounts:[],current:{agy:{state:'unreadable'}}}),['agy'])
  assert.equal(isReportOnly(status,'agy'),true)
  assert.equal(isReportOnly(status,'claude'),false)
  assert.equal(isReportOnly(null,'agy'),false)
})

test('extra windows group by the models they cover, shortest window first',()=>{
  const account={quota:{status:'ready',extra_windows:[
    {key:'3p-weekly',group:'Claude and GPT models',window:'weekly',window_minutes:10080,used_percent:12.4,resets_at:null},
    {key:'3p-5h',group:'Claude and GPT models',window:'5h',window_minutes:300,used_percent:40,resets_at:null},
    {key:'gemini-argon-wtu-weekly',group:'Gemini 4 Argon',window:'weekly',window_minutes:10080,used_percent:0,resets_at:null},
  ]}}
  const groups=extraWindowGroups(account)
  assert.deepEqual(groups.map(group=>group.group),['Claude and GPT models','Gemini 4 Argon'])
  assert.deepEqual(groups[0].cells.map(cell=>[cell.key,cell.percent,cell.qualifier]),[['3p-5h','40%','/5h'],['3p-weekly','12%','/7d']])
  assert.equal(groups[1].cells[0].band,'ok')
  assert.equal(extraWindowSummary(account),'Claude and GPT models 40%/5h 12%/7d · Gemini 4 Argon 0%/7d')
  // A failed poll has nothing current to show, by the same rule as the main row.
  assert.deepEqual(extraWindowGroups({quota:{...account.quota,status:'error'}}),[])
  assert.deepEqual(extraWindowGroups({quota:{status:'ready'}}),[])
  assert.deepEqual(extraWindowGroups(undefined),[])
})
