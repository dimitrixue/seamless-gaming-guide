import { _electron as electron } from '@playwright/test';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { deflateSync } from 'node:zlib';
import assert from 'node:assert/strict';

// Encode original generated grayscale test data; never modifies a user's image.
function png(raster) {
  const crc = bytes => { let c = -1; for (const b of bytes) { c ^= b; for (let j = 0; j < 8; j++) c = c >>> 1 ^ (c & 1 ? 0xedb88320 : 0); } return (c ^ -1) >>> 0; };
  const chunk = (type, data) => { const bytes = Buffer.concat([Buffer.from(type), data]), length = Buffer.alloc(4), checksum = Buffer.alloc(4); length.writeUInt32BE(data.length); checksum.writeUInt32BE(crc(bytes)); return Buffer.concat([length, bytes, checksum]); };
  const header = Buffer.alloc(13); header.writeUInt32BE(raster.width); header.writeUInt32BE(raster.height, 4); header[8] = 8;
  const rows = Buffer.alloc((raster.width + 1) * raster.height);
  for (let y = 0; y < raster.height; y++) Buffer.from(raster.pixels.slice(y * raster.width, (y + 1) * raster.width)).copy(rows, y * (raster.width + 1) + 1);
  return Buffer.concat([Buffer.from([137,80,78,71,13,10,26,10]), chunk('IHDR', header), chunk('IDAT', deflateSync(rows)), chunk('IEND', Buffer.alloc(0))]);
}
const fixture = JSON.parse(await readFile('.local/artifacts/localization-fixture.json', 'utf8'));
const directory = resolve('.local/artifacts/localization-maps'); await mkdir(directory, { recursive: true });
const pack = { ...fixture.pack, game_id: 'minecraft-java', map_id: 'desert-pyramid', floor_id: 'exterior', game_versions: ['1.21.1'],
  graph: { ...fixture.pack.graph, edges: [{ from: 'start', to: 'target', prerequisites: [{ condition_id: 'vanilla', value: 'yes' }] }] } };
await writeFile(resolve(directory, 'manifest.json'), JSON.stringify({ packs: [pack] }));
await writeFile(resolve(directory, 'fixture.png'), png(fixture.map));
const screenshot = resolve('.local/artifacts/localization-minimap.png'); await writeFile(screenshot, png(fixture.minimap));
const env = { ...process.env, YINDUREN_TEST_MODE: 'true', YINDUREN_TEST_MAPS_DIR: directory };
delete env.ELECTRON_RUN_AS_NODE; delete env.DEEPSEEK_API_KEY; delete env.YINDUREN_PROVISION_KEY;
const app = await electron.launch({ args: ['.'], env, timeout: 30000 });
const page = await app.firstWindow(), errors = [];
page.on('pageerror', e => errors.push(e.message));
try {
  await page.locator('.shot-card').first().waitFor();
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setContentSize(980, 1100));
  await app.evaluate(({ dialog }, path) => { dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [path] }); }, screenshot);
  await page.getByRole('button', { name: '导入本地截图', exact: true }).click();
  await page.waitForFunction(() => document.querySelector('.main-shot')?.alt === 'localization-minimap.png');
  for (const [label, value] of [['游戏', 'minecraft-java'], ['版本', '1.21.1'], ['地图', 'desert-pyramid'], ['楼层', 'exterior']]) await page.getByLabel(label, { exact: true }).selectOption(value);
  await page.locator('.position-box').getByText('Synthetic fixture', { exact: false }).waitFor();
  await page.getByLabel('框选区域类型').selectOption('minimap');
  const region = page.getByLabel('拖动框选截图区域'); await region.scrollIntoViewIfNeeded(); const box = await region.boundingBox();
  // Stay inside rounded corners and the visible viewport.
  await page.mouse.move(box.x + box.width / 60, box.y + box.height / 60); await page.mouse.down(); await page.mouse.move(box.x + box.width * 59 / 60, box.y + box.height * 59 / 60, { steps: 5 }); await page.mouse.up();
  await page.getByRole('button', { name: '清除小地图框选', exact: true }).waitFor();
  // The displayed crop is larger than 180px; select its geometric center explicitly.
  const picker = await page.locator('.player-picker').boundingBox();
  await page.locator('.player-picker').click({ position: { x: picker.width / 2, y: picker.height / 2 } });
  await page.getByRole('button', { name: '匹配小地图位置', exact: true }).click();
  await page.getByLabel('定位点与误差圈', { exact: true }).waitFor({ timeout: 25000 });
  assert.equal(await page.locator('.hint-card.revealed').count(), 0);
  await page.getByLabel('显示附近目标和路线（可能包含位置剧透）', { exact: true }).check();
  await page.getByRole('button', { name: '查看方向 / 路线', exact: true }).click();
  await page.locator('.position-box').getByText('门、电梯或任务条件', { exact: false }).waitFor();
  await page.getByLabel('当前世界是否为无模组、无数据包修改的原版？', { exact: true }).selectOption('yes');
  assert.equal(await page.getByLabel('定位点与误差圈', { exact: true }).count(), 0);
  await page.getByRole('button', { name: '匹配小地图位置', exact: true }).click();
  await page.getByLabel('定位点与误差圈', { exact: true }).waitFor({ timeout: 25000 });
  await page.getByLabel('显示附近目标和路线（可能包含位置剧透）', { exact: true }).check();
  await page.getByRole('button', { name: '查看方向 / 路线', exact: true }).click();
  // Horizontal SVG strokes have a zero-height geometry box in Playwright.
  await page.locator('.position-map polyline').waitFor({ state: 'attached' });
  assert.equal(await page.locator('.position-map polyline').getAttribute('points'), '180,180 260,180');
  const invalid = await page.evaluate(() => window.yinduren.localize({ player: { x: 9, y: 0 }, circular: false })); assert.equal(invalid.ok, false);
  for (const [width, height] of [[980, 700], [1366, 768]]) {
    await app.evaluate(({ BrowserWindow }, size) => BrowserWindow.getAllWindows()[0].setContentSize(size.width, size.height), { width, height });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  }
  await page.locator('.position-box').screenshot({ path: '.local/artifacts/localization-panel.png' });
  await page.getByRole('button', { name: '已传送 / 加载 / 移动，清除位置', exact: true }).click();
  await page.getByLabel('底图，尚未定位', { exact: true }).waitFor();
  assert.equal(await page.locator('.position-map polyline').count(), 0); assert.deepEqual(errors, []);
  const report = { synthetic_only: true, checks: ['PNG original ROI → worker → geometric localization', 'position + error circle', 'no hint level consumed', 'spoiler opt-in', 'unknown door clarification', 'context invalidates position', 'known graph route', 'IPC validation', '980/1366px layout', 'teleport invalidation'], errors };
  await writeFile('.local/artifacts/localization-desktop-report.json', JSON.stringify(report, null, 2)); console.log(report);
} catch (error) {
  await page.screenshot({ path: '.local/artifacts/localization-failure.png', fullPage: true });
  await writeFile('.local/artifacts/localization-failure.txt', await page.locator('body').innerText());
  throw error;
} finally { await app.close(); }
