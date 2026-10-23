import { readFile, stat, readdir } from 'node:fs/promises';
import { basename, join, resolve, sep } from 'node:path';
import { randomUUID } from 'node:crypto';
import { nativeImage } from 'electron';
import type { Shot } from '../../shared/types';
import { detectMime, validateSize } from './imageValidation';
import { UserError } from './errors';
interface Entry { file: string; title: string; game: string; category: string; source: string; license: string }
export class GalleryService {
  private records = new Map<string, { shot: Shot; bytes: Buffer }>();
  constructor(private root: string) {}
  async load() {
    const warnings: string[] = [];
    let entries: Entry[] = [];
    try { entries = JSON.parse(await readFile(join(this.root, 'manifest.json'), 'utf8')); }
    catch { warnings.push('内置图库清单不可用，仍可导入本地截图。'); }
    for (const entry of entries) {
      try {
        const path = resolve(this.root, entry.file);
        if (!path.startsWith(resolve(this.root) + sep)) throw new Error();
        await this.add(path, entry);
      } catch { warnings.push(`内置截图「${entry.title}」不可用。`); }
    }
    return { shots: this.list(), warnings };
  }
  list() { return [...this.records.values()].map(r => r.shot); }
  async add(path: string, entry?: Entry, mediaFrame?: Shot['mediaFrame']) {
    validateSize((await stat(path)).size);
    const bytes = await readFile(path); validateSize(bytes.length); detectMime(bytes);
    const image = nativeImage.createFromBuffer(bytes);
    if (image.isEmpty()) throw new UserError('图片已损坏或无法解码。');
    const { width, height } = image.getSize();
    if (!width || !height || width * height > 40_000_000) throw new UserError('图片像素过大，请缩小至 4000 万像素以内。');
    // Preview and API payload use separate encodings; no original file paths leave Main.
    const preview = image.resize({ width: Math.min(width, 1600), quality: 'best' }).toJPEG(86);
    const id = randomUUID();
    const shot: Shot = { id, title: entry?.title ?? basename(path), game: entry?.game ?? '用户截图（游戏待确认）', category: entry?.category ?? '本地导入', source: entry?.source ?? '用户本地文件 · 仅当前会话，不复制原文件', license: entry?.license ?? '用户自有素材，请确认有权使用', width, height, preview: `data:image/jpeg;base64,${preview.toString('base64')}`, imported: !entry || !!mediaFrame, size: bytes.length, ...(mediaFrame ? { mediaFrame } : {}) };
    this.records.set(id, { shot, bytes }); return shot;
  }
  get(id: string) { const record = this.records.get(id); if (!record) throw new UserError('截图不存在，请重新选择。'); return record; }
  payload(id: string) {
    const record = this.get(id);
    let image = nativeImage.createFromBuffer(record.bytes);
    const size = image.getSize();
    if (Math.max(size.width, size.height) > 2048) {
      image = image.resize(size.width >= size.height ? { width: 2048, quality: 'best' } : { height: 2048, quality: 'best' });
    }
    const bytes = image.toJPEG(90);
    if (bytes.length > 10 * 1024 * 1024) throw new UserError('处理后的图片仍过大，请缩小截图后重试。');
    return `data:image/jpeg;base64,${bytes.toString('base64')}`;
  }
  remove(id: string) { if (!this.get(id).shot.imported) throw new UserError('内置截图不能移除。'); this.records.delete(id); }
}
