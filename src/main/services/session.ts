import type { GameContext, GuidanceResult, Hint, ImageROI, LocalizationResult, Mode, RecognitionResult, Snapshot, SpatialAdvice } from '../../shared/types';
import { UserError } from './errors';
import { routeIntent } from './intentRouter';
import { regionsSchema } from './imageRegions';
export class AnalysisSession {
  private generation = 0;
  private controller?: AbortController;
  private state: Snapshot = { selected: null, mode: 'real', hints: [], busy: false, elapsed: null, context: null, guidance: null, evidence_ids: [], corpus_version: null, rois: [], recognition: null, location_confirmation: null, intent: null, localization: null, spatial_advice: null };
  snapshot(): Snapshot { return structuredClone(this.state); }
  select(id: string, mode: Mode) {
    this.cancel(); this.state = { selected: id || null, mode, hints: [], busy: false, elapsed: null, context: null, guidance: null, evidence_ids: [], corpus_version: null, rois: [], recognition: null, location_confirmation: null, intent: null, localization: null, spatial_advice: null };
    return this.snapshot();
  }
  cancel() { this.generation++; this.controller?.abort(); this.controller = undefined; this.state.busy = false; }
  updateContext(context: GameContext) {
    const old = this.state.context;
    const locationChanged = !old || old.game_id !== context.game_id || old.map_id !== context.map_id || old.floor_id !== context.floor_id;
    this.cancel(); this.clearPosition(); this.state.context = structuredClone(context);
    this.state.recognition = null;
    if (locationChanged) this.state.location_confirmation = context.map_id ? { source: 'manual', screenshot_id: this.state.selected, candidate_id: null } : null;
    this.state.intent = routeIntent(context.question, context.category);
    this.clearResults(); return this.snapshot();
  }
  private invalidateCandidateLocation() {
    if (this.state.location_confirmation?.source === 'candidate' && this.state.context) {
      this.state.context.map_id = null; this.state.context.floor_id = null; this.state.context.task_state = {};
      this.state.location_confirmation = null;
    }
  }
  updateRegions(rois: ImageROI[]) {
    const parsed = regionsSchema.parse(rois);
    if (!this.state.selected) throw new UserError('请先选择截图。');
    this.cancel(); this.clearPosition(); this.state.rois = parsed; this.state.recognition = null;
    this.invalidateCandidateLocation(); this.clearResults(); return this.snapshot();
  }
  confirmLocation(candidateId: string, floorId: string | null) {
    if (this.state.busy) throw new UserError('请先等待或取消当前请求。');
    const result = this.state.recognition;
    const candidate = result?.candidates.find(c => c.id === candidateId);
    if (!candidate || result?.screenshot_id !== this.state.selected || !this.state.context) throw new UserError('候选已失效，请重新识别或手动选择地图。');
    this.cancel(); this.clearPosition();
    const sameGame = this.state.context.game_id === candidate.game_id;
    this.state.context = { ...this.state.context, game_id: candidate.game_id, map_id: candidate.map_id, floor_id: floorId,
      version: sameGame ? this.state.context.version : null, task_state: {} };
    this.state.location_confirmation = { source: 'candidate', screenshot_id: this.state.selected, candidate_id: candidate.id };
    this.clearResults(); return this.snapshot();
  }
  async recognize(provider: (signal: AbortSignal) => Promise<RecognitionResult>) {
    if (this.state.busy) throw new UserError('分析正在进行，请等待或取消。');
    if (!this.state.selected || this.state.mode !== 'real') throw new UserError('请在真实模式下选择一张截图。');
    this.clearResults(); this.clearPosition(); this.state.recognition = null; this.invalidateCandidateLocation();
    const ticket = ++this.generation;
    this.controller = new AbortController(); this.state.busy = true;
    const started = performance.now();
    try {
      const result = await provider(this.controller.signal);
      if (ticket !== this.generation || result.screenshot_id !== this.state.selected) throw new UserError('截图或上下文已改变，本次识别结果已丢弃。');
      this.state.recognition = structuredClone(result); this.state.elapsed = Math.round(performance.now() - started);
    } finally { if (ticket === this.generation) { this.state.busy = false; this.controller = undefined; } }
    return this.snapshot();
  }
  private clearResults() { this.state.hints = []; this.state.guidance = null; this.state.evidence_ids = []; this.state.corpus_version = null; this.state.elapsed = null; }
  private clearPosition() { this.state.localization = null; this.state.spatial_advice = null; }
  invalidatePosition() { this.cancel(); this.clearPosition(); this.clearResults(); return this.snapshot(); }
  setSpatialAdvice(advice: SpatialAdvice) { this.state.spatial_advice = structuredClone(advice); return this.snapshot(); }
  async localize(provider: (signal: AbortSignal) => Promise<LocalizationResult>) {
    if (this.state.busy) throw new UserError('分析正在进行，请等待或取消。');
    if (!this.state.selected || this.state.mode !== 'real' || !this.state.context?.map_id || !this.state.context.floor_id || !this.state.location_confirmation) throw new UserError('请先选择截图并确认地图与楼层。');
    this.clearPosition(); this.clearResults();
    const ticket = ++this.generation;
    this.controller = new AbortController(); this.state.busy = true;
    const started = performance.now();
    try {
      const result = await provider(this.controller.signal);
      if (ticket !== this.generation || result.screenshot_id !== this.state.selected) throw new UserError('截图或上下文已改变，本次定位结果已丢弃。');
      this.state.localization = structuredClone(result); this.state.elapsed = Math.round(performance.now() - started);
    } finally { if (ticket === this.generation) { this.state.busy = false; this.controller = undefined; } }
    return this.snapshot();
  }
  async run(restart: boolean, provider: (level: number, previous: Hint[], signal: AbortSignal) => Promise<Hint | GuidanceResult>) {
    if (this.state.busy) throw new UserError('分析正在进行，请等待或取消。');
    if (!this.state.selected && !this.state.context) throw new UserError('请先选择一张截图或填写地图上下文。');
    if (restart) this.clearResults();
    const level = this.state.hints.length + 1;
    if (level > 3) throw new UserError('已到达 L3，无法继续揭示。');
    const ticket = ++this.generation;
    this.controller = new AbortController(); this.state.busy = true;
    const started = performance.now();
    try {
      const result = await provider(level, this.snapshot().hints, this.controller.signal);
      if (ticket !== this.generation) throw new UserError('截图已切换或请求已取消，本次结果已丢弃。');
      if ('status' in result) {
        this.state.guidance = result;
        if (result.status === 'ready') {
          this.state.hints.push(result.hint); this.state.evidence_ids = [...result.evidence_ids]; this.state.corpus_version = result.corpus_version;
        } else { this.state.evidence_ids = []; this.state.corpus_version = null; }
      } else this.state.hints.push(result);
      this.state.elapsed = Math.round(performance.now() - started);
    } finally { if (ticket === this.generation) { this.state.busy = false; this.controller = undefined; } }
    return this.snapshot();
  }
}
