import { app, BrowserWindow, ipcMain, dialog, safeStorage, net, session as electronSession } from 'electron';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { z } from 'zod';
import { config } from 'dotenv';
import { ApiKeyStore } from './services/apiKeyStore';
import { GalleryService } from './services/galleryService';
import { AnalysisSession } from './services/session';
import { analyzeImage, requestCompletion } from './services/deepseekClient';
import { UserError, safeError } from './services/errors';
import { offlineHint } from './services/offline';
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
  handle('session:analyze', async arg => {
    const { context, restart } = z.object({ context: z.string().max(1500), restart: z.boolean() }).strict().parse(arg);
    const selected = session.snapshot();
    const shot = gallery.get(selected.selected ?? '');
    if (selected.mode === 'real' && !keys.get()) throw new UserError('请先在 API 设置中配置密钥。');
    await session.run(restart, (level, previous, signal) => selected.mode === 'offline' ? Promise.resolve(offlineHint(level)) : analyzeImage(keys.get(), gallery.payload(shot.shot.id), shot.shot.game, context, level, previous, signal, net.fetch));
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
