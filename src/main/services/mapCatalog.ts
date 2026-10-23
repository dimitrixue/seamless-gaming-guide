import type { GuideCatalog } from '../../shared/types';

export const normalizePlace = (text: string) => text.normalize('NFKC').toLowerCase().replace(/[\s_\-·:：()（）]+/g, ' ').trim();
export function containsAlias(text: string, alias: string) {
  const value = normalizePlace(text), target = normalizePlace(alias);
  if (!target) return false;
  // English abbreviations must match complete tokens.
  if (/^[a-z0-9 ]+$/.test(target)) return new RegExp(`(?:^|[^a-z0-9])${target}(?=$|[^a-z0-9])`, 'i').test(value);
  return value.includes(target);
}
export class MapCatalog {
  constructor(private readonly data: GuideCatalog) {}
  maps(gameId: string | null) { return this.data.maps.filter(map => !gameId || map.game_id === gameId); }
  aliases(map: GuideCatalog['maps'][number]) { return [map.name, map.id, ...map.aliases]; }
  floorAliases(floor: GuideCatalog['maps'][number]['floors'][number]) { return [floor.name, floor.id, ...floor.aliases ?? []]; }
}
