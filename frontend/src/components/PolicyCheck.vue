<script setup lang="ts">
import type { PolicyCheck } from '../types/evolution'
defineProps<{ report:PolicyCheck }>()
const status = {blocked:'上下限冲突，暂停发布', review:'需要人工核对', pass:'已识别规则通过检查'}
const yuan = (cents:number) => (cents/100).toLocaleString('zh-CN',{maximumFractionDigits:2}) + ' 元'
</script>

<template>
  <section class="check" :class="report.status">
    <div class="headline"><strong>{{ status[report.status] }}</strong><small>条款检查 · Z3</small></div>
    <p>已识别 {{ report.rules.length }} 条 · 交叉检查发现 {{ report.witnesses.length }} 个场景 · 未解析 {{ report.unparsed.length }} 条</p>
    <strong v-if="report.truncated">达到检查上限，报告仅覆盖部分条款</strong>
    <article v-for="item in report.witnesses" :key="item.id">
      <strong>{{ item.city }} · {{ item.role }} · {{ item.topic }}</strong>
      <p>{{ item.reason }}</p>
      <div class="pair">
        <blockquote v-for="s in [item.low,item.high]" :key="s.bound">
          <b>{{ s.bound==='min'?'最低':'最高' }} {{ yuan(s.cents) }}</b>
          <p>{{ s.quote }}</p>
          <small>{{ s.title }} · 第 {{ s.page }} 页 · 块内第 {{ s.start+1 }}–{{ s.end }} 字</small>
        </blockquote>
      </div>
    </article>
    <details v-if="report.rules.length || report.unparsed.length">
      <summary>查看条款和原文</summary>
      <p v-for="(r,i) in report.rules" :key="i">{{ r.title }} · 第 {{ r.page }} 页 · {{ r.quote }}</p>
      <p v-for="(r,i) in report.unparsed" :key="'u'+i">待核对 · {{ r.title }} · 第 {{ r.page }} 页 · {{ r.quote }}</p>
    </details>
    <small>{{ report.scope }}</small>
  </section>
</template>

<style scoped>
.check {display:grid;gap:9px;padding:14px;border-radius:10px;color:#215846;background:#edf7f2;line-height:1.6}
.review {background:#fff7e9;color:#81511c}
.blocked {background:#fff0ed;color:#912f26}
.headline,.pair {display:flex;flex-wrap:wrap;gap:10px;justify-content:space-between}
article {display:grid;gap:5px}
blockquote {flex:1 1 185px;min-width:0;background:white;border-radius:7px;padding:10px}
b {font-size:16px}
p,blockquote {margin:0}
small {opacity:.85}
summary {cursor:pointer}
</style>
