import type { Degradation } from '../../types/index'
import type { ConnectionState } from '../runs/runStream'

/**
 * Display copy for the workbench. It lives in features/ rather than in a
 * component so that the wording has one source and can be reviewed without
 * opening a template. The components index these maps directly, so a missing
 * key stays blank exactly as before.
 */
export const statusNames: Record<string, string> = {
  uploaded: '等待处理', parsing: '解析中', indexing: '建立索引', ready: '可用',
  failed: '处理失败', queued: '排队中', running: '正在处理', review_pending: '待人工审核',
  rejected: '审核未通过', completed: '已发布', cancelled: '已取消',
}
export const answerNames: Record<string, string> = {
  supported: '已有依据', partial: '部分回答', conflicted: '存在分歧',
  insufficient: '材料不足', needs_clarification: '需要澄清',
}
export const connectionNames: Record<ConnectionState, string> = {
  connecting: '正在连接进度', live: '进度实时更新', recovering: '正在补读进度',
  reconnecting: '连接中断，正在重连；后台任务继续运行', closed: '',
}
export const feedbackNames: Record<string, string> = {
  unclear: '原因待澄清', preference: '表达偏好', factual_error: '事实错误',
  execution_failure: '执行失败', missing_scenario: '遗漏内容',
  requirement_change: '需求变化', unable_to_complete: '当前无法完成',
}
export const roleNames: Record<string, string> = {admin: '管理员', editor: '编辑者', reader: '阅读者'}
export const degradationLabels: Record<string, string> = {
  candidate_contraction: '候选过多，已收缩后再重排',
  identifier_reserved: '按唯一编号保送了原文',
  keyword_only: '向量检索不可用，本轮仅用关键词召回',
  local_reranker_config: '本地重排环境不可用',
  local_reranker_failed: '本地重排执行失败',
}

/** One line per distinct degradation, in the order the run reported them. */
export function describeDegradations(degradations: Degradation[]): string {
  const texts = degradations.map(item =>
    degradationLabels[item.code || ''] || item.message || item.code || item.kind)
  return Array.from(new Set(texts)).join('；')
}
