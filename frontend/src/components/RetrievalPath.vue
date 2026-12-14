<script setup lang="ts">
import type { Trace } from '../types/index'

defineProps<{decisions: Trace['decisions']}>()
const path = (value?: string) => value === 'fast' ? '快速路径' : '完整流程'
const labels: Record<string, string> = {ready: '已支持', partial: '部分支持', missing: '缺少证据', uncertain: '待核实'}
</script>

<template>
  <section v-if="decisions.some(d => d.kind === 'path_decision')" class="retrieval-path" aria-label="检索路径">
    <template v-for="step in decisions" :key="step.seq">
      <div v-if="step.kind === 'path_decision'">
        <strong>第 {{ step.attempt || 1 }} 次执行 · {{ path(step.actual) }}</strong>
        <p v-if="step.policy === 'shadow'">仅记录建议 · {{ path(step.suggestion) }}</p>
        <p>{{ step.reason }}{{ step.fallback_round_available === false ? '。检索轮数不足以回退，沿用完整流程。' : '' }}</p>
      </div>
      <div v-else-if="step.kind === 'path_fallback' && step.remaining">
        <strong>{{ step.next === 'planner' ? '转入完整流程' : '预算不足，停止补查' }}</strong>
        <p>{{ step.reason }}。剩余 {{ step.remaining.rounds }} 轮检索、{{ step.remaining.calls }} 次调用、{{ step.remaining.tokens }} Token 和 {{ step.remaining.seconds }} 秒。</p>
      </div>
      <div v-else-if="step.kind === 'evidence_decision' && step.points?.length">
        <strong>第 {{ step.round }} 轮证据检查</strong>
        <p v-for="point in step.points" :key="point.subquestion_id">
          {{ point.target }} · {{ labels[point.status] || point.status }}
          <span v-if="point.supported_ids.length">（{{ point.supported_ids.length }} 条依据）</span>
          <br v-if="point.missing" />{{ point.missing }}
        </p>
      </div>
      <p v-else-if="step.queries?.length && step.next === 'retriever'">补查 · {{ step.queries.join(' / ') }}</p>
    </template>
  </section>
</template>

<style scoped>
.retrieval-path {border-left: 3px solid var(--line); padding-left: 12px; margin: 16px 0; font-size: 13px; line-height: 1.6}
.retrieval-path div + div {margin-top: 12px}
.retrieval-path p {margin: 3px 0}
</style>
