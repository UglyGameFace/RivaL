/* Exercise the actual receiver, including real RSA signature verification. */
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {webcrypto}=require('node:crypto');
const source=fs.readFileSync(path.join(__dirname,'..','web/evidence-board/collector.js'),'utf8');

async function main(){
 const keys=await webcrypto.subtle.generateKey({name:'RSASSA-PKCS1-v1_5',
  modulusLength:2048,publicExponent:new Uint8Array([1,0,1]),hash:'SHA-256'},true,['sign','verify']);
 const jwk={...await webcrypto.subtle.exportKey('jwk',keys.publicKey),kid:'fixture',use:'sig'};
 const cx={Request,Response,URL,Date,TextDecoder,TextEncoder,Uint8Array,atob,crypto:webcrypto,
  fetch:async url=>{
   assert.equal(url,'https://token.actions.githubusercontent.com/.well-known/jwks');
   return Response.json({keys:[jwk]});
  }};
 vm.createContext(cx);
 vm.runInContext(source
  .replace('export class AlertThrottleDO','globalThis.AlertThrottleDO = class AlertThrottleDO')
  .replace('export class BoardLiveDO','globalThis.BoardLiveDO = class BoardLiveDO')
  .replace('export default {','globalThis.worker = {'),cx);
 const now=new Date().toISOString(),epoch=Math.floor(Date.now()/1000);
 const claims={iss:'https://token.actions.githubusercontent.com',
  aud:'https://rival-evidence-collector.staytrippynlw.workers.dev',repository:'UglyGameFace/RivaL',
  ref:'refs/heads/main',workflow_ref:'UglyGameFace/RivaL/.github/workflows/evidence-board-receipt.yml@refs/heads/main',
  event_name:'schedule',iat:epoch,exp:epoch+600,run_id:'123456789'};
 const sign=async c=>{
  const encode=x=>Buffer.from(JSON.stringify(x)).toString('base64url');
  const message=encode({alg:'RS256',kid:'fixture'})+'.'+encode(c);
  const signature=await webcrypto.subtle.sign('RSASSA-PKCS1-v1_5',keys.privateKey,new TextEncoder().encode(message));
  return message+'.'+Buffer.from(signature).toString('base64url');
 };
 const base=Date.now();
 const issued=new Date(base-120000).toISOString();
 const target=new Date(base+180000).toISOString();
 const opened=new Date(base-120000).toISOString();
 const oldTarget=new Date(base-120000).toISOString();
 const oldOpened=new Date(base-420000).toISOString();
 const olderIssue=new Date(base-300000).toISOString();
 const payload={schema_version:1,captured_at:now,
  collection:{event:'schedule',run_id:'123456789',run_attempt:1,
   attempted_at:new Date(Date.now()-60000).toISOString(),coalesced:false,
   run_url:'PRIVATE'},
  sources:{
   discloud_forecast:{status:'stale',reason:'stale_or_clock_invalid',checked_at:now,freshness_seconds:900},
   discloud_learning:{status:'ok',reason:null,checked_at:now,freshness_seconds:900},
   postgres:{status:'ok',reason:null,checked_at:now,freshness_seconds:3600},
   drive:{status:'failed_read',reason:'incomplete_listing',checked_at:now,freshness_seconds:86400},
   github:{status:'not_configured',reason:'credentials_not_configured',checked_at:now,freshness_seconds:3600},
   performance:{status:'measured_zero',reason:'no_pairs_measured',checked_at:now,freshness_seconds:3600},
   attacker_source:{status:'ok',reason:'PRIVATE',checked_at:now},
   bad_reason:{status:'ok',reason:'DROP TABLE',checked_at:now}},
  host:{
  recent_forward_calls:{status:'observed',captured_at:now,window_hours:6,not_trading_calls:true,
   rows:[{asset:'BTC',horizon:5,venue:'okx',quote:'USDT',issued_at:issued,
    target_opened_at:opened,target_close_at:target,settled_at:null,
    probability_up:0.62,baseline_up:0.52,direction:'UP',status:'open',outcome_up:null,
    line_price:97123.45,settled_price:97400.10,
    lead_seconds:300,model_version:'prospective-logistic-persistent-v3',
    raw_contract:'PRIVATE',weights_sha256:'PRIVATE',discord_user_id:'PRIVATE'},
    {asset:'SOL',horizon:5,venue:'okx',quote:'USDT',issued_at:olderIssue,
     target_opened_at:oldOpened,target_close_at:oldTarget,settled_at:null,
     probability_up:0.51,baseline_up:0.49,direction:'UP',status:'ungraded',outcome_up:null,
     line_price:214.35,settled_price:213.90,
     lead_seconds:180,contract:'PRIVATE',weights_sha256:'PRIVATE'},
    {asset:'ETH',horizon:5,venue:'bad/PRIVATE',quote:'USD',issued_at:issued,target_close_at:target,
     probability_up:0.6,baseline_up:0.5,direction:'UP',status:'open',outcome_up:null,lead_seconds:300}]},
  xmarket_stage:'waiting_for_completed_day_export',
  xmarket_scope_progress:[
   {asset:'BTC',horizon:15,status:'shadow_issuing',stored_artifacts:2,
    shadow_rows_24h:99,latest_shadow_at:now,latest_imported_at:now,
    fresh_native_sources:2,missing_native_sources:[],stale_native_sources:[],
    model_weights:'PRIVATE',guild_id:'PRIVATE'},
   {asset:'ETH',horizon:60,status:'waiting_for_fit',stored_artifacts:0,
    shadow_rows_24h:0,latest_shadow_at:null,latest_imported_at:null,
    fresh_native_sources:1,missing_native_sources:['kalshi','PRIVATE'],
    stale_native_sources:['polymarket'],private_funding_key:'PRIVATE'},
   {asset:'DOGE',horizon:5,status:'shadow_issuing',model_weights:'PRIVATE'}
  ],
  live_call_delivery:{status:'recorded',active_channels:0,
   recent_accepted_delivery_rows:0,advance_model:'advance-candle-logistic-lead5-v1',
   guild_id:'PRIVATE'},
  kucoin_gap_recovery:{status:'recorded',assets_observed:1,
   queued_exact_gaps_14d:2,due_exact_gaps_14d:1,
   attempted_exact_gaps_14d:1,bulk_upstream_empty_assets:1,contract:'PRIVATE'},
  pending_backlog:{status:'recorded',pending_paths_14d:240,
   due_pending_paths_14d:40,unique_due_targets_14d:20,contract:'PRIVATE'},
  cycle_diagnostics:{status:'recorded',cycles_24h:288,
   mean_selected_streams_24h:33.6,latest_selected_streams:34,
   mean_target_expired_24h:0.5,latest_target_expired:0,
   mean_duplicate_forecasts_24h:1,latest_duplicate_forecasts:0,
   mean_insufficient_training_24h:1.5,latest_insufficient_training:3,
   mean_stale_last_candle_24h:0.5,latest_stale_last_candle:0,
   mean_short_history_24h:1,latest_short_history:2,
   latest_issued_forecasts:96,contract:'PRIVATE'},
  xmarket_exports:{recent_completed_days_pending:4,eligible_before:now,
   published:[{asset:'BTC',exported_days:1,latest_exported_day:'2026-11-12',drive_file_id:'PRIVATE'}],
   pending_by_asset:[{asset:'ETH',days:1}],password:'PRIVATE'}},
  drive:{reports:[{asset:'BTC',horizon:5,reason:'insufficient_exact_pairs',
   family:'xmarket_v1',model_version:'xmarket-offline-v1',status:'blocked'},
   {asset:'ETH',horizon:15,status:'fitted',
    family:'xmarket_v1',model_version:'xmarket-offline-v1'}]},
  performance:{status:'observed',captured_at:now,sampling_policy:'per-asset-horizon-close-v3',
   scopes:[{asset:'BTC',horizon:5,model_version:'prospective-logistic-persistent-v3',
    paired_outcomes:100,model_brier:.2,baseline_brier:.3,unique_target_windows:20,venue_count:5,
    within_target_candle_pairs:100,minimum_lead_seconds:180,outcome_clock:'target_5m_candle_close'}]}};
 const records=new Map();
 let putCount=0;
 const env={EVIDENCE_KV:{get:async key=>records.has(key)?JSON.parse(records.get(key)):null,
  put:async(key,value)=>{putCount++;records.set(key,value);}}};
 const make=(token,body=payload)=>new Request(claims.aud+'/ingest',{method:'POST',
  headers:token?{Authorization:'Bearer '+token}:{},body:JSON.stringify(body)});
 assert.equal((await cx.worker.fetch(make(null),env)).status,401);
 assert.equal((await cx.worker.fetch(make(await sign({...claims,ref:'refs/heads/other'})),env)).status,403);
 const valid=await sign(claims);
 const trustedRelease=await cx.verifyGithubOIDC(await sign({
  ...claims,event_name:'workflow_run',run_id:'123456790'}));
 assert.equal(trustedRelease.runId,'123456790',
  'Trusted main post-release publisher should be eligible for signed receipt');
 await assert.rejects(cx.verifyGithubOIDC(await sign({
  ...claims,event_name:'pull_request',run_id:'123456791'})),/claim_mismatch/,
  'Untrusted PR event must not bypass signed collector');

 const parts=valid.split('.');
 const corrupted=Buffer.from(parts[2],'base64url');corrupted[0]^=1;parts[2]=corrupted.toString('base64url');
 assert.equal((await cx.worker.fetch(make(parts.join('.')),env)).status,403);
 assert.equal(records.size,0,'Unverified callers must never change receipts');
 payload.live_grading={schema:'rival-live-grading-v1',computed_at:now,status:'observed',
  tests:[{id:'fair_value_polymarket',kind:'fair_value',status:'ACCRUAL',
   floors:{evaluated_windows:{have:100,need:2500}},
   legs:{paired_brier_frozen:{value:-0.00283,bar:-0.005,first:-0.000456,
    second:0.000321,ci95:{lower:-0.004912,upper:-0.000011,days:6},passing_now:false}},
   calls:{n:100,mean_net:-0.022345,win_rate:0.5432},
   per_asset:{BTC:{delta_brier:-0.00283,delta_log_loss:0.000123,
    mean_net:-0.022345,call_mean_net:-0.012345,wins:37,net_sum:-2.234501}},
   day_block_interval:{lower:-0.02,upper:0.01,days:6}}],
  live_model:{baseline_kind:'smoothed_historical_up_rate',
   last_7d:{settled:500,unique_target_windows:59,delta_log_loss:-0.000123,
    delta_log_loss_ci95:{lower:-0.002321,upper:0.000123,days:7},
    delta_brier:-0.00283,accuracy:0.5034,baseline_accuracy:0.5123,days:7}}};
 const putsBeforeIngest=putCount;
 assert.equal((await cx.worker.fetch(make(valid),env)).status,202);
 assert.equal(putCount-putsBeforeIngest,3,
  'one accepted receipt costs 3 KV writes (latest, metrics-series, bookkeeping) plus a 4th (github-snapshot) when the receipt carries a github section — the free tier allows 1,000/day');
 const receipt=JSON.parse(records.get('latest'));
 const grading=receipt.live_grading;
 assert.equal(grading.tests[0].legs.paired_brier_frozen.value,-0.00283);
 assert.equal(grading.tests[0].legs.paired_brier_frozen.bar,-0.005);
 assert.equal(grading.tests[0].legs.paired_brier_frozen.first,-0.000456);
 assert.equal(grading.tests[0].legs.paired_brier_frozen.second,0.000321);
 assert.equal(grading.tests[0].legs.paired_brier_frozen.ci95.upper,-0.000011);
 assert.equal(grading.tests[0].calls.mean_net,-0.022345);
 assert.equal(grading.tests[0].per_asset.BTC.delta_log_loss,0.000123);
 assert.equal(grading.tests[0].per_asset.BTC.mean_net,-0.022345);
 // Per-scope win counts and net sums (the trigger-challenger fold's
 // fields) survive the same cleaning, additive over the older shape.
 assert.equal(grading.tests[0].per_asset.BTC.wins,37);
 assert.equal(grading.tests[0].per_asset.BTC.net_sum,-2.234501);
 assert.equal(grading.tests[0].day_block_interval.lower,-0.02);
 assert.equal(grading.live_model.last_7d.accuracy,0.5034);
 assert.equal(grading.live_model.last_7d.baseline_accuracy,0.5123);
 assert.equal(grading.live_model.last_7d.unique_target_windows,59);
 assert.equal(grading.live_model.baseline_kind,'smoothed_historical_up_rate');
 // Signed metrics remain bounded; probability/count contracts stay
 // nonnegative. Unknown or invalid measurements never become zero.
 const invalidGrade=cx.cleanLiveGrading({tests:[{calls:{n:-1,win_rate:-0.1,
  mean_net:Infinity},legs:{bad:{value:NaN,bar:'-0.005',first:-1000001}}}],
  live_model:{last_7d:{accuracy:1.01,baseline_accuracy:'0.5',settled:-1,
   unique_target_windows:-1}}});
 assert.equal(invalidGrade.tests[0].calls.n,null);
 assert.equal(invalidGrade.tests[0].calls.win_rate,null);
 assert.equal(invalidGrade.tests[0].calls.mean_net,null);
 assert.equal(invalidGrade.tests[0].legs.bad.value,null);
 assert.equal(invalidGrade.tests[0].legs.bad.bar,null);
 assert.equal(invalidGrade.tests[0].legs.bad.first,null);
 assert.equal(invalidGrade.live_model.last_7d.accuracy,null);
 assert.equal(invalidGrade.live_model.last_7d.baseline_accuracy,null);
 assert.equal(invalidGrade.live_model.last_7d.unique_target_windows,null);
 // Finished tests and killed candidates publish in their own records,
 // cleaned with the same contracts as the active lists (waste-stop
 // B1/B2); the live model carries its baseline role (A1 relabel).
 const archiveGrade=cx.cleanLiveGrading({
  tests:[{id:'convergence',status:'ACCRUAL'}],
  completed_tests:[{id:'fair_value_polymarket',status:'EVALUATED',
   verdict:'KILL',calls:{n:5549,mean_net:-0.0131,win_rate:0.44}}],
  live_model:{role:'baseline',qualified:false},
  candidates:{counts:{total:34,passed:0,killed:18,not_measurable:15,
   data_blocked:1,evaluated:18},
   candidates:[{id:'cand-live',verdict:null,graded_rows:120}],
   stopped_candidates:[{id:'cand-dead',verdict:'KILL',graded_rows:2100}]}});
 assert.equal(archiveGrade.tests.length,1);
 assert.equal(archiveGrade.tests[0].id,'convergence');
 assert.equal(archiveGrade.completed_tests.length,1);
 assert.equal(archiveGrade.completed_tests[0].id,'fair_value_polymarket');
 assert.equal(archiveGrade.completed_tests[0].verdict,'KILL');
 assert.equal(archiveGrade.completed_tests[0].calls.mean_net,-0.0131);
 assert.equal(archiveGrade.live_model.role,'baseline');
 assert.equal(archiveGrade.live_model.qualified,false);
 assert.equal(archiveGrade.candidates.candidates.length,1);
 assert.equal(archiveGrade.candidates.candidates[0].id,'cand-live');
 assert.equal(archiveGrade.candidates.stopped_candidates.length,1);
 assert.equal(archiveGrade.candidates.stopped_candidates[0].id,'cand-dead');
 // Calls feed rows ride the late-window test block under their own
 // allowlist: known fields pass, unknown/invalid values null out,
 // junk rows drop, and the list is capped at 25.
 const callsGrade=cx.cleanLiveGrading({tests:[{id:'late_window',kind:'late_window',
  recent_calls:[
   {call_id:'btc-updown-15m-1796128200',asset:'BTC',venue:'polymarket',
    window_open:'2026-12-01T12:30:00+00:00',window_close:'2026-12-01T12:45:00+00:00',
    call_at:'2026-12-01T12:44:00+00:00',direction:'up',entry_price:0.92,
    target_line:61154.52,status:'graded',outcome:'up',won:true,net_per_call:0.0763,
    evil:'drop-me'},
   {call_id:'x',direction:'sideways',entry_price:1.5,target_line:'high',
    status:'weird',outcome:'flat',won:'yes',net_per_call:NaN},
   'not-a-row']}]});
 const feed=callsGrade.tests[0].recent_calls;
 assert.equal(feed.length,2);
 assert.equal(feed[0].target_line,61154.52);
 assert.equal(feed[0].entry_price,0.92);
 assert.equal(feed[0].window_open,'2026-12-01T12:30:00.000Z');
 assert.equal(feed[0].won,true);
 assert.equal(feed[0].net_per_call,0.0763);
 assert.equal(feed[0].evil,undefined);
 assert.equal(feed[1].direction,null);
 assert.equal(feed[1].entry_price,null);
 assert.equal(feed[1].target_line,null);
 assert.equal(feed[1].status,null);
 assert.equal(feed[1].outcome,null);
 assert.equal(feed[1].won,null);
 assert.equal(feed[1].net_per_call,null);
 const manyCalls=cx.cleanLiveGrading({tests:[{id:'late_window',
  recent_calls:Array.from({length:30},(_,i)=>({call_id:'c'+i}))}]});
 assert.equal(manyCalls.tests[0].recent_calls.length,25);
 // A pre-feed payload (no list) stays null, so the UI renders no feed.
 assert.equal(cx.cleanLiveGrading({tests:[{id:'late_window'}]})
  .tests[0].recent_calls,null);
 assert.equal(archiveGrade.candidates.stopped_candidates[0].verdict,'KILL');
 assert.equal(archiveGrade.candidates.counts.killed,18);
 assert.equal(receipt.provenance.verified,true);
 assert.equal(receipt.host.recent_forward_calls.status,'observed');
 assert.equal(receipt.host.recent_forward_calls.rows.length,2);
 assert.equal(receipt.host.recent_forward_calls.rows[1].asset,'SOL');
 assert.equal(receipt.host.recent_forward_calls.rows[1].status,'ungraded');
 assert.equal(receipt.host.recent_forward_calls.rows[1].outcome_up,null);
 assert.equal(receipt.host.recent_forward_calls.rows[0].probability_up,0.62);
 assert.equal(receipt.host.recent_forward_calls.rows[0].direction,'UP');
 assert.equal(receipt.host.recent_forward_calls.rows[0].outcome_up,null);
 // The line passes through; a settlement price on an open row is nulled.
 assert.equal(receipt.host.recent_forward_calls.rows[0].line_price,97123.45);
 assert.equal(receipt.host.recent_forward_calls.rows[0].settled_price,null);
 // The ungraded row keeps both its line and its recorded close.
 assert.equal(receipt.host.recent_forward_calls.rows[1].line_price,214.35);
 assert.equal(receipt.host.recent_forward_calls.rows[1].settled_price,213.90);
 assert.ok(!Object.hasOwn(receipt.host.recent_forward_calls.rows[0],'raw_contract'));

 // Retired sections removed (2026-12-01): the payload may still carry
 // xmarket host data during version skew, but the stored receipt must
 // contain none of it — and no private IDs from it.
 for(const key of Object.keys(receipt.host))
  assert.ok(!key.startsWith('xmarket'),key);
 assert.ok(!JSON.stringify(receipt.host).includes('PRIVATE'),
  'Host-only model details and private IDs must never leave the signed receiver');
 assert.equal(receipt.host.live_call_delivery.active_channels,0);
 assert.equal(receipt.host.live_call_delivery.recent_accepted_delivery_rows,0);
 assert.equal(receipt.host.live_call_delivery.advance_model,'advance-candle-logistic-lead5-v1');
 assert.ok(!Object.hasOwn(receipt.host.live_call_delivery,'guild_id'));
 assert.equal(receipt.host.live_call_delivery.delivery_is_discord_api_acceptance_only,true);
 assert.equal(receipt.host.kucoin_gap_recovery.queued_exact_gaps_14d,2);
 assert.equal(receipt.host.kucoin_gap_recovery.due_exact_gaps_14d,1);
 assert.equal(receipt.host.kucoin_gap_recovery.does_not_prove_source_recovery,true);
 assert.ok(!Object.hasOwn(receipt.host.kucoin_gap_recovery,'contract'));
 assert.equal(receipt.host.pending_backlog.status,'recorded');
 assert.equal(receipt.host.pending_backlog.pending_paths_14d,240);
 assert.equal(receipt.host.pending_backlog.due_pending_paths_14d,40);
 assert.equal(receipt.host.pending_backlog.unique_due_targets_14d,20);
 assert.ok(!Object.hasOwn(receipt.host.pending_backlog,'contract'));
 assert.equal(receipt.host.cycle_diagnostics.status,'recorded');
 assert.equal(receipt.host.cycle_diagnostics.cycles_24h,288);
 assert.equal(receipt.host.cycle_diagnostics.mean_selected_streams_24h,33.6);
 assert.equal(receipt.host.cycle_diagnostics.latest_selected_streams,34);
 assert.equal(receipt.host.cycle_diagnostics.mean_insufficient_training_24h,1.5);
 assert.equal(receipt.host.cycle_diagnostics.latest_insufficient_training,3);
 assert.equal(receipt.host.cycle_diagnostics.latest_issued_forecasts,96);
 assert.ok(!Object.hasOwn(receipt.host.cycle_diagnostics,'contract'));
 assert.equal(receipt.drive.reports[0].reason,'insufficient_exact_pairs');
 assert.equal(receipt.drive.reports[0].model_version,null,
  'A blocked scope cannot claim a fitted artifact');
 assert.equal(receipt.drive.reports[1].family,'xmarket_v1');
 assert.equal(receipt.drive.reports[1].model_version,'xmarket-offline-v1');
 assert.equal(receipt.performance.model,'prospective-logistic-persistent-v3');
 assert.equal(receipt.performance.status,'observed');
 assert.equal(receipt.performance.after_cost_qualified,false,
  'The scoring model name does not authorize a trading edge');
 assert.equal(receipt.performance.scopes[0].horizon,5);
 assert.equal(receipt.performance.scopes[0].unique_target_windows,20);
 assert.equal(receipt.performance.sampling_policy,'per-asset-horizon-close-v3');
 assert.equal(receipt.performance.scopes[0].minimum_lead_seconds,180);
 assert.equal(receipt.performance.scopes[0].within_target_candle_pairs,100);
 assert.equal(receipt.performance.after_cost_qualified,false);
 // F8: Signals admission is exactly 6h, matching the window_hours===6
 // contract and the UI label; the 2-minute future tolerance is unchanged.
 const signalRow=(issued,asset)=>({asset,horizon:5,venue:'okx',quote:'USDT',
  issued_at:issued,target_opened_at:issued,
  target_close_at:new Date(Date.parse(issued)+300000).toISOString(),
  settled_at:null,probability_up:0.6,baseline_up:0.5,direction:'UP',
  status:'ungraded',outcome_up:null,lead_seconds:300});
 const signals=cx.build({schema_version:1,captured_at:now,host:{
  recent_forward_calls:{status:'observed',captured_at:now,window_hours:6,
   rows:[signalRow(new Date(Date.now()-6.5*3600000).toISOString(),'SOL'),
    signalRow(new Date(Date.now()-5.5*3600000).toISOString(),'BTC')]}}},
  {runId:'123456789'});
 assert.equal(signals.host.recent_forward_calls.rows.length,1,
  'A row issued 6.5h ago is outside the 6h Signals window');
 assert.equal(signals.host.recent_forward_calls.rows[0].asset,'BTC');
 // F2: future-dated captures are rejected (5-minute clock-skew allowance);
 // the 24h past bound is unchanged.
 assert.throws(()=>cx.build({schema_version:1,
  captured_at:new Date(Date.now()+3600000).toISOString()},{runId:'1'}),
  /invalid_capture_timestamp/,'A receipt dated 1h in the future must be rejected');
 assert.throws(()=>cx.build({schema_version:1,
  captured_at:new Date(Date.now()-25*3600000).toISOString()},{runId:'1'}),
  /invalid_capture_timestamp/,'A receipt older than 24h must be rejected');
 assert.doesNotThrow(()=>cx.build({schema_version:1,
  captured_at:new Date(Date.now()+120000).toISOString()},{runId:'1'}),
  'A capture 2 minutes in the future is within clock-skew allowance');
 // F12: a source with a malformed reason is a failed read with a sanitized
 // reason, never a dropped source.
 const malformed=cx.build({schema_version:1,captured_at:now,sources:{
  drive:{status:'ok',reason:'!!!',checked_at:now},
  postgres:{status:'ok',reason:42,checked_at:now},
  github:{status:'ok',reason:'UPPER Case-Reason!',checked_at:now}}},{runId:'1'});
 assert.equal(malformed.sources.drive.status,'failed_read');
 assert.equal(malformed.sources.drive.reason,'malformed_reason');
 assert.equal(malformed.sources.postgres.status,'failed_read');
 assert.equal(malformed.sources.postgres.reason,'malformed_reason');
 assert.equal(malformed.sources.github.status,'failed_read');
 assert.equal(malformed.sources.github.reason,'upper_case_reason');
 // D3: history points are versioned and carry bounded Drive trend inputs.
 const series=JSON.parse(records.get('metrics-series'));
 assert.equal(series.length,1);
 assert.equal(series[0].schema_version,1,'Trend comparisons must gate on receipt schema version');
 assert.equal(series[0].run_id,claims.run_id);
 assert.equal(series[0].drive.status,'unknown');
 assert.equal(series[0].drive.blocked,1);
 assert.equal(series[0].drive.fitted,1);
 assert.ok(!Object.hasOwn(series[0],'llm'),
  'History points no longer carry an LLM summary');
 assert.ok(!Object.hasOwn(series[0],'intelligence'),
  'History points no longer carry an intelligence summary');
 const noMetrics=cx.build({schema_version:1,captured_at:now},{runId:'123456789'});
 assert.ok(!Object.hasOwn(noMetrics,'intelligence'));
 assert.ok(!Object.hasOwn(noMetrics,'intelligence_metrics'));
 // A legacy in-flight receipt that still carries the retired sections is
 // accepted, but the sections are dropped, never stored.
 const legacy=cx.build({schema_version:1,captured_at:now,
  intelligence:{status:'verified',prs:[],runs:[]},
  intelligence_host:{status:'online'},
  intelligence_metrics:{status:'observed'}},{runId:'123456789'});
 assert.ok(!Object.hasOwn(legacy,'intelligence'),
  'Retired intelligence section must be dropped at ingest');
 assert.ok(!Object.hasOwn(legacy,'intelligence_metrics'),
  'Retired intelligence metrics must be dropped at ingest');
 assert.ok(!records.get('latest').includes('PRIVATE'));
 assert.equal(records.get('run:'+claims.run_id),undefined,
  'the write-only per-run receipt archive is gone (KV write budget)');
 assert.equal(receipt.collection.event,'schedule');
 assert.equal(receipt.collection.run_id,'123456789');
 assert.equal(receipt.collection.run_attempt,1);
 assert.equal(receipt.collection.coalesced,false);
 assert.ok(!Object.hasOwn(receipt.collection,'run_url'));
 assert.equal(receipt.sources.discloud_forecast.status,'stale');
 assert.equal(receipt.sources.discloud_forecast.reason,'stale_or_clock_invalid');
 assert.equal(receipt.sources.discloud_forecast.freshness_seconds,900);
 assert.equal(receipt.sources.drive.status,'failed_read');
 assert.equal(receipt.sources.performance.status,'measured_zero');
 assert.ok(!Object.hasOwn(receipt.sources,'attacker_source'));
 // bad_reason is dropped by the source-name allowlist (unknown name), not
 // by its reason: the malformed-reason fallback (F12) is covered below
 // with allowlisted source names.
 assert.ok(!Object.hasOwn(receipt.sources,'bad_reason'));
 assert.ok(!records.get('latest').includes('PRIVATE'));
 const health=JSON.parse(records.get('bookkeeping')).source_health;
 assert.equal(health.discloud_forecast.status,'stale');
 assert.equal(health.discloud_forecast.last_error_at,now);
 assert.equal(health.discloud_forecast.last_success_at,null);
 assert.equal(health.discloud_forecast.consecutive_failures,1);
 assert.equal(health.discloud_learning.status,'ok');
 assert.equal(health.discloud_learning.last_success_at,now);
 assert.equal(health.discloud_learning.consecutive_failures,0);
 assert.equal(health.drive.consecutive_failures,1);
 const lastPublication=JSON.parse(records.get('bookkeeping')).last_publication;
 assert.equal(lastPublication.run_id,'123456789');
 assert.equal(lastPublication.event,'schedule');
 assert.equal(JSON.parse(records.get('bookkeeping')).last_schedule_attempt.outcome,'accepted');
 const attemptsBefore=JSON.parse(records.get('bookkeeping')).attempt_history;
 assert.equal(attemptsBefore.length,1);
 assert.equal(attemptsBefore[0].outcome,'accepted');
 // A failed run reports itself through the same OIDC gate. The attempt is
 // recorded and visible, but the last good snapshot is never overwritten.
 const makeAttempt=(token,body)=>new Request(claims.aud+'/ingest-attempt',
  {method:'POST',headers:token?{Authorization:'Bearer '+token}:{},
   body:JSON.stringify(body)});
 assert.equal((await cx.worker.fetch(makeAttempt(null,{kind:'collection-attempt'}),env)).status,401);
 const failedAttempt={kind:'collection-attempt',event:'schedule',
  run_id:'123456792',run_attempt:1,attempted_at:new Date().toISOString(),
  outcome:'failed',reason:'receiver_http_403_authorization_required'};
 const putsBeforeAttempt=putCount;
 assert.equal((await cx.worker.fetch(makeAttempt(await sign({...claims,event_name:'schedule',run_id:'123456792'}),failedAttempt),env)).status,202);
 assert.equal(putCount-putsBeforeAttempt,1,
  'one attempt report costs exactly 1 KV write (the consolidated bookkeeping value)');
 assert.equal(JSON.parse(records.get('latest')).provenance.run_id,'123456789',
  'A failed attempt must never overwrite the last good snapshot');
 const lastAttempt=JSON.parse(records.get('bookkeeping')).last_attempt;
 assert.equal(lastAttempt.outcome,'failed');
 assert.equal(lastAttempt.reason,'receiver_http_403_authorization_required');
 assert.equal(lastAttempt.run_id,'123456792');
 const attemptsAfter=JSON.parse(records.get('bookkeeping')).attempt_history;
 assert.equal(attemptsAfter.length,2);
 assert.equal(attemptsAfter[1].outcome,'failed');
 const badReason={...failedAttempt,reason:'DROP TABLE; evil'};
 assert.equal((await cx.worker.fetch(makeAttempt(await sign({...claims,event_name:'schedule',run_id:'123456793'}),badReason),env)).status,400);
 const diagResponse=await cx.worker.fetch(new Request(claims.aud+'/diagnostics'),env);
 assert.equal(diagResponse.status,200);
 const diag=await diagResponse.json();
 assert.equal(diag.collection.last_publication.run_id,'123456789');
 assert.equal(diag.collection.last_attempt.outcome,'failed');
 assert.equal(diag.counters.failed_attempts,1);
 assert.equal(diag.counters.accepted_attempts,1);
 assert.equal(diag.counters.sources_failing,3);
 assert.equal(diag.sources.drive.consecutive_failures,1);
 assert.equal(diag.attempts.length,2);
 // A second good receipt clears the per-source failure streak while
 // keeping the last error timestamp for the incident record.
 const recovered={...payload,sources:{...payload.sources,
  drive:{status:'ok',reason:null,checked_at:now,freshness_seconds:86400}},
  captured_at:new Date(Date.now()+60000).toISOString()};
 assert.equal((await cx.worker.fetch(make(valid, recovered),env)).status,202);
 const healthAfter=JSON.parse(records.get('bookkeeping')).source_health;
 assert.equal(healthAfter.drive.status,'ok');
 assert.equal(healthAfter.drive.consecutive_failures,0);
 assert.equal(healthAfter.drive.last_success_at,now);
 assert.ok(healthAfter.drive.last_error_at,
  'Recovery must not erase when the source last failed');
 assert.equal(receipt.host.recent_forward_calls.rows[0].target_opened_at,opened);
 assert.equal(receipt.host.recent_forward_calls.rows_per_scope,3);
 // D2: artifact identity, paper gates, lab queue, quotes and watchdog.
 const extended=cx.build({schema_version:1,captured_at:now,host:{
  forecast_status:'fresh',
  model_artifacts:{status:'recorded',incumbent:{
   family:'prospective-logistic',model_version:'prospective-logistic-persistent-v3',
   serving_status:'serving',lineage_status:'weight_updates_observed',
   weights_sha256_prefix:'abcdef012345',seed_sha256_prefix:'0123456789ab',
   online_training_updates:84,sampled_forecasts:12,sampled_streams:3,
   verified_weight_updates:2,
   lab:{status:'recorded',sampled_streams:4,streams_with_training_updates:2,
    latest_checkpoint_at:now},proves_improvement:false},
   xmarket:[{asset:'BTC',horizon:15,artifact_sha256_prefix:'deadbeef1234',
    trained_through:now,latest_imported_at:now,stored_artifacts:2}]},
  research_loop:{status:'recorded',enabled:true,drive_folder_ids_present:true,
   recent_by_status:{screened:3,discarded:1},recent_submitted_to_drive:1},
  paper_proof:{status:'recorded',evaluated_scopes:71,fresh_scopes:12,
   qualified_paper_scopes:0,
   best_exact_source:{asset:'XRP',venue:'binance',quote:'USDT',horizon_minutes:15,
    fresh:true,targets:165,days:22,eligible_quotes:160,closed_quotes:144,
    quote_coverage:.9,qualified_paper:false,
    checks:{future_outcomes:true,beats_baselines:true,quote_coverage:true,
     after_cost_paper:false,valid_records:true},
    trades:60,gain:-0.002,severe_lower_bps:-3.5,promotion_status:'held'},
   xmarket_v1:{status:'recorded',evaluated_scopes:71,fresh_scopes:12,
    qualified_paper_scopes:0,
    scopes:[{asset:'BTC',venue:'hyperliquid',quote:'USDC',horizon_minutes:15,
     fresh:true,status:'recorded',qualified_paper:false,targets:40,days:1,
     eligible_quotes:27,closed_quotes:0,quote_coverage:0,
     missing_quote_windows:27,
     checks:{future_outcomes:false,beats_baselines:false,quote_coverage:false,
      after_cost_paper:false,valid_records:true}}],
    scope_handoff:{status:'recorded',fitted_scopes:5,issuing_scopes:5,
     issuing_scopes_with_fresh_source_evaluation:3,
     issuing_scopes_missing_supported_source_evaluation:2,
     scopes:[{asset:'BTC',horizon_minutes:15,issued_24h:77,
      status:'source_evaluation_recorded',source_evaluations:7,
      fresh_valid_source_evaluations:7,quote_gate_passing_sources:0,
      qualified_paper_sources:0}]}}},
  xmarket_quotes:{status:'recorded',window_start:now,captured_at:now,
   scopes:[{asset:'BTC',horizon_minutes:15,venue:'okx',quote:'USDT',
    forecast_rows:10,decisive_forecast_rows:4,entry_rows:3,closed_exit_rows:2,
    missed_exit_rows:1,elapsed_unmatched_decisive_rows:0,
    latest_entry_at:now,latest_exit_at:now}]},
  xmarket_watchdog:{status:'fresh',operational_status:'degraded',
   census_status:'recorded',scope_checked_at:now,fitted_scopes:5,
   issuing_scopes:4,silent_scopes:1,open_silence_incidents:1,
   resolved_silence_incidents:2,
   scopes:[{asset:'BTC',horizon_minutes:15,status:'issuing',
    incumbent_rows:10,shadow_rows:7}]}},
  drive:{reports:[{asset:'BTC',horizon:5,status:'blocked',family:'xmarket_v1',
   model_version:null,artifact_sha256_prefix:'abcdef012345',
   gate_failures:['split too small: train=0 val=0 test=12']}]}},
  {runId:'123456789'});
 assert.equal(extended.host.model_artifacts.status,'recorded');
 // The fixture sends the OLD shape (incumbent only): the receiver
 // cleans it into baseline_comparator with the incumbent alias kept,
 // and the retired xmarket artifact list is dropped entirely.
 assert.equal(extended.host.model_artifacts.baseline_comparator.model_version,
  'prospective-logistic-persistent-v3');
 assert.equal(extended.host.model_artifacts.baseline_comparator.family,
  'prospective-logistic-persistent-v3 — baseline (unqualified)');
 assert.equal(extended.host.model_artifacts.incumbent.model_version,
  'prospective-logistic-persistent-v3');
 assert.equal(extended.host.model_artifacts.baseline_comparator.weights_sha256_prefix,
  'abcdef012345');
 assert.ok(!Object.hasOwn(extended.host.model_artifacts,'xmarket'));
 assert.ok(!JSON.stringify(extended.host.model_artifacts).includes('deadbeef1234'));
 assert.equal(extended.host.research_loop.recent_by_status.screened,3);
 assert.equal(extended.host.paper_proof.qualified_paper_scopes,0);
 assert.equal(extended.host.paper_proof.best_exact_source.promotion_status,'held');
 assert.equal(extended.host.paper_proof.best_exact_source.severe_lower_bps,-3.5);
 assert.ok(!Object.hasOwn(extended.host.paper_proof,'xmarket_v1'));
 assert.ok(!Object.hasOwn(extended.host,'xmarket_quotes'));
 assert.ok(!Object.hasOwn(extended.host,'xmarket_watchdog'));
 assert.equal(extended.drive.reports[0].artifact_sha256_prefix,'abcdef012345');
 assert.deepEqual(extended.drive.reports[0].gate_failures,
  ['split too small: train=0 val=0 test=12']);
 assert.ok(!JSON.stringify(extended).includes('PRIVATE'));
 // F2 at the receiver boundary: a future-dated receipt is a 400, and the
 // stored snapshot is untouched.
 const futurePayload={...payload,captured_at:new Date(Date.now()+3600000).toISOString()};
 assert.equal((await cx.worker.fetch(make(valid,futurePayload),env)).status,400);
 assert.equal(JSON.parse(records.get('latest')).provenance.run_id,'123456789',
  'A rejected future-dated receipt must never overwrite the last good snapshot');
 // F12 end to end: a known source with a malformed reason is ingested as a
 // failed read and counted in diagnostics, not dropped to unknown.
 const f12Payload={...payload,
  captured_at:new Date(Date.now()+120000).toISOString(),
  sources:{...payload.sources,
   drive:{status:'ok',reason:'DROP TABLE',checked_at:now,freshness_seconds:86400}}};
 assert.equal((await cx.worker.fetch(make(await sign({...claims,run_id:'123456795'}),
  f12Payload),env)).status,202);
 const diag2=await (await cx.worker.fetch(new Request(claims.aud+'/diagnostics'),env)).json();
 assert.equal(diag2.sources.drive.status,'failed_read');
 assert.equal(diag2.sources.drive.last_reason,'drop_table');
 assert.equal(diag2.sources.drive.consecutive_failures,1);
 assert.equal(diag2.counters.sources_failing,3);
 // D4: paper trade counts are bounded like every other count (10M).
 // The xmarket input counters the fixture still sends are retired
 // sections now (2026-12-01): the receiver drops them, never stores.
 const bounded=cx.build({schema_version:1,captured_at:now,host:{
  xmarket_fresh_inputs:12,xmarket_expected_inputs:12,
  paper_proof:{status:'recorded',evaluated_scopes:71,fresh_scopes:12,
   qualified_paper_scopes:0,
   best_exact_source:{asset:'BTC',venue:'polymarket',quote:'USDT',
    horizon_minutes:5,fresh:true,targets:165,days:22,eligible_quotes:160,
    closed_quotes:144,quote_coverage:0.9,qualified_paper:false,
    checks:{future_outcomes:true,beats_baselines:true,quote_coverage:true,
     after_cost_paper:false,valid_records:true},
    trades:10000001,gain:0.001,severe_lower_bps:1,
    promotion_status:'held'}}}},{runId:'123456789'});
 assert.ok(!Object.hasOwn(bounded.host,'xmarket_fresh_inputs'));
 assert.ok(!Object.hasOwn(bounded.host,'xmarket_expected_inputs'));
 assert.ok(!Object.hasOwn(bounded.host.paper_proof.best_exact_source,'trades'));
 const unavailable=cx.build({schema_version:1,captured_at:now},{runId:'123456789'});
 assert.ok(!Object.hasOwn(unavailable.host,'xmarket_exports'));
 assert.equal(unavailable.host.recent_forward_calls.status,'read_unavailable');
 assert.ok(!Object.hasOwn(unavailable.host,'xmarket_imported_scopes'));
 assert.equal(unavailable.performance.status,'unavailable');
 assert.equal(unavailable.performance.scopes.length,0,
  'A model ID must not be mistaken for an observed scored outcome');
 // WS1 A5/A1: a keepalive repository_dispatch is credited as the
 // scheduled cadence record (GitHub cron delivery for this workflow
 // stopped landing after 2026-11-22; the entry keeps its real event
 // and dispatch type); the receipt's training section becomes the
 // living /training-snapshot feed; the headline settled count rides
 // as forecast_settled, from the same cycle row as forecast_issued.
 const trainingRun={id:46769850756,name:'RivaL archive model weekly training',
  event:'workflow_dispatch',status:'completed',conclusion:'success',
  head_sha:'a'.repeat(40),created_at:'2026-12-01T18:30:00Z',
  updated_at:'2026-12-01T18:34:00Z',run_attempt:1,logs_url:'PRIVATE'};
 const ws1Payload={...payload,
  captured_at:new Date(Date.now()+180000).toISOString(),
  collection:{event:'repository_dispatch',
   dispatch_type:'evidence-receipt-keepalive',run_id:'123456789',
   run_attempt:2,attempted_at:new Date().toISOString(),coalesced:false},
  host:{...payload.host,forecast_issued:96,forecast_settled:103,
   learning_settled:999,
   cycle_diagnostics:{...payload.host.cycle_diagnostics,
    latest_settled_forecasts:103,latest_settled_graded:88,
    latest_settled_no_trade:15}},
  training:{version:2,source:'github_actions_archive_model_training',
   workflow:'archive-model-training.yml',
   verified_at:'2026-12-01T18:34:00Z',captured_at:now,
   latest_run:trainingRun,recent_runs:[trainingRun]}};
 assert.equal((await cx.worker.fetch(make(valid,ws1Payload),env)).status,202);
 const ws1Receipt=JSON.parse(records.get('latest'));
 assert.equal(ws1Receipt.host.forecast_settled,103);
 assert.equal(ws1Receipt.host.cycle_diagnostics.latest_settled_forecasts,103,
  'the cycle diagnostics block carries its settled total through the receiver');
 assert.equal(ws1Receipt.host.cycle_diagnostics.latest_settled_graded,88);
 assert.equal(ws1Receipt.host.cycle_diagnostics.latest_settled_no_trade,15);
 assert.equal(ws1Receipt.host.learning_settled,999,
  'learning_settled keeps its own meaning beside the headline pair');
 assert.equal(ws1Receipt.collection.dispatch_type,'evidence-receipt-keepalive');
 const ws1Book=JSON.parse(records.get('bookkeeping'));
 assert.equal(ws1Book.last_schedule_attempt.event,'repository_dispatch',
  'the keepalive dispatch is credited as the scheduled attempt');
 assert.equal(ws1Book.last_schedule_attempt.dispatch_type,
  'evidence-receipt-keepalive');
 const trainingFeed=await (await cx.worker.fetch(
  new Request(claims.aud+'/training-snapshot'),env)).json();
 assert.equal(trainingFeed.verified_at,'2026-12-01T18:34:00.000Z',
  '/training-snapshot serves the living training feed, not the frozen seed');
 assert.equal(trainingFeed.latest_run.id,46769850756);
 assert.ok(!JSON.stringify(trainingFeed).includes('PRIVATE'),
  'the training feed carries no private fields');
 // A dispatch that is not the keepalive does not move the record.
 const otherDispatch={...ws1Payload,
  captured_at:new Date(Date.now()+240000).toISOString(),
  collection:{event:'repository_dispatch',dispatch_type:'some-other-type',
   run_id:'123456789',run_attempt:3,attempted_at:new Date().toISOString(),
   coalesced:false}};
 assert.equal((await cx.worker.fetch(make(valid,otherDispatch),env)).status,202);
 assert.equal(JSON.parse(records.get('bookkeeping'))
  .last_schedule_attempt.dispatch_type,'evidence-receipt-keepalive',
  'a non-keepalive dispatch leaves the scheduled record untouched');
 // A training section whose verified_at is not its own run's stamp is
 // dropped whole: the stored feed keeps the last good snapshot.
 const badTraining={...otherDispatch,
  captured_at:new Date(Date.now()+300000).toISOString(),
  training:{...ws1Payload.training,verified_at:'2026-12-01T19:34:00Z'}};
 assert.equal((await cx.worker.fetch(make(valid,badTraining),env)).status,202);
 const trainingFeedAfter=await (await cx.worker.fetch(
  new Request(claims.aud+'/training-snapshot'),env)).json();
 assert.equal(trainingFeedAfter.verified_at,'2026-12-01T18:34:00.000Z',
  'a malformed training section never replaces the living feed');
 // Alert dedupe throttle: the board worker's durable "already sent"
 // record. First sight of an identity may send; the same identity is
 // suppressed for an hour; a different key is a different identity (which
 // key a condition maps to is the worker's policy); an expired record no
 // longer suppresses; malformed keys are rejected.
 const throttleReq=key=>new Request(claims.aud+'/alert-throttle',
  {method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({key})});
 const driveIdentity='warning|source_failed:drive';
 let throttleRes=await cx.worker.fetch(throttleReq(driveIdentity),env);
 assert.equal(throttleRes.status,200);
 assert.equal((await throttleRes.json()).send,true,'first sight of an identity may send');
 const putsBeforeSuppressed=putCount;
 throttleRes=await cx.worker.fetch(throttleReq(driveIdentity),env);
 assert.equal((await throttleRes.json()).send,false,'the same identity within the hour is suppressed');
 assert.equal(putCount-putsBeforeSuppressed,0,
  'a suppressed consult costs zero KV writes');
 throttleRes=await cx.worker.fetch(throttleReq('warning|source_failed:github'),env);
 assert.equal((await throttleRes.json()).send,true,'the endpoint treats keys opaquely: a different key is a different identity');
 records.set('alert-throttle:warning|old-identity',JSON.stringify({at:Date.now()-2*3600000}));
 throttleRes=await cx.worker.fetch(throttleReq('warning|old-identity'),env);
 assert.equal((await throttleRes.json()).send,true,'a record older than the window no longer suppresses');
 throttleRes=await cx.worker.fetch(throttleReq('bad key with spaces'),env);
 assert.equal(throttleRes.status,400,'a malformed key is rejected');
 // Consults are NOT logged: the 2026-11-19 diagnostic log cost one KV
 // write per consult and helped exhaust the free tier's 1,000 writes/day.
 // The endpoint is gone and no consult record is written; a suppressed
 // consult costs zero writes, an allowed one exactly the throttle record.
 const consultsRes=await cx.worker.fetch(new Request(claims.aud+'/alert-throttle-consults'),env);
 assert.equal(consultsRes.status,404,'the consult-log endpoint was removed with the logging');
 assert.equal(records.get('alert-throttle-consults'),undefined,
  'no consult log is written');
 // Alert throttle, Durable Object path: when the ALERT_THROTTLE binding
 // exists, consults are answered by AlertThrottleDO — one serialized
 // instance, so check-and-record is atomic and two simultaneous
 // consults for a new identity cannot both send. The fake namespace
 // serializes calls through a promise chain, modelling the platform's
 // one-at-a-time delivery; the class under test is the real one. (The
 // platform's serialization itself is proven live after deploy, not
 // here.)
 const doData=new Map();
 const doInstance=new cx.AlertThrottleDO({storage:{
  get:async key=>doData.get(key),
  put:async(key,value)=>{doData.set(key,value);}}});
 let doChain=Promise.resolve();
 const doFetch=req=>{const run=doChain.then(()=>doInstance.fetch(req));
  doChain=run.catch(()=>{});return run;};
 const doEnv={...env,ALERT_THROTTLE:{idFromName:name=>name,
  get:()=>({fetch:doFetch})}};
 const doIdentity='warning|source_failed:do-fixture';
 const putsBeforeDo=putCount;
 throttleRes=await cx.worker.fetch(throttleReq(doIdentity),doEnv);
 assert.equal((await throttleRes.json()).send,true,
  'DO path: first sight of an identity may send');
 throttleRes=await cx.worker.fetch(throttleReq(doIdentity),doEnv);
 assert.equal((await throttleRes.json()).send,false,
  'DO path: the same identity within the hour is suppressed');
 assert.equal(putCount-putsBeforeDo,0,
  'DO path consults cost zero KV writes');
 assert.equal(records.has('alert-throttle:'+doIdentity),false,
  'DO path writes no KV throttle record');
 const raceAnswers=await Promise.all([
  cx.worker.fetch(throttleReq('critical|source_failed:do-race'),doEnv).then(r=>r.json()),
  cx.worker.fetch(throttleReq('critical|source_failed:do-race'),doEnv).then(r=>r.json())]);
 assert.equal(raceAnswers.filter(a=>a.send).length,1,
  'simultaneous consults for one identity yield exactly one send');
 doData.set('sent:warning|do-old',{at:Date.now()-2*3600000});
 throttleRes=await cx.worker.fetch(throttleReq('warning|do-old'),doEnv);
 assert.equal((await throttleRes.json()).send,true,
  'DO path: a record older than the window no longer suppresses');
 throttleRes=await cx.worker.fetch(throttleReq('bad key with spaces'),doEnv);
 assert.equal(throttleRes.status,400,'DO path: a malformed key is rejected');
 // An object failure falls back to the KV check-and-set, unchanged:
 // the consult is answered, an allowed send writes exactly the KV
 // throttle record, and suppression still applies within the hour.
 const brokenEnv={...env,ALERT_THROTTLE:{idFromName:name=>name,
  get:()=>({fetch:async()=>{throw new Error('object unavailable');}})}};
 const fallbackIdentity='warning|source_failed:do-fallback';
 const putsBeforeFallback=putCount;
 throttleRes=await cx.worker.fetch(throttleReq(fallbackIdentity),brokenEnv);
 assert.equal((await throttleRes.json()).send,true,
  'a failed object consult falls back to the KV path');
 assert.equal(putCount-putsBeforeFallback,1,
  'the KV fallback writes exactly the throttle record');
 throttleRes=await cx.worker.fetch(throttleReq(fallbackIdentity),brokenEnv);
 assert.equal((await throttleRes.json()).send,false,
  'the KV fallback still suppresses within the hour');

 // D1 storage migration (2026-11-22): when the EVIDENCE_DB binding
 // exists, writes go to D1 only — zero KV puts — and reads prefer D1.
 // Replay of pre-migration stored rows: values that exist ONLY in KV
 // (written before the binding existed) must stay readable through the
 // new read path with their meaning unchanged, until D1 holds its own
 // copy. Fake D1 models prepare/bind/first/run over a Map.
 const d1Rows=new Map();
 const fakeD1={prepare(sql){
   let bound=[];
   const stmt={bind(...args){bound=args;return stmt;},
     async run(){
       if(sql.startsWith('CREATE TABLE'))return{success:true};
       if(sql.startsWith('INSERT INTO evidence_store')){
         d1Rows.set(bound[0],bound[1]);return{success:true};}
       throw new Error('unexpected D1 run: '+sql.slice(0,40));},
     async first(){
       if(sql.startsWith('SELECT value FROM evidence_store')){
         return d1Rows.has(bound[0])?{value:d1Rows.get(bound[0])}:null;}
       throw new Error('unexpected D1 first: '+sql.slice(0,40));}};
   return stmt;}};
 const legacyRecords=new Map();
 let legacyPuts=0;
 const legacyLatest={captured_at:new Date(Date.now()-3600000).toISOString(),
   marker:'legacy-kv-latest'};
 legacyRecords.set('latest',JSON.stringify(legacyLatest));
 legacyRecords.set('training-report-20261112',
   JSON.stringify({status:'seeded-in-kv'}));
 const d1Env={EVIDENCE_DB:fakeD1,
   EVIDENCE_KV:{get:async key=>legacyRecords.has(key)
      ?JSON.parse(legacyRecords.get(key)):null,
     put:async(key,value)=>{legacyPuts++;legacyRecords.set(key,value);}}};
 let d1Res=await cx.worker.fetch(new Request(claims.aud+'/latest'),d1Env);
 assert.equal((await d1Res.json()).marker,'legacy-kv-latest',
   'D1 migration: a latest that exists only in KV stays readable');
 d1Res=await cx.worker.fetch(new Request(claims.aud+'/training-snapshot'),d1Env);
 assert.equal((await d1Res.json()).status,'seeded-in-kv',
   'D1 migration: the KV-seeded training report stays readable');
 d1Res=await cx.worker.fetch(make(valid),d1Env);
 assert.equal(d1Res.status,202,'D1-backed ingest is accepted');
 assert.equal(legacyPuts,0,'D1-backed ingest costs zero KV writes');
 assert.ok(d1Rows.has('latest')&&d1Rows.has('metrics-series')
   &&d1Rows.has('bookkeeping'),
   'D1-backed ingest writes latest, metrics-series and bookkeeping to D1');
 d1Res=await cx.worker.fetch(new Request(claims.aud+'/latest'),d1Env);
 const d1Latest=await d1Res.json();
 assert.equal(d1Latest.provenance&&d1Latest.provenance.verified,true,
   'after ingest, /latest serves the D1 copy, not the legacy KV value');
 assert.equal(d1Latest.marker,undefined);
 const d1Diag=await (await cx.worker.fetch(
   new Request(claims.aud+'/diagnostics'),d1Env)).json();
 assert.equal(d1Diag.collection.last_publication.run_id,claims.run_id,
   'diagnostics read bookkeeping back from D1');
 let d1Throttle=await cx.worker.fetch(
   throttleReq('warning|source_failed:d1-fixture'),d1Env);
 assert.equal((await d1Throttle.json()).send,true,
   'D1 fallback throttle: first sight of an identity may send');
 assert.equal(legacyPuts,0,'D1 throttle record costs zero KV writes');
 assert.ok(d1Rows.has('alert-throttle:warning|source_failed:d1-fixture'),
   'the throttle record landed in D1');
 d1Throttle=await cx.worker.fetch(
   throttleReq('warning|source_failed:d1-fixture'),d1Env);
 assert.equal((await d1Throttle.json()).send,false,
   'D1 fallback throttle still suppresses within the hour');
 console.log('Evidence collector signed round-trip, redaction and rejection regressions passed');
}
main().catch(error=>{console.error(error);process.exitCode=1});
