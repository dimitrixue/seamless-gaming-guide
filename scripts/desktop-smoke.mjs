import { _electron as electron } from '@playwright/test';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
const real = process.argv.includes('--real-api');
const packaged = process.argv.includes('--packaged');
const env = { ...process.env };
delete env.ELECTRON_RUN_AS_NODE;
if (!real && !packaged) { env.YINDUREN_TEST_MODE = 'true'; delete env.DEEPSEEK_API_KEY; delete env.YINDUREN_PROVISION_KEY; }
await mkdir('.local/artifacts', {recursive:true});
const app = await electron.launch({ ...(packaged ? {executablePath:'release/win-unpacked/引路人.exe',args:[]} : {args:['.']}), env, timeout:30000 });
const page = await app.firstWindow();
const uiErrors = [];
page.on('pageerror', () => uiErrors.push('renderer exception'));
const results = [];
const builtInShots = JSON.parse(await readFile('resources/demo-screenshots/manifest.json', 'utf8'));
try {
  await page.getByRole('heading', {name:'为下一步，点一盏灯'}).waitFor();
  await page.locator('.shot-card').first().waitFor();
  assert.equal(await page.locator('.shot-card').count(),builtInShots.length);
  for (const entry of builtInShots) {
    await page.getByRole('button', {name: `${entry.game} · ${entry.category} ${entry.title}`, exact: false}).click();
    await page.waitForFunction(title => {
      const image = document.querySelector('.main-shot');
      return image?.alt === title && image.complete && image.naturalWidth > 0;
    }, entry.title);
  }
  await page.locator('.shot-card button').first().click();
  assert.ok(await page.locator('.main-shot').evaluate(img => img.complete && img.naturalWidth > 0));
  const security = await app.evaluate(({ BrowserWindow }) => {
    const pref = BrowserWindow.getAllWindows()[0].webContents.getLastWebPreferences();
    return {contextIsolation:pref.contextIsolation,nodeIntegration:pref.nodeIntegration,sandbox:pref.sandbox};
  });
  assert.deepEqual(security,{contextIsolation:true,nodeIntegration:false,sandbox:true});
  assert.equal(await page.evaluate(()=>typeof window.require),'undefined');
  results.push(`启动、${builtInShots.length}张真实图库逐张切换与预览、隔离与沙箱通过`);
  if (real || (packaged && env.YINDUREN_PROVISION_KEY)) {
    const status = await page.evaluate(async()=>window.yinduren.keyStatus());
    assert.equal(status.ok,true); assert.equal(status.data.configured,true); assert.equal(status.data.storage,'encrypted');
    results.push('本机密钥为系统加密存储，Renderer仅取得配置状态');
  }
  for (const [width,height] of [[1366,768],[1920,1080]]) {
    await app.evaluate(({BrowserWindow},{width,height})=>BrowserWindow.getAllWindows()[0].setContentSize(width,height),{width,height});
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth),true);
    await page.screenshot({path:`.local/artifacts/desktop-${width}.png`,fullPage:true});
  }
  async function fillContext() {
    await page.getByLabel('游戏', {exact:true}).selectOption('minecraft-java');
    await page.getByLabel('版本', {exact:true}).selectOption('1.21.1');
    await page.getByLabel('地图', {exact:true}).selectOption('desert-pyramid');
    await page.getByLabel('楼层', {exact:true}).selectOption('exterior');
    await page.getByLabel('你想解决什么问题？', {exact:true}).fill('入口在哪');
    await page.getByLabel('当前世界是否为无模组、无数据包修改的原版？', {exact:true}).selectOption('yes');
    await page.getByLabel('当前结构和机关是否保持自然生成状态、未被改造？', {exact:true}).selectOption('yes');
    await page.getByLabel('本次探索处于哪个阶段？', {exact:true}).selectOption('exploring');
  }
  await fillContext();
  if (!real && !packaged) {
    await page.getByRole('button',{name:'获取地图提示',exact:true}).click();
    await page.getByRole('heading',{name:'给引路人，接上灵感。'}).waitFor();
    await page.getByRole('button',{name:'关闭设置',exact:true}).click();
    results.push('未配置Key打开设置引导通过');
    await page.evaluate(async()=>window.yinduren.saveKey('sk-integration-test-only'));
    await app.evaluate(({net})=> { net.fetch = async()=>new Response('{}',{status:401}); });
    // Refresh the renderer status without exposing any key.
    await page.reload(); await page.locator('.shot-card').first().waitFor(); await fillContext();
    await page.getByRole('button',{name:'获取地图提示',exact:true}).click();
    await page.locator('.message.error').waitFor();
    assert.ok((await page.locator('.message.error').textContent()).includes('无效'));
    assert.equal(await page.locator('.hint-card.revealed').count(),0);
    assert.equal(await page.locator('.analysis-controls .primary').isDisabled(),false);
    await app.evaluate(({net})=> { net.fetch = async(_url, init)=> {
      const request = JSON.parse(init.body);
      const input = JSON.parse(request.messages[1].content[0].text);
      const level = input.requested_level;
      return new Response(JSON.stringify({choices:[{message:{content:JSON.stringify({scene_summary:'自动化测试响应',visible_evidence:['测试线索'],confidence:'low',is_stuck:'uncertain',hint_level:level,hint_title:`测试 L${level}`,hint_text:'此内容仅供自动化测试。',uncertainty_note:'测试替身，不是真实AI结果。',follow_up_question:null,evidence_ids:['dp-entry-01'],missing_conditions:[]})}}]}));
    }; });
    for (let level=1;level<=3;level++) { await page.locator('.analysis-controls .primary').click(); await page.waitForFunction(l=>document.querySelectorAll('.hint-card.revealed').length===l,level); }
    results.push('模拟API：401错误不伪造成功、手动重试及逐层请求通过');
    await page.evaluate(async()=>window.yinduren.clearKey());
  }
  if (real) {
    await app.evaluate(({net})=> { const original = net.fetch.bind(net); net.fetch = async(...args)=> { const response = await original(...args); try { globalThis.__yindurenLastModelContent = (await response.clone().json())?.choices?.[0]?.message?.content; } catch {} return response; }; });
    assert.ok(await page.getByRole('button',{name:/API 已配置/}).count(),'需要配置密钥');
    for (let level=1;level<=3;level++) {
      await page.locator('.analysis-controls .primary').click();
      await page.waitForFunction(({level})=>document.querySelectorAll('.hint-card.revealed').length===level || !!document.querySelector('.message.error'),{level},{timeout:65000});
      const error = await page.locator('.message.error').textContent().catch(()=>null);
      if (error) { const diagnostic = await app.evaluate(()=>globalThis.__yindurenLastModelContent); await writeFile('.local/artifacts/model-diagnostic.txt', String(diagnostic ?? 'no content')); throw new Error(error); }
      assert.equal(await page.locator('.hint-card.revealed').count(),level);
      results.push(`真实图片API L${level}通过`);
    }
    assert.equal(await page.locator('.analysis-controls .primary').isDisabled(),true);
    await page.screenshot({path:'.local/artifacts/real-ai-l3.png',fullPage:true});
  }
  await page.getByRole('button',{name:'离线模拟演示',exact:true}).click();
  await page.locator('.offline-banner').waitFor();
  assert.equal(await page.locator('.hint-card.revealed').count(),0);
  for(let level=1;level<=3;level++) { await page.locator('.analysis-controls .primary').click(); await page.waitForFunction(l=>document.querySelectorAll('.hint-card.revealed').length===l,level); }
  assert.equal(await page.locator('.analysis-controls .primary').isDisabled(),true);
  await page.getByRole('button',{name:'重新分析',exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll('.hint-card.revealed').length===1);
  await page.locator('.shot-card button').nth(1).click();
  assert.equal(await page.locator('.hint-card.revealed').count(),0);
  results.push('离线标记、L1→L2→L3、禁止继续、重分析及切图清空通过');
  // Exercise native-file IPC without a manual file picker; files remain in place.
  await app.evaluate(async ({dialog}, path) => { dialog.showOpenDialog = async ()=>({canceled:false,filePaths:[path]}); }, `${process.cwd()}/resources/demo-screenshots/race.png`);
  await page.getByRole('button',{name:'导入本地截图',exact:true}).click();
  await page.waitForFunction(count=>document.querySelectorAll('.shot-card').length===count,builtInShots.length+1);
  await page.getByRole('button',{name:/移除 race.png/}).click();
  await page.waitForFunction(count=>document.querySelectorAll('.shot-card').length===count,builtInShots.length);
  results.push('原生导入处理与会话移除通过（选择器路径由测试注入）');
  assert.equal(uiErrors.length,0);
  const report = {date:new Date().toISOString(),realApi:real,packaged,results};
  await writeFile(`.local/artifacts/${real?'real-api':packaged?'packaged':'desktop'}-report.json`,JSON.stringify(report,null,2));
  console.log(JSON.stringify(report,null,2));
} finally { await app.close(); }
