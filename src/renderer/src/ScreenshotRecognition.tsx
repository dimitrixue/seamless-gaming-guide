import React, { useRef, useState } from 'react';
import type { GuideCatalog, ImageROI, LocationHypothesis, RegionKind, Shot, Snapshot } from '../../shared/types';

const regionNames = { minimap: '小地图', place: '地名', quest: '任务栏' };
export const categoryNames = { entrance: '找入口', mechanism: '解谜 / 机关', navigation: '找路', quest: '任务', boss: 'Boss / 战斗', collection: '收集', build: '配装' };
interface Props {
  shot: Shot; state: Snapshot; catalog?: GuideCatalog; recognizing: boolean;
  onRegions: (rois: ImageROI[]) => void; onRecognize: () => void;
  onConfirm: (candidate_id: string, floor_id: string | null) => void;
}
export function ScreenshotRecognition({ shot, state, catalog, recognizing, onRegions, onRecognize, onConfirm }: Props) {
  const [kind, setKind] = useState<RegionKind>('place'), [draft, setDraft] = useState<ImageROI | null>(null);
  const start = useRef<{ x: number; y: number } | null>(null);
  function point(e: React.PointerEvent<HTMLDivElement>) {
    const box = e.currentTarget.getBoundingClientRect();
    return { x: Math.max(0, Math.min(1, (e.clientX - box.left) / box.width)), y: Math.max(0, Math.min(1, (e.clientY - box.top) / box.height)) };
  }
  function rectangle(e: React.PointerEvent<HTMLDivElement>): ImageROI {
    const end = point(e), begin = start.current!;
    return { kind, x: Math.min(begin.x, end.x), y: Math.min(begin.y, end.y), width: Math.abs(begin.x - end.x), height: Math.abs(begin.y - end.y) };
  }
  return <section className="context-box guide-context recognition-box" aria-label="截图观察与候选确认">
    <h3>读取截图，确认候选地图</h3>
    <p>可选：选择区域类型后，在图中拖动框选，帮助读清小地图、地名或任务文字。点击识别会将全图与已选区域发送到 DeepSeek；先读取线索，再由你确认地点。</p>
    <label>框选区域<select aria-label="框选区域类型" value={kind} onChange={e => setKind(e.target.value as RegionKind)}>{Object.entries(regionNames).map(([id,name]) => <option key={id} value={id}>{name}</option>)}</select></label>
    <div className="roi-image" aria-label="拖动框选截图区域" onPointerDown={e => {
      if (e.button !== 0) return;
      start.current = point(e); e.currentTarget.setPointerCapture(e.pointerId); setDraft(null);
    }} onPointerMove={e => { if (start.current) setDraft(rectangle(e)); }} onPointerUp={e => {
      if (!start.current) return;
      const roi = rectangle(e); start.current = null; setDraft(null);
      if (roi.width >= 0.005 && roi.height >= 0.005) onRegions([...state.rois.filter(r => r.kind !== kind), roi]);
    }} onPointerCancel={() => { start.current = null; setDraft(null); }}>
      <img src={shot.preview} alt="区域选择用截图" draggable={false}/>
      {[...state.rois.filter(r => !draft || r.kind !== draft.kind), ...(draft ? [draft] : [])].map(r => <div key={r.kind} className={`roi-rect roi-${r.kind}`} style={{ left: `${r.x*100}%`, top: `${r.y*100}%`, width: `${r.width*100}%`, height: `${r.height*100}%` }}><span>{regionNames[r.kind]}</span></div>)}
    </div>
    <div className="roi-actions">{state.rois.map(r => <button key={r.kind} onClick={() => onRegions(state.rois.filter(item => item.kind !== r.kind))}>清除{regionNames[r.kind]}框选</button>)}<button className="subtle-button" disabled={state.busy} onClick={onRecognize}>{recognizing ? '正在读取截图…' : '识别截图中的地图'}</button></div>
    {state.recognition && <div className="recognition-result" role="status">
      <p>{state.recognition.message}</p>
      <details><summary>查看观察原文与推断（{state.recognition.observations.length} 条）</summary><ul>{state.recognition.observations.map(o => <li key={o.id}><b>{o.inferred ? '推断' : '文字转录'} · {o.region === 'full' ? '全图' : regionNames[o.region]}</b>：{o.text}</li>)}</ul></details>
      {state.recognition.candidates.map(c => <Candidate key={c.id} candidate={c} catalog={catalog} busy={state.busy} confirmed={state.location_confirmation?.candidate_id === c.id} onConfirm={onConfirm}/>)}
    </div>}
    <small>{state.location_confirmation ? `地点来源：${state.location_confirmation.source === 'candidate' ? '玩家确认截图候选' : '玩家手动选择'}。` : '地点尚未确认。'} 候选不会自动写入攻略检索条件；没有清晰线索时保留 unknown。可在下方随时纠正。</small>
  </section>;
}
function Candidate({ candidate: c, catalog, busy, confirmed, onConfirm }: { candidate: LocationHypothesis; catalog?: GuideCatalog; busy: boolean; confirmed: boolean; onConfirm: Props['onConfirm'] }) {
  const [floor, setFloor] = useState(c.floor_id ?? '');
  const map = catalog?.maps.find(m => m.id === c.map_id);
  return <article className="location-candidate"><h4>{catalog?.games.find(g => g.id === c.game_id)?.name} · {map?.name} · {c.floor_id ? map?.floors.find(f => f.id === c.floor_id)?.name : '楼层未知'}</h4><ul>{c.reasons.map((r,i) => <li key={i}>{r}</li>)}</ul>
    <label>确认候选楼层<select aria-label={`候选楼层 ${c.id}`} value={floor} onChange={e => setFloor(e.target.value)}><option value="">未知 / 稍后确认</option>{map?.floors.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}</select></label>
    <button className="subtle-button" disabled={busy} onClick={() => onConfirm(c.id, floor || null)}>{confirmed ? '已确认，可重新确认' : '确认此地图与所选楼层'}</button>
  </article>;
}
