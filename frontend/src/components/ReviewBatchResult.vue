<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api } from '../api/client'
import { statusNames } from '../features/ui/labels'
import type { ReviewAssessment, ReviewRetest, Status } from '../types/index'

const props = defineProps<{caseId: string; runId: string}>()
const emit = defineEmits<{changed: []}>()
const detail = ref<ReviewRetest | null>(null)
const verdict = ref<ReviewAssessment['verdict']>('needs_review')
const reason = ref('')
const busy = ref(false)
const error = ref('')
const verdictNames = {passed: '通过', failed: '未通过', needs_review: '待核实'}

async function perform(work: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {await work()}
  catch (e) {error.value = e instanceof Error ? e.message : '操作未完成'}
  finally {busy.value = false}
}
async function load() {detail.value = await api.reviewRetest(props.caseId, props.runId)}
async function suggest() {
  const next = await api.assessRetest(props.caseId, props.runId)
  verdict.value = next.verdict
  reason.value = next.reason
  emit('changed')
}
async function confirm() {
  if (!detail.value?.answer_sha256) return
  detail.value.decision = await api.confirmRetest(props.caseId, props.runId,
    {verdict: verdict.value, reason: reason.value}, detail.value.answer_sha256)
  emit('changed')
}
async function cancel() {
  await api.cancel(props.runId)
  await load()
  emit('changed')
}
onMounted(() => void perform(load))
</script>

<template>
  <section aria-label="复测答案详情" :aria-busy="busy">
    <p v-if="error" role="alert">{{ error }}</p>
    <button class="text-button" type="button" :disabled="busy" @click="perform(load)">刷新本次答案</button>
    <template v-if="detail">
      <p>{{ statusNames[detail.status as Status] }} · {{ detail.config.model }} · {{ detail.config.retrieval_strategy }}</p>
      <p v-if="!detail.source_current">这次复测对应的资料已有更新。</p>
      <button v-if="['queued', 'running'].includes(detail.status)" class="text-button" type="button" :disabled="busy" @click="perform(cancel)">取消这次复测</button>
      <template v-if="detail.answer">
        <p v-if="detail.answer.clarification">澄清问题 · {{ detail.answer.clarification }}</p>
        <p v-if="!detail.answer.claims.length && !detail.answer.clarification">当前材料缺少可发布的结论。</p>
        <p v-for="gap in detail.answer.gaps" :key="gap">{{ gap }}</p>
        <article v-for="claim in detail.answer.claims" :key="claim.id">
          <p>{{ claim.text }}</p>
          <template v-for="source in detail.answer.evidence.filter(e => claim.evidence.some(link => link.evidence_id === e.id))" :key="source.id">
            <blockquote>{{ source.quote }}</blockquote>
            <a :href="source.file_url" target="_blank" rel="noopener">{{ source.title }} · {{ source.location_label }}</a>
          </template>
        </article>
        <p v-if="detail.decision"><strong>{{ verdictNames[detail.decision.verdict] }}</strong> · {{ detail.decision.reason }}</p>
        <form v-else-if="detail.source_current" class="stack-form" @submit.prevent="perform(confirm)">
          <button class="text-button" type="button" :disabled="busy" @click="perform(suggest)">生成判定建议</button>
          <label>复测判定<select v-model="verdict"><option v-for="(label, name) in verdictNames" :key="name" :value="name">{{ label }}</option></select></label>
          <label>判定理由<textarea v-model="reason" required maxlength="800" rows="2" /></label>
          <button class="small-button" :disabled="busy">确认判定</button>
        </form>
      </template>
    </template>
  </section>
</template>

<style scoped>
blockquote {margin-inline: .5rem; overflow-wrap: anywhere;}
</style>
