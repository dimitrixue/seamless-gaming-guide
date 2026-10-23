import { parentPort, workerData } from 'node:worker_threads';
import { localize, type LocalizationJob } from './localizationService';
parentPort!.postMessage(localize(workerData as LocalizationJob));
