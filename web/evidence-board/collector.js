const AUD='https://rival-evidence-collector.staytrippynlw.workers.dev';
const REPO='UglyGameFace/RivaL';
const WORKFLOW=REPO+'/.github/workflows/evidence-board-receipt.yml@refs/heads/main';
const ALLOWED_ORIGIN='https://rival-evidence-board.staytrippynlw.workers.dev';
function reply(o,status=200,cache='no-store'){
  return new Response(JSON.stringify(o),{status,headers:{'content-type':'application/json; charset=utf-8','cache-control':cache,'x-content-type-options':'nosniff','access-control-allow-origin':ALLOWED_ORIGIN,'vary':'Origin'}});
}
function decodeB64(part) {
  const s=part.replace(/-/g,'+').replace(/_/g,'/');
  const raw=atob(s+'='.repeat((4-s.length%4)%4));
  return Uint8Array.from(raw,c=>c.charCodeAt(0));
}
async function verifyGithubOIDC(token) {
  if(typeof token!=='string'||token.length>9000||token.length<300)throw Error('invalid_token');
  const parts=token.split('.');
  if(parts.length!==3)throw Error('invalid_token');
  let hdr,clm;
  try{hdr=JSON.parse(new TextDecoder().decode(decodeB64(parts[0])));clm=JSON.parse(new TextDecoder().decode(decodeB64(parts[1])))}catch{throw Error('malformed_token')}
  if(hdr.alg!=='RS256'||typeof hdr.kid!=='string')throw Error('unsupported_signature');
  const now=Math.floor(Date.now()/1000);
  if(clm.iss!=='https://token.actions.githubusercontent.com'||clm.aud!==AUD||
     clm.repository!==REPO||clm.ref!=='refs/heads/main'||clm.workflow_ref!==WORKFLOW||
     !['schedule','workflow_dispatch','push','workflow_run','repository_dispatch'].includes(clm.event_name)||
     !Number.isInteger(clm.exp)||clm.exp<=now||clm.exp>now+1800||
     !Number.isInteger(clm.iat)||clm.iat>now+60||now-clm.iat>1800||
     !/^\d{5,18}$/.test(String(clm.run_id||'')))throw Error('claim_mismatch');
  const jwksResponse=await fetch('https://token.actions.githubusercontent.com/.well-known/jwks',{cf:{cacheEverything:true,cacheTtl:3600}});
  if(!jwksResponse.ok)throw Error('issuer_keys_unavailable');
  const jwks=await jwksResponse.json();
  const found=Array.isArray(jwks.keys)?jwks.keys.find(k=>k.kid===hdr.kid&&k.kty==='RSA'&&k.use==='sig'):null;
  if(!found)throw Error('signing_key_unknown');
  const key=await crypto.subtle.importKey('jwk',found,{name:'RSASSA-PKCS1-v1_5',hash:'SHA-256'},false,['verify']);
  const verified=await crypto.subtle.verify('RSASSA-PKCS1-v1_5',key,decodeB64(parts[2]),new TextEncoder().encode(parts[0]+'.'+parts[1]));
  if(!verified)throw Error('signature_mismatch');
  return {runId:String(clm.run_id),sha:String(clm.sha||''),issuedAt:clm.iat};
}
function numberOrNull(v,max=10000000){
  return Number.isSafeInteger(v)&&v>=0&&v<=max?v:null;
}
function finiteOrNull(v,max=10000000){
  return typeof v==='number'&&Number.isFinite(v)&&v>=0&&v<=max?+v.toFixed(2):null;
}
function oneOf(v,values){return values.includes(v)?v:'unknown'}
function isoOrNull(v){
  if(typeof v!=='string'||v.length>40||!/^\d{4}-\d\d-\d\dT/.test(v))return null;
  const n=Date.parse(v);return Number.isFinite(n)?new Date(n).toISOString():null;
}

function cleanXmarketExports(value){
  if(!value||typeof value!=='object')return null;
  const assets=['BTC','ETH','SOL','XRP'];
  return {published:(Array.isArray(value.published)?value.published:[]).slice(0,4)
    .filter(x=>x&&assets.includes(x.asset)).map(x=>({asset:x.asset,
      exported_days:numberOrNull(x.exported_days),
      latest_exported_day:typeof x.latest_exported_day==='string'&&/^\d{4}-\d\d-\d\d$/.test(x.latest_exported_day)?x.latest_exported_day:null})),
    pending_by_asset:(Array.isArray(value.pending_by_asset)?value.pending_by_asset:[]).slice(0,4)
      .filter(x=>x&&assets.includes(x.asset)).map(x=>({asset:x.asset,days:numberOrNull(x.days)})),
    recent_completed_days_pending:numberOrNull(value.recent_completed_days_pending,12),
    eligible_before:isoOrNull(value.eligible_before),
    does_not_prove_independent_drive_restore:true};
}


function cleanXmarketScopeProgress(value){
  if(!Array.isArray(value))return null;
  const assets=['BTC','ETH','SOL','XRP'],horizons=[5,15,60],
    stages=['not_initialized','waiting_for_inputs','waiting_for_completed_day_export',
      'waiting_for_fit','imported_no_shadow_rows','shadow_issuing','read_unavailable'];
  const seen=new Set(),rows=[];
  for(const r of value.slice(0,12)){
    if(!r||!assets.includes(r.asset)||!horizons.includes(r.horizon)||!stages.includes(r.status))continue;
    const key=r.asset+':'+r.horizon;
    if(seen.has(key))continue;
    seen.add(key);
    const native=x=>Array.isArray(x)?Array.from(new Set(x.filter(
      source=>['polymarket','kalshi'].includes(source)))).sort():[];
    rows.push({
      asset:r.asset,horizon:r.horizon,status:r.status,
      stored_artifacts:numberOrNull(r.stored_artifacts,100000),
      shadow_rows_24h:numberOrNull(r.shadow_rows_24h),
      latest_imported_at:isoOrNull(r.latest_imported_at),
      latest_artifact_sha256_prefix:typeof r.latest_artifact_sha256_prefix==='string'&&/^[0-9a-f]{12}$/.test(r.latest_artifact_sha256_prefix)?r.latest_artifact_sha256_prefix:null,
      latest_trained_through:isoOrNull(r.latest_trained_through),
      latest_shadow_at:isoOrNull(r.latest_shadow_at),
      fresh_native_sources:numberOrNull(r.fresh_native_sources,2),
      expected_native_sources:2,
      missing_native_sources:native(r.missing_native_sources),
      stale_native_sources:native(r.stale_native_sources),
      proves_live_edge:false
    });
  }
  return rows.sort((a,b)=>a.asset.localeCompare(b.asset)||a.horizon-b.horizon);
}

function cleanGithub(g,identity) {
  if(!g||g.status!=='verified'||!Array.isArray(g.prs)||!Array.isArray(g.runs))return null;
  const fetched=isoOrNull(g.fetched_at);
  // A fetch time more than 5 minutes in the future is clock skew or a
  // crafted payload, not fresh data (same allowance as the receipt-level
  // capture gate); the 1h past bound is unchanged.
  const fetchedAgeMs=fetched?Date.now()-Date.parse(fetched):Infinity;
  if(fetchedAgeMs<-300000||fetchedAgeMs>3600000)return null;
  const sha=x=>typeof x==='string'&&/^[0-9a-fA-F]{40}$/.test(x)?x.toLowerCase():null;
  const pickDate=isoOrNull;
  const prs=g.prs.slice(0,55).map(p=>{
    const n=p&&p.number;
    if(!Number.isSafeInteger(n)||n<1||n>1000000)return null;
    return {number:n,title:String(p.title||'').slice(0,160),
      state:['open','closed'].includes(p.state)?p.state:'unknown',
      merged_at:pickDate(p.merged_at),merge_commit_sha:sha(p.merge_commit_sha),
      created_at:pickDate(p.created_at),updated_at:pickDate(p.updated_at),
      html_url:'https://github.com/UglyGameFace/RivaL/pull/'+n,
      head_sha:sha(p.head_sha),base_sha:sha(p.base_sha)};
  }).filter(Boolean);
  const runs=g.runs.slice(0,70).map(r=>{
    const n=r&&r.id;
    if(!Number.isSafeInteger(n)||n<1||n>999999999999999)return null;
    return {id:n,name:String(r.name||'').slice(0,120),
      event:String(r.event||'unknown').slice(0,45),
      status:['queued','in_progress','completed','waiting','pending'].includes(r.status)?r.status:'unknown',
      conclusion:['success','failure','cancelled','skipped','neutral','timed_out','action_required','stale',null].includes(r.conclusion)?r.conclusion:'unknown',
      head_sha:sha(r.head_sha),created_at:pickDate(r.created_at),
      updated_at:pickDate(r.updated_at),
      html_url:'https://github.com/UglyGameFace/RivaL/actions/runs/'+n,
      run_attempt:Number.isSafeInteger(r.run_attempt)?r.run_attempt:null};
  }).filter(Boolean);
  if(!prs.length||!runs.length)return null;
  // Provenance names the channel that actually carried the receipt:
  // the retired OIDC publisher fetched this section itself, while the
  // in-bot HMAC feed reads the same public metadata inside the bot.
  // Stamping the stream channel as 'github-actions-oidc' (with the
  // receipt's capture instant as a fake Actions run id) would be a
  // false claim, so the stream channel stamps its own method and no
  // run id. The OIDC path's output is byte-identical to before.
  const viaStream=identity&&identity.method==='hmac-stream';
  return {schema_version:1,method:viaStream?'hmac-stream':'github-actions-oidc',
    repository:REPO,fetched_at:fetched,
    source_run_id:viaStream?null:identity.runId,prs,runs,
    limitations:['PR merge is not host deployment','A green workflow is not model fit or predictive edge']};
}


function cleanPerformance(p) {
  const out={status:'unavailable',captured_at:null,scopes:[],window_hours:24,
    model:'prospective-logistic-persistent-v3',after_cost_qualified:false,
    caveat:'Paired Brier is predictive scoring only; after-cost trading advantage not proven'};
  if(!p||!['observed','partial','no_pairs'].includes(p.status))return out;
  const at=isoOrNull(p.captured_at);
  if(!at)return out;
  out.status=p.status;out.captured_at=at;
  out.sampling_policy=['per-asset-horizon-v2','per-asset-horizon-close-v3'].includes(p.sampling_policy)?p.sampling_policy:'per-asset-v1';
  out.sample_limit_per_scope=out.sampling_policy!=='per-asset-v1'?500:null;
  out.scopes=(Array.isArray(p.scopes)?p.scopes:[]).slice(0,12).map(s=>{
    const n=numberOrNull(s.paired_outcomes,500),m=s.model_brier,b=s.baseline_brier;
    if(!['BTC','ETH','SOL','XRP'].includes(s.asset)||![5,15,60].includes(s.horizon)||
       s.model_version!==out.model||n===null||n===0||
       typeof m!=='number'||typeof b!=='number'||!Number.isFinite(m)||!Number.isFinite(b)||
       m<0||m>1||b<0||b>1)return null;
    return {asset:s.asset,horizon:s.horizon,paired_outcomes:n,
      model_brier:+m.toFixed(6),baseline_brier:+b.toFixed(6),
      sampling_policy:out.sampling_policy,
      unique_target_windows:numberOrNull(s.unique_target_windows,n),
      venue_count:numberOrNull(s.venue_count,20),
      within_target_candle_pairs:numberOrNull(s.within_target_candle_pairs,n),
      minimum_lead_seconds:typeof s.minimum_lead_seconds==='number'&&Number.isFinite(s.minimum_lead_seconds)&&s.minimum_lead_seconds>0&&s.minimum_lead_seconds<=7200?+s.minimum_lead_seconds.toFixed(3):null,
      outcome_clock:s.outcome_clock==='target_5m_candle_close'?s.outcome_clock:null,
      market_gain:finiteOrNull(s.market_gain,1),
      champion_family:typeof s.champion_family==='string'&&/^[a-z][a-z0-9_-]{1,79}$/.test(s.champion_family)?s.champion_family:null,
      champion_promoted_at:isoOrNull(s.champion_promoted_at),
      champion_market_gain:finiteOrNull(s.champion_market_gain,1),
      after_cost_qualified:false,sample_bounded:true};
  }).filter(Boolean);
  return out;
}

