<script setup lang="ts">
import type { Trace } from '../types/index'
defineProps<{steps: Trace['timeline']}>()
</script>
<template>
  <h4>执行时间线</h4>
  <ol v-if="steps?.length" class="execution">
    <li v-for="step in steps" :key="step.seq">
      <strong>{{ step.attempt }} · {{ step.label }}</strong>
      <span>{{ step.seconds == null ? '耗时未采集' : step.seconds + ' 秒' }}</span>
      <p v-if="step.note">{{ step.note }}</p>
      <p v-if="step.stop">停止原因 · {{ step.stop }}</p>
      <details v-if="step.sources.length">
        <summary>查看 {{ step.sources.length }} 条原文摘录</summary>
        <blockquote v-for="source in step.sources" :key="source.id">{{ source.quote }} · {{ source.block_id.slice(0, 8) }}</blockquote>
      </details>
    </li>
  </ol>
  <p v-else>未采集时间线，以下为保留的运行记录。</p>
</template>
<style scoped>
.execution {list-style:none;padding:0 0 0 12px;font-size:12px}
.execution li {position:relative;border-left:1px solid var(--line);padding:0 0 14px 16px}
.execution li::before {content:"";position:absolute;left:-5px;top:4px;width:9px;height:9px;border-radius:50%;background:var(--green-deep)}
.execution strong {color:var(--green-deep);margin-right:14px}
.execution p {line-height:1.6;margin:4px 0}
.execution blockquote {margin:6px 0;padding:8px;border-left:3px solid var(--line)}
</style>
