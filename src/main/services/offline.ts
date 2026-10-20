import type { Hint } from '../../shared/types';
export function offlineHint(level: number): Hint {
  const hints = [
    ['先找画面中的视觉线索', '【离线模拟】留意 HUD、道路或地形边缘、界面文字的位置。先观察，再决定下一步。'],
    ['把线索转成一个小尝试', '【离线模拟】选择一个可见的目标，在安全位置尝试一项操作，再比较画面变化。具体操作需要结合游戏确认。'],
    ['建立逐步验证的路线', '【离线模拟】1. 记录画面中的目标与状态。2. 判断当前可行路径。3. 每次只尝试一个动作。4. 根据结果调整。这是通用展示文案，不是该截图的真实攻略。']
  ][level - 1];
  return { scene_summary: '离线模拟 · 尚未由 AI 读取截图。此处仅演示分析面板与逐级提示流程。', visible_evidence: ['离线模式未识别画面内容，以下均为固定演示文案。'], confidence: 'low', is_stuck: 'uncertain', hint_level: level, hint_title: hints[0], hint_text: hints[1], uncertainty_note: '离线模拟不调用 API，不提供针对当前游戏的已验证建议。', follow_up_question: null };
}
