import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';
import { createReadStream } from 'node:fs';
import { mkdir, readFile, stat, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const endpoint = 'https://mwegame.qq.com/wegame/video/geturl';
const mapPage = 'https://gouhuo.qq.com/gamemap/detail?game=sekiro';

function option(name, fallback) {
  const index = process.argv.indexOf(name);
  if (index < 0) return fallback;
  const value = process.argv[index + 1];
  if (!value || value.startsWith('--')) throw new Error(`${name} 缺少值`);
  return value;
}

function run(command, args) {
  return new Promise((resolvePromise, reject) => {
    const child = spawn(command, args, { windowsHide: true, stdio: 'ignore' });
    child.on('error', error => reject(new Error(`${command} 启动失败：${error.message}`)));
    child.on('close', code => code === 0 ? resolvePromise() : reject(new Error(`${command} 退出码 ${code}`)));
  });
}

function sha256(path) {
  return new Promise((resolvePromise, reject) => {
    const hash = createHash('sha256');
    const stream = createReadStream(path);
    stream.on('data', chunk => hash.update(chunk));
    stream.on('error', reject);
    stream.on('end', () => resolvePromise(hash.digest('hex')));
  });
}

async function download(video, outputRoot, maxBytes) {
  const directory = join(outputRoot, video.videoId.replace(/[^\p{L}\p{N}_-]/gu, '_'));
  await mkdir(directory, { recursive: true });
  const videoPath = join(directory, 'video.mp4');
  const manifestPath = join(directory, 'manifest.json');
  try {
    const existing = await stat(videoPath).catch(() => null);
    if (existing?.size > 0) {
      const prior = JSON.parse(await readFile(manifestPath, 'utf8').catch(() => 'null'));
      if (prior?.file?.sha256 && prior.file.bytes === existing.size) {
        return { status: 'already_downloaded', videoId: video.videoId, bytes: existing.size, sha256: prior.file.sha256 };
      }
    }
    const curlArgs = [
      '--location', '--fail', '--silent', '--show-error', '--retry', '2', '--retry-delay', '1', '--max-time', '300',
      '--max-filesize', String(maxBytes), '--user-agent', 'Mozilla/5.0', '--referer', mapPage,
      ...(existing?.size ? ['--continue-at', '-'] : []),
      '--output', videoPath, '--write-out', '%{http_code}', `${endpoint}?vid=${encodeURIComponent(video.videoId)}`
    ];
    await run('curl.exe', curlArgs);
    const file = await stat(videoPath);
    if (!file.size) throw new Error('下载文件为空');
    if (file.size > maxBytes) throw new Error(`文件超过限制 (${file.size} bytes)`);
    const digest = await sha256(videoPath);
    const manifest = {
      status: 'downloaded_for_local_evaluation',
      source: { page: mapPage, resolveEndpoint: endpoint, videoId: video.videoId, downloadedAt: new Date().toISOString() },
      mapPoints: video.points,
      file: { path: 'video.mp4', bytes: file.size, sha256: digest },
      rights: { redistribution: 'not_verified', permittedUse: 'local_evaluation_only' }
    };
    await writeFile(manifestPath, JSON.stringify(manifest, null, 2) + '\n');
    return { status: 'downloaded', videoId: video.videoId, bytes: file.size, sha256: digest };
  } catch (error) {
    const failure = { status: 'failed', videoId: video.videoId, failedAt: new Date().toISOString(), error: error.message, mapPoints: video.points };
    await writeFile(join(directory, 'failure.json'), JSON.stringify(failure, null, 2) + '\n').catch(() => {});
    return failure;
  }
}

async function main() {
  const input = resolve(option('--input', '.local/sekiro-map-audit/normalized-points.jsonl'));
  const output = resolve(option('--out', '.local/sekiro-map-audit/bulk-videos'));
  const concurrency = Number(option('--concurrency', '2'));
  const limit = Number(option('--limit', '0'));
  const onlyId = option('--video-id', '');
  const maxBytes = Number(option('--max-bytes', String(150 * 1024 * 1024)));
  if (!Number.isInteger(concurrency) || concurrency < 1 || concurrency > 4) throw new Error('--concurrency 须为 1 到 4');
  if (!Number.isInteger(limit) || limit < 0) throw new Error('--limit 须为非负整数，0 表示全部');
  if (!Number.isSafeInteger(maxBytes) || maxBytes < 1) throw new Error('--max-bytes 须为正整数');
  const points = (await readFile(input, 'utf8')).trim().split(/\r?\n/).filter(Boolean).map(JSON.parse);
  const byVideoId = new Map();
  for (const point of points) {
    const id = point.assets?.videoId;
    if (!id) continue;
    const item = byVideoId.get(id) ?? { videoId: id, points: [] };
    item.points.push({ sourcePointId: point.sourcePointId, name: point.name, categoryPath: point.categoryPath, sourceStatus: point.sourceStatus });
    byVideoId.set(id, item);
  }
  const selected = [...byVideoId.values()].filter(video => !onlyId || video.videoId === onlyId);
  if (onlyId && !selected.length) throw new Error(`找不到视频 ID：${onlyId}`);
  const videos = selected.slice(0, limit || undefined);
  await mkdir(output, { recursive: true });
  const results = new Array(videos.length);
  let cursor = 0;
  const workers = Array.from({ length: Math.min(concurrency, videos.length) }, async () => {
    while (true) {
      const index = cursor++;
      if (index >= videos.length) return;
      results[index] = await download(videos[index], output, maxBytes);
      console.log(`${index + 1}/${videos.length} ${results[index].status} ${videos[index].videoId}`);
    }
  });
  await Promise.all(workers);
  const summary = {
    completedAt: new Date().toISOString(), sourcePage: mapPage, input,
    totals: { mapPointsWithVideos: points.filter(point => point.assets?.videoId).length, uniqueVideos: videos.length,
      downloaded: results.filter(result => result.status === 'downloaded').length,
      alreadyDownloaded: results.filter(result => result.status === 'already_downloaded').length,
      failed: results.filter(result => result.status === 'failed').length,
      bytesDownloaded: results.filter(result => result.status === 'downloaded').reduce((sum, result) => sum + result.bytes, 0),
      bytesPresent: results.filter(result => result.status !== 'failed').reduce((sum, result) => sum + result.bytes, 0) },
    limits: { concurrency, maxBytesPerVideo: maxBytes }, results,
    rights: { redistribution: 'not_verified', permittedUse: 'local_evaluation_only' }
  };
  await writeFile(join(output, 'batch-manifest.json'), JSON.stringify(summary, null, 2) + '\n');
  console.log(JSON.stringify(summary.totals, null, 2));
  if (summary.totals.failed) process.exitCode = 1;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => { console.error(error.message); process.exitCode = 1; });
}
