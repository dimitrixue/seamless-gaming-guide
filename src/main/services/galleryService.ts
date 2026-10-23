import { readFile, stat, readdir } from 'node:fs/promises';
import { basename, join, resolve, sep } from 'node:path';
import { randomUUID } from 'node:crypto';
import { nativeImage } from 'electron';
import type { ImageROI, ObservationInput, Shot } from '../../shared/types';
import { pixelRegion, regionsSchema } from './imageRegions';
import { detectMime, validateSize } from './imageValidation';
import { UserError } from './errors';
import type { Raster } from './localizationService';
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
  async add(path: string, entry?: Entry) {
    validateSize((await stat(path)).size);
    const bytes = await readFile(path); validateSize(bytes.length); detectMime(bytes);
    const image = nativeImage.createFromBuffer(bytes);
    if (image.isEmpty()) throw new UserError('图片已损坏或无法解码。');
    const { width, height } = image.getSize();
    if (!width || !height || width * height > 40_000_000) throw new UserError('图片像素过大，请缩小至 4000 万像素以内。');
    // Preview and API payload use separate encodings; no original file paths leave Main.
    const preview = image.resize({ width: Math.min(width, 1600), quality: 'best' }).toJPEG(86);
    const id = randomUUID();
    const shot: Shot = { id, title: entry?.title ?? basename(path), game: entry?.game ?? '用户截图（游戏待确认）', category: entry?.category ?? '本地导入', source: entry?.source ?? '用户本地文件 · 仅当前会话，不复制原文件', license: entry?.license ?? '用户自有素材，请确认有权使用', width, height, preview: `data:image/jpeg;base64,${preview.toString('base64')}`, imported: !entry, size: bytes.length };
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
  observationInputs(id: string, rois: ImageROI[]): ObservationInput[] {
    const regions = regionsSchema.parse(rois), record = this.get(id);
    const original = nativeImage.createFromBuffer(record.bytes);
    const { width, height } = original.getSize();
    const inputs: ObservationInput[] = [{ region: 'full', roi: null, image: this.payload(id) }];
    for (const roi of regions) {
      // Crop original bytes before resizing. Text crops use lossless PNG.
      let crop = original.crop(pixelRegion(roi, width, height));
      const size = crop.getSize();
      if (Math.max(size.width, size.height) > 2048) crop = crop.resize(size.width >= size.height ? { width: 2048, quality: 'best' } : { height: 2048, quality: 'best' });
      const bytes = crop.toPNG();
      if (bytes.length > 10 * 1024 * 1024) throw new UserError('裁剪区域过大，请缩小区域后重试。');
      inputs.push({ region: roi.kind, roi, image: `data:image/png;base64,${bytes.toString('base64')}` });
    }
    return inputs;
  }
  minimapRaster(id: string, roi: ImageROI): Raster {
    const original = nativeImage.createFromBuffer(this.get(id).bytes), size = original.getSize();
    let crop = original.crop(pixelRegion(roi, size.width, size.height));
    const dimensions = crop.getSize();
    if (Math.min(dimensions.width, dimensions.height) < 64) throw new UserError('小地图框选至少需要 64 × 64 原图像素。');
    if (Math.max(dimensions.width, dimensions.height) > 512) crop = crop.resize(dimensions.width >= dimensions.height ? { width: 512 } : { height: 512 });
    return bitmapRaster(crop.toBitmap(), crop.getSize());
  }
  remove(id: string) { if (!this.get(id).shot.imported) throw new UserError('内置截图不能移除。'); this.records.delete(id); }
}
export function bitmapRaster(bitmap: Buffer, size: { width: number; height: number }): Raster {
  const pixels = new Uint8Array(size.width * size.height);
  for (let i = 0; i < pixels.length; i++) {
    // Electron native bitmaps use BGRA. Saturated dynamic icons are masked out.
    const b = bitmap[i * 4], g = bitmap[i * 4 + 1], r = bitmap[i * 4 + 2];
    pixels[i] = bitmap[i * 4 + 3] < 128 || Math.max(r,g,b) - Math.min(r,g,b) > 100 ? 0 : Math.round(.299 * r + .587 * g + .114 * b);
  }
  return { ...size, pixels };
}
