const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const context=vm.createContext({window:{}});
vm.runInContext(fs.readFileSync('static/warehouse-guide.js','utf8'),context);
const guide=context.window.WarehouseGuide;
test('remaining quantities keep GTIN variants separate and do not offset overfill',()=>{
  const d={lines:[{gtin:'a',pn:'PART',quantity:50},{gtin:'b',pn:'PART',quantity:100},{pn:'BOLT',quantity:9}],
    scans:[{id:'1',gtin:'a',cis:'1',validation:{quantity:60,errors:[]}},{id:'2',gtin:'b',cis:'2'}]};
  const rows=guide.remaining(d);
  assert.equal(rows.length,2);assert.equal(rows[0].remaining,-10);assert.equal(rows[1].remaining,100);
  assert.equal(rows[1].pending,1);assert.equal(rows[1].actual,0);
});
test('a stale PN assignment cannot count as a verified receipt quantity',()=>{
  const d={receipt_mode:'pn',lines:[{pn_line_id:'line',pn:'NEW',quantity:100}],
    scans:[{id:'1',document_gtin:'line',confirmed_pn:'OLD',cis:'1',validation:{quantity:100,errors:[]}}]};
  assert.equal(guide.remaining(d)[0].remaining,100);assert.equal(guide.summary(d).pending,1);
});
test('recent scans retain duplicates separately from saved quantities and show queued uncertainty',()=>{
  const d={lines:[{gtin:'a',pn:'PART',quantity:100}],updated_at:'3',
    scans:[{id:'scan',gtin:'a',cis:'123456789',validation:{quantity:40,errors:[]}}]};
  const events=[{id:'op1',scanId:'scan',state:'saved',createdAt:1},{id:'op2',scanId:'scan',state:'duplicate',createdAt:2},
    {id:'old',scanId:'removed',state:'saved',serverAt:'1',createdAt:0}];
  const rows=guide.recent(d,events,[{id:'op3',code:'bad',createdAt:3}]);
  assert.equal(rows.length,4);assert.equal(rows[0].state,'pending');assert.equal(rows[0].quantity,undefined);
  assert.equal(rows[1].state,'duplicate');assert.equal(rows[2].state,'verified');assert.equal(rows[2].quantity,40);
  assert.equal(rows[3].state,'removed');assert.equal(guide.summary(d).quantity,40);
});
test('next task skips completed, hidden, pending and packing tasks',()=>{
  const tasks=['packing_ready','waiting_codes','waiting_invoice','needs_check','collecting'].map((state,i)=>
    ({id:String(i),kind:'shipment',status:'active',warehouse_state:state}));
  assert.equal(guide.nextTask(tasks,{id:'done',kind:'shipment'}).id,'4');
  assert.equal(guide.nextTask(tasks,{id:'4',kind:'shipment'}),null);
  assert.equal(guide.nextTask(tasks,{id:'done',kind:'receipt'}),null);
});
test('a recent scan on another TSD appears ahead of older local events',()=>{
  const doc={lines:[{pn:'PART',gtin:'a',quantity:100}],scans:[{id:'other',gtin:'a',cis:'1',
    scanned_at:'2026-12-06T12:00:00Z',validation:{quantity:100,errors:[]}}]};
  const rows=guide.recent(doc,[{id:'old',state:'duplicate',createdAt:1}],[]);
  assert.equal(rows[0].id,'other');assert.equal(rows[1].id,'old');
});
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
