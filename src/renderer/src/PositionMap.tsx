import React, { useEffect, useState } from 'react';
import type { GuideCatalog, LocalizationInput, MapPoint, MapView, Shot, Snapshot } from '../../shared/types';

export function PositionMap({ state, shot, catalog, onLocalize, onRoute, onInvalidate, onConditions }: {
  state: Snapshot; shot?: Shot; catalog?: GuideCatalog;
  onLocalize: (input: LocalizationInput) => void; onRoute: (id: string) => void; onInvalidate: () => void;
  onConditions: (ids: string[]) => void;
}) {
  const [view, setView] = useState<MapView | null>(null), [error, setError] = useState('');
  const [player, setPlayer] = useState<MapPoint | null>(null), [circular, setCircular] = useState(false), [reveal, setReveal] = useState(false);
  const [now, setNow] = useState(Date.now());
  const roi = state.rois.find(r => r.kind === 'minimap'), position = state.localization;
  const viewKey = JSON.stringify({ context: state.context, position });
  useEffect(() => { setPlayer(null); setReveal(false); }, [shot?.id, JSON.stringify(roi)]);
  useEffect(() => {
    let active = true; setView(null); setError(''); setReveal(false);
    void window.yinduren.mapView().then(result => { if (active) { if (result.ok) setView(result.data); else setError(result.error); } }).catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [viewKey]);
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(timer); }, []);
  const located = position?.status === 'located' && position.point && position.error_radius !== null && position.screenshot_id === shot?.id
    && now - Date.parse(position.observed_at) <= 300000;
  const required = new Set(view ? [view.pack, ...view.pack.pois, ...(view.pack.graph?.edges ?? [])].flatMap(p => p.prerequisites.map(c => c.condition_id)) : []);
  useEffect(() => { onConditions([...required]); }, [view, onConditions]);
  return <section className="context-box guide-context position-box" aria-label="小地图定位与附近目标">
    <h3>小地图定位与附近目标</h3>
    <p>先确认地图、楼层与版本，框选小地图，再点选玩家标记。匹配在本地完成；仅支持同底图样式，朝向仍需自行对照。</p>
    {shot && roi ? <div className="player-picker" style={{ aspectRatio: `${roi.width * shot.width} / ${roi.height * shot.height}` }} onClick={e => {
      const rect = e.currentTarget.getBoundingClientRect(); setPlayer({ x: (e.clientX - rect.left) / rect.width, y: (e.clientY - rect.top) / rect.height }); onInvalidate();
    }} role="img" aria-label="点击小地图内的玩家标记">
      <img src={shot.preview} alt="小地图原区域预览" draggable={false} style={{ width: `${100 / roi.width}%`, height: `${100 / roi.height}%`, left: `${-100 * roi.x / roi.width}%`, top: `${-100 * roi.y / roi.height}%` }}/>
      {player && <span className="player-cross" style={{ left: `${player.x * 100}%`, top: `${player.y * 100}%` }}>＋</span>}
    </div> : <p>未框选小地图。请在上方选择“小地图”并拖动框选。</p>}
    <label><input type="checkbox" checked={circular} onChange={e => { setCircular(e.target.checked); onInvalidate(); }}/> 圆形小地图（排除圆形边框以外的区域）</label>
    <div className="roi-actions"><button disabled={state.busy || !player || !roi || !state.context?.floor_id} onClick={() => player && onLocalize({ player, circular })}>匹配小地图位置</button><button onClick={onInvalidate}>已传送 / 加载 / 移动，清除位置</button></div>
    <p role="status">{position?.message ?? '尚未定位。没有适用底图时可继续使用区域级攻略。'}{position?.status === 'located' && !located && ' 位置已过期，请重新定位。'}</p>
    {error && <p role="alert">{error}</p>}
    {!view && <p>当前没有唯一适用的底图。地图包需包含素材来源、数据版本、楼层和坐标信息；首批攻略的结构名称不能充当像素底图。</p>}
    {!!required.size && <p>底图 / 路线可能需要确认：{catalog?.conditions.filter(c => required.has(c.id)).map(c => c.label).join('；')} 请在下方任务状态中选择。</p>}
    {view && <>
      <p>{view.pack.title} · 数据版本 {view.pack.version} · 坐标为底图像素</p>
      <div className="position-map"><img src={view.image} alt={view.pack.title}/><svg viewBox={`0 0 ${view.pack.width} ${view.pack.height}`} aria-label={located ? '定位点与误差圈' : '底图，尚未定位'}>
        {located && <><circle cx={position!.point!.x} cy={position!.point!.y} r={position!.error_radius!} fill="#7bdaa644" stroke="#a5f7c6"/><circle cx={position!.point!.x} cy={position!.point!.y} r={3} fill="#fff"/></>}
        {located && reveal && view.nearby.map(p => { const poi = view.pack.pois.find(item => item.id === p.id)!; return <circle key={p.id} cx={poi.point.x} cy={poi.point.y} r={4} fill="#ffcb76"><title>{p.name}</title></circle>; })}
        {located && reveal && !!state.spatial_advice?.path.length && <polyline points={state.spatial_advice.path.map(p => `${p.x},${p.y}`).join(' ')} fill="none" stroke="#ffcb76" strokeWidth={2}/>}
      </svg></div>
      {located && <><small>截图观察时间：{new Date(position!.observed_at).toLocaleTimeString()} · 误差半径约 {position!.error_radius!.toFixed(1)} 底图像素（未经实测校准） · 五分钟后需重验</small>
        <label><input type="checkbox" checked={reveal} onChange={e => setReveal(e.target.checked)}/> 显示附近目标和路线（可能包含位置剧透）</label>
        {reveal && <><p>附近仅表示几何范围相交，能否到达需检查连接和状态。</p>{view.nearby.length ? view.nearby.map(p => <div className="nearby-poi" key={p.id}><span>{p.name} · {p.min_distance.toFixed(0)}–{p.max_distance.toFixed(0)} 底图像素{p.missing.length ? ' · 条件待确认' : ''}</span><button disabled={state.busy} onClick={() => onRoute(p.id)}>查看方向 / 路线</button></div>) : <p>当前位置误差范围附近没有已记录目标。</p>}
          {state.spatial_advice && <div role="status"><p>{state.spatial_advice.message}</p>{state.spatial_advice.missing_conditions.map(c => <p key={c.id}>{c.question}</p>)}</div>}</>}
      </>}
      <small>素材来源：{view.pack.source.title} · {view.pack.source.license} · {view.pack.source.url}</small>
    </>}
  </section>;
}
