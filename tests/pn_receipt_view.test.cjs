const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync('static/warehouse.js','utf8');
const render=source.slice(source.indexOf('  function renderLines()'),source.indexOf('  function render()'));
for(const role of ['admin','worker']) test(`PN receipt composition renders in ${role} without worker-only elements`,()=>{
  const elements=Object.fromEntries(['unmarked-filter','unmarked-hint','line-count','lines'].map(id=>[id,{}]));
  if(role==='worker')elements['product-count']={};
  const current={receipt_mode:'pn',check_current:false,result:null,
    lines:[{pn_line_id:'line-1',pn:'PN<1>',quantity:100}],
    scans:[{document_gtin:'line-1',validation:{quantity:40}}]};
  const context=vm.createContext({current,$:id=>elements[id]||null,esc:s=>String(s).replaceAll('<','&lt;').replaceAll('>','&gt;')});
  vm.runInContext(render+'\nrenderLines();',context);
  assert.match(elements['lines'].innerHTML,/PN&lt;1&gt;/);
  assert.match(elements['lines'].innerHTML,/<td>40<\/td><td>60<\/td>/);
  assert.equal(elements['line-count'].textContent,'Позиции PN: 1');
});
