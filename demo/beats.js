export const beats = Object.freeze([
  { id: 'gameplay', title: '困在同一场战斗', caption: '第 12 次倒下。你只想得到一点方向。', note: '先让观众看见：深夜、卡关，以及不想被剧透的玩家。', seconds: 12, level: 0 },
  { id: 'summoned', title: '一键呼出，无需切屏', caption: '探索还在继续，向导已经在身边。', note: '按下呼出键，助手在游戏旁出现。当前识别使用本地模拟数据。', seconds: 12, level: 0 },
  { id: 'hint1', title: '先给方向，保留发现', caption: '有时候，你需要的只是一点提醒。', note: '第一层只给观察方向，让玩家自己发现突破口。', seconds: 12, level: 1 },
  { id: 'hint2', title: '再多一点，由你决定', caption: '需要更具体的方法？再主动揭示一层。', note: '第二层给出应对方法；每次操作只解锁一级。', seconds: 13, level: 2 },
  { id: 'hint3', title: '完整解法，留到最后', caption: '攻略的深度，始终由玩家掌握。', note: '只有玩家主动走到第三层，才会看到完整的操作步骤。', seconds: 16, level: 3 },
  { id: 'mapFocus', title: '给出方向，也指引行动', caption: '从「我该怎么办」，到「下一步去哪」。', note: '点击地图红圈，展示示意导航。位置和路线均为虚构。', seconds: 13, level: 3 },
  { id: 'closing', title: '探索的乐趣，留给你', caption: '让每个玩家卡关时，身边都有一位引路人。', note: '引路人。卡关不求人，攻略不剧透。', seconds: 12, level: 3 },
]);

export const defaultDeaths = 12;
export function initialState(mode = 'roadshow') {
  return { mode, beat: 0, level: 0, open: false, deaths: defaultDeaths, analyzing: false, navigation: false };
}

// Pure transition function: the presentation order and reveal ceiling live here.
export function transition(state, action) {
  switch (action.type) {
    case 'MODE': return initialState(action.mode === 'free' ? 'free' : 'roadshow');
    case 'NEXT': {
      if (state.mode !== 'roadshow') return state;
      const beat = Math.min(beats.length - 1, state.beat + 1);
      return { ...state, beat, level: beats[beat].level, open: beat > 0, analyzing: false, navigation: beat === 5 };
    }
    case 'PREVIOUS': {
      if (state.mode !== 'roadshow') return state;
      const beat = Math.max(0, state.beat - 1);
      return { ...state, beat, level: beats[beat].level, open: beat > 0, analyzing: false, navigation: beat === 5 };
    }
    case 'RESET': return state.mode === 'free'
      ? { ...initialState('free'), open: true, level: 1 }
      : initialState();
    case 'REVEAL':
      if (state.analyzing) return state;
      if (state.mode === 'roadshow') return transition(state, { type: 'NEXT' });
      return { ...state, open: true, level: !state.open ? Math.max(1, state.level) : Math.min(3, state.level + 1) };
    case 'CLOSE': return state.mode === 'free' ? { ...state, open: false, navigation: false } : state;
    case 'DEATH': return { ...state, deaths: state.deaths + 1 };
    case 'ANALYZE_START': return { ...state, analyzing: true, level: 0, navigation: false, open: true };
    case 'ANALYZE_DONE': return { ...state, analyzing: false, level: 1, beat: state.mode === 'roadshow' ? 2 : state.beat };
    case 'ANALYZE_ERROR': return { ...state, analyzing: false };
    case 'MAP': return { ...state, navigation: !state.navigation };
    default: return state;
  }
}
