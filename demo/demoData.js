export const demoScene = Object.freeze({
  game: '余烬之境', location: '遗忘山谷 · 灰烬祭坛', boss: '缄默守望者',
  summary: '你正在挑战「缄默守望者」。连续受挫，可能还没有找到进攻节奏。',
  navigation: '沿北侧石阶前往旧营地。红圈是补给点，可整理装备后再来挑战。此路线仅为演示示意。',
});

const hints = Object.freeze([
  '先观察 Boss 连续攻击结束后的短暂停顿，不要急着反击。',
  '保持中距离，等连续挥击结束、动作收势后再尝试反击。',
  '保持中距离观察起手；连招期间优先闪避，最后一击结束后反击 1–2 次，再拉开距离。重复观察攻击节奏，不要贪刀。',
]);

export const hintMeta = Object.freeze([
  { title: '方向暗示', subtitle: '一点提醒，自己发现', icon: 'spark' },
  { title: '具体方法', subtitle: '需要时，再靠近一步', icon: 'compass' },
  { title: '完整解法', subtitle: '最后一层，由你决定', icon: 'route' },
]);

// Replace this provider to integrate a future backend. No network or API keys here.
// A real provider must also enforce authorization for each requested hint level.
export const demoHintProvider = Object.freeze({
  async analyzeScene() {
    await new Promise(resolve => setTimeout(resolve, 900));
    return demoScene;
  },
  async getHint(level) {
    if (!Number.isInteger(level) || level < 1 || level > 3) throw new RangeError('提示等级必须为 1–3');
    return hints[level - 1];
  },
});
