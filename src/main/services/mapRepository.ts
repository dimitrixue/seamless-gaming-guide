import { readFile } from 'node:fs/promises';
import { resolve, sep } from 'node:path';
import { z } from 'zod';
import type { GameContext, GuideCatalog, MapPack } from '../../shared/types';

const id = z.string().min(1).max(100);
const point = z.object({ x: z.number().finite().nonnegative(), y: z.number().finite().nonnegative() }).strict();
const requirements = z.array(z.object({ condition_id: id, value: id }).strict()).max(30);
const packSchema = z.object({
  id, game_id: id, map_id: id, floor_id: id, version: id, game_versions: z.array(id).min(1), title: id,
  image: z.string().regex(/^[a-zA-Z0-9_-]+\.png$/), width: z.number().int().min(64).max(1200), height: z.number().int().min(64).max(1200),
  source: z.object({ title: z.string().min(1).max(300), url: z.url().refine(u => /^https?:/.test(u)), license: z.string().min(1).max(500) }).strict(),
  coordinate_system: z.literal('image-pixels'), prerequisites: requirements,
  pois: z.array(z.object({ id, name: id, point, radius: z.number().finite().positive(), prerequisites: requirements }).strict()).max(300),
  graph: z.object({ nodes: z.array(z.object({ id, point, radius: z.number().finite().positive() }).strict()).min(1).max(500),
    edges: z.array(z.object({ from: id, to: id, prerequisites: requirements }).strict()).max(2000) }).strict().nullable()
}).strict();

export class MapRepository {
  private constructor(private readonly packs: MapPack[], readonly directory: string) {}
  static from(input: unknown, catalog: GuideCatalog, directory = '') {
    const { packs } = z.object({ packs: z.array(packSchema).max(20) }).strict().parse(input);
    const unique = (ids: string[]) => { if (new Set(ids).size !== ids.length) throw new Error('Duplicate map data ID'); };
    unique(packs.map(p => p.id));
    for (const pack of packs) {
      const map = catalog.maps.find(m => m.id === pack.map_id && m.game_id === pack.game_id);
      if (!map?.floors.some(f => f.id === pack.floor_id) || !pack.game_versions.every(v => catalog.games.find(g => g.id === pack.game_id)?.versions.includes(v))) throw new Error('Invalid map scope');
      const nodes = pack.graph?.nodes ?? [];
      unique(pack.pois.map(p => p.id)); unique(nodes.map(n => n.id));
      for (const p of [...pack.pois, ...nodes]) if (p.point.x >= pack.width || p.point.y >= pack.height) throw new Error('Map point outside image');
      for (const edge of pack.graph?.edges ?? []) if (!nodes.some(n => n.id === edge.from) || !nodes.some(n => n.id === edge.to)) throw new Error('Invalid map edge');
      for (const item of [pack, ...pack.pois, ...(pack.graph?.edges ?? [])]) {
        unique(item.prerequisites.map(p => p.condition_id));
        for (const p of item.prerequisites) if (!catalog.conditions.some(c => c.id === p.condition_id && c.values.some(v => v.id === p.value))) throw new Error('Invalid map prerequisite');
      }
    }
    return new MapRepository(packs, directory);
  }
  static async load(directory: string, catalog: GuideCatalog) {
    return this.from(JSON.parse(await readFile(resolve(directory, 'manifest.json'), 'utf8')), catalog, directory);
  }
  candidates(context: GameContext) { return structuredClone(this.packs.filter(p => p.game_id === context.game_id && p.map_id === context.map_id && (!context.floor_id || p.floor_id === context.floor_id) && !!context.version && p.game_versions.includes(context.version))); }
  get(id: string) { const pack = this.packs.find(p => p.id === id); return pack && structuredClone(pack); }
  imagePath(pack: MapPack) {
    const path = resolve(this.directory, pack.image);
    if (!path.startsWith(resolve(this.directory) + sep)) throw new Error('Invalid map path');
    return path;
  }
}
