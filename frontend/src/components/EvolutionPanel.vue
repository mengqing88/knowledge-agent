<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { ArrowRight, RefreshCw } from 'lucide-vue-next'
import { api } from '../api/client'
import type { Dispatch, Draft, Finding, Publication, Reading, Strategy, Workspace } from '../types/evolution'
import PolicyCheck from './PolicyCheck.vue'
import { statusNames } from '../features/ui/labels'

const props = defineProps<{corpusId:string}>()
const emit = defineEmits<{changed:[]}>()
const tabs = ['版本与问答', '证据依赖', '发布预演', '自主巡检', '智能调度']
const labels:Record<string,string> = {
  observed:'首次观测', upload:'上传生效', rollback:'回滚', publish:'审批发布', reindex:'重新索引',
  draft:'未预演', review:'待审批', published:'已发布', rejected:'已驳回', changed:'结论变化', verify:'待核对',
  conflict:'存在冲突', same:'规则一致', gap:'覆盖缺口', resolved:'已有一致依据', local:'仅本地核对',
  fast:'快速路径', full:'完整 Agent', missing:'缺少依据', supported:'有依据', clarify:'需澄清', cache:'复用已审核答案'
}
const tab = ref(0), data = ref<Workspace>(), busy = ref(false), error = ref(''), message = ref('')
const day = ref(''), known = ref(''), question = ref(''), reading = ref<Reading>()
const paper = ref(''), file = ref<File>(), effective = ref(''), target = ref(''), graphFilter = ref('')
const note = ref(''), clause = ref(''), calls = ref(8), plan = ref<Dispatch>()
const compare = ref(''), strategy = ref<Strategy>()
const audit = computed(() => data.value?.audit)
const edges = computed(() => (data.value?.edges ?? []).filter(e => !graphFilter.value || e.paper_id === graphFilter.value))
const title = (id:string) => data.value?.documents.find(d => d.paper_id === id)?.title || id.slice(0,8)
const fmt = (iso:string) => new Date(iso).toLocaleString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'})
const send = <T,>(path = '', body?:unknown) => api.evolution<T>(props.corpusId,path,body)
const confirmReady = computed(() => note.value.trim().length >= 3 && !busy.value)
function choose(id:string) { target.value = id; note.value = ''; clause.value = '' }
function action(fn:()=>Promise<void>) {
  if (busy.value) return
  busy.value = true; error.value = message.value = ''
  return fn().catch(e => {error.value = e.message || '操作失败，请刷新'}).finally(() => {busy.value = false})
}
async function load() {
  const next = await send<Workspace>()
  data.value = next
  day.value ||= next.today; effective.value ||= next.today
  if (!next.documents.some(d => d.paper_id === paper.value)) paper.value = next.documents[0]?.paper_id || ''
  choose(''); plan.value = undefined; strategy.value = undefined
}
onMounted(() => action(load))
watch([question, day, known, calls, compare], () => {reading.value = undefined; plan.value = undefined})
watch(tab, () => {choose(''); message.value = error.value = ''})
function history() {
  return action(async () => {
    const body = {day:day.value, known_at:known.value || new Date().toISOString(), question:question.value}
    reading.value = await send<Reading>('/history',body)
  })
}
function upload() {
  const selected = file.value
  if (!selected) return
  return action(async () => {
    await api.upload(props.corpusId,selected,{paper_id:paper.value,title:title(paper.value),
      folder:'',tags:'',draft_effective_on:effective.value},crypto.randomUUID())
    file.value = undefined
    await load()
    message.value = '草案已提交。索引完成后刷新即可预演，线上资料未改变。'
  })
}
function change(path:string, body:unknown, notice:string, refresh=false) {
  return action(async () => {
    await send(path,body)
    await load()
    message.value = notice
    if (refresh) emit('changed')
  })
}
function decide(d:Draft, outcome:'publish'|'reject') {
  return change('/drafts/'+d.id+'/decide',{action:outcome, fingerprint:d.fingerprint, note:note.value},
    outcome === 'publish' ? '新版本已生效，已安排巡检。' : '已驳回草案，当前版本保持不变。',true)
}
function undo(event:Publication) {
  return change('/events/'+event.id+'/rollback',{note:note.value},'已恢复上一版本，历史发布记录已保留。',true)
}
function resolve(f:Finding) {
  return change('/audits/'+audit.value!.id+'/resolve',{issue:f.id, clause_id:clause.value, note:note.value},
    '已记录裁决和原文。此操作不会修改制度或已发布答案。')
}
function schedule(execute=false) {
  return action(async () => {
    const q = question.value, limit = calls.value, route = compare.value
    const next = await send<Dispatch>('/route',{question:q,calls:limit,compare:route || null,
      execute, plan_id:execute ? plan.value?.plan_id : null})
    if (q===question.value && limit===calls.value && route===compare.value) plan.value=next
  })
}
function replay(decision?:string) {
  return action(async () => {
    if (decision) await send('/strategy',{action:decision,note:note.value,fingerprint:strategy.value?.fingerprint})
    strategy.value = await send<Strategy>('/strategy')
    note.value=''; plan.value=undefined
  })
}
</script>

