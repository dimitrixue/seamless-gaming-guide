import { describe, expect, it, vi } from 'vitest';
import { buildGuideHint, recognitionSchema, resolveEncounter, SekiroGuide } from '../src/main/services/sekiroGuide';
import type { Recognition } from '../src/main/services/sekiroGuide';
import { cards, sources, crossReferences } from '../src/main/knowledge/sekiro';
import { defaultGuideOptions } from '../src/shared/sekiro';
import { pilotManifestSchema } from '../src/shared/pilotManifest';

const options = { ...defaultGuideOptions, strategy: 'sekiro' as const };
function recognition(patch: Partial<Recognition> = {}): Recognition {
  return { game: 'sekiro', region: 'outskirts', region_evidence: ['城邑阶梯和门楼'], location_hypothesis: null, location_confidence: 'unknown', location_basis: 'unknown', location_evidence: [], scene_summary: '测试用识别结构，不是真实画面结果。', visible_evidence: ['阶梯上的敌人'], visible_text: ['赤鬼'], state: 'combat', state_evidence: ['玩家正在与有血条的敌人交战'], candidates: [{ id: 'ogre_outskirts', confidence: 'high', basis: 'name_text', evidence: ['血条赤鬼', '城邑阶梯'] }], exploration_options: [], ...patch };
}
const reply = (rec: Recognition) => new Response(JSON.stringify({ choices: [{ message: { content: JSON.stringify(rec) } }] }));

describe('盲测输入边界', () => {
  const entry = { id: 'SK-T-001', split: 'heldout', image: 'images/001.png', context: '', loadout: { flameVent: 'unknown', firecracker: 'unknown' }, levels: [1] };
  const manifest = { schemaVersion: 1, game: 'sekiro', gameVersion: '', platform: '', cases: [entry] };
  it('答案字段、重复编号、跳级、集合错配均拒绝', () => {
    expect(pilotManifestSchema.safeParse(manifest).success).toBe(true);
    for (const cases of [[{ ...entry, expectedEncounter: 'ogre_outskirts' }], [entry, entry], [{ ...entry, levels: [2] }], [{ ...entry, split: 'development' }]]) expect(pilotManifestSchema.safeParse({ ...manifest, cases }).success).toBe(false);
    expect(pilotManifestSchema.safeParse({ ...manifest, gold: {} }).success).toBe(false);
  });
});

