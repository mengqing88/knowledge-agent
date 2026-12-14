import type { Corpus, PaperVersion, Run, Snapshot, RunEvent, User, Member, Role, Trace, HistoryItem, Health, HealthReady, RetentionPreview, RetentionCleanupResult, CodeRepairTask, CodeRepairReview, RepairExperience, AnswerImpact, AnswerImpactDetail, AnswerImpactReview, ServiceMetrics, BatchQuestionResult } from '../types/index'
import type { Evidence, PersonalModel, ReviewAssessment, ReviewBatch, ReviewBatchListItem, ReviewBatchPreview, ReviewBatchRequest, ReviewCase, ReviewCaseRow, ReviewDiagnosis, ReviewReference, ReviewRetest, ReviewStandard, ReviewTraceEvent, RunStatus } from '../types/index'

export class ApiError extends Error {
  status: number
  constructor(message: string, status: number) {super(message); this.status = status}
}
export const MAX_SNAPSHOT_DOCUMENTS = 100
export function snapshotLimitMessage(count: number) {
  return count > MAX_SNAPSHOT_DOCUMENTS ? `每次问答最多使用 ${MAX_SNAPSHOT_DOCUMENTS} 份文档，请取消勾选 ${count - MAX_SNAPSHOT_DOCUMENTS} 份。` : ''
}
const pendingRequests = new Set<AbortController>()
export function cancelPendingRequests() {
  for (const controller of pendingRequests) controller.abort()
  pendingRequests.clear()
}
async function send(url: string, init: RequestInit = {}): Promise<{response: Response; body: unknown}> {
  const controller = new AbortController(), externalSignal = init.signal
  const abort = () => controller.abort(externalSignal?.reason)
  if (externalSignal?.aborted) abort()
  else externalSignal?.addEventListener('abort', abort, {once: true})
  pendingRequests.add(controller)
  try {
    const response = await fetch(url, {...init, signal: controller.signal, credentials: 'same-origin'})
    const body = await response.json().catch(() => ({}))
    controller.signal.throwIfAborted()
    return {response, body}
  } finally {
    pendingRequests.delete(controller)
    externalSignal?.removeEventListener('abort', abort)
  }
}
function failure(body: unknown, status: number) {
  const detail = (body as {detail?: unknown})?.detail
  return new ApiError(typeof detail === 'string' ? detail : `请求失败（${status}）`, status)
}
async function request<T>(url: string, init: RequestInit = {}): Promise<T> {
  const {response, body} = await send(url, init)
  if (!response.ok) throw failure(body, response.status)
  return body as T
}
/** Keyset-paged list: the body stays a plain array, the next cursor travels in a header. */
async function paged<T>(url: string): Promise<{items: T; next?: string}> {
  const {response, body} = await send(url)
  if (!response.ok) throw failure(body, response.status)
  return {items: body as T, next: response.headers.get('X-Next-Cursor') || undefined}
}
const json = (method: string, body?: unknown): RequestInit => ({method, headers: {'Content-Type': 'application/json'}, ...(body === undefined ? {} : {body: JSON.stringify(body)})})
export const api = {
  evolution: <T>(corpus:string, path = '', body?:unknown) =>
    request<T>(`/api/corpora/${corpus}/evolution${path}`, body === undefined ? {} : json('POST',body)),
  login: (username: string, password: string) => request<User>('/api/auth/login', json('POST', {username, password})),
  register: (username: string, password: string) => request<User>('/api/auth/register', json('POST', {username, password})),
  me: () => request<User>('/api/auth/me'),
  logout: () => request('/api/auth/logout', json('POST')),
  personalModel: (signal: AbortSignal) => request<PersonalModel>('/api/auth/me/chat-model', {signal}),
  savePersonalModel: (body: Omit<PersonalModel, 'has_api_key'> & {api_key?: string}, signal: AbortSignal) =>
    request<PersonalModel>('/api/auth/me/chat-model', {...json('PUT', body), signal}),
  deletePersonalModel: (signal: AbortSignal) =>
    request<PersonalModel>('/api/auth/me/chat-model', {method: 'DELETE', signal}),
  health: () => request<Health>('/api/health'),
  // Readiness may answer 503; the body is the guide, so do not throw on status.
  healthReady: async () => (await send('/api/health/ready')).body as HealthReady,
  corpora: () => request<Corpus[]>('/api/corpora'),
  createCorpus: (name: string) => request<Corpus>('/api/corpora', json('POST', {name})),
  renameCorpus: (id: string, name: string) => request<{id: string; name: string}>(`/api/corpora/${id}`, json('PATCH', {name})),
  members: (id: string) => request<Member[]>(`/api/corpora/${id}/members`),
  addMember: (id: string, username: string, role: Role, password?: string) => request<Omit<Member, 'is_owner'>>(`/api/corpora/${id}/members`, json('POST', {username, role, ...(password ? {password} : {})})),
  setRole: (id: string, userId: string, role: Role) => request(`/api/corpora/${id}/members/${userId}`, json('PATCH', {role})),
  removeMember: (id: string, userId: string) => request(`/api/corpora/${id}/members/${userId}`, {method: 'DELETE'}),
  papers: (id: string, history = false, signal?: AbortSignal) => request<PaperVersion[]>(`/api/corpora/${id}/papers?include_history=${history}`, {signal}),
  upload: (id: string, file: File, fields: {title: string; folder: string; tags: string; paper_id?: string; draft_effective_on?: string},
    key?: string) => {
    const body = new FormData(); body.append('file', file)
    Object.entries(fields).forEach(([key, value]) => {if (value) body.append(key, value)})
    const headers = new Headers()
    if (key !== undefined) headers.set('Idempotency-Key', key)
    return request<PaperVersion>(`/api/corpora/${id}/papers`, {method: 'POST', body, headers})
  },
  editDocument: (id: string, title: string, folder: string, tags: string[]) =>
    request<{id: string; title: string; folder: string; tags: string[]}>(`/api/documents/${id}`,
      json('PATCH', {title, folder, tags})),
  deleteDocument: (id: string) => request(`/api/documents/${id}`, {method: 'DELETE'}),
  retry: (id: string) => request<PaperVersion>(`/api/paper-versions/${id}/retry`, json('POST')),
  snapshot: async (id: string, versionIds: string[], mode = 'full_agent', key?: string) => {
    const message = snapshotLimitMessage(versionIds.length)
    if (message) throw new Error(message)
    const init = json('POST', {paper_version_ids: versionIds, mode})
    const headers = new Headers(init.headers)
    if (key !== undefined) headers.set('Idempotency-Key', key)
    return request<Snapshot>(`/api/corpora/${id}/snapshots`, {...init, headers})
  },
  readSnapshot: (id: string) => request<Snapshot>(`/api/snapshots/${id}`),
  createRun: (id: string, question: string, key: string, parent?: string, mode = 'full_agent') => request<Run>('/api/question-runs', {...json('POST', {snapshot_id: id, question, parent_run_id: parent, mode}), headers: {'Content-Type': 'application/json', 'Idempotency-Key': key}}),
  createRunBatch: (id: string, questions: string[], key: string, mode = 'full_agent') => request<{snapshot_id: string; results: BatchQuestionResult[]}>('/api/question-runs/batch', {...json('POST', {snapshot_id: id, questions, mode}), headers: {'Content-Type': 'application/json', 'Idempotency-Key': key}}),
  batchStatus: (snapshotId: string, ids: string[], signal: AbortSignal) => {
    const params = new URLSearchParams(ids.map(id => ['ids', id]))
    return request<RunStatus[]>(`/api/snapshots/${snapshotId}/question-runs/status?${params}`, {signal})
  },
  run: (id: string, signal?: AbortSignal) => request<Run>(`/api/question-runs/${id}`, {signal}),
  history: (id: string, cursor?: string) => paged<HistoryItem[]>(`/api/corpora/${id}/question-runs?limit=50${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`),
  cancel: (id: string) => request<Run>(`/api/question-runs/${id}/cancel`, json('POST')),
  replay: (id: string) => request<Run>(`/api/question-runs/${id}/replay`, {method: 'POST', headers: {'Idempotency-Key': `replay-${id}`}}),
  events: (id: string, after = 0, signal?: AbortSignal) => request<RunEvent[]>(`/api/question-runs/${id}/events?stream=false&after_seq=${after}`, {signal}),
  trace: (id: string) => request<Trace>(`/api/question-runs/${id}/trace`),
  feedback: (id: string, text: string, category: string, key: string) => request<{message: string; clarification?: string}>(`/api/answers/${id}/reviews`, {...json('POST', {text, category}), headers: {'Content-Type': 'application/json', 'Idempotency-Key': key}}),
  reviews: (id: string) => request<Array<{id: string; text: string; category: string; clarification?: string}>>(`/api/answers/${id}/reviews`),
  reviewCase: (feedbackId: string) => request<ReviewCase | null>(`/api/review-cases/feedback/${feedbackId}`),
  diagnoseReview: (feedbackId: string, original_quote: string, manual: boolean) => request<{
    proposal: ReviewDiagnosis; reference: Evidence | null; events: ReviewTraceEvent[]; references: ReviewReference[]
    scope: Array<{id: string; title: string}>
    predecessors?: Array<{id: string; created_at: string}>
  }>(`/api/review-cases/feedback/${feedbackId}/diagnose`, json('POST', {original_quote, manual})),
  confirmReviewCase: (feedbackId: string, standard: ReviewStandard) => request<ReviewCase>(
    `/api/review-cases/feedback/${feedbackId}`, json('POST', standard)),
  retestReviewCase: (caseId: string, key: string) => request<RunStatus>(`/api/review-cases/${caseId}/runs`,
    {...json('POST'), headers: {'Idempotency-Key': key}}),
  reviewRetest: (caseId: string, runId: string) => request<ReviewRetest>(`/api/review-cases/${caseId}/runs/${runId}`),
  assessRetest: (caseId: string, runId: string) => request<ReviewAssessment>(
    `/api/review-cases/${caseId}/runs/${runId}/assess`, json('POST')),
  confirmRetest: (caseId: string, runId: string, assessment: ReviewAssessment, answer_sha256: string) =>
    request<ReviewAssessment>(`/api/review-cases/${caseId}/runs/${runId}/decision`, json('POST', {...assessment, answer_sha256})),
  reviewCases: (filters: Record<string, string>) => paged<ReviewCaseRow[]>(`/api/review-cases?${new URLSearchParams(filters)}`),
  reviewBatches: (cursor?: string) => paged<ReviewBatchListItem[]>(`/api/review-batches?${new URLSearchParams(cursor ? {cursor} : {})}`),
  previewReviewBatch: (body: ReviewBatchRequest) => request<ReviewBatchPreview>('/api/review-batches/preview', json('POST', body)),
  createReviewBatch: (body: ReviewBatchRequest, key: string) => request<{id: string}>('/api/review-batches', {
    ...json('POST', body), headers: {'Content-Type': 'application/json', 'Idempotency-Key': key},
  }),
  reviewBatch: (id: string) => request<ReviewBatch>(`/api/review-batches/${id}`),
  retryReviewBatch: (id: string, key: string) => request<{id: string}>(`/api/review-batches/${id}/retry-failed`, {
    ...json('POST'), headers: {'Idempotency-Key': key},
  }),
  confirmMemorySuggestion: (answerId: string, index: number, reason: string) =>
    request<{id: string; kind: string; status: string}>(`/api/answers/${answerId}/memory-suggestions/${index}/confirm`,
      json('POST', {reason})),
  answerReviewQueue: (id: string, cursor?: string) => paged<Array<{run: Run}>>(`/api/corpora/${id}/answer-reviews?limit=50${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`),
  snapshotCapacity: (id: string, versionIds: string[], mode: string) => request<{applies: boolean; allowed: boolean; chunks?: number; characters?: number; max_chunks?: number; max_characters?: number; over_chunks?: number; over_characters?: number; contributors?: Array<{label: string; chunks: number; characters: number}>; detail?: string}>(`/api/corpora/${id}/snapshot-capacity`, json('POST', {paper_version_ids: versionIds, mode})),
  decideAnswer: (id: string, answer_sha256: string, decision: 'accept' | 'reject', reason?: string) => request<{status: string; decision: string; reason?: string}>(`/api/answers/${id}/approval`, json('POST', {answer_sha256, decision, reason})),
  serviceMetrics: (corpusId: string, days = 7, purpose = 'business') =>
    request<ServiceMetrics>(`/api/corpora/${corpusId}/service-metrics?days=${days}${purpose === 'business' ? '' : `&purpose=${purpose}` }`),
  retentionPreview: (corpusId: string, days = 90) => request<RetentionPreview>(`/api/corpora/${corpusId}/retention-preview?days=${days}`),
  retentionCleanup: (corpusId: string, days: number, categories: string[], confirm: string) =>
    request<RetentionCleanupResult>(`/api/corpora/${corpusId}/retention-cleanup`,
      json('POST', {days, categories, confirm})),
  answerImpacts: (corpusId: string, includeUnchanged = false) => request<AnswerImpact[]>(
    `/api/corpora/${corpusId}/answer-impacts${includeUnchanged ? '?include_unchanged=true' : ''}`),
  answerImpactDetail: (answerId: string, paperId: string) => request<AnswerImpactDetail>(`/api/answers/${answerId}/impact/${paperId}`),
  reviewAnswerImpact: (answerId: string, paperId: string, body: {decision: string; impact_sha256: string; note?: string}) => request<AnswerImpactReview>(`/api/answers/${answerId}/impact/${paperId}/review`, json('POST', body)),
  startImpactRevision: (answerId: string, paperId: string) => request<Run>(`/api/answers/${answerId}/impact/${paperId}/revision`, json('POST', {})),
  confirmBoundary: (answerId: string, paperId: string, impact_sha256: string) =>
    request<{run_ids: string[]}>(`/api/answers/${answerId}/impact/${paperId}/boundary`, json('POST', {impact_sha256})),
  codeTasks: () => request<CodeRepairTask[]>('/api/code-repair/tasks'),
  codeReview: (id: string) => request<CodeRepairReview | null>(`/api/code-repair/tasks/${id}/review`),
  createCodeTask: (repository_path: string, base_ref: string, objective: string) => request<CodeRepairTask>('/api/code-repair/tasks', json('POST', {repository_path, base_ref, objective})),
  codeFiles: (id: string) => request<{files: string[]}>(`/api/code-repair/tasks/${id}/files`),
  proposeCodePatch: (id: string, files: string[]) => request<CodeRepairTask>(`/api/code-repair/tasks/${id}/propose`, json('POST', {files})),
  testCodePatch: (id: string) => request<CodeRepairTask>(`/api/code-repair/tasks/${id}/test`, json('POST')),
  cleanupRejectedCodeTask: (id: string) => request<CodeRepairTask>(`/api/code-repair/tasks/${id}/cleanup`, json('POST')),
  reviewCodePatch: (id: string, decision: 'accept' | 'reject', reason?: string, feedback_category = 'unclear', root_cause_layer = 'unknown', uncertainty?: string) => request<{id: string; task_id: string; decision: string; artifact_sha256: string; bundle_sha256: string; reason?: string}>(`/api/code-repair/tasks/${id}/review`, json('POST', {decision, reason, feedback_category, root_cause_layer, uncertainty})),
  codeExperiences: () => request<RepairExperience[]>('/api/code-repair/experiences'),
}
