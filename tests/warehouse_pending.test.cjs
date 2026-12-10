const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const crypto=require('node:crypto').webcrypto;
const journal=fs.readFileSync('static/warehouse-pending.js','utf8');
const source=fs.readFileSync('static/warehouse.js','utf8');
function storage() {
  const entries=new Map();
  return {get length(){return entries.size;},key:i=>[...entries.keys()][i],
    getItem:k=>entries.get(k)??null,setItem:(k,v)=>entries.set(k,v),removeItem:k=>entries.delete(k)};
}
function load(localStorage) {
  const context=vm.createContext({window:{},localStorage,crypto,Uint8Array});
  vm.runInContext(journal,context);return context.window.WarehousePending;
}
test('closing a tab preserves unsent scans and independent writers do not overwrite them',()=>{
  const disk=storage(),one=load(disk),two=load(disk);
  const a=one.create('first'),b=two.create('second');
  one.save('invoice',a);two.save('invoice',b);two.save('other',two.create('third'));
  assert.deepEqual(Array.from(load(disk).read('invoice'),s=>s.code).sort(),['first','second']);
  one.remove(a);
  assert.deepEqual(Array.from(load(disk).read('invoice'),s=>s.code),['second']);
  assert.equal(load(disk).read('other').length,1);
});
function flushSandbox(response) {
  const current={id:'invoice'},queue=[{id:'a',code:'bad'},{id:'b',code:'good'}],removed=[];
  const context=vm.createContext({current,queue,mobile:null,flushing:false,queueError:false,flow:null,
    $:()=>({open:false}),pendingState(){},savePending(){},message(){},focus:{focus(){}},maybeReload(){},WarehouseGuide:{signal(){}},
    acknowledgePending(){removed.push(queue.shift().id);},
    json:response,refresh:async()=>{current.scan_rejection={id:'reject'};}});
  vm.runInContext(source.slice(source.indexOf('  async function flush()'),source.indexOf('  function updateDuplicateActions()')),context);
  return {context,queue,removed};
}
test('rejecting the first scan preserves the tail and pauses transmission',async()=>{
  let calls=0;const x=flushSandbox(async()=>{calls++;return {rejected:true};});
  await x.context.flush();
  assert.equal(calls,1);assert.deepEqual(x.removed,['a']);
  assert.equal(x.queue.length,1);assert.equal(x.queue[0].code,'good');
  assert.equal(x.context.queueError,true);
});
test('an unavailable API keeps the entire queue until an explicit retry',async()=>{
  const x=flushSandbox(async()=>{throw Object.assign(new Error('timeout'),{status:503});});
  await x.context.flush();
  assert.equal(x.queue.length,2);assert.deepEqual(x.removed,[]);
  assert.equal(x.context.queueError,true);
});
