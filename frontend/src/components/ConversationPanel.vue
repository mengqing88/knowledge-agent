<script setup lang="ts">
import { computed, ref } from 'vue'
import { BookOpen, Check, CircleAlert, ClipboardCheck, LoaderCircle, MessageSquare, Send, Square, X } from 'lucide-vue-next'
import { MAX_SNAPSHOT_DOCUMENTS } from '../api/client'
import { formatRunDuration, isActiveRun } from '../features/runs/runProgress'
import type { ConnectionState } from '../features/runs/runStream'
import type { BatchQuestionResult, Run, Snapshot, Trace } from '../types/index'
import ReviewCasePanel from './ReviewCasePanel.vue'
import ExecutionTimeline from './ExecutionTimeline.vue'
import RetrievalPath from './RetrievalPath.vue'

interface Progress {
  steps: Array<{id: string; label: string}>
  index: number; title: string; attempt: number; round: number; revisions: number
  queriesDone?: number; queriesTotal?: number; candidates?: number; evidence?: number
}
interface Timing { queue: string; execution: string | null }
type SavedFeedback = {id: string; text: string; category: string; clarification?: string}

// The parent owns the run state machine, API recovery and SSE stream. This panel
// only renders that state and reports user actions back as events.
const question = defineModel<string>('question', {required: true})
const followup = defineModel<string>('followup', {required: true})
const mode = defineModel<string>('mode', {required: true})
const feedback = defineModel<string>('feedback', {required: true})
const feedbackCategory = defineModel<string>('feedbackCategory', {required: true})
const answerReviewReason = defineModel<string>('answerReviewReason', {required: true})
const batchQuestions = defineModel<string>('batchQuestions', {required: true})
const multiMode = defineModel<boolean>('multiMode', {required: true})
const props = defineProps<{
  snapshot: Snapshot | null
  run: Run | null
  isRunning: boolean
  cancellingId: string | null
  busy: boolean
  progress: Progress | null
  timing: Timing | null
  connection: ConnectionState
  trace: Trace | null
  savedFeedback: SavedFeedback[]
  degradationText: string
  stoppedByBudget: boolean
  canReviewAnswers: boolean
  selectedCount: number
  scopeLimitMessage: string
  statusNames: Record<string, string>
  answerNames: Record<string, string>
  connectionNames: Record<ConnectionState, string>
  feedbackNames: Record<string, string>
  batchResults: BatchQuestionResult[]
  batchBusy: boolean
}>()
// Any accepted batch still queued/running blocks another batch (queue limit).
const batchActive = computed(() => props.batchResults.some(item => item.run && !item.unavailable && isActiveRun(item.run)))
const reviewFeedbackId = ref<string | null>(null)

const emit = defineEmits<{
  cancel: []
  replay: []
  decide: [decision: 'accept' | 'reject']
  selectEvidence: [id: string]
  sendFeedback: []
  loadFeedback: [event: Event]
  loadTrace: [event: Event]
  startQuestion: []
  startFollowup: []
  startBatch: []
  retryBatch: []
  openBatchRun: [id: string]
  confirmMemorySuggestion: [index: number]
}>()

