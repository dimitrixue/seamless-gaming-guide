import { createHash } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { dirname, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { buildReviewHtml } from './sekiro-review-ui.mjs';
import { loadHypotheses, attachHypotheses, hypothesisExclusion, collapseTemporalBursts } from './sekiro-review-hypotheses.mjs';

const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const auditRoot = join(repoRoot, '.local', 'sekiro-map-audit');
const outputDir = join(auditRoot, 'pilot-review');
const sources = [
  { id: 'laodai-03', label: '老戴流程第 03 集', dir: join(repoRoot, '.local', 'game-media', 'sekiro-laodai-03'), frameManifest: 'frames.jsonl', transcript: 'transcript.jsonl', knownObjects: ['武士大将', '鬼形部战场'], excludedFiles: { 'frames/sample/sample-000001.jpg': 'menu_screen_not_world_scene' } },
  { id: 'laodai-mapnav', label: '老戴地图导航仪', dir: join(repoRoot, '.local', 'game-media', 'sekiro-laodai-mapnav-pilot'), frameManifest: 'frames.jsonl', transcript: 'transcript.jsonl', knownObjects: [] },
  { id: 'gouhuo-gyoubu', label: '篝火鬼形部关联视频', dir: join(auditRoot, 'media', '3778-鬼形部'), frameManifest: null, transcript: 'transcript.asr.json', knownObjects: ['鬼形部'], mapPointId: '3778', excludeAll: 'boss_only_source_excluded_from_world_scene_coverage' },
  { id: 'fightincowboy-06', label: 'FightinCowboy 06 · 主城/地牢', dir: join(auditRoot, 'english-walkthroughs', 'fightincowboy_part06_ashina_castle_v2'), frameManifest: 'frames.jsonl', transcript: 'transcript.jsonl', knownObjects: [] },
  { id: 'fightincowboy-07', label: 'FightinCowboy 07 · 遗冢/贮水城区', dir: join(auditRoot, 'english-walkthroughs', 'fightincowboy_part07_old_grave'), frameManifest: 'frames.jsonl', transcript: 'transcript.jsonl', knownObjects: [] }
];

function parseJsonl(text) {
  return text.trim().split(/\r?\n/).filter(Boolean).map(line => JSON.parse(line));
}

function sha(text) {
  return createHash('sha256').update(text).digest('hex');
}

function cueWindow(cues, time, radius = 12) {
  return cues.filter(cue => cue.end >= time - radius && cue.start <= time + radius)
    .map(({ start, end, text }) => ({ start, end, text }));
}

function localUrl(fromDir, absolutePath) {
  return relative(fromDir, absolutePath).split(sep).join('/');
}

async function loadSource(source) {
  let sourceInfo;
  try {
    sourceInfo = JSON.parse(await readFile(join(source.dir, 'source.json'), 'utf8'));
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    sourceInfo = JSON.parse(await readFile(join(source.dir, 'manifest.json'), 'utf8'));
  }
  let cues;
  if (source.transcript.endsWith('.json')) {
    const transcript = JSON.parse(await readFile(join(source.dir, source.transcript), 'utf8'));
    cues = transcript.segments ?? [];
  } else {
    cues = parseJsonl(await readFile(join(source.dir, source.transcript), 'utf8'));
  }

  let frames;
  if (source.frameManifest) {
    frames = parseJsonl(await readFile(join(source.dir, source.frameManifest), 'utf8'));
      frames = frames.filter(frame => frame.kind === 'sample' || frame.kind === 'scene');
  } else {
    const manifest = JSON.parse(await readFile(join(source.dir, 'manifest.json'), 'utf8'));
    frames = manifest.samples.map(frame => ({ ...frame, kind: 'sample' }));
  }

  const mediaSha = sourceInfo.mediaSha256 ?? sourceInfo.source?.sha256 ?? null;
  const rows = [];
  const excluded = [];
  for (const [index, frame] of frames.entries()) {
    const framePath = resolve(source.dir, frame.file);
    const seconds = frame.timeSeconds;
    const candidateId = `${source.id}-${String(index + 1).padStart(4, '0')}`;
    const exclusionReason = source.excludeAll ?? source.excludedFiles?.[frame.file];
    if (exclusionReason) {
      excluded.push({ candidateId, sourceId: source.id, sourceLabel: source.label, frameTimeSeconds: seconds, frameTimecode: frame.timecode ?? new Date(seconds * 1000).toISOString().slice(11, 19), frameUrl: localUrl(outputDir, framePath), reason: exclusionReason });
      continue;
    }
    rows.push({
      candidateId,
      sourceId: source.id,
      sourceLabel: source.label,
      sourceTitle: sourceInfo.title ?? source.label,
      sourceUrl: sourceInfo.webpageUrl ?? sourceInfo.source?.page ?? null,
      sourceSha256: mediaSha,
      mapPointId: source.mapPointId ?? null,
      frameKind: frame.kind,
      frameTimeSeconds: seconds,
      frameTimecode: frame.timecode ?? new Date(seconds * 1000).toISOString().slice(11, 19),
      frameSha256: frame.sha256,
      frameUrl: localUrl(outputDir, framePath),
      context: cueWindow(cues, seconds),
      candidateLabels: { region: null, idol: null, object: null },
      suggestedObjects: source.knownObjects,
      rightsStatus: 'needs_review',
      review: { status: 'pending', region: '', idol: '', visibleObjects: '', nearbyMapCandidates: '', notes: '' }
    });
  }
  return { rows, excluded };
}

async function main() {
  const [loaded, config, points] = await Promise.all([
    Promise.all(sources.map(loadSource)), loadHypotheses(repoRoot),
    readFile(join(auditRoot, 'normalized-points.jsonl'), 'utf8').then(parseJsonl)
  ]);
  const nested = attachHypotheses(loaded.flatMap(source => source.rows), config, points);
  const excluded = loaded.flatMap(source => source.excluded);
  const seen = new Set();
  const unique = nested.filter(row => {
    const reason = hypothesisExclusion(row, config);
    if (reason) { excluded.push({ ...row, reason: 'visual_triage: ' + reason }); return false; }
    if (row.frameSha256 && seen.has(row.frameSha256)) return false;
    if (row.frameSha256) seen.add(row.frameSha256);
    return true;
  });
  const collapsed = collapseTemporalBursts(unique);
  const rows = collapsed.rows;
  excluded.push(...collapsed.excluded);
  const digest = sha(rows.map(row => `${row.candidateId}:${row.frameSha256}:${row.sourceSha256}`).join('\n'));
  await mkdir(outputDir, { recursive: true });
  await writeFile(join(outputDir, 'candidate-frames.jsonl'), rows.map(row => JSON.stringify(row)).join('\n') + '\n');
  await writeFile(join(outputDir, 'excluded-frames.jsonl'), excluded.map(row => JSON.stringify(row)).join('\n') + '\n');
  await writeFile(join(outputDir, 'index.html'), buildReviewHtml(rows, digest));
  const report = {
    schemaVersion: 1,
    status: 'candidate_review_pending',
    generatedAt: new Date().toISOString(),
    digest,
    candidates: rows.length,
    uniqueFrameHashes: new Set(rows.map(row => row.frameSha256)).size,
    locationGuesses: rows.filter(row => row.locationHypothesis).length,
    proposedSegments: new Set(rows.filter(row => row.segmentId).map(row => row.segmentId)).size,
    excludedFrames: excluded.length,
    excludedByReason: Object.fromEntries([...new Set(excluded.map(row => row.reason))].map(reason => [reason, excluded.filter(row => row.reason === reason).length])),
    sources: sources.map(source => ({ id: source.id, label: source.label, directory: relative(repoRoot, source.dir).split(sep).join('/'), candidates: rows.filter(row => row.sourceId === source.id).length, excluded: excluded.filter(row => row.sourceId === source.id).length })),
    permissionStatus: 'needs_review',
    note: '所有位置和对象均待人工核对；菜单和纯 Boss 战来源不计入地图场景覆盖。排除记录保留在 excluded-frames.jsonl，源帧未删除。字幕、地图点位绑定和标题只能提供弱候选证据，不证明当前画面位置、玩家进度或已取得状态。'
  };
  await writeFile(join(outputDir, 'review-set.json'), JSON.stringify(report, null, 2) + '\n');
  console.log(JSON.stringify({ output: outputDir, candidates: rows.length, locationGuesses: report.locationGuesses, proposedSegments: report.proposedSegments, excludedFrames: excluded.length, sources: report.sources }, null, 2));
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
