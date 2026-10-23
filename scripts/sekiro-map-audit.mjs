import { createHash } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const DEFAULT_MAP_URL = 'https://mcdn.gtimg.com/gouhuo/map/data/sekiro_1561620524.js';

function parseOptions(args) {
  const options = { out: '.local/sekiro-map-audit' };
  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--url' && args[i + 1]) options.url = args[++i];
    else if (args[i] === '--out' && args[i + 1]) options.out = args[++i];
    else if (args[i] === '--input' && args[i + 1]) options.input = args[++i];
    else throw new Error(`未知或缺少参数：${args[i]}`);
  }
  return options;
}

export function parseMapData(source) {
  const marker = 'var map_data = ';
  const start = source.indexOf(marker);
  if (start < 0) throw new Error('地图数据脚本中没有 map_data 赋值');
  const json = source.slice(start + marker.length).trim().replace(/;\s*$/, '');
  const data = JSON.parse(json);
  if (!data || !data.types || !Array.isArray(data.points)) throw new Error('地图数据缺少 types 或 points');
  return data;
}

export function normalizeMapData(data) {
  const categories = new Map();
  for (const parent of Object.values(data.types)) {
    const parentName = parent.type_name?.ch_cn || '未分类';
    categories.set(String(parent.id), { parent: parentName, label: parentName });
    for (const child of Object.values(parent.children ?? {})) {
      categories.set(String(child.id), { parent: parentName, label: child.type_name?.ch_cn || '未分类' });
    }
  }

  const points = data.points.map(point => {
    const parent = categories.get(String(point.level1_id));
    const child = categories.get(String(point.level2_id));
    const [x, y] = (point.latlng ?? point.point_coor?.split(',') ?? []).map(value => {
      const number = Number(value);
      return Number.isFinite(number) ? number : null;
    });
    return {
      source: 'gouhuo-sekiro',
      sourcePointId: String(point.id),
      name: point.point_name?.ch_cn?.trim() || null,
      description: point.point_desc?.ch_cn?.trim() || null,
      category: parent?.parent ?? 'unknown',
      subcategory: child?.label ?? 'unknown',
      categoryPath: parent ? (child && child.label !== parent.parent ? `${parent.parent}/${child.label}` : parent.parent) : 'unknown',
      coordinate: { x, y, source: 'gouhuo-map' },
      sourceStatus: String(point.status ?? ''),
      assets: {
        image: point.point_pic_list || null,
        icon: point.point_pic_icon || null,
        strategyId: point.point_strategy_id || null,
        videoId: point.point_video_id || null,
        articleId: point.point_article_id || null
      },
      sourceCategoryIds: { level1: String(point.level1_id ?? ''), level2: String(point.level2_id ?? '') },
      language: point.all_lang ?? null,
      lastModified: point.last_modify_time || null
    };
  });
  return { points, categories };
}

export function auditMapData(data, normalized, sourceUrl, sha256) {
  const countBy = (selector, rows = normalized.points) => Object.fromEntries([...rows.reduce((counts, point) => {
    const key = selector(point);
    counts.set(key, (counts.get(key) ?? 0) + 1);
    return counts;
  }, new Map())].sort(([a], [b]) => a.localeCompare(b, 'zh-CN')));
  const points = normalized.points;
  const withVideo = points.filter(point => point.assets.videoId);
  const withImage = points.filter(point => point.assets.image);
  const missingName = points.filter(point => !point.name);
  const missingCoordinate = points.filter(point => point.coordinate.x === null || point.coordinate.y === null);
  const duplicateNames = Object.entries(countBy(point => point.name || '(空名称)')).filter(([, count]) => count > 1);
  const statuses = countBy(point => point.sourceStatus || '(空)');
  const statusOne = points.filter(point => point.sourceStatus === '1');
  const statusZero = points.filter(point => point.sourceStatus === '0');
  const videoEnemyCandidates = withVideo.filter(point => ['精英怪', 'BOSS'].includes(point.subcategory));
  const nonCombatFireCandidates = points.filter(point => point.subcategory === '鬼佛像' && !point.assets.videoId);
  return {
    source: { url: sourceUrl, sha256, retrievedAt: new Date().toISOString(), rawSchemaKeys: Object.keys(data).sort() },
    totals: { points: points.length, categories: normalized.categories.size, withVideo: withVideo.length, withImage: withImage.length },
    categoryCounts: countBy(point => point.categoryPath),
    rawStatusCounts: statuses,
    quality: {
      missingName: missingName.map(point => point.sourcePointId),
      missingCoordinate: missingCoordinate.map(point => point.sourcePointId),
      duplicateNames,
      statusOneCount: statusOne.length,
      statusZeroCount: statusZero.length,
      statusMeaning: 'unverified; raw source values retained'
    },
    assetCoverage: {
      pointVideoIds: withVideo.length,
      pointImages: withImage.length,
      pointStrategyIds: points.filter(point => point.assets.strategyId).length,
      pointArticleIds: points.filter(point => point.assets.articleId).length,
      videoIdsByCategory: countBy(point => point.categoryPath, withVideo)
    },
    firstReviewBatch: {
      battleVideos: videoEnemyCandidates
        .filter(point => /鬼形部|赤鬼/.test(point.name ?? ''))
        .map(point => ({ sourcePointId: point.sourcePointId, name: point.name, categoryPath: point.categoryPath, videoId: point.assets.videoId, sourceStatus: point.sourceStatus })),
      nonCombatFireNodes: nonCombatFireCandidates
        .slice(0, 8)
        .map(point => ({ sourcePointId: point.sourcePointId, name: point.name, description: point.description, coordinate: point.coordinate, sourceStatus: point.sourceStatus }))
    },
    caveats: [
      'Source status values are preserved but not interpreted.',
      'Video IDs are references only; media URLs and download terms are not verified.',
      'Source marker coordinates are not connected to a Sekiro progress graph yet.'
    ]
  };
}

async function main() {
  const options = parseOptions(process.argv.slice(2));
  const sourceUrl = options.url ?? DEFAULT_MAP_URL;
  let source;
  if (options.input) source = await readFile(resolve(options.input), 'utf8');
  else {
    const response = await fetch(sourceUrl, { headers: { 'user-agent': 'Yinduren-Sekiro-Map-Audit/1.0' } });
    if (!response.ok) throw new Error(`地图源请求失败：HTTP ${response.status}`);
    source = await response.text();
  }
  const data = parseMapData(source);
  const normalized = normalizeMapData(data);
  const sha256 = createHash('sha256').update(source).digest('hex');
  const report = auditMapData(data, normalized, sourceUrl, sha256);
  const output = resolve(options.out);
  await mkdir(output, { recursive: true });
  await Promise.all([
    writeFile(resolve(output, 'raw-map-data.js'), source, { flag: 'wx' }).catch(error => {
      if (error.code !== 'EEXIST') throw error;
      return writeFile(resolve(output, 'raw-map-data.js'), source);
    }),
    writeFile(resolve(output, 'normalized-points.jsonl'), normalized.points.map(point => JSON.stringify(point)).join('\n') + '\n'),
    writeFile(resolve(output, 'audit.json'), JSON.stringify(report, null, 2) + '\n')
  ]);
  console.log(JSON.stringify({ output, totals: report.totals, categoryCounts: report.categoryCounts, quality: report.quality, firstReviewBatch: report.firstReviewBatch }, null, 2));
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => { console.error(error.message); process.exitCode = 1; });
}
