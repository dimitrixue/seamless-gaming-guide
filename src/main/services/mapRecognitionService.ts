import type { Observation, RecognitionResult, LocationHypothesis } from '../../shared/types';
import { containsAlias, MapCatalog } from './mapCatalog';

export function recognizeMaps(catalog: MapCatalog, screenshotId: string, observations: Observation[], gameId: string | null): RecognitionResult {
  const candidates: LocationHypothesis[] = [];
  for (const map of catalog.maps(gameId)) {
    const clues = observations.filter(o => o.screenshot_id === screenshotId && catalog.aliases(map).some(alias => containsAlias(o.text, alias)));
    if (!clues.length) continue;
    const score = Math.max(...clues.map(o => o.kind === 'text' && !o.inferred ? (o.region === 'place' ? 4 : 3) : 1));
    const floors = map.floors.filter(floor => observations.some(o => o.screenshot_id === screenshotId && catalog.floorAliases(floor).some(alias => containsAlias(o.text, alias))));
    for (const floor of floors.length ? floors : [null]) {
      const floorClues = floor ? observations.filter(o => o.screenshot_id === screenshotId && catalog.floorAliases(floor).some(alias => containsAlias(o.text, alias))) : [];
      candidates.push({ id: `${map.game_id}:${map.id}:${floor?.id ?? 'unknown'}`, game_id: map.game_id, map_id: map.id, floor_id: floor?.id ?? null, score,
        reasons: [...clues.map(o => `${o.kind === 'text' && !o.inferred ? '读到文字' : '模型推断'}：${o.text}`), floor ? `楼层候选：${floor.name}` : '没有可确认的楼层线索'],
        observation_ids: [...new Set([...clues, ...floorClues].map(o => o.id))] });
    }
  }
  candidates.sort((a,b) => b.score - a.score || a.id.localeCompare(b.id));
  return { screenshot_id: screenshotId, status: candidates.length ? 'candidate' : 'unknown', observations, candidates,
    message: candidates.length ? '候选来自截图文字或模型推断，排序分数不是正确概率。请确认地图与楼层，也可在下方手动纠正。' : 'unknown：没有足够的库内地名或地标线索。请框选清晰地名、打开大地图后重新导入，或手动确认。' };
}
