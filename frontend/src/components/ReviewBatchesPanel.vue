<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { api, ApiError } from '../api/client'
import { statusNames } from '../features/ui/labels'
import type { ReviewBatch, ReviewBatchEntry, ReviewBatchListItem, ReviewBatchPreview, ReviewBatchRequest, ReviewCaseRow, Status } from '../types/index'
import ReviewBatchResult from './ReviewBatchResult.vue'
import ReviewCasePanel from './ReviewCasePanel.vue'

const props = defineProps<{corpusId: string; ownerId: string}>()
const rows = ref<ReviewCaseRow[]>([]), casesCursor = ref<string>()
const batches = ref<ReviewBatchListItem[]>([]), batchCursor = ref<string>()
const picked = ref<string[]>([])
const onlyCorpus = ref(true), source = ref(''), verdict = ref(''), compare = ref(false)
const preview = ref<ReviewBatchPreview | null>(null)
const current = ref<ReviewBatch | null>(null)
const opened = ref(''), pair = ref<string | null>(null)
const expandedAttempts = ref<Record<string, boolean>>({})
const busy = ref(false), error = ref('')
const intentKey = `kb-review-batch:${props.ownerId}`
let currentRead = 0
const labels: Record<string, string> = {fixed: '修复', regressed: '退化', still_failed: '持续失败',
  still_passed: '持续通过', needs_review: '待核实', technical_failure: '技术失败或中断'}
const modeNames: Record<string, string> = {full_agent: '完整 Agent', baseline_rag: '单轮 RAG', without_verifier: '无核验'}
const verdictNames = {passed: '通过', failed: '未通过', needs_review: '待核实'}
const labelStatus = (status: string) => statusNames[status as Status] ?? ({waiting: '等待入队',
  unavailable: '不可访问', stale: '资料已失效'} as Record<string, string>)[status] ?? status
const active = (entry: ReviewBatchEntry) => ['waiting', 'queued', 'running', 'review_pending'].includes(entry.status)
const pairEntries = computed(() => current.value?.entries.filter(entry => entry.case_id === pair.value)
  .sort((a, b) => a.mode.localeCompare(b.mode)) ?? [])
let timer: number | undefined

async function perform(work: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {await work()}
  catch (e) {error.value = e instanceof Error ? e.message : '操作未完成'}
  finally {busy.value = false}
}

async function loadCases(append = false) {
  const filters: Record<string, string> = {}
  if (onlyCorpus.value && props.corpusId) filters.corpus_id = props.corpusId
  if (source.value) filters.source = source.value
  if (verdict.value) filters.verdict = verdict.value
  if (append && casesCursor.value) filters.cursor = casesCursor.value
  const page = await api.reviewCases(filters)
  rows.value = append ? [...rows.value, ...page.items] : page.items
  casesCursor.value = page.next
}

async function loadBatches(append = false) {
  const page = await api.reviewBatches(append ? batchCursor.value : undefined)
  batches.value = append ? [...batches.value, ...page.items] : page.items
  batchCursor.value = page.next
}

async function readBatch(id: string) {
  const request = ++currentRead
  const data = await api.reviewBatch(id)
  if (request === currentRead) current.value = data
}

function makeRequest(): ReviewBatchRequest {return {case_ids: [...picked.value], comparison: compare.value}}
async function showPreview() {preview.value = await api.previewReviewBatch(makeRequest())}

type Intent = {key: string; body: ReviewBatchRequest}
function savedIntent(): Intent | null {
  try {return JSON.parse(sessionStorage.getItem(intentKey) ?? 'null') as Intent | null}
  catch {return null}
}

async function send(intent: Intent) {
  sessionStorage.setItem(intentKey, JSON.stringify(intent))
  let result
  try {result = await api.createReviewBatch(intent.body, intent.key)}
  catch (e) {
    if (e instanceof ApiError && [400, 403, 404, 409, 422, 429].includes(e.status)) sessionStorage.removeItem(intentKey)
    throw e
  }
  sessionStorage.removeItem(intentKey)
  preview.value = null
  picked.value = []
  pair.value = null
  await readBatch(result.id)
  await loadBatches()
}

function toggleAttempt(runId: string | null, event: Event) {
  if (runId && event.target instanceof HTMLDetailsElement) expandedAttempts.value[runId] = event.target.open
}

async function create() {
  const body = makeRequest(), previous = savedIntent()
  await send(previous && JSON.stringify(previous.body) === JSON.stringify(body) ? previous : {body, key: crypto.randomUUID()})
}

