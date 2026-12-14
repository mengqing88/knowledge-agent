<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Check, CircleAlert, ClipboardCheck, LoaderCircle, RefreshCw, X } from 'lucide-vue-next'
import { api, ApiError } from '../api/client'
import { statusNames } from '../features/ui/labels'
import { citationChangeLabel, DECISION_LABELS, impactDecisionPayload, isPending, locationLabel, reasonLabel, statusLabel, type ImpactDecision } from '../features/answers/answerImpact'
import type { AnswerImpact, AnswerImpactDetail } from '../types/index'

const props = defineProps<{corpusId: string}>()
const emit = defineEmits<{close: []}>()

const decisionOptions: Array<{value: ImpactDecision; label: string}> = [
  {value: 'reconfirmed', label: DECISION_LABELS.reconfirmed},
  {value: 'revision_requested', label: DECISION_LABELS.revision_requested},
  {value: 'dismissed', label: DECISION_LABELS.dismissed},
]

const impacts = ref<AnswerImpact[]>([]), selected = ref<AnswerImpact | null>(null)
const includeUnchanged = ref(false)
const detail = ref<AnswerImpactDetail | null>(null), seenSha = ref('')
const decision = ref<ImpactDecision | ''>(''), note = ref('')
const busy = ref(false), error = ref(''), notice = ref('')
const revisionBusy = ref(false), revisionError = ref('')
const ignoreException = ref(false)
const scenario = computed(() => detail.value?.counterfactual)

const selectedPending = computed(() => selected.value ? isPending(selected.value) : false)
const decisionError = computed(() => {
  if (!detail.value || !decision.value) return ''
  const prepared = impactDecisionPayload(detail.value, seenSha.value, decision.value, note.value)
  return 'error' in prepared ? prepared.error : ''
})

async function action(fn: () => Promise<void>) {
  if (busy.value) return
  busy.value = true; error.value = ''; notice.value = ''
  try { await fn() } catch (cause) {
    error.value = cause instanceof ApiError ? cause.message : cause instanceof Error ? cause.message : '操作失败'
  } finally { busy.value = false }
}

async function refreshList(keepSelection = false, showAll = includeUnchanged.value) {
  impacts.value = await api.answerImpacts(props.corpusId, showAll)
  includeUnchanged.value = showAll
  if (keepSelection && selected.value) {
    selected.value = impacts.value.find(item => item.id === selected.value?.id) || null
    if (!selected.value || selected.value.impact_sha256 !== seenSha.value) detail.value = null
    else detail.value = await api.answerImpactDetail(selected.value.answer_id, selected.value.paper_id)
  }
}

async function confirmBoundary() {
  const item = selected.value
  if (!item || !detail.value || item.impact_sha256 !== seenSha.value) return
  await action(async () => {
    await api.confirmBoundary(item.answer_id, item.paper_id, seenSha.value)
    await refreshList(true)
    notice.value = '已提交两道新版边界题，审核通过后刷新查看。'
  })
}

async function openImpact(impact: AnswerImpact) {
  await action(async () => {
    selected.value = impact
    ignoreException.value = false
    decision.value = ''; note.value = ''; detail.value = null
    const loaded = await api.answerImpactDetail(impact.answer_id, impact.paper_id)
    detail.value = loaded
    seenSha.value = loaded.impact_sha256
    if (loaded.impact_sha256 !== impact.impact_sha256) {
      notice.value = '列表里的版本已变化，请按最新原文复核。'
    }
  })
}

async function submitDecision() {
  const current = selected.value
  if (!current || !detail.value || !decision.value) return
  const prepared = impactDecisionPayload(detail.value, seenSha.value, decision.value, note.value)
  if ('error' in prepared) {error.value = prepared.error; return}
  await action(async () => {
    await api.reviewAnswerImpact(current.answer_id, current.paper_id, prepared.body)
    await refreshList(true)
    if (selected.value?.impact_sha256 !== seenSha.value) detail.value = null
    decision.value = ''; note.value = ''
    notice.value = `已记录复核决定：${DECISION_LABELS[prepared.body.decision]}。`
  })
}

async function startRevision() {
  const current = selected.value
  if (!current || revisionBusy.value) return
  revisionBusy.value = true; revisionError.value = ''; notice.value = ''
  try {
    const run = await api.startImpactRevision(current.answer_id, current.paper_id)
    await refreshList(true)
    await openImpact(current)
    notice.value = `已发起修订任务（状态：${run.status}），按当前文档版本重新问答；新答案需审核通过后阅读者才可见。`
  } catch (cause) {
    const apiError = cause instanceof ApiError ? cause : null
    revisionError.value = apiError?.status === 409
      ? '文档或答案已再次变化，请刷新后重新复核再发起修订。'
      : apiError?.message || (cause instanceof Error ? cause.message : '发起修订失败')
  } finally { revisionBusy.value = false }
}