// Live grading (2026-11-24): interim, read-only grades for in-flight
// pre-registered tests, computed bot-side from recorded state. The
// frozen evaluators remain the only verdict sources; this cleaner only
// bounds and whitelists what the board may render.
function cleanLiveGrading(value){
  if(!value||typeof value!=='object')return {status:'read_unavailable',tests:[],completed_tests:[],live_model:null};
  // Scores, confidence bounds and net outcomes are signed and often much
  // smaller than a cent. The operations-metric helper rejects negatives
  // and rounds to two decimals; using it here erased improvements/losses.
  const num=(v)=>typeof v==='number'&&Number.isFinite(v)&&Math.abs(v)<=1000000?+v.toFixed(6):null;
  const probability=(v)=>typeof v==='number'&&Number.isFinite(v)&&v>=0&&v<=1?+v.toFixed(6):null;
  const cnt=(v)=>numberOrNull(v,100000000);
  const str=(v,m)=>typeof v==='string'?v.slice(0,m):null;
  const ci=(e)=> (e&&typeof e==='object')?{lower:num(e.lower),upper:num(e.upper),days:cnt(e.days)}:null;
  const floors=(f)=>{
    if(!f||typeof f!=='object')return {};
    const out={};
    for(const k of Object.keys(f).slice(0,8)){
      const e=f[k];
      if(e&&typeof e==='object')out[k]={have:cnt(e.have),need:cnt(e.need)};
    }
    return out;
  };
  const legs=(l)=>{
    if(!l||typeof l!=='object')return {};
    const out={};
    for(const k of Object.keys(l).slice(0,8)){
      const e=l[k];
      if(!e||typeof e!=='object')continue;
      out[k]={value:num(e.value),bar:num(e.bar),first:num(e.first),second:num(e.second),
        first_n:cnt(e.first_n),second_n:cnt(e.second_n),ci95:ci(e.ci95),
        passing_now:e.passing_now===true,rule:str(e.rule,220)};
    }
    return out;
  };
  const perAsset=(p)=>{
    if(!p||typeof p!=='object')return {};
    const out={};
    for(const k of Object.keys(p).slice(0,8)){
      const e=p[k];
      if(!e||typeof e!=='object')continue;
      out[k]={n:cnt(e.n),calls:cnt(e.calls),wins:cnt(e.wins),
        net_sum:num(e.net_sum),delta_log_loss:num(e.delta_log_loss),
        delta_brier:num(e.delta_brier),mean_net:num(e.mean_net),
        call_mean_net:num(e.call_mean_net)};
    }
    return out;
  };
  const excl=(x)=>{
    if(!x||typeof x!=='object')return {};
    const out={};
    for(const k of Object.keys(x).slice(0,20)){
      const v=x[k];
      if(v&&typeof v==='object'){
        const inner={};
        for(const k2 of Object.keys(v).slice(0,20))inner[k2]=cnt(v[k2]);
        out[k]=inner;
      }else out[k]=cnt(v);
    }
    return out;
  };
  const grade=(g)=>{
    if(!g||typeof g!=='object')return null;
    return {settled:cnt(g.settled),unique_target_windows:cnt(g.unique_target_windows),
      delta_log_loss:num(g.delta_log_loss),
      delta_log_loss_ci95:ci(g.delta_log_loss_ci95),delta_brier:num(g.delta_brier),
      delta_brier_ci95:ci(g.delta_brier_ci95),accuracy:probability(g.accuracy),
      baseline_accuracy:probability(g.baseline_accuracy),days:cnt(g.days)};
  };
  const cleanRecentCalls=(list)=>{
    if(!Array.isArray(list))return null;
    const out=[];
    for(const r of list.slice(0,25)){
      if(!r||typeof r!=='object')continue;
      out.push({
        call_id:str(r.call_id,90),asset:str(r.asset,10),venue:str(r.venue,20),
        window_open:isoOrNull(r.window_open),window_close:isoOrNull(r.window_close),
        call_at:isoOrNull(r.call_at),
        direction:(r.direction==='up'||r.direction==='down')?r.direction:null,
        entry_price:probability(r.entry_price),
        target_line:num(r.target_line),
        status:(r.status==='open'||r.status==='graded')?r.status:null,
        outcome:(r.outcome==='up'||r.outcome==='down')?r.outcome:null,
        won:typeof r.won==='boolean'?r.won:null,
        net_per_call:num(r.net_per_call)});
    }
    return out;
  };
  const cleanTest=(t)=>{return {
      id:str(t.id,40),title:str(t.title,80),kind:str(t.kind,30),venue:str(t.venue,30),
      status:str(t.status,40),verdict:str(t.verdict,20),
      floors:floors(t.floors),legs:legs(t.legs),
      calls:(t.calls&&typeof t.calls==='object')?{n:cnt(t.calls.n),mean_net:num(t.calls.mean_net),win_rate:probability(t.calls.win_rate)}:null,
      observations:cnt(t.observations),
      per_asset:perAsset(t.per_asset),
      coverage:(t.coverage&&typeof t.coverage==='object')?{
        windows_seen:cnt(t.coverage.windows_seen),
        window_exclusions:excl(t.coverage.window_exclusions),
        observation_exclusions:excl(t.coverage.observation_exclusions),
        exclusions:excl(t.coverage.exclusions),
        fee_verified_rate:probability(t.coverage.fee_verified_rate)}:null,
      accrual_deadline:isoOrNull(t.accrual_deadline),
      days_to_deadline:cnt(t.days_to_deadline),
      day_block_interval:ci(t.day_block_interval),
      win_rate:probability(t.win_rate),
      registered:(t.registered&&typeof t.registered==='object')?{
        band:Array.isArray(t.registered.band)?t.registered.band.slice(0,2).map(probability):null,
        deadline:str(t.registered.deadline,20),rule:str(t.registered.rule,300)}:null,
      live_counters:null,
      recent_calls:cleanRecentCalls(t.recent_calls),
      note:str(t.note,500)
    };};
  const cleanTests=(list)=>{const out=[];
    for(const t of (Array.isArray(list)?list.slice(0,8):[])){
      if(!t||typeof t!=='object')continue;
      out.push(cleanTest(t));
    }
    return out;};
  const tests=cleanTests(value.tests);
  // Finished tests (a frozen verdict has been issued) ride in their own
  // completed record, out of the active list; same cleaning as tests.
  const completedTests=cleanTests(value.completed_tests);
  const lm=(value.live_model&&typeof value.live_model==='object')?value.live_model:null;
  let perHorizon={};
  if(lm&&lm.per_horizon_7d&&typeof lm.per_horizon_7d==='object'){
    for(const k of Object.keys(lm.per_horizon_7d).slice(0,6))perHorizon[k]=grade(lm.per_horizon_7d[k]);
  }
  const cb=(value.candidates&&typeof value.candidates==='object')?value.candidates:null;
  const cleanCand=(c)=>{return {
        id:str(c.id,60),display:str(c.display,90),screen:str(c.screen,10),
        status:str(c.status,30),verdict:str(c.verdict,10),
        graded_rows:cnt(c.graded_rows),calls:cnt(c.calls),days:cnt(c.days),
        blocker:str(c.blocker,300),progress:str(c.progress,90),
        grading_version:str(c.grading_version,60),
        cluster_unit:c.cluster_unit==='asset_target_clock'?c.cluster_unit:null,
        floors:floors(c.floors),evaluated_at:isoOrNull(c.evaluated_at)};};
  const cleanCands=(list)=>{const out=[];
    for(const c of (Array.isArray(list)?list.slice(0,40):[])){
      if(!c||typeof c!=='object')continue;
      out.push(cleanCand(c));
    }
    return out;};
  const candList=cb?cleanCands(cb.candidates):[];
  // Killed candidates ride in the stopped archive record, out of the
  // active grading table; same cleaning as active candidates.
  const stoppedList=cb?cleanCands(cb.stopped_candidates):[];
  const candCounts=(cb&&cb.counts&&typeof cb.counts==='object')?{
    total:cnt(cb.counts.total),passed:cnt(cb.counts.passed),
    killed:cnt(cb.counts.killed),not_measurable:cnt(cb.counts.not_measurable),
    data_blocked:cnt(cb.counts.data_blocked),evaluated:cnt(cb.counts.evaluated)}:null;
  return {
    schema:str(value.schema,40),
    computed_at:isoOrNull(value.computed_at),
    status:str(value.status,40),
    tests,
    completed_tests:completedTests,
    live_model:lm?{id:'live_model',title:str(lm.title,90),status:str(lm.status,40),
      role:str(lm.role,20),qualified:lm.qualified===true,
      baseline_kind:lm.baseline_kind==='smoothed_historical_up_rate'?lm.baseline_kind:null,
      last_24h:grade(lm.last_24h),last_7d:grade(lm.last_7d),
      per_horizon_7d:perHorizon,note:str(lm.note,400)}:null,
    candidates:cb?{status:str(cb.status,30),snapshot_at:isoOrNull(cb.snapshot_at),
      counts:candCounts,candidates:candList,stopped_candidates:stoppedList,
      note:str(cb.note,300)}:null
  };
}


