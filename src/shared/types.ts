export type Mode = 'real' | 'offline';
export interface Shot {
  id: string; title: string; game: string; category: string; source: string;
  license: string; width: number; height: number; preview: string; imported: boolean; size: number;
}
export interface Hint {
  scene_summary: string; visible_evidence: string[]; confidence: 'low' | 'medium' | 'high';
  is_stuck: 'yes' | 'no' | 'uncertain'; hint_level: number; hint_title: string;
  hint_text: string; uncertainty_note: string; follow_up_question: string | null;
}
export interface KeyStatus { configured: boolean; storage: 'encrypted' | 'memory' | 'environment' | 'none'; secureAvailable: boolean }
export interface Snapshot { selected: string | null; mode: Mode; hints: Hint[]; busy: boolean; elapsed: number | null }
export type Result<T> = { ok: true; data: T } | { ok: false; error: string };
export interface DesktopAPI {
  gallery(): Promise<Result<{ shots: Shot[]; warnings: string[] }>>;
  importImages(): Promise<Result<{ shots: Shot[]; warnings: string[] }>>;
  remove(id: string): Promise<Result<void>>;
  select(id: string, mode: Mode): Promise<Result<Snapshot>>;
  analyze(input: { context: string; restart: boolean }): Promise<Result<Snapshot>>;
  cancel(): Promise<Result<void>>;
  keyStatus(): Promise<Result<KeyStatus>>;
  saveKey(key: string): Promise<Result<KeyStatus>>;
  clearKey(): Promise<Result<KeyStatus>>;
  testConnection(): Promise<Result<{ elapsed: number }>>;
}
declare global { interface Window { yinduren: DesktopAPI } }
