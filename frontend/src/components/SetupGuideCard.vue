<script setup lang="ts">
import { CircleAlert, Info, LoaderCircle, RefreshCw, X } from 'lucide-vue-next'
import type { GuideItem } from '../features/setup/setupGuide'

defineProps<{items: GuideItem[]; busy: boolean}>()
const emit = defineEmits<{close: []; refresh: []}>()

function iconFor(state: string) {
  return state === 'info' ? Info : CircleAlert
}
</script>

<template>
  <section class="setup-guide" aria-labelledby="setup-guide-title">
    <header class="guide-head">
      <div>
        <span class="eyebrow">Setup Guide</span>
        <h2 id="setup-guide-title">先补齐这些依赖，再开始提问</h2>
      </div>
      <div class="guide-actions">
        <button class="text-button" :disabled="busy" @click="emit('refresh')">
          <LoaderCircle v-if="busy" class="spin" :size="13" /><RefreshCw v-else :size="13" />重新检查
        </button>
        <button class="icon-button" title="隐藏本次引导" @click="emit('close')"><X :size="15" /></button>
      </div>
    </header>
    <p class="guide-intro">下面只列服务端实测未通过的项，按上到下处理；每一条都写明下一步命令或配置项。</p>
    <ol class="guide-list">
      <li v-for="item in items" :key="item.key" class="guide-item" :class="`guide-${item.state}`">
        <component :is="iconFor(item.state)" :size="15" />
        <div>
          <strong>{{ item.label }}</strong>
          <p>{{ item.detail }}</p>
          <small>下一步：{{ item.next }}</small>
        </div>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.setup-guide {
  grid-column: 1 / -1;
  max-width: 620px;
  width: 100%;
  margin: 14px auto 0;
  padding: 16px 18px;
  border: 1px solid #d7c6a4;
  border-radius: 8px;
  background: #fffaf0;
  color: var(--ink);
}
.guide-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.guide-head h2 { margin: 3px 0 0; font-size: 17px; }
.guide-actions { display: flex; align-items: center; gap: 6px; }
.guide-intro { margin: 8px 0 12px; font-size: 11px; line-height: 1.6; color: var(--muted); }
.guide-list { display: grid; gap: 8px; margin: 0; padding: 0; list-style: none; counter-reset: guide; }
.guide-item { display: flex; align-items: flex-start; gap: 9px; padding: 9px 11px; border: 1px solid var(--line); border-radius: 6px; background: var(--paper); }
.guide-item > svg { flex: none; margin-top: 2px; }
.guide-item strong { font-size: 12px; }
.guide-item p, .guide-item small { margin: 3px 0 0; font-size: 11px; line-height: 1.55; }
.guide-item small { color: var(--muted); overflow-wrap: anywhere; }
.guide-blocked > svg { color: #a4473d; }
.guide-degraded > svg { color: #765a29; }
.guide-info > svg { color: var(--green-deep); }
@media (max-width: 720px) {
  .setup-guide { margin-top: 10px; padding: 13px; }
}
</style>
