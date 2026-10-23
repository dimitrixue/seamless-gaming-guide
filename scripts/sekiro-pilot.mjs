import { readFile, writeFile, mkdir, stat, appendFile } from 'node:fs/promises';
import { resolve, dirname, join, extname } from 'node:path';
import { createHash, randomUUID } from 'node:crypto';
import { pilotManifestSchema } from '../src/shared/pilotManifest.ts';

const [command = 'check', ...args] = process.argv.slice(2);
function option(name, fallback) {
  const index = args.indexOf(name);
  if (index === -1) return fallback;
  if (!args[index + 1] || args[index + 1].startsWith('--')) throw new Error(`${name} 缺少参数`);
  return args[index + 1];
}
const root = resolve(option('--root', '.local/sekiro-pilot'));
const manifestPath = resolve(option('--manifest', join(root, 'inputs.json')));

async function initialize() {
  // mkdir without recursive refuses to overwrite an existing pilot directory.
  await mkdir(dirname(root), { recursive: true });
  await mkdir(root);
  const cases = []; const annotations = [];
  const encounters = ['kawarada', 'ogre_outskirts', 'tenzen', 'gyoubu', null, null];
  let dev = 0; let test = 0;
  function add(split, scene, index) {
    const id = `SK-${split === 'development' ? 'D' : 'T'}-${String(split === 'development' ? ++dev : ++test).padStart(3, '0')}`;
    cases.push({ id, split, image: null, context: '', loadout: { flameVent: 'unknown', firecracker: 'unknown' }, levels: split === 'heldout' && scene < 4 && index < 2 ? [1, 2, 3] : [1] });
    annotations.push({ id, scene: scene < 6 ? `S0${scene + 1}` : 'ambiguous_or_out_of_scope', expectedEncounter: encounters[scene] ?? null, expectedState: null, observableEnough: null, actualEquipment: [], acceptableAdvice: [], forbiddenAdvice: [], spoilerBoundary: '', evidenceSources: [], video: null, timecode: null, reviewed: false });
  }
  for (let scene = 0; scene < 6; scene++) for (let i = 0; i < 2; i++) add('development', scene, i);
  for (let scene = 0; scene < 6; scene++) for (let i = 0; i < (scene < 4 ? 6 : 4); i++) add('heldout', scene, i);
  for (let i = 0; i < 4; i++) add('heldout', 6, i);
  const manifest = { schemaVersion: 1, game: 'sekiro', gameVersion: '', platform: '', cases };
  pilotManifestSchema.parse(manifest);
  await writeFile(join(root, 'inputs.json'), JSON.stringify(manifest, null, 2), { flag: 'wx' });
  await writeFile(join(root, 'gold.private.json'), JSON.stringify({ status: 'unannotated', cases: annotations }, null, 2), { flag: 'wx' });
  await mkdir(join(root, 'images'));
  console.log(`已创建 ${root}\n开发样本12个、留出样本36个，全部等待实况。inputs.json填写图片路径和玩家可提供的背景；答案只填gold.private.json。`);
}

async function inspect() {
  const manifest = pilotManifestSchema.parse(JSON.parse((await readFile(manifestPath, 'utf8')).replace(/^\uFEFF/, '')));
  const ready = []; const pending = [];
  for (const entry of manifest.cases) {
    if (!entry.image) { pending.push(entry.id); continue; }
    const path = resolve(dirname(manifestPath), entry.image);
    if (!['.png', '.jpg', '.jpeg', '.webp'].includes(extname(path).toLowerCase())) throw new Error(`${entry.id} 图片格式无效`);
    const info = await stat(path);
    if (!info.isFile() || !info.size || info.size > 15 * 1024 * 1024) throw new Error(`${entry.id} 图片须为0～15MiB内的非空文件`);
    const sha256 = createHash('sha256').update(await readFile(path)).digest('hex');
    ready.push({ ...entry, path, sha256 });
  }
  const hashes = new Map();
  for (const entry of ready) {
    if (hashes.has(entry.sha256)) throw new Error(`${entry.id} 与 ${hashes.get(entry.sha256)} 为完全相同图片，不能充当独立案例`);
    hashes.set(entry.sha256, entry.id);
  }
  return { manifest, ready, pending };
}

