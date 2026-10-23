import { z } from 'zod';
// Inputs and gold annotations are deliberately separate; unknown input fields fail closed.
const tool = z.enum(['unknown', 'usable', 'unavailable']);
export const pilotManifestSchema = z.object({
  schemaVersion: z.literal(1),
  game: z.literal('sekiro'),
  gameVersion: z.string().max(100),
  platform: z.string().max(100),
  cases: z.array(z.object({
    id: z.string().regex(/^SK-[DT]-\d{3}$/),
    split: z.enum(['development', 'heldout']),
    image: z.string().min(1).max(2000).nullable(),
    context: z.string().max(1500),
    loadout: z.object({ flameVent: tool, firecracker: tool }).strict(),
    levels: z.array(z.number().int().min(1).max(3)).min(1).max(3)
      .refine(levels => levels.every((level, index) => level === index + 1), '层级必须从L1开始连续递增')
  }).strict()).min(1).max(200)
}).strict().superRefine((manifest, ctx) => {
  if (new Set(manifest.cases.map(c => c.id)).size !== manifest.cases.length) ctx.addIssue({ code: 'custom', message: '案例编号重复' });
  for (const [i, entry] of manifest.cases.entries()) {
    if ((entry.split === 'development') !== entry.id.startsWith('SK-D-')) ctx.addIssue({ code: 'custom', path: ['cases', i, 'id'], message: '编号前缀与开发/留出集合不符' });
  }
});
