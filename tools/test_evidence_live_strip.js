/* Live strip regressions (LIVE-RELAY-SPEC.md L5): extract the strip
   script from the board worker's served HTML and drive its render path
   with stub DOM + fake /live-state views. The strip must show LIVE with
   the stream age, STREAM DOWN (never dressed as live) once the stream
   is stale, RESYNCING while rebuilding, and must hide entirely when
   the stream is unavailable (the board then renders exactly as today). */
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'..','web/evidence-board/worker.js'),'utf8');

const start=source.indexOf("(function(){\\n'use strict';\\nvar strip=null");
assert.ok(start>=0,'live strip script is present in the served HTML');
const end=source.indexOf('})();',start);
assert.ok(end>start,'live strip script is complete');
const code=source.slice(start,end+5).replace(/\\n/g,'\n');

function makeEl(){
  // The strip creates its element with an inline style attribute that
  // starts at display:none; model that as the style object.
  return {style:{display:'none'},textContent:'',id:'',attrs:{},
    setAttribute(name,value){this.attrs[name]=value;}};
}
async function drive(view){
  const stripEl=makeEl();
  const body={firstChild:null,
    contains:el=>el===stripEl,
    insertBefore(el){stripEl.ref=el;}};
  const cx={
    console,CustomEvent:class{constructor(type,init){this.type=type;this.detail=init&&init.detail;}},
    document:{hidden:false,body,
      getElementById:()=>null,
      createElement:()=>stripEl},
    location:{protocol:'https:',host:'board.test'},
    fetch:async url=>{assert.equal(url,'/live-state');
      return {json:async()=>view};},
    WebSocket:class{constructor(){this.readyState=0;}},
    setInterval:()=>0,clearInterval:()=>{},
  };
  cx.window=cx;
  cx.window.dispatchEvent=()=>true;
  vm.createContext(cx);
  vm.runInContext(code,cx);
  await new Promise(r=>setTimeout(r,10));
  return {stripEl,window:cx.window};
}

async function main(){
  const base={counts:{issued_total:14468,settled_total:9988},
    recent_calls:[],scopes:[],live_grading:{},promotions:{},contexts:null};
  let out=await drive({...base,stream:{status:'live',age_seconds:4,
    base_captured_at:new Date().toISOString()}});
  assert.match(out.stripEl.textContent,/^LIVE /,'a fresh stream renders LIVE');
  assert.match(out.stripEl.textContent,/issued 14468/,'streamed counts reach the strip');
  assert.equal(out.window.__liveState.stream.status,'live',
    'the live view is exposed for in-place section updates');

  out=await drive({...base,stream:{status:'live',age_seconds:3,
    base_captured_at:new Date(Date.now()-20*60000).toISOString()}});
  assert.match(out.stripEl.textContent,/^STALE DATA /,
    'a fresh heartbeat over a 20-minute-old snapshot is stale data, not LIVE');
  assert.match(out.stripEl.textContent,/20 min old/,'the strip names the data age');
  assert.match(out.stripEl.textContent,/issued 14468 \(all-time total\)/,
    'totals are labelled as all-time, distinct from the 24h window counts');

  out=await drive({...base,stream:{status:'down',age_seconds:50,
    base_captured_at:new Date().toISOString()}});
  assert.match(out.stripEl.textContent,/^STREAM DOWN /,
    'a stale stream renders STREAM DOWN, never LIVE');

  out=await drive({...base,stream:{status:'resyncing',age_seconds:2,
    base_captured_at:new Date().toISOString()}});
  assert.match(out.stripEl.textContent,/^RESYNCING /);

  out=await drive({...base,stream:{status:'awaiting_first_batch',age_seconds:null,
    base_captured_at:new Date().toISOString()}});
  assert.match(out.stripEl.textContent,/waiting for the bot/);

  out=await drive({stream:{status:'unavailable',reason:'board_live_not_bound'}});
  assert.equal(out.stripEl.style.display,'none',
    'an unavailable stream hides the strip: the board renders as today');

  console.log('Evidence live strip LIVE / STREAM DOWN / RESYNCING / hidden regressions passed');
}
main().catch(error=>{console.error(error);process.exitCode=1});