async function runPilot(inspection) {
  const mock = args.includes('--mock');
  const split = option('--split', 'development');
  if (!['development', 'heldout'].includes(split)) throw new Error('--split仅支持development或heldout');
  const limit = Number(option('--limit', '4'));
  const maxRequests = Number(option('--max-requests', '12'));
  if (!Number.isInteger(limit) || limit < 1 || limit > 200 || !Number.isInteger(maxRequests) || maxRequests < 1 || maxRequests > 500) throw new Error('limit或max-requests超出范围');
  const selected = inspection.ready.filter(c => c.split === split).slice(0, limit);
  if (!selected.length) throw new Error(`没有已就绪的${split}实况案例；未发起API请求。`);
  if (!mock && (!inspection.manifest.gameVersion.trim() || !inspection.manifest.platform.trim())) throw new Error('真实评估前请填写实际游戏版本和平台。');
  if (!mock && !process.env.DEEPSEEK_API_KEY) throw new Error('真实对照需要在运行环境设置DEEPSEEK_API_KEY；不会读取答案表，也不会自动使用应用保存的密钥。');
  const { _electron: electron } = await import('@playwright/test');
  const runId = new Date().toISOString().replace(/[:.]/g, '-') + '-' + randomUUID().slice(0, 8);
  const output = join(root, 'runs', runId); await mkdir(output, { recursive: true });
  const env = { ...process.env, YINDUREN_TEST_MODE: 'true' };
  if (mock) env.DEEPSEEK_API_KEY = 'sk-cli-synthetic-test-only';
  delete env.ELECTRON_RUN_AS_NODE; delete env.YINDUREN_PROVISION_KEY;
  const app = await electron.launch({ args: ['.'], env, timeout: 30000 });
  let requests = 0; let rows = 0; const reviewRows = [];
  try {
    const page = await app.firstWindow();
    await page.getByRole('heading', { name: '为下一步，点一盏灯' }).waitFor();
    const status = await page.evaluate(async () => window.yinduren.keyStatus());
    if (!status.ok || status.data.storage !== 'environment') throw new Error('未确认测试密钥来自环境变量；停止评估。');
    // Count actual model calls; no API headers, image bodies or keys enter reports.
    await app.evaluate(({ net }) => { const original = net.fetch.bind(net); globalThis.__pilotRequests = 0; net.fetch = (...args) => { globalThis.__pilotRequests++; return original(...args); }; });
    if (mock) await app.evaluate(({ net }) => {
      net.fetch = async (_url, init) => {
        globalThis.__pilotRequests++;
        const input = JSON.parse(JSON.parse(init.body).messages[1].content[0].text);
        const content = input.task === 'sekiro_recognition'
          ? { game: 'sekiro', region: 'outskirts', region_evidence: ['合成测试地点'], scene_summary: '合成接口替身，不是真实识别。', visible_evidence: ['合成测试线索'], visible_text: ['赤鬼'], state: 'combat', state_evidence: ['合成交战状态'], candidates: [{ id: 'ogre_outskirts', confidence: 'high', basis: 'name_text', evidence: ['合成名称', '合成地点'] }] }
          : { scene_summary: '合成接口替身，不是真实识别。', visible_evidence: ['合成测试线索'], confidence: 'low', is_stuck: 'uncertain', hint_level: input.requested_level, hint_title: '合成测试提示', hint_text: '仅用于检验评估工具，不能作为攻略或识别结果。', uncertainty_note: '未执行真实推理。', follow_up_question: null };
        return new Response(JSON.stringify({ choices: [{ message: { content: JSON.stringify(content) } }] }));
      };
    });
    for (const entry of selected) {
      const playerContext = `玩家确认游戏：《只狼：影逝二度》。\n${entry.context}`;
      await app.evaluate(({ dialog }, path) => { dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [path] }); }, entry.path);
      const imported = await page.evaluate(async () => window.yinduren.importImages());
      if (!imported.ok || !imported.data.shots[0]) throw new Error(`${entry.id} 无法导入图片`);
      const shotId = imported.data.shots[0].id;
      for (const strategy of ['baseline', 'sekiro']) {
        await page.evaluate(async id => window.yinduren.select(id, 'real'), shotId);
        for (const level of entry.levels) {
          if (requests >= maxRequests) break;
          const start = performance.now();
          const result = await page.evaluate(async input => window.yinduren.analyze(input), { context: playerContext, restart: false, guide: { strategy, ...entry.loadout } });
          requests = await app.evaluate(() => globalThis.__pilotRequests);
          const hint = result.ok ? result.data.hints.at(-1) : null;
          const row = { caseId: entry.id, split, strategy, requestedLevel: level, imageSha256: entry.sha256, context: playerContext, loadout: entry.loadout, elapsedMs: Math.round(performance.now() - start), hint, error: result.ok ? null : result.error, review: { status: 'pending_human_review' } };
          await appendFile(join(output, 'answers.jsonl'), JSON.stringify(row) + '\n'); rows++;
          reviewRows.push({ caseId: entry.id, strategy, requestedLevel: level, identityCorrect: null, adviceSupported: null, sourceTraceable: null, conditionsRespected: null, spoilerViolation: null, majorError: null, testedInGame: false, notes: '' });
          if (!result.ok || (hint?.grounding && hint.grounding.status !== 'matched')) break;
        }
      }
      await page.evaluate(async id => window.yinduren.remove(id), shotId);
      if (requests >= maxRequests) break;
    }
  } finally {
    await app.close();
    await writeFile(join(output, 'review.json'), JSON.stringify({ reviewedBy: '', rows: reviewRows }, null, 2));
    await writeFile(join(output, 'run.json'), JSON.stringify({ runId, mock, realScreenshotRecognition: !mock, manifestSha256: createHash('sha256').update(await readFile(manifestPath)).digest('hex'), split, selected: selected.length, answers: rows, modelRequests: requests, apiRequests: mock ? 0 : requests, maxRequests, inputGameVersion: inspection.manifest.gameVersion, inputPlatform: inspection.manifest.platform, acceptance: 'not_evaluated', note: mock ? '合成接口替身，只检验工具流程，不能用于识别或攻略质量验收。' : '原始回答，未读取gold、未自动判正确；B为视觉识别+结构化知识卡输出，A为模型直接生成，并非单变量消融。' }, null, 2));
  }
  console.log(`已记录${rows}条回答、${mock ? 0 : requests}次真实API请求：${output}\n${mock ? '合成接口替身，仅验证工具；' : ''}尚未人工评分，不代表通过可靠性验收。`);
}