<template>
  <section class="lab">
    <header><div><span class="eyebrow">KNOWLEDGE · 版本管理</span><h2 id="modal-title">制度演进工作台</h2></div>
      <button type="button" :disabled="busy" @click="action(load)"><RefreshCw :size="13"/>刷新</button></header>
    <nav><button v-for="(name,i) in tabs" :key="name" :class="{selected:tab===i}" :aria-pressed="tab===i"
      :disabled="busy" @click="tab=i">{{ name }}</button></nav>
    <p v-if="error" role="alert" class="warning">{{ error }}</p>
    <p v-else-if="message || busy" role="status" class="notice">{{ busy ? '正在处理…' : message }}</p>
    <template v-if="data">
      <template v-if="tab===0">
        <h3>查当时适用的规定</h3>
        <form class="bar" @submit.prevent="history">
          <label>业务发生日<input v-model="day" required type="date"></label>
          <label>系统获知时间（北京时间）<select v-model="known"><option value="">截至现在</option>
            <option v-for="e in data.events" :key="e.id" :value="e.recorded_at">{{ fmt(e.recorded_at) }} · {{ labels[e.action] }} · {{ e.version_id.slice(0,6) }}</option>
          </select></label>
          <label class="grow">问题<input v-model.trim="question" required minlength="2" maxlength="1000" placeholder="实习生的住宿上限是多少元？"></label>
          <button class="primary" :disabled="busy">查询历史</button>
        </form>
        <small>按指定日期查费用上限与保留期限，其他问题提供原文线索。首次观测之前的状态未知。</small>
        <article v-if="reading" class="insight">
          <small>{{ reading.day }} · 以 {{ fmt(reading.known_at) }} 前的记录为准 · {{ reading.manifest.length }} 份资料</small>
          <h3>{{ reading.answer.message }}</h3>
          <blockquote v-for="s in [...reading.answer.evidence,...(reading.answer.excerpts || [])]" :key="s.clause_id || s.block_id">
            {{ s.quote }}<small>{{ s.title }} · 第 {{ s.page }} 页</small></blockquote>
        </article>
        <h3>版本时间线</h3>
        <small v-if="!data.events.length">暂无发布记录。资料入库或升级后从首次观测开始记录。</small>
        <article v-for="e in data.events" :key="e.id" class="event">
          <div class="line"><b>{{ title(e.paper_id) }} · {{ labels[e.action] }}</b>
            <button v-if="data.admin && e.can_rollback" @click="choose(e.id)">回滚到上一版</button></div>
          <small>{{ e.action==='observed' ? '首次观测日' : '生效日' }} {{ e.effective_on }}　记录于 {{ fmt(e.recorded_at) }}　版本 {{ e.version_id.slice(0,8) }}</small>
          <p v-if="e.note">{{ e.note }}</p>
          <div v-if="target===e.id" class="bar">
            <input v-model="note" maxlength="1000" placeholder="说明回滚原因，至少三个字" aria-label="回滚原因">
            <button :disabled="!confirmReady" @click="undo(e)">确认恢复 {{ e.previous_id?.slice(0,8) }}</button>
          </div>
        </article>
      </template>
      <template v-else-if="tab===1">
        <div class="line"><h3>文档 → 原文 → 论点 → 已发布答案</h3><select v-model="graphFilter" aria-label="按文档筛选">
          <option value="">全部文档</option><option v-for="d in data.documents" :key="d.id" :value="d.paper_id">{{ d.title }}</option></select></div>
        <small>{{ edges.length }} 条支持关系，关联 {{ new Set(edges.map(e=>e.answer_id)).size }} 份答案。只显示已发布的共享引用。</small>
        <article v-for="(e,i) in edges" :key="i" class="chain">
          <div><b>{{ e.title }}</b><small>{{ e.current?'当前版':'历史版' }} · {{ e.version_id.slice(0,8) }}</small></div>
          <ArrowRight :size="16"/><div>{{ e.quote }}<small>第 {{ e.page }} 页 · {{ e.block_id.slice(0,8) }}</small></div>
          <ArrowRight :size="16"/><div>{{ e.claim }}<small>论点 {{ e.claim_id.slice(0,8) }}</small></div>
          <ArrowRight :size="16"/><div><b>{{ e.question }}</b><small>答案 {{ e.answer_id.slice(0,8) }}</small></div>
        </article>
      </template>
      <template v-else-if="tab===2">
        <h3>在独立版本中试算</h3>
        <form v-if="data.documents.length" class="bar" @submit.prevent="upload">
          <label>替换文档<select v-model="paper" required><option v-for="d in data.documents" :key="d.id" :value="d.paper_id">{{ d.title }}</option></select></label>
          <label>生效日<input v-model="effective" type="date" required></label>
          <label class="grow">草案文件<input :key="data.drafts.length" type="file" required @change="file=($event.target as HTMLInputElement).files?.[0]"></label>
          <button class="primary" :disabled="busy || !file">上传草案</button>
        </form>
        <small v-else>请先在资料库上传并启用一份文档。</small>
        <small>只在管理员批准后切换。预演采用本地条款对照，不调用聊天模型。未明确覆盖的问答需要人工核对。</small>
        <article v-for="d in data.drafts" :key="d.id">
          <div class="line"><b>{{ d.title }} · {{ d.filename }}</b><span class="pill">{{ d.status==='ready' ? labels[d.state] : statusNames[d.status] }}</span></div>
          <small>生效日 {{ d.effective_on }} · {{ d.version_id.slice(0,8) }}　{{ d.decision.note || d.error }}</small>
          <template v-if="d.fingerprint">
            <PolicyCheck v-if="d.report.ci" :report="d.report.ci"/>
            <b>已发布答案的回归检查</b>
            <div class="stats"><div v-for="(n,key) in {扫描:d.report.scanned,变化:d.report.counts.changed||0,冲突:d.report.counts.conflict||0,待核对:d.report.counts.verify||0,规则一致:d.report.counts.same||0}" :key="key"><small>{{ key }}</small><strong>{{ n }}</strong></div></div>
            <details v-for="c in d.report.changes" :key="c.answer_id"><summary>{{ labels[c.status] }} · {{ c.question }}</summary>
              <p>现行规则 {{ c.before.message }} → 草案 {{ c.after.message }}</p>
              <small v-if="c.previous.length">已发布论点 · {{ c.previous.join(' / ') }}</small>
              <blockquote v-for="s in c.after.evidence" :key="s.clause_id">{{ s.quote }} · {{ s.title }} 第 {{ s.page }} 页</blockquote>
            </details>
            <details v-if="d.report.findings.length"><summary>候选制度巡检 · {{ d.report.findings.length }} 项</summary>
              <p v-for="f in d.report.findings" :key="f.id">{{ labels[f.kind] }} · {{ f.label }} · {{ f.steps.at(-1) }}</p>
            </details>
          </template>
          <div class="bar" v-if="d.status==='ready' && ['draft','review'].includes(d.state)">
            <button :disabled="busy" @click="change('/drafts/'+d.id+'/preview',{},'预演已完成，线上版本未改变。')">{{ d.fingerprint ? '重新预演':'运行预演' }}</button>
            <button v-if="data.admin && d.fingerprint" @click="choose(d.id)">审核草案</button>
          </div>
          <div v-if="target===d.id" class="bar">
            <input v-model="note" maxlength="1000" class="grow" aria-label="审批说明" placeholder="填写审批依据，至少三个字">
            <button :disabled="!confirmReady" @click="decide(d,'reject')">驳回</button>
            <button class="primary" :disabled="!confirmReady || d.effective_on>data.today || d.report.ci?.status==='blocked'" @click="decide(d,'publish')">批准并发布</button>
          </div>
        </article>
      </template>
      <template v-else-if="tab===3">
        <div class="line"><h3>制度覆盖与争议</h3><button class="primary" :disabled="busy" @click="change('/inspect',{},'巡检完成')">立即巡检</button></div>
        <small>资料发布后由空闲 Worker 自动检查，规则对照不调用外部模型。覆盖缺口仅代表未找到明确标准。</small>
        <template v-if="audit">
          <PolicyCheck v-if="audit.report.ci" :report="audit.report.ci"/>
          <p v-if="audit.stale" class="warning">制度或日期已变更，重新巡检后才能裁决。</p>
          <div class="stats"><div><small>原文规则</small><strong>{{ audit.report.rules }}</strong></div><div><small>同条件冲突</small><strong>{{ audit.report.findings.filter(f=>f.kind==='conflict').length }}</strong></div><div><small>自动检查题</small><strong>{{ audit.report.probes.length }}</strong></div></div>
          <article v-for="f in audit.report.findings" :key="f.id">
            <div class="line"><b>{{ f.label }}</b><span class="pill">{{ labels[f.kind] }}</span></div>
            <p v-for="step in f.steps" :key="step">{{ step }}</p>
            <blockquote v-for="s in f.evidence" :key="s.clause_id">{{ s.title }} · 第 {{ s.page }} 页　{{ s.quote }}
              <b v-if="audit.decisions[f.id]?.clause_id===s.clause_id"> · 已采纳</b></blockquote>
            <p v-if="audit.decisions[f.id]">裁决依据 · {{ audit.decisions[f.id].note }}</p>
            <template v-else-if="f.kind==='conflict' && data.admin && !audit.stale">
              <button @click="choose(f.id)">人工裁决</button>
              <div v-if="target===f.id" class="bar">
                <select v-model="clause" aria-label="采纳条款"><option value="">选择适用条款</option>
                  <option v-for="s in f.evidence.filter(x=>f.eligible.includes(x.clause_id))" :key="s.clause_id" :value="s.clause_id">{{ s.title }} · {{ s.quote }}</option></select>
                <input v-model="note" aria-label="裁决说明" placeholder="裁决依据，至少三个字"><button :disabled="!confirmReady || !clause" @click="resolve(f)">记录裁决</button>
              </div>
            </template>
          </article>
          <article v-for="(link,i) in audit.report.stale_quotes" :key="i"><b>原引文未在新版定位 · {{ link.question }}</b>
            <blockquote>{{ link.quote }} · {{ link.title }}</blockquote></article>
          <details><summary>展开自动检查题与未解问题</summary>
            <p v-for="p in audit.report.probes" :key="p.question">{{ p.question }} · <template v-if="p.previous && p.previous!==p.answer">{{ p.previous }} → </template>{{ p.answer }}</p>
            <p v-for="u in audit.report.unanswered" :key="u.question">依据不足 {{ u.count }} 次 · {{ u.question }}</p>
          </details>
        </template>
      </template>
      <template v-else>
        <h3>评估本次提问的调用预算</h3>
        <form class="bar" @submit.prevent="schedule(false)">
          <label class="grow">当前知识库问题<input v-model.trim="question" required minlength="2" maxlength="1000" placeholder="请输入要核对的问题"></label>
          <label>模型调用上限<input v-model.number="calls" type="number" min="1" max="20" required></label>
          <label>路径<select v-model="compare"><option value="">自动选择</option><option value="fast">对照 · 快速</option><option value="full">对照 · 完整</option></select></label>
          <button class="primary" :disabled="busy">评估路径</button>
        </form>
        <small>先在本地评估。只有确认提交后，才会使用当前知识库资料创建模型任务，结果须人工审核。</small>
        <article v-if="plan" class="insight">
          <h3>{{ labels[plan.route] }} · 最多 {{ plan.calls }} 次模型调用</h3>
          <p>本地核对 · {{ plan.local.message }}</p>
          <div class="bar" v-if="plan.clarification">
            <button v-for="choice in plan.clarification.choices" :key="choice.label" @click="question=choice.question">{{ choice.label }}</button>
          </div>
          <template v-if="plan.cached">
            <strong>{{ plan.cached.text }}</strong>
            <blockquote>{{ plan.cached.source.quote }} · {{ plan.cached.source.title }} 第 {{ plan.cached.source.page }} 页</blockquote>
            <small>{{ plan.cached.hit?'命中缓存':'从审核记录载入' }} · 原问题「{{ plan.cached.question }}」</small>
          </template>
          <small v-if="plan.strategy_active && !compare">已启用优先完整核验策略</small>
          <p>参考本人的 {{ plan.history }} 条同题记录。{{ plan.busy?'队列繁忙。':'' }}{{ plan.risk?'发现冲突或需要澄清。':'' }}{{ plan.prior_issue?'同题曾失败或缺少依据。':'' }}</p>
          <small v-if="plan.run_id">任务 {{ plan.run_id }} · {{ statusNames[plan.status || 'queued'] }}</small>
          <button v-else-if="['fast','full'].includes(plan.route)" :disabled="busy" @click="schedule(true)">确认提交审核任务</button>
          <small v-else-if="plan.route==='local'">未提交模型任务。可调整预算或稍后重新评估。</small>
        </article>
        <div class="line"><h3>调度策略复盘</h3><button :disabled="busy" @click="replay()">回放历史对照</button></div>
        <small>最近 200 条终态记录中，按同一用户、问题、快照与配置配对。以审核通过且有证据支持为成功。仅回放已有结果，不新增模型调用。</small>
        <article v-if="strategy">
          <b>{{ strategy.strategy }} · {{ strategy.active?'已启用':strategy.recommendation }}</b>
          <div class="stats">
            <div v-for="(n,key) in {同题配对:strategy.matched,快速通过:strategy.base,完整通过:strategy.candidate,改善:strategy.wins,退步:strategy.losses}" :key="key"><small>{{ key }}</small><strong>{{ n }}</strong></div>
          </div>
          <small>快速路径异常 · 运行失败 {{ strategy.reasons.failed||0 }} · 审核驳回 {{ strategy.reasons.rejected||0 }} · 依据不足 {{ strategy.reasons.insufficient||0 }}</small>
          <small v-if="strategy.note">最近决定 · {{ strategy.note }}</small>
          <div v-if="data.admin && (strategy.enabled || strategy.eligible)" class="bar">
            <input class="grow" v-model="note" aria-label="策略审核理由" placeholder="填写策略调整依据，至少三个字" maxlength="1000">
            <button :disabled="!confirmReady" @click="replay(strategy.enabled?'rollback':'activate')">{{ strategy.enabled?'回滚策略':'批准优先完整核验' }}</button>
          </div>
        </article>
      </template>
    </template>
  </section>
