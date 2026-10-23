import { describe, it, expect, vi } from 'vitest';
import { resolve } from 'node:path';
import { GuideRepository } from '../src/main/services/guideRepository';
import { MapCatalog } from '../src/main/services/mapCatalog';
import { recognizeMaps } from '../src/main/services/mapRecognitionService';
import { parseObservations, observeScreenshot } from '../src/main/services/observationService';
import { regionsSchema, pixelRegion } from '../src/main/services/imageRegions';
import { routeIntent } from '../src/main/services/intentRouter';
import { GuidanceService } from '../src/main/services/guidanceService';
import { retrieveGuides } from '../src/main/services/retrievalService';
import { AnalysisSession } from '../src/main/services/session';
import type { GameContext, ObservationInput, RecognitionResult } from '../src/shared/types';

const repo = await GuideRepository.load(resolve('resources/knowledge'));
const catalog = new MapCatalog(repo.catalog());
const input: ObservationInput[] = [{ region: 'full', roi: null, image: 'data:image/jpeg;base64,dGVzdA==' },
  { region: 'place', roi: { kind: 'place', x: .1, y: .2, width: .4, height: .1 }, image: 'data:image/png;base64,dGVzdA==' }];
const context: GameContext = { game_id: 'minecraft-java', map_id: null, floor_id: null, version: '1.21.1', category: null, question: '入口在哪', task_state: {} };
const signal = () => new AbortController().signal;
function recognition(text: string, inferred = false) {
  const observations = parseObservations(JSON.stringify({ observations: [{ region: 'place', kind: 'text', text, inferred }] }), 'shot', input);
  return recognizeMaps(catalog, 'shot', observations, 'minecraft-java');
}
describe('原图区域与截图观察', () => {
  it('归一化框选支持不同缩放，拒绝越界、重复类型、非有限坐标', () => {
    const roi = { kind: 'place' as const, x: .25, y: .1, width: .5, height: .2 };
    expect(pixelRegion(roi, 4000, 2000)).toEqual({ x: 1000, y: 200, width: 2000, height: 400 });
    expect(pixelRegion(roi, 2000, 1000)).toEqual({ x: 500, y: 100, width: 1000, height: 200 });
    for (const value of [[{ ...roi, x: .9 }], [roi, roi], [{ ...roi, width: 0 }], [{ ...roi, x: NaN }], [{ ...roi, height: Infinity }]]) expect(() => regionsSchema.parse(value)).toThrow();
  });
  it('保留截图身份、区域和原文；地标和图像描述强制标记推断；拒绝伪造区域', () => {
    const observations = parseObservations(JSON.stringify({ observations: [{ region: 'place', kind: 'landmark', text: 'Desert Temple', inferred: false }] }), 'shot', input);
    expect(observations[0]).toMatchObject({ screenshot_id: 'shot', roi: input[1].roi, text: 'Desert Temple', inferred: true });
    expect(() => parseObservations('{"observations":[{"region":"quest","kind":"text","text":"任务","inferred":false}]}', 'shot', input)).toThrow('区域');
    for (const raw of ['', '{}', '{"observations":[],"hint_text":"攻略"}']) expect(() => parseObservations(raw, 'shot', input)).toThrow();
  });
  it('单独请求观察只带全图/原图裁剪，不含攻略与提示等级；空观察允许unknown', async () => {
    const fetcher = vi.fn(async () => new Response(JSON.stringify({ choices: [{ message: { content: '{"observations":[]}' } }] })));
    expect(await observeScreenshot('test', 'shot', input, signal(), fetcher)).toEqual([]);
    const body = JSON.parse((fetcher.mock.calls as unknown as [string,RequestInit][])[0][1].body as string);
    expect(body.messages[1].content.filter((part: { type: string }) => part.type === 'image_url')).toHaveLength(2);
    expect(JSON.stringify(body.messages[1])).not.toContain('evidence');
    expect(JSON.stringify(body.messages[1])).not.toContain('requested_level');
  });
});
describe('候选地图与歧义', () => {
  it('处理中文、英文、全角缩写和楼层别名，且不会直接确认', () => {
    for (const text of ['沙神 地表', 'Desert Temple Surface', 'ＤＰ　Ｓｕｒｆａｃｅ']) {
      const result = recognition(text); expect(result.status).toBe('candidate');
      expect(result.candidates[0]).toMatchObject({ map_id: 'desert-pyramid', floor_id: 'exterior' });
    }
    expect(recognition('Jungle Temple Lower Floor').candidates[0]).toMatchObject({ map_id: 'jungle-pyramid', floor_id: 'lower' });
    expect(recognition('冰屋 Basement').candidates[0]).toMatchObject({ map_id: 'igloo', floor_id: 'basement' });
  });
  it('相似地图与楼层冲突保留多个候选；未知地名、无字画面和其他截图不强选地图', () => {
    expect(recognition('Desert Temple 或 Jungle Temple').candidates).toHaveLength(2);
    expect(recognition('沙漠神殿 地表 宝箱室').candidates.map(c => c.floor_id).sort()).toEqual(['exterior', 'treasure']);
    expect(recognition('Desert Temple').candidates[0].floor_id).toBeNull();
    for (const text of ['昏暗石墙', '未入库地下城', 'iglooland', 'dp123']) expect(recognition(text).status).toBe('unknown');
    expect(recognizeMaps(catalog, 'other', recognition('沙神').observations, null).status).toBe('unknown');
  });
  it('模型推断排序低于文字原文，仍只返回候选', () => {
    expect(recognition('沙漠神殿', true).candidates[0].score).toBeLessThan(recognition('沙漠神殿').candidates[0].score);
  });
});
describe('门类路由与第一步检索复用', () => {
  it('多类、未知与人工纠正；不确定分类不排除有关键词依据的攻略', () => {
    expect(routeIntent('任务入口在哪，机关怎么解').categories).toEqual(expect.arrayContaining(['entrance', 'mechanism', 'navigation', 'quest']));
    expect(routeIntent('帮我看看').status).toBe('unknown');
    expect(routeIntent('配装', 'entrance').categories).toEqual(['entrance']);
    expect(retrieveGuides(repo, { ...context, map_id: 'desert-pyramid', floor_id: 'exterior', question: '任务入口在哪' }).map(c => c.chunk_id)).toContain('dp-entry-01');
  });
  it('配装不强制定位；机关仍追问位置和具体任务/机关条件，不消耗提示', async () => {
    const service = new GuidanceService(repo), generator = vi.fn();
    const build = await service.generate({ ...context, question: '怎么配装' }, 1, [], signal(), generator);
    expect(build.status).toBe('no_evidence');
    expect(build).toMatchObject({ missing_conditions: [] });
    const mechanism = await service.generate({ ...context, question: '机关怎么解' }, 1, [], signal(), generator);
    expect(mechanism.status).toBe('needs_context');
    const knownMap = await service.generate({ ...context, map_id: 'desert-pyramid', floor_id: 'treasure', question: '陷阱怎么处理' }, 1, [], signal(), generator);
    expect(knownMap.status).toBe('needs_context');
    if (knownMap.status !== 'ready') expect(knownMap.missing_conditions.some(c => c.id === 'trap')).toBe(true);
    expect(generator).not.toHaveBeenCalled();
  });
  it('支持无地图的通用配装证据契约', () => {
    const chunk = repo.all()[0];
    const buildRepo = GuideRepository.from(repo.catalog(), { corpus_version: 'test', sources: [repo.source(chunk.source_id)], chunks: [{ ...chunk, category: 'build', map_id: null, floor_id: null, keywords: ['配装'] }] });
    expect(retrieveGuides(buildRepo, { ...context, question: '怎么配装' })).toHaveLength(1);
  });
});
describe('识别生命周期与候选确认', () => {
  it('识别不消耗等级、不写入地图；玩家确认后复用人工地图检索；手动纠正废弃旧候选', async () => {
    const session = new AnalysisSession(); session.select('shot', 'real'); session.updateContext(context);
    const observed = await session.recognize(async () => recognition('沙漠神殿 地表'));
    expect(observed.busy).toBe(false);
    expect(session.snapshot().context?.map_id).toBeNull(); expect(session.snapshot().hints).toEqual([]);
    const id = session.snapshot().recognition!.candidates[0].id;
    session.confirmLocation(id, 'exterior');
    const confirmed = session.snapshot(); expect(confirmed.location_confirmation?.source).toBe('candidate');
    expect(retrieveGuides(repo, confirmed.context!).map(c => c.chunk_id)).toEqual(retrieveGuides(repo, { ...context, map_id: 'desert-pyramid', floor_id: 'exterior' }).map(c => c.chunk_id));
    session.updateContext({ ...context, map_id: 'igloo', floor_id: 'ground' });
    expect(session.snapshot().recognition).toBeNull();
    expect(() => session.confirmLocation(id, 'exterior')).toThrow('失效');
    expect(retrieveGuides(repo,session.snapshot().context!).map(c => c.chunk_id)).toEqual(['ig-entry-01']);
  });
  it('切图、改上下文、改ROI、取消和切模式均废弃晚到的观察', async () => {
    for (const change of [(s: AnalysisSession) => s.select('other', 'real'), (s: AnalysisSession) => s.updateContext({ ...context, question: '新问题' }),
      (s: AnalysisSession) => s.updateRegions([]), (s: AnalysisSession) => s.cancel(), (s: AnalysisSession) => s.select('shot', 'offline')]) {
      const session = new AnalysisSession(); session.select('shot', 'real'); session.updateContext(context);
      let done!: (value: RecognitionResult) => void; let abort!: AbortSignal;
      const pending = session.recognize(signal => { abort = signal; return new Promise(resolve => { done = resolve; }); });
      await expect(session.recognize(async () => recognition('沙神'))).rejects.toThrow('正在进行');
      change(session); expect(abort.aborted).toBe(true); done(recognition('沙神'));
      await expect(pending).rejects.toThrow('丢弃'); expect(session.snapshot().recognition).toBeNull(); expect(session.snapshot().hints).toEqual([]);
    }
  });
  it('重新裁剪会废弃已确认截图地点，人工地图仍可继续使用', async () => {
    const session = new AnalysisSession(); session.select('shot', 'real'); session.updateContext(context);
    await session.recognize(async () => recognition('沙神')); session.confirmLocation(session.snapshot().recognition!.candidates[0].id, 'exterior');
    session.updateRegions([]); expect(session.snapshot().context?.map_id).toBeNull();
    session.updateContext({ ...context, map_id: 'igloo', floor_id: 'ground' }); session.updateRegions([]);
    expect(session.snapshot().context?.map_id).toBe('igloo');
  });
});
