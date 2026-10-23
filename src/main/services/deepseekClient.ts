import { z } from 'zod';
import type { EvidenceBundle, Hint } from '../../shared/types';
import { UserError, statusError } from './errors';
import { groundedPrompt, systemPrompt } from './prompt';
export const ENDPOINT = 'https://api.deepseek.com/chat/completions';
export const MODEL = 'deepseek-flash';
const text = z.string().trim().min(1).max(6000);
export const hintSchema = z.object({
  scene_summary: text, visible_evidence: z.array(text).min(1).max(12),
  confidence: z.enum(['low','medium','high']), is_stuck: z.enum(['yes','no','uncertain']),
  hint_level: z.number().int().min(1).max(3), hint_title: text, hint_text: text,
  uncertainty_note: text, follow_up_question: z.string().max(1000).nullable()
});
export function parseHint(content: unknown, level: number): Hint {
  if (typeof content !== 'string' || !content.trim()) throw new UserError('模型返回了空内容，请手动重试。');
  try {
    const raw = JSON.parse(content);
    // The application owns the requested level, not the model. Some valid JSON
    // responses omit this redundant metadata; explicitly conflicting values still fail.
    if (raw && typeof raw === 'object' && !Array.isArray(raw) && raw.hint_level === undefined) raw.hint_level = level;
    const hint = hintSchema.parse(raw);
    if (hint.hint_level !== level) throw new Error();
    return hint;
  } catch { throw new UserError('模型返回格式或提示层级不正确，请手动重试。'); }
}
export type Fetcher = (input: string, init?: RequestInit) => Promise<Response>;
export async function generateGroundedHint(key: string | undefined, bundle: EvidenceBundle, level: number, previous: Hint[], signal: AbortSignal, fetcher: Fetcher = fetch): Promise<Hint> {
  const content = await requestCompletion(key, [
    { role: 'system', content: groundedPrompt + `\n当前等级为 L${level}，hint_level 必须为 ${level}。` },
    { role: 'user', content: [{ type: 'text', text: JSON.stringify({
      context: bundle.context, corpus_version: bundle.corpus_version, requested_level: level,
      previous_hints: previous.map(h => ({ level: h.hint_level, text: h.hint_text })),
      // Never send full bodies, titles, source URLs or future-layer answers to the model.
      evidence: bundle.chunks.map(chunk => ({ evidence_id: chunk.chunk_id, text: chunk.layers[String(level) as '1' | '2' | '3'] }))
    }) }] }
  ], signal, fetcher);
  const hint = parseHint(content, level);
  try {
    const fields = z.object({ evidence_ids: z.array(z.string().min(1).max(80)).min(1).max(5), missing_conditions: z.array(z.never()), follow_up_question: z.null() }).parse(JSON.parse(content as string));
    return { ...hint, ...fields };
  } catch { throw new UserError('模型缺少有效的证据引用或条件字段，请重试。'); }
}
export async function requestCompletion(key: string | undefined, messages: unknown[], signal: AbortSignal, fetcher: Fetcher = fetch, timeoutMs = 55_000) {
  if (!key) throw new UserError('请先在 API 设置中配置密钥。');
  const timeout = AbortSignal.timeout(timeoutMs);
  try {
    const response = await fetcher(ENDPOINT, {
      method: 'POST', signal: AbortSignal.any([signal, timeout]),
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${key}` },
      body: JSON.stringify({ model: MODEL, messages, thinking: { type: 'disabled' }, response_format: { type: 'json_object' }, max_tokens: 1800, stream: false })
    });
    if (!response.ok) throw statusError(response.status);
    const body = await response.json();
    if (body?.choices?.[0]?.finish_reason === 'length') throw new UserError('模型输出被截断，请手动重试。');
    return body?.choices?.[0]?.message?.content;
  } catch (error) {
    if (error instanceof UserError) throw error;
    if (signal.aborted) throw new UserError('请求已取消。');
    if (timeout.aborted) throw new UserError('分析超过 55 秒，请稍后手动重试。');
    throw new UserError('网络连接失败或服务响应异常，请检查网络后重试。');
  }
}
export async function analyzeImage(key: string | undefined, image: string, game: string, context: string, level: number, previous: Hint[], signal: AbortSignal, fetcher: Fetcher = fetch): Promise<Hint> {
  const content = await requestCompletion(key, [
    { role: 'system', content: systemPrompt.replace('"hint_level":1', `"hint_level":${level}`) + `\n本次请求 L${level}。必须完整包含全部9个字段，尤其必须返回数值字段 hint_level，值固定为 ${level}，不可省略。` },
    { role: 'user', content: [
      { type: 'text', text: JSON.stringify({ game_hint: game, player_context: context, requested_level: level, previous_hints: previous.map(h => ({ level: h.hint_level, text: h.hint_text })), instruction: `只生成当前等级的JSON，不提前泄露更高级提示。必须包含 "hint_level": ${level}。游戏名为用户提供的参考，仍需区分可见事实与推断。` }) },
      { type: 'image_url', image_url: { url: image, detail: 'high' } }
    ] }
  ], signal, fetcher);
  return parseHint(content, level);
}