</template>

<style scoped>
.lab { display:grid; gap:14px; color:var(--ink); font-size:13px; overflow-wrap:anywhere; }
.lab > * { min-width:0 }
header, .bar, .line, nav { display:flex; flex-wrap:wrap; align-items:center; gap:10px; }
header, .line { justify-content:space-between; }
header { padding-right:36px; }
h2, h3, p, blockquote { margin:0; }
h2 { font-size:22px; margin-top:4px; } h3 { font-size:15px; }
nav { border-bottom:1px solid var(--line); gap:4px; }
.lab button, select, input { font:inherit; color:inherit; background:white; padding:8px 12px; border:1px solid var(--line); border-radius:7px; min-width:0; max-width:100%; }
.lab button { display:inline-flex; align-items:center; justify-content:center; gap:5px; cursor:pointer; }
.lab button:disabled { opacity:.48; cursor:default; }
.lab nav button { border:0; border-radius:0; border-bottom:3px solid transparent; padding:10px 14px; }
.lab nav .selected { border-color:#227361; color:#12634f; font-weight:700; }
.lab button.primary { background:#18614f; color:white; border-color:#18614f; }
.lab button:not(.primary):hover { background:#edf5f1 }
.bar { align-items:end; margin:4px 0; }
label { display:grid; gap:6px; font-size:12px; min-width:0; max-width:100%; }
.grow { flex:1 1 210px; }
article, .stats, details { display:grid; gap:9px; border:1px solid var(--line); background:#fff; border-radius:10px; padding:15px; }
small { display:block; color:var(--muted); line-height:1.6; font-size:12px; }
.notice,.insight,.pill { padding:10px 14px; color:#195b4b; background:#eaf4ef; border-radius:8px; }
.pill { padding:4px 10px; font-size:11px; }
.warning { background:#fff1dc; color:#914213; padding:10px; border-radius:6px; }
blockquote { padding:10px; background:#f6f8f7; border-left:3px solid #7eac99; }
.chain { grid-template-columns:1fr auto 1fr auto 1fr auto 1.2fr; align-items:center; }
.chain svg { color:#38846c }
.event { border-left:3px solid #418971; }
.stats { display:flex; justify-content:space-around; background:#f5f8f6; gap:12px; flex-wrap:wrap; }
.stats strong { font-variant-numeric:tabular-nums; font-size:22px; color:#18614f; }
summary { cursor:pointer; font-weight:600; }
@media(max-width:720px) {
  .chain { grid-template-columns:1fr; }
  .chain svg { transform:rotate(90deg); }
  .lab nav button { font-size:12px; padding:7px; }
  .bar > * { width:100%; min-width:0; }
}
</style>
