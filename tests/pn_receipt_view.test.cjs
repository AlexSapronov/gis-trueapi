const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync('static/warehouse.js','utf8');
const render=source.slice(source.indexOf('  function renderLines()'),source.indexOf('  function render()'));
for(const role of ['admin','worker']) test(`PN receipt composition renders in ${role} without worker-only elements`,()=>{
  const elements=Object.fromEntries(['unmarked-filter','unmarked-hint','line-count','lines','hide-completed'].map(id=>[id,{}]));
  if(role==='worker')elements['product-count']={};
  const current={receipt_mode:'pn',check_current:false,result:null,
    lines:[{pn_line_id:'line-1',pn:'PN<1>',quantity:100}],
    scans:[{document_gtin:'line-1',validation:{quantity:40}}]};
  const context=vm.createContext({current,$:id=>elements[id]||null,esc:s=>String(s).replaceAll('<','&lt;').replaceAll('>','&gt;')});
  vm.runInContext(render+'\nrenderLines();',context);
  assert.match(elements['lines'].innerHTML,/PN&lt;1&gt;/);
  assert.match(elements['lines'].innerHTML,/<td>40<\/td><td>60<\/td>/);
  assert.equal(elements['line-count'].textContent,'Показано PN: 1 из 1');
});

test('PN completed filter keeps stale, checking and erroneous lines visible',()=>{
  const elements=Object.fromEntries(['unmarked-filter','unmarked-hint','line-count','lines','hide-completed'].map(id=>[id,{}]));
  elements['hide-completed'].checked=true;
  const current={receipt_mode:'pn',check_current:true,checking:false,scans:[],
    lines:[{pn_line_id:'done',pn:'DONE',quantity:100},{pn_line_id:'pending',pn:'PENDING',quantity:100}],
    result:{rows:[{pn_line_id:'done',actual:100,remaining:0},{pn_line_id:'pending',actual:0,remaining:100}],codes:[]}};
  const context=vm.createContext({current,$:id=>elements[id]||null,esc:String});
  vm.runInContext(render,context);
  const draw=()=>vm.runInContext('renderLines()',context);
  draw();assert.doesNotMatch(elements.lines.innerHTML,/DONE/);assert.match(elements.lines.innerHTML,/PENDING/);
  current.check_current=false;draw();assert.match(elements.lines.innerHTML,/DONE/);
  current.check_current=true;current.checking=true;draw();assert.match(elements.lines.innerHTML,/DONE/);
  current.checking=false;current.result.codes=[{pn_line_id:'done',errors:['invalid']}];draw();assert.match(elements.lines.innerHTML,/DONE/);
});
