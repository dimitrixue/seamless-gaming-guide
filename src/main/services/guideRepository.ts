import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { z } from 'zod';
import type { GameContext, GuideCatalog, GuideChunk, GuideSource } from '../../shared/types';
import { guideCategories } from '../../shared/types';
import { UserError } from './errors';

const id = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,79}$/);
const text = z.string().trim().min(1).max(6000);
const option = z.object({ id, label: text }).strict();
const catalogSchema = z.object({
  games: z.array(z.object({ id, name: text, aliases: z.array(text), versions: z.array(text).min(1) }).strict()).min(1),
  maps: z.array(z.object({ id, game_id: id, name: text, aliases: z.array(text), floors: z.array(z.object({ id, name: text, aliases: z.array(text).optional() }).strict()).min(1) }).strict()).min(1),
  conditions: z.array(z.object({ id, label: text, values: z.array(option).min(1) }).strict())
}).strict();
const sourceSchema = z.object({ id, title: text, url: z.url().refine(url => new URL(url).protocol === 'https:'), accessed: z.iso.date(), attribution: text }).strict();
const chunkSchema = z.object({
  chunk_id: id, game_id: id, map_id: id.nullable(), floor_id: id.nullable(), category: z.enum(guideCategories),
  title: text, keywords: z.array(text).min(1), body: text, source_id: id, versions: z.array(text).min(1),
  prerequisites: z.array(z.object({ condition_id: id, value: text }).strict()),
  layers: z.object({ '1': text, '2': text, '3': text }).strict()
}).strict();
const packSchema = z.object({ corpus_version: text, sources: z.array(sourceSchema).min(1), chunks: z.array(chunkSchema).min(1) }).strict();
export const contextSchema = z.object({
  game_id: id.nullable(), map_id: id.nullable(), floor_id: id.nullable(),
  version: z.string().trim().min(1).max(80).nullable(), category: z.enum(guideCategories).nullable(),
  question: z.string().trim().max(1000), task_state: z.record(id, z.string().max(80)).refine(v => Object.keys(v).length <= 30)
}).strict();

export class GuideRepository {
  private constructor(private readonly data: GuideCatalog, private readonly chunks: GuideChunk[], private readonly sources: GuideSource[], readonly version: string) {}
  static async load(directory: string) {
    const [catalog, pack] = await Promise.all(['catalog.json', 'guides.json'].map(name => readFile(join(directory, name), 'utf8').then(JSON.parse)));
    return GuideRepository.from(catalog, pack);
  }
  static from(catalog: unknown, pack: unknown) {
    const data = catalogSchema.parse(catalog), parsed = packSchema.parse(pack);
    const unique = (values: string[]) => { if (new Set(values).size !== values.length) throw new Error('Duplicate knowledge ID'); };
    unique(data.games.map(g => g.id)); unique(data.maps.map(m => m.id)); unique(data.conditions.map(c => c.id));
    unique(parsed.sources.map(s => s.id)); unique(parsed.chunks.map(c => c.chunk_id));
    for (const game of data.games) unique(game.versions);
    for (const condition of data.conditions) unique(condition.values.map(v => v.id));
    for (const map of data.maps) { unique(map.floors.map(f => f.id)); if (!data.games.some(g => g.id === map.game_id)) throw new Error('Invalid game reference'); }
    for (const chunk of parsed.chunks) {
      const map = data.maps.find(m => m.id === chunk.map_id && m.game_id === chunk.game_id);
      const game = data.games.find(g => g.id === chunk.game_id);
      const globalBuild = chunk.category === 'build' && chunk.map_id === null && chunk.floor_id === null;
      if ((!globalBuild && !map?.floors.some(f => f.id === chunk.floor_id)) || !parsed.sources.some(s => s.id === chunk.source_id)
        || !chunk.versions.every(v => game?.versions.includes(v))) throw new Error('Invalid guide reference');
      unique(chunk.prerequisites.map(p => p.condition_id));
      for (const p of chunk.prerequisites) if (!data.conditions.some(c => c.id === p.condition_id && c.values.some(v => v.id === p.value))) throw new Error('Invalid prerequisite');
    }
    return new GuideRepository(data, parsed.chunks, parsed.sources, parsed.corpus_version);
  }
  catalog(): GuideCatalog { return structuredClone(this.data); }
  all(): GuideChunk[] { return structuredClone(this.chunks); }
  chunk(id: string): GuideChunk | undefined { const chunk = this.chunks.find(c => c.chunk_id === id); return chunk && structuredClone(chunk); }
  source(id: string): GuideSource { const source = this.sources.find(s => s.id === id); if (!source) throw new UserError('攻略来源不存在。'); return structuredClone(source); }
  validateContext(input: unknown): GameContext {
    const context = contextSchema.parse(input);
    const game = this.data.games.find(g => g.id === context.game_id);
    const map = this.data.maps.find(m => m.id === context.map_id);
    if ((context.game_id && !game) || (context.map_id && (!map || map.game_id !== context.game_id))
      || (context.floor_id && !map?.floors.some(f => f.id === context.floor_id))) throw new UserError('游戏、地图或楼层不匹配，请重新确认。');
    // Unknown versions are valid player input, but never treated as compatible with the corpus.
    for (const [key, value] of Object.entries(context.task_state)) if (!this.data.conditions.some(c => c.id === key && c.values.some(v => v.id === value))) throw new UserError('任务状态参数无效。');
    return context;
  }
}
