import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { dirname, join, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { buildReviewHtml } from './sekiro-review-ui.mjs';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const auditRoot = join(root, '.local', 'sekiro-map-audit');
const reviewDir = join(auditRoot, 'pilot-review');
const candidatesPath = join(reviewDir, 'candidate-frames.jsonl');
const mapPath = join(auditRoot, 'normalized-points.jsonl');
const evidencePath = join(auditRoot, 'external-evidence.json');

const encounters = [
  {
    name: '鬼形部', aliases: ['鬼形部', '鬼刑部', '鬼庭形部雅孝', '鬼庭刑部雅孝', '鬼星部', '鬼心部'],
    mapId: '3778', guideId: 'GYO-LOCATION', guideSource: 'gs-gyoubu', externalIds: ['bwiki-gyoubu', 'gamersky-gyoubu'],
    location: '苇名城城邑 · 正门附近的骑马战场', mapLocationId: '3780',
    clues: ['骑马', '正门', '城门', '战场', 'BOSS', 'Boss']
  },
  {
    name: '赤鬼（城邑外围）', aliases: ['赤鬼', '吃鬼', '赤贵'], mapIds: ['3706', '3804'],
    guideId: 'OGR-LOCATION', guideSource: 'gs-ogre', externalIds: [],
    location: '苇名城城邑外围 · 赤鬼遭遇候选', mapLocationId: '3695', clues: ['阶梯', '外围', '城邑']
  },
  {
    name: '火牛', aliases: ['火牛', '火牛战'], mapId: '3781', guideId: null, guideSource: null,
    externalIds: [], location: '苇名城城邑 · 火牛遭遇候选', mapLocationId: '3780', clues: ['牛', '城门']
  }
];

const guideEvidence = {
  'GYO-LOCATION': { title: '本地攻略卡：城门前骑马遭遇', url: 'https://sekiroshadowsdietwice.wiki.fextralife.com/Gyoubu+Oniwa', claim: '先核对城门前大场地、骑马敌人与名称线索；把这一场遭遇和普通骑兵区分。' },
  'OGR-LOCATION': { title: '本地攻略卡：城邑赤鬼的范围', url: 'https://sekiroshadowsdietwice.wiki.fextralife.com/Chained+Ogre', claim: '城邑虎口阶梯附近；其他地点也有赤鬼，不能把多个遭遇混用。' }
};

function jsonl(text) {
  return text.trim().split(/\r?\n/).filter(Boolean).map(line => JSON.parse(line));
}

function normalized(value) {
  return String(value ?? '').normalize('NFKC').replace(/[\s·：:，,。！？!?、“”‘’「」《》【】\[\]()（）]/g, '').toLowerCase();
}

function overlappingMentions(row, encounter) {
  const context = row.context ?? [];
  const matches = [];
  for (const cue of context) {
    const text = normalized(cue.text);
    const alias = encounter.aliases.find(value => text.includes(normalized(value)));
    if (alias) matches.push({ ...cue, alias, match: 'alias' });
  }
  return matches;
}

function pointEvidence(point) {
  return {
    id: point.sourcePointId,
    name: point.name,
    category: point.categoryPath,
    description: point.description ?? null,
    coordinates: point.coordinate,
    sourceUrl: 'https://gouhuo.qq.com/gamemap/detail?game=sekiro'
  };
}

function rankCandidate(row, encounter, points, mentions, external) {
  const targetPoint = points.find(point => point.sourcePointId === encounter.mapId);
  const locationPoint = points.find(point => point.sourcePointId === encounter.mapLocationId);
  const guide = encounter.guideId ? guideEvidence[encounter.guideId] : null;
  const externalRows = external.pages.filter(item => encounter.externalIds.includes(item.id));
  const mapBound = row.sourceId === 'gouhuo-gyoubu' && encounter.mapId === row.mapPointId;
  const strongMention = mentions.length > 0;
  if (!mapBound && !strongMention) return null;

  const evidence = [];
  let confidence;
  let scope;
  if (mapBound) {
    confidence = 0.76;
    scope = '关联视频目标候选；不是逐帧视觉确认';
    evidence.push({ type: 'interactive_map_video_binding', source: '篝火互动地图', point: pointEvidence(targetPoint), videoId: targetPoint.assets.videoId, supports: '该视频被地图点位3778关联为鬼形部素材' });
  }
  if (strongMention) {
    confidence = Math.max(confidence ?? 0, mentions.length >= 2 ? 0.78 : 0.70);
    scope = mapBound ? scope : '解说时间邻域候选；画面与旁白可能不同步';
    evidence.push({ type: 'timestamped_transcript_alias', source: row.sourceLabel, matches: mentions.map(({ start, end, text, alias }) => ({ start, end, text, matchedAlias: alias })) });
    for (const id of encounter.mapIds ?? (encounter.mapId ? [encounter.mapId] : [])) {
      const point = points.find(item => item.sourcePointId === id);
      if (point) evidence.push({ type: 'interactive_map_entity', source: '篝火互动地图', point: pointEvidence(point), supports: '名称/类别与转写命中对象相符；点位关系不证明当前帧已显示该对象' });
    }
  }
  if (locationPoint && targetPoint) {
    const distance = Math.hypot(targetPoint.coordinate.x - locationPoint.coordinate.x, targetPoint.coordinate.y - locationPoint.coordinate.y);
    evidence.push({ type: 'interactive_map_spatial_neighbor', source: '篝火互动地图', point: pointEvidence(locationPoint), distanceInMapCoordinates: Number(distance.toFixed(2)), supports: '地图坐标邻近候选；地图坐标比例未经校准，不能解读为游戏内距离' });
  }
  if (guide) evidence.push({ type: 'guide_card', source: guide.title, sourceId: encounter.guideId, sourceUrl: guide.url, claim: guide.claim });
  for (const page of externalRows) evidence.push({ type: 'live_web_page', source: page.title, sourceId: page.id, sourceUrl: page.url, excerpt: page.excerpt, supports: page.supports, checkedAt: page.checkedAt });

  const aliasesMentioned = [...new Set(mentions.map(mention => mention.alias))];
  return {
    entity: encounter.name,
    entityKind: 'enemy_or_boss',
    location: encounter.location,
    mapPointIds: [...(encounter.mapIds ?? []), ...(encounter.mapId ? [encounter.mapId] : [])],
    mapLocationCandidateId: encounter.mapLocationId,
    confidence: Number(confidence.toFixed(2)),
    confidenceLabel: confidence >= 0.78 ? '中高（仍待裁决）' : '中（仍待裁决）',
    scope,
    matchedAliases: aliasesMentioned,
    evidence
  };
}

function addNeighborIdols(points) {
  const byId = new Map(points.map(point => [point.sourcePointId, point]));
  for (const encounter of encounters) {
    const point = byId.get(encounter.mapId);
    if (!point) continue;
    encounter.mapLocationId = points.filter(item => item.categoryPath === '地点/鬼佛像')
      .map(item => ({ item, distance: Math.hypot(item.coordinate.x - point.coordinate.x, item.coordinate.y - point.coordinate.y) }))
      .sort((a, b) => a.distance - b.distance)[0]?.item.sourcePointId ?? encounter.mapLocationId;
  }
}

function makePredictions(row, points, external) {
  const possible = encounters.map(encounter => rankCandidate(row, encounter, points, overlappingMentions(row, encounter), external)).filter(Boolean);
  possible.sort((a, b) => b.confidence - a.confidence || a.entity.localeCompare(b.entity, 'zh-CN'));
  const top = possible.slice(0, 3);
  const sourceHint = row.sourceId === 'gouhuo-gyoubu'
    ? '该素材在互动地图中绑定鬼形部点位；视频中具体画面仍需人眼核对。'
    : top.length
      ? '候选由当前帧附近的时间戳解说命中地图实体/攻略线索得到；讲解对象可能先于或晚于画面。'
      : '当前时间邻域没有足够的地点/对象线索，保留未知。';
  return {
    status: top.length ? 'model_prelabel_pending_human_adjudication' : 'unknown_insufficient_evidence',
    topCandidates: top,
    unknownAllowed: true,
    sourceHint,
    evidenceQuality: {
      interactiveMap: top.some(candidate => candidate.evidence.some(item => item.type.startsWith('interactive_map'))),
      localGuide: top.some(candidate => candidate.evidence.some(item => item.type === 'guide_card')),
      liveWeb: top.some(candidate => candidate.evidence.some(item => item.type === 'live_web_page')),
      transcript: top.some(candidate => candidate.evidence.some(item => item.type === 'timestamped_transcript_alias'))
    }
  };
}

async function main() {
  const [rawRows, rawPoints, external] = await Promise.all([
    readFile(candidatesPath, 'utf8').then(jsonl),
    readFile(mapPath, 'utf8').then(jsonl),
    readFile(evidencePath, 'utf8').then(JSON.parse)
  ]);
  addNeighborIdols(rawPoints);
  const rows = rawRows.map(row => ({ ...row, prediction: makePredictions(row, rawPoints, external) }));
  await writeFile(candidatesPath, rows.map(row => JSON.stringify(row)).join('\n') + '\n');
  const digest = createHash('sha256').update(rows.map(row => `${row.candidateId}:${row.frameSha256}:${JSON.stringify(row.prediction)}:${JSON.stringify(row.locationHypothesis)}`).join('\n')).digest('hex');
  const htmlPath = join(reviewDir, 'index.html');
  await writeFile(htmlPath, buildReviewHtml(rows, digest));
  const summary = {
    schemaVersion: 1,
    status: 'predictions_pending_human_adjudication',
    generatedAt: new Date().toISOString(),
    digest,
    inputCandidates: rows.length,
    withPredictions: rows.filter(row => row.prediction.topCandidates.length || row.locationHypothesis).length,
    withLocationGuesses: rows.filter(row => row.locationHypothesis).length,
    withObjectCandidates: rows.filter(row => row.prediction.topCandidates.length).length,
    proposedSegments: new Set(rows.filter(row => row.segmentId).map(row => row.segmentId)).size,
    unknown: rows.filter(row => !row.prediction.topCandidates.length && !row.locationHypothesis).length,
    bySource: Object.fromEntries([...new Set(rows.map(row => row.sourceId))].map(sourceId => [sourceId, {
      candidates: rows.filter(row => row.sourceId === sourceId).length,
      withPredictions: rows.filter(row => row.sourceId === sourceId && (row.prediction.topCandidates.length || row.locationHypothesis)).length,
      locationGuesses: rows.filter(row => row.sourceId === sourceId && row.locationHypothesis).length
    }])),
    evidenceSources: external.pages.map(({ id, title, url, checkedAt, httpStatus }) => ({ id, title, url, checkedAt, httpStatus })),
    searchQuality: external.search.map(({ engine, query, status }) => ({ engine, query, status })),
    note: '置信度表示这些来源对候选对象/路线关联的支持程度，不是校准后的视觉识别概率；人工裁决前不得作为已确认标签或运行时定位结果。'
  };
  await writeFile(join(reviewDir, 'prelabel-report.json'), JSON.stringify(summary, null, 2) + '\n');
  const reviewSetPath = join(reviewDir, 'review-set.json');
  const reviewSet = JSON.parse(await readFile(reviewSetPath, 'utf8'));
  reviewSet.status = summary.status;
  reviewSet.digest = digest;
  reviewSet.prelabel = { digest, withPredictions: summary.withPredictions, unknown: summary.unknown, report: 'prelabel-report.json', evidenceFile: 'external-evidence.json' };
  await writeFile(reviewSetPath, JSON.stringify(reviewSet, null, 2) + '\n');
  console.log(JSON.stringify(summary, null, 2));
}

main().catch(error => { console.error(error.stack ?? error.message); process.exitCode = 1; });
