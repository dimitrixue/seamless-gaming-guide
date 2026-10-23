import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { buildCatalog, buildFrameQueue, parseJsonl } from '../scripts/media-link-guides.mjs';
import { readFile } from 'node:fs/promises';

const audit = JSON.parse(await readFile(new URL('../docs/sekiro/source-audit.json', import.meta.url), 'utf8'));

describe('实况帧与攻略来源连接', () => {
  it('目录对知识卡和 Wiki/游民审计来源保留稳定引用及哈希', () => {
    const catalog = buildCatalog(audit);
    assert.equal(catalog.cards.length, 12);
    assert.ok(catalog.sources.some(source => source.id.startsWith('wiki-')));
    assert.ok(catalog.sources.some(source => source.id.startsWith('gs-')));
    for (const card of catalog.cards) {
      assert.ok(catalog.sources.some(source => source.id === card.primarySourceId));
      for (const support of card.supportingSources) assert.ok(catalog.sources.some(source => source.id === support.sourceId));
    }
    assert.throws(() => buildCatalog(audit.filter(row => !row.url.includes('General+Naomori'))), /有效审计记录/);
  });

  it('队列保留视频/帧哈希、时间码、字幕和知识卡候选，但不冒充已核验', () => {
    const catalog = buildCatalog(audit);
    const source = { id: 'demo', webpageUrl: 'https://example.test/video', mediaSha256: 'a'.repeat(64) };
    const frames = [{ kind: 'sample', file: 'frames/a.jpg', timeSeconds: 30, timecode: '00:00:30', sha256: 'b'.repeat(64), subtitles: [{ start: 29, end: 31, text: '赤鬼' }] }];
    const queue = buildFrameQueue(source, frames, [], catalog);
    assert.equal(queue[0].status, 'awaiting_multimodal_review');
    assert.equal(queue[0].videoSha256, source.mediaSha256);
    assert.equal(queue[0].frameSha256, frames[0].sha256);
    assert.deepEqual(queue[0].subtitleContext, frames[0].subtitles);
    assert.equal(queue[0].candidateKnowledgeCardIds.length, 12);
    assert.ok(queue[0].expectedOutput.adviceClaims[0].cardIds.length);
    assert.ok(queue[0].task.includes('ASR字幕'));
  });

  it('空的帧字幕列表会按时间码回退到统一转写', () => {
    const queue = buildFrameQueue({ id: 'demo', webpageUrl: '', mediaSha256: 'a'.repeat(64) }, [
      { kind: 'scene', file: 'f.jpg', timeSeconds: 30, timecode: '00:00:30', sha256: 'b'.repeat(64), subtitles: [] }
    ], [{ start: 29, end: 31, text: '附近转写' }], buildCatalog(audit));
    assert.deepEqual(queue[0].subtitleContext, [{ start: 29, end: 31, text: '附近转写' }]);
  });

  it('JSONL 错行会给出明确错误，不静默丢弃', () => {
    assert.deepEqual(parseJsonl('{"ok":1}\n', 'test'), [{ ok: 1 }]);
    assert.throws(() => parseJsonl('{}\nnope', 'frames'), /第2行/);
  });
});
