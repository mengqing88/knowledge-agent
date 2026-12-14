<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { BookOpen, CircleAlert, ClipboardCheck, LoaderCircle, LogOut, Settings, Wrench, X } from 'lucide-vue-next'
import { api, ApiError, cancelPendingRequests, MAX_SNAPSHOT_DOCUMENTS, snapshotLimitMessage } from './api/client'
import ConversationPanel from './components/ConversationPanel.vue'
import EvidencePanel from './components/EvidencePanel.vue'
import LibraryPanel from './components/LibraryPanel.vue'
import LoginForm from './components/LoginForm.vue'
import ModalLayer from './components/ModalLayer.vue'
import ReviewQueuePanel from './components/ReviewQueuePanel.vue'
import SetupGuideCard from './components/SetupGuideCard.vue'
import { createPaperListLoader } from './features/documents/paperList'
import { initialPaperSelection, updatePaperSelection } from './features/documents/paperSelection'
import { recoverDocumentEdit } from './features/documents/documentEditRecovery'
import { recoverDocumentRemoval } from './features/documents/documentRemovalRecovery'
import { recoverDocumentRetry } from './features/documents/documentRetryRecovery'
import { recoverCorpusRename } from './features/corpora/corpusRenameRecovery'
import { refreshAfterUpload } from './features/documents/uploadRecovery'
import { createUploadSubmitter } from './features/documents/uploadSubmission'
import { reconcileCorpusAccess, reconcileMemberMutation } from './features/members/memberRecovery'
import { createRunSubmitter } from './features/runs/runSubmission'
import { isActiveRun, mergeEvents, runProgress, runTiming } from './features/runs/runProgress'
import { watchRun } from './features/runs/runStream'
import { loadRunView, reviewRunAnswer } from './features/runs/runView'
import type { RunView } from './features/runs/runView'
import type { ConnectionState } from './features/runs/runStream'
import {isAborted, isSessionExpiredStatus, nextAuthUsername, PASSWORD_MISMATCH_MESSAGE, passwordsMatch, SESSION_EXPIRED_MESSAGE} from './features/auth/authFlow'
import {canEdit as canEditCorpus, canReviewAnswers as canReviewAnswersCorpus, isAdmin as isAdminCorpus} from './features/corpora/permissions'
import {createViewRouter, parseView, resolveView, VIEW_LABELS, WORKBENCH_VIEWS, type WorkbenchView} from './features/navigation/workbenchRoute'
import {needsSetupGuide, setupGuide} from './features/setup/setupGuide'
import {answerNames, connectionNames, describeDegradations, feedbackNames, roleNames, statusNames} from './features/ui/labels'
import type { BatchQuestionResult, Corpus, PaperVersion, Run, RunEvent, Snapshot, Evidence, User, Member, Role, Trace, HistoryItem, Health, HealthReady } from './types/index'

