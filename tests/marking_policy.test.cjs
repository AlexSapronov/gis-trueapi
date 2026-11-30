const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/upd.js', 'utf8');
function setup(action, reason) {
  const elements = new Map();
  const $ = id => {
    if (!elements.has(id)) elements.set(id, {value:'',hidden:false,files:[{size:1}],reset(){},querySelector(){return {};}});
    return elements.get(id);
  };
  const info = {withdrawal_reason:reason, marking_policy:{action,label:'Действие',warning:action==='clarify'?'Уточните у менеджера':''},upload_id:'u',number:'1',rows:[],warnings:[]};
  const context = vm.createContext({document:{getElementById:$}, FormData:class {append(){}}});
  vm.runInContext(source+';this.UpdEditor=UpdEditor;', context);
  const editor = new context.UpdEditor({json:async()=>info});
  editor.doc={id:'d'};editor.key='k';
  return {editor,$};
}
test('transfer defaults remove source withdrawal reason', async()=>{
  const x=setup('transfer','3');await x.editor.upload();assert.equal(x.$('upd-withdrawal-reason').value,'');
});
test('withdrawal requires explicit reason when source has none or unusual value', async()=>{
  for (const reason of ['',null]) {const x=setup('withdraw',reason);await x.editor.upload();assert.equal(x.$('upd-withdrawal-reason').value,'choose');}
});
test('withdrawal keeps a valid source reason', async()=>{
  const x=setup('withdraw','3');await x.editor.upload();assert.equal(x.$('upd-withdrawal-reason').value,'3');
});
test('unknown INN preserves source and shows manager warning', async()=>{
  for (const reason of ['', '2', null]) {const x=setup('clarify',reason);await x.editor.upload();assert.equal(x.$('upd-withdrawal-reason').value,reason??'keep');assert.match(x.$('upd-status').textContent,/Уточните у менеджера/);}
});
