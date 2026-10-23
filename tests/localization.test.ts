import { describe, expect, it } from 'vitest';
import { localize } from '../src/main/services/localizationService';
import { MapRepository } from '../src/main/services/mapRepository';
import { nearbyPOIs } from '../src/main/services/poiService';
import { routeToPOI } from '../src/main/services/routeService';
import { AnalysisSession } from '../src/main/services/session';
import { catalog, context, pack, position, sampleJob } from './fixtures/localizationSamples';

describe('地图包及几何定位', () => {
  it('同底图裁剪接受并返回可追踪坐标、误差及时间', () => {
    const result = localize(sampleJob());
    expect(result.status).toBe('located'); expect(result.pack_version).toBe('1');
    expect(Math.hypot(result.point!.x - 180, result.point!.y - 180)).toBeLessThan(result.error_radius!);
    expect(result.metrics!.inliers).toBeGreaterThanOrEqual(8);
  });
  it('多底图通过时拒绝强选；空库、空白、迷雾和缺少覆盖拒绝定位', () => {
    const job = sampleJob(); job.candidates.push({ ...job.candidates[0], pack_id: 'similar-floor' });
    expect(localize(job).status).toBe('unknown');
    expect(localize({ ...sampleJob(), candidates: [] }).status).toBe('unknown');
    const blank = sampleJob(); blank.minimap.pixels.fill(25); expect(localize(blank).status).toBe('unknown');
    const fog = sampleJob(); for (let i = 0; i < fog.minimap.pixels.length; i++) if (i % 180 > 40 || Math.floor(i / 180) > 40) fog.minimap.pixels[i] = 0;
    expect(localize(fog).status).toBe('unknown');
  });
  it('地图、楼层和版本严格过滤，拒绝越界、无来源和坏连接', () => {
    const repo = MapRepository.from({ packs: [pack] }, catalog);
    expect(repo.candidates(context)).toHaveLength(1);
    for (const change of [{ floor_id: 'other' }, { game_id: 'other' }, { version: null }, { version: 'other' }]) expect(repo.candidates({ ...context, ...change })).toHaveLength(0);
    for (const broken of [{ image: '../escape.png' }, { floor_id: 'unknown' }, { source: {} }, { pois: [{ ...pack.pois[0], point: { x: 999, y: 0 } }] }, { graph: { ...pack.graph, edges: [{ from: 'start', to: 'missing', prerequisites: [] }] } }]) expect(() => MapRepository.from({ packs: [{ ...pack, ...broken }] }, catalog)).toThrow();
  });
});
describe('附近目标和可达性', () => {
  it('考虑误差范围且不跨层，不把像素换成米', () => {
    expect(nearbyPOIs(pack, position(), context)[0]).toMatchObject({ min_distance: 74, max_distance: 86 });
    expect(nearbyPOIs(pack, position(), { ...context, floor_id: 'other' })).toEqual([]);
    expect(nearbyPOIs(pack, { ...position(), pack_version: 'old' }, context)).toEqual([]);
  });
  it('未知门追问，锁门不给路线，已开门才走图连接，边为单向', () => {
    const route = (task_state: Record<string,string>) => routeToPOI(pack, position(), { ...context, task_state }, 'entry', catalog);
    expect(route({})).toMatchObject({ status: 'needs_context', path: [], missing_conditions: [{ id: 'door', question: '门是否已解锁？' }] });
    expect(route({ door: 'closed' })).toMatchObject({ status: 'unavailable', path: [] });
    expect(route({ door: 'open' })).toMatchObject({ status: 'ready', path: [{ x: 180, y: 180 }, { x: 260, y: 180 }] });
    const reverse = structuredClone(pack); reverse.graph!.edges[0] = { from: 'target', to: 'start', prerequisites: [] };
    expect(routeToPOI(reverse, position(), context, 'entry', catalog).path).toEqual([]);
  });
  it('无图只给地标方向，误差圈跨通行区不拼接直线路线；不泄露阻断条件', () => {
    expect(routeToPOI({ ...pack, graph: null }, position(), context, 'entry', catalog)).toMatchObject({ status: 'ready', path: [] });
    expect(routeToPOI(pack, { ...position(), error_radius: 20 }, { ...context, task_state: { door: 'open' } }, 'entry', catalog)).toMatchObject({ status: 'unavailable', path: [] });
    const gated = { ...pack, prerequisites: [{ condition_id: 'door', value: 'open' }] };
    expect(nearbyPOIs(gated, position(), context)).toEqual([]);
    expect(routeToPOI(gated, position(), context, 'entry', catalog).status).toBe('needs_context');
  });
  it('优先已知可行绕路，不追问无关锁门', () => {
    const detour = structuredClone(pack);
    detour.graph!.nodes.push({ id: 'via', point: { x: 200, y: 100 }, radius: 10 });
    detour.graph!.edges.push({ from: 'start', to: 'via', prerequisites: [] }, { from: 'via', to: 'target', prerequisites: [] });
    expect(routeToPOI(detour, position(), context, 'entry', catalog)).toMatchObject({ status: 'ready', missing_conditions: [], path: [{ x: 180, y: 180 }, { x: 200, y: 100 }, { x: 260, y: 180 }] });
  });
});
describe('定位会话失效', () => {
  const setup = () => { const session = new AnalysisSession(); session.select('shot', 'real'); session.updateContext(context); return session; };
  it('定位和追问不消耗提示等级；修改地图、状态、ROI、新截图、事件均清除位置', async () => {
    for (const change of [(s: AnalysisSession) => s.updateContext({ ...context, floor_id: 'other' }), (s: AnalysisSession) => s.updateContext({ ...context, task_state: { door: 'open' } }),
      (s: AnalysisSession) => s.updateRegions([]), (s: AnalysisSession) => s.select('new', 'real'), (s: AnalysisSession) => s.invalidatePosition()]) {
      const session = setup(); await session.localize(async () => position()); expect(session.snapshot().hints).toEqual([]);
      change(session); expect(session.snapshot().localization).toBeNull(); expect(session.snapshot().spatial_advice).toBeNull();
    }
  });
  it('更换截图、取消或声明传送后丢弃晚到的定位结果', async () => {
    for (const change of [(s: AnalysisSession) => s.select('new', 'real'), (s: AnalysisSession) => s.cancel(), (s: AnalysisSession) => s.invalidatePosition(), (s: AnalysisSession) => s.updateContext(context)]) {
      const session = setup(); let done!: (value: ReturnType<typeof position>) => void; let signal!: AbortSignal;
      const pending = session.localize(abort => { signal = abort; return new Promise(resolve => { done = resolve; }); });
      change(session); expect(signal.aborted).toBe(true); done(position());
      await expect(pending).rejects.toThrow('丢弃'); expect(session.snapshot().localization).toBeNull();
    }
  });
});