function cleanForwardCalls(value){
 const empty={status:'read_unavailable',captured_at:null,window_hours:6,rows:[],rows_per_scope:3,not_trading_calls:true};
 if(!value||!['observed','no_recent_forecasts'].includes(value.status))return empty;
 const captured=isoOrNull(value.captured_at);
 if(!captured||value.window_hours!==6||!Array.isArray(value.rows))return empty;
 const counts={},rows=[];
 for(const x of value.rows.slice(0,36)){
   if(!x||!['BTC','ETH','SOL','XRP'].includes(x.asset)||![5,15,60].includes(x.horizon))continue;
   const key=x.asset+':'+x.horizon;
   if((counts[key]||0)>=3||typeof x.venue!=='string'||!/^[a-z0-9_-]{2,28}$/.test(x.venue)
     ||typeof x.quote!=='string'||!/^[A-Z]{2,8}$/.test(x.quote))continue;
   const issued=isoOrNull(x.issued_at),target=isoOrNull(x.target_close_at),
     opened=isoOrNull(x.target_opened_at),
     settled=x.settled_at==null?null:isoOrNull(x.settled_at);
   if(!issued||!target||!opened||(x.settled_at!=null&&!settled)
      ||Date.parse(target)-Date.parse(opened)!==300000
      ||Date.parse(target)<=Date.parse(issued)
      ||Date.parse(issued)>Date.parse(captured)+120000
      ||Date.parse(captured)-Date.parse(issued)>6*3600000)continue; // 6h admission matches the window_hours===6 contract and the UI label
   if(typeof x.probability_up!=='number'||typeof x.baseline_up!=='number'
      ||!Number.isFinite(x.probability_up)||!Number.isFinite(x.baseline_up)
      ||x.probability_up<0||x.probability_up>1||x.baseline_up<0||x.baseline_up>1)continue;
   const direction=x.probability_up>0.5?'UP':x.probability_up<0.5?'DOWN':'NEUTRAL';
   if(x.direction!==direction||!['open','awaiting_settlement','settled','ungraded'].includes(x.status))continue;
   // Preserve original host event clock: an open target cannot have closed yet,
   // and a settled/ungraded/awaiting target cannot claim a future close.
   const closeTime=Date.parse(target),captureTime=Date.parse(captured);
   if((x.status==='open'&&closeTime<=captureTime)||
      (x.status!=='open'&&closeTime>captureTime))continue;
   if(x.status==='settled'&&!(x.outcome_up===0||x.outcome_up===1))continue;
   if(x.status!=='settled'&&x.outcome_up!==null)continue;
   if(x.status==='settled'&&(!settled||Date.parse(settled)<closeTime
      ||Date.parse(settled)-captureTime>120000))continue;
   if(x.status!=='settled'&&settled!==null)continue;
   if(typeof x.lead_seconds!=='number'||!Number.isFinite(x.lead_seconds)
      ||x.lead_seconds<=0||x.lead_seconds>7200)continue;
   // Additive optional prices: the line the call is judged against and
   // the recorded settlement close. Absent (older publisher) or invalid
   // values become null — the row survives and the board renders
   // "not recorded". A settlement price is only kept once settled.
   const priceOrNull=v=>(typeof v==='number'&&Number.isFinite(v)&&v>0&&v<1e9)
     ?+v.toFixed(6):null;
   const linePrice=priceOrNull(x.line_price);
   const settledPrice=(x.status==='settled'||x.status==='ungraded')
     ?priceOrNull(x.settled_price):null;
   counts[key]=(counts[key]||0)+1;rows.push({
     asset:x.asset,horizon:x.horizon,venue:x.venue,quote:x.quote,
     issued_at:issued,target_opened_at:opened,target_close_at:target,
     settled_at:x.status==='settled'?settled:null,
     line_price:linePrice,settled_price:settledPrice,
     probability_up:+x.probability_up.toFixed(6),baseline_up:+x.baseline_up.toFixed(6),
     direction,status:x.status,lead_seconds:+x.lead_seconds.toFixed(2),
     outcome_up:x.status==='settled'?x.outcome_up:null,
     model_version:'prospective-logistic-persistent-v3'
   });
 }
 return {status:rows.length?'observed':value.status==='no_recent_forecasts'?'no_recent_forecasts':'read_unavailable',
   captured_at:captured,window_hours:6,rows_per_scope:3,rows,not_trading_calls:true};
}

function cleanPaperChecks(v){
  if(!v||typeof v!=='object')return null;
  const keys=['future_outcomes','beats_baselines','quote_coverage','after_cost_paper','valid_records'];
  const out={};
  for(const k of keys){if(typeof v[k]!=='boolean')return null;out[k]=v[k];}
  return out;
}
function cleanPaperScopeRow(v){
  if(!v||typeof v!=='object')return null;
  if(!['BTC','ETH','SOL','XRP'].includes(v.asset)||![5,15,60].includes(v.horizon_minutes)
     ||typeof v.venue!=='string'||!/^[a-z0-9_-]{2,28}$/.test(v.venue)
     ||typeof v.quote!=='string'||!/^[A-Z]{2,8}$/.test(v.quote)
     ||typeof v.fresh!=='boolean'||typeof v.qualified_paper!=='boolean')return null;
  const checks=cleanPaperChecks(v.checks);
  if(!checks||typeof v.quote_coverage!=='number'||!Number.isFinite(v.quote_coverage)
     ||v.quote_coverage<0||v.quote_coverage>1)return null;
  const row={asset:v.asset,venue:v.venue,quote:v.quote,horizon_minutes:v.horizon_minutes,
    fresh:v.fresh,targets:numberOrNull(v.targets),days:numberOrNull(v.days),
    eligible_quotes:numberOrNull(v.eligible_quotes),closed_quotes:numberOrNull(v.closed_quotes),
    quote_coverage:+v.quote_coverage.toFixed(4),
    missing_quote_windows:numberOrNull(v.missing_quote_windows),
    qualified_paper:v.qualified_paper,checks,does_not_prove_real_fills:true};
  if(row.targets===null||row.days===null||row.eligible_quotes===null||row.closed_quotes===null)return null;
  if(Number.isSafeInteger(v.trades)&&v.trades>=0&&v.trades<=10000000)row.trades=v.trades;
  if(typeof v.gain==='number'&&Number.isFinite(v.gain)&&Math.abs(v.gain)<=10)row.gain=+v.gain.toFixed(6);
  if(typeof v.severe_lower_bps==='number'&&Number.isFinite(v.severe_lower_bps)&&Math.abs(v.severe_lower_bps)<=100000)row.severe_lower_bps=+v.severe_lower_bps.toFixed(6);
  if(['promoted_paper','demoted','held'].includes(v.promotion_status))row.promotion_status=v.promotion_status;
  return row;
}
function cleanPaperProof(p){
  const out={status:'unavailable',evaluated_scopes:null,fresh_scopes:null,qualified_paper_scopes:null,
    best_exact_source:null,
    does_not_prove_real_fills:true};
  if(!p||typeof p!=='object')return out;
  if(['recorded','no_evaluations','unavailable'].includes(p.status))out.status=p.status;
  out.evaluated_scopes=numberOrNull(p.evaluated_scopes);
  out.fresh_scopes=numberOrNull(p.fresh_scopes);
  out.qualified_paper_scopes=numberOrNull(p.qualified_paper_scopes);
  out.best_exact_source=cleanPaperScopeRow(p.best_exact_source);
  return out;
}
function cleanModelArtifacts(v){
  // The publisher already reduced host lineage to sanitized identities;
  // the receiver only re-validates shape, never re-derives digests.
  const out={status:'unavailable',baseline_comparator:null,incumbent:null};
  if(!v||typeof v!=='object'||v.status!=='recorded')return out;
  const inc=v.baseline_comparator!=null?v.baseline_comparator:v.incumbent,sha=x=>typeof x==='string'&&/^[0-9a-f]{12}$/.test(x)?x:null;
  if(inc&&typeof inc==='object'){
    const lab=inc.lab&&typeof inc.lab==='object'?inc.lab:{};
    out.status='recorded';
    const cleaned={family:'prospective-logistic-persistent-v3 — baseline (unqualified)',
      model_version:typeof inc.model_version==='string'&&/^[a-z][a-z0-9-]{1,79}$/.test(inc.model_version)?inc.model_version:null,
      serving_status:['serving','unverified'].includes(inc.serving_status)?inc.serving_status:'unverified',
      lineage_status:['weight_updates_observed','no_recent_weight_change_proven','insufficient_comparable_snapshots','no_lineage'].includes(inc.lineage_status)?inc.lineage_status:'unknown',
      weights_sha256_prefix:sha(inc.weights_sha256_prefix),
      seed_sha256_prefix:sha(inc.seed_sha256_prefix),
      online_training_updates:numberOrNull(inc.online_training_updates),
      sampled_forecasts:numberOrNull(inc.sampled_forecasts),
      sampled_streams:numberOrNull(inc.sampled_streams),
      verified_weight_updates:numberOrNull(inc.verified_weight_updates),
      lab:{status:['not_initialized','recorded','no_saved_learners'].includes(lab.status)?lab.status:'unknown',
        sampled_streams:numberOrNull(lab.sampled_streams),
        streams_with_training_updates:numberOrNull(lab.streams_with_training_updates),
        latest_checkpoint_at:isoOrNull(lab.latest_checkpoint_at)},
      proves_improvement:false};
    out.baseline_comparator=cleaned;
    out.incumbent=cleaned;
  }
  return out;
}
function cleanResearchLoop(v){
  const out={status:'unavailable',enabled:null,drive_folder_ids_present:null,recent_by_status:{},recent_submitted_to_drive:null};
  if(!v||typeof v!=='object')return out;
  if(['recorded','unavailable'].includes(v.status))out.status=v.status;
  if(typeof v.enabled==='boolean')out.enabled=v.enabled;
  if(typeof v.drive_folder_ids_present==='boolean')out.drive_folder_ids_present=v.drive_folder_ids_present;
  if(v.recent_by_status&&typeof v.recent_by_status==='object')
    for(const [k,count] of Object.entries(v.recent_by_status).slice(0,16))
      if(/^[a-z][a-z0-9_-]{2,40}$/.test(k)&&Number.isSafeInteger(count)&&count>=0&&count<=16)out.recent_by_status[k]=count;
  out.recent_submitted_to_drive=numberOrNull(v.recent_submitted_to_drive);
  return out;
}
function cleanPerpContexts(v){
  const out={status:'unavailable',venues:[]};
  if(!v||typeof v!=='object')return out;
  if(['recorded','no_records','not_initialized','read_unavailable','unavailable'].includes(v.status))out.status=v.status;
  for(const r of Array.isArray(v.venues)?v.venues.slice(0,12):[]){
    if(!r||typeof r.venue!=='string'||!/^[a-z0-9_-]{2,28}$/.test(r.venue))continue;
    out.venues.push({venue:r.venue,
      rows_24h:numberOrNull(r.rows_24h,10000000),
      contracts:numberOrNull(r.contracts,10000),
      latest_observed_at:isoOrNull(r.latest_observed_at)});
  }
  return out;
}
function cleanVenueStreams(v){
  const out={status:'unavailable',venues:[]};
  if(!v||typeof v!=='object')return out;
  if(['recorded','no_records','not_initialized','read_unavailable','unavailable'].includes(v.status))out.status=v.status;
  for(const r of Array.isArray(v.venues)?v.venues.slice(0,24):[]){
    if(!r||typeof r.venue!=='string'||!/^[a-z0-9_-]{2,28}$/.test(r.venue))continue;
    out.venues.push({venue:r.venue,
      streams:numberOrNull(r.streams,10000),
      candles_24h:numberOrNull(r.candles_24h,10000000),
      latest_observed_at:isoOrNull(r.latest_observed_at)});
  }
  return out;
}
function cleanXmarketQuotes(v){
  const out={status:'unavailable',window_start:null,captured_at:null,scopes:[],
    counts_are_independent_targets:false,does_not_prove_prediction_edge:true};
  if(!v||typeof v!=='object')return out;
  if(['recorded','no_fitted_scopes','read_unavailable'].includes(v.status))out.status=v.status;
  out.window_start=isoOrNull(v.window_start);
  out.captured_at=isoOrNull(v.captured_at);
  const grouped={};
  for(const r of Array.isArray(v.scopes)?v.scopes:[]){
    if(!r||!['BTC','ETH','SOL','XRP'].includes(r.asset)||![5,15,60].includes(r.horizon_minutes)
       ||typeof r.venue!=='string'||!/^[a-z0-9_-]{2,28}$/.test(r.venue)
       ||typeof r.quote!=='string'||!/^[A-Z]{2,8}$/.test(r.quote))continue;
    const key=r.asset+':'+r.horizon_minutes;
    const agg=grouped[key]||(grouped[key]={asset:r.asset,horizon:r.horizon_minutes,
      forecast_rows:0,decisive_forecast_rows:0,entry_rows:0,closed_exit_rows:0,missed_exit_rows:0,
      elapsed_unmatched_decisive_rows:0,latest_entry_at:null,latest_exit_at:null,venues:[]});
    for(const f of ['forecast_rows','decisive_forecast_rows','entry_rows','closed_exit_rows','missed_exit_rows','elapsed_unmatched_decisive_rows']){
      const n=numberOrNull(r[f]);if(n!==null)agg[f]+=n;
    }
    for(const [src,tgt] of [['latest_entry_at','latest_entry_at'],['latest_exit_at','latest_exit_at']]){
      const stamp=isoOrNull(r[src]);
      if(stamp!==null&&(agg[tgt]===null||stamp>agg[tgt]))agg[tgt]=stamp;
    }
    agg.venues.push({venue:r.venue,quote:r.quote,entry_rows:numberOrNull(r.entry_rows),
      closed_exit_rows:numberOrNull(r.closed_exit_rows),missed_exit_rows:numberOrNull(r.missed_exit_rows)});
  }
  out.scopes=Object.values(grouped).map(a=>({...a,venues:a.venues.sort((x,y)=>x.venue.localeCompare(y.venue))}))
    .sort((a,b)=>a.asset.localeCompare(b.asset)||a.horizon-b.horizon).slice(0,5);
  return out;
}
function cleanXmarketWatchdog(v){
  const out={status:'unavailable',operational_status:'unverified',census_status:null,scope_checked_at:null,
    scope_age_seconds:null,watchdog_checked_at:null,boot_started_at:null,fitted_scopes:null,
    issuing_scopes:null,silent_scopes:null,open_silence_incidents:null,resolved_silence_incidents:null,
    scopes:[],does_not_prove_prediction_edge:true};
  if(!v||typeof v!=='object')return out;
  if(['fresh','stale_or_boot_unverified','not_recorded','read_unavailable'].includes(v.status))out.status=v.status;
  if(['healthy','degraded','pending','unverified'].includes(v.operational_status))out.operational_status=v.operational_status;
  if(['recorded','not_initialized'].includes(v.census_status))out.census_status=v.census_status;
  out.scope_checked_at=isoOrNull(v.scope_checked_at);
  out.scope_age_seconds=numberOrNull(v.scope_age_seconds);
  out.watchdog_checked_at=isoOrNull(v.watchdog_checked_at);
  out.boot_started_at=isoOrNull(v.boot_started_at);
  for(const f of ['fitted_scopes','issuing_scopes','silent_scopes','open_silence_incidents','resolved_silence_incidents'])out[f]=numberOrNull(v[f]);
  for(const r of Array.isArray(v.scopes)?v.scopes.slice(0,12):[]){
    if(!r||!['BTC','ETH','SOL','XRP'].includes(r.asset)||![5,15,60].includes(r.horizon_minutes)
       ||!['invalid_import_clock','import_grace','insufficient_incumbents','issuing','silent'].includes(r.status))continue;
    out.scopes.push({asset:r.asset,horizon:r.horizon,status:r.status,
      shadow_rows:numberOrNull(r.shadow_rows)});
  }
  out.scopes.sort((a,b)=>a.asset.localeCompare(b.asset)||a.horizon-b.horizon);
  return out;
}

