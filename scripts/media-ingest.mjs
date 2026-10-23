import { createHash } from 'node:crypto';
import { mkdir, readdir, readFile, rename, writeFile } from 'node:fs/promises';
import { createReadStream } from 'node:fs';
import { existsSync } from 'node:fs';
import { basename, dirname, extname, join, resolve } from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const scriptDirectory = fileURLToPath(new URL('.', import.meta.url));
const localToolsDirectory = resolve(scriptDirectory, '../.local/tools');

function resolveTool(name) {
  const localPaths = {
    'yt-dlp': join(localToolsDirectory, 'yt-dlp.exe'),
    ffmpeg: join(localToolsDirectory, 'ffmpeg-9.0.2', 'ffmpeg-9.0.2-essentials_build', 'bin', 'ffmpeg.exe'),
    ffprobe: join(localToolsDirectory, 'ffmpeg-9.0.2', 'ffmpeg-9.0.2-essentials_build', 'bin', 'ffprobe.exe')
  };
  return localPaths[name] && existsSync(localPaths[name]) ? localPaths[name] : name;
}

function parseTime(value) {
  const [hours = '0', minutes = '0', seconds = '0'] = value.replace(',', '.').split(':');
  return Number(hours) * 3600 + Number(minutes) * 60 + Number(seconds);
}

export function parseSubtitles(text) {
  const normalized = text.replace(/^\uFEFF/, '').replace(/\r/g, '');
  const cues = [];
  const blocks = normalized.split(/\n{2,}/);
  for (const block of blocks) {
    const lines = block.split('\n');
    const timingIndex = lines.findIndex(line => /\d{2}:\d{2}:\d{2}[.,]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[.,]\d{3}/.test(line));
    if (timingIndex < 0) continue;
    const timing = lines[timingIndex].match(/(\d{2}:\d{2}:\d{2}[.,]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[.,]\d{3})/);
    if (!timing) continue;
    const caption = lines.slice(timingIndex + 1).join(' ')
      .replace(/<[^>]*>/g, '').replace(/&nbsp;/gi, ' ').replace(/&amp;/gi, '&')
      .replace(/\s+/g, ' ').trim();
    if (caption) cues.push({ start: parseTime(timing[1]), end: parseTime(timing[2]), text: caption });
  }
  return cues.sort((a, b) => a.start - b.start);
}

export function parseSceneTimes(log) {
  return [...log.matchAll(/n:\s*(\d+)\s+pts:\s*-?\d+\s+pts_time:([\d.]+)/g)]
    .map(([, frame, time]) => ({ frame: Number(frame), time: Number(time) }));
}

export function alignSceneTimes(log, filenames) {
  const rows = parseSceneTimes(log);
  if (rows.length !== filenames.length || rows.some((row, index) => row.frame !== index)) {
    throw new Error(`场景帧与时间日志无法一一对应：图片 ${filenames.length} 张，日志 ${rows.length} 条`);
  }
  return rows.map(row => row.time);
}

export function formatTimecode(seconds) {
  const totalSeconds = Math.floor(seconds);
  const hours = Math.floor(totalSeconds / 3600).toString().padStart(2, '0');
  const minutes = Math.floor((totalSeconds % 3600) / 60).toString().padStart(2, '0');
  const remainder = (totalSeconds % 60).toString().padStart(2, '0');
  return `${hours}:${minutes}:${remainder}`;
}

