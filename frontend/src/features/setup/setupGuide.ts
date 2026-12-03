import type { Health, HealthReady } from '../../types/index'

export type GuideState = 'blocked' | 'degraded' | 'info'

export interface GuideItem {
  key: string
  label: string
  state: GuideState
  detail: string
  next: string
}

/**
 * Turn the readiness payload into a short, ordered to-do list.
 *
 * The server owns the probes; this function only decides what a person should
 * do next. It is deliberately a pure function so the wording and the order can
 * be tested without a running backend.
 */
export function setupGuide(ready: HealthReady | null, health: Health | null): GuideItem[] {
  const items: GuideItem[] = []
  const add = (key: string, label: string, state: GuideState, detail: string, next: string) => {
    items.push({key, label, state, detail, next})
  }

  if (!ready) {
    add('service', '服务未就绪', health ? 'degraded' : 'blocked',
      health ? '就绪检查尚未返回，重试后再判断。' : '无法连接服务，页面没有收到健康检查响应。',
      '确认 API 已启动，然后点「重新检查」。')
    return items
  }

  const check = (name: string) => ready.checks?.[name]?.status || 'unknown'
  const failed = (name: string) => ready.failed?.includes(name) || check(name) === 'failed'
  const detail = (name: string) => ready.checks?.[name]?.detail || ''

  if (failed('database')) {
    add('database', '数据库不可用', 'blocked', detail('database') || '数据库连接或迁移未完成。',
      '启动数据库，再执行 `python scripts/manage.py migrate`。')
  }
  if (check('worker') !== 'ok') {
    add('worker', '任务执行器未就绪', check('worker') === 'unknown' ? 'degraded' : 'blocked',
      detail('worker') || '排队任务可能没人处理。', '启动 worker：`python scripts/manage.py worker`。')
  }
  if (failed('redis')) {
    add('redis', 'Redis 不可用', 'blocked', detail('redis') || '用量配额依赖 Redis。',
      '启动 Redis 并在 .env 配置 REDIS_URL；未启用配额时可忽略。')
  }
  if (failed('milvus')) {
    add('milvus', '向量库不可用', 'blocked', detail('milvus') || '检索依赖向量库。',
      '启动 Milvus 并配置连接；SQLite 本地演示不连接 Milvus。')
  }
  if (check('bge') !== 'ok') {
    add('bge', '本地重排未配置', 'degraded', detail('bge') || '缺少本地 BGE 解释器或模型清单。',
      '配置本地 BGE 模型目录，或改用嵌入模型凭据后重启服务。')
  }
  if (!ready.model_configured) {
    add('model', '聊天模型未配置', 'degraded', '没有聊天模型凭据，问答不会成功。',
      '在 .env 填写模型名与密钥，重启服务后再检查。')
  }
  if (!ready.embedding_configured) {
    add('embedding', '嵌入模型未配置', 'degraded', '没有嵌入模型凭据，入库不会生成向量。',
      '在 .env 填写嵌入模型名与密钥，重启服务后再检查。')
  }
  if (health?.diagnostic_mode) {
    add('demo', '当前是本地演示', 'info', 'SQLite + 数据库 worker 可跑通流程，但不等于生产联调。',
      '要验收 PostgreSQL / Milvus，先启动 Docker 再执行迁移与入库。')
  }
  return items
}

/** A guide is worth showing only when there is something actionable. */
export function needsSetupGuide(items: GuideItem[]): boolean {
  return items.some(item => item.state !== 'info')
}
