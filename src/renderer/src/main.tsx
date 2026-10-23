import React, { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Compass, ArrowUpRight, ChevronRight, Settings, ImagePlus, ScanLine, LockKeyhole, RotateCcw, X, Check, Eye, EyeOff, LoaderCircle, Maximize2, Sparkles, MapPin, ShieldCheck, CircleHelp, Trash2, Unplug } from 'lucide-react';
import type { GameContext, GuideCatalog, ImageROI, KeyStatus, Mode, Result, Shot, Snapshot } from '../../shared/types';
import { categoryNames, ScreenshotRecognition } from './ScreenshotRecognition';
import { PositionMap } from './PositionMap';
import './styles.css';
const api = window.yinduren;
const empty: Snapshot = { selected: null, mode: 'real', hints: [], busy: false, elapsed: null, context: null, guidance: null, evidence_ids: [], corpus_version: null, rois: [], recognition: null, location_confirmation: null, intent: null, localization: null, spatial_advice: null };
const emptyContext: GameContext = { game_id: null, map_id: null, floor_id: null, version: null, category: null, question: '', task_state: {} };
function unwrap<T>(result: Result<T>): T { if (!result.ok) throw new Error(result.error); return result.data; }
const levels = ['方向暗示', '具体方法', '完整解法'];
function App() {
  const [shots, setShots] = useState<Shot[]>([]), [current, setCurrent] = useState<Snapshot>(empty);
  const [mode, setMode] = useState<Mode>('real'), [key, setKey] = useState<KeyStatus>();
  const [error, setError] = useState(''), [notice, setNotice] = useState(''), [settings, setSettings] = useState(false);
  const [context, setContext] = useState<GameContext>(emptyContext), [catalog, setCatalog] = useState<GuideCatalog>();
  const [recognizing, setRecognizing] = useState(false);
  const [positionConditions, setPositionConditions] = useState<string[]>([]);
  const [roadshow, setRoadshow] = useState(false), [expanded, setExpanded] = useState(false);
  const generation = useRef(0), contextRef = useRef<GameContext>(emptyContext), contextSync = useRef<Promise<void>>(Promise.resolve());
  const shot = shots.find(s => s.id === current.selected), latest = current.hints.at(-1), busy = current.busy;
  useEffect(() => {
    if (!api) { setError('请使用 Electron 桌面应用启动此界面。'); return; }
    void (async () => {
      try {
        const gallery = unwrap(await api.gallery()); setShots(gallery.shots); setNotice(gallery.warnings.join(' '));
        setKey(unwrap(await api.keyStatus())); setCatalog(unwrap(await api.guideCatalog()));
        if (gallery.shots[0]) setCurrent(unwrap(await api.select(gallery.shots[0].id, 'real')));
        setCurrent(unwrap(await api.updateContext(emptyContext)));
      } catch (e) { setError((e as Error).message); }
    })();
  }, []);
  async function select(s: Shot, nextMode = mode) {
    setRecognizing(false);
    const ticket = ++generation.current; setError(''); setContext(emptyContext); contextRef.current = emptyContext;
    setCurrent({ ...empty, selected: s.id, mode: nextMode });
    contextSync.current = (async () => {
      try { unwrap(await api.select(s.id, nextMode)); const result = unwrap(await api.updateContext(emptyContext)); if (ticket === generation.current) setCurrent(result); }
      catch (e) { if (ticket === generation.current) setError((e as Error).message); }
    })();
    await contextSync.current;
  }
  function updateContext(next: GameContext) {
    setRecognizing(false);
    const ticket = ++generation.current; setError(''); setContext(next); contextRef.current = next;
    setCurrent(s => ({ ...s, context: next, busy: false, hints: [], elapsed: null, guidance: null, evidence_ids: [], corpus_version: null, recognition: null, localization: null, spatial_advice: null }));
    contextSync.current = (async () => {
      try { const result = unwrap(await api.updateContext(next)); if (ticket === generation.current) setCurrent(result); }
      catch (e) { if (ticket === generation.current) setError((e as Error).message); throw e; }
    })();
    void contextSync.current.catch(() => {});
  }
  function adopt(result: Snapshot) {
    setCurrent(result);
    if (result.context) { setContext(result.context); contextRef.current = result.context; }
  }
  function updateRegions(rois: ImageROI[]) {
    const ticket = ++generation.current; setError(''); setRecognizing(false);
    setCurrent(s => ({ ...s, rois, busy: false, recognition: null, hints: [], guidance: null, evidence_ids: [], corpus_version: null, elapsed: null, localization: null, spatial_advice: null }));
    contextSync.current = (async () => {
      try { const result = unwrap(await api.updateRegions(rois)); if (ticket === generation.current) adopt(result); }
      catch (e) { if (ticket === generation.current) setError((e as Error).message); throw e; }
    })();
    void contextSync.current.catch(() => {});
  }
  async function recognize() {
    if (busy || !shot || mode !== 'real') return;
    const ticket = ++generation.current; setError(''); setRecognizing(true);
    if (current.location_confirmation?.source === 'candidate') {
      const next = { ...contextRef.current, map_id: null, floor_id: null, task_state: {} };
      setContext(next); contextRef.current = next;
      setCurrent(s => ({ ...s, context: next, location_confirmation: null }));
    }
    setCurrent(s => ({ ...s, busy: true, recognition: null, hints: [], guidance: null, evidence_ids: [], corpus_version: null, elapsed: null, localization: null, spatial_advice: null }));
    try {
      await contextSync.current; if (ticket !== generation.current) return;
      const result = unwrap(await api.recognize()); if (ticket === generation.current) adopt(result);
    } catch (e) {
      if (ticket === generation.current) { setError((e as Error).message); setCurrent(s => ({ ...s, busy: false })); if ((e as Error).message.includes('配置密钥')) setSettings(true); }
    } finally { if (ticket === generation.current) setRecognizing(false); }
  }
  async function confirmLocation(candidate_id: string, floor_id: string | null) {
    const ticket = ++generation.current; setError('');
    try { await contextSync.current; if (ticket !== generation.current) return; const result = unwrap(await api.confirmLocation({ candidate_id, floor_id })); if (ticket === generation.current) adopt(result); }
    catch (e) { if (ticket === generation.current) setError((e as Error).message); }
  }
  async function changeMode(nextMode: Mode) { setMode(nextMode); if (shot) await select(shot, nextMode); }
  async function spatialAction(action: () => Promise<Result<Snapshot>>, running = false, clearPosition = running) {
    const ticket = ++generation.current; setError('');
    setCurrent(s => ({ ...s, busy: running, localization: clearPosition ? null : s.localization, spatial_advice: null, hints: clearPosition ? [] : s.hints }));
    try { await contextSync.current; if (ticket !== generation.current) return; const result = unwrap(await action()); if (ticket === generation.current) adopt(result); }
    catch (e) { if (ticket === generation.current) { setError((e as Error).message); setCurrent(s => ({ ...s, busy: false })); } }
  }
  async function analyze(restart = false) {
    if ((mode === 'offline' && !shot) || busy) return;
    const ticket = ++generation.current;
    setError(''); setCurrent(s => ({ ...s, busy: true, hints: restart ? [] : s.hints, elapsed: restart ? null : s.elapsed }));
    try {
      await contextSync.current;
      if (ticket !== generation.current) return;
      const result = unwrap(await api.analyze({ restart })); if (ticket === generation.current) adopt(result);
    } catch (e) { if (ticket === generation.current) { setError((e as Error).message); setCurrent(s => ({ ...s, busy: false })); if ((e as Error).message.includes('配置密钥')) setSettings(true); } }
  }
  async function cancel() { generation.current++; setRecognizing(false); await api.cancel(); setCurrent(s => ({ ...s, busy: false })); setNotice('请求已取消，可以手动重试。'); }
  async function importImages() {
    try { const result = unwrap(await api.importImages()); setShots(s => [...s, ...result.shots]); setNotice(result.warnings.join(' ')); if (result.shots[0]) await select(result.shots[0]); }
    catch (e) { setError((e as Error).message); }
  }
  async function remove(s: Shot) {
    try { unwrap(await api.remove(s.id)); setShots(shots.filter(item => item.id !== s.id)); if (shot?.id === s.id) { const next = shots.find(item => item.id !== s.id); if (next) await select(next); else { generation.current++; setCurrent(empty); } } }
    catch (e) { setError((e as Error).message); }
  }
  return <div className={`app ${roadshow ? 'presentation' : ''}`}>
    <header className="topbar">
      <div className="brand"><span className="brand-symbol"><Compass size={26}/></span><div><b>引路人</b><small>YINDUREN</small></div><span className="version">0.3 / DEMO</span></div>
      <nav className="mode-switch" aria-label="分析模式"><button className={mode === 'real' ? 'active' : ''} onClick={() => changeMode('real')}><Sparkles size={14}/>真实 AI 模式</button><button className={mode === 'offline' ? 'active' : ''} onClick={() => changeMode('offline')}><Unplug size={14}/>离线模拟演示</button></nav>
      <div className="top-actions"><button className="key-state" onClick={() => setSettings(true)}><i className={key?.configured ? 'online' : ''}/>{key?.configured ? 'API 已配置' : '配置 API Key'}<Settings size={15}/></button><button className={`icon-button ${roadshow ? 'on' : ''}`} title="切换路演模式" aria-label="切换路演模式" onClick={() => setRoadshow(!roadshow)}><Maximize2 size={17}/></button></div>
    </header>
    <div className="intro"><div><span className="eyebrow">YOUR NEXT MOVE, YOUR DISCOVERY.</span><h1>卡关不求人，<em>攻略不剧透。</em></h1><p>从一张游戏截图开始。需要多少提示，由你决定。</p></div><div className="intro-note"><ShieldCheck size={21}/><span>保留探索的乐趣<small>每次只揭示你主动选择的一层</small></span></div></div>
    {mode === 'offline' && <div className="offline-banner"><Unplug size={16}/>离线模拟演示 · 未调用 API · 摘要和提示为固定文案，不代表当前截图的真实分析。</div>}
    {(error || notice) && <div className={`message ${error ? 'error' : ''}`} role={error ? 'alert' : 'status'}><span>{error || notice}</span><button aria-label="关闭消息" onClick={() => { setError(''); setNotice(''); }}><X size={15}/></button></div>}
    <main className="workspace">
      <section className="visual-column">
        <div className="section-heading"><div><span className="eyebrow">01 / SCREENSHOT LIBRARY</span><h2>选择你的冒险切片 <span>{shots.length.toString().padStart(2,'0')}</span></h2></div><button className="subtle-button" onClick={importImages}><ImagePlus size={16}/>导入本地截图</button></div>
        <div className="preview">
          {shot ? <><img className="main-shot" src={shot.preview} alt={shot.title}/><div className="preview-label"><span><i/>{mode === 'offline' ? '离线模拟 · 本地截图' : '本地真实游戏截图'}</span><button aria-label="放大截图" onClick={() => setExpanded(true)}><Maximize2 size={16}/></button></div><div className="preview-bottom"><div><small>{shot.game} / {shot.category}</small><h2>{shot.title}</h2></div><span>{shot.width} × {shot.height}<small>保留完整画面 · 预览按比例缩放</small></span></div></> : <div className="empty-preview"><ImagePlus size={44}/><h2>把你的冒险带进来</h2><p>导入 PNG、JPEG 或 WebP 游戏截图，最大 15 MiB。</p><button onClick={importImages}>导入本地截图</button></div>}
        </div>
        {shot && <div className="source-note"><ShieldCheck size={13}/><span>素材来源：{shot.source} · {shot.license}</span></div>}
        <div className="gallery" aria-label="截图图库">{shots.map((s, index) => <div className={`shot-card ${s.id === shot?.id ? 'selected' : ''}`} key={s.id}><button onClick={() => select(s)} aria-pressed={s.id === shot?.id}><div className="thumbnail"><img src={s.preview} alt={s.title}/><span>{String(index+1).padStart(2,'0')}</span>{s.id === shot?.id && <i><Check size={12}/></i>}</div><small>{s.game} · {s.category}</small><strong>{s.title}</strong></button>{s.imported && <button className="remove" aria-label={`移除 ${s.title}`} onClick={() => remove(s)}><Trash2 size={13}/></button>}</div>)}</div>
        {shot && mode === 'real' && <ScreenshotRecognition key={shot.id} shot={shot} state={current} catalog={catalog} recognizing={recognizing} onRegions={updateRegions} onRecognize={() => void recognize()} onConfirm={(id,floor) => void confirmLocation(id,floor)}/>}
        {mode === 'real' && <PositionMap state={current} shot={shot} catalog={catalog} onConditions={setPositionConditions} onLocalize={input => void spatialAction(() => api.localize(input), true)} onRoute={id => void spatialAction(() => api.routeTo(id))} onInvalidate={() => void spatialAction(() => api.invalidatePosition(), false, true)}/>}
        <section className="context-box guide-context" aria-label="地图与问题">
          <h3>确认地图，再获取攻略</h3><p>首批覆盖 Java 原版 1.21.1 的三个自然结构。可确认截图候选或手动纠正；安装适用底图后可单独匹配小地图位置。</p>
          <div className="context-grid">
            <label>游戏<select aria-label="游戏" value={context.game_id ?? ''} onChange={e => updateContext({ ...emptyContext, question: context.question, game_id: e.target.value || null })}><option value="">未知 / 请选择</option>{catalog?.games.map(g => <option key={g.id} value={g.id}>{g.name}</option>)}</select></label>
            <label>版本<select aria-label="版本" value={context.version ?? ''} onChange={e => updateContext({ ...contextRef.current, version: e.target.value || null })}><option value="">未知</option>{catalog?.games.find(g => g.id === context.game_id)?.versions.map(v => <option key={v}>{v}</option>)}<option value="other">其他版本（暂无适用素材）</option></select></label>
            <label>地图 / 结构<select aria-label="地图" value={context.map_id ?? ''} onChange={e => updateContext({ ...contextRef.current, map_id: e.target.value || null, floor_id: null, task_state: {} })}><option value="">未知 / 请选择</option>{catalog?.maps.filter(m => m.game_id === context.game_id).map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</select></label>
            <label>楼层<select aria-label="楼层" value={context.floor_id ?? ''} onChange={e => updateContext({ ...contextRef.current, floor_id: e.target.value || null, task_state: {} })}><option value="">未知 / 请选择</option>{catalog?.maps.find(m => m.id === context.map_id)?.floors.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}</select></label>
            <label>问题门类<select aria-label="问题门类" value={context.category ?? ''} onChange={e => updateContext({ ...contextRef.current, category: (e.target.value || null) as GameContext['category'] })}><option value="">自动判断 / 不确定时扩大检索</option>{Object.entries(categoryNames).map(([id,name]) => <option key={id} value={id}>{name}</option>)}</select></label>
          </div>
          <label htmlFor="question">你想解决什么问题？</label><textarea id="question" value={context.question} maxLength={1000} onChange={e => updateContext({ ...contextRef.current, question: e.target.value })} placeholder="例如：入口在哪？通道里的陷阱怎么处理？"/>
          {current.intent && <p className="intent-route">问题门类：{current.intent.categories.map(id => categoryNames[id]).join('、') || 'unknown / 保留全部门类'}。{current.intent.requires_location ? '位置类问题需要确认地图与楼层。' : '配装问题无需地图定位。'} 自动分类只用于召回排序，也可手动纠正。当前素材覆盖找入口与机关两类。</p>}
          <div className="task-state">{catalog?.conditions.filter(c => ['vanilla', 'intact', 'phase'].includes(c.id) || positionConditions.includes(c.id) || c.id in context.task_state || (current.guidance?.status !== 'ready' && current.guidance?.missing_conditions.some(m => m.id === c.id))).map(c => <label key={c.id}>{c.label}<select aria-label={c.label} value={context.task_state[c.id] ?? ''} onChange={e => { const task_state = { ...contextRef.current.task_state }; if (e.target.value) task_state[c.id] = e.target.value; else delete task_state[c.id]; updateContext({ ...contextRef.current, task_state }); }}><option value="">未知</option>{c.values.map(v => <option key={v.id} value={v.id}>{v.label}</option>)}</select></label>)}</div>
          <small>每次修改地图、问题、框选或状态都会取消旧请求并清空提示。识别只在点击时发送截图；生成提示时发送确认信息、问题和当前层攻略摘要。</small>
        </section>
      </section>
      <aside className="assistant" aria-label="分层游戏指引">
        <div className="assistant-heading"><span className="brand-symbol"><Compass size={22}/></span><div><h2>为下一步，点一盏灯</h2><p>{mode === 'offline' ? '离线模拟 · 固定演示文案' : '截图候选 / 手动确认 · 证据提示'}</p></div><span className="model-tag">{mode === 'offline' ? 'OFFLINE' : 'DEEPSEEK'}</span></div>
        {current.guidance && current.guidance.status !== 'ready' && <section className="guidance-message" role="status"><h3>{current.guidance.status === 'needs_context' ? '需要补充信息' : '没有适用证据'}</h3><p>{current.guidance.message}</p><ul>{current.guidance.missing_conditions.map(m => <li key={m.id}>{m.question}</li>)}</ul></section>}
        <section className="scene-summary"><div className="row"><h3><ScanLine size={15}/>攻略依据</h3><span className={`status-pill ${busy ? 'loading' : ''}`}>{busy ? '正在分析' : latest ? (mode === 'offline' ? '离线模拟' : '分析完成') : '等待分析'}</span></div><p>{latest?.scene_summary ?? '先确认游戏、地图、楼层和问题。信息不足时先追问，证据充足后只生成当前层提示。'}</p>{latest && <><ul className="evidence">{latest.visible_evidence.map((e,i) => <li key={i}>{e}</li>)}</ul><div className="confidence"><span>置信度：{{ low:'低', medium:'中', high:'高' }[latest.confidence]}</span><span>是否卡关：{{yes:'可能',no:'未见明显证据',uncertain:'无法确认'}[latest.is_stuck]}</span></div><p className="uncertainty">{latest.uncertainty_note}</p>{latest.follow_up_question && <p className="uncertainty">补充信息：{latest.follow_up_question}</p>}</>}</section>
        <section className="ladder"><div className="row"><h3>提示的深浅，你说了算</h3><span className="level-count">{current.hints.length} / 3</span></div><div className="progress">{levels.map((_,i) => <i className={current.hints.length > i ? 'filled' : ''} key={i}/>)}</div><div className="hint-list">{levels.map((title,i) => {
          const hint = current.hints[i]; const loading = busy && !recognizing && i === current.hints.length;
          return <article className={`hint-card ${hint ? 'revealed' : ''} ${loading ? 'pending' : ''}`} key={title}><div className="row"><span className="level">L{i+1}</span><h4>{hint?.hint_title ?? title}</h4>{hint ? <Check size={14}/> : loading ? <LoaderCircle className="spin" size={14}/> : <LockKeyhole size={14}/>}</div>{hint ? <><p>{hint.hint_text}</p>{hint.citations?.map((c,index) => <details className="citation" key={c.evidence_id}><summary>{`依据 ${index+1} · ${c.label}`}</summary><p>{c.excerpt}</p>{c.url && <><small>{c.evidence_id}</small><p className="source-url">{c.url}</p></>}</details>)}</> : <p className="locked-text">{loading ? '正在检查适用攻略，只生成当前层级…' : ['观察的方向，而非谜底。','多一点思路，少一点绕路。','准备好了，再走到答案面前。'][i]}</p>}</article>;
        })}</div></section>
        <div className="analysis-controls"><button className="primary" onClick={() => analyze(false)} disabled={(mode === 'offline' && !shot) || busy || current.hints.length >= 3}>{busy ? <LoaderCircle size={17} className="spin"/> : <Sparkles size={17}/>}<span>{busy ? (recognizing ? '正在读取截图' : `正在生成 L${current.hints.length+1}`) : current.hints.length === 0 ? '获取地图提示' : current.hints.length < 3 ? `揭示下一层 · L${current.hints.length+1}` : '三级提示已全部揭示'}</span>{!busy && <ChevronRight size={17}/>}</button><div className="control-meta"><span>{current.elapsed !== null ? (mode === 'real' ? `本层请求 ${(current.elapsed/1000).toFixed(1)} 秒` : '离线模拟 · 未发起请求') : '每层单独请求，不预先生成答案'}</span>{busy ? <button onClick={cancel}>取消请求</button> : <button disabled={mode === 'offline' && !shot} onClick={() => analyze(true)}><RotateCcw size={12}/>重新分析</button>}</div></div>
        <section className="map-card"><div className="row"><h3><MapPin size={14}/>下一步的方向</h3><span>{current.localization?.status === 'located' ? '截图位置' : '尚未定位'}</span></div><p>在左侧“小地图定位与附近目标”中查看真实底图、误差圈和条件路线。位置建议需主动展开。</p></section>
        <p className="panel-note"><CircleHelp size={13}/>单张截图可能不足以判断机制与进度。模型可能误判；这不是实时游戏识别。</p>
      </aside>
    </main>
    <footer><span><Compass size={13}/>探索的乐趣，留给你。</span><span>{shot?.title ?? '尚未选择截图'} <i/> {mode === 'offline' ? '离线模拟' : 'DeepSeek 证据提示'} <i/> 本地桌面 DEMO</span></footer>
    {settings && <SettingsDialog status={key} onClose={() => setSettings(false)} onStatus={setKey}/>}
    {expanded && shot && <div className="lightbox" role="dialog" aria-modal="true" aria-label="截图大图" onClick={() => setExpanded(false)}><button autoFocus aria-label="关闭大图" onClick={() => setExpanded(false)} onKeyDown={e => { if (e.key === 'Escape') setExpanded(false); }}><X/></button><img src={shot.preview} alt={shot.title}/><p>{shot.title} · {shot.width} × {shot.height}</p></div>}
  </div>;
}
function SettingsDialog({ status, onClose, onStatus }: { status?: KeyStatus; onClose: () => void; onStatus: (s: KeyStatus) => void }) {
  const [value, setValue] = useState(''), [show, setShow] = useState(false), [working, setWorking] = useState(false), [message, setMessage] = useState('');
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => { const previous = document.activeElement as HTMLElement; panel.current?.querySelector('input')?.focus(); return () => previous?.focus(); }, []);
  async function perform(action: 'save' | 'clear' | 'test' | 'save-test') {
    setWorking(true); setMessage('');
    try {
      if (action === 'save' || action === 'save-test') { onStatus(unwrap(await api.saveKey(value))); setValue(''); setMessage('密钥已保存。'); }
      if (action === 'clear') { onStatus(unwrap(await api.clearKey())); setValue(''); setMessage('密钥已清除。'); }
      if (action === 'test' || action === 'save-test') { const result = unwrap(await api.testConnection()); setMessage(`真实 API 连接成功，用时 ${(result.elapsed/1000).toFixed(1)} 秒。`); }
    } catch (e) { setMessage((e as Error).message); }
    finally { setWorking(false); }
  }
  return <div className="dialog-backdrop"><div className="settings-dialog" ref={panel} role="dialog" aria-modal="true" aria-labelledby="settings-title" onKeyDown={e => {
    if (e.key === 'Escape' && !working) onClose();
    if (e.key === 'Tab') { const items = [...panel.current!.querySelectorAll<HTMLElement>('button:not(:disabled),input:not(:disabled)')]; const first = items[0], last = items.at(-1); if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last?.focus(); } else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first?.focus(); } }
  }}><div className="row"><span className="eyebrow">DEEPSEEK / API SETTINGS</span><button className="icon-button" disabled={working} aria-label="关闭设置" onClick={onClose}><X size={19}/></button></div><h2 id="settings-title">给引路人，接上灵感。</h2><p>密钥由桌面主进程管理。生成攻略提示时，将确认信息、问题和当前层攻略摘要发送至 DeepSeek。</p><label htmlFor="api-key">DeepSeek API Key <span>{status?.configured ? '已配置' : '未配置'}</span></label><div className="key-input"><input id="api-key" type={show ? 'text' : 'password'} autoComplete="off" spellCheck={false} value={value} onChange={e => setValue(e.target.value)} placeholder="sk-…（保存后不会回显）" disabled={working}/><button aria-label={show ? '隐藏密钥' : '显示密钥'} onClick={() => setShow(!show)}>{show ? <EyeOff size={18}/> : <Eye size={18}/>}</button></div><div className="storage-note"><ShieldCheck size={17}/><span>{status?.storage === 'encrypted' ? '已使用 Windows 安全存储加密保存。' : status?.storage === 'environment' ? '当前密钥来自开发环境变量，仅主进程可读。' : status?.secureAvailable ? '支持系统安全存储，保存时会加密。' : '安全存储不可用，密钥仅在本次进程内保留。'}<small>不会写入前端、浏览器存储或日志。</small></span></div><p className="endpoint">api.deepseek.com / chat/completions<br/>模型：deepseek-flash · JPEG / PNG / WebP</p><div className="settings-buttons"><button className="subtle-button" disabled={working || !status?.configured} onClick={() => perform('clear')}>清除密钥</button><button className="subtle-button" disabled={working || !status?.configured} onClick={() => perform('test')}>测试连接</button><button className="primary" disabled={working || !value.trim()} onClick={() => perform('save-test')}>{working ? <LoaderCircle size={16} className="spin"/> : <Check size={16}/>}保存并测试</button></div><p className="test-note">保存并测试 / 测试连接将发起一次真实 API 请求，可能产生少量费用。</p>{message && <div className="settings-message" role="status">{message}</div>}</div></div>;
}
class ErrorBoundary extends React.Component<{ children: React.ReactNode }, { failed: boolean }> {
  state = { failed: false }; static getDerivedStateFromError() { return { failed: true }; }
  render() { return this.state.failed ? <div className="fatal"><h1>界面暂时无法显示</h1><p>请关闭并重新启动引路人。本地原始截图不会受到影响。</p></div> : this.props.children; }
}
createRoot(document.getElementById('root')!).render(<ErrorBoundary><App/></ErrorBoundary>);
