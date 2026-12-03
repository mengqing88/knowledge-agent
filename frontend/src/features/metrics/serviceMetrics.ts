import type { ServiceMetrics } from '../../types/index'

/** Backend accepts days in [1, 90]; these are the offered fixed windows. */
export const METRIC_WINDOWS = [7, 30, 90] as const

/**
 * Values that were never measured are rendered as words, never as 0: a zero
 * would read as "no failures" or "instant ingestion" instead of "no data".
 */
export function formatRate(value: number | null): string {
  return value === null ? '无数据' : `${(value * 100).toFixed(1)}%`
}

export function formatSeconds(value: number | null): string {
  return value === null ? '未采集' : `${value.toFixed(2)} s`
}

export function formatTimestamp(value: string | null): string {
  if (!value) return '无'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN',
    {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'})
}

/** `none` is the backend's explicit marker for a metric with no persisted source. */
export function sourceLabel(source: string): string {
  if (source === 'none') return '无来源（指标未持久化）'
  return source ? `来源：${source}` : ''
}

export function distribution(by: Record<string, number>): Array<{label: string; count: number}> {
  return Object.entries(by)
    .map(([label, count]) => ({label, count}))
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))
}

interface PhaseStat {p50: number | null; p95: number | null; samples: number}

/** One row per ingestion phase; an unmeasured phase shows 未采集, never 0. */
function ingestionPhaseRows(phases: Record<'queue' | 'parse' | 'chunk' | 'index' | 'total', PhaseStat>): MetricRow[] {
  const order: Array<[string, PhaseStat]> = [
    ['排队', phases.queue], ['解析', phases.parse], ['切片', phases.chunk],
    ['嵌入索引', phases.index], ['总耗时', phases.total],
  ]
  return order.map(([label, phase]) => ({
    label: `${label} p50`,
    value: formatSeconds(phase.p50),
    note: phase.samples ? `${phase.samples} 个样本，p95 ${formatSeconds(phase.p95)}` : '无样本',
  }))
}

export interface MetricRow {label: string; value: string; note?: string}
export interface MetricSection {
  key: string
  title: string
  source: string
  rows: MetricRow[]
  breakdown: Array<{label: string; count: number}>
}

/**
 * Pure projection from the API payload to what the panel renders. Keeping it
 * here means the "null is not zero" rule is testable without mounting Vue.
 */
export function metricSections(metrics: ServiceMetrics): MetricSection[] {
  const {runs, models, degradations, queue, ingestion} = metrics
  return [
    {
      key: 'runs', title: '问答运行', source: '',
      rows: [
        {label: '窗口内运行总数', value: String(runs.total)},
        {label: '终态运行', value: String(runs.finished)},
        {label: '失败率', value: formatRate(runs.failure_rate), note: '含失败、驳回、取消；窗口内无运行则无数据'},
        {label: '节点耗时 p50', value: formatSeconds(runs.node_seconds.p50), note: runs.node_seconds.coverage},
        {label: '节点耗时 p95', value: formatSeconds(runs.node_seconds.p95),
         note: `${runs.node_seconds.samples} 个节点耗时样本`},
        {label: '发布答案数', value: String(runs.answers.count), note: runs.answers.coverage},
      ],
      breakdown: distribution(runs.by_status),
    },
    {
      key: 'models', title: '模型调用', source: sourceLabel(models.source),
      rows: [
        {label: '调用总数', value: String(models.total)},
        {label: '失败率', value: formatRate(models.failure_rate)},
      ],
      breakdown: distribution(models.by_status),
    },
    {
      key: 'degradations', title: '检索降级', source: sourceLabel(degradations.source),
      rows: [{label: '降级事件总数', value: String(degradations.total)}],
      breakdown: distribution(degradations.by_code),
    },
    {
      key: 'queue', title: '当前队列', source: sourceLabel(queue.source),
      rows: [
        {label: '排队中', value: String(queue.queued)},
        {label: '执行中', value: String(queue.running)},
        {label: '最早排队时间', value: formatTimestamp(queue.oldest_queued)},
      ],
      breakdown: [],
    },
    {
      key: 'ingestion', title: '文档入库耗时', source: sourceLabel(ingestion.source),
      rows: [
        {label: '入库尝试', value: String(ingestion.count), note: ingestion.coverage},
        ...ingestionPhaseRows(ingestion.phases),
      ],
      breakdown: distribution(ingestion.by_status),
    },
  ]
}
