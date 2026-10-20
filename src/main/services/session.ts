import type { Hint, Mode, Snapshot } from '../../shared/types';
import { UserError } from './errors';
export class AnalysisSession {
  private generation = 0;
  private controller?: AbortController;
  private state: Snapshot = { selected: null, mode: 'real', hints: [], busy: false, elapsed: null };
  snapshot(): Snapshot { return structuredClone(this.state); }
  select(id: string, mode: Mode) {
    this.cancel(); this.state = { selected: id, mode, hints: [], busy: false, elapsed: null };
    return this.snapshot();
  }
  cancel() { this.generation++; this.controller?.abort(); this.controller = undefined; this.state.busy = false; }
  async run(restart: boolean, provider: (level: number, previous: Hint[], signal: AbortSignal) => Promise<Hint>) {
    if (this.state.busy) throw new UserError('分析正在进行，请等待或取消。');
    if (!this.state.selected) throw new UserError('请先选择一张截图。');
    if (restart) { this.state.hints = []; this.state.elapsed = null; }
    const level = this.state.hints.length + 1;
    if (level > 3) throw new UserError('已到达 L3，无法继续揭示。');
    const ticket = ++this.generation;
    this.controller = new AbortController(); this.state.busy = true;
    const started = performance.now();
    try {
      const hint = await provider(level, this.snapshot().hints, this.controller.signal);
      if (ticket !== this.generation) throw new UserError('截图已切换或请求已取消，本次结果已丢弃。');
      this.state.hints.push(hint); this.state.elapsed = Math.round(performance.now() - started);
      return this.snapshot();
    } finally { if (ticket === this.generation) { this.state.busy = false; this.controller = undefined; } }
  }
}
