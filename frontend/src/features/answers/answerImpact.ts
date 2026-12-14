import type { AnswerImpact, AnswerImpactDetail, ImpactLocation } from '../../types/index'

export type ImpactDecision = 'reconfirmed' | 'revision_requested' | 'dismissed'

export const REASON_LABELS: Record<string, string> = {
  version_changed: '文档已更新',
  supplement_added: '新增补充文件',
  document_removed: '文档已移出',
}
/**
 * For a version change, say whether the answer's own cited text moved. A quote
 * change needs a close look; an update elsewhere in the document is usually
 * safe to reconfirm. "unknown" keeps the decision with the reviewer.
 */
export const CITATION_CHANGE_LABELS: Record<string, string> = {
  quote_changed: '引用内容已变化',
  document_updated: '文档更新，引用原文仍在',
  unknown: '需人工确认引用',
}
export const STATUS_LABELS: Record<string, string> = {
  pending: '待复核',
  reconfirmed: '已确认仍成立',
  revision_requested: '已请求修订',
  dismissed: '已忽略',
}
export const DECISION_LABELS: Record<ImpactDecision, string> = {
  reconfirmed: '确认答案仍成立',
  revision_requested: '请求修订答案',
  dismissed: '忽略本次变更',
}

export function reasonLabel(reason: string) {return REASON_LABELS[reason] || reason}
export function statusLabel(status: string) {return STATUS_LABELS[status] || status}
export function citationChangeLabel(change?: string) {
  return change ? (CITATION_CHANGE_LABELS[change] || change) : ''
}
export function isPending(impact: AnswerImpact) {return impact.status === 'pending'}

/**
 * Local pre-submit checks mirroring the server's decide() constraints:
 * a stale impact hash must not be decided on, and every decision other than
 * "reconfirmed" needs a written reason. The server recomputes the hash itself;
 * this only prevents obviously stale forms from being sent.
 */
export function impactDecisionPayload(
  detail: Pick<AnswerImpactDetail, 'impact_sha256'>,
  seenSha256: string,
  decision: ImpactDecision,
  note: string,
): {error: string} | {body: {decision: ImpactDecision; impact_sha256: string; note?: string}} {
  if (seenSha256 !== detail.impact_sha256) {
    return {error: '文档或答案已变化，请重新查看后再决定'}
  }
  const trimmed = note.trim()
  if (decision !== 'reconfirmed' && trimmed.length < 3) {
    return {error: '请说明复核理由'}
  }
  return {body: {decision, impact_sha256: detail.impact_sha256, ...(trimmed ? {note: trimmed} : {})}}
}

export function locationLabel(location?: ImpactLocation | null) {
  if (!location) return '位置未记录'
  const parts: string[] = []
  if (location.section) parts.push(location.section)
  if (typeof location.page_index === 'number') parts.push(`第 ${location.page_index + 1} 页`)
  if (typeof location.char_start === 'number' && typeof location.char_end === 'number') {
    parts.push(`字符 ${location.char_start}–${location.char_end}`)
  }
  return parts.length ? parts.join(' · ') : '位置未记录'
}
