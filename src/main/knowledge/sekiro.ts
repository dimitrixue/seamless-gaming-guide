import type { EncounterId, GuideOptions } from '../../shared/sekiro';

export const PACK_VERSION = 'sekiro-outskirts-0.1.0';
export const REVIEW_NOTE = '已对照社区 Wiki，部分条目与游民星空交叉核对；游戏版本适用性与实战仍待复核，不代表玩家共识。';
export const sources = [
  { id: 'wiki-kawarada', title: 'Fextralife · General Naomori Kawarada', url: 'https://sekiroshadowsdietwice.wiki.fextralife.com/General+Naomori+Kawarada' },
  { id: 'wiki-ogre', title: 'Fextralife · Chained Ogre', url: 'https://sekiroshadowsdietwice.wiki.fextralife.com/Chained+Ogre' },
  { id: 'wiki-tenzen', title: 'Fextralife · General Tenzen Yamauchi', url: 'https://sekiroshadowsdietwice.wiki.fextralife.com/General+Tenzen+Yamauchi' },
  { id: 'wiki-gyoubu', title: 'Fextralife · Gyoubu Oniwa', url: 'https://sekiroshadowsdietwice.wiki.fextralife.com/Gyoubu+Oniwa' },
  { id: 'gs-kawarada', title: '游民星空 · 武士大将 河源田直盛', url: 'https://www.gamersky.com/handbook/201903/1165429.shtml' },
  { id: 'gs-ogre', title: '游民星空 · 赤鬼', url: 'https://www.gamersky.com/handbook/201903/1165429_2.shtml' },
  { id: 'gs-tenzen', title: '游民星空 · 山内典膳', url: 'https://www.gamersky.com/handbook/201903/1165429_3.shtml' },
  { id: 'gs-gyoubu', title: '游民星空 · 鬼庭形部雅孝', url: 'https://www.gamersky.com/handbook/201903/1165429_4.shtml' }
] as const;
export const encounters: Record<EncounterId, { name: string; aliases: string[]; location: string }> = {
  kawarada: { name: '武士大将·河原田直盛', aliases: ['河原田直盛', '河源田直盛', 'Naomori Kawarada'], location: '苇名城城邑 · 城邑外围城门道附近' },
  ogre_outskirts: { name: '赤鬼（城邑首次遭遇）', aliases: ['赤鬼', 'Chained Ogre'], location: '苇名城城邑 · 城邑外围虎口阶梯附近' },
  tenzen: { name: '武士大将·山内典膳', aliases: ['山内典膳', 'Tenzen Yamauchi'], location: '苇名城城邑 · 赤鬼后方庭院' },
  gyoubu: { name: '鬼形部', aliases: ['鬼形部', '鬼刑部', '鬼庭形部雅孝', '鬼庭刑部雅孝', 'Gyoubu', 'Gyobu'], location: '苇名城城邑 · 城门前骑马战场' }
};
export interface KnowledgeCard {
  id: string; encounter: EncounterId; title: string; sourceId: string; section: string;
  reviewStatus: 'source_checked'; gameVersion: 'not_verified'; checkedAt: string;
  requiredTool?: 'flameVent' | 'firecracker';
  levels: Partial<Record<1 | 2 | 3, string>>;
}
export const crossReferences: Record<string, { sourceId: string; section: string; supports: string }[]> = {
  'KAW-LOCATION': [{ sourceId: 'gs-kawarada', section: '位置', supports: '城邑外围城门道的遭遇地点；中文姓名存在河源田/河原田的异写。' }],
  'KAW-COMBAT': [{ sourceId: 'gs-kawarada', section: '打法思路', supports: '防御/弹开与收招后的反击；躯干恢复细节仍仅来自Wiki。' }],
  'KAW-STEALTH': [{ sourceId: 'gs-kawarada', section: '打法思路', supports: '未察觉时从侧面高处接近，争取开局忍杀。' }],
  'OGR-LOCATION': [{ sourceId: 'gs-ogre', section: '位置', supports: '城邑外围虎口阶梯的赤鬼。' }],
  'OGR-GRAB': [{ sourceId: 'gs-ogre', section: '打法思路', supports: '避让攻击后短暂反击；未采用固定闪避次数或必定安全的方向承诺。' }],
  'TEN-LOCATION': [{ sourceId: 'gs-tenzen', section: '位置', supports: '赤鬼之后区域的山内典膳。' }],
  'TEN-CROWD': [{ sourceId: 'gs-tenzen', section: '打法思路', supports: '先处理周围小怪；条件成立时可潜行开局。' }],
  'GYO-LOCATION': [{ sourceId: 'gs-gyoubu', section: '位置', supports: '城门前大场地中的骑马敌人。' }],
  'GYO-COMBAT': [{ sourceId: 'gs-gyoubu', section: '打法思路', supports: '观察防御节奏、收招空当和实际出现的钩绳提示；不采用防住所有攻击的绝对表述。' }]
};
const reviewed = { reviewStatus: 'source_checked' as const, gameVersion: 'not_verified' as const, checkedAt: '2026-10-21' };
// Original Chinese summaries. No third-party screenshots or full walkthroughs are bundled.
// Later-level text is selected locally only after an explicit request for that level.
export const cards: KnowledgeCard[] = [
  { ...reviewed, id: 'KAW-LOCATION', encounter: 'kawarada', title: '遭遇位置', sourceId: 'wiki-kawarada', section: 'Location', levels: {
    1: '先核对血条名称及城门道周围的地形。武士大将外形相近，不能仅凭铠甲认定身份。' } },
  { ...reviewed, id: 'KAW-COMBAT', encounter: 'kawarada', title: '正面对抗与躯干恢复', sourceId: 'wiki-kawarada', section: 'Strategy Writeup', levels: {
    1: '先留意他一轮攻击结束后的空当，等刀势停下再尝试短暂反击。',
    2: '正面对抗时，以弹开刀击和收招后的短暂反击维持躯干压力。长时间拉开距离会让已积累的躯干压力逐渐恢复。',
    3: '把躯干压力持续累积到出现忍杀标记，再完成忍杀。成功弹开有助于维持压迫；长时间拉开距离会让躯干压力恢复。' } },
  { ...reviewed, id: 'KAW-STEALTH', encounter: 'kawarada', title: '未被察觉时的开局选择', sourceId: 'wiki-kawarada', section: 'Notes & Tips / Strategy Writeup', levels: {
    3: '如果还未被发现，可从侧面高处或背后寻找接近路线；只有出现忍杀提示时才发动。是否可行取决于警戒状态和站位。' } },
  { ...reviewed, id: 'OGR-LOCATION', encounter: 'ogre_outskirts', title: '城邑赤鬼的范围', sourceId: 'wiki-ogre', section: 'Location', levels: {
    1: '先核对是否是城邑虎口阶梯附近的赤鬼。其他地点也有赤鬼，不能将所有赤鬼攻略的条件混用。' } },
  { ...reviewed, id: 'OGR-GRAB', encounter: 'ogre_outskirts', title: '抓取与收招空当', sourceId: 'wiki-ogre', section: 'Strategy Writeup', levels: {
    1: '优先观察它接近、伸手与收招的变化，先辨认威胁，再考虑攻击机会。',
    2: '抓取是主要威胁之一。通过移动或闪避离开范围，等它收招后短暂反击；普通防御无法化解抓取。',
    3: '留出观察和移动空间。发现抓取或攻击前摇时先避开作用范围，等动作结束后短暂反击并撤离，避免连续贪刀。' } },
  { ...reviewed, id: 'OGR-FIRE', encounter: 'ogre_outskirts', title: '可选火焰方法', sourceId: 'wiki-ogre', section: 'Notes & Tips / Strategy Writeup', requiredTool: 'flameVent', levels: {
    2: '你已确认火吹筒当前可用，可考虑利用赤鬼对火的弱点创造攻击机会；这是一种可选方法。',
    3: '在安全空当使用已确认可用的火吹筒，观察是否产生燃烧或硬直，再短暂攻击并退开。油属于另外的可选条件，不能假定你持有；资源耗尽后回到观察、避让和收招反击。未持有火吹筒也不代表无法通过。' } },
  { ...reviewed, id: 'TEN-LOCATION', encounter: 'tenzen', title: '赤鬼后方的武士大将', sourceId: 'wiki-tenzen', section: 'Location', levels: {
    1: '这个遭遇位于城邑赤鬼后方庭院。核对地点或完整血条名称，避免与河原田直盛混淆。' } },
  { ...reviewed, id: 'TEN-CROWD', encounter: 'tenzen', title: '周围敌人与警戒', sourceId: 'wiki-tenzen', section: 'Strategy Writeup', levels: {
    1: '先观察周围是否还有其他敌人，以及哪些敌人已经察觉你。',
    2: '如果周围还有杂兵，先处理他们，再集中面对武士大将；现场已清空就直接应战。',
    3: '附近仍有杂兵时，利用地形分开敌人并逐个处理，避免同时承受多方向攻击。清场后再面对武士大将；如果还未被发现，可以寻找潜行忍杀机会。' } },
  { ...reviewed, id: 'TEN-COMBAT', encounter: 'tenzen', title: '弹开节奏与危险动作', sourceId: 'wiki-tenzen', section: 'Strategy Writeup', levels: {
    2: '他的攻击节奏容易让人过早弹开。先观察出刀时机；出现“危”时，再辨认具体动作。',
    3: '集中应对他时，先通过防御观察起手，再尝试在刀击到来时弹开。遇到下段攻击时再考虑跳跃反制，不要只凭“危”字判断动作。' } },
  { ...reviewed, id: 'GYO-LOCATION', encounter: 'gyoubu', title: '城门前骑马遭遇', sourceId: 'wiki-gyoubu', section: 'Location', levels: {
    1: '核对城门前大场地、骑马敌人与名称线索；先把这一场遭遇和普通骑兵区分。' } },
  { ...reviewed, id: 'GYO-COMBAT', encounter: 'gyoubu', title: '长兵器节奏与钩绳机会', sourceId: 'wiki-gyoubu', section: 'Strategy Writeup / Attacks & Counters', levels: {
    1: '先观察马的移动、长兵器攻击节奏和画面中的交互提示，不必一直追着攻击。',
    2: '面对可防御的长兵器攻击，可尝试防御或弹开，并留意画面中出现的钩绳提示。不同动作需要分别判断。',
    3: '面对可防御的刀枪攻击时按节奏防御或弹开，在确认收招后反击。敌人拉远且实际出现钩绳提示时，可利用钩绳重新接近；没有提示时不要假设随时能勾。出现危险动作需单独判断，避免把通用防御建议套给所有招式。' } },
  { ...reviewed, id: 'GYO-FIRECRACKER', encounter: 'gyoubu', title: '可选爆竹方法', sourceId: 'wiki-gyoubu', section: 'Strategy Writeup', requiredTool: 'firecracker', levels: {
    2: '你已确认爆竹当前可用，可将其作为干扰战马、创造空当的可选方法。',
    3: '在接近且有安全使用机会时使用爆竹，观察战马是否受到影响后再短暂反击。不要连续无条件施放，也不假设每次都能产生相同控制效果；纸人不足或无法使用时改回普通交战方法。' } }
];
export function retrieveCards(id: EncounterId, level: 1 | 2 | 3, options: GuideOptions) {
  return cards.filter(card => card.encounter === id && !card.id.endsWith('-LOCATION') && card.levels[level] && (!card.requiredTool || options[card.requiredTool] === 'usable'));
}