const SOURCE_NAMES=['discloud_forecast','discloud_learning','postgres','drive',
 'github','performance'];
const SOURCE_STATUSES=['ok','unreachable','auth_failed','failed_read','no_records',
 'measured_zero','not_configured','stale'];
const COLLECTION_EVENTS=['schedule','workflow_dispatch','push','workflow_run','repository_dispatch','unknown'];
const ATTEMPT_OUTCOMES=['accepted','failed','coalesced'];

function cleanDispatchType(value){
  return typeof value==='string'&&/^[a-z0-9-]{1,60}$/.test(value)?value:null;
}

// The scheduled cadence record (WS1 A5): GitHub cron delivery for the
// receipt workflow stopped landing after 2026-11-22 (the workflow file
// is unchanged; GitHub schedule delivery on this repo is starved), and
// the cadence has been carried since by the external keepalive's
// repository_dispatch — a scheduled mechanism by design, per the
// workflow's own trigger comments. A keepalive dispatch attempt IS the
// scheduled attempt; the entry keeps its real event and dispatch_type,
// so the record never claims a GitHub cron fired when one did not. If
// the keepalive itself stops, the record goes stale again and the
// board's scheduled-attempt alert correctly returns.
const KEEPALIVE_DISPATCH_TYPE='evidence-receipt-keepalive';
function isScheduledCadence(entry){
  return entry.event==='schedule'
    ||(entry.event==='repository_dispatch'
       &&entry.dispatch_type===KEEPALIVE_DISPATCH_TYPE);
}

function cleanCollection(value){
  if(!value||typeof value!=='object')return null;
  if(!COLLECTION_EVENTS.includes(value.event))return null;
  const runId=typeof value.run_id==='string'&&/^\d{5,18}$/.test(value.run_id)?value.run_id:null;
  const attempt=Number.isSafeInteger(value.run_attempt)&&value.run_attempt>=1&&value.run_attempt<=100?value.run_attempt:null;
  const at=isoOrNull(value.attempted_at);
  if(!at)return null;
  return {event:value.event,dispatch_type:cleanDispatchType(value.dispatch_type),
    run_id:runId,run_attempt:attempt,
    attempted_at:at,coalesced:value.coalesced===true};
}

function cleanTrainingRun(r){
  const n=r&&r.id;
  if(!Number.isSafeInteger(n)||n<1||n>999999999999999)return null;
  return {id:n,name:String(r.name||'').slice(0,120),
    event:String(r.event||'unknown').slice(0,45),
    status:['queued','in_progress','completed','waiting','pending'].includes(r.status)?r.status:'unknown',
    conclusion:['success','failure','cancelled','skipped','neutral','timed_out','action_required','stale',null].includes(r.conclusion)?r.conclusion:'unknown',
    head_sha:typeof r.head_sha==='string'&&/^[0-9a-fA-F]{40}$/.test(r.head_sha)?r.head_sha.toLowerCase():null,
    created_at:isoOrNull(r.created_at),updated_at:isoOrNull(r.updated_at),
    html_url:'https://github.com/UglyGameFace/RivaL/actions/runs/'+n,
    run_attempt:Number.isSafeInteger(r.run_attempt)?r.run_attempt:null};
}

function cleanTraining(value){
  // The living training feed (WS1 A5): the receipt publisher reads the
  // archive training workflow's own runs and carries the newest here.
  // verified_at must be a real run stamp from that read — anything
  // missing or malformed drops the whole section, and the stored feed
  // keeps its last good snapshot rather than serving a guess.
  if(!value||typeof value!=='object')return null;
  if(value.version!==2||value.source!=='github_actions_archive_model_training')return null;
  if(value.workflow!=='archive-model-training.yml')return null;
  const verified=isoOrNull(value.verified_at);
  if(!verified)return null;
  const latest=cleanTrainingRun(value.latest_run);
  if(!latest||latest.updated_at!==verified)return null;
  const recent=(Array.isArray(value.recent_runs)?value.recent_runs:[])
    .slice(0,3).map(cleanTrainingRun).filter(Boolean);
  return {version:2,source:value.source,workflow:value.workflow,
    verified_at:verified,captured_at:isoOrNull(value.captured_at),
    latest_run:latest,recent_runs:recent};
}

function sanitizeReason(reason){
  // Reduce a malformed reason string to the allowlisted shape so its source
  // can still be reported (F12); returns null when nothing salvageable
  // remains. Never used for display beyond the sanitized token itself.
  if(typeof reason!=='string')return null;
  const clean=reason.toLowerCase().replace(/[^a-z0-9_]+/g,'_')
    .replace(/^_+|_+$/g,'').slice(0,80);
  return clean||null;
}

function cleanSources(value){
  if(!value||typeof value!=='object')return null;
  const out={};
  for(const name of SOURCE_NAMES){
    const entry=value[name];
    if(!entry||typeof entry!=='object')continue;
    if(!SOURCE_STATUSES.includes(entry.status))continue;
    let status=entry.status,reason=null;
    if(entry.reason!==null&&entry.reason!==undefined){
      if(typeof entry.reason==='string'&&/^[a-z0-9_]{1,80}$/.test(entry.reason)){
        reason=entry.reason;
      }else{
        // A source with a malformed reason is a failed read, not an unknown
        // source: keep it in the failure count with a sanitized reason.
        status='failed_read';
        reason=sanitizeReason(entry.reason)||'malformed_reason';
      }
    }
    const checked=isoOrNull(entry.checked_at);
    const fresh=Number.isSafeInteger(entry.freshness_seconds)&&entry.freshness_seconds>=60&&entry.freshness_seconds<=604800?entry.freshness_seconds:null;
    out[name]={status,reason,checked_at:checked,freshness_seconds:fresh};
  }
  return Object.keys(out).length?out:null;
}

function cleanAttempt(value){
  if(!value||typeof value!=='object'||value.kind!=='collection-attempt')return null;
  if(!COLLECTION_EVENTS.includes(value.event))return null;
  if(!ATTEMPT_OUTCOMES.includes(value.outcome))return null;
  const at=isoOrNull(value.attempted_at);
  if(!at)return null;
  const runId=typeof value.run_id==='string'&&/^\d{5,18}$/.test(value.run_id)?value.run_id:null;
  const attempt=Number.isSafeInteger(value.run_attempt)&&value.run_attempt>=1&&value.run_attempt<=100?value.run_attempt:null;
  const reason=value.reason===null||value.reason===undefined?null:
    (typeof value.reason==='string'&&/^[a-z0-9_]{1,80}$/.test(value.reason)?value.reason:null);
  if(value.reason!==null&&value.reason!==undefined&&reason===null)return null;
  return {event:value.event,dispatch_type:cleanDispatchType(value.dispatch_type),
    run_id:runId,run_attempt:attempt,
    attempted_at:at,outcome:value.outcome,reason};
}

function rollupSourceHealth(previous,cleanedSources,receivedAt){
  const health=(previous&&typeof previous==='object')?previous:{};
  // Retired sources keep no health entry: a source the publisher no longer
  // emits must stop failing (and alerting) instead of freezing at its last
  // failure forever.
  for(const key of Object.keys(health)){
    if(!SOURCE_NAMES.includes(key))delete health[key];
  }
  if(!cleanedSources)return health;
  for(const name of SOURCE_NAMES){
    const entry=cleanedSources[name];
    if(!entry)continue;
    const prev=(health[name]&&typeof health[name]==='object')?health[name]:{};
    if(entry.status==='ok'){
      health[name]={status:'ok',reason:null,
        last_success_at:entry.checked_at||receivedAt,
        last_error_at:prev.last_error_at||null,
        last_reason:prev.last_reason||null,
        consecutive_failures:0,
        freshness_seconds:entry.freshness_seconds||null};
    }else{
      health[name]={status:entry.status,reason:entry.reason||null,
        last_success_at:prev.last_success_at||null,
        last_error_at:entry.checked_at||receivedAt,
        last_reason:entry.reason||null,
        consecutive_failures:(Number.isSafeInteger(prev.consecutive_failures)?prev.consecutive_failures:0)+1,
        freshness_seconds:entry.freshness_seconds||null};
    }
  }
  return health;
}

function appendAttempt(history,entry){
  const entries=Array.isArray(history)?history.filter(e=>e&&typeof e==='object'):[];
  entries.push(entry);
  entries.sort((a,b)=>Date.parse(a.attempted_at||0)-Date.parse(b.attempted_at||0));
  return entries.slice(-72);
}

