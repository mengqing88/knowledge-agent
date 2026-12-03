<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { CircleAlert, LoaderCircle, RefreshCw, X } from 'lucide-vue-next'
import { api, ApiError } from '../api/client'
import type { RetentionCleanupResult, RetentionPreview } from '../types/index'

const props = defineProps<{corpusId: string}>()
const emit = defineEmits<{close: []}>()

const CONFIRM = '清理诊断明细'
const days = ref(90), confirm = ref('')
const preview = ref<RetentionPreview | null>(null), result = ref<RetentionCleanupResult | null>(null)
const busy = ref(false), error = ref('')
const total = computed(() => preview.value
  ? preview.value.categories.run_events.count + preview.value.categories.model_calls.count : 0)
const canClean = computed(() => confirm.value.trim() === CONFIRM && !busy.value)
const backupName = computed(() => result.value?.backup.split(/[\\/]/).pop() || '')

async function action(fn: () => Promise<void>) {
  if (busy.value) return
  busy.value = true; error.value = ''
  try {await fn()} catch (cause) {
    error.value = cause instanceof ApiError ? cause.message : cause instanceof Error ? cause.message : '操作失败'
  } finally {busy.value = false}
}
async function load() {
  await action(async () => {
    preview.value = await api.retentionPreview(props.corpusId, days.value)
    result.value = null
  })
}
async function clean() {
  if (!canClean.value) return
  await action(async () => {
    result.value = await api.retentionCleanup(
      props.corpusId, days.value, ['run_events', 'model_calls'], CONFIRM)
    confirm.value = ''
    preview.value = await api.retentionPreview(props.corpusId, days.value)
  })
}
onMounted(() => {void load()})
watch(days, () => {void load()})
</script>

<template>
  <section class="retention-panel" aria-labelledby="retention-title">
    <header class="retention-header">
      <div><span class="eyebrow">Retention</span><h2 id="retention-title">清理旧记录</h2></div>
      <button class="icon-button" title="关闭清理入口" @click="emit('close')"><X :size="17" /></button>
    </header>
    <p class="retention-intro">只清理终态旧问答的运行事件与模型调用明细。问答记录、已发布答案、证据、快照和文档版本都保留，历史答案仍可回查。</p>
    <div class="retention-toolbar">
      <label>保留窗口<select v-model.number="days" aria-label="保留窗口"><option :value="30">30 天</option><option :value="90">90 天</option><option :value="365">365 天</option></select></label>
      <span>早于 {{ preview?.cutoff?.slice(0, 10) || '—' }} 的终态记录</span>
      <button class="text-button" :disabled="busy" @click="load"><LoaderCircle v-if="busy" class="spin" :size="13" /><RefreshCw v-else :size="13" />刷新预览</button>
    </div>
    <div v-if="error" class="retention-message retention-error" role="alert"><CircleAlert :size="15" />{{ error }}</div>
    <table v-if="preview" class="retention-table">
      <thead><tr><th scope="col">类别</th><th scope="col">预览条数</th><th scope="col">处理</th></tr></thead>
      <tbody>
        <tr><th scope="row">问答运行</th><td>{{ preview.categories.question_runs.count }}</td><td>保留</td></tr>
        <tr><th scope="row">运行事件</th><td>{{ preview.categories.run_events.count }}</td><td>可清理</td></tr>
        <tr><th scope="row">模型调用</th><td>{{ preview.categories.model_calls.count }}</td><td>可清理</td></tr>
        <tr><th scope="row">旧版文档</th><td>{{ preview.categories.superseded_versions.count }}</td><td>保留</td></tr>
      </tbody>
    </table>
    <p class="retention-note">不在范围内：{{ preview?.out_of_scope?.join('；') || '—' }}</p>
    <div class="retention-confirm">
      <label>输入「{{ CONFIRM }}」确认清理 <input v-model="confirm" maxlength="50" autocomplete="off" /></label>
      <button class="small-button danger-button" :disabled="!canClean" @click="clean">{{ busy ? '处理中…' : `清理 ${total} 条明细` }}</button>
    </div>
    <div v-if="result" class="retention-message retention-done" role="status">
      已清理 {{ result.deleted.run_events || 0 }} 条运行事件、{{ result.deleted.model_calls || 0 }} 条模型调用；
      备份 {{ backupName }}，校验值 {{ result.sha256.slice(0, 12) }}。
    </div>
  </section>
</template>

<style scoped>
.retention-panel { display: grid; gap: 12px; }
.retention-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.retention-header h2 { margin: 3px 0 0; font-size: 20px; }
.retention-intro, .retention-note { margin: 0; font-size: 11px; line-height: 1.65; color: var(--muted); }
.retention-toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; padding: 8px 0; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); font-size: 11px; color: var(--muted); }
.retention-toolbar label { display: inline-flex; align-items: center; gap: 6px; }
.retention-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.retention-table th, .retention-table td { padding: 7px 9px; border-bottom: 1px solid var(--line); text-align: left; }
.retention-table thead th { color: var(--muted); font-size: 10px; }
.retention-confirm { display: flex; flex-wrap: wrap; align-items: end; gap: 10px; }
.retention-confirm label { display: grid; gap: 5px; font-size: 11px; }
.retention-confirm input { padding: 6px 8px; border: 1px solid #d4dbd3; border-radius: 5px; min-width: 180px; }
.retention-message { display: flex; align-items: flex-start; gap: 8px; padding: 9px 11px; border-radius: 6px; font-size: 12px; line-height: 1.55; }
.retention-error { background: #fdece9; color: #a4473d; }
.retention-done { background: #e3f0e8; color: #216c59; }
@media (max-width: 720px) {
  .retention-confirm input { min-width: 0; width: 100%; }
}
</style>
