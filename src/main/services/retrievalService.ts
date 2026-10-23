import type { GameContext, GuideChunk } from '../../shared/types';
import { GuideRepository } from './guideRepository';
import { routeIntent } from './intentRouter';

const normalize = (value: string) => value.toLowerCase().normalize('NFKC');
export function retrieveGuides(repository: GuideRepository, context: GameContext): GuideChunk[] {
  const route = routeIntent(context.question, context.category);
  if (!context.game_id || (route.requires_location && (!context.map_id || !context.floor_id)) || !context.question.trim()) return [];
  const question = normalize(context.question);
  const map = repository.catalog().maps.find(m => m.id === context.map_id);
  // A map name alone cannot make an unrelated question relevant.
  return repository.all().filter(c => c.game_id === context.game_id
    && ((c.category === 'build' && c.map_id === null && c.floor_id === null) || (c.map_id === context.map_id && c.floor_id === context.floor_id))
    // Automatic keyword routing is a recall hint, not an exclusion gate. Sparse or
    // ambiguous wording can match evidence keywords in another relevant category.
    && (!context.category || c.category === context.category))
    .map(chunk => {
      const keywords = chunk.keywords.filter(word => question.includes(normalize(word)));
      const placeNames = [map?.name, ...map?.aliases ?? []].filter(Boolean).map(name => normalize(name!));
      const titleWords = chunk.title.split(/[\s，、：]+/).filter(w => w.length > 1 && !placeNames.includes(normalize(w)) && question.includes(normalize(w)));
      const place = [map?.name, ...map?.aliases ?? []].some(name => name && question.includes(normalize(name))) ? 1 : 0;
      return { chunk, score: keywords.length * 3 + titleWords.length * 2 + place + (route.categories.includes(chunk.category) ? 2 : 0), relevant: keywords.length + titleWords.length > 0 };
    }).filter(result => result.relevant).sort((a, b) => b.score - a.score || a.chunk.chunk_id.localeCompare(b.chunk.chunk_id))
    .slice(0, 5).map(result => result.chunk);
}
