import { readFile, writeFile, mkdir, stat } from 'node:fs/promises';
import { resolve, dirname, join, relative, isAbsolute } from 'node:path';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { cards, sources, crossReferences, encounters, PACK_VERSION } from '../src/main/knowledge/sekiro.ts';

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
function option(name, fallback) {
  const index = args.indexOf(name);
  if (index < 0) return fallback;
  if (!args[index + 1] || args[index + 1].startsWith('--')) throw new Error(`${name} 缺少参数`);
  return args[index + 1];
}

export function parseJsonl(text, label) {
  return text.split(/\r?\n/).filter(line => line.trim()).map((line, index) => {
    try { return JSON.parse(line); }
    catch { throw new Error(`${label} 第${index + 1}行不是有效JSON`); }
  });
}

export function buildCatalog(auditRows) {
  const auditByUrl = new Map(auditRows.map(row => [row.url, row]));
  const auditedSources = sources.map(source => {
    const audit = auditByUrl.get(source.url);
    if (!audit || audit.httpStatus !== 200 || !/^[A-F0-9]{64}$/i.test(audit.responseTextSha256 ?? '')) {
      throw new Error(`来源缺少有效审计记录：${source.id}`);
    }
    return { ...source, checkedAt: audit.checkedAt, revisionUrl: audit.revisionUrl ?? null, responseTextSha256: audit.responseTextSha256, sections: audit.sections, review: audit.review };
  });
  const sourceIds = new Set(auditedSources.map(source => source.id));
  const knowledgeCards = cards.map(card => {
    if (!sourceIds.has(card.sourceId)) throw new Error(`知识卡引用了未知来源：${card.id}`);
    const supportingSources = crossReferences[card.id] ?? [];
    for (const ref of supportingSources) if (!sourceIds.has(ref.sourceId)) throw new Error(`交叉来源不存在：${card.id}/${ref.sourceId}`);
    return {
      id: card.id,
      encounterId: card.encounter,
      encounter: encounters[card.encounter].name,
      title: card.title,
      levelSummaries: card.levels,
      primarySourceId: card.sourceId,
      sourceSection: card.section,
      supportingSources,
      requiredTool: card.requiredTool ?? null,
      reviewStatus: card.reviewStatus,
      gameVersion: card.gameVersion,
      checkedAt: card.checkedAt
    };
  });
  return { schemaVersion: 1, game: 'sekiro', packVersion: PACK_VERSION, sources: auditedSources, cards: knowledgeCards };
}

export function buildFrameQueue(source, frames, transcript, catalog) {
  const transcriptByTime = transcript;
  return frames.map((frame, index) => {
    const localCues = Array.isArray(frame.subtitles) && frame.subtitles.length
      ? frame.subtitles
      : transcriptByTime.filter(cue => cue.end >= frame.timeSeconds - 12 && cue.start <= frame.timeSeconds + 12);
    const uniqueCues = [...new Map(localCues.map(cue => [`${cue.start}:${cue.end}:${cue.text}`, cue])).values()];
    return {
      schemaVersion: 1,
      frameId: `${source.id}-${String(index + 1).padStart(5, '0')}`,
      sourceId: source.id,
      videoUrl: source.webpageUrl,
      videoTitle: source.title,
      videoSha256: source.mediaSha256,
      timeSeconds: frame.timeSeconds,
      timecode: frame.timecode,
      frameKind: frame.kind,
      framePath: frame.file,
      frameSha256: frame.sha256,
      subtitleContext: uniqueCues,
      knowledgeCatalog: 'catalog.json',
      candidateKnowledgeCardIds: catalog.cards.map(card => card.id),
      task: '分析该时间点的画面与字幕。只把画面确实支持的内容作为游戏、区域、遭遇和状态事实；ASR字幕只是可能有误的线索。知识卡是攻略候选，不证明当前进度。建议逐条返回所用知识卡ID和来源ID；无法确认时请求补充信息。',
      expectedOutput: {
        game: 'sekiro|other|uncertain',
        region: '区域文字或unknown',
        encounterId: '知识包遭遇ID或null',
        state: 'combat|exploration|aftermath|unknown',
        visualObservations: ['仅画面可见事实'],
        subtitleAssessment: [{ cueText: '原字幕', reliability: 'supports|uncertain|contradicts|irrelevant' }],
        applicableCardIds: ['知识包中的卡片ID'],
        adviceClaims: [{ text: '简短建议', cardIds: ['依据卡片ID'], sourceIds: ['依据来源ID'], conditions: ['适用条件'] }],
        conflicts: ['画面、字幕或来源之间的冲突'],
        needsMoreContext: true
      },
      status: 'awaiting_multimodal_review'
    };
  });
}