async function retry() {
  if (!current.value) return
  const id = current.value.id
  const storageKey = `${intentKey}:retry:${id}`
  const key = sessionStorage.getItem(storageKey) ?? crypto.randomUUID()
  sessionStorage.setItem(storageKey, key)
  await api.retryReviewBatch(id, key)
  sessionStorage.removeItem(storageKey)
  await readBatch(id)
}

watch([picked, compare], () => {preview.value = null})
onMounted(() => {
  void perform(async () => {
    await Promise.all([loadCases(), loadBatches()])
    const saved = savedIntent()
    if (saved) {
      picked.value = saved.body.case_ids
      compare.value = saved.body.comparison
      await send(saved)
    } else if (batches.value[0]) await readBatch(batches.value[0].id)
  })
  timer = window.setInterval(() => {
    const batch = current.value
    if (batch?.entries.some(active) && !busy.value) void perform(() => readBatch(batch.id))
  }, 4500)
})
onUnmounted(() => {window.clearInterval(timer); currentRead++})
</script>

<template>
  <section class="review-batches" :aria-busy="busy">
    <h2 id="modal-title">我的复测案例与批次</h2>
    <p v-if="error" role="alert">{{ error }}</p>
    <form class="filters" @submit.prevent="perform(() => loadCases())">
      <label><input v-model="onlyCorpus" type="checkbox" /> 仅当前知识库</label>
      <label>资料状态 <select v-model="source"><option value="">全部</option><option value="current">有效</option><option value="stale">已失效</option></select></label>
      <label>最近判定 <select v-model="verdict"><option value="">全部</option><option value="unreviewed">未判定</option><option v-for="(label, key) in verdictNames" :key="key" :value="key">{{ label }}</option></select></label>
      <button class="small-button" :disabled="busy">筛选</button>
    </form>
    <p v-if="!rows.length">没有符合筛选条件的案例。</p>
    <ul class="case-list">
      <li v-for="row in rows" :key="row.id">
        <label><input v-model="picked" type="checkbox" :value="row.id" :disabled="busy || (!picked.includes(row.id) && picked.length >= 10)" /> {{ row.question }}</label>
        <small>{{ row.corpus_name }} · {{ row.source_current ? '有效' : '已失效' }} · {{ row.verdict ? verdictNames[row.verdict] : '未判定' }}</small>
        <button class="text-button" type="button" @click="opened = opened === row.id ? '' : row.id">{{ opened === row.id ? '收起案例' : '查看案例' }}</button>
        <ReviewCasePanel v-if="opened === row.id" :feedback-id="row.feedback_id" />
      </li>
    </ul>
    <button v-if="casesCursor" class="text-button" type="button" :disabled="busy" @click="perform(() => loadCases(true))">加载更多案例</button>
    <p>已选 {{ picked.length }} 条（每批 2–10 条）</p>
    <label><input v-model="compare" type="checkbox" :disabled="busy" /> 配对比较单轮 RAG 与完整 Agent</label>
    <button class="small-button" type="button" :disabled="busy || picked.length < 2" @click="perform(showPreview)">预览批次</button>
    <div v-if="preview" class="batch-card">
      <p>可运行 {{ preview.runnable }} 题 · {{ preview.run_count }} 个任务 · 聊天调用上限 {{ preview.max_chat_calls }} 次（含 Worker 重试）</p>
      <ul><li v-for="item in preview.items" :key="item.id">{{ item.question ?? '不可访问的案例' }} · {{ item.status === 'ready' ? '有效' : labelStatus(item.status) }}</li></ul>
      <button class="small-button" type="button" :disabled="busy || preview.runnable < 2" @click="perform(create)">开始批量复测</button>
    </div>

    <h3>批次历史</h3>
    <select v-if="batches.length" aria-label="批次历史" :value="current?.id ?? ''" :disabled="busy" @change="perform(() => {pair = null; return readBatch(($event.target as HTMLSelectElement).value)})">
      <option v-for="batch in batches" :key="batch.id" :value="batch.id">{{ new Date(batch.created_at).toLocaleString() }} · {{ batch.comparison ? '策略对照' : '批量复测' }} · {{ batch.run_count }} 项 · {{ batch.id.slice(0, 6) }}</option>
    </select>
    <button v-if="batchCursor" class="text-button" type="button" :disabled="busy" @click="perform(() => loadBatches(true))">加载更多批次</button>
    <template v-if="current">
      <button class="text-button" type="button" :disabled="busy" @click="perform(() => readBatch(current!.id))">刷新批次</button>
      <button v-if="current.entries.some(entry => entry.status === 'failed')" class="small-button" type="button" :disabled="busy" @click="perform(retry)">仅重试失败项</button>
      <p>已分配 {{ current.assigned_cases }} 题 · 聊天 {{ current.usage.model_calls }} 次 · 向量 {{ current.usage.embedding_calls }} 次 · HTTP 重试 {{ current.usage.http_retries }} 次</p>
      <p>问答已知 Token {{ current.usage.known_input_tokens + current.usage.known_output_tokens }} · 未知用量 {{ current.usage.unknown_usage_calls }} 笔 · 估算费用 {{ current.usage.run_cost == null ? '未知' : current.usage.run_cost + ' ' + current.usage.run_currency }}</p>
      <p>已记录诊断和判定 {{ current.usage.assistant_calls }} 次（含案例准备） · 已知 Token {{ current.usage.assistant_input_tokens + current.usage.assistant_output_tokens }} · 未知用量 {{ current.usage.assistant_unknown_usage }} 笔 · 估算费用 {{ current.usage.assistant_cost == null ? '未知' : current.usage.assistant_cost + ' ' + current.usage.assistant_currency }}</p>
      <p v-if="current.comparison" class="groups"><span v-for="(number, group) in current.comparison_counts" :key="group">{{ labels[group] }} {{ number }}</span></p>
      <ul v-if="current.comparison" class="case-list">
        <li v-for="row in current.pairs" :key="row.case_id">
          {{ current.entries[row.positions[0]].question ?? '不可访问的案例' }} · {{ labels[row.group] }}
          <small v-if="row.configuration_changed">两次执行使用的配置已变化，需要人工核对。</small>
          <button class="text-button" type="button" @click="pair = pair === row.case_id ? null : row.case_id">{{ pair === row.case_id ? '收起对照' : '对照两种策略' }}</button>
        </li>
      </ul>
      <div v-if="pairEntries.length" class="pair-grid">
        <div v-for="entry in pairEntries" :key="entry.position" class="batch-card">
          <h4>{{ modeNames[entry.mode] }} · {{ labelStatus(entry.status) }}</h4>
          <ReviewBatchResult v-if="entry.attempts.at(-1)?.run_id" :key="entry.attempts.at(-1)!.run_id!" :case-id="entry.case_id" :run-id="entry.attempts.at(-1)!.run_id!" @changed="perform(() => readBatch(current!.id))" />
        </div>
      </div>
      <details v-for="entry in current.entries" :key="entry.position" class="batch-card">
        <summary>{{ entry.question ?? '不可访问的案例' }} · {{ modeNames[entry.mode] }} · {{ labelStatus(entry.status) }}</summary>
        <details v-for="attempt in entry.attempts" :key="attempt.number" @toggle="toggleAttempt(attempt.run_id, $event)">
          <summary>第 {{ attempt.number }} 次提交 · {{ labelStatus(attempt.status) }}</summary>
          <p v-if="attempt.error">{{ attempt.error }}</p>
          <p v-if="attempt.usage">批次等待 {{ attempt.batch_wait_seconds ?? '未采集' }} 秒 · 排队 {{ attempt.queue_seconds ?? '未采集' }} 秒 · 到处理结束 {{ attempt.elapsed_seconds ?? '未结束' }} 秒 · Worker 尝试 {{ attempt.worker_attempts }} 次 · 聊天 {{ attempt.usage.model_calls }} 次 · 向量 {{ attempt.usage.embedding_calls }} 次</p>
          <ReviewBatchResult v-if="attempt.run_id && expandedAttempts[attempt.run_id]" :case-id="entry.case_id" :run-id="attempt.run_id" @changed="perform(() => readBatch(current!.id))" />
        </details>
        <details v-if="entry.assistant_ledger?.length"><summary>诊断和判定明细</summary><ul>
          <li v-for="call in entry.assistant_ledger" :key="call.id">{{ call.scope === 'case_setup' ? '诊断' : '判定' }} · {{ call.model }} · {{ call.status }} · {{ call.elapsed_seconds ?? '未知' }} 秒 · {{ call.input_tokens == null ? 'Token 未知' : call.input_tokens + (call.output_tokens ?? 0) + ' Token' }}</li>
        </ul></details>
      </details>
    </template>
  </section>
</template>

<style scoped>
.filters, .groups {display: flex; flex-wrap: wrap; align-items: center; gap: .65rem;}
.case-list {list-style: none; padding: 0; display: grid; gap: .5rem;}
.case-list li, .batch-card {padding: .55rem; border: 1px solid var(--line); border-radius: .4rem;}
.case-list small {display: block;}
.batch-card {margin-block: .45rem; overflow-wrap: anywhere;}
.pair-grid {display: grid; gap: .6rem; grid-template-columns: repeat(auto-fit, minmax(min(100%, 16rem), 1fr));}
.groups span {background: var(--mint); padding: .15rem .4rem; border-radius: .3rem;}
</style>
