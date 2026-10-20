import { beats, defaultDeaths, initialState, transition } from './demo/beats.js';
import { demoHintProvider, demoScene, hintMeta } from './demo/demoData.js';

const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const app = $('#app');
let state = initialState();
let analysisToken = 0;
let timerHandle = null;
let elapsed = 0;

function esc(value) {
  return String(value).replace(/[&<>'"]/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[char]));
}

function renderHints() {
  const list = $('#hint-list');
  const level = Math.min(3, state.level);
  list.replaceChildren();
  hintMeta.forEach((meta, index) => {
    const unlocked = index < level;
    const card = document.createElement('article');
    card.className = `hint-card ${unlocked ? 'unlocked' : 'locked'} ${unlocked && index === level - 1 ? 'current just-revealed' : ''}`;
    card.setAttribute('aria-label', unlocked ? `第 ${index + 1} 层提示，已解锁` : `第 ${index + 1} 层提示，已锁定`);
    const icon = unlocked ? 'i-spark' : 'i-lock';
    card.innerHTML = `<div class="hint-card-header"><span class="hint-level">L${index + 1}</span><h4>${esc(meta.title)}</h4><svg class="card-status"><use href="#${icon}"/></svg></div>`;
    if (unlocked) {
      // Hints are requested only after their level has been authorized by state.
      demoHintProvider.getHint(index + 1).then(text => {
        const paragraph = document.createElement('p');
        paragraph.className = 'hint-content';
        paragraph.textContent = text;
        card.append(paragraph);
      });
    } else {
      const lock = document.createElement('div');
      lock.className = 'locked-description';
      lock.innerHTML = `<span>${esc(meta.subtitle)}</span><span>再按一次揭示</span>`;
      card.append(lock);
    }
    list.append(card);
  });
}

function renderRail() {
  const rail = $('#beat-rail');
  rail.replaceChildren();
  beats.forEach((beat, index) => {
    const segment = document.createElement('div');
    segment.className = `beat-segment ${index === state.beat ? 'active' : ''} ${index < state.beat ? 'complete' : ''}`;
    segment.innerHTML = `<i></i><span>${String(index + 1).padStart(2, '0')}</span>`;
    rail.append(segment);
  });
}

function render() {
  const beat = beats[state.beat];
  app.dataset.mode = state.mode;
  app.dataset.beat = beat.id;
  app.dataset.open = String(state.open);
  $('#death-count').textContent = state.deaths;
  $('#beat-index').innerHTML = `${String(state.beat + 1).padStart(2, '0')} <em>/ 07</em>`;
  $('#beat-title').textContent = state.mode === 'free' ? '自由体验 · 自己决定提示深度' : beat.title;
  $('#beat-caption').textContent = state.mode === 'free' ? '按 G 呼出助手，再按 G 逐层揭示。' : beat.caption;
  $('#speaker-note').textContent = state.mode === 'free' ? '自由体验：试试按 G、记录阵亡，或点击地图。' : beat.note;
  $('#level-label').textContent = `${Math.min(3, state.level)} / 3 已揭示`;
  $('#hint-progress').querySelectorAll('i').forEach((bar, index) => bar.classList.toggle('active', index < state.level));
  $('#analysis-status').textContent = state.analyzing ? '正在分析画面…' : '场景已就绪';
  $('#scene-summary').textContent = state.analyzing ? '正在读取这一次挑战的本地模拟场景，请稍候。' : demoScene.summary;
  $('#navigation-note').hidden = !state.navigation;
  $('#navigation-note').textContent = demoScene.navigation;
  $('#reveal-label').textContent = state.analyzing ? '分析中…' : state.level >= 3 ? '已看到完整解法' : state.open ? `揭示第 ${state.level + 1} 层提示` : '给我一点提示';
  $('#reveal-button').disabled = state.analyzing || state.level >= 3;
  $('#reveal-key').textContent = state.mode === 'free' ? 'G' : 'Space';
  $('#next-button').disabled = state.beat >= beats.length - 1 || state.mode === 'free';
  $('#previous-button').disabled = state.beat <= 0 || state.mode === 'free';
  $$('.mode-switch button').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.mode === state.mode)));
  $('#keyboard-note').innerHTML = state.mode === 'free' ? '<kbd>G</kbd> 呼出 / 揭示 <kbd>R</kbd> 重置 <kbd>Esc</kbd> 收起' : '<kbd>Space</kbd> 下一幕 <kbd>←</kbd> 上一幕 <kbd>R</kbd> 重置';
  $('#summon-key').textContent = state.mode === 'free' ? 'G' : 'Space';
  $('#summon-button').setAttribute('aria-label', state.open ? '打开助手面板' : '呼出引路人');
  $('#closing-brand').hidden = state.beat !== beats.length - 1 || state.mode === 'free';
  $('#assistant').toggleAttribute('inert', !state.open);
  renderHints();
  renderRail();
}

function announce(message) {
  $('#announcer').textContent = message;
}

function showToast(message) {
  const toast = $('#toast');
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => { toast.hidden = true; }, 2500);
}

