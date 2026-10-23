import { describe, it, expect, vi } from 'vitest';
import { resolve } from 'node:path';
import { GuideRepository } from '../src/main/services/guideRepository';
import { GuidanceService } from '../src/main/services/guidanceService';
import { retrieveGuides } from '../src/main/services/retrievalService';
import { checkApplicability } from '../src/main/services/applicabilityService';
import { generateGroundedHint } from '../src/main/services/deepseekClient';
import { AnalysisSession } from '../src/main/services/session';
import { offlineHint } from '../src/main/services/offline';
import type { GameContext } from '../src/shared/types';
const repo = await GuideRepository.load(resolve('resources/knowledge'));
const context: GameContext = { game_id: 'minecraft-java', map_id: 'desert-pyramid', floor_id: 'exterior', version: '1.21.1', question: '入口在哪', category: 'entrance', task_state: { vanilla: 'yes', intact: 'yes', phase: 'exploring' } };
const signal = () => new AbortController().signal;
const generator = vi.fn(async (bundle, level) => ({ ...offlineHint(level), evidence_ids: [bundle.evidence_ids[0]] }));
describe('地图证据链', () => {
  it('六个素材样本均可经过检索、条件检查和引用映射', async () => {
    const service = new GuidanceService(repo);
    for (const chunk of repo.all()) {
      const sample: GameContext = { ...context, map_id: chunk.map_id, floor_id: chunk.floor_id, category: chunk.category,
        question: chunk.keywords[0], task_state: Object.fromEntries(chunk.prerequisites.map(p => [p.condition_id,p.value])) };
      for (const level of [1,2,3]) {
        const result = await service.generate(sample,level,[],signal(),generator);
        expect(result.status).toBe('ready');
        if (result.status === 'ready') expect(result.hint.citations![0].evidence_id).toBe(chunk.chunk_id);
      }
    }
  });
  it('同一问题切换地图严格过滤，未知层和无关问题不召回', () => {
    expect(retrieveGuides(repo, context).map(c => c.chunk_id)).toEqual(['dp-entry-01']);
    expect(retrieveGuides(repo, { ...context, map_id: 'igloo', floor_id: 'ground' }).map(c => c.chunk_id)).toEqual(['ig-entry-01']);
    expect(retrieveGuides(repo, { ...context, floor_id: null })).toEqual([]);
    expect(retrieveGuides(repo, { ...context, question: '沙漠神殿怎么配装' })).toEqual([]);
    expect(() => repo.validateContext({ ...context, floor_id: 'basement' })).toThrow();
    expect(() => repo.validateContext({ ...context, task_state: { arbitrary: 'yes' } })).toThrow();
  });
  it('检查未知条件、已知冲突、版本和探索阶段', () => {
    const chunks = retrieveGuides(repo, context);
    expect(checkApplicability(repo, { ...context, task_state: {} }, chunks).missing).toHaveLength(3);
    for (const bad of [{ ...context, version: 'other' }, { ...context, task_state: { ...context.task_state, phase: 'completed' } }]) {
      const result = checkApplicability(repo, bad, chunks); expect(result.usable).toEqual([]); expect(result.blocked).toBe(true);
    }
  });
  it('无上下文、无证据、条件未知或不满足时不请求模型、不消耗等级', async () => {
    const s = new AnalysisSession(); s.updateContext(context); const service = new GuidanceService(repo);
    const generate = vi.fn();
    for (const input of [{ ...context, map_id: null, floor_id: null }, { ...context, task_state: {} }, { ...context, version: 'other' }, { ...context, question: '怎么配装' }]) {
      await s.run(false, (l,p,a) => service.generate(input,l,p,a,generate)); expect(s.snapshot().hints).toEqual([]);
    }
    expect(generate).not.toHaveBeenCalled();
  });
  it('引用必须属于本次证据，来源由程序映射，低层不展示URL与原文标题', async () => {
    const service = new GuidanceService(repo);
    await expect(service.generate(context,1,[],signal(),async () => ({ ...offlineHint(1), evidence_ids: ['ig-entry-01'] }))).rejects.toThrow('引用');
    for (const level of [1,2,3]) {
      const result = await service.generate(context,level,[],signal(),generator);
      expect(result.status).toBe('ready'); if (result.status !== 'ready') throw new Error();
      expect(result.hint.citations![0].url).toBe(level === 3 ? repo.source('mojang-desert').url : null);
      expect(result.hint.hint_title).not.toContain('塔楼');
    }
  });
  it('模型只接收当前层摘要，不能看到完整正文、来源标题或未来答案', async () => {
    const chunks = retrieveGuides(repo,context);
    const fetcher = vi.fn(async () => new Response(JSON.stringify({ choices: [{ message: { content: JSON.stringify({ ...offlineHint(1), evidence_ids: ['dp-entry-01'], missing_conditions: [] }) } }] })));
    await generateGroundedHint('test', { context, chunks, evidence_ids: ['dp-entry-01'], corpus_version: repo.version },1,[],signal(),fetcher);
    const request = JSON.parse((fetcher.mock.calls as unknown as [string, RequestInit][])[0][1].body as string);
    const input = JSON.parse(request.messages[1].content[0].text);
    expect(input.evidence[0].text).toBe(chunks[0].layers['1']);
    expect(JSON.stringify(input)).not.toContain(chunks[0].layers['3']);
    expect(input.evidence[0]).not.toHaveProperty('body');
  });
  it('改地图、问题、任务状态会取消旧请求并丢弃响应和证据', async () => {
    for (const change of [{ map_id: 'igloo', floor_id: 'ground' }, { question: '新的问题' }, { task_state: { ...context.task_state, intact: 'no' } }]) {
      const s = new AnalysisSession(); s.updateContext(context); let done!: (value: ReturnType<typeof offlineHint>) => void; let abort!: AbortSignal;
      const pending = s.run(false, (_l,_p,a) => { abort = a; return new Promise(resolve => { done = resolve; }); });
      s.updateContext({ ...context, ...change }); expect(abort.aborted).toBe(true); done(offlineHint(1));
      await expect(pending).rejects.toThrow('丢弃'); expect(s.snapshot().evidence_ids).toEqual([]); expect(s.snapshot().hints).toEqual([]);
    }
  });
  it('数据包拒绝重复ID和无效来源', () => {
    const chunk = repo.all()[0], pack = { corpus_version: 'test', sources: [repo.source(chunk.source_id)], chunks: [chunk,chunk] };
    expect(() => GuideRepository.from(repo.catalog(),pack)).toThrow('Duplicate');
    expect(() => GuideRepository.from(repo.catalog(),{ ...pack, chunks: [{ ...chunk, source_id: 'missing' }] })).toThrow('reference');
  });
});