onMounted(() => {void action(() => refreshList())})
</script>

<template>
  <section class="impact-panel" aria-labelledby="answer-impact-title">
    <header class="impact-header">
      <div><span class="eyebrow">Answer Impact</span><h2 id="answer-impact-title">受变更影响的答案</h2></div>
      <button class="icon-button" title="关闭受影响答案" @click="emit('close')"><X :size="17" /></button>
    </header>
    <p class="impact-intro">默认收起仅涉及其他条款、其他身份或排版的变更。无法判断的记录仍需复核。</p>
    <div class="impact-toolbar">
      <span aria-live="polite">{{ impacts.length }} 条记录</span>
      <button class="text-button" :disabled="busy" :aria-pressed="includeUnchanged"
        @click="action(() => refreshList(true, !includeUnchanged))">{{ includeUnchanged ? '收起无关变更' : '查看全部变更' }}</button>
      <button class="text-button" :disabled="busy" @click="action(() => refreshList(true))"><RefreshCw :size="13" />刷新</button>
    </div>
    <div v-if="error" class="impact-message impact-error" role="alert"><CircleAlert :size="15" />{{ error }}</div>
    <div v-if="notice" class="impact-message impact-notice" role="status"><Check :size="15" />{{ notice }}</div>
    <div v-if="!impacts.length && !busy" class="impact-empty"><ClipboardCheck :size="18" />当前没有受变更影响的答案</div>
    <div class="impact-layout">
      <aside class="impact-list">
        <button v-for="item in impacts" :key="item.id" class="impact-row" :class="{active: selected?.id === item.id}" @click="openImpact(item)">
          <span class="impact-row-title">{{ item.question }}</span>
          <strong v-if="item.unchanged">未发现相关条款变化</strong>
          <strong v-else-if="item.change_hint">{{ item.change_hint }}</strong>
          <small>{{ item.title }} · {{ reasonLabel(item.reason) }}<template v-if="item.reason === 'version_changed' && item.citation_change"> · {{ citationChangeLabel(item.citation_change) }}</template></small>
          <span class="impact-badge" :class="`impact-${item.status}`">{{ statusLabel(item.status) }}</span>
        </button>
      </aside>
      <div class="impact-detail">
        <div v-if="!selected" class="impact-placeholder">从左侧选择一条记录查看原文对照。</div>
        <template v-else-if="detail">
          <h3>{{ detail.question }}</h3>
          <p v-if="detail.change_hint" class="impact-message impact-notice">{{ detail.change_hint }} · 规则提示，需人工核对</p>
          <p class="impact-meta">{{ detail.title }} · {{ reasonLabel(detail.reason) }} · 当前状态 {{ statusLabel(selected.status) }}</p>
          <p v-if="detail.revision" class="impact-meta">已发起修订任务：状态 {{ detail.successor_status || '已创建' }}；绑定当前文档版本，新答案需审核通过后阅读者才可见。</p>
          <p v-else-if="detail.successor_run_id" class="impact-meta">已有关联的后续问答：{{ detail.successor_status || '已创建' }}</p>
          <h4>答案发布时的引文<span v-if="detail.source_title"> · {{ detail.source_title }}</span></h4>
          <p v-for="claim in detail.claims" :key="claim.position">{{ claim.text }}</p>
          <blockquote v-for="(quote, index) in detail.published_quotes" :key="`q-${index}`" class="impact-quote">{{ quote.quote }}<small>{{ locationLabel(quote.location) }}</small></blockquote>
          <p v-if="!detail.published_quotes.length" class="impact-meta">该答案没有可回查的原文片段。</p>
          <h4>{{ detail.reason === 'supplement_added' ? '新增补充文件' : '当前版本的对应章节' }} · {{ detail.title }}</h4>
          <article v-for="section in detail.current_sections" :key="section.block_id" class="impact-section" :class="{matched: section.matches_published_quote}">
            <div class="impact-section-head"><strong>{{ section.section || '未分节' }}</strong><span>{{ section.matches_published_quote ? '与已发布引文一致' : '与已发布引文不同' }}</span></div>
            <p>{{ section.text }}<small>{{ locationLabel(section.location) }}</small></p>
            <small v-if="section.facts">{{ [...section.facts.subjects, ...section.facts.times, ...section.facts.values, ...section.facts.exceptions].join(' · ') }}</small>
          </article>
          <section v-if="detail.comparison">
            <h4>新版重答 · {{ detail.comparison.conclusion || detail.comparison.status }}</h4>
            <p v-for="claim in detail.comparison.claims" :key="claim">{{ claim }}</p>
            <blockquote v-for="quote in detail.comparison.quotes" :key="quote" class="impact-quote">{{ quote }}</blockquote>
          </section>
          <section v-if="scenario" class="impact-scenario">
            <div>
              <h4>{{ scenario.subject }}的{{ scenario.topic }}上限 · 条款推演</h4>
              <small v-if="scenario.effective_from">按 {{ scenario.effective_from }} 当日对照</small>
              <label><input v-model="ignoreException" type="checkbox" />暂不考虑这条例外</label>
            </div>
            <strong aria-live="polite">{{ ignoreException ? (scenario.without_exception || '依据不足') : scenario.exception }}</strong>
            <p v-if="ignoreException && scenario.without_exception">仅按通用条款推算，适用范围需人工确认。原文和已发布答案不会改变。</p>
            <p v-else-if="ignoreException">另一条规定只适用于正式员工，无法推断{{ scenario.subject }}的上限。</p>
            <p v-else>采用明确列出{{ scenario.subject }}的条款。以下两题用于检验身份变化对答案的影响。</p>
          </section>
          <section v-if="detail.boundary_questions?.length" class="impact-pair">
            <h4>边界问题 · 只改变人员身份</h4>
            <p v-if="scenario" class="impact-meta">{{ scenario.observed || '两题均完成并通过审核后显示核对结果。' }}</p>
            <article v-for="item in detail.boundary_questions" :key="item.question" class="impact-section">
              <strong>{{ item.question }}</strong>
              <p v-if="item.inferred">通用标准，需确认该身份适用。</p>
              <p>{{ item.quote }}</p>
              <small class="impact-meta">{{ item.title }} · {{ item.section || '原文' }}</small>
              <p v-if="item.result" class="impact-outcome">{{ item.result.conclusion || statusNames[item.result.status] || item.result.status }} · {{ item.result.claims.join(' ') }}</p>
              <details v-if="item.result?.quotes.length">
                <summary>查看重答引文</summary>
                <blockquote v-for="quote in item.result.quotes" :key="quote" class="impact-quote">{{ quote }}</blockquote>
              </details>
            </article>
            <button v-if="!detail.boundary_questions.some(q => q.result)" class="small-button"
              :disabled="busy || selected.impact_sha256 !== seenSha" @click="confirmBoundary">确认条件并在新版运行两题</button>
          </section>
          <p v-if="!detail.current_sections.length" class="impact-meta">当前版本没有可对应到已引用章节的文本；文档可能已移出或尚未解析完成。</p>
          <div v-if="selectedPending" class="impact-decision">
            <h4>记录复核决定</h4>
            <div class="impact-decision-options"><label v-for="option in decisionOptions" :key="option.value"><input v-model="decision" type="radio" :value="option.value" />{{ option.label }}</label></div>
            <label class="impact-note">复核说明<textarea v-model="note" rows="2" maxlength="4000" aria-label="复核说明" placeholder="请求修订或忽略时请写明理由，至少 3 个字"></textarea></label>
            <p v-if="decisionError" class="form-error">{{ decisionError }}</p>
            <button class="small-button" :disabled="busy || !decision || !!decisionError" @click="submitDecision"><LoaderCircle v-if="busy" class="spin" :size="15" />提交复核决定</button>
          </div>
          <div v-else class="impact-reviewed">
            <p class="impact-meta">这条记录已复核，历史决定保留在列表中。</p>
            <template v-if="selected.status === 'revision_requested'">
              <p v-if="detail.revision" class="impact-meta">修订任务已发起，重复提交会恢复同一个任务；文档再次变化时需重新复核。</p>
              <template v-else>
                <p class="impact-meta">已请求修订：将按当前文档版本发起一次新的受约束问答，保留本次复核的关联。</p>
                <p v-if="revisionError" class="form-error" role="alert">{{ revisionError }}</p>
                <button class="small-button" :disabled="revisionBusy" @click="startRevision"><LoaderCircle v-if="revisionBusy" class="spin" :size="15" />发起修订任务</button>
              </template>
            </template>
          </div>
        </template>
        <div v-else-if="busy" class="impact-placeholder"><LoaderCircle class="spin" :size="16" />读取原文对照…</div>
        <div v-else class="impact-placeholder">记录已变化，请重新选择并查看原文。</div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.impact-panel { display: grid; gap: 12px; }
