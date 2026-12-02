'use strict';
const $=id=>document.getElementById(id),token=document.querySelector('meta[name="desk-token"]').content;
let busy=false,ticket=null,snapshot=null,mt5State=null,ticketAdapter='freqtrade';
const executionLocked=()=>((document.querySelector('meta[name="desk-base"]')?.content||'').startsWith('/')&&window.niblitDemoActivationAvailable!==true);
const number=v=>typeof v==='number'?v.toLocaleString(undefined,{maximumFractionDigits:5}):'Unavailable';
async function request(path,body){const r=await fetch(((document.querySelector('meta[name="desk-base"]')?.content||'').startsWith('/')?document.querySelector('meta[name="desk-base"]').content:'')+path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json','x-desk-token':token}:{},body:body?JSON.stringify(body):undefined,signal:AbortSignal.timeout(25000)});const data=await r.json();if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:'Request failed');return data;}
function node(tag,text){const n=document.createElement(tag);n.textContent=text;return n;}
function table(target,headers,rows){target.replaceChildren();if(!rows.length){target.append(node('p','No records reported.'));return;}const t=node('table',''),head=node('tr','');headers.forEach(h=>head.append(node('th',h)));t.append(head);rows.forEach(row=>{const tr=node('tr','');row.forEach(v=>{const td=node('td','');if(v instanceof Node)td.append(v);else td.textContent=String(v??'—');tr.append(td);});t.append(tr);});target.append(t);}
function chart(candles,target='chart'){
  const environment=target==='mt5-chart'?'mt5':'freqtrade';
  const symbol=environment==='mt5'?$('mt5-symbol').value:$('pair').value;
  NiblitChart.bind(target,candles,environment,symbol,environment==='mt5'?mt5State?.account?.identity:JSON.stringify(snapshot?.configuration||{}));
}
function render(s){snapshot=s;$('entry').disabled=executionLocked()||!s.connected||s.configuration?.dry_run!==true||s.configuration?.force_entry_enable!==true||!s.market?.fresh;
if(!s.connected){$('health').textContent='Engine disconnected. No current market or account state available.';$('mode').textContent='Disconnected';$('metrics').replaceChildren();['positions','trades','tickets'].forEach(id=>$(id).replaceChildren());chart([]);$('signal').textContent='Unavailable';return;}
const c=s.configuration,m=s.market;$('mode').textContent=c.dry_run===true?'DRY-RUN · SIMULATED ORDERS':c.dry_run===false?'LIVE ACCOUNT · READ ONLY':'UNKNOWN MODE';$('health').textContent=`${c.exchange} · ${c.trading_mode} · ${c.strategy} · engine ${c.state} · checked ${new Date(s.checked_at*1000).toLocaleTimeString()}`;
const selected=$('pair').value;if(JSON.stringify([...$('pair').options].map(o=>o.value))!==JSON.stringify(s.pairs)){$('pair').replaceChildren(...s.pairs.map(p=>{const o=node('option',p);o.value=p;return o;}));if(s.pairs.includes(selected))$('pair').value=selected;}
$('metrics').replaceChildren(...[['Last completed close',number(m?.last?.close)],['Open positions',s.positions.available?s.positions.data.length:'Unavailable'],['Closed net profit',number(s.profit.data?.profit_closed_coin)],['Account total',number(s.balance.data?.total)]].map(([label,value])=>{const a=node('article','');a.className='metric';a.append(node('small',label),node('strong',value));return a;}));
$('source').textContent=m?.last?`${m.pair} · ${m.timeframe} · candle opened ${new Date(m.last.timestamp*1000).toLocaleString()} · ${m.fresh?'fresh':'STALE'} · age ${Math.round(m.age_seconds)}s after close`:'Exchange candles unavailable';chart(m?.candles||[]);$('signal').textContent=m?.signal||'Unavailable';$('capability').textContent=c.force_entry_enable===true?'Manual engine entry is enabled.':'Manual entry disabled by Freqtrade. Existing positions and signals remain inspectable.';
table($('positions'),['Pair','Trade','Stake','Open / mark','Profit','Action'],(s.positions.data||[]).map(p=>{const b=node('button','Review dry-run exit');b.disabled=executionLocked()||c.dry_run!==true;b.onclick=()=>preview({action:'exit',pair:p.pair,trade_id:p.trade_id});return[p.pair,p.trade_id,number(p.stake_amount),`${number(p.open_rate)} / ${number(p.current_rate)}`,number(p.profit_abs),b];}));
table($('trades'),['Pair','Trade','Closed','Net profit','Reason'],(s.trades.data?.trades||[]).filter(t=>!t.is_open).slice(0,20).map(t=>[t.pair,t.trade_id,t.close_date,number(t.profit_abs),t.exit_reason]));$('outcomes').textContent=`${s.recorded_outcomes} closed outcomes durably recorded. Latest 100 engine trades are synchronized when the desk refreshes.`;
table($('tickets'),['Created','State','Reference'],s.tickets.map(t=>[new Date(t.created*1000).toLocaleString(),t.state,t.id.slice(0,12)]));}
function renderMT5(s){
if(mt5State?.account?.identity!==s.account?.identity){
 $('mt5-result').textContent='';
 if(ticketAdapter==='mt5'){ticket=null;$('review').close();}
}mt5State=s;
$('mt5-check').disabled=executionLocked()||!s.connected||s.account?.mode!=='demo'||!s.quote?.fresh;
$('mt5-submit').disabled=executionLocked()||!s.connected||!s.capabilities?.order_submission||!s.quote?.fresh;
if(!s.connected){table($('mt5-history'),[],[]);$('mode').textContent='MT5 DISCONNECTED';$('health').textContent=s.error||'Desktop terminal unavailable';$('metrics').replaceChildren();$('mt5-quote').textContent='No current broker quote';$('mt5-source').textContent='';$('mt5-permissions').textContent='';chart([],'mt5-chart');table($('mt5-positions'),[],[]);return;}
const a=s.account,q=s.quote;$('mode').textContent=a.mode==='demo'?'MT5 DEMO · CORE AUTHORIZATION REQUIRED':'MT5 '+(a.environment||'unverified').toUpperCase()+' · READ ONLY';$('health').textContent=`${a.server} · ${a.currency} · leverage 1:${a.leverage} · checked ${new Date(s.checked_at*1000).toLocaleTimeString()}`;
$('metrics').replaceChildren(...[['Account balance',a.balance],['Equity',a.equity],['Free margin',a.free_margin],['Floating profit',a.profit]].map(([label,value])=>{const article=node('article','');article.className='metric';article.append(node('small',`${label} · ${a.currency}`),node('strong',number(value)));return article;}));
const selector=$('mt5-symbol');if(JSON.stringify([...selector.options].map(o=>o.value))!==JSON.stringify(s.symbols)){selector.replaceChildren(...s.symbols.map(v=>{const o=node('option',v);o.value=v;return o;}));}selector.value=s.symbol||'';
$('mt5-quote').textContent=q?.timestamp?`Bid ${number(q.bid)} · Ask ${number(q.ask)} · Spread ${number(q.spread)} · ${q.fresh?'UPDATING':'AWAITING TICK ADVANCEMENT'} · ${q.age_seconds==null?'Waiting for a second tick':Math.round(q.age_seconds)+'s since observed advancement'}`:q?.reason||'No tick received';
$('mt5-source').textContent=`${s.unavailable_symbol?'Unavailable on this account: '+s.unavailable_symbol:s.symbol||'No visible symbol'} · raw broker clock ${q?.timestamp?new Date(q.timestamp*1000).toISOString().slice(0,19).replace('T',' '):'unavailable'} (timezone unverified) · ${s.candles.length} completed candles`;
chart(s.candles,'mt5-chart');$('mt5-permissions').textContent=`Broker trading: ${a.trade_allowed?'allowed':'disabled'} · Terminal trading: ${s.terminal.trade_allowed?'allowed':'disabled'} · Python trading: ${s.terminal.python_trading_disabled?'disabled':'allowed'}. ${s.capabilities.order_submission?'Terminal permits demo submission; separate Core authorization is still required.':'Submission blocked.'}`;
$('mt5-orders').textContent=`${s.positions.length} open positions · ${s.pending_order_count} pending orders`;
table($('mt5-positions'),['Symbol','Ticket','Side','Lots','Entry / current','Profit','Action'],s.positions.map(p=>{const close=node('button','Review demo exit');close.disabled=executionLocked()||!s.capabilities.order_submission||p.magic!==29102026;close.onclick=()=>previewMT5('close',p);return[p.symbol,p.ticket,p.type===0?'Buy':'Sell',number(p.volume),`${number(p.price_open)} / ${number(p.price_current)}`,number(p.profit),close];}));
table($('mt5-history'),['Created','State','Reference','Broker result'],(s.order_history||[]).map(r=>[new Date(r.created*1000).toLocaleString(),r.state,r.id.slice(0,12),r.result||'Awaiting confirmation']));
}
async function refresh(){if(document.body.hasAttribute('data-remote-observation')){if(!document.body.dataset.brokerView)$('mode').textContent='Remote broker · waiting for Core';return;}if(busy)return;busy=true;const env=$('environment').value;if(env==='exness_demo'){$('mode').textContent='REMOTE MT5 DEMO · Core review only';$('health').textContent='Remote broker state comes from the verified Core demo gateway; no local MT5 or Freqtrade snapshot is requested.';busy=false;return;}try{const isMT5=env==='mt5';const path=isMT5?'/api/mt5/snapshot'+($('mt5-symbol').value?'?symbol='+encodeURIComponent($('mt5-symbol').value):''):'/api/snapshot'+($('pair').value?'?pair='+encodeURIComponent($('pair').value):'');const data=await request(path);if(env!==$('environment').value)return;isMT5?renderMT5(data):render(data);$('error').textContent='';}catch(e){if(env===$('environment').value){$('error').textContent=e.message;env==='mt5'?renderMT5({connected:false}):render({connected:false});}}finally{busy=false;if(env!==$('environment').value)void refresh();}}
async function preview(intent){try{const p=await request('/api/preview',intent);ticket=p.ticket;ticketAdapter='freqtrade';$('confirm').textContent='Submit Freqtrade dry-run order';$('review-text').textContent=JSON.stringify({mode:'DRY-RUN',exchange:p.identity.exchange,strategy:p.identity.strategy,...p.intent},null,2);$('review').showModal();}catch(e){$('error').textContent=e.message;}}
$('entry').onclick=()=>preview({action:'enter_long',pair:$('pair').value,stake:Number($('stake').value)});$('cancel').onclick=()=>{$('review').close();ticket=null;};$('confirm').onclick=async()=>{if(!ticket)return;const key=ticket,adapter=ticketAdapter;ticket=null;$('confirm').disabled=true;try{const result=await request(adapter==='mt5'?'/api/mt5/confirm':'/api/confirm',{ticket:key,acknowledgement:adapter==='mt5'?'CONFIRM_MT5_DEMO_ORDER':'CONFIRM_SIMULATED_ORDER'});$('review').close();await refresh();$('error').textContent=`${adapter} order ${result.state}. Inspect positions and activity before another order.`;}catch(e){$('error').textContent=e.message;$('review').close();}finally{$('confirm').disabled=false;}};
$('reconcile').onclick=async()=>{try{const r=await request('/api/reconcile',{});await refresh();$('error').textContent=`${r.resolved} deliveries reconciled. ${r.notice}`;}catch(e){$('error').textContent=e.message;}};
$('environment').onchange=()=>{const env=$('environment').value;const mt5=env==='mt5';$('mt5-workspace').hidden=!mt5;$('freqtrade-workspace').hidden=env!=='freqtrade';$('metrics').replaceChildren();$('health').textContent='Connecting to selected environment…';$('error').textContent='';$('mt5-check').disabled=true;$('review').close();ticket=null;void refresh();};
$('mt5-symbol').onchange=()=>{$('mt5-result').textContent='';$('mt5-check').disabled=true;void refresh();};
$('mt5-check').onclick=async()=>{if(!mt5State?.account)return;const identity=mt5State.account.identity;const button=$('mt5-check');button.disabled=true;try{const result=await request('/api/mt5/check-order',{symbol:$('mt5-symbol').value,side:$('mt5-side').value,volume:Number($('mt5-volume').value),account_identity:identity});$('mt5-result').textContent=`${result.accepted?'PREFLIGHT PASSED':'PREFLIGHT REJECTED'} · ${result.symbol} ${result.side} ${result.volume} lots\n${result.comment} (code ${result.retcode})\nMargin: ${number(result.margin)} · Free margin: ${number(result.free_margin)}\nNo order submitted.`;}catch(e){$('mt5-result').textContent=e.message;}finally{button.disabled=false;}};
async function previewMT5(action='open',position=null){if(!mt5State?.account)return;try{const p=await request('/api/mt5/preview',{symbol:position?.symbol||$('mt5-symbol').value,side:$('mt5-side').value,volume:position?.volume||Number($('mt5-volume').value),account_identity:mt5State.account.identity,action,position_ticket:position?.ticket||null});ticket=p.ticket;ticketAdapter='mt5';$('confirm').textContent='Submit MT5 demo order';$('review-text').textContent=JSON.stringify(p.review,null,2);$('review').showModal();}catch(e){$('error').textContent=e.message;}}
$('mt5-submit').onclick=()=>previewMT5();$('mt5-reconcile').onclick=async()=>{try{const r=await request('/api/mt5/reconcile',{});await refresh();$('error').textContent=`${r.resolved} MT5 deliveries reconciled. ${r.notice}`;}catch(e){$('error').textContent=e.message;}};
$('refresh').onclick=refresh;$('pair').onchange=refresh;setInterval(()=>{if($('poll').checked&&!document.hidden&&!$('review').open)void refresh();},15000);void refresh();

async function refreshDemo(){try{const s=await request('/api/demo/status');$('auto-status').textContent=`Research observer · ${s.execution_active?'TRADING':s.running?'OBSERVING':'STOPPED'} · ${s.session?.entries||0} entries · ${s.error||s.risk_policy}`;$('auto-start').disabled=s.execution_active||$('environment').value!=='mt5';$('auto-observe').disabled=s.running;$('auto-stop').disabled=false;
renderManager(s);renderResearch(s);
table($('auto-decisions'),['Time','Action / status','Reason and evidence'],s.decisions.map(d=>[new Date(d.at*1000).toLocaleTimeString(),d.blocked||d.action||d.type,JSON.stringify({reason:d.reason,rule:d.rule,hypothesis:d.hypothesis,profitability:d.profitability,risk_reward:d.risk_reward,values:d.evidence,risk:d.risk_budget,context:d.research_context,exit:d.exit_report,result:d.result,message:d.message})]));
table($('auto-outcomes'),['Strategy','Symbol','Net after costs','Currency'],s.outcomes.map(o=>[o.strategy,o.symbol,number(o.net),o.currency]));
table($('auto-performance'),['Strategy / symbol','Closed trades','Net','Mean net','Win rate'],s.performance.map(p=>[`${p.strategy} / ${p.symbol} (${p.currency})`,p.closed_trades,number(p.net),number(p.mean_net),`${(p.win_rate*100).toFixed(1)}% · descriptive demo sample`]));
table($('auto-lessons'),['Topic','Mechanism','Uncertainty'],s.market_lessons.map(l=>[l.topic,l.mechanism,l.uncertainty]));}catch(e){$('auto-status').textContent=e.message;}}
$('auto-start').onclick=async()=>{try{if($('environment').value!=='mt5')throw Error('Select MT5 first');await request('/api/demo/start',{symbol:$('mt5-symbol').value,strategy:$('auto-strategy').value,minutes:Number($('auto-minutes').value),max_entries:Number($('auto-entries').value),acknowledgement:'START_BOUNDED_MT5_DEMO'});await refreshDemo();}catch(e){$('auto-status').textContent=e.message;}};
$('auto-stop').onclick=async()=>{try{const s=await request('/api/demo/stop',{});$('auto-status').textContent=s.notice;}catch(e){$('auto-status').textContent=e.message;}};
setInterval(()=>void refreshDemo(),15000);void refreshDemo();
function renderEvents(s){$('events-health').textContent=`${s.health.state} · ${s.scope}`;table($('events-list'),['Published','Source headline','Available locally'],s.events.map(e=>{const a=node('a',e.title);a.href=e.url;a.target='_blank';a.rel='noopener noreferrer';return[new Date(e.published_at*1000).toLocaleString(),a,new Date(e.available_at*1000).toLocaleString()];}));}
$('events-refresh').onclick=async()=>{try{renderEvents(await request('/api/demo/events/refresh',{}));}catch(e){$('events-health').textContent=e.message;}};
request('/api/demo/events').then(renderEvents).catch(e=>{$('events-health').textContent=e.message;});


function renderManager(s){const choices={auto:'Manager · compare all strategies',...s.strategies},select=$('auto-strategy');if(JSON.stringify([...select.options].map(o=>o.value))!==JSON.stringify(Object.keys(choices))){const current=select.value;select.replaceChildren(...Object.entries(choices).map(([k,v])=>{const o=node('option',v);o.value=k;return o;}));select.value=current in choices?current:'auto';}const m=s.manager;$('manager-reason').textContent=m?`${m.selection_reason} Latest scan: ${new Date(m.checked_at*1000).toLocaleTimeString()}`:'Start observation to compare strategies.';
table($('manager-candidates'),['Strategy','Direction','Conditions'],(m?.candidates||[]).map(c=>[c.strategy,c.side,c.rule+' '+JSON.stringify(c.conditions||{})]));
table($('manager-risk'),['Risk check','Status'],Object.entries(m?.risk_checks||{}));
const list=$('opportunities');list.replaceChildren();for(const o of s.opportunities){const card=node('article','');card.append(node('h4',`Demo setup: ${o.symbol} ${o.side} · ${o.strategy}`),node('p',o.reason),node('p',o.notice));const b=node('button','Review session request');b.onclick=()=>reviewOpportunity(o);card.append(b);list.append(card);
const key='niblit-alert:'+o.id;let seen=false;try{seen=sessionStorage.getItem(key)==='1';sessionStorage.setItem(key,'1');}catch(e){seen=true;}
if(!seen&&'Notification' in window&&Notification.permission==='granted'){const n=new Notification('Niblit: qualifying demo setup',{body:`${o.symbol} ${o.side} · ${o.strategy}. Review whether to start a session. Profitability unproven.`,tag:key});n.onclick=()=>{window.focus();reviewOpportunity(o);n.close();};}}
if(!s.opportunities.length)list.append(node('p','No currently actionable setup request. Observation never starts trading by itself.'));}
$('notify-enable').onclick=async()=>{if(!('Notification' in window)){$('notify-status').textContent='Desktop notifications are unavailable in this browser; in-page alerts remain available.';return;}try{const p=await Notification.requestPermission();$('notify-status').textContent=p==='granted'?'Desktop alerts enabled while this page remains open.':'Desktop alerts are not enabled; in-page alerts remain available.';}catch(e){$('notify-status').textContent='Use the in-page alerts in this browser.';}};
$('auto-observe').onclick=async()=>{try{await request('/api/demo/observe',{symbol:$('mt5-symbol').value,strategy:'auto',minutes:1,max_entries:1,acknowledgement:'START_BOUNDED_MT5_DEMO'});await refreshDemo();}catch(e){$('auto-status').textContent=e.message;}};
let opportunityReview=null;
const opportunityDialog=document.createElement('dialog');const opportunityText=node('pre','');const approve=node('button','Start bounded demo session');const decline=node('button','Not now');opportunityDialog.append(node('h2','Start a demo session?'),opportunityText,decline,approve);document.body.append(opportunityDialog);
function reviewOpportunity(o){opportunityReview=o;opportunityText.textContent=JSON.stringify({symbol:o.symbol,strategy:o.strategy,direction:o.side,preflight:o.review,expires:new Date(o.expires_at*1000).toLocaleTimeString(),session_minutes:Number($('auto-minutes').value),maximum_entries:Number($('auto-entries').value),policy:'Manager may select another qualifying strategy on later candles. All execution risk checks repeat.'},null,2);approve.disabled=Date.now()/1000>=o.expires_at;if(!opportunityDialog.open)opportunityDialog.showModal();}
decline.onclick=()=>{opportunityReview=null;opportunityDialog.close();};approve.onclick=async()=>{const o=opportunityReview;if(!o)return;approve.disabled=true;try{await request('/api/demo/start',{symbol:o.symbol,strategy:'auto',minutes:Number($('auto-minutes').value),max_entries:Number($('auto-entries').value),opportunity_id:o.id,acknowledgement:'START_BOUNDED_MT5_DEMO'});opportunityDialog.close();opportunityReview=null;await refreshDemo();}catch(e){opportunityText.textContent=e.message;}};

function renderResearch(s){const r=s.research;renderOnline(r?.online_comparer);$('research-state').textContent=r?`${r.state} · ${r.method||r.reason} ${r.limits}`:'Research awaits a fresh market observation.';
table($('forecast-outcomes'),['Symbol','Predicted return','Actual next return','Absolute error','Direction'],(s.forecast_outcomes||[]).map(o=>[o.symbol,number(o.predicted_return),number(o.realized_return),number(o.absolute_error),o.direction_correct?'Matched':'Missed']));
table($('research-forecast'),['Measurement','Value'],Object.entries(r?.forecast||{}).map(([k,v])=>[k,typeof v==='number'?number(v):String(v)]));
table($('research-proposals'),['Rule','Why / how','Training','Holdout','Status'],(r?.proposals||[]).map(p=>[JSON.stringify(p.rule),p.hypothesis+' '+p.how_created,JSON.stringify(p.training),JSON.stringify(p.holdout),(p.selected_on_training_only?'Selected on training prefix. ':'')+p.assessment]));
if(r?.cost_assumption)$('research-state').textContent+=` Cost proxy: observed spread + ${r.cost_assumption.round_trip_slippage_fraction} round-trip slippage; commission unknown. No execution eligibility.`;}

let ftResearchBusy=false;
async function refreshFTResearch(){if(ftResearchBusy)return;const pair=$('pair').value;if(!pair){$('ft-research-status').textContent='Select Freqtrade and a market pair first.';return;}ftResearchBusy=true;try{const s=await request('/api/freqtrade/research?pair='+encodeURIComponent(pair)),r=s.research;renderOnline(r?.online_comparer);$('ft-research-status').textContent=`${pair} · native strategy ${s.native_engine_strategy} · research ${r.state}. ${s.notice} ${r.spread_assumption||''} Installed strategy: ${s.native_analysis?.state||'unavailable'} / ${s.native_analysis?.signal||'ABSTAIN'}. Separate analysis evidence; no execution permission.`;
table($('ft-research-conditions'),['Strategy','Direction','Conditions'],s.manager.candidates.map(c=>[c.strategy,c.side,c.rule+' '+JSON.stringify(c.conditions||{})]));
table($('ft-research-forecast'),['Measurement','Value'],Object.entries(r.forecast||{}));
table($('ft-research-proposals'),['Rule','Training','Holdout','Why / how'],(r.proposals||[]).map(p=>[JSON.stringify(p.rule),JSON.stringify(p.training),JSON.stringify(p.holdout),p.hypothesis+' '+p.how_created+' '+p.assessment]));}catch(e){$('ft-research-status').textContent=e.message;}finally{ftResearchBusy=false;}}
$('ft-research-refresh').onclick=refreshFTResearch;setInterval(()=>{if(!document.hidden&&$('environment').value==='freqtrade')void refreshFTResearch();},30000);

function renderOnline(r){if(!r)return;$('online-state').textContent=`${r.state} · ${r.settled??0} settled forecasts · ${r.manager?.reason||r.limits||''}`;$('online-report').textContent=JSON.stringify(r,null,2);}

function renderLiveExecution(st){
 const statusEl=$('desk-live-execution-status'),reasonEl=$('desk-live-kill-reason'),badge=$('live-kill-badge'),detail=$('live-execution-detail');
 if(!statusEl||!badge||!detail)return;
 const tripped=Boolean(st?.kill_switch_tripped),ready=Boolean(st?.ready_for_live),enabled=Boolean(st?.live_enabled);
 statusEl.textContent=tripped?'KILL SWITCH TRIPPED':ready?'LIVE READY':enabled?'GATED / NOT READY':'LIVE DISABLED';
 if(reasonEl)reasonEl.textContent=tripped?(st.kill_switch_reason||'Active trip'):(st?.circuit_breaker_open?'Circuit breaker open':'Kill switch clear');
 badge.textContent=tripped?'Kill switch: TRIPPED':'Kill switch: CLEAR';
 badge.classList.toggle('active',!tripped&&enabled);
 badge.classList.toggle('tripped',tripped);
 detail.textContent=`enabled=${enabled} · transport=${Boolean(st?.transport_wired)} · binding=${Boolean(st?.binding_configured)} · unresolved=${st?.unresolved_tickets??0} · failures=${st?.consecutive_failures??0}`;
 if($('live-kill-trip'))$('live-kill-trip').disabled=tripped;
 if($('live-kill-clear'))$('live-kill-clear').disabled=!tripped;
}
let liveStatusBusy=false;
async function refreshLiveExecution(){
 if(liveStatusBusy)return;
 liveStatusBusy=true;
 try{renderLiveExecution(await request('/api/mt5/live/status'));}
 catch(e){if($('desk-live-execution-status'))$('desk-live-execution-status').textContent='Status error';if($('live-execution-detail'))$('live-execution-detail').textContent=e.message;}
 finally{liveStatusBusy=false;}
}
if($('live-kill-trip'))$('live-kill-trip').onclick=async()=>{
 try{const r=await request('/api/mt5/live/kill-switch/trip',{reason:($('live-kill-reason')?.value||'Manual trading desk kill-switch trip').trim()||'Manual trading desk kill-switch trip'});renderLiveExecution(r.status||await request('/api/mt5/live/status'));}
 catch(e){if($('live-execution-detail'))$('live-execution-detail').textContent=e.message;}
};
if($('live-kill-clear'))$('live-kill-clear').onclick=async()=>{
 try{const r=await request('/api/mt5/live/kill-switch/clear',{});renderLiveExecution(r.status||await request('/api/mt5/live/status'));}
 catch(e){if($('live-execution-detail'))$('live-execution-detail').textContent=e.message;}
};
setInterval(()=>{if(!document.hidden)void refreshLiveExecution();},15000);void refreshLiveExecution();

let positionIntelligenceBusy=false;
async function refreshPositionIntelligence(){
 if(positionIntelligenceBusy)return;
 positionIntelligenceBusy=true;
 try{
  const s=await request('/api/freqtrade/positions');
  $('position-intelligence-state').textContent=`${s.state} - observed ${s.checked_at?new Date(s.checked_at*1000).toLocaleString():'not yet'}; analysis only.`;
  table($('position-intelligence'),['Position','Direction','Recorded entry','Recorded amount','Candle mark estimate','Gross P&L estimate (USDT)','Reconciliation','Assessment','Recorded entry thesis'],(s.positions||[]).map(p=>[`${p.recorded.trade_id}: ${p.recorded.pair}`,p.recorded.is_short?'SHORT':'LONG',p.recorded.open_rate,p.recorded.amount,p.estimated?.mark??'unavailable',p.estimated?.unrealized_gross_usdt??'unavailable',p.verified?.state||'unverified',`${p.assessment}: ${p.reason||p.error_type||''}`,`${p.entry_thesis?.state||'unavailable'}: ${p.entry_thesis?.recommendation||'ABSTAIN'} - ${p.entry_thesis?.reason||'No thesis evidence'}${p.entry_thesis?.quote?` | Public bid ${p.entry_thesis.quote.bid} / ask ${p.entry_thesis.quote.ask} at ${new Date(p.entry_thesis.quote.timestamp*1000).toLocaleString()}`:''}`]));
 }catch(e){$('position-intelligence-state').textContent=e.message;}
 finally{positionIntelligenceBusy=false;}
}
setInterval(()=>{if(!document.hidden&&$('environment').value==='freqtrade')void refreshPositionIntelligence();},30000);
