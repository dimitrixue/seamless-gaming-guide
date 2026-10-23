import type { LocalizationJob, Raster } from '../../src/main/services/localizationService';
import type { MapPack, LocalizationResult, GameContext, GuideCatalog } from '../../src/shared/types';
// Original synthetic texture. No game/community image or claimed real-game accuracy.
export function texture(seed = 43, size = 360): Raster {
  const pixels = new Uint8Array(size * size);
  let value = seed;
  const random = () => { value = (Math.imul(value, 1664525) + 1013904223) >>> 0; return value / 4294967296; };
  for (let y = 0; y < size; y += 12) for (let x = 0; x < size; x += 12) {
    const intensity = 30 + Math.floor(random() * 200), w = 3 + Math.floor(random() * 8), h = 3 + Math.floor(random() * 8);
    for (let dy = 0; dy < 12; dy++) for (let dx = 0; dx < 12; dx++) if (x + dx < size && y + dy < size) pixels[(y + dy) * size + x + dx] = dx < w && dy < h ? intensity : 25;
  }
  return { width: size, height: size, pixels };
}
export function sampleJob(rotation = 0, scale = 1, occlusion = false): LocalizationJob {
  const map = texture(), width = 180, pixels = new Uint8Array(width * width);
  const cos = Math.cos(rotation), sin = Math.sin(rotation);
  for (let y = 0; y < width; y++) for (let x = 0; x < width; x++) {
    const mx = Math.round(180 + scale * (cos * (x - 90) - sin * (y - 90))), my = Math.round(180 + scale * (sin * (x - 90) + cos * (y - 90)));
    pixels[y * width + x] = occlusion && x < 60 && y < 70 ? 0 : map.pixels[my * map.width + mx] ?? 0;
  }
  return { screenshot_id: 'synthetic-session-a', minimap: { width, height: width, pixels }, input: { player: { x: .5, y: .5 }, circular: false }, candidates: [{ pack_id: 'fixture', pack_version: '1', raster: map }] };
}
export const context: GameContext = { game_id: 'g', map_id: 'm', floor_id: 'f', version: '1', category: 'navigation', question: '入口在哪里', task_state: {} };
export const catalog: GuideCatalog = { games: [{ id: 'g', name: 'Synthetic', aliases: [], versions: ['1'] }], maps: [{ id: 'm', game_id: 'g', name: 'Synthetic', aliases: [], floors: [{ id: 'f', name: 'Floor' }, { id: 'other', name: 'Other' }] }],
  conditions: [{ id: 'door', label: '门是否已解锁？', values: [{ id: 'open', label: '是' }, { id: 'closed', label: '否' }] }] };
export const pack: MapPack = { id: 'fixture', game_id: 'g', map_id: 'm', floor_id: 'f', version: '1', game_versions: ['1'], title: 'Synthetic fixture', image: 'fixture.png', width: 360, height: 360,
  source: { title: 'Original synthetic test data', url: 'https://example.org/synthetic', license: 'CC0 synthetic test only' }, coordinate_system: 'image-pixels', prerequisites: [],
  pois: [{ id: 'entry', name: '入口', point: { x: 260, y: 180 }, radius: 150, prerequisites: [] }],
  graph: { nodes: [{ id: 'start', point: { x: 180, y: 180 }, radius: 12 }, { id: 'target', point: { x: 260, y: 180 }, radius: 12 }], edges: [{ from: 'start', to: 'target', prerequisites: [{ condition_id: 'door', value: 'open' }] }] } };
export function position(): LocalizationResult { return { status: 'located', screenshot_id: 'shot', observed_at: new Date().toISOString(), pack_id: 'fixture', pack_version: '1', point: { x: 180, y: 180 }, error_radius: 6, metrics: null, message: 'synthetic' }; }
