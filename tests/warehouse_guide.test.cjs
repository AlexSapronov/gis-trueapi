const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const context=vm.createContext({window:{}});
vm.runInContext(fs.readFileSync('static/warehouse-guide.js','utf8'),context);
const guide=context.window.WarehouseGuide;
test('progress counts goods inside each package and excludes unmarked plan',()=>{
  const d={lines:[{gtin:'a',pn:'PART',quantity:300},{gtin:'',quantity:1000}],
    scans:[{id:'1',gtin:'a',cis:'cis1',validation:{quantity:40,errors:[]}},{id:'2',gtin:'a',cis:'cis2',validation:{quantity:60,errors:[]}}]};
  const r=guide.summary(d);
  assert.equal(r.quantity,100);assert.equal(r.total,300);assert.equal(r.pending,0);
  assert.equal(r.last.pn,'PART');assert.equal(r.last.quantity,60);
});
test('unverified and failed packages cannot inflate confirmed quantity',()=>{
  const d={lines:[{gtin:'a',quantity:300}],check_current:false,
    result:{codes:[{scan_id:'1',quantity:300,errors:[]}]},
    scans:[{id:'1',gtin:'a',cis:'1'},{id:'2',gtin:'a',cis:'2',validation:{quantity:100,errors:['bad status']}}]};
  const r=guide.summary(d);assert.equal(r.quantity,0);assert.equal(r.pending,1);assert.equal(r.errors,1);
});
test('a current document check takes precedence over earlier per-scan quantities',()=>{
  const d={receipt_mode:'pn',lines:[{pn_line_id:'pn',pn:'PART',quantity:100}],check_current:true,
    result:{codes:[{scan_id:'1',quantity:20,errors:[]}]},
    scans:[{id:'1',gtin:'a',document_gtin:'pn',cis:'code',validation:{quantity:40,errors:[]}}]};
  const r=guide.summary(d);assert.equal(r.quantity,20);assert.equal(r.last.quantity,20);assert.equal(r.total,100);
});
