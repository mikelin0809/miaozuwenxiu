const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

// Exercise the actual inline application with browser storage and HTTP isolated.
function page(legacy = {}, request) {
  const storage = new Map([['pt.settings.v1', JSON.stringify(legacy)]]);
  const globals = {
    document: {addEventListener() {}}, window: {}, location: new URL('http://localhost:8765/'),
    URL, Blob, TextEncoder, AbortController, fetch: request,
    localStorage: {getItem: k => storage.get(k), setItem: (k,v) => storage.set(k,v), removeItem: k => storage.delete(k)}
  };
  const exposed = ['state', 'team', 'loadSettings', 'isDemoMode', 'csvCell', 'getThumbUrl', 'buildTableData', 'trialStats', 'callVision','selectTrialDefault','autoConclusion'];
  exposed.push('nextSerial');
  vm.runInNewContext(script.replace(/\}\)\(\);\s*$/, 'window.app = {' + exposed + '};})();'), globals);
  return {app: globals.window.app, storage};
}

test('loading legacy preferences retains display settings and scrubs the stored key', () => {
  const {app,storage} = page({apiKey:'obsolete-secret',threshold:75, demoFallback:true});
  app.state.settings = app.loadSettings();
  assert.equal(app.state.settings.threshold,75);
  assert.equal(JSON.stringify(app.state.settings).includes('obsolete-secret'),false);
  assert.equal([...storage.values()].join('').includes('obsolete-secret'),false);
});
test('model recognition is the default even without server credentials', () => {
  const {app} = page();
  assert.equal(app.isDemoMode(),false);
});
test('number preview fills the first free suffix within the selected prefix', () => {
  const {app} = page();
  const records = ['MI-GE-003','YA-GE-002','MI-GE-001','MI-FL-002'].map(id => ({id}));
  assert.equal(app.nextSerial('苗','几何',records), 'MI-GE-002');
  assert.equal(app.nextSerial('瑶','几何',records), 'YA-GE-001');
});

test('review counts separate a correct motif category from an unresolved ethnicity', () => {
  const {app} = page();
  const truth = {name:'鱼鸟纹', ethnicity:'苗', category:'动物'};
  const prediction = {...truth, ethnicity:'待确认', imageType:'纹样图稿', guideVersion:'v2', confidence:35};
  const r = {...truth, id:'MI-AN-001', ai:prediction};
  const s = app.trialStats([r, {...r, ai:{...prediction, ethnicity:'苗'}}]);
  assert.equal(s.pendingEth, 1);
  assert.equal(s.assignedEthCorrect, 1);
  assert.equal(s.cat, 1);
  assert.equal(s.eth, 0.5);
  const t = app.buildTableData([r]);
  for (const [col, expected] of [['AI民族','待确认'],['民族','苗'],['识别画面载体','纹样图稿'],['辨识规则版本','v2']]) {
    assert.equal(t.rows[0][t.header.indexOf(col)], expected);
  }
});
test('Tu model attribution is kept separately from the TJ registration group', () => {
  const {app} = page();
  const r = {id:'TJ-FL-001', ethnicity:'土家', category:'花卉', name:'团花', ai:{ethnicity:'土族',category:'花卉'}};
  assert.equal(app.trialStats([r]).eth,1);
  const t=app.buildTableData([r]);
  assert.equal(t.rows[0][t.header.indexOf('AI民族')],'土族');
  assert.equal(t.rows[0][t.header.indexOf('民族')],'土家');
});
test('image preview URLs from another host are ignored', () => {
  const {app} = page();
  assert.equal(app.getThumbUrl({id:'MI-FL-001',thumbUrl:'https://outside.invalid/x'}),'');
});
test('CSV exports keep spreadsheet instructions as plain text', () => {
  const {app} = page();
  assert.equal(app.csvCell(' =1+2'),"' =1+2");
});
test('trial report averages use measured confidence and latency', () => {
  const {app} = page();
  const r = {name:'菱纹',ethnicity:'苗',category:'几何',ai:{name:'菱纹',ethnicity:'苗',category:'几何',confidence:72,ms:430}};
  assert.equal(app.trialStats([r]).avgConf,72);
  assert.equal(app.trialStats([r]).avgMs,430);
});
test('register exports list correct extension only for available image bytes', () => {
  const {app} = page();
  const records = [{id:'MI-FL-001',imageMime:'image/png',imageUrl:'/api/records/MI-FL-001/image'}, {id:'MI-FL-002',thumbUrl:'/api/records/MI-FL-002/thumb'}];
  assert.deepEqual(Array.from(app.buildTableData(records).rows,r=>r[6]),['MI-FL-001.png','']);
});

test('default official trial samples exclude demos and pending human reviews', () => {
  const {app} = page();
  app.state.records = [
    {id:'demo',mode:'demo',ai:{mode:'demo'},reviewStatus:'已复核'},
    {id:'pending',mode:'api',ai:{mode:'api'},reviewStatus:'待复核'},
    {id:'real',mode:'api',ai:{mode:'api'},reviewStatus:'已复核'}
  ];
  app.selectTrialDefault();
  assert.deepEqual([...app.state.trialSel],['real']);
});
test('an empty set of verified samples produces no inferred pass/fail verdict', () => {
  const {app} = page();
  assert.doesNotMatch(app.autoConclusion(app.trialStats([])),/70%|0%|达到/);
});
test('vision submits only the preview to the authenticated same-origin endpoint', async () => {
  let request;
  const {app} = page({},async (url, options) => {
    request={url,method:options.method,credentials:options.credentials,payload:JSON.parse(options.body)};
    return new Response(JSON.stringify({ai:{mode:'api',ethnicity:'待确认',category:'几何',confidence:42}}));
  });
  const ai = await app.callVision('data:image/jpeg;base64,cHJldmlldw==');
  assert.equal(ai.ethnicity,'待确认');
  assert.deepEqual(request,{url:'/api/vision',method:'POST',credentials:'same-origin',payload:{image:'data:image/jpeg;base64,cHJldmlldw=='}});
});
