export const encounterIds = ['kawarada', 'ogre_outskirts', 'tenzen', 'gyoubu'] as const;
export type EncounterId = typeof encounterIds[number];
export type ToolState = 'unknown' | 'usable' | 'unavailable';
export interface GuideOptions {
  strategy: 'baseline' | 'sekiro';
  flameVent: ToolState;
  firecracker: ToolState;
}
export const defaultGuideOptions: GuideOptions = { strategy: 'baseline', flameVent: 'unknown', firecracker: 'unknown' };
export interface GuideEvidence {
  cardId: string; title: string; text: string;
  sourceId: string; sourceTitle: string; section: string;
  supportingSources: { sourceId: string; sourceTitle: string; section: string; supports: string }[];
}
export interface Grounding {
  packVersion: string;
  status: 'matched' | 'exploration_guidance' | 'needs_context' | 'out_of_scope';
  encounter: string | null;
  reason: string;
  evidence: GuideEvidence[];
  missingConditions: string[];
  recognitionCached: boolean;
  recognitionMs: number;
  retrievalMs: number;
  review: string;
}
export interface NavigationOption {
  kind: 'main_route' | 'optional_exploration' | 'interact_or_collect' | 'prepare_or_backtrack';
  title: string;
  action: string;
  evidence: string[];
}
export interface NavigationGuidance {
  location: string;
  confidence: 'low' | 'medium' | 'high' | 'unknown';
  locationEvidence: string[];
  options: NavigationOption[];
  sourceNote: string;
}