function formatTime(value: string) {return new Date(value).toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'})}
</script>

<template>
  <section class="conversation-panel">
    <div class="conversation-head"><div><span class="eyebrow">Question Desk</span><h1>从团队文档中<br /><em>找到可靠依据</em></h1></div><div v-if="snapshot" class="snapshot-chip"><Check :size="14" />快照已固定 · {{ snapshot.manifest.length }} 份</div></div>
    <div v-if="!run" class="welcome-block"><p class="lead">查询制度、理解技术方案，或比较不同文档。回答附带具体版本与原文，材料不足时保留缺口。</p><div class="starter-grid"><button @click="question = '新人申请系统权限需要哪些步骤？'"><span>新人上手</span><small>从操作流程开始</small></button><button @click="question = '这些文档对发布流程有哪些要求？'"><span>日常查询</span><small>定位规则和适用条件</small></button><button @click="question = '这些文档有哪些不同或冲突的规定？'"><span>跨文档比较</span><small>检查条件与版本</small></button></div></div>
    <div v-else class="run-view">
      <div class="question-bubble"><span class="question-mark">Q</span><span>{{ run.question }}</span></div>
      <div class="run-status"><span :class="['run-status-dot', `run-${run.status}`]"></span><span role="status">{{ isRunning ? (cancellingId === run.id ? '正在请求取消' : progress?.title) : statusNames[run.status] }}</span><span class="run-time">{{ formatTime(run.created_at) }}</span><span v-if="run.elapsed_seconds != null" class="run-duration" title="从提交到处理结束，含排队">耗时 {{ formatRunDuration(run.elapsed_seconds) }}</span><button v-if="isRunning" class="cancel-button" :disabled="busy || cancellingId === run.id" @click="emit('cancel')"><LoaderCircle v-if="cancellingId === run.id" class="spin" :size="12" /><Square v-else :size="12" />{{ cancellingId === run.id ? '取消中' : '取消' }}</button></div>
      <details v-if="run.retry_metrics && (run.retry_metrics.http_429 || run.retry_metrics.retries ||
        run.retry_metrics.stage_deferrals || run.retry_metrics.stage_resumes || run.retry_metrics.feedback_errors ||
        run.retry_metrics.waited_seconds >= 1)" class="trace-box">
        <summary>模型调用 · 限流 {{ run.retry_metrics.http_429 }} 次 · 等待 {{ run.retry_metrics.waited_seconds }} 秒</summary>
        <p v-if="run.retry_metrics.retries">HTTP 重试成功 {{ run.retry_metrics.successful_retries }}/{{ run.retry_metrics.retries }} 次
          · 已知重试用量 {{ run.retry_metrics.known_retry_tokens }} Token
          <span v-if="run.retry_metrics.unknown_retry_usage"> · 另有 {{ run.retry_metrics.unknown_retry_usage }} 次重试用量未知</span>
        </p>
        <p>延后执行 {{ run.retry_metrics.stage_deferrals }} 次 · 从已保存阶段恢复 {{ run.retry_metrics.stage_resumes }} 次</p>
        <p v-if="run.retry_metrics.minimum_inflight_limit">本次观察到的最低并发上限为 {{ run.retry_metrics.minimum_inflight_limit }}</p>
        <p v-if="run.retry_metrics.feedback_errors">有 {{ run.retry_metrics.feedback_errors }} 次调用未能同步配额状态。</p>
      </details>
      <div v-if="isRunning && progress" class="run-progress" aria-label="问答处理进度" aria-busy="true">
        <ol class="progress-steps"><li v-for="(step, index) in progress.steps" :key="step.id" :class="{active: index === progress.index}" :aria-current="index === progress.index ? 'step' : undefined"><span class="progress-step-dot"></span>{{ step.label }}</li></ol>
        <div class="progress-detail"><span v-if="timing?.execution">首次排队 {{ timing.queue }} · 本次执行 {{ timing.execution }}</span><span v-else>排队等待 {{ timing?.queue }}</span><span v-if="progress.round">第 {{ progress.round }} 轮检索</span><span v-if="progress.revisions">第 {{ progress.revisions }} 次修订</span><span v-if="progress.queriesTotal !== undefined">已检索 {{ progress.queriesDone }}/{{ progress.queriesTotal }} 个查询</span><span v-if="progress.evidence !== undefined">{{ progress.evidence }} 条证据</span><span v-else-if="progress.candidates !== undefined">{{ progress.candidates }} 个候选片段</span></div>
        <p class="progress-connection" role="status"><LoaderCircle class="spin" :size="12" />{{ connectionNames[connection] }}</p>
        <p class="progress-note">完成检查后显示正文；需要人工审核的答案将在审核通过后发布。</p>
      </div>
      <div v-if="degradationText || stoppedByBudget" class="degradation-note" role="status"><CircleAlert :size="15" /><div><strong>{{ stoppedByBudget ? '本轮提前停止' : '检索受限' }}</strong><p v-if="stoppedByBudget">因时间或预算上限停止，以下结论只覆盖已获得的材料，不代表没有其他依据。</p><p v-if="degradationText">{{ degradationText }}</p></div></div>
      <p v-if="run.status === 'cancelled'" class="progress-note cancelled-note">已停止后续处理。已发出的模型请求可能仍需等待返回，其结果不会发布。</p>
      <div v-if="run.status === 'review_pending' && !run.answer" class="answer-review-notice"><ClipboardCheck :size="16" /><span>答案已生成，等待知识库管理员或编辑者审核后发布。</span></div>
      <div v-if="run.status === 'rejected'" class="answer-review-rejected"><div><strong>答案未通过审核</strong><p>{{ run.answer_review?.reason || '审核者未提供可见的理由。' }}</p></div><button v-if="!run.is_retest" class="text-button" :disabled="busy" @click="emit('replay')">按审核意见重新生成</button></div>
      <div v-if="run.status === 'failed'" class="failure-block"><CircleAlert :size="18" /><div><strong>运行未完成</strong><p>{{ run.error }}</p><button v-if="!run.is_retest" class="text-button" :disabled="busy" @click="emit('replay')">重试本次问题</button></div></div>
      <section v-if="run.status === 'review_pending' && run.answer && canReviewAnswers" class="answer-review-actions"><div class="answer-review-heading"><ClipboardCheck :size="16" /><div><strong>答案待审核</strong><span>{{ run.is_retest ? '通过后由复测发起人查看。' : '通过后才会向知识库成员发布。' }}</span></div></div><label>拒绝理由<textarea v-model="answerReviewReason" rows="2" maxlength="4000" placeholder="如需修改，请写明需要补充或纠正的内容。"></textarea></label><div class="answer-review-buttons"><button class="small-button" :disabled="busy" @click="emit('decide', 'accept')"><Check :size="15" />通过并发布</button><button class="outline-danger-button" :disabled="busy || answerReviewReason.trim().length < 3" @click="emit('decide', 'reject')"><X :size="15" />拒绝并退回</button></div></section>
      <div v-if="run.answer" class="answer-block"><div class="answer-heading"><span class="eyebrow">Answer</span><span :class="['answer-status', `answer-${run.answer.evidence_status}`]">{{ answerNames[run.answer.evidence_status] }}</span></div><p v-if="run.answer.clarification" class="clarification">{{ run.answer.clarification }}</p>
        <article v-for="(claim, index) in run.answer.claims" :key="claim.id" class="claim"><div class="claim-number">{{ String(index + 1).padStart(2, '0') }}</div><div class="claim-body"><p>{{ claim.text }}</p><div v-if="claim.conditions.length" class="condition-list"><span v-for="condition in claim.conditions" :key="condition">{{ condition }}</span></div><div class="citation-row"><button v-for="link in claim.evidence" :key="link.evidence_id + link.relation" class="citation" :class="`relation-${link.relation}`" @click="emit('selectEvidence', link.evidence_id)"><BookOpen :size="13" />{{ link.relation === 'supports' ? '原文支持' : link.relation === 'qualifies' ? '适用条件' : link.relation === 'contradicts' ? '存在分歧' : '背景' }}</button></div></div></article>
        <div v-if="run.answer.gaps.length" class="gaps"><div class="gaps-title"><CircleAlert :size="15" />材料缺口</div><p v-for="gap in run.answer.gaps" :key="gap">{{ gap }}</p></div><div v-if="run.answer.reference_evidence?.length" class="gaps"><div class="gaps-title"><BookOpen :size="15" />相近原文参考</div><article v-for="item in run.answer.reference_evidence" :key="item.evidence_id"><p>“{{ item.quote }}”</p><small>{{ item.reason }}{{ item.missing }}</small></article></div><div v-if="run.answer.memory_suggestions?.length" class="gaps"><div class="gaps-title"><CircleAlert :size="15" />待确认术语记忆</div><article v-for="(item, index) in run.answer.memory_suggestions" :key="item.key"><p>{{ item.content }}</p><small>原因：{{ item.reason }}。确认前不会用于后续问答。</small><button v-if="run.is_owner" type="button" class="text-button" @click="emit('confirmMemorySuggestion', index)">确认并保存术语</button></article></div><div class="usage-line">{{ run.answer.usage.model_calls || 0 }} 次模型调用 · {{ run.answer.usage.retrieval_rounds || 0 }} 轮检索</div>
        <form v-if="run.is_owner && run.status === 'completed'" class="feedback-form" @submit.prevent="emit('sendFeedback')"><select v-model="feedbackCategory" aria-label="反馈原因" :disabled="busy"><option v-for="(label, value) in feedbackNames" :key="value" :value="value">{{ label }}</option></select><label class="sr-only" for="feedback">反馈</label><input id="feedback" v-model="feedback" :disabled="busy" placeholder="请说明具体问题，不作为事实来源" minlength="2" maxlength="4000" /><button class="text-button" :disabled="busy || feedback.trim().length < 2">提交反馈</button></form>
        <details v-if="run.is_owner && run.status === 'completed'" class="trace-box" @toggle="emit('loadFeedback', $event)">
          <summary>已保存的反馈</summary>
          <div v-for="item in savedFeedback" :key="item.id">
            <p>{{ feedbackNames[item.category] || item.category }} · {{ item.text }}<br v-if="item.clarification" />{{ item.clarification || '' }}</p>
            <button v-if="!run.parent_run_id && !run.is_retest && ['factual_error', 'missing_scenario'].includes(item.category)"
              type="button" class="text-button" :aria-expanded="reviewFeedbackId === item.id"
              @click="reviewFeedbackId = reviewFeedbackId === item.id ? null : item.id">{{ reviewFeedbackId === item.id ? '收起复测' : '加入复测 / 查看案例' }}</button>
            <ReviewCasePanel v-if="reviewFeedbackId === item.id" :key="item.id" :feedback-id="item.id" />
          </div>
        </details>
      </div>
      <details v-if="run.is_owner && run.status === 'completed'" class="trace-box" @toggle="emit('loadTrace', $event)"><summary>运行记录 · {{ run.request_id.slice(0, 12) }}</summary><div v-if="trace"><p>{{ trace.retrievals.length }} 次检索 · {{ trace.followup_count }} 次补检 · {{ trace.decisions.length }} 条决策记录</p><RetrievalPath :decisions="trace.decisions" /><ExecutionTimeline :steps="trace.timeline" /><div v-for="(node, i) in trace.nodes" :key="i" class="trace-node"><span>{{ node.node }}</span><span>{{ node.seconds }} 秒 {{ node.error || '' }}</span></div><details v-for="(item, i) in trace.retrievals" :key="i"><summary>第 {{ item.round }} 轮 · {{ item.query }}</summary><p v-for="c in item.rankings" :key="c.chunk_id">{{ c.title }} · {{ c.chunk_id.slice(0, 8) }}</p></details><details v-for="decision in trace.decisions" :key="decision.seq"><summary>{{ decision.kind }} · 第 {{ decision.round || 0 }} 轮</summary><p v-if="decision.reason">{{ decision.reason }}</p><p v-if="decision.status">状态：{{ decision.status }} · 证据 {{ decision.evidence_ids?.length || 0 }} 条 · 补查 {{ decision.followup_count || 0 }} 条</p><p v-if="decision.selected_count !== undefined">候选 {{ decision.candidate_count || 0 }} 条，保留 {{ decision.selected_count }} 条，丢弃 {{ decision.dropped_count || 0 }} 条</p><p v-if="decision.evidence_status">最终状态：{{ decision.evidence_status }} · 停止原因：{{ decision.stop_reason }}</p></details><p v-if="trace.error" class="form-error">{{ trace.error }}</p></div><p v-else>读取运行记录…</p></details>
      <form v-if="run.is_owner && run.status === 'completed'" class="followup" @submit.prevent="emit('startFollowup')"><MessageSquare :size="16" /><input v-model="followup" aria-label="追问内容" placeholder="继续追问，沿用此答案的文档快照" /><button title="发送追问" :disabled="busy || !followup.trim()"><Send :size="16" /></button></form>
    </div>
    <form v-if="!multiMode" class="composer" @submit.prevent="emit('startQuestion')">
      <div class="composer-meta"><span><span class="composer-dot"></span>已选 {{ selectedCount }} / {{ MAX_SNAPSHOT_DOCUMENTS }} 份</span><select v-model="mode" aria-label="问答模式" :disabled="isRunning"><option value="full_agent">完整 Agent</option><option value="baseline_rag">单轮 RAG（对照）</option><option value="without_verifier">关闭核验（消融）</option></select><button type="button" class="text-button composer-mode-toggle" @click="multiMode = true">同时问多个</button></div>
      <p v-if="scopeLimitMessage" class="form-error" role="status">{{ scopeLimitMessage }}</p>
      <textarea v-model="question" rows="3" aria-label="问题内容" :disabled="busy || isRunning || !selectedCount" placeholder="问一个关于流程、规则或技术方案的问题…" @keydown.enter.exact.prevent="!scopeLimitMessage && emit('startQuestion')"></textarea>
      <div class="composer-actions"><span class="composer-foot">Enter 发送 · Shift + Enter 换行</span><button class="send-button" :disabled="busy || isRunning || !question.trim() || !selectedCount || !!scopeLimitMessage"><LoaderCircle v-if="busy" class="spin" :size="16" /><Send v-else :size="16" />{{ isRunning ? '处理中' : '开始问答' }}</button></div>
    </form>
    <form v-else class="composer" @submit.prevent="emit('startBatch')">
      <div class="composer-meta"><span><span class="composer-dot"></span>已选 {{ selectedCount }} / {{ MAX_SNAPSHOT_DOCUMENTS }} 份</span><select v-model="mode" aria-label="问答模式" :disabled="isRunning || batchBusy"><option value="full_agent">完整 Agent</option><option value="baseline_rag">单轮 RAG（对照）</option><option value="without_verifier">关闭核验（消融）</option></select><button type="button" class="text-button composer-mode-toggle" :disabled="batchBusy" @click="multiMode = false">返回单问</button></div>
      <p v-if="scopeLimitMessage" class="form-error" role="status">{{ scopeLimitMessage }}</p>
      <textarea v-model="batchQuestions" rows="5" aria-label="多个问题，每行一个" :disabled="batchBusy || batchActive || !selectedCount" placeholder="每行一个问题，一次提交多个，各自生成独立答案…&#10;例如：&#10;新人申请系统权限需要哪些步骤？&#10;发布流程有哪些要求？"></textarea>
      <div class="composer-actions"><span class="composer-foot">每行一个问题 · 最多 10 个 · 共用当前选中的资料快照</span><button class="send-button" :disabled="batchBusy || batchActive || !selectedCount || batchQuestions.trim().split('\n').filter(Boolean).length < 2 || !!scopeLimitMessage"><LoaderCircle v-if="batchBusy" class="spin" :size="16" /><Send v-else :size="16" />{{ batchBusy ? '提交中' : batchActive ? '批量进行中' : '同时提问' }}</button></div>
    </form>
    <section v-if="batchResults.length" class="batch-results" aria-label="多问题提交结果">
      <div class="batch-head">
        <strong>本次提交的 {{ batchResults.length }} 个问题</strong>
        <button v-if="batchResults.some(item => item.error)" type="button" class="text-button" :disabled="batchBusy" @click="emit('retryBatch')">把未提交的放回输入框</button>
      </div>
      <ol class="batch-list">
        <li v-for="item in batchResults" :key="item.index" :class="['batch-item', item.error ? 'batch-failed' : '']">
          <span class="batch-index">{{ String(item.index + 1).padStart(2, '0') }}</span>
          <div class="batch-body">
            <p class="batch-question">{{ item.question }}</p>
            <p v-if="item.error" class="batch-error">{{ item.error.message }}</p>
            <p v-else-if="item.unavailable" class="batch-error">暂时无法查看此问题。</p>
            <template v-else-if="item.run">
              <p class="batch-status">
                <span :class="['run-status-dot', `run-${item.run.status}`]"></span>{{ statusNames[item.run.status] }}
                <span v-if="item.run.elapsed_seconds != null" class="run-duration" title="从提交到处理结束，含排队">耗时 {{ formatRunDuration(item.run.elapsed_seconds) }}</span>
                <button type="button" class="text-button" @click="emit('openBatchRun', item.run.id)">查看</button>
              </p>
              <p v-if="item.run.error" class="batch-error">{{ item.run.error }}</p>
            </template>
          </div>
        </li>
      </ol>
    </section>
  </section>
