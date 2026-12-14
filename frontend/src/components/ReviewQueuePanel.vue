<script setup lang="ts">
import { ChevronDown, ClipboardCheck, X } from 'lucide-vue-next'
import type { Run } from '../types/index'

// The queue itself lives in the parent; this view only lists and forwards.
defineProps<{queue: Run[]}>()
const emit = defineEmits<{select: [run: Run]; close: []}>()

function formatTime(value: string) {return new Date(value).toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'})}
</script>

<template>
  <section class="review-panel" aria-labelledby="review-queue-title">
    <header class="review-header">
      <div><span class="eyebrow">Answer Review</span><h1 id="review-queue-title">待审核答案</h1></div>
      <button class="icon-button" title="关闭审核队列" @click="emit('close')"><X :size="17" /></button>
    </header>
    <p class="review-intro">审核通过后，日常答案向知识库成员发布，复测答案由发起人查看。</p>
    <div v-if="!queue.length" class="empty-state"><ClipboardCheck :size="18" />当前没有待审核答案</div>
    <div v-else class="review-queue">
      <button v-for="item in queue" :key="item.id" class="review-row" @click="emit('select', item)">
        <span class="review-row-main"><strong>{{ item.question }}</strong><small>{{ formatTime(item.created_at) }} · {{ item.mode }}<template v-if="item.is_retest"> · 个人复测</template></small></span>
        <span class="queue-open">查看答案 <ChevronDown :size="14" /></span>
      </button>
    </div>
  </section>
</template>

<style scoped>
.review-panel { display: grid; gap: 12px; padding: 26px 20px; align-content: start; }
.review-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.review-header h1,
.review-header h2 { margin: 3px 0 0; font-size: 20px; }
.review-intro { margin: 0; color: var(--muted); font-size: 11px; line-height: 1.7; }
.review-queue { margin-top: 6px; border-top: 1px solid #e2e6df; }
.review-row { display: flex; width: 100%; align-items: center; justify-content: space-between; gap: 16px; text-align: left; border: 0; border-bottom: 1px solid #e2e6df; background: transparent; padding: 15px 4px; color: #202d2a; }
.review-row:hover { background: #f3f7f2; }
.review-row-main { display: grid; min-width: 0; gap: 5px; }
.review-row-main strong { font-size: 13px; font-weight: 600; line-height: 1.5; overflow-wrap: anywhere; }
.review-row-main small { color: #56665d; font-size: 10px; }
.queue-open { flex: none; display: inline-flex; align-items: center; gap: 5px; color: #216c59; font-size: 11px; }
@media (max-width: 560px) {
  .review-row { align-items: flex-start; flex-direction: column; gap: 9px; }
}
</style>
