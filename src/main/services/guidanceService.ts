import type { EvidenceBundle, GameContext, GuidanceResult, Hint } from '../../shared/types';
import { GuideRepository } from './guideRepository';
import { retrieveGuides } from './retrievalService';
import { checkApplicability } from './applicabilityService';
import { UserError } from './errors';
import { routeIntent } from './intentRouter';

export type GroundedGenerator = (bundle: EvidenceBundle, level: number, previous: Hint[], signal: AbortSignal) => Promise<Hint>;
export class GuidanceService {
  constructor(private readonly repository: GuideRepository) {}
  async generate(context: GameContext, level: number, previous: Hint[], signal: AbortSignal, generator: GroundedGenerator): Promise<GuidanceResult> {
    context = this.repository.validateContext(context);
    if (![1, 2, 3].includes(level)) throw new UserError('提示等级无效。');
    const route = routeIntent(context.question, context.category);
    const missing = (['game_id', 'map_id', 'floor_id', 'question'] as const).filter(key => !context[key] && (route.requires_location || (key !== 'map_id' && key !== 'floor_id')))
      .map(id => ({ id, question: ({ game_id: '请选择游戏。', map_id: '请手动确认地图；未知地图不会使用默认区域。', floor_id: '请确认当前楼层。', question: '请输入你要解决的问题。' })[id] }));
    if (missing.length) return { status: 'needs_context', message: '补充信息后再生成提示，本次不消耗等级。', missing_conditions: missing };
    const chunks = retrieveGuides(this.repository, context);
    if (!chunks.length) return { status: 'no_evidence', message: route.requires_location ? '本地攻略库没有与当前地图、楼层和问题匹配的证据，请核对问题或更换素材。' : '配装问题无需地图定位；本地库尚无匹配的配装证据。请确认游戏版本与装备需求，或补充攻略素材。', missing_conditions: [] };
    const applicable = checkApplicability(this.repository, context, chunks);
    // If any candidate branch is still unknown, clarify before choosing a branch.
    if (applicable.missing.length) return { status: 'needs_context', message: '攻略的适用条件尚未确认，本次不消耗等级。', missing_conditions: applicable.missing };
    if (!applicable.usable.length) return { status: 'no_evidence', message: '已知版本或任务条件与攻略不符，没有可直接执行的适用攻略。', missing_conditions: [] };
    const bundle: EvidenceBundle = { context, corpus_version: this.repository.version, chunks: applicable.usable, evidence_ids: applicable.usable.map(c => c.chunk_id) };
    signal.throwIfAborted();
    const hint = await generator(structuredClone(bundle), level, previous, signal);
    signal.throwIfAborted();
    if (hint.hint_level !== level || !hint.evidence_ids?.length || new Set(hint.evidence_ids).size !== hint.evidence_ids.length
      || hint.evidence_ids.some(id => !bundle.evidence_ids.includes(id))) throw new UserError('提示引用无效或超出本次适用证据，请重试。');
    // Titles, summaries and source previews are program-owned to preserve spoiler boundaries.
    const grounded: Hint = { ...hint, hint_title: ['观察方向', '尝试方法', '完整步骤'][level - 1],
      scene_summary: route.requires_location ? '基于玩家确认的地图、楼层与任务状态检索；截图候选不直接作为已确认位置。' : '按游戏与配装问题检索通用证据，无需地图定位。',
      visible_evidence: ['使用本地攻略中经条件检查的当前层摘要。'], missing_conditions: [],
      citations: hint.evidence_ids.map(id => {
        const chunk = this.repository.chunk(id)!; const source = this.repository.source(chunk.source_id);
        return { evidence_id: id, label: level < 3 ? '攻略依据（来源详情在 L3 展示）' : source.title,
          url: level < 3 ? null : source.url, excerpt: chunk.layers[String(level) as '1' | '2' | '3'] };
      }) };
    return { status: 'ready', hint: grounded, evidence_ids: bundle.evidence_ids, corpus_version: bundle.corpus_version };
  }
}