function setState(action) {
  const previous = state;
  state = transition(state, action);
  render();
  if (action.type === 'NEXT' && state.beat !== previous.beat) announce(`已进入第 ${state.beat + 1} 幕：${beats[state.beat].title}`);
  if (action.type === 'REVEAL' && state.level !== previous.level) announce(`第 ${state.level} 层提示已揭示`);
}

async function analyze() {
  const token = ++analysisToken;
  setState({ type: 'ANALYZE_START' });
  try {
    await demoHintProvider.analyzeScene();
    if (token === analysisToken) {
      setState({ type: 'ANALYZE_DONE' });
      showToast('场景分析完成：已恢复到第一层提示。');
    }
  } catch {
    if (token === analysisToken) {
      setState({ type: 'ANALYZE_ERROR' });
      showToast('模拟分析未完成，请重试。');
    }
  }
}

function openAssistant() {
  if (!state.open) setState({ type: 'REVEAL' });
  $('#assistant').focus({ preventScroll: true });
}

function handlePrimary() {
  if (state.mode === 'roadshow') setState({ type: 'NEXT' });
  else if (!state.open) setState({ type: 'REVEAL' });
  else if (state.level < 3) setState({ type: 'REVEAL' });
}

function toggleTimer() {
  if (timerHandle) {
    clearInterval(timerHandle);
    timerHandle = null;
    $('#timer-button').textContent = '▷';
    return;
  }
  $('#timer-button').textContent = 'Ⅱ';
  timerHandle = setInterval(() => {
    elapsed = Math.min(90, elapsed + 1);
    const minutes = String(Math.floor(elapsed / 60)).padStart(2, '0');
    const seconds = String(elapsed % 60).padStart(2, '0');
    $('#timer-value').textContent = `${minutes}:${seconds}`;
    if (elapsed >= 90) {
      clearInterval(timerHandle);
      timerHandle = null;
      $('#timer-button').textContent = '↻';
      $('#timer').classList.add('is-over');
      showToast('90 秒路演计时结束。');
    }
  }, 1000);
}

$$('.mode-switch button').forEach(button => button.addEventListener('click', () => {
  if (button.dataset.mode !== state.mode) {
    setState({ type: 'MODE', mode: button.dataset.mode });
    showToast(button.dataset.mode === 'free' ? '已切换到自由体验：按 G 开始。' : '已切换到路演模式：按 Space 推进。');
  }
}));
$('#next-button').addEventListener('click', () => setState({ type: 'NEXT' }));
$('#previous-button').addEventListener('click', () => setState({ type: 'PREVIOUS' }));
$('#reset-button').addEventListener('click', () => { setState({ type: 'RESET' }); showToast(state.mode === 'free' ? '挑战已重置，提示回到第一层。' : '路演已回到第一幕。'); });
$('#reveal-button').addEventListener('click', handlePrimary);
$('#summon-button').addEventListener('click', openAssistant);
$('#resting-summon').addEventListener('click', openAssistant);
$('#collapse-button').addEventListener('click', () => setState({ type: 'CLOSE' }));
$('#death-button').addEventListener('click', () => { setState({ type: 'DEATH' }); showToast(`已记录一次阵亡：${state.deaths} 次。`); });
$('#analyze-button').addEventListener('click', analyze);
$('#map-button').addEventListener('click', () => { setState({ type: 'MAP' }); if (!state.navigation) showToast('红圈目标：旧营地补给点。'); });
$('#timer-button').addEventListener('click', toggleTimer);
$('#fullscreen-button').addEventListener('click', async () => {
  try { if (!document.fullscreenElement) await document.documentElement.requestFullscreen(); else await document.exitFullscreen(); } catch { showToast('当前浏览器不支持全屏演示。'); }
});

const helpDialog = $('#help-dialog');
$('#help-button').addEventListener('click', () => helpDialog.showModal());
$('#help-close').addEventListener('click', () => helpDialog.close());
$('#help-start').addEventListener('click', () => helpDialog.close());
helpDialog.addEventListener('click', event => { if (event.target === helpDialog) helpDialog.close(); });

document.addEventListener('keydown', event => {
  const target = event.target;
  if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || target.isContentEditable) return;
  if (event.key === 'Escape') {
    if (helpDialog.open) { helpDialog.close(); return; }
    if (state.mode === 'free' && state.open) { setState({ type: 'CLOSE' }); return; }
    return;
  }
  if (event.key.toLowerCase() === 'r') { setState({ type: 'RESET' }); showToast(state.mode === 'free' ? '挑战已重置。' : '路演已重置。'); return; }
  if (state.mode === 'roadshow' && (event.code === 'Space' || event.key === 'ArrowRight')) { event.preventDefault(); handlePrimary(); return; }
  if (state.mode === 'roadshow' && event.key === 'ArrowLeft') { setState({ type: 'PREVIOUS' }); return; }
  if (event.key.toLowerCase() === 'g' && state.mode === 'free') { event.preventDefault(); handlePrimary(); }
});

window.addEventListener('beforeunload', () => { if (timerHandle) clearInterval(timerHandle); });
render();
