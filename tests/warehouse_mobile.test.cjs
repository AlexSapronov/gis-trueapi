const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync('static/warehouse-mobile.js','utf8');
function native() {
  const sent=[];
  const window={WarehouseHost:{postMessage:value=>sent.push(JSON.parse(value))}};window.top=window;
  const context=vm.createContext({window,document:{addEventListener(){},documentElement:{}},MutationObserver:class{observe(){}}});
  vm.runInContext(source,context);
  return {mobile:window.WarehouseMobile,sent};
}
test('native context does not cause queue/DOM feedback subscription loops',()=>{
  const {mobile,sent}=native();
  mobile.context({id:'task',version:1},true);
  mobile.context({id:'task',version:1},true);
  assert.equal(sent.filter(m=>m.type==='context').length,1);
  mobile.context({id:'task',version:2},false);
  assert.equal(sent.filter(m=>m.type==='context').length,2);
});
test('bridge JSON preserves GS, quotes, slashes and long crypto without JS interpolation',()=>{
  const {mobile,sent}=native();
  const raw='01AbCd\x1d91EE12\x1d92"\\+/='+ 'X'.repeat(2000);
  mobile.capture(raw);
  assert.equal(sent.at(-1).data.raw,raw);
  assert.equal(sent.at(-1).v,1);
});
test('ordinary browser keeps its own queue without native capability',()=>{
  const window={};vm.runInNewContext(source,{window});
  assert.equal(window.WarehouseMobile,undefined);
});
test('chosen discovery code pins its intended document and preserves the payload',()=>{
  const {mobile,sent}=native();
  const raw='01AbC\x1d91EE12\x1d92"\\+/=';
  mobile.captureSelected(raw,'chosen-task');
  assert.equal(sent.at(-1).data.document,'chosen-task');
  assert.equal(sent.at(-1).data.raw,raw);
});
test('APK JavaScript flush cannot independently transmit native queue',async()=>{
  const warehouse=fs.readFileSync('static/warehouse.js','utf8');
  let sent=0;
  const context=vm.createContext({mobile:{available:true},json:()=>{sent++;}});
  vm.runInContext(warehouse.slice(warehouse.indexOf('  async function flush()'),warehouse.indexOf('  function updateDuplicateActions()')),context);
  await context.flush();assert.equal(sent,0);
});

test('successful fresh poll re-arms native sender even for identical context',()=>{
  const {mobile,sent}=native();
  const doc={id:'task',version:1,revision:1};
  mobile.context(doc,true);
  mobile.context(doc,true);
  mobile.context(doc,true,true);
  assert.equal(sent.filter(m=>m.type==='context').length,2);
  assert.equal(sent.at(-1).data.allowed,true);
  mobile.context(doc,false);
  mobile.context(doc,false,true);
  assert.equal(sent.filter(m=>m.type==='context').length,3);
  assert.equal(sent.at(-1).data.allowed,false);
});
test('fresh permitted poll restarts exhausted pending head once, preserving its id',()=>{
  const {mobile,sent}=native();
  const doc={id:'task',version:1,revision:1};
  mobile.context(doc,true);
  mobile.rows=[{id:'first',state:'pending',attempts:5},{id:'second',state:'pending',attempts:5}];
  mobile.context(doc,true);
  mobile.context(doc,false,true);
  assert.equal(sent.filter(m=>m.type==='retry').length,0);
  mobile.context(doc,true,true);
  mobile.context(doc,true,true);
  assert.deepEqual(sent.filter(m=>m.type==='retry').map(m=>m.data),[{id:'first'}]);
  mobile.rows[0].state='saved';
  mobile.context(doc,true,true);
  assert.deepEqual(sent.filter(m=>m.type==='retry').map(m=>m.data),[{id:'first'},{id:'second'}]);
});
test('business action and split selection are not automatically retried',()=>{
  const {mobile,sent}=native();
  const doc={id:'task',version:1,revision:1};
  mobile.context(doc,true);
  mobile.rows=[{id:'first',state:'action',attempts:5},{id:'second',state:'pending',attempts:5}];
  mobile.context(doc,true,true);
  mobile.rows.shift();
  mobile.context({...doc,split_selection:{id:'split'}},true,true);
  assert.equal(sent.filter(m=>m.type==='retry').length,0);
});

