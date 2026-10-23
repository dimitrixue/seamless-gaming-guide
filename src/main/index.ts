import { app, BrowserWindow, ipcMain, dialog, safeStorage, net, nativeImage, session as electronSession } from 'electron';
import { readFile, stat } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { z } from 'zod';
import { config } from 'dotenv';
import { ApiKeyStore } from './services/apiKeyStore';
import { GalleryService, bitmapRaster } from './services/galleryService';
import { AnalysisSession } from './services/session';
import { generateGroundedHint, requestCompletion } from './services/deepseekClient';
import { GuideRepository } from './services/guideRepository';
import { GuidanceService } from './services/guidanceService';
import { UserError, safeError } from './services/errors';
import { offlineHint } from './services/offline';
import { regionsSchema } from './services/imageRegions';
import { MapCatalog } from './services/mapCatalog';
import { recognizeMaps } from './services/mapRecognitionService';
import { observeScreenshot } from './services/observationService';
import { MapRepository } from './services/mapRepository';
import { runLocalization } from './services/localizationRunner';
import { checkRequirements } from './services/applicabilityService';
import { routeToPOI } from './services/routeService';
import { nearbyPOIs } from './services/poiService';
if (!app.isPackaged) { config({ quiet: true }); app.setPath('userData', resolve(process.env.YINDUREN_TEST_MODE === 'true' ? '.local/test-user-data' : '.local/user-data')); }
let window: BrowserWindow | null = null;
const session = new AnalysisSession();
let connection: AbortController | undefined;
app.whenReady().then(async () => {
  if (!app.isPackaged && process.env.HTTPS_PROXY) await electronSession.defaultSession.setProxy({ proxyRules: process.env.HTTPS_PROXY });
  const keys = new ApiKeyStore(app.getPath('userData'), safeStorage);
  await keys.load(process.env.DEEPSEEK_API_KEY);
  // Optional one-time provisioning from the launch environment; persist only encrypted.
  if (process.env.YINDUREN_PROVISION_KEY) { await keys.save(process.env.YINDUREN_PROVISION_KEY); delete process.env.YINDUREN_PROVISION_KEY; }
  delete process.env.DEEPSEEK_API_KEY;
  const gallery = new GalleryService(app.isPackaged ? join(process.resourcesPath, 'demo-screenshots') : resolve('resources/demo-screenshots'));
  const initial = await gallery.load();
  const repository = await GuideRepository.load(app.isPackaged ? join(process.resourcesPath, 'knowledge') : resolve('resources/knowledge'));
  const guidance = new GuidanceService(repository);
  const mapCatalog = new MapCatalog(repository.catalog());
  const maps = await MapRepository.load(!app.isPackaged && process.env.YINDUREN_TEST_MODE === 'true' && process.env.YINDUREN_TEST_MAPS_DIR
    ? resolve(process.env.YINDUREN_TEST_MAPS_DIR) : app.isPackaged ? join(process.resourcesPath, 'maps') : resolve('resources/maps'), repository.catalog());
  async function mapImage(pack: NonNullable<ReturnType<MapRepository['get']>>) {
    const path = maps.imagePath(pack);
    if ((await stat(path)).size > 8 * 1024 * 1024) throw new UserError('底图文件过大。');
    const image = nativeImage.createFromBuffer(await readFile(path)), size = image.getSize();
    if (image.isEmpty() || size.width !== pack.width || size.height !== pack.height) throw new UserError('底图像素与地图包声明不一致。');
    return image;
  }
  const page = join(__dirname, '../renderer/index.html');
  const devUrl = !app.isPackaged ? process.env.ELECTRON_RENDERER_URL : undefined;
  function handle(channel: string, fn: (arg: unknown) => unknown) {
    ipcMain.handle(channel, async (event, arg) => {
      try {
        const url = event.senderFrame?.url;
        const validUrl = url && (devUrl ? new URL(url).origin === new URL(devUrl).origin : url === pathToFileURL(page).href);
        if (!window || event.sender !== window.webContents || event.senderFrame !== window.webContents.mainFrame || !validUrl) throw new UserError('此操作来源无效。');
        return { ok: true, data: await fn(arg) };
      } catch (error) { return { ok: false, error: error instanceof z.ZodError ? '输入参数无效，请检查后重试。' : safeError(error) }; }
    });
  }
  const idSchema = z.string().uuid();
  handle('gallery:list', () => ({ shots: gallery.list(), warnings: initial.warnings }));
  handle('gallery:import', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(window!, { title: '选择本地游戏截图', properties: ['openFile','multiSelections'], filters: [{ name: '游戏截图', extensions: ['png','jpg','jpeg','webp'] }] });
    const shots = []; const warnings = [];
    if (!canceled) for (const path of filePaths.slice(0, 20)) {
      try { shots.push(await gallery.add(path)); } catch (error) { warnings.push(safeError(error)); }
    }
    return { shots, warnings };
  });
  handle('gallery:remove', arg => { const id = idSchema.parse(arg); gallery.remove(id); if (session.snapshot().selected === id) session.select('', 'real'); });
  handle('session:select', arg => { const { id, mode } = z.object({ id: idSchema, mode: z.enum(['real','offline']) }).strict().parse(arg); gallery.get(id); return session.select(id, mode); });
  handle('session:cancel', () => session.cancel());
  handle('guide:catalog', () => repository.catalog());
  handle('session:context', arg => session.updateContext(repository.validateContext(arg)));
  handle('session:regions', arg => session.updateRegions(regionsSchema.parse(arg)));
  handle('session:recognize', async () => {
    const selected = session.snapshot();
    gallery.get(selected.selected ?? '');
    await session.recognize(async signal => {
      const inputs = gallery.observationInputs(selected.selected!, selected.rois);
      const observations = await observeScreenshot(keys.get(), selected.selected!, inputs, signal, net.fetch);
      return recognizeMaps(mapCatalog, selected.selected!, observations, selected.context?.game_id ?? null);
    });
    return session.snapshot();
  });
  handle('session:confirm-location', arg => {
    const input = z.object({ candidate_id: z.string().min(1).max(250), floor_id: z.string().max(80).nullable() }).strict().parse(arg);
    const selected = session.snapshot(), candidate = selected.recognition?.candidates.find(c => c.id === input.candidate_id);
    if (!candidate || !selected.context) throw new UserError('候选已失效，请重新识别。');
    repository.validateContext({ ...selected.context, game_id: candidate.game_id, map_id: candidate.map_id, floor_id: input.floor_id });
    return session.confirmLocation(input.candidate_id, input.floor_id);
  });
  handle('session:invalidate-position', () => session.invalidatePosition());
  handle('session:localize', async arg => {
    const input = z.object({ player: z.object({ x: z.number().finite().min(0).max(1), y: z.number().finite().min(0).max(1) }).strict(), circular: z.boolean() }).strict().parse(arg);
    const selected = session.snapshot(), roi = selected.rois.find(r => r.kind === 'minimap');
    if (!roi || !selected.context) throw new UserError('请先框选小地图并确认地图、楼层和版本。');
    return session.localize(async signal => {
      const candidates = [];
      for (const pack of maps.candidates(selected.context!)) {
        const requirements = checkRequirements(selected.context!.task_state, pack.prerequisites);
        if (requirements.blocked) continue;
        if (requirements.missing.length) throw new UserError(`底图适用条件未确认：${requirements.missing.map(id => repository.catalog().conditions.find(c => c.id === id)?.label ?? id).join('；')}`);
        const image = await mapImage(pack); signal.throwIfAborted();
        candidates.push({ pack_id: pack.id, pack_version: pack.version, raster: bitmapRaster(image.toBitmap(), image.getSize()) });
      }
      return runLocalization({ screenshot_id: selected.selected!, minimap: gallery.minimapRaster(selected.selected!, roi), input, candidates }, signal);
    });
  });
  handle('map:view', async () => {
    const selected = session.snapshot();
    if (!selected.context || selected.mode !== 'real') return null;
    const pack = selected.localization?.pack_id ? maps.get(selected.localization.pack_id) : maps.candidates(selected.context).length === 1 ? maps.candidates(selected.context)[0] : null;
    if (!pack) return null;
    const image = await mapImage(pack);
    const { image: _filename, ...metadata } = pack;
    const nearby = selected.localization ? nearbyPOIs(pack, selected.localization, selected.context).map(p => ({ id: p.poi.id, name: p.poi.name, min_distance: p.min_distance, max_distance: p.max_distance, missing: p.check.missing })) : [];
    return { pack: metadata, image: image.toDataURL(), nearby };
  });
  handle('session:route', arg => {
    const target = z.string().min(1).max(100).parse(arg), selected = session.snapshot();
    if (selected.busy) throw new UserError('请先等待或取消当前请求。');
    const position = selected.localization, pack = position?.pack_id ? maps.get(position.pack_id) : null;
    if (!position || !pack || !selected.context || position.screenshot_id !== selected.selected) throw new UserError('尚未定位，请先匹配小地图。');
    if (Date.now() - Date.parse(position.observed_at) > 5 * 60_000) { session.invalidatePosition(); throw new UserError('截图位置已超过五分钟，请重新定位。'); }
    return session.setSpatialAdvice(routeToPOI(pack, position, selected.context, target, repository.catalog()));
  });
  handle('session:analyze', async arg => {
    const { restart } = z.object({ restart: z.boolean() }).strict().parse(arg);
    const selected = session.snapshot();
    if (selected.mode === 'offline') gallery.get(selected.selected ?? '');
    await session.run(restart, (level, previous, signal) => selected.mode === 'offline' ? Promise.resolve(offlineHint(level))
      : guidance.generate(selected.context ?? { game_id: null, map_id: null, floor_id: null, version: null, category: null, question: '', task_state: {} }, level, previous, signal,
        (bundle, requestedLevel, history, abort) => generateGroundedHint(keys.get(), bundle, requestedLevel, history, abort, net.fetch)));
    return session.snapshot();
  });
  handle('key:status', () => keys.status());
  handle('key:save', arg => { if (session.snapshot().busy || connection) throw new UserError('请等待或取消当前请求后再更改密钥。'); return keys.save(arg); });
  handle('key:clear', () => { session.cancel(); connection?.abort(); return keys.clear(); });
  handle('key:test', async () => {
    if (connection || session.snapshot().busy) throw new UserError('已有请求进行中，请稍后重试。');
    connection = new AbortController(); const start = performance.now();
    try { const content = await requestCompletion(keys.get(), [{ role: 'user', content: '仅返回JSON：{"connected":true}' }], connection.signal, net.fetch); if (!content) throw new UserError('API 返回空响应。'); return { elapsed: Math.round(performance.now() - start) }; }
    finally { connection = undefined; }
  });
  function createWindow() {
    window = new BrowserWindow({ title: '引路人 Yinduren', width: 1440, height: 940, minWidth: 980, minHeight: 650, backgroundColor: '#101713', autoHideMenuBar: true, webPreferences: { preload: join(__dirname, '../preload/index.cjs'), contextIsolation: true, nodeIntegration: false, sandbox: true, webSecurity: true } });
    window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
    window.webContents.on('will-navigate', event => event.preventDefault());
    window.webContents.session.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    window.on('closed', () => { session.cancel(); connection?.abort(); window = null; });
    if (devUrl) void window.loadURL(devUrl); else void window.loadFile(page);
  }
  createWindow(); app.on('activate', () => { if (!window) createWindow(); });
}).catch(() => { dialog.showErrorBox('引路人启动失败', '本地配置无法读取，请检查目录权限后重试。'); app.quit(); });
app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit(); });
