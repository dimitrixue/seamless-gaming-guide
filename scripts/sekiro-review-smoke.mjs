import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFile, writeFile, stat } from 'node:fs/promises';
import { extname, resolve, sep } from 'node:path';
import { chromium } from '@playwright/test';

const root=resolve('.'), review=resolve('.local/sekiro-map-audit/pilot-review');
const data=(await readFile(resolve(review,'candidate-frames.jsonl'),'utf8')).trim().split('\n').map(JSON.parse);
const server=createServer(async(req,res)=>{
  try{
    const path=resolve(root,'.'+decodeURIComponent(new URL(req.url,'http://localhost').pathname));
    if(!path.startsWith(root+sep)){res.writeHead(403).end();return}
    res.setHeader('Content-Type',({'.html':'text/html; charset=utf-8','.jpg':'image/jpeg','.png':'image/png'})[extname(path)]||'application/octet-stream');
    res.end(await readFile(path));
  }catch{res.writeHead(404).end()}
});
await new Promise(r=>server.listen(0,'127.0.0.1',r));
let browser;
try{
  browser=await chromium.launch({channel:'msedge',headless:true});
  const context=await browser.newContext({viewport:{width:1440,height:1080}});
  const old=structuredClone(data.find(r=>r.sourceId==='laodai-03'));
  old.review={...old.review,status:'accepted',region:'保留既有人工标签',visibleObjects:'原有可见记录'};
  const edited=structuredClone(data.filter(r=>r.segmentId==='06-entry')[1]);
  edited.review={...edited.review,region:'单帧人工修改',edited:true};
  await context.addInitScript(({old,edited})=>{if(!localStorage.getItem('smoke-seeded')){localStorage.setItem('sekiro-pilot-review-v2-prior-digest',JSON.stringify({rows:[old,edited]}));localStorage.setItem('smoke-seeded','true')}},{old,edited});
  const page=await context.newPage(), errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  await page.goto('http://127.0.0.1:'+server.address().port+'/.local/sekiro-map-audit/pilot-review/index.html');
  assert.equal(await page.locator('.card').count(),20);
  await page.screenshot({path:resolve(review,'merged-review-preview.png')});
  await page.locator('.card[data-id="06-entry"] [data-action="accepted"]').click();
  let saved=await page.evaluate(()=>JSON.parse(localStorage.getItem('sekiro-scene-review-v3')));
  assert.equal(saved.rows.find(r=>r.candidateId===old.candidateId).review.region,'保留既有人工标签');
  assert.equal(saved.rows.find(r=>r.candidateId===edited.candidateId).review.region,'单帧人工修改');
  const accepted=saved.rows.filter(r=>r.segmentId==='06-entry'&&r.review.status==='accepted');
  assert.equal(accepted.length,data.filter(r=>r.segmentId==='06-entry').length-1);
  assert(accepted.every(r=>r.review.visibleObjects===''&&r.review.nearbyMapCandidates===''&&r.review.timePhase==='unknown'));
  await page.reload();
  assert.match(await page.locator('#summary').innerText(),/人工已接受 7 帧/);
  await page.locator('.card[data-id="06-entry"] [data-expand]').click();
  assert.equal(await page.locator('.card').count(),7);
  await page.locator('#clear-segment').click();
  await page.locator('#source').selectOption('all');
  await page.locator('#mode').selectOption('frames');
  assert.equal(await page.locator('.card').count(),263);
  const download=page.waitForEvent('download');await page.locator('#export').click();
  const file=await download;const exported=JSON.parse(await readFile(await file.path(),'utf8'));
  assert.equal(exported.schemaVersion,3);assert.equal(exported.rows.length,263);
  // 回到待审是有效修改，不能在刷新后被旧digest的已接受记录复活。
  await page.evaluate(id=>{const v=JSON.parse(localStorage.getItem('sekiro-scene-review-v3'));const r=v.rows.find(r=>r.candidateId===id);r.review={status:'pending',region:'',idol:'',visibleObjects:'',nearbyMapCandidates:'',notes:''};localStorage.setItem('sekiro-scene-review-v3',JSON.stringify(v))},old.candidateId);
  await page.reload();
  await page.locator('#source').selectOption('all');
  await page.locator('#mode').selectOption('frames');
  assert.equal(await page.locator('.card[data-id="'+old.candidateId+'"] [data-field="region"]').inputValue(),'');
  await page.locator('#source').selectOption('new');await page.locator('#mode').selectOption('segments');
  await page.setViewportSize({width:390,height:844});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  assert.equal(errors.length,0,errors.join('\n'));
  for(const r of data)assert((await stat(resolve(review,r.frameUrl))).size>0);
  const report={status:'passed',candidateFrames:data.length,newFrames:data.filter(r=>r.locationHypothesis).length,segments:20,checks:['legacy_review_migration','segment_adjudication','protect_individual_edits','visible_nearby_separation','persist_on_reload','expand_segment','export_schema_v3','pending_reset_does_not_resurrect','mobile_no_overflow','all_frame_paths_exist'],browserErrors:errors};
  await writeFile(resolve(review,'ui-smoke-report.json'),JSON.stringify(report,null,2)+'\n');
  console.log(JSON.stringify(report,null,2));
}finally{await browser?.close();await new Promise(r=>server.close(r))}
