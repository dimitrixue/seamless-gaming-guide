import { _electron as electron } from '@playwright/test';
import { mkdir, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import assert from 'node:assert/strict';

const env = { ...process.env, YINDUREN_TEST_MODE: 'true' };
delete env.ELECTRON_RUN_AS_NODE; delete env.DEEPSEEK_API_KEY; delete env.YINDUREN_PROVISION_KEY;
await mkdir('.local/artifacts',{recursive:true});
const app = await electron.launch({ args: ['.'], env, timeout: 30000 });
const page = await app.firstWindow(), errors = [], results = [];
page.on('pageerror', error => errors.push(error.message));
try {
  await page.locator('.shot-card').first().waitFor();
  // Generate a plain test image wider than the preview limit, to verify original-byte crops.
  const png = await app.evaluate(({nativeImage}) => [...nativeImage.createFromBitmap(Buffer.alloc(3200*1800*4,200), {width:3200,height:1800}).toPNG()]);
  const file = resolve('.local/artifacts/recognition-fixture.png');
  await writeFile(file,Buffer.from(png));
  await app.evaluate(({dialog},file) => { dialog.showOpenDialog = async () => ({canceled:false,filePaths:[file]}); },file);
  await page.getByRole('button',{name:'导入本地截图',exact:true}).click();
  await page.waitForFunction(() => document.querySelector('.main-shot')?.alt === 'recognition-fixture.png');
  await page.getByLabel('游戏',{exact:true}).selectOption('minecraft-java');
  await page.getByLabel('版本',{exact:true}).selectOption('1.21.1');
  await page.getByLabel('你想解决什么问题？',{exact:true}).fill('入口在哪');
  const saved = await page.evaluate(() => window.yinduren.saveKey('sk-recognition-test-only'));
  assert.equal(saved.ok,true);
  await app.evaluate(({net,nativeImage}) => {
    globalThis.__recognitionRequests = [];
    globalThis.__observationText = 'Desert Temple Surface';
    globalThis.__delayObservation = false;
    net.fetch = async (_url,init) => {
      const request = JSON.parse(init.body), parts = request.messages[1].content, input = JSON.parse(parts[0].text);
      if (input.screenshot_id) {
        globalThis.__recognitionRequests.push(parts.filter(p => p.type === 'image_url').map(p => nativeImage.createFromDataURL(p.image_url.url).getSize()));
        const content = JSON.stringify({ observations: globalThis.__observationText ? [{region:'full',kind:'text',text:globalThis.__observationText,inferred:false}] : [] });
        if (globalThis.__delayObservation) await new Promise(resolve => { globalThis.__finishObservation = resolve; });
        return new Response(JSON.stringify({choices:[{message:{content}}]}));
      }
      return new Response(JSON.stringify({choices:[{message:{content:JSON.stringify({scene_summary:'测试',visible_evidence:['测试'],confidence:'low',is_stuck:'uncertain',hint_level:input.requested_level,hint_title:'测试',hint_text:'测试证据提示',uncertainty_note:'测试替身',follow_up_question:null,evidence_ids:['dp-entry-01'],missing_conditions:[]})}}]}));
    };
  });
  // Drag against the image itself, whose bounds contain no object-fit letterboxing.
  const region = page.getByLabel('拖动框选截图区域');
  await region.scrollIntoViewIfNeeded();
  const box = await region.boundingBox(); assert.ok(box);
  await page.mouse.move(box.x+box.width*.25,box.y+box.height*.1); await page.mouse.down();
  await page.mouse.move(box.x+box.width*.75,box.y+box.height*.3,{steps:5}); await page.mouse.up();
  await page.getByRole('button',{name:'清除地名框选',exact:true}).waitFor();
  await page.getByRole('button',{name:'识别截图中的地图',exact:true}).click();
  await page.getByRole('button',{name:'确认此地图与所选楼层',exact:true}).waitFor();
  assert.equal(await page.getByLabel('地图',{exact:true}).inputValue(),'');
  assert.equal(await page.locator('.hint-card.revealed').count(),0);
  const sizes = await app.evaluate(() => globalThis.__recognitionRequests[0]);
  assert.equal(sizes.length,2); assert.equal(sizes[0].width,2048);
  assert.ok(Math.abs(sizes[1].width-1600)<=2); assert.ok(Math.abs(sizes[1].height-360)<=2);
  const invalid = await page.evaluate(() => window.yinduren.updateRegions([{kind:'place',x:.9,y:0,width:.5,height:1}]));
  assert.equal(invalid.ok,false);
  const forged = await page.evaluate(() => window.yinduren.confirmLocation({candidate_id:'forged',floor_id:'exterior'}));
  assert.equal(forged.ok,false);
  await page.getByRole('button',{name:'确认此地图与所选楼层',exact:true}).click();
  await page.waitForFunction(() => document.querySelector('[aria-label="地图"]').value === 'desert-pyramid');
  assert.equal(await page.getByLabel('楼层',{exact:true}).inputValue(),'exterior');
  results.push('原图3200像素裁剪、预览坐标映射、全图与ROI双输入、IPC越界和伪造候选拒绝、候选确认前不写地图/不耗提示');
  for (const [label,value] of [['当前世界是否为无模组、无数据包修改的原版？','yes'],['当前结构和机关是否保持自然生成状态、未被改造？','yes'],['本次探索处于哪个阶段？','exploring']]) await page.getByLabel(label,{exact:true}).selectOption(value);
  await page.getByRole('button',{name:'获取地图提示',exact:true}).click();
  await page.waitForFunction(() => document.querySelectorAll('.hint-card.revealed').length === 1);
  await page.getByLabel('地图',{exact:true}).selectOption('igloo');
  assert.equal(await page.locator('.hint-card.revealed').count(),0);
  assert.equal(await page.locator('.location-candidate').count(),0);
  results.push('确认候选后复用有证据L1，人工更正清空旧候选、提示与攻略');
  await app.evaluate(() => { globalThis.__observationText = ''; });
  await page.getByRole('button',{name:'识别截图中的地图',exact:true}).click();
  await page.locator('.recognition-result').getByText(/unknown/).waitFor();
  assert.equal(await page.locator('.location-candidate').count(),0);
  await page.getByLabel('地图',{exact:true}).selectOption('');
  await page.getByLabel('你想解决什么问题？',{exact:true}).fill('怎么配装');
  await page.getByRole('button',{name:'获取地图提示',exact:true}).click();
  await page.getByRole('heading',{name:'没有适用证据',exact:true}).waitFor();
  assert.ok((await page.locator('.guidance-message').textContent()).includes('无需地图定位'));
  results.push('无地名返回unknown；配装无需地图和楼层；缺素材不生成答案');
  await app.evaluate(() => { globalThis.__observationText = '沙神 地表'; globalThis.__delayObservation = true; });
  await page.getByRole('button',{name:'识别截图中的地图',exact:true}).click();
  await app.evaluate(async () => {
    for (let i=0;i<100 && !globalThis.__finishObservation;i++) await new Promise(resolve => setTimeout(resolve,10));
    if (!globalThis.__finishObservation) throw new Error('延迟观察请求没有启动');
  });
  await page.getByLabel('你想解决什么问题？',{exact:true}).fill('任务入口在哪');
  await app.evaluate(() => { globalThis.__finishObservation?.(); globalThis.__delayObservation = false; });
  // An IPC barrier ensures the invalidation was processed; the delayed old result cannot render.
  await page.evaluate(() => window.yinduren.keyStatus());
  assert.equal(await page.locator('.location-candidate').count(),0);
  results.push('识别中修改问题后，旧观察响应不能写回');
  for (const [width,height] of [[980,700],[1366,768]]) {
    await app.evaluate(({BrowserWindow},{width,height}) => BrowserWindow.getAllWindows()[0].setContentSize(width,height),{width,height});
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),true);
  }
  await page.locator('.recognition-box').screenshot({path:'.local/artifacts/recognition-panel.png'});
  assert.deepEqual(errors,[]);
  await page.evaluate(() => window.yinduren.clearKey());
  await writeFile('.local/artifacts/recognition-desktop-report.json',JSON.stringify({realApi:false,results},null,2));
  console.log(JSON.stringify(results,null,2));
} finally { await app.close(); }