describe('只狼知识包与条件', () => {
  it('每条卡有可查来源和待验版本标记，L1不混入后续具体方法', () => {
    expect(cards).toHaveLength(12);
    for (const card of cards) {
      expect(sources.find(s => s.id === card.sourceId)?.url).toMatch(/^https:\/\//);
      expect(card.gameVersion).toBe('not_verified');
    }
    for (const [cardId, refs] of Object.entries(crossReferences)) {
      expect(cards.some(card => card.id === cardId)).toBe(true);
      for (const ref of refs) expect(sources.some(source => source.id === ref.sourceId)).toBe(true);
    }
    const hint = buildGuideHint(recognition(), '', 1, options);
    expect(hint.grounding?.status).toBe('matched');
    expect(hint.hint_text).not.toContain('火吹筒');
    expect(hint.hint_text).not.toContain('短暂反击');
    expect(hint.hint_text).not.toMatch(/\[(?:KAW|OGR|TEN|GYO)-[A-Z-]+\]/);
    expect(hint.hint_text).not.toContain('资料建议');
    expect(hint.grounding?.evidence.map(e => e.cardId)).toEqual(['OGR-GRAB']);
  });
  it('未知或不可用忍具不会进入打法，确认可用才加入相应证据', () => {
    for (const flameVent of ['unknown', 'unavailable'] as const) {
      const hint = buildGuideHint(recognition(), '', 3, { ...options, flameVent });
      expect(hint.hint_text).not.toContain('火吹筒');
      expect(hint.grounding?.evidence.some(e => e.cardId === 'OGR-FIRE')).toBe(false);
      expect(hint.grounding?.missingConditions).toHaveLength(1);
    }
    const enabled = buildGuideHint(recognition(), '', 3, { ...options, flameVent: 'usable' });
    expect(enabled.hint_text).toContain('火吹筒');
    expect(enabled.grounding?.missingConditions).toEqual([]);
    const gyoubu = recognition({ visible_text: ['鬼庭刑部雅孝'], candidates: [{ id: 'gyoubu', confidence: 'high', basis: 'name_text', evidence: ['全名可读', '骑马战场'] }] });
    expect(buildGuideHint(gyoubu, '', 2, options).hint_text).not.toContain('爆竹');
    expect(buildGuideHint(gyoubu, '', 2, { ...options, firecracker: 'usable' }).hint_text).toContain('爆竹');
  });
  it('不把身份识别依据当成玩家攻略，且 L3 提供 L2 之外的开局选择', () => {
    const l1 = buildGuideHint(recognition({ candidates: [{ id: 'kawarada', confidence: 'high', basis: 'name_text', evidence: ['可读名称'] }], visible_text: ['河原田直盛'] }), '', 1, options);
    const l2 = buildGuideHint(recognition({ candidates: [{ id: 'kawarada', confidence: 'high', basis: 'name_text', evidence: ['可读名称'] }], visible_text: ['河原田直盛'] }), '', 2, options);
    const l3 = buildGuideHint(recognition({ candidates: [{ id: 'kawarada', confidence: 'high', basis: 'name_text', evidence: ['可读名称'] }], visible_text: ['河原田直盛'] }), '', 3, options);
    expect(l1.hint_text).not.toContain('血条');
    expect(l1.hint_text).not.toContain('城门道');
    expect(l1.grounding?.evidence.map(e => e.cardId)).not.toContain('KAW-LOCATION');
    expect(l2.hint_text).toContain('躯干压力');
    expect(l3.hint_text).toContain('还未被发现');
    expect(l3.hint_text).toContain('忍杀提示');
    expect(l3.hint_text).not.toEqual(l2.hint_text);
  });
  it.each([
    { game: 'other' }, { region: 'other' }, { region: 'unknown' }, { region_evidence: [] },
    { state: 'unknown' }, { state_evidence: [] },
    { candidates: [] }, { visible_text: ['无法读清'] },
    { candidates: [{ id: 'ogre_outskirts', confidence: 'high', basis: 'appearance_only', evidence: ['巨大敌人'] }] },
    { candidates: [{ id: 'ogre_outskirts', confidence: 'medium', basis: 'name_text', evidence: ['赤鬼'] }] },
    { candidates: [{ id: 'ogre_outskirts', confidence: 'high', basis: 'player_context', evidence: ['玩家说的'] }] },
    { candidates: [{ id: 'ogre_outskirts', confidence: 'high', basis: 'location_and_appearance', evidence: ['巨大敌人'] }] },
    { candidates: [{ id: 'kawarada', confidence: 'high', basis: 'location_and_appearance', evidence: ['铠甲', '城门'] }, { id: 'tenzen', confidence: 'medium', basis: 'appearance_only', evidence: ['铠甲'] }] }
  ])('不确定、错地点或非战斗时不生成确定打法：%j', patch => {
    const rec = recognitionSchema.parse({ ...recognition(), ...patch });
    const hint = buildGuideHint(rec, '', 1, options);
    expect(hint.grounding?.status).not.toBe('matched');
    expect(hint.grounding?.evidence).toEqual([]);
    expect(hint.follow_up_question).toBeTruthy();
    expect(hint.hint_text).not.toContain('反击');
  });
  it('没有Boss名称和血条时仍提供探索位置推测与逐层多选项；字幕不能抬高位置置信度', () => {
    const rec = recognition({
      region: 'unknown', region_evidence: [], state: 'exploration', state_evidence: ['画面中没有锁定的敌人，玩家正在移动'],
      candidates: [], visible_text: [], visible_evidence: ['前方有一段向上的石阶', '右侧可见一处发光拾取物', '左侧路径转入岩壁阴影'],
      location_hypothesis: 'Ashina Outskirts 一处通往高地的石阶', location_confidence: 'high', location_basis: 'environment_only', location_evidence: ['前方有一段向上的石阶'],
      exploration_options: [
        { kind: 'main_route', title: '沿石阶观察前路', action: '先走到石阶上方确认是否接回主路。', evidence: ['前方有一段向上的石阶'] },
        { kind: 'optional_exploration', title: '查看右侧拾取物', action: '靠近前先观察周围敌人，再判断是否安全拾取。', evidence: ['右侧可见一处发光拾取物'] },
        { kind: 'prepare_or_backtrack', title: '检查左侧岔路', action: '只走到入口确认是否可通行，遇到危險再退回。', evidence: ['左侧路径转入岩壁阴影'] },
        { kind: 'interact_or_collect', title: '不相关选项', action: '不应出现。', evidence: ['字幕里提到了商人'] }
      ]
    });
    const l1 = buildGuideHint(rec, '', 1, options), l2 = buildGuideHint(rec, '', 2, options), l3 = buildGuideHint(rec, '', 3, options);
    expect(l1.navigation?.location).toContain('Ashina Outskirts');
    expect(l1.navigation?.confidence).toBe('low');
    expect(l1.navigation?.options).toHaveLength(1);
    expect(l2.navigation?.options).toHaveLength(1);
    expect(l3.navigation?.options).toHaveLength(1);
    expect(l1.navigation?.options[0]?.title).not.toBe(l2.navigation?.options[0]?.title);
    expect(l2.navigation?.options[0]?.title).not.toBe(l3.navigation?.options[0]?.title);
    expect(l3.navigation?.options.some(option => option.title === '不相关选项')).toBe(false);
    expect(l3.grounding?.status).toBe('exploration_guidance');
    const subtitleOnly = buildGuideHint({ ...rec, location_basis: 'video_context', location_evidence: [], location_confidence: 'high' }, '', 1, options);
    expect(subtitleOnly.navigation?.confidence).toBe('unknown');
    expect(subtitleOnly.follow_up_question).toBeTruthy();
    const readableLocation = buildGuideHint({ ...rec, location_basis: 'readable_text', visible_text: ['苇名城 城邑'], visible_evidence: [...rec.visible_evidence, '苇名城 城邑'], location_evidence: ['苇名城 城邑'], location_confidence: 'high' }, '', 1, options);
    expect(readableLocation.navigation?.confidence).toBe('high');
    const unmatchedText = buildGuideHint({ ...rec, location_basis: 'readable_text', visible_text: ['鬼佛'], visible_evidence: [...rec.visible_evidence, '苇名城 城邑'], location_evidence: ['苇名城 城邑'], location_confidence: 'high' }, '', 1, options);
    expect(unmatchedText.navigation?.confidence).toBe('low');
    const landmarkPair = buildGuideHint({ ...rec, location_basis: 'visible_landmark', visible_evidence: [...rec.visible_evidence, '画面中可见城门楼', '远处可见鬼佛雕像'], location_evidence: ['画面中可见城门楼', '远处可见鬼佛雕像'], location_confidence: 'high' }, '', 1, options);
    expect(landmarkPair.navigation?.confidence).toBe('medium');
  });
  it('屋顶俯瞰城门雪地战场时定位鬼形部战场上方，并同时给出开战与回头准备分支', () => {
    const landmarks = ['玩家站在高处瓦屋顶边缘', '俯瞰下方积雪的城门前大场地', '雪地战场可见木栅栏、两座木望楼与篝火'];
    const rec = recognition({
      location_node: 'gyoubu_battleground_overlook', region: 'outskirts', region_evidence: ['城门前的苇名城战场'],
      location_hypothesis: '苇名城城门前的雪地战场上方', location_confidence: 'high', location_basis: 'visible_landmark',
      location_evidence: landmarks, visible_evidence: landmarks, visible_text: [], state: 'exploration',
      state_evidence: ['玩家站在屋顶上俯瞰战场'], candidates: [], exploration_options: []
    });
    const l1 = buildGuideHint(rec, '', 1, options), l2 = buildGuideHint(rec, '', 2, options), l3 = buildGuideHint(rec, '', 3, options);
    expect(l1.navigation?.location).toContain('鬼形部战场上方屋顶');
    expect(l1.navigation?.confidence).toBe('medium');
    expect(l1.navigation?.options.map(option => option.title)).toEqual(['沿安全落点下到鬼形部战场', '回头确认爆竹与补给']);
    expect(l1.hint_text).toContain('不要从高处盲目直跳');
    expect(l1.hint_text).toContain('爆竹可干扰战马');
    expect(l1.grounding?.evidence.map(item => item.cardId)).toEqual(['GYO-LOCATION', 'GYO-FIRECRACKER']);
    expect(l2.navigation?.options[0]?.title).toContain('接近并触发战斗');
    expect(l3.navigation?.options[0]?.title).toContain('检查可见的落脚路线');
    const playerHudOnly = buildGuideHint({ ...rec, state: 'combat', state_evidence: ['画面只显示玩家自己的血量槽'] }, '', 1, options);
    expect(playerHudOnly.navigation?.location).toContain('鬼形部战场上方屋顶');
    const insufficient = buildGuideHint({ ...rec, location_evidence: landmarks.slice(0, 2) }, '', 1, options);
    expect(insufficient.navigation?.location).not.toContain('鬼形部战场上方');
  });
  it('明确的玩家身份背景可以使用，但单个猜测不能冒充确认', () => {
    const rec = recognition({ candidates: [{ id: 'ogre_outskirts', confidence: 'high', basis: 'player_context', evidence: ['玩家给出名称'] }] });
    expect(resolveEncounter(rec, '城邑赤鬼，正在战斗').id).toBe('ogre_outskirts');
    expect(resolveEncounter(rec, '这个怎么打').id).toBeUndefined();
    expect(resolveEncounter(rec, '这不是赤鬼').id).toBeUndefined();
    expect(resolveEncounter(rec, '这是不是赤鬼？').id).toBeUndefined();
  });
});

describe('识别调用、缓存与取消', () => {
  it('一张截图只识别一次，后续层级本地检索；背景或图片变化重新识别', async () => {
    const fetcher = vi.fn(async (_input: string, _init?: RequestInit) => reply(recognition()));
    const guide = new SekiroGuide(); const signal = new AbortController().signal;
    const first = await guide.analyze('sk-test', 'data:image/jpeg;base64,YQ==', '', 1, options, signal, fetcher);
    const next = await guide.analyze('sk-test', 'data:image/jpeg;base64,YQ==', '', 2, options, signal, fetcher);
    expect(first.grounding?.recognitionCached).toBe(false);
    expect(next.grounding?.recognitionCached).toBe(true);
    expect(fetcher).toHaveBeenCalledTimes(1);
    const body = JSON.parse(fetcher.mock.calls[0]![1]!.body as string);
    expect(JSON.parse(body.messages[1].content[0].text).task).toBe('sekiro_recognition');
    expect(JSON.stringify(body)).not.toContain('OGR-FIRE');
    await guide.analyze('sk-test', 'data:image/jpeg;base64,YQ==', '新背景', 1, options, signal, fetcher);
    await guide.analyze('sk-test', 'data:image/jpeg;base64,Yg==', '', 1, options, signal, fetcher);
    expect(fetcher).toHaveBeenCalledTimes(3);
    guide.clear();
    await guide.analyze('sk-test', 'data:image/jpeg;base64,YQ==', '', 1, options, signal, fetcher);
    expect(fetcher).toHaveBeenCalledTimes(4);
  });
  it('无密钥、坏格式、取消均不转成成功，不缓存取消结果', async () => {
    const guide = new SekiroGuide(); const controller = new AbortController();
    const invalid = vi.fn(async () => new Response(JSON.stringify({ choices: [{ message: { content: '{}' } }] })));
    await expect(guide.analyze(undefined, 'image', '', 1, options, controller.signal, invalid)).rejects.toThrow('配置');
    expect(invalid).not.toHaveBeenCalled();
    await expect(guide.analyze('sk-test', 'image', '', 1, options, controller.signal, invalid)).rejects.toThrow('识别返回格式');
    const canceled = vi.fn(async () => { controller.abort(); return reply(recognition()); });
    await expect(guide.analyze('sk-test', 'image', '', 1, options, controller.signal, canceled)).rejects.toThrow('取消');
    const valid = vi.fn(async () => reply(recognition()));
    const hint = await guide.analyze('sk-test', 'image', '', 1, options, new AbortController().signal, valid);
    expect(valid).toHaveBeenCalledTimes(1); expect(hint.grounding?.recognitionCached).toBe(false);
  });
});