const user = ref<User | null>(null), booting = ref(true), busy = ref(false), loading = ref(false)
const error = ref(''), notice = ref(''), username = ref('admin'), password = ref('')
const authMode = ref<'login' | 'register'>('login'), passwordConfirmation = ref('')
const health = ref<Health | null>(null), readiness = ref<HealthReady | null>(null)
const guideDismissed = ref(false), guideBusy = ref(false)
const guideItems = computed(() => setupGuide(readiness.value, health.value))
const showSetupGuide = computed(() => isAdmin.value && !guideDismissed.value && needsSetupGuide(guideItems.value))
const corpora = ref<Corpus[]>([]), selectedCorpusId = ref('')
const papers = ref<PaperVersion[]>([]), selectedIds = ref<string[]>([]), history = ref<HistoryItem[]>([])
const snapshot = ref<Snapshot | null>(null), run = ref<Run | null>(null), events = ref<RunEvent[]>([])
const question = ref(''), followup = ref(''), evidence = ref<Evidence | null>(null), trace = ref<Trace | null>(null)
const mode = ref('full_agent'), search = ref(''), folderFilter = ref(''), showVersions = ref(false)
const modal = ref<'corpus' | 'rename-corpus' | 'upload' | 'edit' | 'members' | 'delete' | 'evaluation' | 'answer-impacts' | 'evolution' | 'service-metrics' | 'code-repair' | 'retention' | 'personal-model' | 'review-batches' | null>(null)
const corpusName = ref(''), documentTitle = ref(''), documentFolder = ref(''), documentTags = ref('')
const targetDocument = ref<PaperVersion | null>(null), uploadFile = ref<File | null>(null)
const members = ref<Member[]>([]), memberName = ref(''), memberPassword = ref(''), memberRole = ref<Role>('reader')
const feedback = ref('')
const feedbackCategory = ref('unclear'), feedbackKey = ref(crypto.randomUUID())
const savedFeedback = ref<Array<{id: string; text: string; category: string; clarification?: string}>>([])
const answerReviewQueue = ref<Run[]>([]), answerReviewReason = ref('')
let stopWatching: (() => void) | null = null, documentTimer: number | undefined, clockTimer: number | undefined
let context = 0, stream = 0, paperListPollingPausedForCorpus = ''
const runSubmitter = createRunSubmitter(api, () => window.sessionStorage)
const uploadSubmitter = createUploadSubmitter(api, () => window.sessionStorage)
const uploadListRetryNotice = '上传已受理，但列表暂未刷新；页面会自动重试。'
const connection = ref<ConnectionState>('closed'), clockNow = ref(Date.now()), cancellingId = ref<string | null>(null)
const activeCorpus = computed(() => corpora.value.find(c => c.id === selectedCorpusId.value))
const canEdit = computed(() => canEditCorpus(activeCorpus.value))
const isAdmin = computed(() => isAdminCorpus(activeCorpus.value))
const canReviewAnswers = computed(() => canReviewAnswersCorpus(activeCorpus.value))
// 资料、问答、审核是三个独立视图：地址栏记住当前位置，浏览器返回可用，刷新后仍在原处。
const workspaceView = ref<WorkbenchView>(parseView(window.location.search))
const viewOptions = WORKBENCH_VIEWS.map(key => ({key, label: VIEW_LABELS[key]}))
const viewRouter = createViewRouter(next => applyView(next), window.location, window.history)
function applyView(next: WorkbenchView) {
  const allowed = resolveView(next, canReviewAnswers.value)
  workspaceView.value = allowed
  if (allowed !== next) {
    notice.value = '当前角色无权查看审核队列，已返回资料库。'
    viewRouter.go(allowed, true)
    return
  }
  if (allowed === 'review') void loadAnswerReviewQueue()
}
function goToView(next: WorkbenchView) {viewRouter.go(resolveView(next, canReviewAnswers.value))}
// 扩展能力与知识库主流程分开：未配置时不在导航里露出入口。
const codeRepairAvailable = computed(() => Boolean(health.value?.code_repair))
const degradationText = computed(() => describeDegradations(run.value?.degradations || []))
const stoppedByBudget = computed(() => run.value?.answer?.stop_reason === 'budget_exhausted')
function closeNav(event: Event) {
  const details = (event.currentTarget as HTMLElement | null)?.closest('details')
  details?.removeAttribute('open')
}
const readyPapers = computed(() => papers.value.filter(p => p.status === 'ready' && p.is_active))
const scopeLimitMessage = computed(() => snapshotLimitMessage(selectedIds.value.length))
const folders = computed(() => [...new Set(papers.value.map(p => p.folder).filter(Boolean))])
const visiblePapers = computed(() => papers.value.filter(p => (!folderFilter.value || p.folder === folderFilter.value) && `${p.title} ${p.filename} ${p.tags.join(' ')}`.toLowerCase().includes(search.value.toLowerCase())))
const isRunning = computed(() => ['queued', 'running'].includes(run.value?.status || ''))
const hasQueuedPapers = computed(() => papers.value.some(paper => paper.status === 'uploaded'))
const progress = computed(() => run.value ? runProgress(run.value, events.value) : null)
const timing = computed(() => run.value ? runTiming(run.value, events.value, clockNow.value) : null)
const storageKey = () => `kb:${user.value?.id}:${selectedCorpusId.value}:run`
function clearSessionState() {
  cancelPendingRequests(); disconnect(); context++; paperListLoader.cancel()
  resetBatch()
  paperListPollingPausedForCorpus = ''
  user.value = null; corpora.value = []; selectedCorpusId.value = ''
  papers.value = []; selectedIds.value = []; history.value = []
  snapshot.value = null; run.value = null; events.value = []; evidence.value = null; trace.value = null
  question.value = ''; followup.value = ''; search.value = ''; folderFilter.value = ''; showVersions.value = false
  members.value = []; memberName.value = ''; memberPassword.value = ''; memberRole.value = 'reader'
  answerReviewQueue.value = []; answerReviewReason.value = ''; feedback.value = ''; feedbackCategory.value = 'unclear'
  feedbackKey.value = crypto.randomUUID(); savedFeedback.value = []; corpusName.value = ''
  documentTitle.value = ''; documentFolder.value = ''; documentTags.value = ''
  modal.value = null; targetDocument.value = null; uploadFile.value = null
  workspaceView.value = 'library'; viewRouter.go('library', true)
  notice.value = ''; loading.value = false; cancellingId.value = null; switchAuthMode('login')
}
function showError(e: unknown) {
  if (isAborted(e)) return
  error.value = e instanceof Error ? e.message : '操作失败'
  if (isSessionExpiredStatus(apiStatus(e))) {
    clearSessionState()
    error.value = SESSION_EXPIRED_MESSAGE
  }
}
function apiStatus(error: unknown) {
  if (error instanceof ApiError) return error.status
  if (typeof error === 'object' && error !== null && 'status' in error &&
      typeof error.status === 'number') return error.status
}
async function action(fn: () => Promise<void>) {if (busy.value) return; busy.value = true; error.value = ''; notice.value = ''; try {await fn()} catch (e) {showError(e)} finally {busy.value = false} }
async function loadReadiness() {
  guideBusy.value = true
  try {readiness.value = await api.healthReady()}
  catch {readiness.value = null}
  finally {guideBusy.value = false}
}
function disconnect() {stream++; stopWatching?.(); stopWatching = null; connection.value = 'closed'}
async function loadCorpora() {
  const g = context, accountId = user.value?.id, items = await api.corpora()
  if (g !== context || user.value?.id !== accountId) return
  corpora.value = items
  if (!corpora.value.some(c => c.id === selectedCorpusId.value)) selectedCorpusId.value = corpora.value[0]?.id || ''
}
const paperListLoader = createPaperListLoader(api.papers)
function applyPaperList(items: PaperVersion[], initial = false) {
  const previous = new Set(papers.value.filter(paper => paper.is_active && paper.status === 'ready').map(paper => paper.id))
  selectedIds.value = initial
    ? initialPaperSelection(items, MAX_SNAPSHOT_DOCUMENTS).ids
    : updatePaperSelection(selectedIds.value, items, previous, MAX_SNAPSHOT_DOCUMENTS)
  papers.value = items
}
async function refreshPapers(initial = false) {
  const id = selectedCorpusId.value, g = context, includeHistory = showVersions.value; if (!id) return
  let refreshed: PaperVersion[] | undefined
  await paperListLoader.load(id, includeHistory,
    () => g === context && id === selectedCorpusId.value && includeHistory === showVersions.value,
    items => {
      applyPaperList(items, initial)
      refreshed = items
      if (paperListPollingPausedForCorpus === id) paperListPollingPausedForCorpus = ''
      if (notice.value === uploadListRetryNotice) notice.value = '上传已受理，文档列表已刷新。'
    })
  return refreshed
}
const historyCursor = ref<string | undefined>(undefined)
async function refreshHistory() {const id = selectedCorpusId.value, g = context; if (!id) return; const page = await api.history(id); if (g === context) {history.value = page.items; historyCursor.value = page.next}}
async function loadMoreHistory() {
  const id = selectedCorpusId.value, g = context
  if (!id || !historyCursor.value) return
  const page = await api.history(id, historyCursor.value)
  if (g === context) {history.value = [...history.value, ...page.items]; historyCursor.value = page.next}
}
async function chooseCorpus() {
  paperListLoader.cancel()
  resetBatch()
  if (notice.value === uploadListRetryNotice) notice.value = ''
  const g = ++context; disconnect(); run.value = null; snapshot.value = null; events.value = []; trace.value = null; evidence.value = null
  papers.value = []; selectedIds.value = []; history.value = []; folderFilter.value = ''; search.value = ''; modal.value = null; error.value = ''; loading.value = true
  if (!selectedCorpusId.value) {loading.value = false; return}
  try {
    await Promise.all([refreshPapers(true), refreshHistory()]); if (g !== context) return
    const saved = localStorage.getItem(storageKey()); if (saved) await openRun(saved)
  } catch (e) {if (g === context) showError(e)} finally {if (g === context) loading.value = false}
}
async function login() {await action(async () => {user.value = await api.login(username.value, password.value); password.value = ''; await loadCorpora(); health.value = await api.health(); void loadReadiness()})}
async function register() {
  if (!passwordsMatch(password.value, passwordConfirmation.value)) {error.value = PASSWORD_MISMATCH_MESSAGE; return}
  await action(async () => {user.value = await api.register(username.value, password.value); password.value = ''; passwordConfirmation.value = ''; await loadCorpora(); health.value = await api.health()})
}
async function submitAuth() {if (authMode.value === 'register') await register(); else await login()}
function switchAuthMode(mode: 'login' | 'register') {authMode.value = mode; error.value = ''; password.value = ''; passwordConfirmation.value = ''; username.value = nextAuthUsername(mode, username.value)}
async function logout() {await action(async () => {await api.logout(); clearSessionState()})}
async function createCorpus() {await action(async () => {const created = await api.createCorpus(corpusName.value.trim()); await loadCorpora(); selectedCorpusId.value = created.id; corpusName.value = ''; modal.value = null})}
function openCorpusRename() {if (!activeCorpus.value || !isAdmin.value) return; corpusName.value = activeCorpus.value.name; modal.value = 'rename-corpus'}
async function renameCorpus() {await action(async () => {
  const corpus = activeCorpus.value, corpusId = selectedCorpusId.value, g = context
  const name = corpusName.value.trim()
  const currentCorpus = () => g === context && corpusId === selectedCorpusId.value
  const currentDialog = () => currentCorpus() && modal.value === 'rename-corpus'
  if (!corpus || !isAdmin.value || !name) return
  try {
    const updated = await api.renameCorpus(corpusId, name)
    if (!currentCorpus()) return
    corpora.value = corpora.value.map(item => item.id === updated.id ? {...item, name: updated.name} : item)
  } catch (error) {
    if (!currentCorpus()) return
    const status = apiStatus(error)
    if (status && status >= 400 && status < 500 && status !== 408 && status !== 499) {
      if (currentDialog()) throw error
      return
    }
    const result = await recoverCorpusRename(api.corpora,
      currentCorpus,
      corpusId, name, items => {corpora.value = items})
    if (result === 'stale') return
    if (result !== 'recovered') {
      if (currentDialog()) throw error
      return
    }
  }
  if (!currentDialog()) return
  corpusName.value = ''; modal.value = null; notice.value = '知识库名称已保存。'
})}
function editModal(paper: PaperVersion, kind: 'edit' | 'upload') {targetDocument.value = paper; documentTitle.value = paper.title; documentFolder.value = paper.folder; documentTags.value = paper.tags.join(', '); uploadFile.value = null; modal.value = kind}
function uploadModal() {targetDocument.value = null; documentTitle.value = ''; documentFolder.value = ''; documentTags.value = ''; uploadFile.value = null; modal.value = 'upload'}
function pickFile(e: Event) {uploadFile.value = (e.target as HTMLInputElement).files?.[0] || null; if (!documentTitle.value && uploadFile.value) documentTitle.value = uploadFile.value.name.replace(/\.[^.]+$/, '')}
async function saveDocument() {await action(async () => {
  const corpusId = selectedCorpusId.value, g = context
  if (modal.value === 'upload') {
    const updatingPaperId = targetDocument.value?.paper_id
    const ownerId = user.value?.id, file = uploadFile.value
    if (!ownerId || !file) throw new Error('请选择文件')
    const isCurrent = () => g === context && corpusId === selectedCorpusId.value
    const fields = {title: documentTitle.value, folder: documentFolder.value, tags: documentTags.value,
      paper_id: updatingPaperId}
    const uploaded = await uploadSubmitter.submit({ownerId, corpusId, file, fields}, isCurrent)
    if (!uploaded || !isCurrent()) return
    if (modal.value === 'upload' && uploadFile.value === file) {
      modal.value = null
      uploadFile.value = null
    }
    if (updatingPaperId) {
      notice.value = '新版本上传已受理，正在刷新文档列表。'
      try {
        const items = await refreshPapers()
        if (!isCurrent()) return
        notice.value = !items ? '新版本上传已受理，请刷新文档列表查看状态。'
          : items.some(item => item.paper_id === updatingPaperId) ? '新版本上传已受理。'
          : '原文档已移出知识库，上传版本不会用于新的问答。'
      } catch (error) {
        if (!isCurrent()) return
        if (isSessionExpiredStatus(apiStatus(error))) showError(error)
        else notice.value = '新版本上传已受理，列表暂未刷新。请点击「刷新文档」查看状态。'
      }
      return
    }
    const result = await refreshAfterUpload(uploaded, isCurrent,
      paper => {
        papers.value = [paper, ...papers.value.filter(item => item.id !== paper.id)]
      }, refreshPapers, e => {
        if (e instanceof ApiError && e.status === 401) showError(e)
        else notice.value = uploadListRetryNotice
      })
    if (result === 'refreshed') notice.value = '上传已受理，文档正在处理。'
    return
  }
  if (targetDocument.value) {
    const paperId = targetDocument.value.paper_id
    const fields = {
      title: documentTitle.value.trim(),
      folder: documentFolder.value.trim(),
      tags: [...new Set(documentTags.value.split(',').map(tag => tag.trim()).filter(Boolean))],
    }
    try {
      await api.editDocument(paperId, fields.title, fields.folder, fields.tags)
      if (g !== context || corpusId !== selectedCorpusId.value) return
      papers.value = papers.value.map(paper => paper.paper_id === paperId ? {...paper, ...fields} : paper)
    } catch (error) {
      if (g !== context || corpusId !== selectedCorpusId.value) return
      if (error instanceof ApiError && error.status >= 400 && error.status < 500 &&
          error.status !== 408 && error.status !== 499) throw error
      const result = await recoverDocumentEdit(
        () => api.papers(corpusId, showVersions.value),
        () => g === context && corpusId === selectedCorpusId.value,
        {paper_id: paperId, ...fields},
        items => {papers.value = items},
      )
      if (result === 'stale') return
      if (result !== 'recovered') throw error
    }
    if (g !== context || corpusId !== selectedCorpusId.value) return
    modal.value = null; notice.value = '已保存。'
    return
  }
  if (g !== context || corpusId !== selectedCorpusId.value) return
  modal.value = null; await refreshPapers(); notice.value = '已保存。'
})}
async function removeDocument() {
  await action(async () => {
    const target = targetDocument.value
    if (!target) return
    const paperId = target.paper_id, corpusId = selectedCorpusId.value, g = context
    const includeHistory = showVersions.value
    const isCurrent = () => g === context && corpusId === selectedCorpusId.value && includeHistory === showVersions.value
    const dialogIsCurrent = () => isCurrent() && modal.value === 'delete' && targetDocument.value?.paper_id === paperId
    try {
      await api.deleteDocument(paperId)
      if (!isCurrent()) return
      applyPaperList(papers.value.filter(paper => paper.paper_id !== paperId))
    } catch (error) {
      if (!isCurrent()) return
      const status = apiStatus(error)
      if (status && status >= 400 && status < 500 && ![404, 408, 499].includes(status)) {
        if (dialogIsCurrent()) throw error
        return
      }
      const result = await recoverDocumentRemoval(
        () => api.papers(corpusId, includeHistory), isCurrent, paperId, items => applyPaperList(items))
      if (result === 'stale') return
      if (result !== 'removed') {
        if (dialogIsCurrent()) throw error
        return
      }
    }
    if (!dialogIsCurrent()) return
    targetDocument.value = null
    modal.value = null
    notice.value = '文档已移出知识库，未完成的入库任务已取消；历史引用仍保留。'
  })
}
async function retryDocument(paper: PaperVersion) {
  await action(async () => {
    const corpusId = selectedCorpusId.value, g = context, includeHistory = showVersions.value
    const isCurrent = () => g === context && corpusId === selectedCorpusId.value &&
      includeHistory === showVersions.value
    try {
      const retried = await api.retry(paper.id)
      if (!isCurrent()) return
      papers.value = papers.value.map(item => item.id === retried.id ? {...item, ...retried} : item)
      notice.value = '文档重试已受理，正在重新处理。'
      try {
        await refreshPapers()
      } catch (error) {
        if (!isCurrent()) return
        if (isSessionExpiredStatus(apiStatus(error))) showError(error)
      }
      if (!isCurrent()) return
    } catch (error) {
      if (!isCurrent()) return
      const status = apiStatus(error)
      if (status && status >= 400 && status < 500 && ![408, 409, 499].includes(status)) throw error
      const result = await recoverDocumentRetry(
        () => api.papers(corpusId, includeHistory),
        isCurrent,
        paper.id,
        items => applyPaperList(items),
      )
      if (result === 'stale') return
      if (result !== 'recovered') throw error
      notice.value = '文档重试已受理，文档状态已更新。'
    }
  })
}
function clearPaperSelection() {selectedIds.value = []}
async function openMembers() {await action(async () => {members.value = await api.members(selectedCorpusId.value); modal.value = 'members'})}
async function reconcileMembersAfterFailure(corpusId: string, generation: number,
  matches: (items: Member[]) => boolean) {
  return reconcileMemberMutation(() => api.members(corpusId),
    () => generation === context && corpusId === selectedCorpusId.value,
    matches, items => {members.value = items})
}
async function reconcileOwnCorpusAccess(corpusId: string, generation: number, role: Role | null) {
  return reconcileCorpusAccess(() => api.corpora(),
    () => generation === context && corpusId === selectedCorpusId.value,
    corpusId, role, items => {
      corpora.value = items
      modal.value = null
      if (role === null) selectedCorpusId.value = items[0]?.id || ''
    })
}
async function addMember() {await action(async () => {
  const corpusId = selectedCorpusId.value, generation = context
  const username = memberName.value, role = memberRole.value, password = memberPassword.value || undefined
  try {
    const created = await api.addMember(corpusId, username, role, password)
    if (generation !== context || corpusId !== selectedCorpusId.value) return
    members.value = [...members.value.filter(member => member.id !== created.id),
      {...created, is_owner: false}]
  } catch (error) {
    const recovered = await reconcileMembersAfterFailure(corpusId, generation,
      items => items.some(member => member.username === username && member.role === role))
    if (recovered === undefined) return
    if (!recovered) throw error
    memberName.value = ''; memberPassword.value = ''
    return
  }
  if (generation !== context || corpusId !== selectedCorpusId.value) return
  memberName.value = ''; memberPassword.value = ''
})}
async function setRole(m: Member, event: Event) {await action(async () => {
  const corpusId = selectedCorpusId.value, generation = context
  const role = (event.target as HTMLSelectElement).value as Role
  try {
    await api.setRole(corpusId, m.id, role)
    if (generation !== context || corpusId !== selectedCorpusId.value) return
    members.value = members.value.map(member => member.id === m.id ? {...member, role} : member)
  } catch (error) {
    let recovered: boolean | undefined
    try {
      recovered = await reconcileMembersAfterFailure(corpusId, generation,
        items => items.some(member => member.id === m.id && member.role === role))
    } catch (refreshError) {
      const status = apiStatus(refreshError)
      if (m.id !== user.value?.id || !status || ![403, 404].includes(status)) throw refreshError
      recovered = await reconcileOwnCorpusAccess(corpusId, generation, role)
    }
    if (recovered === undefined) return
    if (!recovered) throw error
    return
  }
})}
async function removeMember(m: Member) {await action(async () => {
  const corpusId = selectedCorpusId.value, generation = context
  try {
    await api.removeMember(corpusId, m.id)
    if (generation !== context || corpusId !== selectedCorpusId.value) return
    members.value = members.value.filter(member => member.id !== m.id)
  } catch (error) {
    let recovered: boolean | undefined
    try {
      recovered = await reconcileMembersAfterFailure(corpusId, generation,
        items => items.every(member => member.id !== m.id))
    } catch (refreshError) {
      const status = apiStatus(refreshError)
      if (m.id !== user.value?.id || !status || ![403, 404].includes(status)) throw refreshError
      recovered = await reconcileOwnCorpusAccess(corpusId, generation, null)
    }
    if (recovered === undefined) return
    if (!recovered) throw error
    return
  }
})}
async function startRun(text: string, parent?: string) {
  const ownerId = user.value?.id
  if (!ownerId || !text.trim() || busy.value || isRunning.value || (!parent && !selectedIds.value.length)) return
  const parentSnapshot = snapshot.value
  if (parent && !parentSnapshot) return
  const source = parent && parentSnapshot
    ? {parentId: parent, snapshot: parentSnapshot}
    : {versionIds: selectedIds.value.slice()}
  const g = context, generation = stream
  if (!parent) {
    // Ask the server how much of the retrieval budget this selection uses before enqueueing.
    const capacity = await api.snapshotCapacity(selectedCorpusId.value, selectedIds.value, mode.value)
    if (capacity.applies && !capacity.allowed) {
      const biggest = (capacity.contributors || []).slice(0, 3).map(item => item.label).join('；')
      error.value = `所选资料约 ${(capacity.characters || 0).toLocaleString()} 字符、`
        + `${(capacity.chunks || 0).toLocaleString()} 个片段，超过上限`
        + `${(capacity.max_characters || 0).toLocaleString()} 字符 / ${(capacity.max_chunks || 0).toLocaleString()} 片段。`
        + (biggest ? `占用较大：${biggest}。` : '') + '请取消勾选部分文档后重试。'
      return
    }
  }
  await action(async () => {
    const submitted = await runSubmitter.submit({
      ownerId,
      corpusId: selectedCorpusId.value,
      question: text.trim(),
      mode: mode.value,
      source,
    }, () => g === context && generation === stream)
    if (!submitted) return
    const {run: created, snapshot: snap} = submitted
    if (g !== context || generation !== stream) return
    snapshot.value = snap; run.value = created; evidence.value = null; events.value = []; trace.value = null
    question.value = ''; followup.value = ''; localStorage.setItem(storageKey(), created.id); connectEvents(created.id); await refreshHistory()
  })
}
// 多问题：一次提交多条独立问题，共用同一快照，每条各自成 run。
const multiMode = ref(false), batchQuestions = ref(''), batchResults = ref<BatchQuestionResult[]>([]), batchBusy = ref(false)
let batchPoll: number | undefined
let batchStatusRequest: AbortController | undefined
let pendingBatch: {signature: string; key: string} | undefined

