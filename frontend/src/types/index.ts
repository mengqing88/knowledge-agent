export type Status = 'queued' | 'running' | 'review_pending' | 'rejected' | 'completed' | 'failed' | 'cancelled'
export type Role = 'admin' | 'editor' | 'reader'
export interface User { id: string; username: string }
export interface PersonalModel {
  base_url: string
  model: string
  enabled: boolean
  has_api_key: boolean
}
export interface Member extends User { role: Role; is_owner: boolean }
export interface Corpus { id: string; name: string; role: Role; created_at: string }
export interface PaperVersion {
  id: string; paper_id: string; title: string; filename: string; sha256: string; status: string
  error?: string; page_count?: number; warnings: string[]; created_at: string; byte_size: number; file_url: string
  folder: string; tags: string[]; is_active: boolean; format: string
}
export interface Snapshot { id: string; corpus_id: string; manifest: Array<{title: string; paper_version_id: string; index_revision_id: string}> }
export interface Evidence {
  id: string; quote: string; title: string; paper_version_id: string; block_id: string; char_start: number; char_end: number; pdf_page_index: number; pdf_page_number: number
  printed_page_label?: string; bbox: number[]; file_url: string; section: string; location_kind: string; location_label: string
}
export interface Claim { id: string; text: string; conditions: string[]; semantic_verified: boolean; evidence: Array<{evidence_id: string; relation: string}> }
export interface Answer { id: string; evidence_status: string; claims: Claim[]; evidence: Evidence[]; gaps: string[]; issues: Array<{type: string; message: string}>; stop_reason: string; clarification?: string; usage: Record<string, number> }
export interface Degradation { kind: string; round?: number; code?: string; stage?: string; message?: string }
export interface RunStatus { id: string; status: Status; error?: string | null; elapsed_seconds?: number | null }
export interface Run extends RunStatus { request_id: string; is_owner: boolean; corpus_id: string; question: string; snapshot_id: string; mode: string; attempt: number; config?: {evidence_gate_enabled?: boolean}; answer?: Answer; answer_sha256?: string | null; answer_review?: {decision: string; reason?: string} | null; degradations?: Degradation[]; created_at: string }
export interface RunEvent { seq: number; kind: string; attempt: number; payload: {message?: string; [key: string]: unknown}; created_at: string }
export interface HistoryItem {id: string; question: string; status: Status; created_at: string}
export interface BatchQuestionResult {
  index: number
  question: string
  run?: Run
  error?: {status: number; code: string; message: string}
  unavailable?: boolean
}
export interface Trace {request_id: string; nodes: Array<{node: string; seconds: number; error?: string}>; retrievals: Array<{round: number; query: string; rankings: Array<{chunk_id: string; title: string; score: number}>}>; followup_count: number; error?: string}
export interface Health {database: string; execution: string; diagnostic_mode: boolean; code_repair?: boolean}
export interface RetentionCategory {count: number; bytes?: number; oldest?: string | null}
export interface RetentionPreview {
  days: number; cutoff: string; read_only: boolean
  categories: {
    question_runs: RetentionCategory; run_events: RetentionCategory
    model_calls: RetentionCategory; superseded_versions: RetentionCategory
  }
  out_of_scope: string[]; note: string
}
export interface RetentionCleanupResult {
  days: number; cutoff: string; terminal_runs: number
  deleted: Record<string, number>; backup: string; sha256: string; kept: string[]
}
export interface HealthCheck {status: string; detail?: string | null}
export interface HealthReady {
  status: string
  failed: string[]
  checks: Record<string, HealthCheck>
  deployment: string
  model_configured: boolean
  embedding_configured: boolean
}
export interface CodeTestEnvironment {
  image_id: string; command: string[]; network: string; read_only_root: boolean; workspace_read_only: boolean
  memory: string; cpus: string; pids: string; file_manifest_sha256: string
  docker_engine: {endpoint: string; context: string; client_version: string; server_version: string}
}
export interface CodeRepairTask {
  id: string; repository: string; objective: string; base_ref: string; base_commit: string
  selected_files: string[]; status: string; summary?: string; patch_sha256?: string; patch?: string
  test_exit_code?: number; test_output?: string; test_environment?: CodeTestEnvironment
  verification_sha256?: string; workspace_state: string; error?: string; created_at: string
}
export interface RepairExperience {
  id: string; task_id: string; artifact_sha256: string; objective: string; summary: string
  verified_command: string; verified_result: string; created_at: string
}
export interface CodeRepairReview {
  id: string; task_id: string; decision: string; artifact_sha256: string; bundle_sha256?: string
  reason?: string; feedback_category: string; root_cause_layer: string; uncertainty?: string
  reviewer_id: string; created_at: string
}
export interface ImpactLocation {
  page_index?: number | null; section?: string | null; char_start?: number | null; char_end?: number | null
}
export interface AnswerImpact {
  id: string; run_id: string; answer_id: string; question: string; paper_id: string; title: string
  reason: string; snapshot_version_id?: string | null; snapshot_sha256: string
  detected_version_id?: string | null; detected_sha256?: string | null
  status: string; reviewer_id?: string | null; note?: string | null; decided_at?: string | null
  impact_sha256: string; citation_change?: string; answer_published_at: string
  revision_run_id?: string | null; revision_initiator_id?: string | null
}
export interface ImpactQuote {
  block_id: string; char_start?: number | null; char_end?: number | null
  quote: string; location?: ImpactLocation | null
}
export interface ImpactClaim {
  position: number; text: string; conditions: string[]; quotes: ImpactQuote[]
}
export interface ImpactSection {
  block_id: string; section?: string | null
  location?: ImpactLocation | null; text: string; matches_published_quote: boolean
}
export interface AnswerImpactDetail {
  id: string; answer_id: string; run_id: string; question: string; title: string; reason: string
  snapshot_version_id?: string | null; snapshot_sha256: string
  detected_version_id?: string | null; detected_sha256?: string | null; impact_sha256: string
  claims: ImpactClaim[]; published_quotes: ImpactQuote[]; current_sections: ImpactSection[]
  successor_run_id?: string | null; successor_status?: string | null
  revision?: {run_id: string; initiator_id?: string | null; snapshot_id?: string | null;
              impact_sha256?: string | null; created_at?: string | null} | null
}
export interface AnswerImpactReview {
  id: string; answer_id: string; paper_id: string; status: string
  reason?: string | null; note?: string | null; reviewer_id?: string | null; decided_at?: string | null
}
/** Mirrors GET /api/corpora/{id}/service-metrics. Null means unmeasured, never zero. */
export interface ServiceMetrics {
  corpus_id: string
  cutoff: string
  runs: {
    total: number
    by_status: Record<string, number>
    finished: number
    failure_rate: number | null
    node_seconds: {p50: number | null; p95: number | null; samples: number; coverage: string}
    answers: {count: number; coverage: string}
  }
  models: {total: number; by_status: Record<string, number>; failure_rate: number | null; source: string}
  degradations: {total: number; by_code: Record<string, number>; source: string}
  queue: {queued: number; running: number; oldest_queued: string | null; source: string}
  ingestion: {
    count: number
    by_status: Record<string, number>
    phases: Record<'queue' | 'parse' | 'chunk' | 'index' | 'total',
                   {p50: number | null; p95: number | null; samples: number}>
    coverage: string
    source: string
  }
}