test('one explicit recovery approval retries all 121 original stale-context rows once',()=>{
  const {mobile,sent}=native();
  const doc={id:'task',status:'active',version:2,revision:2};
  mobile.context(doc,true);
  const rows=Array.from({length:121},(_,i)=>({id:'scan-'+i,state:'pending',attempts:0}));
  const conflict=r=>{r.state='action';r.result={code:'mobile_context_changed'};};
  conflict(rows[0]);mobile.rows=rows;
  mobile.context(doc,true,true);
  assert.equal(sent.filter(m=>m.type==='retry').length,0);
  assert.equal(mobile.approveContextRecovery(),true);
  rows.push({id:'new-scan',state:'pending',attempts:0});
  for(let i=0;i<121;i++){
    conflict(rows[i]);
    mobile.context(doc,false,true);
    assert.equal(sent.filter(m=>m.type==='retry').length,i);
    mobile.context(doc,true,true);
    mobile.context(doc,true,true);
    assert.equal(sent.filter(m=>m.type==='retry').length,i+1);
    assert.equal(sent.filter(m=>m.type==='retry').at(-1).data.id,rows[i].id);
    rows[i].state='saved';
  }
  conflict(rows[121]);mobile.context(doc,true,true);
  assert.equal(sent.filter(m=>m.type==='retry').length,121);
});
test('context recovery does not retry other errors, blocked tasks or a different task',()=>{
  const {mobile,sent}=native();
  const doc={id:'task',status:'active',version:2,revision:2};
  const conflict={id:'first',state:'action',result:{code:'mobile_context_changed'}};
  mobile.context(doc,true);
  mobile.rows=[conflict,{id:'second',state:'action',result:{code:'pn_selection_required'}}];
  assert.equal(mobile.approveContextRecovery(),true);
  mobile.context({...doc,split_locked:true},true,true);
  mobile.context({...doc,scan_rejection:{id:'reject'}},true,true);
  mobile.context({...doc,checking:true},true,true);
  assert.equal(sent.filter(m=>m.type==='retry').length,0);
  mobile.context(doc,true,true);
  conflict.state='saved';
  mobile.context(doc,true,true);
  assert.equal(sent.filter(m=>m.type==='retry').length,1);
  mobile.context({...doc,id:'other'},true,true);
  mobile.rows=[{id:'first',state:'action',result:{code:'mobile_context_changed'}}];
  mobile.context({...doc,id:'other'},true,true);
  assert.equal(sent.filter(m=>m.type==='retry').length,1);
});

test('a further change to business context invalidates recovery approval',()=>{
  const {mobile,sent}=native();
  const doc={id:'task',status:'active',version:2,revision:2};
  mobile.context(doc,true);
  mobile.rows=[{id:'first',state:'action',result:{code:'mobile_context_changed'}}];
  assert.equal(mobile.approveContextRecovery(),true);
  // New snapshot with changed business context; no automatic retry.
  mobile.context({...doc,org_inn:'changed'},true,true);
  assert.equal(sent.filter(m=>m.type==='retry').length,0);
});

test('KITU feedback shows the count and the server reason for a failed membership check',async()=>{
  const shown=[];
  const window={WarehouseHost:{postMessage(){}}, ScanScreen:{hide(){},blocked:()=>false,
    show:(...args)=>shown.push(args),error:(...args)=>shown.push(args)}};
  window.top=window;
  vm.runInNewContext(source,{window,document:{addEventListener(){},documentElement:{}},MutationObserver:class{observe(){}}});
  window.WarehouseMobile.context({id:'job'},true);
  const reply=(state,body)=>window.WarehouseHost.onmessage({data:JSON.stringify({
    type:'result',id:'read',v:1,state,body,document:'job'})});
  await reply('verified',{kitu:'box',added:10,total:10,mobile:{quantity:1500}});
  assert.equal(shown[0][2],'Добавлено КМ: 10 из 10');
  await reply('action',{code:'kitu_links',message:'Подтверждено 9 из 10'});
  assert.equal(shown[1][0],'Подтверждено 9 из 10');
});
