import { it, expect } from 'vitest';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { z } from 'zod';
import { GuideRepository } from '../src/main/services/guideRepository';
import { MapCatalog } from '../src/main/services/mapCatalog';
import { parseObservations } from '../src/main/services/observationService';
import { recognizeMaps } from '../src/main/services/mapRecognitionService';
import { evaluateRecognition, type RecognitionSample } from '../src/main/services/recognitionEvaluation';
import type { ObservationInput } from '../src/shared/types';

it('重放观察并记录地图/楼层Top-1、候选召回、确认覆盖和错误确认率；按会话隔离集合', async () => {
  const dataPath = process.env.YINDUREN_RECOGNITION_EVAL_DATA ?? 'tests/fixtures/recognition-observations.json';
  const data = z.object({ description: z.string(), cases: z.array(z.object({
    session_id: z.string().min(1), screenshot_id: z.string().min(1), split: z.enum(['train', 'calibration', 'test']),
    truth: z.object({ map_id: z.string(), floor_id: z.string().nullable() }).nullable(), observations: z.array(z.unknown())
  }).strict()).min(1) }).strict().parse(JSON.parse(await readFile(resolve(dataPath),'utf8')));
  const repo = await GuideRepository.load(resolve('resources/knowledge')), catalog = new MapCatalog(repo.catalog());
  const samples: RecognitionSample[] = data.cases.map(c => ({ ...c, auto_confirmed: null,
    result: recognizeMaps(catalog,c.screenshot_id,parseObservations(JSON.stringify({ observations: c.observations }),c.screenshot_id,
      ['full','minimap','place','quest'].map(region => ({ region: region as ObservationInput['region'], roi: null, image: '' }))), 'minecraft-java') }));
  const metrics = evaluateRecognition(samples);
  expect(metrics.samples).toBeGreaterThan(0); expect(metrics.automatic_confirmation_coverage).toBe(0); expect(metrics.incorrect_confirmation_rate).toBeNull();
  const first = samples[0];
  expect(() => evaluateRecognition([first, { ...first, split: 'train' }])).toThrow('会话');
  expect(() => evaluateRecognition([first, { ...first, session_id: 'different', split: 'train' }])).toThrow('原图');
  const wrong = evaluateRecognition([{ ...first, auto_confirmed: { map_id: 'wrong', floor_id: null } }]);
  expect(wrong.incorrect_confirmation_rate).toBe(1);
  await mkdir('.local/artifacts',{recursive:true});
  await writeFile('.local/artifacts/recognition-evaluation.json',JSON.stringify({ dataset: dataPath, description: data.description, metrics,
    cases: samples.map(s => ({ session_id: s.session_id, screenshot_id: s.screenshot_id, split: s.split, truth: s.truth, status: s.result.status,
      candidates: s.result.candidates.map(c => ({ map_id: c.map_id, floor_id: c.floor_id })), auto_confirmed: null })) },null,2));
});
