<script setup lang="ts">
import { onMounted, onUnmounted, watch } from 'vue'
import { X } from 'lucide-vue-next'
import EvolutionPanel from './EvolutionPanel.vue'
import AnswerImpactPanel from './AnswerImpactPanel.vue'
import CodeRepairPanel from './CodeRepairPanel.vue'
import ServiceMetricsPanel from './ServiceMetricsPanel.vue'
import RetentionPanel from './RetentionPanel.vue'
import PersonalModelPanel from './PersonalModelPanel.vue'
import ReviewBatchesPanel from './ReviewBatchesPanel.vue'
import type { Member, PaperVersion, Role } from '../types/index'

type ModalKind = 'corpus' | 'rename-corpus' | 'upload' | 'edit' | 'members' | 'delete' |
  'evaluation' | 'answer-impacts' | 'evolution' | 'service-metrics' | 'code-repair' | 'retention' | 'personal-model' | 'review-batches' | null

// The parent owns every mutation and its recovery logic. This layer only owns
// which dialog is open and forwards the form submissions.
defineProps<{
  corpusId: string
  ownerId: string
  targetDocument: PaperVersion | null
  members: Member[]
  busy: boolean
  error: string
}>()

const modal = defineModel<ModalKind>('modal', {required: true})
const corpusName = defineModel<string>('corpusName', {required: true})
const documentTitle = defineModel<string>('documentTitle', {required: true})
const documentFolder = defineModel<string>('documentFolder', {required: true})
const documentTags = defineModel<string>('documentTags', {required: true})
const memberName = defineModel<string>('memberName', {required: true})
const memberPassword = defineModel<string>('memberPassword', {required: true})
const memberRole = defineModel<Role>('memberRole', {required: true})

const emit = defineEmits<{
  createCorpus: []
  renameCorpus: []
  saveDocument: []
  pickFile: [event: Event]
  removeDocument: []
  setRole: [member: Member, event: Event]
  removeMember: [member: Member]
  addMember: []
  evolutionChanged: []
  downloadTemplate: []
  sessionExpired: [error: unknown]
}>()

// Escape must work even when focus sits outside the overlay (a native select
// or a mouse-driven flow can leave it on the opener or on body). A document
// listener covers both, and the opener gets focus back when the dialog closes.
let lastTrigger: HTMLElement | null = null
function onDocumentKeydown(event: KeyboardEvent) {
  if (modal.value !== null && event.key === 'Escape') {
    event.preventDefault()
    modal.value = null
  }
}
function restoreFocus() {
  const opener = lastTrigger
  lastTrigger = null
  // The opener can be hidden again by the time the dialog closes (the extension
  // menu collapses itself on click), so fall back to its <summary>, then to a
  // stable control in the top bar. Verify focus actually moved before stopping.
  const candidates: Array<Element | null | undefined> = [
    opener, opener?.closest('details')?.querySelector('summary'),
    document.querySelector('details.nav-menu > summary'),
    document.querySelector('.topbar button'),
  ]
  for (const element of candidates) {
    if (!(element instanceof HTMLElement) || !document.contains(element)) continue
    const style = getComputedStyle(element)
    if (style.display === 'none' || style.visibility === 'hidden') continue
    element.focus()
    if (document.activeElement === element) return
  }
}
watch(modal, (next, previous) => {
  if (previous === null && next !== null) {
    lastTrigger = document.activeElement instanceof HTMLElement ? document.activeElement : null
  }
}, {flush: 'pre'})
watch(modal, (next, previous) => {
  if (previous !== null && next === null) restoreFocus()
}, {flush: 'post'})
onMounted(() => document.addEventListener('keydown', onDocumentKeydown))
onUnmounted(() => document.removeEventListener('keydown', onDocumentKeydown))
</script>