function stopBatchPolling() {
  window.clearTimeout(batchPoll)
  batchStatusRequest?.abort()
  batchStatusRequest = undefined
}

function resetBatch() {
  stopBatchPolling()
  pendingBatch = undefined
  batchQuestions.value = ''; batchResults.value = []; batchBusy.value = false; multiMode.value = false
}

async function startBatch(text: string) {
  const ownerId = user.value?.id, corpusId = selectedCorpusId.value, g = context
  const versionIds = selectedIds.value.slice(), runMode = mode.value
  if (!ownerId || batchBusy.value || !versionIds.length || batchResults.value.some(item => item.run &&
      !item.unavailable && isActiveRun(item.run))) return
  const questions = text.split('\n').map(line => line.trim()).filter(Boolean)
  if (questions.length < 2) {error.value = '请至少输入两个问题，每行一个。'; return}
  if (questions.length > 10) {error.value = '一次最多提交十个问题。'; return}
  if (new Set(questions).size !== questions.length) {error.value = '问题不能重复。'; return}
  batchBusy.value = true; error.value = ''; notice.value = ''
  const active = () => g === context && selectedCorpusId.value === corpusId && user.value?.id === ownerId
  try {
    const signature = JSON.stringify([ownerId, corpusId, [...versionIds].sort(), questions, runMode])
    if (pendingBatch?.signature !== signature) {
      const capacity = await api.snapshotCapacity(corpusId, versionIds, runMode)
      if (!active()) return
      if (capacity.applies && !capacity.allowed) {
        error.value = `所选资料超过检索上限（${(capacity.max_characters || 0).toLocaleString()} 字符 / ${(capacity.max_chunks || 0).toLocaleString()} 片段），请取消部分文档后重试。`
        return
      }
      pendingBatch = {signature, key: crypto.randomUUID()}
    }
    const {key} = pendingBatch
    const snap = await api.snapshot(corpusId, versionIds, runMode, `${key}-snap`)
    if (!active()) return
    const body = await api.createRunBatch(snap.id, questions, key, runMode)
    if (!active()) return
    pendingBatch = undefined
    batchResults.value = body.results
    batchQuestions.value = ''
    const accepted = body.results.filter(item => item.run).length
    notice.value = accepted === questions.length
      ? `已提交 ${accepted} 个问题，空闲时并行处理。`
      : `已提交 ${accepted} 个问题，${questions.length - accepted} 个未提交。`
    watchBatch(snap.id)
    await refreshHistory()
  } catch (e) {
    if (active()) showError(e)
  } finally {
    if (active()) batchBusy.value = false
  }
}

