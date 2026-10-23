import { readFile } from 'node:fs/promises';
import { join } from 'node:path';

export async function loadHypotheses(root) {
  return JSON.parse(await readFile(join(root, 'docs/sekiro/fightincowboy-pilot-hypotheses.json'), 'utf8'));
}

export function sourceIndex(row) {
  return Number(row.candidateId.split('-').at(-1));
}

export function hypothesisExclusion(row, config) {
  const source = config.sources.find(item => item.sourceId === row.sourceId);
  if (!source) return null;
  if (source.mediaSha256 !== row.sourceSha256) throw new Error(`预标注源视频哈希不符：${row.sourceId}`);
  return source.exclude[String(sourceIndex(row))] ?? null;
}

export function attachHypotheses(rows, config, points) {
  const byId = new Map(points.map(point => [point.sourcePointId, point]));
  return rows.map(row => {
    const source = config.sources.find(item => item.sourceId === row.sourceId);
    if (!source) return row;
    if (source.mediaSha256 !== row.sourceSha256) throw new Error(`预标注源视频哈希不符：${row.sourceId}`);
    const segment = source.segments.find(item => row.frameTimeSeconds >= item.start && row.frameTimeSeconds < item.end);
    if (!segment) return row;
    const pointRows = [...new Set([...segment.idolIds, ...(segment.mapIds ?? [])])].map(id => {
      const point = byId.get(id);
      if (!point) throw new Error(`预标注引用的互动地图点位不存在：${id}`);
      return { id, name: point.name, category: point.categoryPath, description: point.description, sourceUrl: 'https://gouhuo.qq.com/gamemap/detail?game=sekiro' };
    });
    const index = sourceIndex(row);
    return {
      ...row,
      segmentId: segment.id,
      locationHypothesis: {
        status: 'ai_guess_pending_human', region: segment.region, subregion: segment.subregion,
        idol: segment.idolIds.map(id => byId.get(id).name).join(' / '), confidence: segment.confidence,
        phase: config.phase, evidence: segment.evidence, mapEvidence: pointRows,
        visualAnchors: segment.anchorIndices.map(i => `${row.sourceId}-${String(i).padStart(4, '0')}`),
        scope: '看图预判与连续片段推测；地图实体只作候选关联，未判定当前存活/已取得状态',
        method: config.method, interval: { start: segment.start, end: segment.end },
        timestampPrecision: row.frameKind === 'sample' ? '定时采样的名义时间；原抽帧未保存选择帧的原始PTS，允许约±15秒偏差，位置候选以本帧可见线索为准' : '场景帧原始PTS'
      },
      reviewPriority: source.priorityIndices.includes(index) ? 'priority' : 'routine'
    };
  });
}

// 仅压缩同一片段中间隔不超过1.5秒的场景切换连拍；不是感知去重。
export function collapseTemporalBursts(rows) {
  const kept = [], excluded = [];
  const last = new Map();
  for (const row of rows) {
    const key = `${row.sourceId}:${row.segmentId ?? ''}`;
    const previous = last.get(key);
    if (row.sourceId.startsWith('fightincowboy-') && row.frameKind === 'scene' && previous && row.frameTimeSeconds - previous.frameTimeSeconds <= 1.5) {
      excluded.push({ ...row, reason: 'temporal_scene_burst', representativeId: previous.candidateId });
      continue;
    }
    kept.push(row);
    last.set(key, row);
  }
  return { rows: kept, excluded };
}
