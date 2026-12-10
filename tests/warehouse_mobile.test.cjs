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
