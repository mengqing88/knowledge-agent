<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api/client'
import { statusNames } from '../features/ui/labels'
import type { Evidence, ReviewAssessment, ReviewCase, ReviewDiagnosis, ReviewReference, ReviewRetest, ReviewStandard, ReviewTraceEvent } from '../types/index'

const props = defineProps<{feedbackId: string}>()
const reviewCase = ref<ReviewCase | null>(null)
const predecessors = ref<Array<{id: string; created_at: string}>>([])
const predecessor = ref(''), changeNote = ref('')
const proposal = ref<ReviewDiagnosis | null>(null)
const reference = ref<Evidence | null>(null)
const references = ref<ReviewReference[]>([])
const events = ref<ReviewTraceEvent[]>([])
const referenceIndex = ref(-1)
const scope = ref<Array<{id: string; title: string}>>([])
const advanced = ref(false)
const expectedAction = ref<'answer' | 'abstain' | 'clarify'>('answer')
const requiredPoints = ref<Array<{text: string; groups: number[][]}>>([{text: '', groups: [[]]}])
const forbidden = ref('')
const searched = ref<string[]>([])
const searchNote = ref('')
const excerpt = ref('')
const selectedId = ref('')
const retest = ref<ReviewRetest | null>(null)
const assessment = ref<ReviewAssessment>({verdict: 'needs_review', reason: ''})
const busy = ref(false)
const loaded = ref(false)
const error = ref('')
let submissionKey = crypto.randomUUID()
let active = true

const stages = {retrieval: '检索', selection: '重排与证据筛选', generation: '答案生成', verification: '核验', unknown: '待核实'}
const verdicts = {passed: '通过', failed: '未通过', needs_review: '待核实'}
const eventNames: Record<string, string> = {
  retrieval_recall: '召回候选', retrieval_selection: '候选筛选', retriever: '最终入选原文',
  evidence_decision: '证据门控', analyst: '答案草稿', verifier: '论点核验', answer_outcome: '发布结果',
}
const traceLinks = computed(() => reviewCase.value?.standard.trace_seqs ?? proposal.value?.trace_seqs ?? [])
const traceEvents = computed(() => reviewCase.value?.events ?? events.value)
const openEvent = ref<number | null>(null)
const columns = computed(() => [
  {label: '原答案', answer: reviewCase.value?.original_answer, config: retest.value?.original_config},
  {label: '复测答案', answer: retest.value?.answer, config: retest.value?.config},
])
const sourceCurrent = computed(() => reviewCase.value?.source_current && retest.value?.source_current !== false)

async function perform(work: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {await work()}
  catch (failure) {if (active) error.value = failure instanceof Error ? failure.message : '操作失败，请重试'}
  finally {busy.value = false}
}

async function reloadCase() {
  reviewCase.value = await api.reviewCase(props.feedbackId)
  loaded.value = true
  if (reviewCase.value?.runs[0]) await selectRetest(reviewCase.value.runs[0].id)
}

async function diagnose(manual = false) {
  const result = await api.diagnoseReview(props.feedbackId, excerpt.value.trim(), manual)
  proposal.value = result.proposal
  reference.value = result.reference
  references.value = result.references
  events.value = result.events
  scope.value = result.scope
  predecessors.value = result.predecessors ?? []
  predecessor.value = ''; changeNote.value = ''
  requiredPoints.value = [{text: result.proposal.expected, groups: [[]]}]
  referenceIndex.value = result.references.findIndex(item => item.source.block_id === result.proposal.source?.block_id &&
    item.source.char_start === result.proposal.source?.char_start && item.source.quote === result.proposal.source?.quote)
}

async function addReference() {
  const result = await api.diagnoseReview(props.feedbackId, excerpt.value.trim(), true)
  for (const item of result.references) {
    if (!references.value.some(row => row.source.block_id === item.source.block_id &&
        row.source.char_start === item.source.char_start && row.source.quote === item.source.quote)) {
      references.value.push(item)
    }
  }
}

function chooseReference() {
  const choice = references.value[referenceIndex.value]
  if (!proposal.value) return
  proposal.value.source = choice?.source ?? null
  reference.value = choice?.reference ?? null
}

