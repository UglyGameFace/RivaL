/* The collector's HMAC receipt channel (/stream/receipt): the in-bot
 * evidence-board feed publishes the base-layer receipt here because the
 * GitHub OIDC publisher is retired. Pins: HMAC auth (current secret,
 * previous-secret fallback), validate mode stores NOTHING, publish mode
 * stores through the same path as /ingest with honest provenance, the
 * build() timestamp gates still bind, and the OIDC identity build()
 * stamps by default is byte-identical to before the refactor. */
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {webcrypto}=require('node:crypto');
const source=fs.readFileSync(path.join(__dirname,'..','web','evidence-board','collector.js'),'utf8');

const SECRET='test-stream-secret-for-receipt-tests-0123456789';
const PREVIOUS='previous-stream-secret-for-receipt-tests-9876';

async function hmacHex(secret,text){
  const key=await webcrypto.subtle.importKey('raw',new TextEncoder().encode(secret),
    {name:'HMAC',hash:'SHA-256'},false,['sign']);
  const sig=await webcrypto.subtle.sign('HMAC',key,new TextEncoder().encode(text));
  return [...new Uint8Array(sig)].map(b=>b.toString(16).padStart(2,'0')).join('');
}

async function main(){
  const cx={Request,Response,URL,Date,TextDecoder,TextEncoder,Uint8Array,atob,
    crypto:webcrypto,fetch:async()=>{throw Error('no external fetch expected');}};
  vm.createContext(cx);
  vm.runInContext(source
    .replace('export class AlertThrottleDO','globalThis.AlertThrottleDO = class AlertThrottleDO')
    .replace('export class BoardLiveDO','globalThis.BoardLiveDO = class BoardLiveDO')
    .replace('export default {','globalThis.worker = {'),cx);

  const records=new Map();
  const env={EVIDENCE_KV:{get:async key=>records.has(key)?JSON.parse(records.get(key)):null,
    put:async(key,value)=>{records.set(key,value);}},
    RIVAL_STREAM_HMAC_SECRET:SECRET,
    RIVAL_STREAM_HMAC_SECRET_PREVIOUS:PREVIOUS};

  const capturedAt=new Date(Date.now()-60000).toISOString();
  const payload={schema_version:1,captured_at:capturedAt,
    collection:{event:'schedule',dispatch_type:'in-bot-board-feed',
      run_id:null,run_attempt:null,attempted_at:capturedAt,coalesced:false},
    sources:{postgres:{status:'ok',reason:null,checked_at:capturedAt,
      freshness_seconds:3600}},
    host:{status:'verified',forecast_status:'fresh',learning_status:'fresh'},
    database:{status:'verified_read'},
    drive:{status:'unavailable',reports:[]},
    github:{status:'unavailable',fetched_at:null,prs:[],runs:[]},
    performance:{status:'unavailable'},
    live_grading:{schema:'rival-live-grading-v1',status:'recorded',
      tests:[{id:'late-window',status:'ACCRUAL'}],completed_tests:[],
      live_model:null},
    training:null};
  const raw=JSON.stringify(payload);
  const url='https://rival-evidence-collector.staytrippynlw.workers.dev/stream/receipt';
  const post=(body,headers)=>new Request(url,{method:'POST',headers,body});

  // No secret provisioned: the channel stays dark, never open.
  const dark=await cx.worker.fetch(post(raw,{'x-stream-signature':
    await hmacHex(SECRET,raw)}),{EVIDENCE_KV:env.EVIDENCE_KV});
  assert.equal(dark.status,503);
  assert.equal((await dark.json()).error,'stream_not_provisioned');

  // Bad signature: rejected, nothing stored.
  const bad=await cx.worker.fetch(post(raw,{'x-stream-signature':'0'.repeat(64)}),env);
  assert.equal(bad.status,403);
  assert.equal((await bad.json()).error,'unverified_stream');
  assert.equal(records.size,0,'A rejected receipt must never be stored');

  // Validate mode (the shadow gate): cleaned and reported, NOT stored.
  const sig=await hmacHex(SECRET,raw);
  const validated=await cx.worker.fetch(post(raw,
    {'x-stream-signature':sig,'x-receipt-mode':'validate'}),env);
  assert.equal(validated.status,200);
  const vbody=await validated.json();
  assert.equal(vbody.status,'validated');
  assert.equal(vbody.captured_at,capturedAt);
  assert.match(vbody.digest,/^[0-9a-f]{64}$/);
  assert.deepEqual(vbody.sections.live_grading_blocks,['late-window']);
  assert.equal(vbody.sections.host,'verified');
  assert.equal(records.size,0,'Validate mode must store nothing');

  // The previous secret still verifies during a rotation.
  const rotated=await cx.worker.fetch(post(raw,
    {'x-stream-signature':await hmacHex(PREVIOUS,raw),
     'x-receipt-mode':'validate'}),env);
  assert.equal(rotated.status,200,'Previous-secret fallback must verify');

  // Publish mode: stored with honest HMAC provenance.
  const published=await cx.worker.fetch(post(raw,{'x-stream-signature':sig}),env);
  assert.equal(published.status,202);
  const pbody=await published.json();
  assert.equal(pbody.status,'accepted');
  assert.equal(pbody.run_id,String(Date.parse(capturedAt)),
    'The receipt run_id is its own capture instant');
  const stored=JSON.parse(records.get('latest'));
  assert.equal(stored.provenance.method,'hmac-stream');
  assert.equal(stored.provenance.verified,true);
  assert.equal(stored.provenance.workflow,'in-bot-board-feed');
  assert.equal(stored.provenance.source_url,null);
  assert.equal(stored.collection.dispatch_type,'in-bot-board-feed');
  assert.equal(stored.live_grading.tests[0].id,'late-window');

  // A stale replay cannot move the snapshot backwards.
  const older={...payload,captured_at:new Date(Date.now()-3600000).toISOString()};
  const olderRaw=JSON.stringify(older);
  const stale=await cx.worker.fetch(post(olderRaw,
    {'x-stream-signature':await hmacHex(SECRET,olderRaw)}),env);
  assert.equal(stale.status,200);
  assert.equal((await stale.json()).status,'stale_ignored');
  assert.equal(JSON.parse(records.get('latest')).captured_at,capturedAt);

  // build()'s timestamp gates bind this channel too: a capture dated
  // beyond the 5-minute future allowance is refused before storage.
  const future={...payload,captured_at:new Date(Date.now()+3600000).toISOString()};
  const futureRaw=JSON.stringify(future);
  const refused=await cx.worker.fetch(post(futureRaw,
    {'x-stream-signature':await hmacHex(SECRET,futureRaw)}),env);
  assert.equal(refused.status,400);
  assert.equal((await refused.json()).error,'invalid_receipt');

  // Oversize bodies are refused before parsing.
  const big=' '.repeat(128001);
  const tooBig=await cx.worker.fetch(post(big,
    {'x-stream-signature':await hmacHex(SECRET,big)}),env);
  assert.equal(tooBig.status,413);

  // The OIDC path's build() output is unchanged by the refactor: the
  // default identity stamps exactly the historical provenance.
  const oidcClean=cx.build(payload,{runId:'123456789'});
  assert.equal(oidcClean.provenance.method,'github-actions-oidc');
  assert.equal(oidcClean.provenance.workflow,'evidence-board-receipt.yml');
  assert.equal(oidcClean.provenance.source_url,
    'https://github.com/UglyGameFace/RivaL/actions/runs/123456789');
  const hmacClean=cx.build(payload,{runId:String(Date.parse(capturedAt)),
    method:'hmac-stream',workflow:'in-bot-board-feed',sourceUrl:null});
  assert.equal(hmacClean.provenance.method,'hmac-stream');
  assert.equal(hmacClean.provenance.source_url,null);

  // A stream receipt carrying the github + training sections (the
  // in-bot public GitHub read): the side snapshots are stored, and
  // the github snapshot's provenance names the channel that actually
  // carried it -- 'hmac-stream', with NO fabricated Actions run id.
  const capturedAt2=new Date(Date.now()-30000).toISOString();
  const ghPr={number:939,title:'Just merged',state:'closed',
    merged_at:'2026-12-02T09:00:00.000Z',merge_commit_sha:'c'.repeat(40),
    created_at:'2026-12-02T08:00:00.000Z',updated_at:'2026-12-02T09:00:00.000Z',
    head_sha:'d'.repeat(40),base_sha:'e'.repeat(40)};
  const ghRun={id:46850000001,name:'CI',event:'push',status:'completed',
    conclusion:'success',head_sha:'f'.repeat(40),
    created_at:'2026-12-02T11:00:00.000Z',updated_at:'2026-12-02T11:05:00.000Z',
    run_attempt:1};
  const trainingRun={id:46770998266,
    name:'RivaL archive model weekly training',event:'workflow_dispatch',
    status:'completed',conclusion:'success',head_sha:'a'.repeat(40),
    created_at:'2026-12-01T23:34:02.000Z',
    updated_at:'2026-12-02T00:13:13.000Z',run_attempt:1};
  const payload2={...payload,captured_at:capturedAt2,
    collection:{...payload.collection,attempted_at:capturedAt2},
    github:{status:'verified',fetched_at:capturedAt2,prs:[ghPr],runs:[ghRun]},
    training:{version:2,source:'github_actions_archive_model_training',
      workflow:'archive-model-training.yml',
      verified_at:trainingRun.updated_at,captured_at:capturedAt2,
      latest_run:trainingRun,recent_runs:[trainingRun]}};
  const raw2=JSON.stringify(payload2);
  const published2=await cx.worker.fetch(post(raw2,
    {'x-stream-signature':await hmacHex(SECRET,raw2)}),env);
  assert.equal(published2.status,202);
  const ghStored=JSON.parse(records.get('github-snapshot'));
  assert.equal(ghStored.method,'hmac-stream',
    'Stream-carried github snapshot must not claim the OIDC channel');
  assert.equal(ghStored.source_run_id,null,
    'Stream channel has no Actions run id to stamp');
  assert.equal(ghStored.repository,'UglyGameFace/RivaL');
  assert.equal(ghStored.fetched_at,capturedAt2);
  assert.equal(ghStored.prs[0].number,939);
  assert.equal(ghStored.runs[0].id,46850000001);
  const trStored=JSON.parse(records.get('training-report-latest'));
  assert.equal(trStored.verified_at,'2026-12-02T00:13:13.000Z');
  assert.equal(trStored.latest_run.id,46770998266);

  // The OIDC channel's github stamping is byte-identical to before:
  // same payload through the default identity keeps the historical
  // method and the real Actions run id.
  const oidcGh=cx.build(payload2,{runId:'123456789'});
  assert.equal(oidcGh.github.method,'github-actions-oidc');
  assert.equal(oidcGh.github.source_run_id,'123456789');

  console.log('Evidence collector HMAC receipt channel regressions passed');
}
main().catch(error=>{console.error(error);process.exitCode=1});
