import type { GameContext, GuideCategory, IntentRoute } from '../../shared/types';

const rules: [GuideCategory, RegExp][] = [
  ['entrance', /入口|进入|进门|entrance|\bentry\b/i],
  ['mechanism', /机关|解谜|谜题|陷阱|拉杆|开门|门怎么开|puzzle|mechanism|trap|lever/i],
  ['navigation', /怎么走|找路|路线|迷路|到达|前往|在哪|where|route|navigate/i],
  ['quest', /任务|主线|支线|npc|quest|mission/i],
  ['boss', /boss|首领|战斗|打法|怎么打|combat/i],
  ['collection', /收集|搜集|拾取|宝箱|收藏|collect|loot|chest/i],
  ['build', /配装|装备|武器|护甲|流派|天赋|build|gear|equipment|loadout/i]
];
export function routeIntent(question: string, manual: GameContext['category'] = null): IntentRoute {
  if (manual) return { categories: [manual], status: 'matched', requires_location: manual !== 'build', basis: ['玩家手动选择门类'] };
  const categories = rules.filter(([, pattern]) => pattern.test(question.normalize('NFKC'))).map(([category]) => category);
  return { categories, status: categories.length ? 'matched' : 'unknown',
    requires_location: categories.length !== 1 || categories[0] !== 'build',
    basis: categories.length ? ['按问题关键词召回多个相关门类；不确定时保留全部门类'] : ['问题门类未知，保留全部门类检索'] };
}