function watchBatch(snapshotId: string) {
  stopBatchPolling()
  const request = new AbortController()
  batchStatusRequest = request
  function activeIds() {
    return batchResults.value.flatMap(item => item.run && !item.unavailable && isActiveRun(item.run) ? [item.run.id] : [])
  }
  function applyStatuses(ids: string[], latest: Awaited<ReturnType<typeof api.batchStatus>>) {
    const byId = new Map(latest.map(row => [row.id, row]))
    batchResults.value = batchResults.value.map(item => {
      if (!item.run || !ids.includes(item.run.id)) return item
      const fresh = byId.get(item.run.id)
      return fresh ? {...item, run: {...item.run, ...fresh}} : {...item, unavailable: true}
    })
  }
  async function poll() {
    const ids = activeIds()
    if (request.signal.aborted || !ids.length) return
    try {
      const latest = await api.batchStatus(snapshotId, ids, request.signal)
      if (request.signal.aborted) return
      applyStatuses(ids, latest)
    } catch (e) {
      if (request.signal.aborted) return
      const status = apiStatus(e)
      if (status === 401) {showError(e); return}
      if (status === 403 || status === 404) applyStatuses(ids, [])
    }
    if (activeIds().length) batchPoll = window.setTimeout(poll, 2000)
    else void refreshHistory().catch(e => {if (!request.signal.aborted) showError(e)})
  }
  void poll()
}
async function retryBatchFailed() {
  const failed = batchResults.value.filter(item => item.error).map(item => item.question)
  if (!failed.length) return
  if (failed.length === 1) {multiMode.value = false; question.value = failed[0]}
  else {multiMode.value = true; batchQuestions.value = failed.join('\n')}
  notice.value = '已把未提交的问题放回输入框，请确认材料后再次提交。'
}
async function openRun(id: string) {
  const g = context; disconnect(); const generation = stream
  const view = await loadRunView(id, api, () => g === context && generation === stream)
  if (view) applyRunView(view)
}
function applyRunView(view: RunView) {
  run.value = view.run; snapshot.value = view.snapshot; events.value = view.events; trace.value = null; evidence.value = null
  if (view.run.is_owner) {
    localStorage.setItem(storageKey(), view.run.id)
    if (isRunning.value) connectEvents(view.run.id)
  }
}
function connectEvents(id: string) {
  disconnect(); const generation = stream
  clockNow.value = Date.now()
  const active = () => generation === stream && run.value?.id === id
  stopWatching = watchRun({
    id, after: events.value.at(-1)?.seq || 0, readEvents: api.events, readRun: api.run,
    onEvents: items => {
      if (!active()) return
      events.value = mergeEvents(events.value, items)
      const attempt = Math.max(run.value!.attempt, ...items.map(item => item.attempt))
      if (items.some(item => item.kind === 'started' || item.kind === 'node_started')) run.value = {...run.value!, status: 'running', attempt}
    },
    onRun: item => {if (active()) run.value = item},
    onConnection: state => {if (active()) connection.value = state},
    onComplete: () => {if (active()) void refreshHistory().catch(showError)},
    onError: error => {
      if (!active()) return true
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {showError(error); return true}
      return false
    },
  })
}
async function cancelRun() {
  const id = run.value?.id, generation = stream
  if (!id || cancellingId.value) return
  cancellingId.value = id
  try {
    await action(async () => {
      const item = await api.cancel(id)
      if (generation !== stream || run.value?.id !== id) return
      run.value = item; disconnect(); await refreshHistory()
    })
  } finally {if (cancellingId.value === id) cancellingId.value = null}
}
async function replay() {await action(async () => {
  if (!run.value) return
  const id = run.value.id, generation = stream
  const item = await api.replay(id)
  if (generation !== stream || run.value?.id !== id) return
  run.value = item; events.value = []; trace.value = null; evidence.value = null
  localStorage.setItem(storageKey(), item.id); connectEvents(item.id); await refreshHistory()
})}
async function loadAnswerReviewQueue() {await action(async () => {answerReviewQueue.value = (await api.answerReviewQueue(selectedCorpusId.value)).items.map(item => item.run)})}
async function selectAnswerReview(item: Run) {await action(async () => {await openRun(item.id); goToView('question')})}
async function decideCurrentAnswer(decision: 'accept' | 'reject') {
  await action(async () => {
    if (!run.value?.answer) return
    const item = run.value, g = context, generation = stream, corpusId = selectedCorpusId.value
    const view = await reviewRunAnswer(item, decision, answerReviewReason.value.trim(), api,
      () => g === context && generation === stream && run.value?.id === item.id)
    if (view === undefined) return
    disconnect()
    if (view === null) {
      run.value = null; snapshot.value = null; events.value = []; trace.value = null; evidence.value = null
      if (localStorage.getItem(storageKey()) === item.id) localStorage.removeItem(storageKey())
      answerReviewQueue.value = answerReviewQueue.value.filter(candidate => candidate.id !== item.id)
      goToView('review')
    } else applyRunView(view)
    answerReviewReason.value = ''
    await refreshHistory()
    if (g !== context) return
    if (canReviewAnswers.value) {
      const queue = (await api.answerReviewQueue(corpusId)).items
      if (g !== context) return
      answerReviewQueue.value = queue.map(item => item.run)
    }
    notice.value = decision === 'accept' ? '答案已发布给知识库成员。' : '审核理由已保存，答案不会发布；发起人可按意见重跑。'
  })
}
async function loadTrace(event: Event) {if ((event.target as HTMLDetailsElement).open && run.value) {const id = run.value.id; try {const result = await api.trace(id); if (run.value?.id === id) trace.value = result} catch (e) {showError(e)}}}
async function sendFeedback() {await action(async () => {if (!run.value?.answer) return; const result = await api.feedback(run.value.answer.id, feedback.value, feedbackCategory.value, feedbackKey.value); feedback.value = ''; feedbackKey.value = crypto.randomUUID(); notice.value = result.clarification || result.message; savedFeedback.value = await api.reviews(run.value.answer.id)})}
async function confirmMemorySuggestion(index: number) {
  await action(async () => {
    if (!run.value?.answer) return
    const result = await api.confirmMemorySuggestion(run.value.answer.id, index, '用户确认该量词或术语可作为后续检索提示。')
    notice.value = `术语已保存为候选记忆（${result.id.slice(0, 8)}），请在记忆管理中确认后生效。`
  })
}
async function loadFeedback(event: Event) {if (!(event.target as HTMLDetailsElement).open || !run.value?.answer) return; const id = run.value.answer.id; try {const rows = await api.reviews(id); if (run.value?.answer?.id === id) savedFeedback.value = rows} catch (e) {showError(e)}}
watch([feedback, feedbackCategory], () => {feedbackKey.value = crypto.randomUUID()})
watch(() => run.value?.answer?.id, () => {savedFeedback.value = []; feedback.value = ''; feedbackCategory.value = 'unclear'; answerReviewReason.value = ''})
function downloadTemplate() {
  const item = {question_id: 'question-001', question: run.value?.question || '请填写人工确认的问题', snapshot_id: snapshot.value?.id || '请先创建一次问答以固定快照', category: ['cross_document'], human_reviewed: false, expected_action: 'supported', required_claims: [{key: 'fact-1', meaning: '人工填写应覆盖的要点', evidence: [{paper_version_id: '填写版本ID', pdf_page_number: null, section: '填写章节或PDF页码', quote: '逐字原文'}]}], forbidden_conclusions: [], absence_review_scope: null, baseline_lookup_seconds: null}
  const url = URL.createObjectURL(new Blob([JSON.stringify(item) + '\n'], {type: 'application/x-ndjson'})); const a = document.createElement('a'); a.href = url; a.download = 'questions.template.jsonl'; a.click(); URL.revokeObjectURL(url)
}
function selectEvidence(id: string) {evidence.value = run.value?.answer?.evidence.find(e => e.id === id) || null}
watch(selectedCorpusId, () => {if (user.value) void chooseCorpus()})
watch(showVersions, () => {void refreshPapers().catch(showError)})
onMounted(async () => {
  window.addEventListener('popstate', viewRouter.sync)
  try {user.value = await api.me(); await loadCorpora(); health.value = await api.health(); void loadReadiness()
    // The address bar always names the current view, so a reload and the back
    // button both land on the same place.
    if (!new URLSearchParams(window.location.search).has('view')) viewRouter.go(workspaceView.value, true)
    applyView(workspaceView.value)} catch (e) {if (!(e instanceof ApiError && e.status === 401)) showError(e)} finally {booting.value = false}
  documentTimer = window.setInterval(() => {
    const corpusId = selectedCorpusId.value
    if (!user.value || !corpusId || paperListPollingPausedForCorpus === corpusId ||
        paperListLoader.isPending()) return
    const awaitingUploadList = notice.value === uploadListRetryNotice
    const hasActiveDocuments = papers.value.some(paper => ['uploaded', 'parsing', 'indexing'].includes(paper.status))
    if (!awaitingUploadList && !hasActiveDocuments) return
    void refreshPapers().catch(error => {
      const status = apiStatus(error)
      if ([403, 404].includes(status || 0)) {
        paperListPollingPausedForCorpus = corpusId
        if (awaitingUploadList) notice.value = ''
      }
      if ([401, 403, 404].includes(status || 0)) {
        showError(error)
        return
      }
      if (awaitingUploadList || !status || [408, 429, 499].includes(status) || status >= 500) return
      showError(error)
    })
  }, 3000)
  clockTimer = window.setInterval(() => {if (isRunning.value || hasQueuedPapers.value) clockNow.value = Date.now()}, 1000)
})
onUnmounted(() => {disconnect(); context++; paperListLoader.cancel(); window.clearInterval(documentTimer); window.clearInterval(clockTimer); stopBatchPolling(); window.removeEventListener('popstate', viewRouter.sync)})
</script>

