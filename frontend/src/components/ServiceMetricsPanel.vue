<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { CircleAlert, LoaderCircle, RefreshCw, X } from 'lucide-vue-next'
import { api, ApiError } from '../api/client'
import { METRIC_WINDOWS, formatTimestamp, metricSections } from '../features/metrics/serviceMetrics'
import type { ServiceMetrics } from '../types/index'

const props = defineProps<{corpusId: string}>()
const emit = defineEmits<{close: []}>()

const metrics = ref<ServiceMetrics | null>(null)
const days = ref<number>(7)
const purpose = ref('business')
const diagnostic = ref('')
const busy = ref(false), error = ref('')
const sections = computed(() => metrics.value ? metricSections(metrics.value) : [])

async function action(fn: () => Promise<void>) {
  if (busy.value) return
  busy.value = true; error.value = ''
  try { await fn() } catch (cause) {
    error.value = cause instanceof ApiError ? cause.message : cause instanceof Error ? cause.message : '读取服务指标失败'
  } finally { busy.value = false }
}

async function load() {
  metrics.value = null
  diagnostic.value = ''
  metrics.value = await api.serviceMetrics(props.corpusId, days.value, purpose.value)
}

async function inspect(id: string) {
  diagnostic.value = ''
  const run = await api.run(id)
  diagnostic.value = [run.question, run.error || run.answer_review?.reason || run.status].join(' · ')
}

function changeDays(event: Event) {
  const value = Number((event.target as HTMLSelectElement).value)
  if ((METRIC_WINDOWS as readonly number[]).includes(value)) days.value = value
  void action(load)
}

onMounted(() => {void action(load)})
</script>

<template>
  <section class="metrics-panel" aria-labelledby="service-metrics-title">
    <header class="metrics-header">
      <div><span class="eyebrow">Service Metrics</span><h2 id="service-metrics-title">服务指标</h2></div>
      <button class="icon-button" title="关闭服务指标" @click="emit('close')"><X :size="17" /></button>
    </header>
    <p class="metrics-intro">全部数字取自已落库的记录，不做采样也不做估算。没有来源或样本的指标显示为「未采集」或「无数据」，不会当成 0。</p>
    <div class="metrics-toolbar">
      <label class="metrics-window">任务用途<select v-model="purpose" :disabled="busy" @change="action(load)">
        <option value="business">业务问答（含修订）</option><option value="revision">修订与边界题</option><option value="retest">我的复测</option>
      </select></label>
      <label class="metrics-window">统计窗口<select :value="days" :disabled="busy" aria-label="统计时间窗口" @change="changeDays"><option v-for="option in METRIC_WINDOWS" :key="option" :value="option">近 {{ option }} 天</option></select></label>
      <span v-if="metrics" class="metrics-cutoff">起点 {{ formatTimestamp(metrics.cutoff) }}</span>
      <button class="text-button" :disabled="busy" @click="action(load)"><RefreshCw :size="13" />刷新</button>
    </div>
    <div v-if="error" class="metrics-message metrics-error" role="alert"><CircleAlert :size="15" />{{ error }}</div>
    <div v-if="busy && !metrics" class="metrics-placeholder" role="status"><LoaderCircle class="spin" :size="16" />读取服务指标…</div>
    <div v-else-if="metrics" class="metrics-grid">
      <section v-if="metrics.anomalies?.length" class="metrics-card">
        <h3>失败、取消和拒绝 · 最近 50 条</h3>
        <div v-for="item in metrics.anomalies" :key="item.id">
          {{ item.status }} · {{ item.id.slice(0, 10) }} · 尝试 {{ item.attempt }} 次
          <button v-if="item.question" class="text-button" :disabled="busy" @click="action(() => inspect(item.id))">查看我的任务</button>
        </div>
        <p v-if="diagnostic">{{ diagnostic }}</p>
      </section>
      <section v-for="section in sections" :key="section.key" class="metrics-card" :aria-labelledby="`metrics-${section.key}`">
        <h3 :id="`metrics-${section.key}`">{{ section.title }}</h3>
        <dl class="metrics-rows">
          <template v-for="row in section.rows" :key="row.label">
            <dt>{{ row.label }}</dt>
            <dd><strong>{{ row.value }}</strong><small v-if="row.note">{{ row.note }}</small></dd>
          </template>
        </dl>
        <div v-if="section.breakdown.length" class="metrics-breakdown">
          <span v-for="item in section.breakdown" :key="item.label" class="metrics-chip">{{ item.label }} {{ item.count }}</span>
        </div>
        <p v-if="section.source" class="metrics-source">{{ section.source }}</p>
      </section>
    </div>
    <small>文档入库始终按全库统计，不受问答用途筛选影响。</small>
  </section>
</template>

<style scoped>
.metrics-panel { display: grid; gap: 12px; }
.metrics-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.metrics-header h2 { margin: 3px 0 0; font-size: 20px; }
.metrics-intro { margin: 0; color: var(--muted); font-size: 11px; line-height: 1.7; }
.metrics-toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; padding: 8px 0; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); font-size: 11px; color: var(--muted); }
.metrics-window { display: inline-flex; align-items: center; gap: 6px; }
.metrics-window select { border: 1px solid var(--line); border-radius: 5px; padding: 5px 8px; background: var(--paper); color: var(--ink); font-size: 11px; }
.metrics-cutoff { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.metrics-message { display: flex; align-items: center; gap: 8px; padding: 9px 11px; border-radius: 6px; font-size: 12px; line-height: 1.5; }
.metrics-error { background: #fdece9; color: #a4473d; }
.metrics-placeholder { display: flex; align-items: center; gap: 8px; padding: 24px 12px; color: var(--muted); font-size: 12px; justify-content: center; }
.metrics-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); align-items: start; gap: 12px; }
.metrics-card { min-width: 0; display: grid; align-content: start; gap: 10px; padding: 14px; border: 1px solid var(--line); border-radius: 7px; background: #f8faf7; }
.metrics-card h3 { margin: 0; font-size: 13px; color: var(--green-deep); }
.metrics-rows { display: grid; grid-template-columns: minmax(96px, auto) minmax(0, 1fr); gap: 7px 12px; margin: 0; font-size: 11px; }
.metrics-rows dt { color: var(--muted); line-height: 1.6; }
.metrics-rows dd { margin: 0; text-align: right; min-width: 0; }
.metrics-rows dd strong { font-size: 13px; font-weight: 600; color: var(--ink); overflow-wrap: anywhere; }
.metrics-rows dd small { display: block; margin-top: 3px; max-width: 210px; color: var(--muted); font-size: 10px; line-height: 1.5; overflow-wrap: anywhere; }
.metrics-breakdown { display: flex; flex-wrap: wrap; gap: 5px; padding-top: 8px; border-top: 1px solid var(--line); }
.metrics-chip { padding: 3px 8px; border-radius: 4px; font-size: 10px; overflow-wrap: anywhere; background: #eef1ec; color: #56665d; }
.metrics-source { margin: 0; color: var(--muted); font-size: 10px; line-height: 1.6; overflow-wrap: anywhere; }
@media (max-width: 700px) {
  .metrics-grid { grid-template-columns: 1fr; }
  .metrics-rows dd small { max-width: none; }
}
</style>