async function main() {
  const mediaDir = resolve(option('--media-dir', ''));
  if (!option('--media-dir', '')) throw new Error('请提供 --media-dir 指向 media:ingest 成功产物目录');
  const outDir = resolve(option('--out', join(mediaDir, 'ai-knowledge-linkage')));
  const limit = Number(option('--limit', '0'));
  if (!Number.isInteger(limit) || limit < 0) throw new Error('--limit 必须是非负整数');
  const [sourceText, ingestText, framesText, transcriptText, auditText] = await Promise.all([
    readFile(join(mediaDir, 'source.json'), 'utf8'),
    readFile(join(mediaDir, 'ingest.json'), 'utf8'),
    readFile(join(mediaDir, 'frames.jsonl'), 'utf8'),
    readFile(join(mediaDir, 'transcript.jsonl'), 'utf8'),
    readFile(join(projectRoot, 'docs/sekiro/source-audit.json'), 'utf8')
  ]);
  const source = JSON.parse(sourceText);
  const ingest = JSON.parse(ingestText);
  if (ingest.status !== 'media_ingest_complete_ai_review_pending' || ingest.sourceId !== source.id || ingest.sourceSha256 !== source.mediaSha256) throw new Error('素材导入状态或视频哈希不匹配');
  const auditRows = JSON.parse(auditText);
  const catalog = buildCatalog(auditRows);
  const allFrames = parseJsonl(framesText, 'frames.jsonl');
  const transcript = parseJsonl(transcriptText, 'transcript.jsonl');
  const frames = limit ? allFrames.slice(0, limit) : allFrames;
  if (!frames.length) throw new Error('没有可供处理的抽帧');
  for (const frame of frames) {
    if (!Number.isFinite(frame.timeSeconds) || !/^[a-f0-9]{64}$/i.test(frame.sha256 ?? '') || !frame.file) throw new Error('抽帧缺少时间码、路径或有效 SHA-256');
  }
  await mkdir(outDir, { recursive: false });
  const queue = buildFrameQueue(source, frames, transcript, catalog);
  for (const frame of frames) {
    const framePath = resolve(mediaDir, frame.file);
    const frameRelative = relative(mediaDir, framePath);
    if (!frameRelative || frameRelative.startsWith('..') || isAbsolute(frameRelative)) throw new Error(`抽帧路径越出素材目录：${frame.file}`);
    const [image, info] = await Promise.all([readFile(framePath), stat(framePath)]);
    if (!info.isFile() || !info.size || createHash('sha256').update(image).digest('hex') !== frame.sha256.toLowerCase()) throw new Error(`抽帧文件缺失或哈希不匹配：${frame.file}`);
  }
  const catalogText = JSON.stringify(catalog, null, 2);
  await writeFile(join(outDir, 'catalog.json'), catalogText, { flag: 'wx' });
  await writeFile(join(outDir, 'frame-queue.jsonl'), queue.map(row => JSON.stringify(row)).join('\n') + '\n', { flag: 'wx' });
  const run = {
    pipelineVersion: 1,
    sourceId: source.id,
    sourceSha256: source.mediaSha256,
    mediaRootRelative: relative(outDir, mediaDir),
    catalogSha256: createHash('sha256').update(catalogText).digest('hex'),
    packVersion: catalog.packVersion,
    sourceCount: catalog.sources.length,
    cardCount: catalog.cards.length,
    frameCount: queue.length,
    inputFrameCount: allFrames.length,
    transcriptCueCount: transcript.length,
    status: 'awaiting_multimodal_review',
    note: '本阶段只连接带出处的攻略候选与实况帧/字幕；未调用模型、未判定实际关卡、未晋升为已验证建议。'
  };
  await writeFile(join(outDir, 'run.json'), JSON.stringify(run, null, 2), { flag: 'wx' });
  console.log(`已建立 ${outDir}：${queue.length} 帧、${catalog.cards.length} 张知识卡、${catalog.sources.length} 个经审计来源；等待多模态核验。`);
}

if (process.argv[1] && isAbsolute(process.argv[1]) && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => { console.error(error.message); process.exitCode = 1; });
}
