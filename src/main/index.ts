import { app, BrowserWindow, ipcMain, dialog, safeStorage, net, shell, session as electronSession } from 'electron';
import { join, resolve, dirname, relative, sep, extname } from 'node:path';
import { createHash, randomUUID } from 'node:crypto';
import { readFile, realpath } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';
import { z } from 'zod';
import { config } from 'dotenv';
import { ApiKeyStore } from './services/apiKeyStore';
import { GalleryService } from './services/galleryService';
import { AnalysisSession } from './services/session';
import { analyzeImage, requestCompletion } from './services/deepseekClient';
import { UserError, safeError } from './services/errors';
import { offlineHint } from './services/offline';
import { SekiroGuide } from './services/sekiroGuide';
import { sources, cards, PACK_VERSION } from './knowledge/sekiro';
import { defaultGuideOptions } from '../shared/sekiro';
if (!app.isPackaged) { config({ quiet: true }); app.setPath('userData', resolve(process.env.YINDUREN_TEST_MODE === 'true' ? '.local/test-user-data' : '.local/user-data')); }
let window: BrowserWindow | null = null;
const session = new AnalysisSession();
const sekiroGuide = new SekiroGuide();
const mediaQueues = new Map<string, { mediaRoot: string; sourceId: string; title: string; url: string; frames: any[]; lastShotId?: string }>();
let analysisProfile: string | undefined;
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
  const frameSchema = z.object({ schemaVersion: z.literal(1), frameId: z.string().min(1).max(120), sourceId: z.string().min(1).max(120), videoUrl: z.string().url(), videoTitle: z.string().min(1).max(300), videoSha256: z.string().regex(/^[a-f0-9]{64}$/i), timeSeconds: z.number().finite().nonnegative(), timecode: z.string().regex(/^\d{2,}:\d{2}:\d{2}$/), frameKind: z.enum(['scene','sample']), framePath: z.string().min(1).max(1000), frameSha256: z.string().regex(/^[a-f0-9]{64}$/i), subtitleContext: z.array(z.object({ start: z.number().finite().nonnegative(), end: z.number().finite().nonnegative(), text: z.string().max(2000) }).passthrough()).max(200), knowledgeCatalog: z.literal('catalog.json'), candidateKnowledgeCardIds: z.array(z.string().max(80)).max(200), status: z.literal('awaiting_multimodal_review') }).passthrough();
  handle('gallery:list', () => ({ shots: gallery.list(), warnings: initial.warnings }));
  handle('gallery:import', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(window!, { title: '选择本地游戏截图', properties: ['openFile','multiSelections'], filters: [{ name: '游戏截图', extensions: ['png','jpg','jpeg','webp'] }] });
    const shots = []; const warnings = [];
    if (!canceled) for (const path of filePaths.slice(0, 20)) {
      try { shots.push(await gallery.add(path)); } catch (error) { warnings.push(safeError(error)); }
    }
    return { shots, warnings };
  });
  handle('media:queue:load', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(window!, { title: '选择实况攻略测试的 run.json', properties: ['openFile'], filters: [{ name: '实况测试运行记录', extensions: ['json'] }] });
    if (canceled || !filePaths[0]) return null;
    const runPath = await realpath(filePaths[0]);
    const outDir = dirname(runPath);
    const run = JSON.parse(await readFile(runPath, 'utf8'));
    if (run.status !== 'awaiting_multimodal_review' || run.packVersion !== PACK_VERSION || typeof run.mediaRootRelative !== 'string') throw new UserError('此运行记录版本不匹配或缺少素材目录，请重新生成攻略关联队列。');
    const catalogText = await readFile(join(outDir, 'catalog.json'), 'utf8');
    if (createHash('sha256').update(catalogText).digest('hex') !== run.catalogSha256) throw new UserError('攻略目录哈希不匹配，请重新生成测试队列。');
    const catalog = JSON.parse(catalogText);
    const runtimeCards = cards.map(card => card.id).sort();
    const catalogCards = Array.isArray(catalog.cards) ? catalog.cards.map((card: any) => card.id).sort() : [];
    if (catalog.packVersion !== PACK_VERSION || JSON.stringify(runtimeCards) !== JSON.stringify(catalogCards)) throw new UserError('队列中的只狼攻略包与当前应用不一致。');
    const mediaRoot = await realpath(resolve(outDir, run.mediaRootRelative));
    const source = JSON.parse(await readFile(join(mediaRoot, 'source.json'), 'utf8'));
    if (source.id !== run.sourceId || source.mediaSha256 !== run.sourceSha256) throw new UserError('视频来源与运行记录不匹配。');
    const rawFrames = (await readFile(join(outDir, 'frame-queue.jsonl'), 'utf8')).split(/\r?\n/).filter(Boolean).map((line, index) => {
      const parsed = frameSchema.safeParse(JSON.parse(line));
      if (!parsed.success) throw new UserError(`第 ${index + 1} 帧记录格式无效：${parsed.error.issues[0]?.path.join('.') ?? 'JSON'}`);
      return parsed.data;
    });
    if (!rawFrames.length || rawFrames.length !== run.frameCount || rawFrames.some((frame: any) => frame.sourceId !== source.id || frame.videoSha256 !== source.mediaSha256 || frame.candidateKnowledgeCardIds.some((id: string) => !runtimeCards.includes(id)))) throw new UserError('帧队列不完整或包含未知攻略卡片。');
    const queueId = randomUUID();
    mediaQueues.set(queueId, { mediaRoot, sourceId: source.id, title: source.title, url: source.webpageUrl, frames: rawFrames });
    return { queueId, sourceId: source.id, videoTitle: source.title, videoUrl: source.webpageUrl, packVersion: PACK_VERSION, frames: rawFrames.map((frame: any) => ({ frameId: frame.frameId, timecode: frame.timecode, frameKind: frame.frameKind, subtitlePreview: frame.subtitleContext.slice(0, 3).map((cue: any) => cue.text).join(' · ') })) };
  });
  handle('media:queue:frame', async arg => {
    const { queueId, frameId } = z.object({ queueId: z.string().uuid(), frameId: z.string().min(1).max(120) }).strict().parse(arg);
    const queue = mediaQueues.get(queueId);
    const frame = queue?.frames.find((item: any) => item.frameId === frameId);
    if (!queue || !frame) throw new UserError('测试队列或所选视频帧已失效，请重新载入。');
    const path = await realpath(resolve(queue.mediaRoot, frame.framePath));
    const pathRelative = relative(queue.mediaRoot, path);
    if (!pathRelative || pathRelative.startsWith('..') || pathRelative.includes(`..${sep}`) || extname(path).toLowerCase() !== '.jpg') throw new UserError('帧路径无效或超出素材目录。');
    const bytes = await readFile(path);
    if (createHash('sha256').update(bytes).digest('hex') !== frame.frameSha256.toLowerCase()) throw new UserError('所选帧文件哈希与测试队列不匹配。');
    const shot = await gallery.add(path, { file: path, title: `${queue.title} · ${frame.timecode}`, game: '只狼实况', category: `${frame.frameKind === 'scene' ? '场景变化帧' : '定时采样帧'} · ${frame.timecode}`, source: `实况来源：${queue.title} · ${queue.url}`, license: '测试素材仅当前会话使用；原视频不复制或分发。' }, { frameId: frame.frameId, sourceId: queue.sourceId, videoTitle: queue.title, videoUrl: queue.url, timecode: frame.timecode, subtitles: frame.subtitleContext });
    if (queue.lastShotId) gallery.remove(queue.lastShotId);
    queue.lastShotId = shot.id;
    return shot;
  });
  handle('media:source:open', async arg => {
    const queue = mediaQueues.get(z.string().uuid().parse(arg));
    if (!queue) throw new UserError('实况来源不存在，请重新载入队列。');
    const url = new URL(queue.url);
    if (!['youtube.com', 'www.youtube.com', 'youtu.be', 'bilibili.com', 'www.bilibili.com'].includes(url.hostname)) throw new UserError('视频来源域名不在允许范围内。');
    await shell.openExternal(url.href);
  });
  handle('gallery:remove', arg => { const id = idSchema.parse(arg); gallery.remove(id); if (session.snapshot().selected === id) session.select('', 'real'); });
  handle('session:select', arg => { const { id, mode } = z.object({ id: idSchema, mode: z.enum(['real','offline']) }).strict().parse(arg); gallery.get(id); analysisProfile = undefined; return session.select(id, mode); });
  handle('session:cancel', () => session.cancel());
  handle('session:analyze', async arg => {
    const tool = z.enum(['unknown','usable','unavailable']);
    const { context, restart, guide } = z.object({ context: z.string().max(1500), restart: z.boolean(), guide: z.object({ strategy: z.enum(['baseline','sekiro']), flameVent: tool, firecracker: tool }).strict().default(defaultGuideOptions) }).strict().parse(arg);
    const selected = session.snapshot();
    if (selected.busy) throw new UserError('分析正在进行，请等待或取消。');
    const shot = gallery.get(selected.selected ?? '');
    if (selected.mode === 'real' && !keys.get()) throw new UserError('请先在 API 设置中配置密钥。');
    const needsContext = selected.hints.at(-1)?.grounding && !['matched', 'exploration_guidance'].includes(selected.hints.at(-1)!.grounding!.status);
    const reset = restart || !!needsContext;
    const profile = JSON.stringify({ context, guide });
    if (!reset && selected.hints.length && analysisProfile !== profile) throw new UserError('背景或知识包已改变，请重新分析，避免混用前后条件。');
    analysisProfile = profile;
    if (reset) sekiroGuide.clear();
    const toolLabels = { unknown: '未知', usable: '玩家确认已装备且资源足够', unavailable: '玩家确认未获得或当前不可用' };
    const playerContext = guide.flameVent === 'unknown' && guide.firecracker === 'unknown' ? context
      : `${context}\n玩家确认的忍具条件：火吹筒=${toolLabels[guide.flameVent]}；爆竹=${toolLabels[guide.firecracker]}。未知不表示未持有。`;
    await session.run(reset, (level, previous, signal) => {
      if (selected.mode === 'offline') return Promise.resolve(offlineHint(level));
      const image = gallery.payload(shot.shot.id);
      return guide.strategy === 'sekiro'
        ? sekiroGuide.analyze(keys.get(), image, playerContext, level as 1 | 2 | 3, guide, signal, net.fetch, shot.shot.mediaFrame ? { videoTitle: shot.shot.mediaFrame.videoTitle, timecode: shot.shot.mediaFrame.timecode, subtitles: shot.shot.mediaFrame.subtitles } : undefined)
        : analyzeImage(keys.get(), image, shot.shot.game, playerContext, level, previous, signal, net.fetch);
    });
    return session.snapshot();
  });
  handle('knowledge:source', async arg => {
    const id = z.string().max(80).parse(arg);
    const source = sources.find(item => item.id === id);
    if (!source) throw new UserError('资料来源不存在。');
    await shell.openExternal(source.url);
  });
  handle('key:status', () => keys.status());
  handle('key:save', arg => { if (session.snapshot().busy || connection) throw new UserError('请等待或取消当前请求后再更改密钥。'); return keys.save(arg); });
  handle('key:clear', () => { session.cancel(); sekiroGuide.clear(); connection?.abort(); return keys.clear(); });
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
