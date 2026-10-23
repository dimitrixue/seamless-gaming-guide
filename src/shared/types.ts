export type Mode = 'real' | 'offline';
export const guideCategories = ['entrance', 'mechanism', 'navigation', 'quest', 'boss', 'collection', 'build'] as const;
export type GuideCategory = typeof guideCategories[number];
export type RegionKind = 'minimap' | 'place' | 'quest';
// Coordinates refer to the original image, normalized to [0, 1].
export interface ImageROI { kind: RegionKind; x: number; y: number; width: number; height: number }
export interface ObservationInput { region: RegionKind | 'full'; roi: ImageROI | null; image: string }
export interface Observation {
  id: string; screenshot_id: string; region: RegionKind | 'full'; roi: ImageROI | null;
  kind: 'text' | 'landmark' | 'map_image'; text: string; inferred: boolean;
}
export interface LocationHypothesis {
  id: string; game_id: string; map_id: string; floor_id: string | null;
  score: number; reasons: string[]; observation_ids: string[];
}
export interface RecognitionResult {
  screenshot_id: string; status: 'candidate' | 'unknown'; observations: Observation[];
  candidates: LocationHypothesis[]; message: string;
}
export interface IntentRoute { categories: GuideCategory[]; status: 'matched' | 'unknown'; requires_location: boolean; basis: string[] }
export interface LocationConfirmation { source: 'manual' | 'candidate'; screenshot_id: string | null; candidate_id: string | null }
export interface MapPoint { x: number; y: number }
export interface MapRequirement { condition_id: string; value: string }
export interface MapPack {
  id: string; game_id: string; map_id: string; floor_id: string; version: string; game_versions: string[];
  title: string; image: string; width: number; height: number;
  source: { title: string; url: string; license: string }; coordinate_system: 'image-pixels';
  prerequisites: MapRequirement[];
  pois: { id: string; name: string; point: MapPoint; radius: number; prerequisites: MapRequirement[] }[];
  graph: { nodes: { id: string; point: MapPoint; radius: number }[];
    edges: { from: string; to: string; prerequisites: MapRequirement[] }[] } | null;
}
export interface LocalizationInput { player: MapPoint; circular: boolean }
export interface LocalizationResult {
  status: 'located' | 'unknown'; screenshot_id: string; observed_at: string;
  pack_id: string | null; pack_version: string | null; point: MapPoint | null; error_radius: number | null;
  message: string; metrics: { matches: number; inliers: number; coverage: number; rmse: number } | null;
}
export interface SpatialAdvice {
  status: 'ready' | 'needs_context' | 'unavailable'; message: string;
  missing_conditions: MissingCondition[]; target_id: string | null; path: MapPoint[];
}
export interface MapView { pack: Omit<MapPack, 'image'>; image: string; nearby: { id: string; name: string; min_distance: number; max_distance: number; missing: string[] }[] }
export interface GameContext {
  game_id: string | null; map_id: string | null; floor_id: string | null;
  version: string | null; category: GuideCategory | null; question: string;
  task_state: Record<string, string>;
}
export interface GuideCatalog {
  games: { id: string; name: string; aliases: string[]; versions: string[] }[];
  maps: { id: string; game_id: string; name: string; aliases: string[]; floors: { id: string; name: string; aliases?: string[] }[] }[];
  conditions: { id: string; label: string; values: { id: string; label: string }[] }[];
}
export interface GuideChunk {
  chunk_id: string; game_id: string; map_id: string | null; floor_id: string | null;
  category: GuideCategory; title: string; keywords: string[]; body: string;
  source_id: string; versions: string[]; prerequisites: { condition_id: string; value: string }[];
  layers: { '1': string; '2': string; '3': string };
}
export interface GuideSource { id: string; title: string; url: string; accessed: string; attribution: string }
export interface MissingCondition { id: string; question: string }
export interface EvidenceBundle {
  corpus_version: string; context: GameContext; chunks: GuideChunk[]; evidence_ids: string[];
}
export interface Citation { evidence_id: string; label: string; url: string | null; excerpt: string }
export type GuidanceResult = { status: 'ready'; hint: Hint; evidence_ids: string[]; corpus_version: string }
  | { status: 'needs_context' | 'no_evidence'; message: string; missing_conditions: MissingCondition[] };
export interface Shot {
  id: string; title: string; game: string; category: string; source: string;
  license: string; width: number; height: number; preview: string; imported: boolean; size: number;
}
export interface Hint {
  scene_summary: string; visible_evidence: string[]; confidence: 'low' | 'medium' | 'high';
  is_stuck: 'yes' | 'no' | 'uncertain'; hint_level: number; hint_title: string;
  hint_text: string; uncertainty_note: string; follow_up_question: string | null;
  evidence_ids?: string[]; missing_conditions?: MissingCondition[]; citations?: Citation[];
}
export interface KeyStatus { configured: boolean; storage: 'encrypted' | 'memory' | 'environment' | 'none'; secureAvailable: boolean }
export interface Snapshot { selected: string | null; mode: Mode; hints: Hint[]; busy: boolean; elapsed: number | null;
  context: GameContext | null; guidance: GuidanceResult | null; evidence_ids: string[]; corpus_version: string | null;
  rois: ImageROI[]; recognition: RecognitionResult | null; location_confirmation: LocationConfirmation | null; intent: IntentRoute | null;
  localization: LocalizationResult | null; spatial_advice: SpatialAdvice | null }
export type Result<T> = { ok: true; data: T } | { ok: false; error: string };
export interface DesktopAPI {
  gallery(): Promise<Result<{ shots: Shot[]; warnings: string[] }>>;
  importImages(): Promise<Result<{ shots: Shot[]; warnings: string[] }>>;
  remove(id: string): Promise<Result<void>>;
  select(id: string, mode: Mode): Promise<Result<Snapshot>>;
  guideCatalog(): Promise<Result<GuideCatalog>>;
  updateContext(context: GameContext): Promise<Result<Snapshot>>;
  updateRegions(rois: ImageROI[]): Promise<Result<Snapshot>>;
  recognize(): Promise<Result<Snapshot>>;
  confirmLocation(input: { candidate_id: string; floor_id: string | null }): Promise<Result<Snapshot>>;
  localize(input: LocalizationInput): Promise<Result<Snapshot>>;
  mapView(): Promise<Result<MapView | null>>;
  routeTo(target_id: string): Promise<Result<Snapshot>>;
  invalidatePosition(): Promise<Result<Snapshot>>;
  analyze(input: { restart: boolean }): Promise<Result<Snapshot>>;
  cancel(): Promise<Result<void>>;
  keyStatus(): Promise<Result<KeyStatus>>;
  saveKey(key: string): Promise<Result<KeyStatus>>;
  clearKey(): Promise<Result<KeyStatus>>;
  testConnection(): Promise<Result<{ elapsed: number }>>;
}
declare global { interface Window { yinduren: DesktopAPI } }