</template>

<style scoped>
.degradation-note { display: flex; gap: 9px; margin-top: 14px; padding: 11px 13px; border: 1px solid #e3c98f; border-radius: 7px; background: #fdf7e8; color: #6b5312; }
.degradation-note p { margin: 3px 0 0; font-size: 12px; line-height: 1.55; }
.run-progress { margin-top: 20px; padding: 17px 18px; border: 1px solid var(--line); border-radius: 7px; background: var(--paper); }
.progress-steps { display: flex; flex-wrap: wrap; gap: 10px 17px; list-style: none; padding: 0; margin: 0; }
.progress-steps li { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); font-size: 11px; }
.progress-step-dot { width: 5px; height: 5px; border: 1px solid #b5beb7; border-radius: 50%; }
.progress-steps li.active { color: var(--green); font-weight: 600; }
.progress-steps li.active .progress-step-dot { background: var(--green); border-color: var(--green); box-shadow: 0 0 0 3px var(--mint); }
.progress-detail { display: flex; flex-wrap: wrap; gap: 6px 14px; margin-top: 17px; color: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; }
.progress-connection { display: flex; align-items: center; gap: 6px; margin: 12px 0 0; font-size: 11px; color: var(--green); line-height: 1.6; }
.progress-connection svg { flex: none; }
.progress-note { margin: 10px 0 0; color: var(--muted); font-size: 11px; line-height: 1.65; text-wrap: pretty; }
.cancelled-note { padding: 12px 0; }
.composer-mode-toggle { margin-left: auto; padding: 0; border: 0; background: none; color: var(--green); font-size: 11px; cursor: pointer; }
.composer-mode-toggle:disabled { color: var(--muted); cursor: not-allowed; }
.batch-results { margin-top: 18px; padding: 14px 16px; border: 1px solid var(--line); border-radius: 7px; background: var(--paper); }
.batch-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.batch-head strong { font-size: 12px; color: #202d2a; }
.batch-list { list-style: none; margin: 12px 0 0; padding: 0; display: grid; gap: 9px; }
.batch-item { display: flex; gap: 10px; padding: 9px 11px; border: 1px solid var(--line); border-radius: 6px; background: #fff; }
.batch-item.batch-failed { border-color: #e3c5c1; background: #fff7f6; }
.batch-index { color: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; padding-top: 1px; }
.batch-body { display: grid; gap: 5px; min-width: 0; }
.batch-question { margin: 0; font-size: 12px; color: #202d2a; line-height: 1.5; word-break: break-word; }
.batch-error { margin: 0; font-size: 11px; color: #a4473d; }
.batch-status { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; margin: 0; font-size: 11px; color: var(--muted); }
.run-duration { white-space: nowrap; font-variant-numeric: tabular-nums; }
.batch-status .text-button { margin-left: 4px; }
@media (max-width: 560px) {
  .run-progress { padding: 14px; }
  .progress-steps { gap: 11px 14px; }
  .run-status { flex-wrap: wrap; }
}
.run-review_pending { background: #cb8b2f; box-shadow: 0 0 0 3px #fbefd9; }
.run-rejected { background: #ad4a40; }
.answer-review-notice, .answer-review-actions, .answer-review-rejected { margin-top: 22px; border: 1px solid #d5e2d7; border-radius: 7px; background: #f3f8f3; padding: 14px 16px; }
.answer-review-notice { display: flex; align-items: center; gap: 9px; color: #376f59; font-size: 12px; }
.answer-review-actions { background: #f8faf7; }
.answer-review-heading { display: flex; align-items: center; gap: 10px; color: #216c59; }
.answer-review-heading div { display: grid; gap: 3px; }
.answer-review-heading strong { color: #202d2a; font-size: 13px; }
.answer-review-heading span { color: #75817a; font-size: 11px; }
.answer-review-actions label { display: grid; gap: 6px; margin-top: 14px; color: #56665d; font-size: 11px; }
.answer-review-actions textarea { width: 100%; min-width: 0; resize: vertical; border: 1px solid #d4dbd3; border-radius: 5px; padding: 9px 10px; background: #fff; color: #202d2a; line-height: 1.55; }
.answer-review-buttons { display: flex; flex-wrap: wrap; gap: 9px; margin-top: 12px; }
.outline-danger-button { display: inline-flex; align-items: center; justify-content: center; gap: 6px; padding: 8px 11px; border: 1px solid #e3c5c1; border-radius: 6px; background: #fff; color: #a4473d; font-size: 12px; }
.answer-review-rejected { display: flex; align-items: center; justify-content: space-between; gap: 16px; border-color: #ead8b1; background: #fff9ec; color: #765a29; }
.answer-review-rejected strong { font-size: 12px; }
.answer-review-rejected p { margin: 5px 0 0; font-size: 12px; line-height: 1.5; white-space: pre-wrap; }
@media (max-width: 560px) {
  .answer-review-rejected { align-items: flex-start; flex-direction: column; }
}
</style>