.impact-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.impact-header h2 { margin: 3px 0 0; font-size: 20px; }
.impact-intro, .impact-meta { margin: 0; color: var(--muted); font-size: 11px; line-height: 1.65; }
.impact-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 8px 0; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); font-size: 11px; color: var(--muted); }
.impact-message { display: flex; align-items: center; gap: 8px; padding: 9px 11px; border-radius: 6px; font-size: 12px; line-height: 1.5; }
.impact-error { background: #fdece9; color: #a4473d; }
.impact-notice { background: #e3f0e8; color: #216c59; }
.impact-empty { display: flex; align-items: center; gap: 8px; padding: 18px; color: var(--muted); font-size: 12px; }
.impact-layout { display: grid; grid-template-columns: 230px minmax(0, 1fr); gap: 14px; min-height: 220px; }
.impact-list { display: grid; align-content: start; gap: 4px; max-height: 420px; overflow-y: auto; }
.impact-row { display: grid; gap: 5px; width: 100%; text-align: left; padding: 10px; border: 1px solid var(--line); border-radius: 6px; background: var(--paper); color: var(--ink); }
.impact-row:hover, .impact-row.active { background: #eef1ec; border-color: #b5c4b9; }
.impact-row-title { font-size: 12px; font-weight: 600; line-height: 1.5; overflow-wrap: anywhere; }
.impact-row small { color: var(--muted); font-size: 10px; overflow-wrap: anywhere; }
.impact-badge { justify-self: start; padding: 2px 7px; border-radius: 4px; font-size: 10px; }
.impact-pending { background: #fbefd9; color: #765a29; }
.impact-reconfirmed { background: #e3f0e8; color: #216c59; }
.impact-revision_requested { background: #fdece9; color: #a4473d; }
.impact-dismissed { background: #eef1ec; color: #56665d; }
.impact-detail { min-width: 0; display: grid; align-content: start; gap: 10px; }
.impact-detail h3 { margin: 0; font-size: 14px; line-height: 1.55; overflow-wrap: anywhere; }
.impact-detail h4 { margin: 6px 0 0; font-size: 12px; color: var(--green-deep); }
.impact-placeholder { padding: 24px 12px; color: var(--muted); font-size: 12px; text-align: center; }
.impact-quote { margin: 0; padding: 9px 11px; border-left: 3px solid #b5c4b9; background: #f8faf7; font-size: 12px; line-height: 1.6; white-space: pre-wrap; }
.impact-quote small, .impact-section p small { display: block; margin-top: 5px; color: var(--muted); font-size: 10px; }
.impact-section { padding: 9px 11px; border: 1px solid var(--line); border-radius: 6px; }
.impact-section.matched { border-color: #b5c4b9; background: #f8faf7; }
.impact-scenario { display: grid; grid-template-columns: 1fr auto; align-items: center; gap: 8px; background: #eaf4ef; border: 1px solid #c4dcd0; padding: 14px; border-radius: 8px; }
.impact-scenario h4 { margin: 0; }
.impact-scenario strong { color: var(--green-deep); font-size: 23px; }
.impact-scenario label { display: flex; align-items: center; gap: 6px; margin-top: 8px; cursor: pointer; font-size: 12px; }
.impact-scenario p { grid-column: 1 / -1; margin: 0; font-size: 12px; line-height: 1.6; }
.impact-pair { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; font-size: 12px; }
.impact-pair > :not(article) { grid-column: 1 / -1; }
.impact-pair article { display: flex; flex-direction: column; gap: 5px; }
.impact-pair article > small { margin-bottom: 5px; }
.impact-pair .impact-outcome { margin-top: auto; padding-top: 8px; border-top: 1px solid var(--line); font-weight: 600; }
.impact-pair summary { cursor: pointer; font-size: 11px; color: var(--green-deep); }
.impact-pair button { justify-self: start; }
.impact-detail { overflow-wrap: anywhere; }
.impact-section-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; font-size: 11px; }
.impact-section-head span { color: var(--muted); font-size: 10px; }
.impact-section p { margin: 6px 0 0; font-size: 12px; line-height: 1.6; white-space: pre-wrap; }
.impact-decision, .impact-reviewed { display: grid; gap: 8px; margin-top: 8px; padding: 12px; border: 1px solid var(--line); border-radius: 7px; background: #f8faf7; }
.impact-decision-options { display: flex; flex-wrap: wrap; gap: 6px 14px; font-size: 11px; }
.impact-decision-options label { display: inline-flex; align-items: center; gap: 5px; }
.impact-note { display: grid; gap: 5px; font-size: 11px; color: #56665d; }
.impact-note textarea { width: 100%; min-width: 0; resize: vertical; border: 1px solid #d4dbd3; border-radius: 5px; padding: 8px 10px; background: #fff; color: var(--ink); line-height: 1.55; }
@media (max-width: 760px) {
  .impact-layout, .impact-pair { grid-template-columns: minmax(0, 1fr); }
  .impact-list { max-height: 180px; }
}
</style>
