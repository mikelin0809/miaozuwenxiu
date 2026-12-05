const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

// Exercise the actual inline application with browser storage and HTTP isolated.
function page(legacy = {}, request, browser = {}) {
  const storage = new Map([['pt.settings.v1', JSON.stringify(legacy)]]);
  const globals = {
    document: {addEventListener() {}}, window: {}, location: new URL('http://localhost:8765/'),
    URL, Blob, TextEncoder, AbortController, atob, fetch: request,
    localStorage: {getItem: k => storage.get(k), setItem: (k,v) => storage.set(k,v), removeItem: k => storage.delete(k)},
    ...browser
  };
  const exposed = ['state', 'team', 'loadSettings', 'isDemoMode', 'csvCell', 'getThumbUrl', 'buildTableData', 'trialStats', 'callVision','selectTrialDefault','autoConclusion'];
  exposed.push('nextSerial','apiList','apiCreate','apiImport','fetchRecordBlob','prepareImage');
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

const imageBytes = Buffer.alloc(5 * 1024 * 1024 + 1, 93);
const backupImage = 'data:image/png;base64,' + imageBytes.toString('base64');
const signedUrl = 'https://storage.example.test/storage/v1/object/upload/sign/bucket/abc?token=xyz';

test('cloud recognition shrinks an oversized preview while preserving the original file and dimensions', async () => {
  const dimensions = new WeakMap();
  const source = new Blob([imageBytes], {type:'image/png'});
  dimensions.set(source,{width:3000,height:2700});
  const createImageBitmap = async blob => dimensions.get(blob);
  const canvas = () => ({
    getContext:() => ({fillRect(){}, drawImage(){}}),
    toBlob(callback, type) {
      const blob = new Blob([this.width === 2000 ? imageBytes : Buffer.from('smaller')], {type});
      dimensions.set(blob, {width:this.width,height:this.height});
      callback(blob);
    }
  });
  const {app} = page({}, undefined, {
    window:{createImageBitmap},createImageBitmap,document:{addEventListener(){},createElement:canvas}
  });
  app.team.uploadMode = 'supabase';
  app.state.settings.maxSide = 2000;
  const image = await app.prepareImage(source);
  assert.equal(image.original,source);
  assert.deepEqual([image.originalWidth,image.originalHeight],[3000,2700]);
  assert.deepEqual([image.width,image.height],[1500,1350]);
  assert.ok(image.blob.size < source.size);
});

test('cloud catalogue loads all pages once per cursor and displays newest records first', async () => {
  const pages = [
    [{id:'MI-FL-001',createdAt:100,version:1},{id:'MI-FL-002',createdAt:200,version:1}],
    [{id:'MI-FL-002',createdAt:200,version:2},{id:'MI-FL-003',createdAt:150,version:1}]
  ];
  const urls = [];
  const {app} = page({}, async url => {
    urls.push(url);
    return Response.json({records:pages.shift(),nextCursor:pages.length ? 'MI-FL-002' : null});
  });
  app.team.uploadMode = 'supabase';
  const records = await app.apiList();
  assert.deepEqual(urls, ['/api/records?pageSize=20','/api/records?pageSize=20&cursor=MI-FL-002']);
  assert.deepEqual(Array.from(records,r=>r.id), ['MI-FL-002','MI-FL-003','MI-FL-001']);
  assert.equal(records[0].version, 2);
});

test('saving large cloud originals uploads exact bytes and retries with the original idempotency key', async () => {
  const calls = [];
  let attempts = 0;
  const {app} = page({}, async (url, options) => {
    calls.push(url);
    if (url === '/api/uploads/stage') {
      assert.deepEqual(JSON.parse(options.body), {mime:'image/png',size:imageBytes.length});
      return Response.json({uploadUrl:signedUrl, uploadId:'ticket', method:'PUT'});
    }
    if (url === signedUrl) {
      assert.equal(options.method, 'PUT');
      assert.equal(options.credentials, 'omit');
      assert.deepEqual(Object.keys(options.headers), ['Content-Type']);
      assert.equal(options.headers['Content-Type'], 'image/png');
      assert.ok(imageBytes.equals(Buffer.from(await options.body.arrayBuffer())));
      return new Response();
    }
    assert.equal(url, '/api/records');
    const body = JSON.parse(options.body);
    assert.equal(body.image, undefined);
    assert.equal(body.uploadId, 'ticket');
    assert.equal(options.headers['Idempotency-Key'], 'same-key');
    if (++attempts === 1) throw Error('连接中断');
    return Response.json({record:{id:'MI-FL-001'}});
  });
  app.team.uploadMode = 'supabase';
  const original = new Blob([imageBytes], {type:'image/png'});
  await assert.rejects(app.apiCreate({}, original, null, 'same-key'), /连接中断/);
  assert.equal((await app.apiCreate({}, original, null, 'same-key')).id, 'MI-FL-001');
  assert.ok(calls.includes(signedUrl));
});

test('local server continues to accept inline large originals', async () => {
  const {app} = page({}, async (url, options) => {
    assert.equal(url, '/api/records');
    assert.ok(JSON.parse(options.body).image === backupImage);
    return Response.json({record:{id:'MI-FL-001'}});
  });
  await app.apiCreate({}, backupImage, null, 'key');
});

test('cloud saves small media inline and never registers an unsuccessful staged upload', async () => {
  const image = 'data:image/jpeg;base64,YQ==';
  let saved = 0;
  const {app} = page({}, async (url, options) => {
    if (url === '/api/uploads/stage') return Response.json({uploadUrl:signedUrl, uploadId:'ticket'});
    if (url === signedUrl) return new Response(null, {status:503});
    assert.deepEqual(JSON.parse(options.body), {record:{},image,thumb:null});
    saved++;
    return Response.json({record:{id:'MI-FL-001'}});
  });
  app.team.uploadMode = 'supabase';
  await app.apiCreate({}, image, null, 'key');
  await assert.rejects(app.apiCreate({}, backupImage, null, 'other-key'), /503/);
  assert.equal(saved, 1);
});

test('importing a cloud backup keeps staged thumbnail-only data separate from originals', async () => {
  const record = {id:'MI-FL-001', imageKind:'thumbnail-only'};
  const requests = [];
  const {app} = page({}, async (url, options) => {
    requests.push(url);
    if (url === '/api/uploads/stage') return Response.json({uploadUrl:signedUrl, uploadId:'thumb-ticket', method:'PUT'});
    if (url === signedUrl) {
      assert.ok(imageBytes.equals(Buffer.from(await options.body.arrayBuffer())));
      return new Response();
    }
    assert.deepEqual(JSON.parse(options.body), {record,thumbUploadId:'thumb-ticket'});
    return Response.json({skipped:true});
  });
  app.team.uploadMode = 'supabase';
  assert.equal((await app.apiImport(record, null, backupImage)).skipped, true);
  assert.deepEqual(requests, ['/api/uploads/stage',signedUrl,'/api/records/import']);
});

test('cloud exports follow authenticated asset redirects and verify the downloaded image size', async () => {
  const {app} = page({}, async (url, options) => {
    assert.equal(url, '/api/records/MI-FL-001/image?version=1');
    assert.equal(options.credentials, 'same-origin');
    assert.equal(options.redirect, 'follow');
    return new Response(imageBytes, {headers:{'Content-Type':'image/png'}});
  });
  app.team.uploadMode = 'supabase';
  const rec = {id:'MI-FL-001',version:1,imageUrl:'/api/records/MI-FL-001/image', imageMime:'image/png',imageKind:'original',fileSize:imageBytes.length};
  assert.equal((await app.fetchRecordBlob(rec)).size, imageBytes.length);
  await assert.rejects(app.fetchRecordBlob({...rec,fileSize:1}), /不一致/);
});
