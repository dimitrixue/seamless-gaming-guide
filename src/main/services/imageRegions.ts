import { z } from 'zod';
import type { ImageROI } from '../../shared/types';
export const regionsSchema = z.array(z.object({
  kind: z.enum(['minimap', 'place', 'quest']), x: z.number().min(0).max(1), y: z.number().min(0).max(1),
  width: z.number().min(0.005).max(1), height: z.number().min(0.005).max(1)
}).strict().refine(r => r.x + r.width <= 1.00000001 && r.y + r.height <= 1.00000001)).max(3)
  .refine(rois => new Set(rois.map(r => r.kind)).size === rois.length);
export function pixelRegion(roi: ImageROI, width: number, height: number) {
  const [valid] = regionsSchema.parse([roi]);
  const x = Math.min(width - 1, Math.floor(valid.x * width)), y = Math.min(height - 1, Math.floor(valid.y * height));
  return { x, y, width: Math.max(1, Math.min(width - x, Math.ceil(valid.width * width))), height: Math.max(1, Math.min(height - y, Math.ceil(valid.height * height))) };
}
