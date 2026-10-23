import type { GameContext, GuideChunk, MapRequirement, MissingCondition } from '../../shared/types';
import { GuideRepository } from './guideRepository';

export function checkRequirements(state: Record<string, string>, requirements: MapRequirement[]) {
  const blocked = requirements.some(p => state[p.condition_id] !== undefined && state[p.condition_id] !== p.value);
  return { blocked, missing: blocked ? [] : requirements.filter(p => state[p.condition_id] === undefined).map(p => p.condition_id) };
}

export function checkApplicability(repository: GuideRepository, context: GameContext, chunks: GuideChunk[]) {
  const usable: GuideChunk[] = [], missing = new Map<string, MissingCondition>();
  let blocked = false;
  for (const chunk of chunks) {
    // Known conflicts take precedence over unknown conditions; never suggest blocked steps.
    if ((context.version && !chunk.versions.includes(context.version))
      || chunk.prerequisites.some(p => context.task_state[p.condition_id] !== undefined && context.task_state[p.condition_id] !== p.value)) { blocked = true; continue; }
    const unknown: MissingCondition[] = [];
    if (!context.version) unknown.push({ id: 'version', question: '请确认游戏版本；本地素材只适用于目录列出的版本。' });
    for (const p of chunk.prerequisites) if (context.task_state[p.condition_id] === undefined) {
      const condition = repository.catalog().conditions.find(c => c.id === p.condition_id)!;
      unknown.push({ id: p.condition_id, question: `请确认：${condition.label}` });
    }
    if (!unknown.length) usable.push(chunk);
    for (const item of unknown) missing.set(item.id, item);
  }
  return { usable, missing: [...missing.values()], blocked };
}