async function saveCase() {
  if (!proposal.value || (!advanced.value && !proposal.value.source)) return
  const standard: ReviewStandard = {...proposal.value}
  if (predecessor.value) {
    standard.predecessor_id = predecessor.value
    standard.change_note = changeNote.value.trim()
  }
  if (advanced.value) {
    standard.version = 2
    standard.expected_action = expectedAction.value
    standard.required_points = expectedAction.value === 'answer' ? requiredPoints.value.map(point => ({
      text: point.text.trim(), evidence_groups: point.groups.map(group => ({
        alternatives: group.map(index => references.value[index].source),
      })),
    })) : []
    standard.forbidden_conclusions = forbidden.value.split('\n').map(row => row.trim()).filter(Boolean)
    standard.search_scope = expectedAction.value === 'abstain' ? searched.value : []
    standard.search_note = expectedAction.value === 'abstain' ? searchNote.value.trim() : ''
  }
  reviewCase.value = await api.confirmReviewCase(props.feedbackId, standard)
}

async function fetchRetest() {
  const current = reviewCase.value
  const id = selectedId.value
  if (!current || !id) return
  const result = await api.reviewRetest(current.id, id)
  if (!active || selectedId.value !== id) return
  retest.value = result
  const row = current.runs.find(item => item.id === id)
  if (row) row.status = result.status
  if (result.decision) assessment.value = {...result.decision}
}

async function selectRetest(id: string) {
  selectedId.value = id
  retest.value = null
  assessment.value = {verdict: 'needs_review', reason: ''}
  await fetchRetest()
}

async function startRetest() {
  const current = reviewCase.value
  if (!current) return
  const run = await api.retestReviewCase(current.id, submissionKey)
  submissionKey = crypto.randomUUID()
  if (!current.runs.some(row => row.id === run.id)) current.runs.unshift(run)
  await selectRetest(run.id)
}

async function assess() {
  if (reviewCase.value && retest.value) assessment.value = await api.assessRetest(reviewCase.value.id, retest.value.id)
}

async function cancelRetest() {
  if (!retest.value) return
  await api.cancel(retest.value.id)
  await fetchRetest()
}

async function confirmAssessment() {
  const run = retest.value
  if (!reviewCase.value || !run?.answer_sha256) return
  const {verdict, reason} = assessment.value
  run.decision = await api.confirmRetest(reviewCase.value.id, run.id, {verdict, reason}, run.answer_sha256)
}

const timer = window.setInterval(() => {
  if (retest.value && ['queued', 'running', 'review_pending'].includes(retest.value.status) && !error.value) {
    void perform(fetchRetest)
  }
}, 3000)
onMounted(() => void perform(reloadCase))
onUnmounted(() => {active = false; window.clearInterval(timer)})
</script>

