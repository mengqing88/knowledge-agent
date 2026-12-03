<script setup lang="ts">
import { BookOpen, FileText } from 'lucide-vue-next'
import type { Evidence } from '../types/index'

// The parent owns which evidence is open; this component only renders it and asks to close.
const props = defineProps<{evidence: Evidence | null}>()
const emit = defineEmits<{close: []}>()
</script>

<template>
  <aside class="evidence-panel">
    <div class="panel-head"><div><span class="eyebrow">Source Evidence</span><h2>回到原文</h2></div></div>
    <div v-if="!props.evidence" class="evidence-empty">
      <div class="evidence-placeholder"><BookOpen :size="22" /><span>选择答案里的引用</span><small>查看原文摘录、文档版本和具体位置。</small></div>
      <div class="evidence-principles">
        <div><strong>版本明确</strong><span>新版本就绪后自动停用旧版。</span></div>
        <div><strong>权限一致</strong><span>检索与引用遵循知识库成员权限。</span></div>
        <div><strong>缺口可见</strong><span>依据不足时保留未知，不补造结论。</span></div>
      </div>
    </div>
    <div v-else class="evidence-detail">
      <button class="back-button" @click="emit('close')">← 返回</button>
      <div class="source-label"><FileText :size="16" /><span>{{ props.evidence.title }}</span></div>
      <div class="page-badge">{{ props.evidence.location_label }}</div>
      <blockquote>{{ props.evidence.quote }}</blockquote>
      <dl>
        <div><dt>{{ props.evidence.location_kind === 'mcp_observation' ? '工具调用' : '文档版本' }}</dt><dd>{{ props.evidence.paper_version_id.slice(0, 12) }}…</dd></div>
        <div><dt>来源块</dt><dd>{{ props.evidence.block_id.slice(0, 12) }}…</dd></div>
        <div><dt>原文位置</dt><dd>字符 {{ props.evidence.char_start }}–{{ props.evidence.char_end }}</dd></div>
      </dl>
      <a class="open-pdf" :href="props.evidence.file_url" target="_blank" rel="noopener"><BookOpen :size="15" />{{ props.evidence.location_kind === 'pdf_page' ? '在 PDF 中打开' : props.evidence.location_kind === 'mcp_observation' ? '查看保存的工具观察' : '下载原文核对' }}</a>
      <small class="evidence-note">{{ props.evidence.location_kind === 'pdf_page' ? '支持跳页，暂未提供文本高亮。' : props.evidence.location_kind === 'mcp_observation' ? '这是当时保存的外部观察，未写入正式知识库；记录相关性不等于证明根因。' : '非 PDF 文件按章节、工作表、行号或字段路径定位，不虚构页码。' }}</small>
    </div>
  </aside>
</template>