/* Bookkeeping consolidation (2026-11-19): the free KV tier allows 1,000
   writes/day and this worker outgrew it — one accepted receipt cost 9
   puts, and the daily counter died mid-morning ('KV put() limit exceeded
   for the day' at the first ingest put; every ingest then 500'd and the
   board froze on stale data). The five small bookkeeping records — last
   attempt, last publication, last schedule attempt, source health,
   attempt history — now live in ONE value written once per ingest or
   attempt post. Reads fall back to the legacy keys so state written
   before this deploy carries over; the legacy keys are never written
   again. The per-run full-receipt archive (run:<id>) was write-only —
   nothing ever read it — and is gone. */

/* Storage layer — D1 primary, KV legacy fallback (2026-11-22).
   KV's free tier allows only 1,000 writes/day and this worker's designed
   steady state (a receipt every ~10 minutes, several values per receipt)
   lives at 60-90% of that cap, so any busy day exhausts it and the board
   freezes (2026-11-19, and again 2026-11-22 at ~90% by mid-afternoon).
   D1's free tier allows 100,000 rows written/day — the same workload is
   ~0.5% of the cap. All values keep their exact key names and JSON shapes;
   only the backend changes. When the EVIDENCE_DB (D1) binding exists,
   writes go to D1 ONLY (never KV — that is the point of the migration)
   and reads try D1 first, falling back to KV so every value written
   before the migration (latest, metrics-series, github-snapshot,
   bookkeeping, the legacy bookkeeping keys, the seeded training report)
   stays readable until D1 holds its own copy. With no D1 binding the
   worker behaves exactly as before on KV alone, so this code is safe to
   deploy before the binding exists. The table is created by the worker
   itself (CREATE TABLE IF NOT EXISTS on first use), so setup is only:
   create the D1 database and bind it as EVIDENCE_DB. D1 rows have no
   TTL; the one expiring KV user (alert-throttle:) checks its own
   timestamp on read, so a lingering row is harmless. */
let storeTableReady=null;
function d1Db(env){
  return env&&env.EVIDENCE_DB&&typeof env.EVIDENCE_DB.prepare==='function'
    ?env.EVIDENCE_DB:null;
}
async function ensureStoreTable(env){
  const db=d1Db(env);if(!db)return false;
  if(!storeTableReady){
    storeTableReady=db.prepare(
      'CREATE TABLE IF NOT EXISTS evidence_store '+
      '(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)'
    ).run().then(()=>true,err=>{storeTableReady=null;throw err;});
  }
  return storeTableReady;
}
async function storeGetJson(env,key){
  const db=d1Db(env);
  if(db){
    try{
      if(await ensureStoreTable(env)){
        const row=await db.prepare(
          'SELECT value FROM evidence_store WHERE key=?').bind(key).first();
        if(row&&typeof row.value==='string'){
          try{return JSON.parse(row.value);}catch(_){return null;}
        }
      }
    }catch(_){/* D1 read failed; the KV fallback below answers */}
  }
  if(env&&env.EVIDENCE_KV)return env.EVIDENCE_KV.get(key,'json');
  return null;
}
async function storePut(env,key,value){
  const db=d1Db(env);
  if(db){
    await ensureStoreTable(env);
    await db.prepare(
      'INSERT INTO evidence_store (key,value,updated_at) VALUES (?,?,?) '+
      'ON CONFLICT(key) DO UPDATE SET value=excluded.value, '+
      'updated_at=excluded.updated_at')
      .bind(key,String(value),new Date().toISOString()).run();
    return;
  }
  return env.EVIDENCE_KV.put(key,value);
}
const BOOKKEEPING_KEY='bookkeeping';
async function readBookkeeping(env){
  const stored=await storeGetJson(env,BOOKKEEPING_KEY);
  if(stored&&typeof stored==='object')return{
    last_attempt:stored.last_attempt||null,
    last_publication:stored.last_publication||null,
    last_schedule_attempt:stored.last_schedule_attempt||null,
    source_health:(stored.source_health&&typeof stored.source_health==='object')?stored.source_health:{},
    attempt_history:Array.isArray(stored.attempt_history)?stored.attempt_history:[]};
  const [lastAttempt,lastPublication,lastSchedule,health,history]=await Promise.all([
    storeGetJson(env,'last-attempt'),
    storeGetJson(env,'last-publication'),
    storeGetJson(env,'last-schedule-attempt'),
    storeGetJson(env,'source-health'),
    storeGetJson(env,'attempt-history')]);
  return{last_attempt:lastAttempt||null,last_publication:lastPublication||null,
    last_schedule_attempt:lastSchedule||null,
    source_health:(health&&typeof health==='object')?health:{},
    attempt_history:Array.isArray(history)?history:[]};
}
function writeBookkeeping(env,book){
  return storePut(env,BOOKKEEPING_KEY,JSON.stringify(book));
}