<template>
  <section class="trace-box" aria-label="个人复测案例" :aria-busy="busy">
    <h4>个人复测案例</h4>
    <p v-if="error" role="alert">{{ error }}</p>
    <button v-if="error && !loaded" type="button" class="text-button" :disabled="busy" @click="perform(reloadCase)">重新加载</button>
    <p v-if="!loaded && busy" role="status">正在读取案例…</p>
    <template v-if="loaded && !reviewCase">
      <label>原文摘录（可选）<textarea v-model="excerpt" rows="2" maxlength="1000" :disabled="busy" /></label>
      <button type="button" class="text-button" :disabled="busy" @click="perform(() => diagnose())">生成诊断建议</button>
      <button type="button" class="text-button" :disabled="busy" @click="perform(() => diagnose(true))">人工核对</button>
      <form v-if="proposal" @submit.prevent="perform(saveCase)">
        <label>可能出错的环节
          <select v-model="proposal.stage" :disabled="busy">
            <option v-for="(label, stage) in stages" :key="stage" :value="stage">{{ label }}</option>
          </select>
        </label>
        <label>判断依据<textarea v-model="proposal.reason" rows="2" maxlength="800" :disabled="busy" required /></label>
        <label v-if="references.length">参考原文位置
          <select v-model.number="referenceIndex" :disabled="busy" @change="chooseReference">
            <option :value="-1">请选择一处可核对的原文</option>
            <option v-for="(item, index) in references" :key="index" :value="index">
              {{ item.reference.title }} · {{ item.reference.location_label }} · 位置 {{ item.source.char_start }} · {{ item.source.quote.slice(0, 45) }}
            </option>
          </select>
        </label>
        <template v-if="reference">
          <blockquote>{{ reference.quote }}</blockquote>
          <a :href="reference.file_url" target="_blank" rel="noopener">{{ reference.title }} · {{ reference.location_label }}</a>
        </template>
        <label class="check-label"><input v-model="advanced" type="checkbox" />使用多证据或行为标准</label>
        <template v-if="advanced || proposal.source">
          <label>{{ advanced ? '预期行为说明' : '预期结论' }}<textarea v-model="proposal.expected" rows="2" maxlength="700" :disabled="busy" required /></label>
        </template>
        <template v-if="advanced">
          <label>预期行为
            <select v-model="expectedAction">
              <option value="answer">回答并给出依据</option><option value="abstain">资料不足时拒答</option>
              <option value="clarify">先提出澄清问题</option>
            </select>
          </label>
          <template v-if="expectedAction === 'answer'">
            <button class="text-button" type="button" :disabled="busy || !excerpt.trim()" @click="perform(addReference)">查找上方摘录并加入候选</button>
            <fieldset v-for="(point, pointIndex) in requiredPoints" :key="pointIndex">
              <legend>必答点 {{ pointIndex + 1 }}</legend>
              <label>结论<input v-model="point.text" maxlength="700" required /></label>
              <label v-for="(_, groupIndex) in point.groups" :key="groupIndex">证据组 {{ groupIndex + 1 }}（组内任一摘录可用）
                <select v-model="point.groups[groupIndex]" multiple required>
                  <option v-for="(item, index) in references" :key="index" :value="index">
                    {{ item.reference.title }} · {{ item.reference.location_label }} · {{ item.source.quote.slice(0, 70) }}
                  </option>
                </select>
                <button v-if="point.groups.length > 1" class="text-button" type="button" @click="point.groups.splice(groupIndex, 1)">移除证据组</button>
              </label>
              <button class="text-button" type="button" :disabled="point.groups.length >= 6" @click="point.groups.push([])">增加证据组</button>
              <button v-if="requiredPoints.length > 1" class="text-button" type="button" @click="requiredPoints.splice(pointIndex, 1)">移除必答点</button>
            </fieldset>
            <button class="text-button" type="button" :disabled="requiredPoints.length >= 8" @click="requiredPoints.push({text: '', groups: [[]]})">增加必答点</button>
          </template>
          <template v-else-if="expectedAction === 'abstain'">
            <label>已人工查找的文档版本<select v-model="searched" multiple required>
              <option v-for="item in scope" :key="item.id" :value="item.id">{{ item.title }}</option>
            </select></label>
            <label>查找范围说明<textarea v-model="searchNote" rows="2" maxlength="1000" required /></label>
          </template>
          <label>禁止结论（每行一条）<textarea v-model="forbidden" rows="2" maxlength="5600" /></label>
        </template>
        <template v-else-if="proposal.source">
          <label>应避免的结论（可选）<textarea v-model="proposal.forbidden" rows="2" maxlength="700" :disabled="busy" /></label>
        </template>
        <label v-if="predecessors.length">关联同题旧版案例
          <select v-model="predecessor"><option value="">独立保存</option>
            <option v-for="item in predecessors" :key="item.id" :value="item.id">{{ item.created_at.slice(0, 10) }} · {{ item.id.slice(0, 8) }}</option>
          </select>
        </label>
        <label v-if="predecessor">新版规则变化（须重新核对依据）<textarea v-model="changeNote" required maxlength="800" /></label>
        <button v-if="advanced || proposal.source" type="submit" class="text-button" :disabled="busy">确认并保存案例</button>
      </form>
    </template>
    <template v-if="reviewCase">
      <p v-if="reviewCase.standard.predecessor_id">旧案例 {{ reviewCase.standard.predecessor_id.slice(0, 8) }} · {{ reviewCase.standard.change_note }}</p>
      <p><strong>{{ stages[reviewCase.standard.stage] }}</strong> · {{ reviewCase.standard.reason }}</p>
      <p>预期结论 · {{ reviewCase.standard.expected }}</p>
      <p v-if="reviewCase.standard.forbidden">应避免的结论 · {{ reviewCase.standard.forbidden }}</p>
      <ul v-if="reviewCase.standard.required_points?.length">
        <li v-for="point in reviewCase.standard.required_points" :key="point.text">{{ point.text }} · {{ point.evidence_groups.length }} 组依据</li>
      </ul>
      <p v-if="reviewCase.standard.search_note">已查找范围 · {{ reviewCase.standard.search_note }}</p>
      <div v-for="source in reviewCase.references ?? (reviewCase.reference ? [reviewCase.reference] : [])" :key="source.block_id + source.char_start">
        <blockquote>{{ source.quote }}</blockquote>
        <a :href="source.file_url" target="_blank" rel="noopener">{{ source.title }} · {{ source.location_label }}</a>
      </div>
      <p v-if="!sourceCurrent" role="status">资料版本已变。请核对新版原文，并从新版问答反馈建立案例。</p>
      <button type="button" class="text-button" :disabled="busy || !sourceCurrent" @click="perform(startRetest)">复测原题</button>
      <label v-if="reviewCase.runs.length">复测记录
        <select :value="selectedId" :disabled="busy" @change="perform(() => selectRetest(($event.target as HTMLSelectElement).value))">
          <option v-for="(row, index) in reviewCase.runs" :key="row.id" :value="row.id">
            第 {{ reviewCase.runs.length - index }} 次 · {{ statusNames[row.status] }}
          </option>
        </select>
      </label>
      <template v-if="retest">
        <p role="status">{{ statusNames[retest.status] }}<template v-if="retest.error"> · {{ retest.error }}</template></p>
        <button v-if="retest.status === 'queued' || retest.status === 'running'" type="button" class="text-button"
          :disabled="busy" @click="perform(cancelRetest)">取消本次复测</button>
        <p v-if="retest.status === 'review_pending'">审核通过后可查看复测答案并核对结果。</p>
        <p v-if="retest.elapsed_seconds != null">处理耗时 {{ retest.elapsed_seconds }} 秒 · 模型调用 {{ retest.usage.model_calls }} 次</p>
        <div v-if="retest.answer" class="review-comparison">
          <article v-for="column in columns" :key="column.label">
            <h5>{{ column.label }}</h5>
            <p v-if="column.config">{{ column.config.model }} · {{ column.config.retrieval_strategy }} · {{ column.config.mode }}</p>
            <ul v-if="column.answer?.claims.length">
              <li v-for="claim in column.answer.claims" :key="claim.id">
                {{ claim.text }}
                <template v-for="source in column.answer.evidence.filter(item => claim.evidence.some(link => link.evidence_id === item.id))" :key="source.id">
                  <blockquote>{{ source.quote }}</blockquote>
                  <a :href="source.file_url" target="_blank" rel="noopener">{{ source.title }} · {{ source.location_label }}</a>
                </template>
              </li>
            </ul>
            <p v-else>没有可核对的结论</p>
          </article>
        </div>
        <p v-if="retest.decision"><strong>{{ verdicts[retest.decision.verdict] }}</strong> · {{ retest.decision.reason }}</p>
        <form v-else-if="retest.answer && sourceCurrent" @submit.prevent="perform(confirmAssessment)">
          <button type="button" class="text-button" :disabled="busy" @click="perform(assess)">生成判定建议</button>
          <label>复测判定
            <select v-model="assessment.verdict" :disabled="busy">
              <option v-for="(label, value) in verdicts" :key="value" :value="value">{{ label }}</option>
            </select>
          </label>
          <label>判定理由<textarea v-model="assessment.reason" rows="2" maxlength="800" :disabled="busy" required /></label>
          <button type="submit" class="text-button" :disabled="busy">确认判定</button>
        </form>
      </template>
      <button v-if="selectedId" type="button" class="text-button" :disabled="busy" @click="perform(fetchRetest)">刷新复测进度</button>
    </template>
    <section v-if="traceEvents.length" aria-label="原问答的诊断记录">
      <h5>原问答的诊断记录</h5>
      <p v-if="traceLinks.length">诊断建议引用
        <button v-for="seq in traceLinks" :key="seq" type="button" class="text-button" @click="openEvent = seq">
          {{ eventNames[traceEvents.find(event => event.seq === seq)?.kind ?? ''] ?? '运行记录' }} · {{ seq }}
        </button>
      </p>
      <details v-for="event in traceEvents" :key="event.seq" :open="openEvent === event.seq">
        <summary>{{ eventNames[event.kind] ?? event.kind }} · {{ event.seq }}</summary>
        <pre>{{ JSON.stringify(event.details, null, 2) }}</pre>
      </details>
    </section>
  </section>
</template>

<style scoped>
label {display: grid; gap: .2rem; margin-block: .55rem;}
.check-label {display: flex; align-items: center; gap: .35rem;}
textarea, select {max-width: 100%;}
blockquote {margin-inline: 0; padding-inline-start: .65rem; border-inline-start: 2px solid currentColor; overflow-wrap: anywhere;}
.review-comparison {display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 17rem), 1fr)); gap: .8rem;}
.review-comparison article {min-width: 0; padding: .6rem; border: 1px solid var(--line, #d7e2df); border-radius: .45rem;}
pre {white-space: pre-wrap; overflow-wrap: anywhere;}
</style>
