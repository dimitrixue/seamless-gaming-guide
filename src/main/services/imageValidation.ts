import { UserError } from './errors';
export function detectMime(bytes: Uint8Array): 'image/png' | 'image/jpeg' | 'image/webp' {
  const b = Buffer.from(bytes);
  if (b.subarray(0, 8).equals(Buffer.from([137,80,78,71,13,10,26,10]))) return 'image/png';
  if (b[0] === 255 && b[1] === 216 && b[2] === 255) return 'image/jpeg';
  if (b.subarray(0,4).toString() === 'RIFF' && b.subarray(8,12).toString() === 'WEBP') return 'image/webp';
  throw new UserError('图片格式不支持，请选择有效的 PNG、JPEG 或 WebP（不支持 GIF）。');
}
export function validateSize(size: number) {
  if (size <= 0 || size > 15 * 1024 * 1024) throw new UserError('图片为空或超过 15 MiB，请先缩小后再导入。');
}
