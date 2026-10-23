import type { RecognitionResult } from '../../shared/types';
export interface RecognitionSample {
  session_id: string; screenshot_id: string; split: 'train' | 'calibration' | 'test';
  truth: { map_id: string; floor_id: string | null } | null;
  result: RecognitionResult;
  // Only program-owned automatic acceptance belongs here, never a user confirmation.
  auto_confirmed: { map_id: string; floor_id: string | null } | null;
}
export function evaluateRecognition(samples: RecognitionSample[]) {
  const sessions = new Map<string,string>(), frames = new Map<string,string>();
  for (const s of samples) {
    for (const [index, id] of [[sessions, s.session_id], [frames, s.screenshot_id]] as const) {
      if (index.has(id) && index.get(id) !== s.split) throw new Error('同一会话或原图不能跨评测集合，裁剪与相邻帧必须跟随原会话。');
      index.set(id,s.split);
    }
  }
  const test = samples.filter(s => s.split === 'test');
  const known = test.filter(s => s.truth !== null), floors = known.filter(s => s.truth!.floor_id !== null);
  const unknown = test.filter(s => s.truth === null), accepted = test.filter(s => s.auto_confirmed !== null);
  const rate = (n: number, d: number) => d ? n/d : null;
  const matches = (a: { map_id: string; floor_id: string | null } | undefined | null, b: RecognitionSample['truth']) => !!a && !!b && a.map_id === b.map_id && (b.floor_id === null || a.floor_id === b.floor_id);
  return {
    samples: test.length, known_maps: known.length, known_floors: floors.length, unknown_maps: unknown.length,
    map_top1: rate(known.filter(s => s.result.candidates[0]?.map_id === s.truth!.map_id).length, known.length),
    map_floor_top1: rate(floors.filter(s => matches(s.result.candidates[0],s.truth)).length,floors.length),
    candidate_recall: rate(known.filter(s => s.result.candidates.some(c => c.map_id === s.truth!.map_id)).length,known.length),
    map_floor_candidate_recall: rate(floors.filter(s => s.result.candidates.some(c => matches(c,s.truth))).length,floors.length),
    automatic_confirmation_coverage: rate(accepted.length,test.length),
    incorrect_confirmation_rate: rate(accepted.filter(s => !matches(s.auto_confirmed,s.truth)).length,accepted.length),
    unknown_rejection_rate: rate(unknown.filter(s => s.result.status === 'unknown').length,unknown.length),
    accepted: accepted.length,
    note: '分母为零时指标为 null。当前版本只提供候选，不自动确认；不能据此推断真实截图识别准确率。'
  };
}