function build(payload,identity){
  if(!payload||payload.schema_version!==1||typeof payload!=='object')throw Error('invalid_schema');
  const received=new Date().toISOString(),at=isoOrNull(payload.captured_at);
  if(!at)throw Error('invalid_capture_timestamp');
  // Reject captures dated in the future beyond a 5-minute clock-skew
  // allowance: a future-dated receipt would otherwise become "latest" and
  // block every honestly-dated receipt until its date passes (the stored
  // receipt is only replaced when the new one is newer). The 24h past
  // bound is unchanged.
  const captureAgeMs=Date.now()-Date.parse(at);
  if(captureAgeMs<-300000||captureAgeMs>86400000)throw Error('invalid_capture_timestamp');
  const h=payload.host||{},db=payload.database||{},d=payload.drive||{};
  const reports=Array.isArray(d.reports)?d.reports.slice(0,12):[];
  const cleanReports=reports.map(r=>{
    if(!['BTC','ETH','SOL','XRP'].includes(r.asset)||![5,15,60].includes(r.horizon))return null;
    const s=['blocked','fitted','rejected','accepted','unverified','not_recorded','unknown'];
    return {
      asset:r.asset,horizon:r.horizon,
      status:oneOf(r.status,s),
      family:oneOf(r.family,['xmarket_v1']),
      model_version:r.family==='xmarket_v1' && ['fitted','accepted','rejected'].includes(r.status) &&
        typeof r.model_version==='string' && /^xmarket-[a-z0-9-]{1,79}$/.test(r.model_version)
        ?r.model_version:null,
      artifact_sha256_prefix:typeof r.artifact_sha256_prefix==='string'&&/^[0-9a-f]{12}$/.test(r.artifact_sha256_prefix)?r.artifact_sha256_prefix:null,
      gate_failures:Array.isArray(r.gate_failures)?r.gate_failures.slice(0,4)
        .filter(x=>typeof x==='string'&&x.length>0).map(x=>x.slice(0,120)):[],
      pm_status:oneOf(r.pm_status,['verified','unverified','blocked','unknown']),
      kalshi_status:oneOf(r.kalshi_status,['verified','unverified','blocked','unknown']),
      pm_pairs:numberOrNull(r.pm_pairs,1000000),kalshi_pairs:numberOrNull(r.kalshi_pairs,1000000),
      eligible_rows:numberOrNull(r.eligible_rows,10000000),
      gate_passed:r.gate_passed===true,
      report_modified_at:isoOrNull(r.report_modified_at),
      reason:oneOf(r.reason,['no_prospective_export','no_eligible_live_feature_bars',
        'no_independent_history','no_eligible_historical_feature_bars','no_exact_feature_bar_overlap',
        'insufficient_exact_pairs','price_mismatch','insufficient_overlap_coverage',
        'insufficient_training_split','insufficient_labelled_rows','offline_gates_failed',
        'offline_gates_passed','insufficient_overlap','missing_history','mismatch','http_429','unverified','unknown'])
    };
  }).filter(Boolean);
  return {
    schema_version:1,
    captured_at:at,received_at:received,
    provenance:{method:identity.method||'github-actions-oidc',verified:true,repository:REPO,run_id:identity.runId,workflow:identity.workflow||'evidence-board-receipt.yml',
      source_url:identity.sourceUrl!==undefined?identity.sourceUrl:'https://github.com/UglyGameFace/RivaL/actions/runs/'+identity.runId},
    collection:cleanCollection(payload.collection),
    sources:cleanSources(payload.sources),
    host:{status:oneOf(h.status,['verified','unverified','unavailable']),
      forecast_status:oneOf(h.forecast_status,['fresh','stale_or_clock_invalid','not_recorded','read_unavailable']),
      learning_status:oneOf(h.learning_status,['fresh','stale_or_clock_invalid','not_recorded','read_unavailable']),
      forecast_issued:numberOrNull(h.forecast_issued),
      forecast_settled:numberOrNull(h.forecast_settled),
      learning_settled:numberOrNull(h.learning_settled),
      live_call_delivery:{
        status:oneOf(h.live_call_delivery?.status,['recorded','unavailable']),
        active_channels:numberOrNull(h.live_call_delivery?.active_channels,100000),
        recent_accepted_delivery_rows:numberOrNull(h.live_call_delivery?.recent_accepted_delivery_rows,100),
        advance_model:typeof h.live_call_delivery?.advance_model==='string' &&
          /^[a-z][a-z0-9-]{1,79}$/.test(h.live_call_delivery.advance_model)
          ?h.live_call_delivery.advance_model:null,
        delivery_is_discord_api_acceptance_only:true
      },
      kucoin_gap_recovery:{
        status:oneOf(h.kucoin_gap_recovery?.status,['recorded','unavailable']),
        assets_observed:numberOrNull(h.kucoin_gap_recovery?.assets_observed,4),
        queued_exact_gaps_14d:numberOrNull(h.kucoin_gap_recovery?.queued_exact_gaps_14d,100000),
        due_exact_gaps_14d:numberOrNull(h.kucoin_gap_recovery?.due_exact_gaps_14d,100000),
        attempted_exact_gaps_14d:numberOrNull(h.kucoin_gap_recovery?.attempted_exact_gaps_14d,100000),
        bulk_upstream_empty_assets:numberOrNull(h.kucoin_gap_recovery?.bulk_upstream_empty_assets,4),
        does_not_prove_source_recovery:true
      },
      pending_backlog:{
        status:oneOf(h.pending_backlog?.status,['recorded','unavailable']),
        pending_paths_14d:numberOrNull(h.pending_backlog?.pending_paths_14d,10000000),
        due_pending_paths_14d:numberOrNull(h.pending_backlog?.due_pending_paths_14d,10000000),
        unique_due_targets_14d:numberOrNull(h.pending_backlog?.unique_due_targets_14d,10000000),
      },
      cycle_diagnostics:{
        status:oneOf(h.cycle_diagnostics?.status,['recorded','unavailable']),
        cycles_24h:numberOrNull(h.cycle_diagnostics?.cycles_24h,100000),
        mean_selected_streams_24h:finiteOrNull(h.cycle_diagnostics?.mean_selected_streams_24h,100000),
        latest_selected_streams:numberOrNull(h.cycle_diagnostics?.latest_selected_streams,100000),
        mean_target_expired_24h:finiteOrNull(h.cycle_diagnostics?.mean_target_expired_24h,100000),
        latest_target_expired:numberOrNull(h.cycle_diagnostics?.latest_target_expired,100000),
        mean_duplicate_forecasts_24h:finiteOrNull(h.cycle_diagnostics?.mean_duplicate_forecasts_24h,100000),
        latest_duplicate_forecasts:numberOrNull(h.cycle_diagnostics?.latest_duplicate_forecasts,100000),
        mean_insufficient_training_24h:finiteOrNull(h.cycle_diagnostics?.mean_insufficient_training_24h,100000),
        latest_insufficient_training:numberOrNull(h.cycle_diagnostics?.latest_insufficient_training,100000),
        mean_stale_last_candle_24h:finiteOrNull(h.cycle_diagnostics?.mean_stale_last_candle_24h,100000),
        latest_stale_last_candle:numberOrNull(h.cycle_diagnostics?.latest_stale_last_candle,100000),
        mean_short_history_24h:finiteOrNull(h.cycle_diagnostics?.mean_short_history_24h,100000),
        latest_short_history:numberOrNull(h.cycle_diagnostics?.latest_short_history,100000),
        latest_issued_forecasts:numberOrNull(h.cycle_diagnostics?.latest_issued_forecasts,100000),
        latest_settled_forecasts:numberOrNull(h.cycle_diagnostics?.latest_settled_forecasts,100000),
        latest_settled_graded:numberOrNull(h.cycle_diagnostics?.latest_settled_graded,100000),
        latest_settled_no_trade:numberOrNull(h.cycle_diagnostics?.latest_settled_no_trade,100000),
      },
      recent_forward_calls:cleanForwardCalls(h.recent_forward_calls),
      model_artifacts:cleanModelArtifacts(h.model_artifacts),
      research_loop:cleanResearchLoop(h.research_loop),
      paper_proof:cleanPaperProof(h.paper_proof),
      perp_contexts:cleanPerpContexts(h.perp_contexts),
      venue_streams:cleanVenueStreams(h.venue_streams)
    },
    database:{
      status:oneOf(db.status,['verified_read','unavailable']),
      weight_updates_observed:numberOrNull(db.weight_updates_observed),
      compared_streams:numberOrNull(db.compared_streams),
      qualified_paper_scopes:numberOrNull(db.qualified_paper_scopes),
      evaluated_paper_scopes:numberOrNull(db.evaluated_paper_scopes),
      model_updates_are_not_edge:true
    },
    drive:{
      status:oneOf(d.status,['verified_metadata','verified_reports','unavailable']),
      reports_considered:numberOrNull(d.reports_considered,12),
      reports:cleanReports, latest_report_at:isoOrNull(d.latest_report_at),
      file_metadata_is_not_import_proof:true
    },
    github:cleanGithub(payload.github,identity),
    performance:cleanPerformance(payload.performance),
    live_grading:cleanLiveGrading(payload.live_grading),
    training:cleanTraining(payload.training),
    limitations:['This is a timestamped read-only receipt, not continuously live health','Changed weights do not prove an after-cost edge','Drive report existence does not prove host import or shadow issuance']
  };
}
// Alert-throttle Durable Object: the atomic form of the /alert-throttle
// check-and-set. One named instance serves every identity; the runtime
// delivers its requests one at a time and a storage read-modify-write
// cannot interleave with another consult, so two simultaneous consults
// for the same new identity can no longer both be told to send.
// SQLite-backed storage (the free-plan backend). One small entry per
// alert identity ever sent; identities are bounded by the fixed alert
// vocabulary, so storage stays tiny without expiry bookkeeping.
export class AlertThrottleDO{
  constructor(state){this.state=state;}
  async fetch(req){
    let body;try{body=await req.json()}catch(_){return reply({error:'invalid_key'},400,'no-store')}
    const key=body&&typeof body.key==='string'?body.key:'';
    if(!/^[A-Za-z0-9:._@|-]{1,512}$/.test(key))return reply({error:'invalid_key'},400,'no-store');
    const now=Date.now();
    const prev=await this.state.storage.get('sent:'+key);
    const prevAt=prev&&Number.isFinite(prev.at)?prev.at:null;
    const send=!(prevAt!==null&&now-prevAt<3600000);
    if(send)await this.state.storage.put('sent:'+key,{at:now});
    if(!send)return reply({send:false,last_sent_at:new Date(prevAt).toISOString()},200,'no-store');
    return reply({send:true},200,'no-store');
  }
}
// Live stream relay (LIVE-RELAY-SPEC.md, 2026-12-01): the bot cannot be
// reached inbound (Discloud private network), so it pushes signed delta
// batches outbound to POST /stream/ingest below; this object holds the
// board-visible state as (latest signed receipt = base layer) + applied
// deltas. Every payload is replace / append-by-id semantics and every
// event carries a per-epoch sequence id, so a batch may be retried
// verbatim, duplicated by backoff overlap, or arrive out of order: the
// apply below is idempotent and a replay can never double-count (the
// counts event carries absolute totals, never increments). State lives
// in this object's own SQLite storage — the stream writes nothing to
// D1, so the receipt pipeline's write budget is untouched. One named
// instance serves the whole board.
const STREAM_STALE_MS=45000;
const STREAM_RING_MAX=2000;
const STREAM_RECENT_MAX=25;
async function streamHmacHex(secret,text){
  const key=await crypto.subtle.importKey('raw',new TextEncoder().encode(secret),
    {name:'HMAC',hash:'SHA-256'},false,['sign']);
  const sig=await crypto.subtle.sign('HMAC',key,new TextEncoder().encode(text));
  return [...new Uint8Array(sig)].map(b=>b.toString(16).padStart(2,'0')).join('');
}
function streamHexEqual(a,b){
  if(typeof a!=='string'||typeof b!=='string'||a.length!==b.length)return false;
  let diff=0;for(let i=0;i<a.length;i++)diff|=a.charCodeAt(i)^b.charCodeAt(i);
  return diff===0;
}
async function sha256Hex(text){
  const digest=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,'0')).join('');
}
// Store one cleaned receipt: the base snapshot, the bounded metrics
// series, the github/training side snapshots when the receipt carries
// them, and the reliability bookkeeping. Shared verbatim by the GitHub
// OIDC /ingest channel and the bot's HMAC /stream/receipt channel so
// both publication paths store identically; only the provenance
// build() stamped differs. Returns the outcome object the caller
// replies with.
async function publishReceipt(env,clean,runId){
  const latest=await storeGetJson(env,'latest');
  if(latest&&Date.parse(latest.captured_at)>Date.parse(clean.captured_at))return {status:'stale_ignored'};
  await storePut(env,'latest',JSON.stringify(clean));
  const series=await storeGetJson(env,'metrics-series');
  let entries=Array.isArray(series)?series:[];
  entries=entries.filter(e=>e&&e.run_id!==runId&&Date.parse(e.captured_at)<Date.parse(clean.captured_at));
  // History keeps only bounded trend inputs, not full receipts: 72 points
  // (~1 day at the 10-minute cadence). Drive reports are NOT retained
  // per-point beyond these counts, and per-run full receipts live 90 days
  // under run:<id>. Trend comparisons must gate on schema_version and on
  // the performance sampling_policy carried per point.
  const driveReports=Array.isArray(clean.drive.reports)?clean.drive.reports:[];
  entries.push({schema_version:1,run_id:runId,captured_at:clean.captured_at,
    host:clean.host,database:clean.database,performance:clean.performance,
    drive:{status:clean.drive.status,reports_considered:clean.drive.reports_considered,
      accepted:driveReports.filter(r=>r.status==='accepted').length,
      rejected:driveReports.filter(r=>r.status==='rejected').length,
      blocked:driveReports.filter(r=>r.status==='blocked').length,
      fitted:driveReports.filter(r=>r.status==='fitted').length}});
  entries=entries.slice(-72);
  await storePut(env,'metrics-series',JSON.stringify(entries));

  if(clean.github){await storePut(env,'github-snapshot',JSON.stringify(clean.github));}
  if(clean.training){await storePut(env,'training-report-latest',JSON.stringify(clean.training));}
  // Reliability bookkeeping (Delivery 1): the last successful signed
  // publication, per-source last-success / last-error, and the attempt
  // history are kept apart from the snapshot so a failed run can still
  // be explained after the fact. An attempt never overwrites 'latest'.
  // Stored as ONE consolidated value (see readBookkeeping): this whole
  // block used to cost five puts plus a write-only per-run archive.
  const attemptEntry={run_id:runId,
    event:clean.collection?clean.collection.event:'unknown',
    dispatch_type:clean.collection?clean.collection.dispatch_type:null,
    attempted_at:clean.collection?clean.collection.attempted_at:clean.captured_at,
    received_at:clean.received_at,outcome:'accepted',reason:null};
  const book=await readBookkeeping(env);
  book.source_health=rollupSourceHealth(book.source_health,clean.sources,clean.received_at);
  book.attempt_history=appendAttempt(book.attempt_history,attemptEntry);
  book.last_publication={run_id:runId,captured_at:clean.captured_at,
    received_at:clean.received_at,event:attemptEntry.event};
  book.last_attempt=attemptEntry;
  if(isScheduledCadence(attemptEntry))book.last_schedule_attempt=attemptEntry;
  await writeBookkeeping(env,book);
  return {status:'accepted',run_id:runId,captured_at:clean.captured_at};
}
export class BoardLiveDO{
  constructor(state,env){this.state=state;this.env=env;this._loaded=false;
    this.data=null;this.meta=null;}
  async _load(){
    if(this._loaded)return;
    this._loaded=true;
    const data=await this.state.storage.get('live:data');
    const meta=await this.state.storage.get('live:meta');
    this.data=data&&typeof data==='object'?data:{
      base_captured_at:null,counts:null,recent_calls:[],scopes:{},
      live_grading:{},promotions:{},contexts:null,updated_at:null};
    this.meta=meta&&typeof meta==='object'?meta:{
      epoch:null,high_water:0,applied_ids:[],duplicates_skipped:0,
      gaps:0,resyncs:0,rejected_batches:0,dropped_total:0,
      last_batch_at:null,last_heartbeat_at:null,need_resync:false,
      streamer:null};
  }
  async _persist(){
    await this.state.storage.put('live:data',this.data);
    await this.state.storage.put('live:meta',this.meta);
  }
  // Adopt the newest signed receipt as the base layer. Only the fields
  // the stream also carries are seeded, and only where the stream has
  // not already supplied fresher values.
  async _adoptBase(){
    let receipt=null;
    try{receipt=await storeGetJson(this.env,'latest');}catch(_){receipt=null;}
    if(!receipt||typeof receipt!=='object')return null;
    if(typeof receipt.captured_at==='string')this.data.base_captured_at=receipt.captured_at;
    const rows=receipt.host&&receipt.host.recent_forward_calls&&
      Array.isArray(receipt.host.recent_forward_calls.rows)
      ?receipt.host.recent_forward_calls.rows:[];
    if(!this.data.recent_calls.length&&rows.length)
      this.data.recent_calls=rows.slice(0,STREAM_RECENT_MAX);
    const scopes=receipt.performance&&Array.isArray(receipt.performance.scopes)
      ?receipt.performance.scopes:[];
    if(!Object.keys(this.data.scopes).length)
      for(const scope of scopes)
        if(scope&&typeof scope==='object'&&(scope.id||scope.scope))
          this.data.scopes[scope.id||scope.scope]=scope;
    return receipt;
  }
  _status(now){
    const last=this.meta.last_batch_at?Date.parse(this.meta.last_batch_at):null;
    const age=last===null?null:Math.max(0,now-last);
    let status='awaiting_first_batch';
    // DOWN outranks RESYNCING: a resync that never completes because
    // the bot died must still flag inside the kill bound, not sit at
    // RESYNCING forever.
    if(age!==null&&age>STREAM_STALE_MS)status='down';
    else if(this.meta.need_resync)status='resyncing';
    else if(age!==null)status='live';
    return {status,age_seconds:age===null?null:Math.round(age/1000),
      last_batch_at:this.meta.last_batch_at,
      last_heartbeat_at:this.meta.last_heartbeat_at,
      epoch:this.meta.epoch,high_water:this.meta.high_water,
      duplicates_skipped:this.meta.duplicates_skipped,
      gaps:this.meta.gaps,resyncs:this.meta.resyncs,
      rejected_batches:this.meta.rejected_batches,
      dropped_total:this.meta.dropped_total,
      streamer:this.meta.streamer,
      base_captured_at:this.data?this.data.base_captured_at:null};
  }
  _broadcast(){
    let sockets=[];
    try{sockets=this.state.getWebSockets();}catch(_){sockets=[];}
    if(!sockets.length)return;
    const message=JSON.stringify({type:'state',state:this._view(Date.now())});
    for(const ws of sockets){try{ws.send(message);}catch(_){/* closed socket */}}
  }
  _view(now){
    return {stream:this._status(now),counts:this.data.counts,
      recent_calls:this.data.recent_calls,
      scopes:Object.values(this.data.scopes),
      live_grading:this.data.live_grading,
      promotions:this.data.promotions,contexts:this.data.contexts,
      updated_at:this.data.updated_at};
  }
  _applyEvent(event){
    const d=this.data;
    switch(event.type){
      case 'snapshot':{
        // A snapshot is authoritative for every block it actually
        // carries — but emitters are partial by design (the bot's
        // streamer leads with counts and calls; the host-report reader
        // carries only grading blocks, and a just-booted streamer has
        // empty caches). An absent or empty block therefore means "no
        // data from this emitter", never "the board's block is now
        // empty": wiping receipt-seeded state on a partial snapshot
        // would blank sections the base layer already proved.
        const s=event.state&&typeof event.state==='object'?event.state:{};
        if(s.counts&&typeof s.counts==='object')d.counts=s.counts;
        if(Array.isArray(s.recent_calls)&&s.recent_calls.length)
          d.recent_calls=s.recent_calls.slice(0,STREAM_RECENT_MAX);
        if(s.scopes&&typeof s.scopes==='object'){
          const list=Array.isArray(s.scopes)?s.scopes:Object.values(s.scopes);
          if(list.length)d.scopes=Object.fromEntries(
            list.filter(x=>x&&(x.id||x.scope)).map(x=>[x.id||x.scope,x]));
        }
        if(s.live_grading&&typeof s.live_grading==='object'
            &&Object.keys(s.live_grading).length)
          d.live_grading=s.live_grading;
        if(s.promotions&&typeof s.promotions==='object'
            &&Object.keys(s.promotions).length)
          d.promotions=s.promotions;
        if(s.contexts&&typeof s.contexts==='object')d.contexts=s.contexts;
        this.meta.need_resync=false;
        break;}
      case 'counts':
        if(event.counts&&typeof event.counts==='object')d.counts=event.counts;
        break;
      case 'recent_call':{
        const row=event.row;
        if(row&&typeof row==='object'&&typeof row.call_id==='string'){
          d.recent_calls=[row,...d.recent_calls.filter(r=>r.call_id!==row.call_id)]
            .slice(0,STREAM_RECENT_MAX);
        }
        break;}
      case 'call_graded':{
        const row=d.recent_calls.find(r=>r.call_id===event.call_id);
        if(row){row.status='graded';row.outcome_up=event.outcome_up;
          row.brier=event.brier;row.settled_at=event.settled_at||row.settled_at||null;}
        break;}
      case 'scopes':{
        const scope=event.scope;
        if(scope&&typeof scope==='object'&&(scope.id||scope.scope))
          d.scopes[scope.id||scope.scope]=scope;
        break;}
      case 'live_grading':{
        const block=event.block;
        if(block&&typeof block==='object'&&typeof block.id==='string')
          d.live_grading[block.id]=block;
        break;}
      case 'promotion':{
        if(typeof event.slot==='string')
          d.promotions[event.slot]={slot:event.slot,
            champion_family:event.champion_family??null,
            promoted_at:event.promoted_at??null,
            evidence_ref:event.evidence_ref??null};
        break;}
      case 'contexts':
        d.contexts=event.block??null;
        break;
      case 'host_health':
        this.meta.last_heartbeat_at=new Date().toISOString();
        if(event.streamer&&typeof event.streamer==='object'){
          this.meta.streamer=event.streamer;
          if(Number.isFinite(event.streamer.dropped))
            this.meta.dropped_total=event.streamer.dropped;
        }
        break;
      default:break;
    }
  }
  async _apply(batch){
    const now=Date.now();
    const epoch=typeof batch.epoch==='string'?batch.epoch:null;
    const events=Array.isArray(batch.events)?batch.events:[];
    let applied=0;
    if(epoch&&this.meta.epoch&&epoch!==this.meta.epoch){
      // A batch from an older boot arriving after a newer epoch was
      // adopted is dropped whole; a genuinely newer boot adopts below.
      const sentAt=Date.parse(batch.sent_at||'');
      const lastAt=this.meta.last_batch_at?Date.parse(this.meta.last_batch_at):0;
      if(Number.isFinite(sentAt)&&sentAt<lastAt){
        this.meta.rejected_batches+=1;
        await this._persist();
        return {applied:0,duplicates_skipped:0,need_resync:this.meta.need_resync,
          epoch_rejected:true};
      }
    }
    if(epoch&&epoch!==this.meta.epoch){
      this.meta.epoch=epoch;this.meta.high_water=0;this.meta.applied_ids=[];
      this.meta.need_resync=true;this.meta.resyncs+=1;
      await this._adoptBase();
    }
    if(Number.isFinite(batch.seq_first)&&Number.isFinite(batch.seq_last)
        &&batch.seq_first>this.meta.high_water+1&&events.length){
      if(!this.meta.need_resync){this.meta.need_resync=true;this.meta.gaps+=1;}
    }
    const ring=new Set(this.meta.applied_ids);
    for(const event of events){
      if(!event||typeof event.id!=='string')continue;
      const seq=Number(event.id.split(':').pop());
      if(ring.has(event.id)||(Number.isFinite(seq)&&seq<=this.meta.high_water
          &&event.id.startsWith(String(this.meta.epoch)+':'))){
        this.meta.duplicates_skipped+=1;continue;
      }
      this._applyEvent(event);
      ring.add(event.id);applied+=1;
      if(Number.isFinite(seq))this.meta.high_water=Math.max(this.meta.high_water,seq);
    }
    this.meta.applied_ids=[...ring].slice(-STREAM_RING_MAX);
    this.meta.last_batch_at=new Date(now).toISOString();
    if(events.some(e=>e&&e.type==='host_health'))
      this.meta.last_heartbeat_at=new Date(now).toISOString();
    this.data.updated_at=new Date(now).toISOString();
    await this._persist();
    if(applied)this._broadcast();
    return {applied,duplicates_skipped:this.meta.duplicates_skipped,
      need_resync:this.meta.need_resync,
      receipt_captured_at:this.data.base_captured_at};
  }
  async fetch(req){
    const u=new URL(req.url);
    await this._load();
    if(req.method==='GET'&&(u.pathname==='/ws'||u.pathname==='/live')){
      if((req.headers.get('Upgrade')||'').toLowerCase()!=='websocket')
        return reply({error:'websocket_upgrade_required'},426);
      const pair=new WebSocketPair();
      this.state.acceptWebSocket(pair[1]);
      try{pair[1].send(JSON.stringify({type:'state',state:this._view(Date.now())}));}
      catch(_){/* socket already closed */}
      return new Response(null,{status:101,webSocket:pair[0]});
    }
    if(req.method==='POST'&&u.pathname==='/apply'){
      let batch;try{batch=await req.json();}catch(_){return reply({error:'invalid_batch'},400);}
      if(!batch||typeof batch!=='object')return reply({error:'invalid_batch'},400);
      return reply(await this._apply(batch));
    }
    if(req.method==='POST'&&u.pathname==='/note-reject'){
      this.meta.rejected_batches+=1;await this._persist();
      return reply({rejected_batches:this.meta.rejected_batches});
    }
    if(req.method==='POST'&&u.pathname==='/adopt-base'){
      const receipt=await this._adoptBase();await this._persist();
      return reply({base_captured_at:receipt?receipt.captured_at||null:null});
    }
    if(req.method==='GET'&&u.pathname==='/state')return reply(this._view(Date.now()));
    if(req.method==='GET'&&u.pathname==='/status')return reply(this._status(Date.now()));
    return reply({error:'not_found'},404);
  }
  async webSocketMessage(ws,message){
    if(message==='ping'){
      try{ws.send(JSON.stringify({type:'state',state:this._view(Date.now())}));}
      catch(_){/* socket already closed */}
    }
  }
  async webSocketClose(){}
}
export default {
 async fetch(req,env){
  const u=new URL(req.url);
  if(req.method==='GET'&&u.pathname==='/health')return reply({ok:true,receiver:'rival-evidence-collector',read_only_sources:true});
  if(req.method==='GET'&&u.pathname==='/github-snapshot'){const data=await storeGetJson(env,'github-snapshot');return reply(data||{status:'unavailable',reason:'github_snapshot_not_yet_published'},200,'public,max-age=60');}
  if(req.method==='GET'&&u.pathname==='/training-snapshot'){const live=await storeGetJson(env,'training-report-latest');const data=live||await storeGetJson(env,'training-report-20261112');return reply(data||{status:'unavailable'},200,'public,max-age=3600');}
  if(req.method==='GET'&&u.pathname==='/history'){const records=await storeGetJson(env,'metrics-series');return reply({source:'signed-github-actions',points:Array.isArray(records)?records:[]},200,'public,max-age=60');}
  // Live stream relay (LIVE-RELAY-SPEC.md): the bot pushes signed delta
  // batches here because nothing can connect inbound to it. The receipt
  // path's GitHub OIDC cannot be reused (it is workflow-only; the bot
  // has no GitHub identity), so batches carry an HMAC-SHA256 over the
  // exact transmitted bytes, keyed by a secret the operator provisions
  // on both sides. No secret configured = the stream stays dark (503),
  // never an open endpoint. Rejections are counted inside BoardLiveDO
  // and surfaced on /stream/status: a bot that cannot authenticate must
  // be visible, not silent.
  if(req.method==='POST'&&u.pathname==='/stream/ingest'){
    if(!env.BOARD_LIVE)return reply({error:'stream_not_bound'},503);
    const stub=env.BOARD_LIVE.get(env.BOARD_LIVE.idFromName('board'));
    const noteReject=async()=>{try{await stub.fetch(new Request(
      'https://board-live.internal/note-reject',{method:'POST'}));}catch(_){}};
    const secret=env.RIVAL_STREAM_HMAC_SECRET;
    if(!secret||typeof secret!=='string'||secret.length<32){
      // Not counted as a bot rejection: nothing is provisioned yet, so
      // there is no bot whose auth could have failed.
      return reply({error:'stream_not_provisioned'},503);
    }
    const raw=await req.text();
    let batch;try{batch=JSON.parse(raw);}catch(_){
      await noteReject();return reply({error:'invalid_batch'},400);}
    const sentAt=Date.parse(batch&&batch.sent_at||'');
    if(!Number.isFinite(sentAt)||Math.abs(Date.now()-sentAt)>120000){
      await noteReject();return reply({error:'stale_batch'},403);
    }
    const provided=(req.headers.get('X-Stream-Signature')||'').toLowerCase();
    let verified=streamHexEqual(provided,await streamHmacHex(secret,raw));
    if(!verified&&env.RIVAL_STREAM_HMAC_SECRET_PREVIOUS)
      verified=streamHexEqual(provided,
        await streamHmacHex(env.RIVAL_STREAM_HMAC_SECRET_PREVIOUS,raw));
    if(!verified){await noteReject();return reply({error:'unverified_stream'},403);}
    const res=await stub.fetch(new Request('https://board-live.internal/apply',
      {method:'POST',headers:{'content-type':'application/json'},body:raw}));
    return reply(await res.json(),res.status);
  }
  // Receipt channel over the bot's HMAC stream (2026-12-02): the base
  // layer's GitHub OIDC publisher is retired -- its Discloud console
  // injections into the bot container were convicted of repeatedly
  // killing the bot -- so the bot now computes the same bounded receipt
  // payload in-process and publishes it here, authenticated by the same
  // HMAC secret as the stream batches above. No GitHub identity is
  // involved and no credential moves: the receipt's provenance names
  // this channel (method 'hmac-stream'), its run_id is the capture
  // instant itself, and storage runs through the same publishReceipt
  // the OIDC path uses. With the X-Receipt-Mode: validate header the
  // payload is cleaned by the real build() and reported back WITHOUT
  // storing anything -- the shadow gate the in-bot feed must pass
  // before its push flag is set. build()'s own timestamp gates (5 min
  // future / 24 h past) bound what either mode can accept.
  if(req.method==='POST'&&u.pathname==='/stream/receipt'){
    const secret=env.RIVAL_STREAM_HMAC_SECRET;
    if(!secret||typeof secret!=='string'||secret.length<32){
      return reply({error:'stream_not_provisioned'},503);
    }
    const length=Number(req.headers.get('content-length')||0);
    if(length>128000)return reply({error:'payload_too_large'},413);
    const raw=await req.text();
    if(raw.length>128000)return reply({error:'payload_too_large'},413);
    const provided=(req.headers.get('X-Stream-Signature')||'').toLowerCase();
    let verified=streamHexEqual(provided,await streamHmacHex(secret,raw));
    if(!verified&&env.RIVAL_STREAM_HMAC_SECRET_PREVIOUS)
      verified=streamHexEqual(provided,
        await streamHmacHex(env.RIVAL_STREAM_HMAC_SECRET_PREVIOUS,raw));
    if(!verified)return reply({error:'unverified_stream'},403);
    let payload;try{payload=JSON.parse(raw);}catch(_){
      return reply({error:'invalid_receipt',reason:'invalid_json'},400);}
    const capturedMs=Date.parse(payload&&payload.captured_at||'');
    const identity={runId:Number.isFinite(capturedMs)?String(capturedMs):'0',
      method:'hmac-stream',workflow:'in-bot-board-feed',sourceUrl:null};
    let clean;
    try{clean=build(payload,identity)}catch(e){return reply({error:'invalid_receipt',reason:e.message},400)}
    if((req.headers.get('X-Receipt-Mode')||'').toLowerCase()==='validate'){
      const grading=[...(clean.live_grading&&Array.isArray(clean.live_grading.tests)?clean.live_grading.tests:[]),
        ...(clean.live_grading&&Array.isArray(clean.live_grading.completed_tests)?clean.live_grading.completed_tests:[])]
        .map(b=>b&&b.id).filter(Boolean);
      return reply({status:'validated',captured_at:clean.captured_at,
        digest:await sha256Hex(JSON.stringify(clean)),
        sections:{host:clean.host.status,database:clean.database.status,
          drive:clean.drive.status,
          performance:clean.performance?clean.performance.status:null,
          live_grading_blocks:grading,
          sources:Object.fromEntries(Object.entries(clean.sources||{})
            .map(([k,v])=>[k,v&&v.status]))}},200,'no-store');
    }
    const outcome=await publishReceipt(env,clean,identity.runId);
    if(outcome.status==='stale_ignored')return reply(outcome,200);
    // The live layer's base snapshot adopts the new capture at once
    // rather than at its next epoch check. Best effort: the stream
    // state read also adopts on epoch change.
    if(env.BOARD_LIVE){
      try{const stub=env.BOARD_LIVE.get(env.BOARD_LIVE.idFromName('board'));
        await stub.fetch(new Request('https://board-live.internal/adopt-base',
          {method:'POST'}));}catch(_){}
    }
    return reply(outcome,202);
  }
  if(req.method==='GET'&&(u.pathname==='/stream/state'||u.pathname==='/stream/status'
      ||u.pathname==='/stream/ws')){
    if(!env.BOARD_LIVE)return reply({stream:{status:'unavailable',
      reason:'board_live_not_bound'}},200,'no-store');
    const stub=env.BOARD_LIVE.get(env.BOARD_LIVE.idFromName('board'));
    const inner=u.pathname==='/stream/state'?'state'
      :u.pathname==='/stream/status'?'status':'ws';
    const res=await stub.fetch(new Request('https://board-live.internal/'+inner,req));
    if(u.pathname==='/stream/ws')return res;
    return reply(await res.json(),res.status,'no-store');
  }
  // Durable alert dedupe for the board worker: worker isolates are
  // ephemeral, so the "already sent" record for an alert set cannot live
  // in the sender. Check-and-set on the alert set's identity: the same
  // identity may send at most once per hour across all isolates; a changed
  // identity is a new key and sends immediately. The key is an opaque
  // bounded token built from a fixed vocabulary (levels, alert codes,
  // ISO timestamps) — never a secret and never receipt content.
  //
  // The check-and-set runs in AlertThrottleDO whenever the ALERT_THROTTLE
  // binding exists (2026-11-20): the KV version below cannot be atomic —
  // two consults for the same new identity landing in the same instant
  // (a poller tick and a human board view) could both read "no record"
  // and both send. The object's single serialized instance removes that
  // race outright. Any object error falls back to the KV path, which is
  // unchanged from the original design.
  if(req.method==='POST'&&u.pathname==='/alert-throttle'){
    const rawBody=await req.text();
    if(env.ALERT_THROTTLE){
      try{
        const stub=env.ALERT_THROTTLE.get(env.ALERT_THROTTLE.idFromName('alert-throttle'));
        const res=await stub.fetch(new Request('https://alert-throttle.internal/consult',
          {method:'POST',headers:{'content-type':'application/json'},body:rawBody}));
        if(res.status<500)return reply(await res.json(),res.status,'no-store');
      }catch(_){/* the object failed; the KV check-and-set below answers */}
    }
    let body;try{body=JSON.parse(rawBody)}catch(_){return reply({error:'invalid_key'},400,'no-store')}
    const key=body&&typeof body.key==='string'?body.key:'';
    if(!/^[A-Za-z0-9:._@|-]{1,512}$/.test(key))return reply({error:'invalid_key'},400,'no-store');
    const now=Date.now();
    const prev=await storeGetJson(env,'alert-throttle:'+key);
    const send=!(prev&&Number.isFinite(prev.at)&&now-prev.at<3600000);
    if(send)await storePut(env,'alert-throttle:'+key,JSON.stringify({at:now}));
    // No per-consult logging: an earlier diagnostic build recorded every
    // decision to KV, which cost one write per consult on a 1,000/day
    // free-tier budget and helped exhaust it (2026-11-19). A suppressed
    // consult now costs zero writes; an allowed one costs exactly one.
    if(!send)return reply({send:false,last_sent_at:new Date(prev.at).toISOString()},200,'no-store');
    return reply({send:true},200,'no-store');
  }
  if(req.method==='GET'&&u.pathname==='/latest'){
    const data=await storeGetJson(env,'latest');
    return reply(data||{status:'not_configured',source:'GitHub-signed collector pending'},200,'public,max-age=45,stale-while-revalidate=60');
  }
  if(req.method==='POST'&&u.pathname==='/ingest'){
    const auth=req.headers.get('Authorization')||'';
    if(!auth.startsWith('Bearer '))return reply({error:'authorization_required'},401);
    let identity;
    try{identity=await verifyGithubOIDC(auth.slice(7))}catch(e){return reply({error:'unverified_github_identity',reason:e.message},403)}
    const length=Number(req.headers.get('content-length')||0);
    if(length>128000)return reply({error:'payload_too_large'},413);
    const raw=await req.text();
    if(raw.length>128000)return reply({error:'payload_too_large'},413);
    let clean;
    try{clean=build(JSON.parse(raw),identity)}catch(e){return reply({error:'invalid_receipt',reason:e.message},400)}
    const outcome=await publishReceipt(env,clean,identity.runId);
    if(outcome.status==='stale_ignored')return reply(outcome,200);
    return reply(outcome,202);
  }
  if(req.method==='POST'&&u.pathname==='/ingest-attempt'){
    const auth=req.headers.get('Authorization')||'';
    if(!auth.startsWith('Bearer '))return reply({error:'authorization_required'},401);
    let identity;
    try{identity=await verifyGithubOIDC(auth.slice(7))}catch(e){return reply({error:'unverified_github_identity',reason:e.message},403)}
    const length=Number(req.headers.get('content-length')||0);
    if(length>4000)return reply({error:'payload_too_large'},413);
    const raw=await req.text();
    if(raw.length>4000)return reply({error:'payload_too_large'},413);
    let attempt;
    try{attempt=cleanAttempt(JSON.parse(raw))}catch(e){return reply({error:'invalid_receipt',reason:'malformed_token'},400)}
    if(!attempt)return reply({error:'invalid_receipt',reason:'invalid_schema'},400);
    const entry={run_id:identity.runId,event:attempt.event,
      dispatch_type:attempt.dispatch_type,
      attempted_at:attempt.attempted_at,received_at:new Date().toISOString(),
      outcome:attempt.outcome,reason:attempt.reason};
    const book=await readBookkeeping(env);
    book.last_attempt=entry;
    if(isScheduledCadence(entry))book.last_schedule_attempt=entry;
    book.attempt_history=appendAttempt(book.attempt_history,entry);
    await writeBookkeeping(env,book);
    return reply({status:'accepted',run_id:identity.runId,outcome:entry.outcome},202);
  }
  if(req.method==='GET'&&u.pathname==='/diagnostics'){
    const book=await readBookkeeping(env);
    const lastAttempt=book.last_attempt,lastPublication=book.last_publication,
      lastSchedule=book.last_schedule_attempt,health=book.source_health,
      history=book.attempt_history;
    const attempts=Array.isArray(history)?history.slice(-20):[];
    const sources=(health&&typeof health==='object')?health:{};
    const counters={total_attempts:attempts.length,
      failed_attempts:attempts.filter(a=>a&&a.outcome==='failed').length,
      coalesced_attempts:attempts.filter(a=>a&&a.outcome==='coalesced').length,
      accepted_attempts:attempts.filter(a=>a&&a.outcome==='accepted').length,
      // A genuinely measured zero is a successful read, not a failure.
      sources_failing:Object.values(sources).filter(s=>s&&['unreachable',
        'auth_failed','failed_read','no_records','not_configured','stale'
        ].includes(s.status)).length,
      sources_tracked:Object.keys(sources).length};
    return reply({source:'signed-github-actions',
      collection:{last_attempt:lastAttempt||null,last_publication:lastPublication||null,
        last_schedule_attempt:lastSchedule||null},
      sources,attempts,counters},200,'public,max-age=30');
  }
  return reply({error:'not_found_or_method_denied'},404);
 }
};

