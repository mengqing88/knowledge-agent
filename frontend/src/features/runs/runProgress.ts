import type { Run, RunEvent, RunStatus } from '../../types/index.ts'

export const terminalKinds = new Set(['completed', 'failed', 'cancelled', 'review_pending', 'rejected'])
export const isActiveRun = (run: RunStatus) => run.status === 'queued' || run.status === 'running'

export function mergeEvents(current: RunEvent[], incoming: RunEvent[]): RunEvent[] {
  const bySeq = new Map(current.map(event => [event.seq, event]))
  for (const event of incoming) if (!bySeq.has(event.seq)) bySeq.set(event.seq, event)
  return [...bySeq.values()].sort((a, b) => a.seq - b.seq)
}

export function runProgress(run: Run, events: RunEvent[]) {
  const steps = [
    {id: 'planner', label: run.mode === 'baseline_rag' ? '整理问题' : '规划'},
    {id: 'retriever', label: '检索'},
    ...(run.mode === 'baseline_rag' ? [] : [{id: 'reranker', label: '筛选证据'}]),
    ...(events.some(e => e.kind === 'tool_started' || (e.kind === 'node_started' && e.payload.node === 'tools')) ? [{id: 'tools', label: '查询工具'}] : []),
    ...(run.mode === 'full_agent' && run.config?.evidence_gate_enabled !== false ? [{id: 'evidence_gate', label: '检查证据'}] : []),
    {id: 'analyst', label: '生成'},
    ...(run.mode === 'full_agent' ? [{id: 'verifier', label: '核验'}] : []),
    {id: 'publish', label: '发布前复核'},
  ]
  const attempt = Math.max(run.attempt, ...events.map(event => event.attempt))
  let stage = '', round = 0, revisions = 0, waitingForQuota = false
  let deferred = false
  let queriesDone: number | undefined, queriesTotal: number | undefined
  let candidates: number | undefined, evidence: number | undefined
  for (const event of events) {
    if (event.attempt !== attempt) continue
    const p = event.payload
    if (event.kind === 'stage_deferred' || event.kind === 'stage_resumed') {
      deferred = event.kind === 'stage_deferred'
      if (typeof p.node === 'string') stage = p.node
      if (typeof p.evidence_count === 'number') evidence = p.evidence_count
    }
    if (event.kind === 'node_started' && typeof p.node === 'string' && p.node !== 'route') {
      stage = p.node
      waitingForQuota = false
      if (stage === 'retriever') {queriesDone = queriesTotal = candidates = evidence = undefined}
    }
    if (event.kind === 'model_started') {
      waitingForQuota = false
      const roles: Record<string, string> = {Planner: 'planner', Embedding: 'retriever', Reranker: 'reranker', EvidenceGate: 'evidence_gate', ToolRouter: 'tools', Analyst: 'analyst', Verifier: 'verifier'}
      stage = roles[String(p.role)] || stage
    }
    if (event.kind === 'provider_http' && (p.phase === 'quota_wait' || p.phase === 'quota_reserved')) {
      waitingForQuota = p.phase === 'quota_wait'
    }
    if (event.kind === 'local_rerank_started') {
      stage = 'reranker'
      if (typeof p.candidate_count === 'number') candidates = p.candidate_count
    }
    if (typeof p.round === 'number') round = p.round
    if (typeof p.revisions === 'number') revisions = p.revisions
    if (event.kind === 'retrieval_progress') {
      queriesDone = Number(p.queries_done); queriesTotal = Number(p.queries_total)
      candidates = Number(p.candidate_count)
    }
    if (event.kind === 'retriever' && typeof p.evidence_count === 'number') evidence = p.evidence_count
    // Old runs may predate node_started; only use their fixed stage names as a fallback.
    if (!stage && ['planner', 'retriever', 'analyst', 'verifier'].includes(event.kind)) stage = event.kind
  }
  const index = steps.findIndex(step => step.id === stage)
  const title = deferred ? '进度已保存，等待模型服务恢复' : run.status === 'running' && waitingForQuota
    ? '等待模型配额释放，将自动继续'
    : stage ? `正在${steps[index]?.label || '处理'}` : (run.status === 'queued' ? '排队等待执行' : '准备处理')
  return {steps, index, title, attempt, round, revisions, queriesDone, queriesTotal, candidates, evidence}
}

export function elapsedTime(createdAt: string, now: number) {
  return formatRunDuration(elapsedSeconds(createdAt, now))
}

export function formatRunDuration(value: number) {
  if (value > 0 && value < 1) return '不到 1 秒'
  const seconds = Math.floor(value)
  return seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`
}

function elapsedSeconds(createdAt: string, now: number) {
  const utc = /(?:Z|[+-]\d\d:\d\d)$/i.test(createdAt) ? createdAt : `${createdAt}Z`
  return Math.max(0, Math.floor((now - Date.parse(utc)) / 1000)) || 0
}

export function runTiming(run: Run, events: RunEvent[], now: number) {
  const attempt = Math.max(run.attempt, ...events.map(event => event.attempt))
  const starts = events.filter(event => event.kind === 'started' && typeof event.created_at === 'string')
  const firstStart = starts.find(event => event.attempt === 1) || starts[0]
  const currentStart = starts.filter(event => event.attempt === attempt).at(-1)
  const queueEnd = firstStart ? Date.parse(
    /(?:Z|[+-]\d\d:\d\d)$/i.test(firstStart.created_at) ? firstStart.created_at : `${firstStart.created_at}Z`,
  ) : now
  const queue = elapsedTime(run.created_at, queueEnd)
  return {
    queue,
    execution: currentStart ? elapsedTime(currentStart.created_at, now) : null,
  }
}

export function queueWaitTime(createdAt: string, now: number) {
  const seconds = elapsedSeconds(createdAt, now)
  const minutes = Math.floor(seconds / 60)
  const remainder = String(seconds % 60).padStart(2, '0')
  return minutes < 60 ? `${minutes}:${remainder}` : `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, '0')}:${remainder}`
}
