import { expect, it } from 'vitest';
import { localize } from '../src/main/services/localizationService';
import { sampleJob, texture } from './fixtures/localizationSamples';
import { mkdir, writeFile } from 'node:fs/promises';
import { pack } from './fixtures/localizationSamples';

it('输出同一合成底图回归样本的定位覆盖率、错误接受率和误差分布', async () => {
  const cases = [
    { name: 'same-basemap', job: sampleJob(), valid: true },
    { name: 'rotation-90', job: sampleJob(Math.PI / 2), valid: true },
    { name: 'scale-1.5', job: sampleJob(0, 1.5), valid: true },
    { name: 'occlusion', job: sampleJob(0, 1, true), valid: true },
    { name: 'unregistered', job: { ...sampleJob(), candidates: [{ pack_id: 'other', pack_version: '1', raster: texture(901) }] }, valid: false },
    { name: 'similar-floor', job: { ...sampleJob(), candidates: [...sampleJob().candidates, { ...sampleJob().candidates[0], pack_id: 'other-floor' }] }, valid: false },
    { name: 'fog', job: sampleJob(), valid: false },
    { name: 'repeated-road', job: sampleJob(), valid: false }
  ];
  cases[6].job.minimap.pixels.fill(0);
  for (const raster of [cases[7].job.minimap, cases[7].job.candidates[0].raster]) for (let y = 0; y < raster.height; y++) for (let x = 0; x < raster.width; x++) raster.pixels[y * raster.width + x] = x % 24 < 6 || y % 24 < 6 ? 220 : 25;
  const rows = cases.map(c => { const result = localize(c.job); return { sample: c.name, valid: c.valid, accepted: result.status === 'located', error: result.point ? Math.hypot(result.point.x - 180, result.point.y - 180) : null, radius: result.error_radius }; });
  const accepted = rows.filter(r => r.accepted), errors = accepted.filter(r => r.valid).map(r => r.error!).sort((a,b) => a-b);
  const report = { scope: 'Synthetic only; no real-game calibration or human guidance review', rows, acceptance_coverage: accepted.length / rows.length,
    positive_coverage: accepted.filter(r => r.valid).length / rows.filter(r => r.valid).length,
    false_acceptance_rate: accepted.filter(r => !r.valid).length / rows.filter(r => !r.valid).length,
    incorrect_accepted_fraction: accepted.length ? accepted.filter(r => !r.valid || r.error! > r.radius!).length / accepted.length : null,
    accepted_error_pixels: { median: errors.length ? (errors[Math.floor((errors.length - 1) / 2)] + errors[Math.floor(errors.length / 2)]) / 2 : null,
      p95: errors[Math.ceil(errors.length * .95) - 1] ?? null, max: errors.at(-1) ?? null } };
  console.log(JSON.stringify(report, null, 2));
  await mkdir('.local/artifacts', { recursive: true });
  await writeFile('.local/artifacts/localization-evaluation.json', JSON.stringify({ ...report, session_id: 'synthetic-a', split: 'regression-only', human_review: 'pending', comparison_with_model_and_retrieval: 'pending real screenshot corpus' }, null, 2));
  const fixture = sampleJob();
  await writeFile('.local/artifacts/localization-fixture.json', JSON.stringify({ map: { ...fixture.candidates[0].raster, pixels: [...fixture.candidates[0].raster.pixels] }, minimap: { ...fixture.minimap, pixels: [...fixture.minimap.pixels] }, pack }));
  expect(report.false_acceptance_rate).toBe(0);
  expect(rows[0].accepted).toBe(true); expect(rows[1].accepted).toBe(true);
}, 30000);
