import type { Hint } from '../../shared/types';
export function offlineHint(level: number): Hint {
  const hints = [
    ['先找画面中的视觉线索', '注意画面中的路线、地形和界面提示。先观察，再决定下一步。'],
    ['把线索转成一个小尝试', '选一个眼前的目标，在安全的位置试一种做法，再观察变化。'],
    ['建立逐步验证的路线', '先确认目标和状态，再尝试一条可行路线。一次只调整一个动作，观察结果后继续。']
  ][level - 1];
  return { scene_summary: '离线模拟 · 尚未由 AI 读取截图。此处仅演示分析面板与逐级提示流程。', visible_evidence: ['离线模式未识别画面内容，以下均为固定演示文案。'], confidence: 'low', is_stuck: 'uncertain', hint_level: level, hint_title: hints[0], hint_text: hints[1], uncertainty_note: '离线模拟不调用 API，不提供针对当前游戏的已验证建议。', follow_up_question: null };
}