async function reportPilot() {
  const runDir = option('--run-dir', null);
  if (!runDir) throw new Error('report需要 --run-dir 指定一次运行目录');
  const directory = resolve(runDir);
  const meta = JSON.parse((await readFile(join(directory, 'run.json'), 'utf8')).replace(/^\uFEFF/, ''));
  const answers = (await readFile(join(directory, 'answers.jsonl'), 'utf8')).trim().split('\n').filter(Boolean).map(line => JSON.parse(line));
  const reviews = JSON.parse((await readFile(join(directory, 'review.json'), 'utf8')).replace(/^\uFEFF/, ''));
  const fields = ['identityCorrect', 'adviceSupported', 'sourceTraceable', 'conditionsRespected', 'spoilerViolation', 'majorError'];
  const key = row => `${row.caseId}/${row.strategy}/${row.requestedLevel}`;
  const answerIds = new Set(answers.map(key)); const reviewMap = new Map();
  for (const row of reviews.rows) {
    if (!answerIds.has(key(row)) || reviewMap.has(key(row)) || fields.some(field => row[field] !== null && typeof row[field] !== 'boolean')) throw new Error('评分编号、重复项或评分值无效');
    reviewMap.set(key(row), row);
  }
  const groups = [];
  for (const strategy of ['baseline', 'sekiro']) for (const level of [1, 2, 3]) {
    const group = answers.filter(row => row.strategy === strategy && row.requestedLevel === level);
    if (!group.length) continue;
    const judged = group.map(row => reviewMap.get(key(row))).filter(Boolean);
    const scores = Object.fromEntries(fields.map(field => [field, { true: judged.filter(row => row[field] === true).length, false: judged.filter(row => row[field] === false).length, pending: group.length - judged.filter(row => typeof row[field] === 'boolean').length }]));
    const times = group.map(row => row.elapsedMs).sort((a, b) => a - b);
    const middle = Math.floor(times.length / 2);
    groups.push({ strategy, level, answers: group.length, requestFailures: group.filter(row => row.error).length, scores, timingMs: { median: times.length % 2 ? times[middle] : (times[middle - 1] + times[middle]) / 2, max: times.at(-1) } });
  }
  const completed = answers.filter(row => fields.every(field => typeof reviewMap.get(key(row))?.[field] === 'boolean')).length;
  const summary = { mock: meta.mock, status: meta.mock ? 'software_test_only' : completed === answers.length && answers.length ? 'reviewed_sample_only' : 'pending_human_review', reviewedBy: reviews.reviewedBy, completelyReviewed: completed, totalAnswers: answers.length, groups, note: 'true/false为人工评分计数；未评分不算正确。只汇总本次样本，不自动宣布通过全游戏可靠性验收；替身耗时不代表真实推理速度。' };
  await writeFile(join(directory, 'summary.json'), JSON.stringify(summary, null, 2));
  console.log(JSON.stringify(summary, null, 2));
}

try {
  if (command === 'init') await initialize();
  else if (command === 'report') await reportPilot();
  else if (command === 'check' || command === 'run') {
    const inspection = await inspect();
    console.log(JSON.stringify({ ready: inspection.ready.length, pending: inspection.pending.length, gameVersion: inspection.manifest.gameVersion || '待填写', platform: inspection.manifest.platform || '待填写', status: inspection.ready.length ? 'partially_or_fully_ready' : 'awaiting_real_screenshots' }, null, 2));
    if (command === 'run') await runPilot(inspection);
  } else throw new Error('命令：init / check / run / report，可选 --root / --manifest。run会发送真实图片并产生API费用，默认仅开发集、4例、最多12次模型请求；--mock只检验工具。');
} catch (error) {
  console.error(error?.name === 'ZodError' ? '输入清单结构无效；请不要把答案、敌人标签等字段放进inputs.json。' : error.message);
  process.exitCode = 1;
}
