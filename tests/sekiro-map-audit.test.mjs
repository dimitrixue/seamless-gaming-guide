import test from 'node:test';
import assert from 'node:assert/strict';
import { auditMapData, normalizeMapData, parseMapData } from '../scripts/sekiro-map-audit.mjs';

const fixture = {
  types: {
    128: { id: '128', type_name: { ch_cn: '地点' }, children: { 134: { id: '134', type_name: { ch_cn: '鬼佛像' } } } },
    129: { id: '129', type_name: { ch_cn: '敌人' }, children: { 137: { id: '137', type_name: { ch_cn: 'BOSS' } } } }
  },
  points: [
    { id: '1', point_name: { ch_cn: '鬼佛甲' }, point_desc: { ch_cn: '入口' }, latlng: ['-12.5', '30'], level1_id: '128', level2_id: '134', status: '0', point_video_id: '', point_pic_list: '' },
    { id: '2', point_name: { ch_cn: '鬼形部' }, point_desc: { ch_cn: '机关筒' }, latlng: ['5', '9'], level1_id: '129', level2_id: '137', status: '1', point_video_id: 'vid-a', point_pic_list: 'img-a' },
    { id: '3', point_name: { ch_cn: '鬼形部' }, point_desc: { ch_cn: '' }, point_coor: '7,8', level1_id: '129', level2_id: '137', status: '0', point_video_id: 'vid-b', point_pic_list: '' }
  ]
};

test('parses the published map_data JavaScript assignment', () => {
  assert.deepEqual(parseMapData(`var map_data = ${JSON.stringify(fixture)};`), fixture);
  assert.throws(() => parseMapData('window.other = {};'), /没有 map_data/);
});

test('normalizes source ids, nested categories, coordinates and asset references', () => {
  const normalized = normalizeMapData(fixture);
  assert.equal(normalized.points[0].categoryPath, '地点/鬼佛像');
  assert.deepEqual(normalized.points[1].coordinate, { x: 5, y: 9, source: 'gouhuo-map' });
  assert.equal(normalized.points[1].assets.videoId, 'vid-a');
  assert.equal(normalized.points[0].sourceStatus, '0');
});

test('audit retains raw status meanings and selects battle and non-combat review cases', () => {
  const normalized = normalizeMapData(fixture);
  const report = auditMapData(fixture, normalized, 'https://example.test/map.js', 'abc');
  assert.equal(report.totals.points, 3);
  assert.deepEqual(report.rawStatusCounts, { '0': 2, '1': 1 });
  assert.equal(report.assetCoverage.videoIdsByCategory['敌人/BOSS'], 2);
  assert.equal(report.quality.statusMeaning, 'unverified; raw source values retained');
  assert.deepEqual(report.firstReviewBatch.battleVideos.map(point => point.name), ['鬼形部', '鬼形部']);
  assert.deepEqual(report.firstReviewBatch.nonCombatFireNodes.map(point => point.name), ['鬼佛甲']);
});
