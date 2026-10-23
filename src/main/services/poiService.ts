import type { GameContext, LocalizationResult, MapPack } from '../../shared/types';
import { checkRequirements } from './applicabilityService';
export function nearbyPOIs(pack: MapPack, position: LocalizationResult, context: GameContext) {
  if (position.status !== 'located' || position.pack_id !== pack.id || position.pack_version !== pack.version || !position.point || position.error_radius === null
    || context.game_id !== pack.game_id || context.map_id !== pack.map_id || context.floor_id !== pack.floor_id || !context.version || !pack.game_versions.includes(context.version)) return [];
  const packCheck = checkRequirements(context.task_state, pack.prerequisites);
  if (packCheck.blocked || packCheck.missing.length) return [];
  return pack.pois.map(poi => {
    const check = checkRequirements(context.task_state, poi.prerequisites);
    const distance = Math.hypot(poi.point.x - position.point!.x, poi.point.y - position.point!.y);
    return { poi, check, min_distance: Math.max(0, distance - position.error_radius!), max_distance: distance + position.error_radius! };
  }).filter(p => !p.check.blocked && p.min_distance <= p.poi.radius).sort((a, b) => a.min_distance - b.min_distance);
}
