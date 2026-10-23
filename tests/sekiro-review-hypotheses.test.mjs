import { test } from 'node:test';
import assert from 'node:assert/strict';
import { attachHypotheses, hypothesisExclusion, collapseTemporalBursts } from '../scripts/sekiro-review-hypotheses.mjs';
import { buildReviewHtml } from '../scripts/sekiro-review-ui.mjs';
import vm from 'node:vm';

const config = { method: 'test', phase: { timePhase: 'unknown' }, sources: [{ sourceId: 'fightincowboy-06', mediaSha256: 'source', exclude: { '3': 'menu' }, priorityIndices: [1], segments: [
  { id: 'a', start: 0, end: 10, region: '主城', subregion: '城门', idolIds: ['1'], confidence: 'medium', evidence: '图像', anchorIndices: [1] },
  { id: 'b', start: 10, end: 20, region: '寺院', subregion: '庭院', idolIds: ['2'], confidence: 'high', evidence: '传送后图像', anchorIndices: [2] }
] }] };
const points = [{ sourcePointId: '1', name: '主城' }, { sourcePointId: '2', name: '寺院' }];
const row = (i, t, extra = {}) => ({ candidateId: 'fightincowboy-06-' + String(i).padStart(4, '0'), sourceId: 'fightincowboy-06', sourceSha256: 'source', frameTimeSeconds: t, frameKind: 'scene', review: { status: 'pending', visibleObjects: '' }, ...extra });
test('候选按视频哈希和转场边界绑定，不填可见对象或审核接受状态', () => {
  const result = attachHypotheses([row(1,9), row(2,10)], config, points);
  assert.equal(result[0].locationHypothesis.region, '主城');
  assert.equal(result[1].locationHypothesis.region, '寺院');
  assert.equal(result[0].review.status, 'pending');
  assert.equal(result[0].review.visibleObjects, '');
  assert.equal(result[0].locationHypothesis.phase.timePhase, 'unknown');
  assert.throws(() => attachHypotheses([row(1,9,{sourceSha256:'other'})], config, points), /哈希/);
  assert.equal(hypothesisExclusion(row(3,3),config), 'menu');
});
test('时间连拍压缩不能跨片段或来源，保留排除帧到代表帧的链接', () => {
  const a = row(1,1,{segmentId:'a'}), b=row(2,1.2,{segmentId:'a'}), c=row(3,1.3,{segmentId:'b'});
  const result=collapseTemporalBursts([a,b,c]);
  assert.deepEqual(result.rows,[a,c]);
  assert.equal(result.excluded[0].representativeId,a.candidateId);
});
test('审核HTML内联脚本可解析且来源文本不能注入script', () => {
  const html=buildReviewHtml([row(1,0,{sourceLabel:'</script><script>bad()</script>'})],'digest');
  const scripts=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length,1);
  new vm.Script(scripts[0][1]);
});
