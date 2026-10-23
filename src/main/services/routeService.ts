import type { GameContext, GuideCatalog, LocalizationResult, MapPack, MapPoint, SpatialAdvice } from '../../shared/types';
import { checkRequirements } from './applicabilityService';
export function routeToPOI(pack: MapPack, position: LocalizationResult, context: GameContext, targetId: string, catalog: GuideCatalog): SpatialAdvice {
  const result = (status: SpatialAdvice['status'], message: string, missing: string[] = [], path: MapPoint[] = []): SpatialAdvice => ({ status, message, target_id: targetId, path,
    missing_conditions: [...new Set(missing)].map(id => ({ id, question: catalog.conditions.find(c => c.id === id)?.label ?? `请确认：${id}` })) });
  if (position.status !== 'located' || !position.point || position.error_radius === null || position.pack_id !== pack.id || position.pack_version !== pack.version
    || context.game_id !== pack.game_id || context.map_id !== pack.map_id || context.floor_id !== pack.floor_id || !context.version || !pack.game_versions.includes(context.version)) return result('unavailable', '位置或地图包已失效，请重新定位。');
  const poi = pack.pois.find(p => p.id === targetId);
  if (!poi) return result('unavailable', '目标不在当前楼层底图中。');
  const prerequisites = checkRequirements(context.task_state, [...pack.prerequisites, ...poi.prerequisites]);
  if (prerequisites.blocked) return result('unavailable', '当前已知状态不满足目标或底图的前置条件。');
  if (prerequisites.missing.length) return result('needs_context', '请先确认目标的解锁、门或物品状态。', prerequisites.missing);
  const direction = () => {
    const dx = poi.point.x - position.point!.x, dy = poi.point.y - position.point!.y, e = position.error_radius!;
    if (Math.hypot(dx, dy) > e && Math.abs(dx) <= e && Math.abs(dy) <= e) return '目标靠近误差圈边缘，无法给出稳定方向。';
    return Math.hypot(dx, dy) <= e ? '目标位于当前定位误差范围内。' : `目标在底图的${Math.abs(dy) > e ? dy > 0 ? '下' : '上' : ''}${Math.abs(dx) > e ? dx > 0 ? '右' : '左' : ''}方；这是地图方向。`;
  };
  if (!pack.graph) return result('ready', `${direction()} 对照地标「${poi.name}」确认区域；没有可达图，无法判断通路。`);
  const graph = pack.graph;
  // A node's authored walkable anchor radius must contain the entire uncertainty disk.
  const starts = graph.nodes.filter(n => Math.hypot(n.point.x - position.point!.x, n.point.y - position.point!.y) + position.error_radius! <= n.radius);
  const goals = graph.nodes.filter(n => Math.hypot(n.point.x - poi.point.x, n.point.y - poi.point.y) < .01);
  if (starts.length !== 1 || goals.length !== 1) return result('unavailable', `${direction()} 定位误差圈不能唯一落入已标注的通行区域，或目标缺少图节点；无法给出路线。`);
  const search = (allowUnknown: boolean) => {
    const distances = new Map<string, number>([[starts[0].id, 0]]), previous = new Map<string, { node: string; missing: string[] }>();
    const visited = new Set<string>();
    while (true) {
      const next = [...distances].filter(([id]) => !visited.has(id)).sort((a,b) => a[1]-b[1])[0]; if (!next) return null;
      const [id, distance] = next; if (id === goals[0].id) break; visited.add(id);
      for (const edge of graph.edges.filter(e => e.from === id)) {
        const check = checkRequirements(context.task_state, edge.prerequisites);
        if (check.blocked || (!allowUnknown && check.missing.length)) continue;
        const a = graph.nodes.find(n => n.id === id)!, b = graph.nodes.find(n => n.id === edge.to)!;
        const cost = distance + Math.hypot(a.point.x - b.point.x, a.point.y - b.point.y) + .001;
        if (cost < (distances.get(b.id) ?? Infinity)) { distances.set(b.id, cost); previous.set(b.id, { node: id, missing: check.missing }); }
      }
    }
    const ids = [goals[0].id], missing: string[] = [];
    while (ids.at(-1) !== starts[0].id) { const prev = previous.get(ids.at(-1)!)!; missing.push(...prev.missing); ids.push(prev.node); }
    return { path: ids.reverse().map(id => graph.nodes.find(n => n.id === id)!.point), missing };
  };
  const known = search(false);
  if (known) return result('ready', `沿底图标注的有向连接前往「${poi.name}」。路线已检查已知前置条件；距离单位为底图像素，未推断玩家朝向。`, [], known.path);
  const possible = search(true);
  return possible ? result('needs_context', '可能路线含状态未确认的门、电梯或任务条件，请先补充信息。', possible.missing)
    : result('unavailable', '当前状态下没有经底图连接数据验证的路线。');
}