<template>
  <div v-if="modal" class="modal-overlay" @click.self="modal = null"><section class="modal-card" :class="{'modal-card-wide': modal === 'evolution' || modal === 'code-repair' || modal === 'answer-impacts' || modal === 'retention', 'service-metrics-card': modal === 'service-metrics'}" role="dialog" aria-modal="true" :aria-labelledby="modal === 'code-repair' ? 'code-repair-title' : modal === 'answer-impacts' ? 'answer-impact-title' : modal === 'service-metrics' ? 'service-metrics-title' : modal === 'retention' ? 'retention-title' : 'modal-title'"><button v-if="modal !== 'code-repair' && modal !== 'answer-impacts' && modal !== 'service-metrics' && modal !== 'retention'" class="icon-button modal-close" title="关闭" @click="modal = null"><X :size="18" /></button>
    <template v-if="modal === 'corpus'"><span class="eyebrow">New Library</span><h2 id="modal-title">创建知识�?</h2><form class="stack-form" @submit.prevent="emit('createCorpus')"><label>名称<input v-model="corpusName" required maxlength="160" autofocus placeholder="例如：团队技术文�?" /></label><button class="small-button" :disabled="busy || !corpusName.trim()">创建</button></form></template>
    <template v-else-if="modal === 'rename-corpus'"><span class="eyebrow">Library</span><h2 id="modal-title">重命名知识库</h2><form class="stack-form" @submit.prevent="emit('renameCorpus')"><label>名称<input v-model="corpusName" required maxlength="160" autofocus /></label><button class="small-button" :disabled="busy || !corpusName.trim()">保存名称</button></form></template>
    <template v-else-if="modal === 'upload' || modal === 'edit'"><span class="eyebrow">Document</span><h2 id="modal-title">{{ modal === 'edit' ? '编辑文档信息' : targetDocument ? '上传新版�?' : '上传文档' }}</h2><form class="stack-form" @submit.prevent="emit('saveDocument')"><label v-if="modal === 'upload'">文件<input type="file" accept=".pdf,.docx,.md,.markdown,.txt,.csv,.tsv,.json,.jsonl,.html,.htm,.xlsx" required @change="emit('pickFile', $event)" /></label><label>标题<input v-model="documentTitle" required maxlength="500" /></label><label>目录<input v-model="documentFolder" maxlength="160" placeholder="例如：新人上�? / 操作流程" /></label><label>标签<input v-model="documentTags" placeholder="以英文逗号分隔，例如：权限, 入职" /></label><p v-if="targetDocument && modal === 'upload'" class="form-note">新版本解析与索引成功后替换旧版；历史答案保留原引用�?</p><button class="small-button" :disabled="busy">{{ busy ? '保存中�?' : '保存文档' }}</button></form></template>
    <template v-else-if="modal === 'delete'"><h2 id="modal-title">移出文档</h2><p>将“{{ targetDocument?.title }}”移出当前知识库，停止用于新的问答，并取消尚未完成的入库任务。历史答案及原文引用仍保留�?</p><button class="small-button danger-button" :disabled="busy" @click="emit('removeDocument')">确认移出</button></template>
    <template v-else-if="modal === 'members'"><span class="eyebrow">Members</span><h2 id="modal-title">共享与成员权�?</h2><div class="members-list"><div v-for="m in members" :key="m.id" class="member-row"><span>{{ m.username }}<small v-if="m.is_owner">创建�?</small></span><select :value="m.role" :disabled="m.is_owner || busy" aria-label="成员角色" @change="emit('setRole', m, $event)"><option value="admin">管理�?</option><option value="editor">编辑�?</option><option value="reader">阅读�?</option></select><button class="icon-button" :disabled="m.is_owner || busy" title="移除成员" @click="emit('removeMember', m)"><X :size="14" /></button></div></div><p class="form-note">管理员可共享；编辑者可维护文档；阅读者可查看和问答。权限按知识库生效�?</p><form class="stack-form" @submit.prevent="emit('addMember')"><label>成员账号<input v-model="memberName" required pattern="[A-Za-z0-9_.\-]+" placeholder="已有账号或新账号" /></label><label>新账号密�?<input v-model="memberPassword" type="password" autocomplete="new-password" minlength="8" placeholder="已有账号留空；新账号至少 8 �?" /></label><label>角色<select v-model="memberRole"><option value="reader">阅读�?</option><option value="editor">编辑�?</option><option value="admin">管理�?</option></select></label><button class="small-button" :disabled="busy">添加成员</button></form></template>
    <template v-else-if="modal === 'evaluation'"><span class="eyebrow">Evaluation</span><h2 id="modal-title">固定问题集评�?</h2><p>可选择单轮 RAG、完�? Agent 等配置，使用同一快照和题集逐题交错对照。正式评测仍需独立人工标注问题及原文依据�?</p><p class="form-note">下载模板后补全依据。评测脚本支持单独的 Agent 审核与评分；它不代表独立人审或正式业务准确率，也不替代答案发布审批�?</p><button class="small-button" @click="emit('downloadTemplate')">下载问题标注模板</button></template>
    <EvolutionPanel v-else-if="modal === 'evolution'" :key="corpusId" :corpus-id="corpusId" @changed="emit('evolutionChanged')" />
    <template v-else-if="modal === 'answer-impacts'"><AnswerImpactPanel :corpus-id="corpusId" @close="modal = null" /></template>
    <template v-else-if="modal === 'service-metrics'"><ServiceMetricsPanel :corpus-id="corpusId" @close="modal = null" /></template>
    <template v-else-if="modal === 'code-repair'"><CodeRepairPanel @close="modal = null" /></template>
    <template v-else-if="modal === 'retention'"><RetentionPanel :corpus-id="corpusId" @close="modal = null" /></template>
    <PersonalModelPanel v-else-if="modal === 'personal-model'" @session-expired="emit('sessionExpired', $event)" />
    <ReviewBatchesPanel v-else-if="modal === 'review-batches'" :corpus-id="corpusId" :owner-id="ownerId" />
    <p v-if="error" class="form-error" role="alert">{{ error }}</p>
  </section></div>
</template>

<style scoped>
:global(.modal-card.service-metrics-card) { max-width: 860px; }
:global(.modal-card:has(.review-batches)) { max-width: 930px; }
</style>
