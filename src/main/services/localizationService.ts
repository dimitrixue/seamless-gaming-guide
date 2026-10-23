import type { LocalizationInput, LocalizationResult, MapPoint } from '../../shared/types';

// Small, bounded same-basemap matcher. Image coordinates: x right, y down.
// This is a similarity transform, not a perspective/world-coordinate estimator.
export interface Raster { width: number; height: number; pixels: Uint8Array }
interface Feature extends MapPoint { descriptor: number[] }
interface Match { a: Feature; b: Feature }
interface Transform { a: number; b: number; x: number; y: number }
export interface MatchCandidate { pack_id: string; pack_version: string; raster: Raster }
export interface LocalizationJob { screenshot_id: string; minimap: Raster; input: LocalizationInput; candidates: MatchCandidate[] }
function sample(r: Raster, x: number, y: number) {
  x = Math.round(x); y = Math.round(y);
  return x < 0 || y < 0 || x >= r.width || y >= r.height ? 0 : r.pixels[y * r.width + x];
}
function features(r: Raster, player?: MapPoint, circular = false, limit = 300): Feature[] {
  const result: Feature[] = [];
  const valid = (x: number, y: number, margin: number) => x > margin && y > margin && x < r.width - margin && y < r.height - margin
    && (!player || Math.hypot(x - player.x, y - player.y) > 14)
    && (!circular || Math.hypot(x - r.width / 2, y - r.height / 2) < Math.min(r.width, r.height) / 2 - margin);
  const corners: (MapPoint & { score: number })[] = [];
  for (let y = 16; y < r.height - 16; y += 3) for (let x = 16; x < r.width - 16; x += 3) {
    if (!valid(x, y, 16)) continue;
    let xx = 0, xy = 0, yy = 0;
    for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) {
      const gx = sample(r, x + dx + 1, y + dy) - sample(r, x + dx - 1, y + dy);
      const gy = sample(r, x + dx, y + dy + 1) - sample(r, x + dx, y + dy - 1);
      xx += gx * gx; xy += gx * gy; yy += gy * gy;
    }
    const score = (xx + yy - Math.hypot(xx - yy, 2 * xy)) / 2;
    if (score > 2000) corners.push({ x, y, score });
  }
  corners.sort((a, b) => b.score - a.score);
  const chosen: MapPoint[] = [];
  for (const c of corners) {
    if (chosen.some(p => Math.hypot(c.x - p.x, c.y - p.y) < 9)) continue;
    chosen.push(c); if (chosen.length >= limit) break;
  }
  for (const c of chosen) for (const scale of [0.75, 1, 1.5, 2]) {
    if (!valid(c.x, c.y, 12 * scale)) continue;
    const hist = Array<number>(36).fill(0);
    for (let dy = -8; dy <= 8; dy++) for (let dx = -8; dx <= 8; dx++) {
      const x = c.x + dx * scale, y = c.y + dy * scale;
      const gx = sample(r, x + scale, y) - sample(r, x - scale, y), gy = sample(r, x, y + scale) - sample(r, x, y - scale);
      const angle = (Math.atan2(gy, gx) + 2 * Math.PI) % (2 * Math.PI);
      hist[Math.floor(angle * 36 / (2 * Math.PI))] += Math.hypot(gx, gy) * Math.exp(-(dx * dx + dy * dy) / 64);
    }
    const angle = (hist.indexOf(Math.max(...hist)) + .5) * 2 * Math.PI / 36;
    const cos = Math.cos(angle), sin = Math.sin(angle), d = Array<number>(128).fill(0);
    for (let v = -8; v < 8; v++) for (let u = -8; u < 8; u++) {
      const x = c.x + (cos * u - sin * v) * scale, y = c.y + (sin * u + cos * v) * scale;
      const gx = sample(r, x + scale, y) - sample(r, x - scale, y), gy = sample(r, x, y + scale) - sample(r, x, y - scale);
      const bin = Math.floor(((Math.atan2(gy, gx) - angle + 4 * Math.PI) % (2 * Math.PI)) * 8 / (2 * Math.PI));
      d[(Math.floor((v + 8) / 4) * 4 + Math.floor((u + 8) / 4)) * 8 + bin] += Math.hypot(gx, gy);
    }
    let norm = Math.hypot(...d);
    if (!norm) continue;
    for (let i = 0; i < d.length; i++) d[i] = Math.min(.2, d[i] / norm);
    norm = Math.hypot(...d);
    result.push({ x: c.x, y: c.y, descriptor: d.map(v => v / norm) });
  }
  return result;
}
function project(t: Transform, p: MapPoint): MapPoint { return { x: t.a * p.x - t.b * p.y + t.x, y: t.b * p.x + t.a * p.y + t.y }; }
function fit(matches: Match[]): Transform | null {
  if (matches.length < 2) return null;
  const n = matches.length;
  const ax = matches.reduce((s, m) => s + m.a.x, 0) / n, ay = matches.reduce((s, m) => s + m.a.y, 0) / n;
  const bx = matches.reduce((s, m) => s + m.b.x, 0) / n, by = matches.reduce((s, m) => s + m.b.y, 0) / n;
  let a = 0, b = 0, den = 0;
  for (const m of matches) { const x = m.a.x - ax, y = m.a.y - ay, u = m.b.x - bx, v = m.b.y - by; a += x * u + y * v; b += x * v - y * u; den += x * x + y * y; }
  if (den < 100) return null;
  a /= den; b /= den;
  if (Math.hypot(a, b) < .35 || Math.hypot(a, b) > 3) return null;
  return { a, b, x: bx - a * ax + b * ay, y: by - b * ax - a * ay };
}
function match(query: Feature[], target: Feature[]): Match[] {
  const matches: (Match & { distance: number })[] = [];
  for (const a of query) {
    const byPoint = new Map<string, { b: Feature; distance: number }>();
    for (const b of target) {
      let distance = 0;
      for (let i = 0; i < 128; i++) distance += (a.descriptor[i] - b.descriptor[i]) ** 2;
      const key = `${b.x},${b.y}`;
      if (!byPoint.has(key) || byPoint.get(key)!.distance > distance) byPoint.set(key, { b, distance });
    }
    const best = [...byPoint.values()].sort((a, b) => a.distance - b.distance);
    if (best.length >= 2 && best[0].distance < .6 && best[0].distance < .6 * best[1].distance) matches.push({ a, b: best[0].b, distance: best[0].distance });
  }
  // Scale variants at one corner must never count as independent support.
  matches.sort((a,b) => a.distance - b.distance);
  const usedQuery = new Set<string>(), usedTarget = new Set<string>();
  return matches.filter(m => {
    const a = `${m.a.x},${m.a.y}`, b = `${m.b.x},${m.b.y}`;
    if (usedQuery.has(a) || usedTarget.has(b)) return false;
    usedQuery.add(a); usedTarget.add(b); return true;
  });
}
export function localize(job: LocalizationJob): LocalizationResult {
  const base: LocalizationResult = { status: 'unknown', screenshot_id: job.screenshot_id, observed_at: new Date().toISOString(), pack_id: null, pack_version: null, point: null, error_radius: null,
    message: '未通过几何验证；请调整小地图框选、确认玩家标记，或继续使用区域级攻略。', metrics: null };
  if (!job.candidates.length) return { ...base, message: '当前游戏、地图、楼层与版本没有适用底图包，仍可使用区域级攻略。' };
  const q = job.minimap, player = { x: job.input.player.x * q.width, y: job.input.player.y * q.height };
  const query = features(q, player, job.input.circular, 160);
  const accepted: LocalizationResult[] = [];
  for (const candidate of job.candidates) {
    const matches = match(query, features(candidate.raster));
    let best: Match[] = [];
    const alternatives: { transform: Transform; count: number }[] = [];
    // Deterministic RANSAC over bounded feature pairs; no unbounded random loop.
    for (let i = 0; i < matches.length; i++) for (let j = i + 1; j < matches.length; j++) {
      if (Math.hypot(matches[i].a.x - matches[j].a.x, matches[i].a.y - matches[j].a.y) < 25) continue;
      const t = fit([matches[i], matches[j]]); if (!t) continue;
      const inliers = matches.filter(m => { const p = project(t, m.a); return Math.hypot(p.x - m.b.x, p.y - m.b.y) <= 4; });
      if (inliers.length >= 8) {
        const point = project(t, player), prior = alternatives.find(a => { const p = project(a.transform, player); return Math.hypot(p.x - point.x, p.y - point.y) < 12; });
        if (prior) { if (inliers.length > prior.count) { prior.transform = t; prior.count = inliers.length; } }
        else { alternatives.push({ transform: t, count: inliers.length }); alternatives.sort((a,b) => b.count - a.count); if (alternatives.length > 16) alternatives.pop(); }
      }
      if (inliers.length > best.length) best = inliers;
    }
    let t = fit(best); if (!t) continue;
    best = best.filter(m => { const p = project(t!, m.a); return Math.hypot(p.x - m.b.x, p.y - m.b.y) <= 4; });
    t = fit(best); if (!t) continue;
    const uniqueTargets = new Set(best.map(m => `${m.b.x},${m.b.y}`)).size;
    const xs = best.map(m => m.a.x), ys = best.map(m => m.a.y);
    const coverage = (Math.max(...xs) - Math.min(...xs)) * (Math.max(...ys) - Math.min(...ys)) / (q.width * q.height);
    const rmse = Math.sqrt(best.reduce((s, m) => { const p = project(t!, m.a); return s + (p.x - m.b.x) ** 2 + (p.y - m.b.y) ** 2; }, 0) / best.length);
    const quadrants = new Set(best.map(m => `${m.a.x > player.x},${m.a.y > player.y}`)).size;
    if (best.length < 8 || uniqueTargets < 8 || best.length / matches.length < .45 || coverage < .18 || quadrants < 3 || rmse > 3) continue;
    const point = project(t, player), error = Math.max(5, 3 * rmse + 2 * Math.hypot(t.a, t.b));
    if (alternatives.some(a => { const p = project(a.transform, player); return a.count >= best.length * .8 && Math.hypot(p.x - point.x, p.y - point.y) > error * 2; })) continue;
    if (point.x < error || point.y < error || point.x + error >= candidate.raster.width || point.y + error >= candidate.raster.height) continue;
    accepted.push({ ...base, status: 'located', pack_id: candidate.pack_id, pack_version: candidate.pack_version, point, error_radius: error,
      metrics: { matches: matches.length, inliers: best.length, coverage, rmse }, message: '小地图已通过特征与相似变换验证。误差圈为保守工程估计，未经真实游戏校准；未推断朝向。' });
  }
  // Similar floors/maps remain ambiguous, even when one has a slightly higher score.
  return accepted.length === 1 ? accepted[0] : accepted.length > 1 ? { ...base, message: '多个底图通过验证，存在重复区域或楼层歧义；请人工确认或补充截图。' } : base;
}
