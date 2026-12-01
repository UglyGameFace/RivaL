/* Live stream relay regressions (LIVE-RELAY-SPEC.md): exercise the real
   collector receiver and BoardLiveDO with HMAC-signed batches — apply,
   replay idempotence, sequence gaps and resync, stale/rejected batches,
   the stream-staleness threshold (the kill-test bound), DO restart
   rebuild, and receipt base adoption. No network. */
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {webcrypto,createHmac}=require('node:crypto');
const source=fs.readFileSync(path.join(__dirname,'..','web/evidence-board/collector.js'),'utf8');

const SECRET='test-stream-secret-that-is-long-enough-32+';
const AUD='https://rival-evidence-collector.staytrippynlw.workers.dev';

function sign(raw,secret=SECRET){
  return createHmac('sha256',secret).update(raw).digest('hex');
}
function batch(epoch,seqFirst,events,overrides={}){
  const body={v:1,epoch,seq_first:seqFirst,
    seq_last:seqFirst+events.length-1,
    sent_at:new Date().toISOString(),events,...overrides};
  return body;
}
function batchRequest(body,secret=SECRET){
  const raw=JSON.stringify(body);
  return new Request(AUD+'/stream/ingest',{method:'POST',
    headers:{'content-type':'application/json','X-Stream-Signature':sign(raw,secret)},
    body:raw});
}

