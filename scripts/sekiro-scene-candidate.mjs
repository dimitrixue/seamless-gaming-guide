import { createHash } from 'node:crypto';
import { copyFile, mkdir, readFile, writeFile } from 'node:fs/promises';
import { basename, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

function option(name, fallback) {
  const index = process.argv.indexOf(name);
  if (index < 0) return fallback;
  const value = process.argv[index + 1];
  if (!value || value.startsWith('--')) throw new Error(`${name} 缺少值`);
  return value;
}

async function hash(path) {
  return createHash('sha256').update(await readFile(path)).digest('hex');
}

async function main() {
  const mediaDir = resolve(option('--media-dir', '.local/game-media/sekiro-laodai-03'));
  const targetSeconds = Number(option('--time', '870'));
  const out = resolve(option('--out', `.local/sekiro-map-audit/noncombat/${Math.round(targetSeconds)}s`));
  if (!Number.isFinite(targetSeconds) || targetSeconds < 0) throw new Error('--time 须为非负秒数');
  const [source, rowsText, transcriptText] = await Promise.all([
    readFile(join(mediaDir, 'source.json'), 'utf8').then(JSON.parse),
    readFile(join(mediaDir, 'frames.jsonl'), 'utf8'),
    readFile(join(mediaDir, 'transcript.jsonl'), 'utf8')
  ]);
  const frames = rowsText.trim().split(/\r?\n/).filter(Boolean).map(line => JSON.parse(line));
  const frame = frames.filter(item => item.kind === 'sample').sort((a, b) => Math.abs(a.timeSeconds - targetSeconds) - Math.abs(b.timeSeconds - targetSeconds))[0];
  if (!frame) throw new Error('素材中没有定时抽帧');
  const cues = transcriptText.trim().split(/\r?\n/).filter(Boolean).map(line => JSON.parse(line)).filter(cue => cue.end >= frame.timeSeconds - 8 && cue.start <= frame.timeSeconds + 8);
  const inputFrame = resolve(mediaDir, frame.file);
  await mkdir(out, { recursive: true });
  const frameName = basename(frame.file);
  const outputFrame = join(out, frameName);
  await copyFile(inputFrame, outputFrame);
  const manifest = {
    status: 'candidate_unannotated',
    sampleRole: 'noncombat_region_visual_anchor',
    game: 'sekiro',
    region: { value: 'unknown', confidence: 'unknown', evidence: [] },
    sceneState: { value: 'exploration', confidence: 'medium', evidence: ['画面未见敌人血条；玩家处于移动/潜行场景'] },
    visibleCues: ['积雪地面', '高草', '石质路面', '岩壁/冰柱'],
    mapObjects: [],
    source: { webpageUrl: source.webpageUrl, title: source.title, uploader: source.uploader, videoSha256: source.mediaSha256, timeSeconds: frame.timeSeconds, timecode: frame.timecode, frameSha256: await hash(outputFrame), transcript: cues },
    frame: frameName,
    note: '场景类型为人工截图观察；区域保持 unknown。视频标题、解说字幕和流程常识不得单独升级地点置信度。'
  };
  await writeFile(join(out, 'candidate.json'), JSON.stringify(manifest, null, 2) + '\n');
  console.log(JSON.stringify({ output: out, frame: frameName, timecode: frame.timecode, region: 'unknown', cues: manifest.visibleCues, transcriptCues: cues.length }, null, 2));
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => { console.error(error.message); process.exitCode = 1; });
}
