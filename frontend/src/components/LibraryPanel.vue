<script setup lang="ts">
import { computed, ref } from 'vue'
import { ChevronDown, CircleAlert, FileText, History, LoaderCircle, Pencil, Plus, RefreshCw, Search, Trash2, Upload, Users, X } from 'lucide-vue-next'
import { MAX_SNAPSHOT_DOCUMENTS } from '../api/client'
import { batchSelect, type SelectionScope } from '../features/documents/batchSelection'
import { canSelectPaper } from '../features/documents/paperSelection'
import { queueWaitTime } from '../features/runs/runProgress'
import type { Corpus, HistoryItem, PaperVersion, Role } from '../types/index'

// Document selection, filters and history live in the parent. This panel only
// renders the library and reports which document the user acted on.
const props = defineProps<{
  corpora: Corpus[]
  activeCorpus: Corpus | null | undefined
  isAdmin: boolean
  canEdit: boolean
  roleNames: Record<Role, string>
  folders: string[]
  readyPapers: PaperVersion[]
  visiblePapers: PaperVersion[]
  papers: PaperVersion[]
  loading: boolean
  busy: boolean
  clockNow: number
  history: HistoryItem[]
  historyCursor: string | undefined
  currentRunId: string | null
  statusNames: Record<string, string>
}>()

const selectedCorpusId = defineModel<string>('selectedCorpusId', {required: true})
const search = defineModel<string>('search', {required: true})
const folderFilter = defineModel<string>('folderFilter', {required: true})
const showVersions = defineModel<boolean>('showVersions', {required: true})
const selectedIds = defineModel<string[]>('selectedIds', {required: true})

const emit = defineEmits<{
  newCorpus: []
  renameCorpus: []
  openMembers: []
  refreshPapers: []
  clearSelection: []
  uploadModal: []
  editDocument: [paper: PaperVersion, kind: 'edit' | 'upload']
  retryDocument: [paper: PaperVersion]
  deleteDocument: [paper: PaperVersion]
  openRun: [id: string]
  loadMoreHistory: []
}>()

type ScopeOption = {key: string; label: string; scope: SelectionScope}
const batchScopeKey = ref(''), batchMessage = ref('')

const batchScopes = computed<ScopeOption[]>(() => {
  const folders = [...new Set(props.papers.map(p => p.folder).filter(Boolean))].sort()
  const tags = [...new Set(props.papers.flatMap(p => p.tags || []))].sort()
  const options: ScopeOption[] = []
  for (const folder of folders) options.push({key: `folder:${folder}`, label: `目录 · ${folder}`, scope: {kind: 'folder', value: folder}})
  for (const tag of tags) options.push({key: `tag:${tag}`, label: `标签 · #${tag}`, scope: {kind: 'tag', value: tag}})
  options.push({key: 'visible', label: '当前筛选结果', scope: {kind: 'visible', ids: props.visiblePapers.map(p => p.id)}})
  return options
})

function applyBatch(mode: 'add' | 'remove') {
  const option = batchScopes.value.find(item => item.key === batchScopeKey.value)
  if (!option) return
  const result = batchSelect(props.papers, option.scope, selectedIds.value, MAX_SNAPSHOT_DOCUMENTS, mode)
  selectedIds.value = result.ids
  batchMessage.value = mode === 'add'
    ? `已加入 ${result.changed} 份${result.omitted ? `，另有 ${result.omitted} 份因每次最多 ${MAX_SNAPSHOT_DOCUMENTS} 份未加入` : ''}。范围内可用 ${result.matched} 份。`
    : `已从选择中移除 ${result.changed} 份。范围内可用 ${result.matched} 份。`
}

// Dry-run the same pure function so the user sees the effect before committing it.
const batchPreview = computed(() => {
  const option = batchScopes.value.find(item => item.key === batchScopeKey.value)
  if (!option) return ''
  const result = batchSelect(props.papers, option.scope, selectedIds.value, MAX_SNAPSHOT_DOCUMENTS, 'add')
  return `该范围可用 ${result.matched} 份，还可加入 ${result.changed} 份${result.omitted ? `；另有 ${result.omitted} 份会超出每次 ${MAX_SNAPSHOT_DOCUMENTS} 份上限` : ''}。`
})
</script>

