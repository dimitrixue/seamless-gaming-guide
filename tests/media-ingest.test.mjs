import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { alignSceneTimes, formatTimecode, parseSceneTimes, parseSubtitles } from '../scripts/media-ingest.mjs';

describe('媒体导入清单解析', () => {
  it('将VTT字幕解析为带时间戳文本并忽略样式标签', () => {
    const cues = parseSubtitles('WEBVTT\n\n00:00:01.200 --> 00:00:03.400 align:start\n<c.zh>前方有敌人</c>\n\n00:01:02,500 --> 00:01:04,000\n继续前进');
    assert.deepEqual(cues, [
      { start: 1.2, end: 3.4, text: '前方有敌人' },
      { start: 62.5, end: 64, text: '继续前进' }
    ]);
  });

  it('从ffmpeg showinfo日志恢复场景帧时间', () => {
    const log = '[Parsed_showinfo_1] n: 0 pts: 1200 pts_time:1.2 fmt:yuv420p\n[Parsed_showinfo_1] n: 1 pts: 9600 pts_time:9.6 fmt:yuv420p';
    assert.deepEqual(parseSceneTimes(log), [{ frame: 0, time: 1.2 }, { frame: 1, time: 9.6 }]);
  });

  it('只在日志帧号与输出图片数量完全一致时建立时间映射', () => {
    const log = '[Parsed_showinfo_1] n: 0 pts: 1200 pts_time:1.2 fmt:yuv420p\n[Parsed_showinfo_1] n: 1 pts: 9600 pts_time:9.6 fmt:yuv420p';
    assert.deepEqual(alignSceneTimes(log, ['scene-000001.jpg', 'scene-000002.jpg']), [1.2, 9.6]);
    assert.throws(() => alignSceneTimes(log, ['scene-000001.jpg']), /无法一一对应/);
    assert.throws(() => alignSceneTimes(log.replace('n: 1', 'n: 2'), ['a.jpg', 'b.jpg']), /无法一一对应/);
  });

  it('长视频时间码的小时数不回绕', () => {
    assert.equal(formatTimecode(3661.8), '01:01:01');
    assert.equal(formatTimecode(90061), '25:01:01');
  });
});
