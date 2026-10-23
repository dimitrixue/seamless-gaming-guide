import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';
import { createReadStream } from 'node:fs';
import { mkdir, readFile, readdir, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve('.local/sekiro-map-audit');
const endpoint = 'https://mwegame.qq.com/wegame/video/geturl';
const mapPage = 'https://gouhuo.qq.com/gamemap/detail?game=sekiro';

function option(name, fallback) {
  const index = process.argv.indexOf(name);
  if (index < 0) return fallback;
  const value = process.argv[index + 1];
  if (!value || value.startsWith('--')) throw new Error(`${name} 缺少值`);
  return value;
}

function run(command, args, { capture = false } = {}) {
  return new Promise((resolvePromise, reject) => {
    const child = spawn(command, args, { windowsHide: true, stdio: capture ? ['ignore', 'pipe', 'pipe'] : 'inherit' });
    let stdout = ''; let stderr = '';
    if (capture) {
      child.stdout.setEncoding('utf8').on('data', chunk => { stdout += chunk; });
      child.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk; });
    }
    child.on('error', error => reject(new Error(`${command} 启动失败：${error.message}`)));
    child.on('close', code => code === 0 ? resolvePromise({ stdout, stderr }) : reject(new Error(`${command} 退出码 ${code}${stderr ? `：${stderr.slice(-1200)}` : ''}`)));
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

const safeName = value => (value || 'point').replace(/[^\p{L}\p{N}_-]+/gu, '_').replace(/^_+|_+$/g, '').slice(0, 48) || 'point';

async function main() {
  const pointId = option('--point', '3778');
  const interval = Number(option('--sample-seconds', '8'));
  const outputRoot = resolve(option('--out', join(root, 'media')));
  if (!/^\d+$/.test(pointId)) throw new Error('--point 必须是篝火地图源点位数字 ID');
  if (!Number.isFinite(interval) || interval < 2 || interval > 120) throw new Error('--sample-seconds 须在 2 到 120 之间');
  const points = (await readFile(join(root, 'normalized-points.jsonl'), 'utf8')).trim().split(/\r?\n/).filter(Boolean).map(line => JSON.parse(line));
  const point = points.find(item => item.sourcePointId === pointId);
  if (!point) throw new Error(`源点位不存在：${pointId}`);
  if (!point.assets.videoId) throw new Error(`点位 ${pointId} 没有关联视频 ID`);
  if (!['精英怪', 'BOSS'].includes(point.subcategory)) throw new Error(`点位 ${pointId} 不是敌人战斗类别`);

  const directory = join(outputRoot, `${point.sourcePointId}-${safeName(point.name)}`);
  try { await readdir(directory); throw new Error(`输出目录已存在，拒绝覆盖：${directory}`); }
  catch (error) { if (error.code !== 'ENOENT') throw error; }
  const sourceDirectory = join(directory, 'source');
  const frameDirectory = join(directory, 'frames', 'sample');
  await Promise.all([mkdir(sourceDirectory, { recursive: true }), mkdir(frameDirectory, { recursive: true })]);
  const videoPath = join(sourceDirectory, 'source.mp4');
  const mediaUrl = `${endpoint}?vid=${encodeURIComponent(point.assets.videoId)}`;
  try {
    await run('curl.exe', ['--location', '--fail', '--silent', '--show-error', '--max-time', '240', '--max-filesize', '150000000', '--user-agent', 'Mozilla/5.0', '--referer', mapPage, '--output', videoPath, '--write-out', '%{http_code} %{size_download}', mediaUrl], { capture: true }).then(async result => {
      await writeFile(join(directory, 'http-result.txt'), `${result.stdout.trim()}\n`);
    });
    const ffmpeg = resolve('.local/tools/ffmpeg-9.0.2/ffmpeg-9.0.2-essentials_build/bin/ffmpeg.exe');
    const ffprobe = resolve('.local/tools/ffmpeg-9.0.2/ffmpeg-9.0.2-essentials_build/bin/ffprobe.exe');
    const probe = JSON.parse((await run(ffprobe, ['-v', 'error', '-show_format', '-show_streams', '-of', 'json', videoPath], { capture: true })).stdout);
    const videoStream = probe.streams.find(stream => stream.codec_type === 'video');
    if (!videoStream) throw new Error('下载结果没有视频轨');
    await run(ffmpeg, ['-hide_banner', '-loglevel', 'error', '-i', videoPath, '-vf', `fps=1/${interval},scale=960:-2`, '-q:v', '3', join(frameDirectory, 'sample-%05d.jpg')]);
    const frameFiles = (await readdir(frameDirectory)).filter(file => file.endsWith('.jpg')).sort();
    const mediaSha256 = await sha256(videoPath);
    const manifest = {
      status: 'local_sample_downloaded_annotation_pending',
      source: { page: mapPage, videoResolveEndpoint: endpoint, videoId: point.assets.videoId, downloadedAt: new Date().toISOString(), sha256: mediaSha256 },
      mapPoint: point,
      media: { file: 'source/source.mp4', bytes: probe.format.size ? Number(probe.format.size) : null, durationSeconds: Number(probe.format.duration), format: probe.format.format_name, videoCodec: videoStream.codec_name, width: videoStream.width, height: videoStream.height, audioStreams: probe.streams.filter(stream => stream.codec_type === 'audio').length },
      subtitles: { status: 'none_from_source', transcriptFile: null },
      samples: frameFiles.map((file, index) => ({ file: `frames/sample/${file}`, timeSeconds: Number((index * interval).toFixed(3)), sha256: null, labelStatus: 'candidate_unannotated' })),
      rights: { redistribution: 'not_verified', localEvaluationOnly: true },
      note: 'Source marker/video relation is metadata evidence. Extracted frames are not yet visual labels or verified gameplay guidance.'
    };
    for (const frame of manifest.samples) frame.sha256 = await sha256(join(directory, frame.file));
    await writeFile(join(directory, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n');
    console.log(JSON.stringify({ directory, videoId: point.assets.videoId, point: point.name, durationSeconds: manifest.media.durationSeconds, dimensions: `${videoStream.width}x${videoStream.height}`, bytes: manifest.media.bytes, frames: frameFiles.length, sha256: mediaSha256, subtitles: 'none' }, null, 2));
  } catch (error) {
    await writeFile(join(directory, 'failure.json'), JSON.stringify({ pointId, videoId: point.assets.videoId, failedAt: new Date().toISOString(), error: error.message }, null, 2)).catch(() => {});
    throw new Error(`${error.message}\n失败样本保留于 ${directory}`);
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => { console.error(error.message); process.exitCode = 1; });
}