async function main(){
  const cx={Request,Response,URL,Date,TextDecoder,TextEncoder,Uint8Array,atob,
    crypto:webcrypto,WebSocketPair:undefined,
    fetch:async()=>{throw new Error('no network in stream tests');}};
  vm.createContext(cx);
  vm.runInContext(source
    .replace('export class AlertThrottleDO','globalThis.AlertThrottleDO = class AlertThrottleDO')
    .replace('export class BoardLiveDO','globalThis.BoardLiveDO = class BoardLiveDO')
    .replace('export default {','globalThis.worker = {'),cx);

  // One BoardLiveDO instance over a Map-backed storage, serialized the
  // way the platform delivers requests to a single object.
  const doData=new Map();
  const doState={storage:{
    get:async key=>doData.get(key),
    put:async(key,value)=>{doData.set(key,value);},
    getWebSockets:()=>[]}};
  let doInstance=new cx.BoardLiveDO(doState,{});
  let doChain=Promise.resolve();
  const doFetch=req=>{const run=doChain.then(()=>doInstance.fetch(req));
    doChain=run.catch(()=>{});return run;};
  const boardLive={idFromName:name=>name,get:()=>({fetch:doFetch})};

  // A stored signed receipt the DO can adopt as its base layer.
  const receipt={captured_at:new Date(Date.now()-300000).toISOString(),
    host:{recent_forward_calls:{rows:[{call_id:'base-1',asset:'BTC',status:'open'}]}},
    performance:{scopes:[{id:'scope-a',forward_gain:0.1}]}};
  const kv={get:async(key,type)=>key==='latest'?receipt:null,
    put:async()=>{throw new Error('stream tests never write KV');}};
  doInstance.env={EVIDENCE_KV:kv};
  const env={BOARD_LIVE:boardLive,RIVAL_STREAM_HMAC_SECRET:SECRET,EVIDENCE_KV:kv};

  const state=async()=>await (await cx.worker.fetch(new Request(AUD+'/stream/state'),env)).json();
  const status=async()=>await (await cx.worker.fetch(new Request(AUD+'/stream/status'),env)).json();

  // Dark by default: no secret provisioned -> 503, never an open door.
  const darkEnv={BOARD_LIVE:boardLive};
  const darkRes=await cx.worker.fetch(batchRequest(batch('boot-0',1,[])),darkEnv);
  assert.equal(darkRes.status,503,'ingest without a provisioned secret stays dark');
  assert.equal((await darkRes.json()).error,'stream_not_provisioned');

  // Dark by default: no BOARD_LIVE binding -> 503.
  const unboundRes=await cx.worker.fetch(batchRequest(batch('boot-0',1,[])),
    {RIVAL_STREAM_HMAC_SECRET:SECRET});
  assert.equal(unboundRes.status,503);
  assert.equal((await unboundRes.json()).error,'stream_not_bound');

  // Bad signature -> 403 and the rejection is counted, not silent.
  const badRes=await cx.worker.fetch(batchRequest(batch('boot-1',1,[]),'wrong-secret-wrong-secret-wrong'),env);
  assert.equal(badRes.status,403,'a bad HMAC is rejected');
  assert.equal((await badRes.json()).error,'unverified_stream');
  assert.equal((await status()).rejected_batches,1,'rejections are counted visibly');

  // Stale sent_at -> 403 even with a valid signature.
  const staleBody=batch('boot-1',1,[],{sent_at:new Date(Date.now()-3600000).toISOString()});
  const staleRes=await cx.worker.fetch(batchRequest(staleBody),env);
  assert.equal(staleRes.status,403,'a stale batch is rejected');
  assert.equal((await status()).rejected_batches,2);

  // First valid batch: new epoch adopts the receipt base, then applies.
  const first=batch('boot-1',1,[
    {id:'boot-1:1',type:'counts',counts:{issued_total:100,settled_total:80,issued_24h:50,settled_24h:40}},
    {id:'boot-1:2',type:'recent_call',row:{call_id:'call-1',asset:'BTC',status:'open',probability_up:0.6}},
    {id:'boot-1:3',type:'host_health',streamer:{queue_depth:0,dropped:0,last_flush_ok:true}},
  ]);
  const firstRes=await cx.worker.fetch(batchRequest(first),env);
  assert.equal(firstRes.status,200);
  const firstOut=await firstRes.json();
  assert.equal(firstOut.applied,3,'all three events apply');
  assert.equal(firstOut.need_resync,true,'a fresh epoch needs a snapshot before it is whole');
  let view=await state();
  assert.equal(view.counts.issued_total,100);
  assert.equal(view.recent_calls[0].call_id,'call-1','streamed calls lead the recent list');
  assert.ok(view.recent_calls.some(r=>r.call_id==='call-1'));
  assert.equal(view.stream.base_captured_at,receipt.captured_at,
    'the receipt base was adopted under the deltas');
  assert.equal(view.stream.status,'resyncing');

  // Snapshot event completes the resync.
  const snap=batch('boot-1',4,[
    {id:'boot-1:4',type:'snapshot',state:{counts:{issued_total:100,settled_total:80,issued_24h:50,settled_24h:40},
      recent_calls:[{call_id:'call-1',asset:'BTC',status:'open',probability_up:0.6}],
      scopes:[{id:'scope-a',forward_gain:0.2}],live_grading:{},promotions:{},contexts:null}},
  ]);
  const snapOut=await (await cx.worker.fetch(batchRequest(snap),env)).json();
  assert.equal(snapOut.need_resync,false,'the snapshot clears the resync flag');
  view=await state();
  assert.equal(view.stream.status,'live','a fresh batch inside 45 s renders LIVE');
  assert.equal(view.scopes[0].forward_gain,0.2,'snapshot scopes replace base scopes');

  // Replay of the first batch verbatim: nothing double-applies.
  const replayOut=await (await cx.worker.fetch(batchRequest(first),env)).json();
  assert.equal(replayOut.applied,0,'a replayed batch applies nothing');
  assert.ok(replayOut.duplicates_skipped>=3,'replayed events are counted as duplicates');
  view=await state();
  assert.equal(view.counts.issued_total,100,'a replay can never double-count');
  assert.equal(view.recent_calls.filter(r=>r.call_id==='call-1').length,1);

  // Grading patches the streamed row by id.
  const graded=batch('boot-1',5,[
    {id:'boot-1:5',type:'call_graded',call_id:'call-1',outcome_up:1,brier:0.16,
     settled_at:new Date().toISOString()},
  ]);
  await cx.worker.fetch(batchRequest(graded),env);
  view=await state();
  assert.equal(view.recent_calls[0].status,'graded');
  assert.equal(view.recent_calls[0].brier,0.16);

  // Kill test (threshold proof): with the last batch 50 s old the stream
  // must read DOWN — inside the spec's 60 s flag bound at a 45 s
  // threshold. (Production timing is proven live after deploy; the
  // threshold logic itself is proven here.)
  doInstance.meta.last_batch_at=new Date(Date.now()-50000).toISOString();
  assert.equal((await status()).status,'down',
    'a silent stream flags DOWN once the heartbeat window passes');
  doInstance.meta.last_batch_at=new Date(Date.now()-5000).toISOString();
  assert.equal((await status()).status,'live','a fresh batch age clears DOWN');

  // A sequence gap asks for resync instead of silently losing events.
  const gap=batch('boot-1',40,[
    {id:'boot-1:40',type:'counts',counts:{issued_total:101,settled_total:81,issued_24h:51,settled_24h:41}},
  ]);
  const gapOut=await (await cx.worker.fetch(batchRequest(gap),env)).json();
  assert.equal(gapOut.need_resync,true,'a sequence gap requests resync');
  assert.equal((await status()).gaps,1);
  assert.equal((await status()).status,'resyncing',
    'a fresh but gapped stream reads RESYNCING, not LIVE');

  // DO restart: a new instance over the same storage rebuilds state.
  doInstance=new cx.BoardLiveDO(doState,{EVIDENCE_KV:kv});
  view=await state();
  assert.equal(view.counts.issued_total,101,'state survives a DO restart');
  assert.equal(view.recent_calls[0].call_id,'call-1','recent calls survive a DO restart');

  // An old-epoch batch arriving after a newer epoch is rejected whole.
  const boot2=batch('boot-2',1,[
    {id:'boot-2:1',type:'snapshot',state:{counts:{issued_total:200,settled_total:150,issued_24h:60,settled_24h:45},
      recent_calls:[],scopes:[],live_grading:{},promotions:{},contexts:null}},
  ],{sent_at:new Date(Date.now()+1000).toISOString()});
  await cx.worker.fetch(batchRequest(boot2),env);
  const oldEpoch=batch('boot-1',41,[
    {id:'boot-1:41',type:'counts',counts:{issued_total:999,settled_total:999,issued_24h:9,settled_24h:9}},
  ],{sent_at:new Date(Date.now()-60000).toISOString()});
  const oldOut=await (await cx.worker.fetch(batchRequest(oldEpoch),env)).json();
  assert.equal(oldOut.epoch_rejected,true,'an old-epoch batch is dropped whole');
  view=await state();
  assert.equal(view.counts.issued_total,200,'the newer epoch state is untouched');

  // Partial snapshots never wipe blocks they do not carry: boot-2's
  // snapshot above arrived with empty recent_calls/scopes (a just-booted
  // emitter), and the graded call and scope from boot-1 must survive —
  // the receipt base + earlier deltas are the floor, not a blank.
  assert.ok(view.recent_calls.some(r=>r.call_id==='call-1'),
    'a partial snapshot does not wipe earlier recent calls');
  assert.ok(view.scopes.some(s=>s.id==='scope-a'),
    'a partial snapshot does not wipe earlier scopes');
  const partial=batch('boot-2',2,[
    {id:'boot-2:2',type:'snapshot',state:{counts:{issued_total:201,settled_total:151,issued_24h:61,settled_24h:46}}},
  ]);
  await cx.worker.fetch(batchRequest(partial),env);
  view=await state();
  assert.equal(view.counts.issued_total,201,'a partial snapshot still applies its counts');
  assert.ok(view.recent_calls.some(r=>r.call_id==='call-1'),
    'a counts-only snapshot leaves recent calls intact');

  console.log('Evidence live stream apply, replay, gap, kill-threshold and restart regressions passed');
}
main().catch(error=>{console.error(error);process.exitCode=1});
