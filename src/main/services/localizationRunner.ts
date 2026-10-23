import { Worker } from 'node:worker_threads';
import { join } from 'node:path';
import type { LocalizationResult } from '../../shared/types';
import type { LocalizationJob } from './localizationService';
import { UserError } from './errors';
export function runLocalization(job: LocalizationJob, signal: AbortSignal): Promise<LocalizationResult> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const worker = new Worker(join(__dirname, 'localizationWorker.js'), { workerData: job, resourceLimits: { maxOldGenerationSizeMb: 128 } });
    let finished = false;
    const finish = (error?: Error, result?: LocalizationResult) => {
      if (finished) return; finished = true;
      clearTimeout(timer); signal.removeEventListener('abort', abort); void worker.terminate();
      if (error) reject(error); else resolve(result!);
    };
    const abort = () => finish(new UserError('定位已取消。'));
    const timer = setTimeout(() => finish(new UserError('定位超时，请缩小框选或底图。')), 20000);
    signal.addEventListener('abort', abort, { once: true });
    worker.once('message', result => finish(undefined, result));
    worker.once('error', () => finish(new UserError('图像工作进程失败，请重试。')));
    worker.once('exit', () => { if (!finished) finish(new UserError('图像工作进程提前退出。')); });
    if (signal.aborted) abort();
  });
}
