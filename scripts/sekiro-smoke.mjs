import { _electron as electron } from '@playwright/test';
import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';

const env = { ...process.env, YINDUREN_TEST_MODE: 'true', DEEPSEEK_API_KEY: 'sk-desktop-synthetic-test-only' };
delete env.ELECTRON_RUN_AS_NODE; delete env.YINDUREN_PROVISION_KEY;
await mkdir('.local/artifacts', { recursive: true });
const app = await electron.launch({ args: ['.'], env, timeout: 30000 });
const results = [];
const fixture = {
  game: 'sekiro', region: 'outskirts', region_evidence: ['测试替身：城邑阶梯'], location_hypothesis: null, location_confidence: 'unknown', location_basis: 'unknown', location_evidence: [], exploration_options: [],
  scene_summary: '自动化替身：用于验证流程，未真实识别此截图。', visible_evidence: ['测试替身：敌人血条与阶梯'], visible_text: ['赤鬼'],
  state: 'combat', state_evidence: ['测试替身：交战中'], candidates: [{ id: 'ogre_outskirts', confidence: 'high', basis: 'name_text', evidence: ['测试替身名称', '测试替身地点'] }]
};
try {
  const page = await app.firstWindow();
  const errors = []; page.on('pageerror', error => errors.push(error.message));
  await page.getByRole('heading', { name: '为下一步，点一盏灯' }).waitFor();
  await app.evaluate(({ net, shell }, fixture) => {
    globalThis.__fixture = fixture; globalThis.__calls = 0; globalThis.__opened = [];
    shell.openExternal = async url => { globalThis.__opened.push(url); };
    net.fetch = async (_url, init) => {
      globalThis.__calls++;
      if (globalThis.__hold) return new Promise((_resolve, reject) => init.signal.addEventListener('abort', () => reject(new Error('test cancellation')), { once: true }));
      const input = JSON.parse(JSON.parse(init.body).messages[1].content[0].text);
      if (input.video_frame) globalThis.__framePayload = input.video_frame;
      if (input.task !== 'sekiro_recognition') throw new Error('unexpected test request');
      return new Response(JSON.stringify({ choices: [{ message: { content: JSON.stringify(globalThis.__fixture) } }] }));
    };
  }, fixture);
  await page.locator('#guide-strategy').selectOption('sekiro');
  await page.locator('#context').fill('在城邑虎口阶梯与赤鬼交战');
  await page.getByRole('button', { name: '分析这张画面', exact: true }).click();
  await page.locator('.grounding-summary h3').filter({ hasText: '赤鬼' }).waitFor();
  assert.equal(await page.locator('.hint-card.revealed').count(), 1);
  assert.equal(await app.evaluate(() => globalThis.__calls), 1);
  assert.ok(!(await page.locator('.hint-card.revealed').textContent()).includes('OGR-FIRE'));
  assert.ok(!(await page.locator('.hint-card.revealed').textContent()).includes('资料建议'));
  assert.equal(await page.locator('.hint-overlay').count(), 1);
  assert.ok(!(await page.locator('.hint-overlay').textContent()).match(/\[(?:KAW|OGR|TEN|GYO)-/));
  await page.locator('#hint-position').selectOption('bottom-right');
  assert.ok((await page.locator('.hint-overlay').getAttribute('class')).includes('position-bottom-right'));
  assert.equal(await page.locator('.hint-overlay').evaluate(el => {
    const card = el.getBoundingClientRect(); const frame = el.parentElement.getBoundingClientRect();
    const x = (card.left - frame.left) / frame.width; const y = (card.top - frame.top) / frame.height;
    const right = (card.right - frame.left) / frame.width; const bottom = (card.bottom - frame.top) / frame.height;
    return right <= 0.3 || x >= 0.7 || bottom <= 0.3 || y >= 0.7;
  }), true);
  const changed = await page.evaluate(async () => window.yinduren.analyze({ context: '换了背景', restart: false, guide: { strategy: 'sekiro', flameVent: 'unknown', firecracker: 'unknown' } }));
  assert.equal(changed.ok, false); assert.ok(changed.error.includes('重新分析'));
  for (let level = 2; level <= 3; level++) { await page.locator('.analysis-controls .primary').click(); await page.waitForFunction(l => document.querySelectorAll('.hint-card.revealed').length === l, level); }
  assert.equal(await app.evaluate(() => globalThis.__calls), 1);
  assert.ok(!(await page.locator('.hint-card.revealed').last().textContent()).includes('火吹筒'));
  const details = page.locator('.hint-card.revealed').last().locator('details'); await details.locator('summary').click();
  assert.ok((await details.textContent()).includes('补充来源'));
  assert.ok(!(await details.textContent()).match(/(?:KAW|OGR|TEN|GYO)-[A-Z-]+/));
  await details.getByRole('button', { name: /游民星空/ }).click();
  assert.deepEqual(await app.evaluate(() => globalThis.__opened), ['https://www.gamersky.com/handbook/201903/1165429_2.shtml']);
  const rejected = await page.evaluate(async () => window.yinduren.openSource('https://untrusted.example'));
  assert.equal(rejected.ok, false);
  results.push('L1～L3逐级、同图识别缓存、未知忍具排除、背景冻结、原文白名单与交叉引用通过');
  results.push('玩家提示去内部卡片编号、来源区隐藏代号、截图浮层角落定位并避开中心通过');
  await page.locator('#tool-flameVent').selectOption('usable');
  for (let level = 1; level <= 3; level++) { await page.locator('.analysis-controls .primary').click(); await page.waitForFunction(l => document.querySelectorAll('.hint-card.revealed').length === l, level); }
  assert.ok((await page.locator('.hint-card.revealed').last().textContent()).includes('火吹筒'));
  for (const [width, height] of [[1366, 768], [1920, 1080]]) {
    await app.evaluate(({ BrowserWindow }, size) => BrowserWindow.getAllWindows()[0].setContentSize(size.width, size.height), { width, height });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.screenshot({ path: `.local/artifacts/sekiro-ui-${width}.png`, fullPage: true });
  }
  results.push('确认忍具可用后启用对应卡片；两种窗口尺寸无横向溢出');
  await app.evaluate(() => { globalThis.__fixture.region = 'unknown'; });
  await page.getByRole('button', { name: '重新分析', exact: true }).click();
  await page.getByRole('button', { name: '补充后重新确认', exact: true }).waitFor();
  assert.equal(await page.locator('#context').isEnabled(), true);
  assert.equal(await page.locator('.hint-card.revealed').count(), 1);
  await page.getByRole('button', { name: '补充后重新确认', exact: true }).click();
  await page.getByRole('button', { name: '补充后重新确认', exact: true }).waitFor();
  assert.equal(await page.locator('.hint-card.revealed').count(), 1);
  assert.equal(await page.locator('details.source-details').count(), 0);
  results.push('地点不明时仅追问、可编辑背景、反复点击不升级到L2通过');
  const explorationFixture = {
    game: 'sekiro', region: 'unknown', region_evidence: [],
    location_hypothesis: '城邑外围一处通往高地的石阶', location_confidence: 'high', location_basis: 'environment_only',
    location_evidence: ['画面中有向上的石阶'],
    scene_summary: '替身探索画面：没有Boss名称或血条。',
    visible_evidence: ['画面中有向上的石阶', '右侧可见发光拾取物', '左侧路径沿岩壁转弯'],
    visible_text: [], state: 'exploration', state_evidence: ['替身确认玩家正在探索且未锁定敌人'], candidates: [],
    exploration_options: [
      { kind: 'main_route', title: '观察石阶上方', action: '沿石阶走到视野开阔处，再确认道路是否延续。', evidence: ['画面中有向上的石阶'] },
      { kind: 'optional_exploration', title: '查看拾取物', action: '先观察附近是否有敌人，再决定是否靠近。', evidence: ['右侧可见发光拾取物'] },
      { kind: 'prepare_or_backtrack', title: '检查左侧路径', action: '只到转弯处确认是否可通行，受阻时退回。', evidence: ['左侧路径沿岩壁转弯'] }
    ]
  };
  await app.evaluate((_electron, next) => { globalThis.__fixture = next; }, explorationFixture);
  await page.getByRole('button', { name: '补充后重新确认' }).click();
  await page.locator('.navigation-summary').waitFor();
  assert.ok((await page.locator('.navigation-summary').textContent()).includes('位置待确认'));
  assert.ok((await page.locator('.navigation-summary').textContent()).includes('尚未匹配到已审核的路线攻略条目'));
  assert.equal(await page.locator('.navigation-options article').count(), 1);
  for (let level = 2; level <= 3; level++) {
    await page.locator('.analysis-controls .primary').click();
    await page.waitForFunction(l => document.querySelectorAll('.hint-card.revealed').length === l, level);
  }
  assert.equal(await page.locator('.navigation-options article').count(), 1);
  const genericLevels = await page.locator('.hint-card.revealed').allTextContents();
  assert.notEqual(genericLevels[0], genericLevels[1]); assert.notEqual(genericLevels[1], genericLevels[2]);
  assert.equal((await page.locator('.hint-card.revealed').first().textContent()).includes('赤鬼'), false);
  results.push('无Boss名称的普通探索画面可继续揭示；L1～L3各补充不同建议且环境位置待确认');
  const gyoubuOverlookFixture = {
    game: 'sekiro', location_node: 'gyoubu_battleground_overlook', region: 'outskirts', region_evidence: ['城门前的苇名城战场'],
    location_hypothesis: '苇名城城门前的雪地战场上方', location_confidence: 'high', location_basis: 'visible_landmark',
    location_evidence: ['玩家站在高处瓦屋顶边缘', '俯瞰下方积雪的城门前大场地', '雪地战场可见木栅栏、两座木望楼与篝火'],
    scene_summary: '替身探索画面：玩家在屋顶俯瞰鬼形部战场。',
    visible_evidence: ['玩家站在高处瓦屋顶边缘', '俯瞰下方积雪的城门前大场地', '雪地战场可见木栅栏、两座木望楼与篝火'],
    visible_text: [], state: 'exploration', state_evidence: ['玩家站在屋顶上俯瞰战场'], candidates: [], exploration_options: []
  };
  await app.evaluate((_electron, next) => { globalThis.__fixture = next; }, gyoubuOverlookFixture);
  await page.getByRole('button', { name: '重新分析', exact: true }).click();
  await page.locator('.navigation-summary').waitFor();
  const nav = await page.locator('.navigation-summary').textContent();
  assert.ok(nav.includes('鬼形部战场上方屋顶'));
  assert.equal(await page.locator('.navigation-options article').count(), 2);
  const routeL1 = await page.locator('.hint-card.revealed').last().textContent();
  assert.ok(routeL1.includes('安全落点下到鬼形部战场'));
  assert.ok(routeL1.includes('回头确认爆竹与补给'));
  assert.ok(routeL1.includes('不要从高处盲目直跳'));
  await page.locator('.hint-card.revealed').last().locator('details summary').click();
  assert.ok((await page.locator('.hint-card.revealed').last().textContent()).includes('GYO-FIRECRACKER') === false);
  assert.ok((await page.locator('.hint-card.revealed').last().textContent()).includes('Fextralife'));
  await page.screenshot({ path: '.local/artifacts/sekiro-gyoubu-overlook-route.png', fullPage: true });
  for (let level = 2; level <= 3; level++) {
    await page.locator('.analysis-controls .primary').click();
    await page.waitForFunction(l => document.querySelectorAll('.hint-card.revealed').length === l, level);
  }
  const gyoubuLevels = await page.locator('.hint-card.revealed').allTextContents();
  assert.ok(gyoubuLevels.at(-2).includes('接近并触发战斗'));
  assert.ok(gyoubuLevels.at(-1).includes('检查可见的落脚路线'));
  results.push('鬼形部战场上方地标组合定位通过；L1同时给出安全下场和回头确认爆竹，L2/L3提供不同后续指引及Wiki来源');
  await app.evaluate((_electron, next) => { globalThis.__fixture = next; }, fixture);
  await app.evaluate(() => { globalThis.__hold = true; });
  await page.getByRole('button', { name: '重新分析', exact: true }).click();
  await page.getByRole('button', { name: '取消请求', exact: true }).click();
  await page.waitForFunction(() => !document.querySelector('.analysis-controls .primary')?.disabled);
  await app.evaluate((_electron, fixture) => { globalThis.__hold = false; globalThis.__fixture = fixture; }, fixture);
  await page.getByRole('button', { name: '分析这张画面', exact: true }).click();
  await page.locator('.grounding-summary h3').filter({ hasText: '赤鬼' }).waitFor();
  results.push('识别阶段取消与重试通过');
  const queueRun = '.local/game-media/sekiro-laodai-03/ai-knowledge-linkage-ui-test/run.json';
  await app.evaluate(({ dialog }, path) => { dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [path] }); }, queueRun);
  await page.getByRole('button', { name: '载入 run.json' }).click();
  try { await page.locator('#media-frame').waitFor({ timeout: 5000 }); }
  catch { throw new Error(`实况队列载入失败：${await page.locator('.message').textContent()}`); }
  await page.getByRole('button', { name: '打开视频来源' }).click();
  assert.equal((await app.evaluate(() => globalThis.__opened)).at(-1), 'https://www.youtube.com/watch?v=2lZVRYNi3-g');
  const firstFrame = await page.locator('#media-frame option').nth(1).getAttribute('value');
  assert.ok(firstFrame);
  const firstTimecode = (await page.locator('#media-frame option').nth(1).textContent()).trim().split(' · ')[0];
  await page.locator('#media-frame').selectOption(firstFrame);
  await page.locator('.media-frame-meta').waitFor();
  assert.ok((await page.locator('.source-note').textContent()).includes('实况来源'));
  await app.evaluate(() => { globalThis.__fixture.region = 'outskirts'; globalThis.__framePayload = null; });
  await page.getByRole('button', { name: '分析这张画面', exact: true }).click();
  await page.locator('.grounding-summary h3').filter({ hasText: '赤鬼' }).waitFor();
  const framePayload = await app.evaluate(() => globalThis.__framePayload);
  assert.equal(framePayload.timecode, firstTimecode);
  assert.ok(framePayload.subtitles.length > 0);
  assert.equal((await page.locator('.media-source-row').textContent()).includes('70 帧'), true);
  results.push('实况测试通道：校验run.json后按时间码载入帧、显示来源，并将帧字幕作为独立线索发送至只狼攻略识别通过');
  assert.deepEqual(errors, []);
  const report = { date: new Date().toISOString(), realApi: false, realScreenshotRecognition: false, fixture: '使用合成识别结果，只验证真实视频帧导入、来源信息、字幕字段传递和界面流程，不证明模型识别或攻略有效', results };
  await writeFile('.local/artifacts/sekiro-desktop-report.json', JSON.stringify(report, null, 2));
  console.log(JSON.stringify(report, null, 2));
} finally { await app.close(); }