<template>
  <div v-if="booting" class="login-shell"><LoaderCircle class="spin" :size="24" /><p>正在连接知识库…</p></div>
  <div v-else-if="!user" class="login-shell">
    <LoginForm v-model:username="username" v-model:password="password"
               v-model:confirmation="passwordConfirmation" :mode="authMode" :busy="busy"
               :error="error" @submit="submitAuth" @switch="switchAuthMode" />
  </div>
  <div v-else class="app-shell">
    <header class="topbar">
      <div class="brand"><span class="brand-mark"><BookOpen :size="16" /></span><span>团队知识库</span><span class="brand-dot"></span><span class="brand-sub">有出处的团队答案</span></div>
      <nav class="view-switch" aria-label="工作台视图"><button v-for="item in viewOptions" :key="item.key" v-show="item.key !== 'review' || canReviewAnswers" type="button" :class="{active: workspaceView === item.key}" :aria-current="workspaceView === item.key ? 'page' : undefined" @click="goToView(item.key)">{{ item.label }}<small v-if="item.key === 'review' && answerReviewQueue.length">{{ answerReviewQueue.length }}</small></button></nav>
      <div class="top-actions"><button type="button" class="text-button" @click="modal = 'review-batches'">复测</button><span class="connection">{{ health?.diagnostic_mode ? '本地演示' : '本机服务' }}</span><span class="user-chip">{{ user.username }}</span><button class="icon-button" title="个人模型" aria-label="个人模型" @click="modal = 'personal-model'"><Settings :size="16" /></button><button v-if="isAdmin && guideDismissed && needsSetupGuide(guideItems)" class="icon-button" title="依赖检查" @click="guideDismissed = false"><CircleAlert :size="16" /></button><button v-if="canReviewAnswers" class="icon-button" title="待审核答案" @click="goToView('review')"><ClipboardCheck :size="16" /></button><details v-if="canReviewAnswers" class="nav-menu"><summary title="扩展能力"><Wrench :size="13" />扩展</summary><div class="nav-menu-list"><button type="button" @click="modal = 'evaluation'; closeNav($event)">固定问题集评测</button><button v-if="canEdit" type="button" @click="modal = 'answer-impacts'; closeNav($event)">受变更影响的答案</button><button v-if="canEdit" type="button" @click="modal = 'evolution'; closeNav($event)">制度演进工作台</button><button v-if="isAdmin" type="button" @click="modal = 'service-metrics'; closeNav($event)">服务指标</button><button v-if="isAdmin" type="button" @click="modal = 'retention'; closeNav($event)">清理旧记录</button><button v-if="codeRepairAvailable" type="button" @click="modal = 'code-repair'; closeNav($event)">隔离代码修复</button><p v-else class="nav-menu-note">代码修复属于扩展能力，需管理员在服务端配置仓库根目录后开放。</p></div></details><button class="icon-button" title="退出登录" @click="logout"><LogOut :size="16" /></button></div>
    </header>
    <div v-if="health?.diagnostic_mode" class="demo-notice">当前使用 SQLite 本地演示，异步任务由 {{ health.execution === 'celery' ? 'Celery' : '数据库 worker' }} 执行。PostgreSQL / Milvus 的实际联调仍需启动 Docker。</div>
    <div v-if="error" class="global-message error-banner" role="alert"><CircleAlert :size="16" /><span>{{ error }}</span><button class="icon-button" title="关闭错误" @click="error = ''"><X :size="15" /></button></div>
    <div v-if="notice" class="global-message notice" role="status">{{ notice }}<button class="icon-button" title="关闭提示" @click="notice = ''"><X :size="15" /></button></div>
    <main class="workspace" :class="{'has-evidence': !!evidence, 'view-library': workspaceView === 'library', 'view-question': workspaceView === 'question', 'view-review': workspaceView === 'review'}">
      <SetupGuideCard v-if="showSetupGuide" :items="guideItems" :busy="guideBusy"
                      @close="guideDismissed = true" @refresh="loadReadiness" />
      <LibraryPanel
        v-show="workspaceView === 'library'"
        v-model:selectedCorpusId="selectedCorpusId" v-model:search="search"
        v-model:folderFilter="folderFilter" v-model:showVersions="showVersions"
        v-model:selectedIds="selectedIds"
        :corpora="corpora" :active-corpus="activeCorpus" :is-admin="isAdmin" :can-edit="canEdit"
        :role-names="roleNames" :folders="folders" :ready-papers="readyPapers"
        :visible-papers="visiblePapers" :papers="papers" :loading="loading" :busy="busy"
        :clock-now="clockNow" :history="history" :history-cursor="historyCursor"
        :current-run-id="run?.id ?? null" :status-names="statusNames"
        @new-corpus="modal = 'corpus'" @rename-corpus="openCorpusRename" @open-members="openMembers"
        @refresh-papers="refreshPapers().catch(showError)" @clear-selection="clearPaperSelection"
        @upload-modal="uploadModal" @edit-document="editModal" @retry-document="retryDocument"
        @delete-document="targetDocument = $event; modal = 'delete'"
        @open-run="openRun($event).catch(showError)"
        @load-more-history="loadMoreHistory().catch(showError)"
      />
      <ConversationPanel
        v-show="workspaceView === 'question'"
        v-model:question="question" v-model:followup="followup" v-model:mode="mode"
        v-model:feedback="feedback" v-model:feedbackCategory="feedbackCategory"
        v-model:answerReviewReason="answerReviewReason"
        :snapshot="snapshot" :run="run" :is-running="isRunning" :cancelling-id="cancellingId"
        :busy="busy" :progress="progress" :timing="timing" :connection="connection"
        :trace="trace" :saved-feedback="savedFeedback" :degradation-text="degradationText"
        :stopped-by-budget="stoppedByBudget" :can-review-answers="canReviewAnswers"
        :selected-count="selectedIds.length" :scope-limit-message="scopeLimitMessage"
        :status-names="statusNames" :answer-names="answerNames"
        :connection-names="connectionNames" :feedback-names="feedbackNames"
        v-model:batchQuestions="batchQuestions" v-model:multiMode="multiMode"
        :batch-results="batchResults" :batch-busy="batchBusy"
        @cancel="cancelRun" @replay="replay" @decide="decideCurrentAnswer"
        @select-evidence="selectEvidence" @send-feedback="sendFeedback"
        @load-feedback="loadFeedback" @load-trace="loadTrace" @confirm-memory-suggestion="confirmMemorySuggestion"
        @start-question="startRun(question)" @start-followup="startRun(followup, run?.id)"
        @start-batch="startBatch(batchQuestions)" @retry-batch="retryBatchFailed"
        @open-batch-run="openRun($event).catch(showError)"
      />
      <EvidencePanel v-show="workspaceView === 'question'" :evidence="evidence" @close="evidence = null" />
      <ReviewQueuePanel v-if="workspaceView === 'review'" :queue="answerReviewQueue" @select="selectAnswerReview" @close="goToView('library')" />
    </main>
    <ModalLayer
      v-model:modal="modal" v-model:corpusName="corpusName"
      v-model:documentTitle="documentTitle" v-model:documentFolder="documentFolder"
      v-model:documentTags="documentTags" v-model:memberName="memberName"
      v-model:memberPassword="memberPassword" v-model:memberRole="memberRole"
      :corpus-id="selectedCorpusId" :owner-id="user.id" :target-document="targetDocument" :members="members"
      :busy="busy" :error="error"
      @create-corpus="createCorpus" @rename-corpus="renameCorpus" @save-document="saveDocument"
      @pick-file="pickFile" @remove-document="removeDocument" @set-role="setRole"
      @remove-member="removeMember" @add-member="addMember"
      @evolution-changed="refreshPapers().catch(showError)" @download-template="downloadTemplate" @select-answer-review="selectAnswerReview"
      @session-expired="showError"
    />
  </div>