<template>
  <aside class="library-panel">
    <div class="panel-head"><div><span class="eyebrow">Library</span><h1>我的知识库</h1></div><button class="icon-button pale" title="创建知识库" @click="emit('newCorpus')"><Plus :size="17" /></button></div>
    <label class="select-wrap"><span class="sr-only">选择知识库</span><select v-model="selectedCorpusId"><option value="" disabled>选择知识库</option><option v-for="c in corpora" :key="c.id" :value="c.id">{{ c.name }}</option></select><ChevronDown :size="15" /></label>
    <div v-if="activeCorpus" class="library-tools"><span class="role-chip">{{ roleNames[activeCorpus.role] }}</span><button v-if="isAdmin" class="icon-button" title="重命名知识库" @click="emit('renameCorpus')"><Pencil :size="14" /></button><button v-if="isAdmin" class="text-button" @click="emit('openMembers')"><Users :size="13" />成员</button><button class="icon-button" title="刷新文档" @click="emit('refreshPapers')"><RefreshCw :size="14" /></button></div>
    <label class="search-field"><Search :size="14" /><input v-model="search" placeholder="搜索标题、文件名或标签" aria-label="搜索文档" /></label>
    <div class="filter-row"><select v-model="folderFilter" aria-label="按目录筛选"><option value="">全部目录</option><option v-for="folder in folders" :key="folder">{{ folder }}</option></select><label><input v-model="showVersions" type="checkbox" />历史版本</label></div>
    <div class="batch-selection"><select v-model="batchScopeKey" aria-label="批量选择范围"><option value="">选择范围…</option><option v-for="option in batchScopes" :key="option.key" :value="option.key">{{ option.label }}</option></select><button class="text-button" type="button" :disabled="!batchScopeKey || busy" @click="applyBatch('add')">加入选择</button><button class="text-button" type="button" :disabled="!batchScopeKey || busy" @click="applyBatch('remove')">从选择中移除</button><small v-if="batchPreview">{{ batchPreview }}</small><small v-if="batchMessage" role="status">{{ batchMessage }}</small></div>
    <div class="library-divider"><span>文档版本</span><span>{{ readyPapers.length }} 可用</span></div>
    <div v-if="readyPapers.length > MAX_SNAPSHOT_DOCUMENTS" class="document-selection-note">
      <p class="form-note">当前有 {{ readyPapers.length }} 份可用文档，每次问答最多选择 {{ MAX_SNAPSHOT_DOCUMENTS }} 份；清空选择后可用搜索筛选并重新选择。</p>
      <button v-if="selectedIds.length" class="text-button" type="button" @click="emit('clearSelection')"><X :size="12" />清空已选</button>
    </div>
    <div v-if="loading" class="empty-state"><LoaderCircle class="spin" :size="18" />载入材料</div>
    <div v-else-if="!visiblePapers.length" class="empty-state"><FileText :size="18" /><span>{{ papers.length ? '没有匹配的文档' : '还没有文档' }}</span></div>
    <div v-else class="paper-list">
      <article v-for="p in visiblePapers" :key="p.id" class="document-card" :class="{selected: selectedIds.includes(p.id)}">
        <label class="document-row"><input v-model="selectedIds" type="checkbox" :value="p.id" :disabled="!canSelectPaper(p, selectedIds, MAX_SNAPSHOT_DOCUMENTS)" /><FileText :size="16" /><span class="paper-copy"><strong :title="p.title">{{ p.title }}</strong><small>{{ p.format.toUpperCase() }} · {{ p.page_count ? `${p.page_count} 页` : '按章节' }} · {{ (p.byte_size / 1024).toFixed(0) }} KB</small></span><span class="status" :class="{'status-green': p.status === 'ready' && p.is_active, 'status-red': p.status === 'failed'}">{{ p.status === 'ready' && !p.is_active ? '已停用' : p.status === 'uploaded' ? `排队 ${queueWaitTime(p.created_at, clockNow)}` : statusNames[p.status] }}</span></label>
        <div v-if="p.folder || p.tags.length" class="document-tags"><span v-if="p.folder">{{ p.folder }}</span><span v-for="tag in p.tags" :key="tag">#{{ tag }}</span></div>
        <p v-if="p.error" class="document-error">{{ p.error }}</p>
        <div v-if="canEdit" class="document-actions"><button title="编辑标题、目录和标签" @click="emit('editDocument', p, 'edit')"><Pencil :size="12" />编辑</button><button v-if="p.is_active" @click="emit('editDocument', p, 'upload')"><Upload :size="12" />更新</button><button v-if="p.status === 'failed'" @click="emit('retryDocument', p)">重试</button><button title="移出文档，保留历史引用" @click="emit('deleteDocument', p)"><Trash2 :size="12" />移除</button></div>
      </article>
    </div>
    <button v-if="canEdit" class="upload-button" :disabled="busy" @click="emit('uploadModal')"><Upload :size="16" />上传文档</button>
    <div class="scope-note"><CircleAlert :size="14" /><span>仅使用当前勾选、已启用的版本。支持 PDF、DOCX、Markdown、TXT、CSV/TSV、JSON/JSONL、HTML 和 XLSX。</span></div>
    <div v-if="history.length" class="history-section"><div class="library-divider"><span><History :size="12" />我的问答记录</span><span>{{ history.length }}</span></div><button v-for="item in history" :key="item.id" class="history-item" :class="{active: currentRunId === item.id}" :title="item.question" @click="emit('openRun', item.id)"><span>{{ item.question }}</span><small>{{ statusNames[item.status] }}</small></button><button v-if="historyCursor" class="text-button history-more" @click="emit('loadMoreHistory')">加载更多</button></div>
  </aside>
</template>

<style scoped>
.history-more { margin: 6px auto 0; display: block; }
.batch-selection { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: 8px 0 4px; }
.batch-selection select { flex: 1 1 120px; min-width: 0; }
.batch-selection small { flex: 1 1 100%; color: var(--muted); font-size: 10px; line-height: 1.5; }
</style>