function hashFile(path) {
  return new Promise((resolvePromise, reject) => {
    const hash = createHash('sha256');
    const stream = createReadStream(path);
    stream.on('data', chunk => hash.update(chunk));
    stream.on('error', reject);
    stream.on('end', () => resolvePromise(hash.digest('hex')));
  });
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

function option(args, name, fallback) {
  const index = args.indexOf(name);
  if (index < 0) return fallback;
  const value = args[index + 1];
  if (!value || value.startsWith('--')) throw new Error(`${name} 缺少参数`);
  return value;
}

function safeId(value) {
  if (!/^[a-zA-Z0-9][a-zA-Z0-9_-]{1,63}$/.test(value)) throw new Error('--id 仅可包含字母、数字、下划线和连字符，长度2～64');
  return value;
}

function subtitleFor(time, cues, windowSeconds = 8) {
  return cues.filter(cue => cue.end >= time - windowSeconds && cue.start <= time + windowSeconds)
    .map(cue => ({ start: cue.start, end: cue.end, text: cue.text }));
}

async function main(args) {
  if (args.includes('--help') || args.length === 0) {
    console.log('用法：node scripts/media-ingest.mjs --url <YouTube或B站URL> --id <来源ID> [--root .local/game-media] [--max-height 1080] [--sample-seconds 30] [--scene-threshold 0.32] [--max-scenes 500]');
    return;
  }
  const url = option(args, '--url', null);
  if (!url || !/^https?:\/\//i.test(url)) throw new Error('--url 必须是 HTTP(S) 视频页面地址');
  const id = safeId(option(args, '--id', null));
  const root = resolve(option(args, '--root', '.local/game-media'));
  const sampleSeconds = Number(option(args, '--sample-seconds', '30'));
  const maxHeight = Number(option(args, '--max-height', '1080'));
  const threshold = Number(option(args, '--scene-threshold', '0.32'));
  const maxScenes = Number(option(args, '--max-scenes', '500'));
  const asrMode = option(args, '--asr', 'auto');
  const asrModel = option(args, '--asr-model', 'small');
  if (!['auto', 'off', 'required'].includes(asrMode)) throw new Error('--asr 须为 auto、off 或 required');
  if (!Number.isFinite(sampleSeconds) || sampleSeconds < 5 || sampleSeconds > 600) throw new Error('--sample-seconds 须在 5 到 600 秒之间');
  if (!Number.isInteger(maxHeight) || maxHeight < 144 || maxHeight > 2160) throw new Error('--max-height 须为 144 到 2160 之间的整数');
  if (!Number.isFinite(threshold) || threshold < 0.05 || threshold > 0.95) throw new Error('--scene-threshold 须在 0.05 到 0.95 之间');
  if (!Number.isInteger(maxScenes) || maxScenes < 1 || maxScenes > 2000) throw new Error('--max-scenes 须为 1 到 2000 的整数');

  const [downloaderVersion, ffmpegVersion] = await Promise.all([
    run(resolveTool('yt-dlp'), ['--version'], { capture: true }),
    run(resolveTool('ffmpeg'), ['-version'], { capture: true })
  ]);

  await mkdir(root, { recursive: true });
  const output = join(root, id); const partialOutput = join(root, `.${id}.partial`);
  for (const path of [output, partialOutput]) {
    try { await readdir(path); throw new Error(`输出目录已存在，避免覆盖：${path}`); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
  }
  const videoDir = join(partialOutput, 'source'); const subtitleDir = join(partialOutput, 'subtitles');
  const sceneDir = join(partialOutput, 'frames', 'scene'); const sampleDir = join(partialOutput, 'frames', 'sample');
  await mkdir(partialOutput, { recursive: true });
  await Promise.all([mkdir(videoDir, { recursive: true }), mkdir(subtitleDir, { recursive: true }), mkdir(sceneDir, { recursive: true }), mkdir(sampleDir, { recursive: true })]);

  try {
  const downloader = resolveTool('yt-dlp'); const ffmpeg = resolveTool('ffmpeg');
  const metadata = JSON.parse((await run(downloader, ['--dump-single-json', '--skip-download', '--no-warnings', url], { capture: true })).stdout);
  await writeFile(join(partialOutput, 'source.json'), JSON.stringify({ id, webpageUrl: metadata.webpage_url ?? url, extractor: metadata.extractor_key ?? metadata.extractor ?? null, title: metadata.title ?? null, uploader: metadata.uploader ?? metadata.channel ?? null, durationSeconds: metadata.duration ?? null, uploadDate: metadata.upload_date ?? null, license: metadata.license ?? null, description: metadata.description ?? null, capturedAt: new Date().toISOString(), downloader: 'yt-dlp', mediaFile: null, mediaSha256: null }, null, 2), { flag: 'wx' });

  const template = join(subtitleDir, '%(id)s.%(language)s.%(ext)s');
  let subtitleWarning = null;
  try {
    await run(downloader, ['--skip-download', '--write-subs', '--write-auto-subs', '--sub-langs', 'zh.*,zh-Hans,zh-CN,en.*', '--sub-format', 'vtt/best', '--no-warnings', '--output', template, url]);
  } catch (error) { subtitleWarning = `获取平台字幕失败，将继续导入视频：${error.message}`; }

  await run(downloader, ['--no-warnings', '--ffmpeg-location', dirname(ffmpeg), '--format', `bv*[height<=${maxHeight}]+ba/b[height<=${maxHeight}]`, '--merge-output-format', 'mkv', '--write-info-json', '--output', join(videoDir, '%(id)s.%(ext)s'), url]);
  const mediaFiles = (await readdir(videoDir)).filter(name => !name.endsWith('.info.json') && !name.endsWith('.part') && ['.mkv', '.mp4', '.webm', '.mov'].includes(extname(name).toLowerCase()));
  const probe = resolveTool('ffprobe');
  let mediaName = null;
  for (const name of mediaFiles) {
    const streams = await run(probe, ['-v', 'error', '-show_entries', 'stream=codec_type', '-of', 'csv=p=0', join(videoDir, name)], { capture: true });
    const streamTypes = streams.stdout.split(/\r?\n/).map(value => value.trim());
    if (streamTypes.includes('video') && streamTypes.includes('audio')) { mediaName = name; break; }
  }
  if (!mediaName) throw new Error(`下载完成但未找到同时包含音轨和视频轨的合并文件：${videoDir}`);
  const mediaPath = join(videoDir, mediaName);
  const mediaHash = await hashFile(mediaPath);
  const sourcePath = join(partialOutput, 'source.json');
  const source = JSON.parse(await readFile(sourcePath, 'utf8'));
  source.mediaFile = `source/${mediaName}`; source.mediaSha256 = mediaHash;
  await writeFile(sourcePath, JSON.stringify(source, null, 2));

  const subtitleFiles = (await readdir(subtitleDir)).filter(name => ['.vtt', '.srt'].includes(extname(name).toLowerCase()));
  const cues = [];
  for (const name of subtitleFiles) {
    const parsed = parseSubtitles(await readFile(join(subtitleDir, name), 'utf8'));
    cues.push(...parsed.map(cue => ({ ...cue, file: name })));
  }
  let asrStatus = cues.length ? 'platform_subtitles' : 'no_captions';
  if (!cues.length && asrMode !== 'off') {
    try {
      const asrPath = join(partialOutput, 'transcript.asr.json');
      await run(option(args, '--python', process.env.PYTHON || 'python'), [fileURLToPath(new URL('./transcribe-media.py', import.meta.url)), '--input', mediaPath, '--output', asrPath, '--model', asrModel]);
      const result = JSON.parse(await readFile(asrPath, 'utf8'));
      cues.push(...result.segments.map(segment => ({ ...segment, file: 'transcript.asr.json' })));
      asrStatus = 'local_asr';
    } catch (error) {
      if (asrMode === 'required') throw new Error(`没有平台字幕，且本地ASR失败：${error.message}`);
      subtitleWarning = [subtitleWarning, `没有可用字幕；本地ASR未完成：${error.message}`].filter(Boolean).join('\n');
    }
  }
  cues.sort((a, b) => a.start - b.start);
  await writeFile(join(partialOutput, 'transcript.jsonl'), cues.map(cue => JSON.stringify(cue)).join('\n') + (cues.length ? '\n' : ''), { flag: 'wx' });

  const sceneFilter = `select=gt(scene\\,${threshold}),showinfo`;
  const sceneRun = await run(ffmpeg, ['-hide_banner', '-i', mediaPath, '-vf', sceneFilter, '-frames:v', String(maxScenes), '-fps_mode', 'vfr', '-q:v', '3', join(sceneDir, 'scene-%06d.jpg'), '-y'], { capture: true });
  const sceneFiles = (await readdir(sceneDir)).filter(name => name.toLowerCase().endsWith('.jpg')).sort();
  const sceneTimes = alignSceneTimes(sceneRun.stderr, sceneFiles);
  const sampleRun = await run(ffmpeg, ['-hide_banner', '-i', mediaPath, '-vf', `fps=1/${sampleSeconds},scale=1280:-2`, '-q:v', '4', join(sampleDir, 'sample-%06d.jpg'), '-y'], { capture: true });
  void sampleRun;

  const frameRows = [];
  for (const [kind, directory] of [['scene', sceneDir], ['sample', sampleDir]]) {
    const files = kind === 'scene' ? sceneFiles : (await readdir(directory)).filter(name => name.toLowerCase().endsWith('.jpg')).sort();
    for (let index = 0; index < files.length; index++) {
      const name = files[index];
      const time = kind === 'scene' ? sceneTimes[index] : index * sampleSeconds;
      const bytes = await readFile(join(directory, name));
      frameRows.push({ kind, file: `frames/${kind}/${name}`, timeSeconds: Number(time.toFixed(3)), timecode: formatTimecode(time), sha256: createHash('sha256').update(bytes).digest('hex'), subtitles: subtitleFor(time, cues) });
    }
  }
  frameRows.sort((a, b) => a.timeSeconds - b.timeSeconds || a.kind.localeCompare(b.kind));
  await writeFile(join(partialOutput, 'frames.jsonl'), frameRows.map(row => JSON.stringify(row)).join('\n') + (frameRows.length ? '\n' : ''), { flag: 'wx' });
  await writeFile(join(partialOutput, 'ingest.json'), JSON.stringify({ pipelineVersion: 1, sourceId: id, sourceSha256: mediaHash, tools: { ytDlp: downloaderVersion.stdout.trim(), ffmpeg: ffmpegVersion.stdout.split('\n')[0].trim(), asrModel: asrStatus === 'local_asr' ? asrModel : null }, maxHeight, sceneThreshold: threshold, maxScenes, sampleSeconds, subtitles: subtitleFiles, transcriptSource: asrStatus, transcriptCues: cues.length, subtitleWarning, sceneFrames: sceneTimes.length, sampledFrames: frameRows.filter(row => row.kind === 'sample').length, outputFrames: frameRows.length, status: 'media_ingest_complete_ai_review_pending', note: '抽帧和字幕仅用于建立候选素材；未经AI核对与人工抽查，不作为游戏进度金标准或已验证攻略。' }, null, 2), { flag: 'wx' });
  await rename(partialOutput, output);
  console.log(`媒体导入完成：${output}\n转写来源 ${asrStatus}；字幕 ${cues.length} 条；场景帧 ${sceneTimes.length} 张；定时帧 ${frameRows.filter(row => row.kind === 'sample').length} 张。${subtitleWarning ? `\n字幕提示：${subtitleWarning}` : ''}`);
  } catch (error) {
    await writeFile(join(partialOutput, 'failure.json'), JSON.stringify({ sourceId: id, failedAt: new Date().toISOString(), error: error.message }, null, 2)).catch(() => {});
    throw new Error(`${error.message}\n失败素材已保留在 ${partialOutput}，核对 failure.json 后可手动移走或删除，再重试。`);
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main(process.argv.slice(2)).catch(error => { console.error(error.message); process.exitCode = 1; });
}