</template>

<style scoped>
.nav-menu { position: relative; }
.nav-menu > summary { list-style: none; cursor: pointer; display: inline-flex; align-items: center; gap: 4px; padding: 5px 9px; border: 1px solid var(--line); border-radius: 6px; font-size: 11px; color: var(--muted); }
.view-switch { display: inline-flex; align-items: center; gap: 2px; padding: 2px; border: 1px solid var(--line); border-radius: 7px; background: var(--paper); }
.view-switch button { display: inline-flex; align-items: center; gap: 5px; padding: 5px 11px; border: 0; border-radius: 5px; background: transparent; color: var(--muted); font-size: 12px; cursor: pointer; }
.view-switch button:hover { background: var(--mint); color: var(--ink); }
.view-switch button.active { background: var(--mint); color: var(--green-deep); font-weight: 600; }
.view-switch small { padding: 1px 5px; border-radius: 4px; background: var(--amber-bg); color: var(--amber); font-size: 10px; }
@media (max-width: 760px) {
  .view-switch button { padding: 5px 7px; font-size: 11px; }
}
.nav-menu > summary::-webkit-details-marker { display: none; }
.nav-menu[open] > summary { color: var(--ink); }
.nav-menu-list { position: absolute; right: 0; top: calc(100% + 6px); z-index: 30; min-width: 200px; padding: 6px; display: grid; gap: 2px; background: var(--paper); border: 1px solid var(--line); border-radius: 8px; box-shadow: 0 10px 26px rgba(20, 32, 24, .12); }
.nav-menu-list button { text-align: left; padding: 8px 10px; border: 0; border-radius: 6px; background: none; color: var(--ink); font: inherit; font-size: 12px; cursor: pointer; }
.nav-menu-list button:hover, .nav-menu-list button:focus-visible { background: #eef1ec; }
.nav-menu-note { margin: 4px 8px 2px; color: var(--muted); font-size: 11px; line-height: 1.55; }
</style>
