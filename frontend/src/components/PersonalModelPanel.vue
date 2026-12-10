<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api, ApiError } from '../api/client'
import type { PersonalModel } from '../types/index'

const emit = defineEmits<{sessionExpired: [error: unknown]}>()
const controller = new AbortController()
const saved = ref<PersonalModel | null>(null)
const baseUrl = ref(''), model = ref(''), apiKey = ref(''), enabled = ref(true)
const error = ref(''), notice = ref(''), busy = ref(false)
const needsKey = computed(() => !saved.value?.has_api_key || baseUrl.value.trim() !== saved.value.base_url)

function apply(value: PersonalModel) {
  saved.value = value
  baseUrl.value = value.base_url
  model.value = value.model
  apiKey.value = ''
  enabled.value = value.has_api_key ? value.enabled : true
}

async function perform(operation: () => Promise<PersonalModel>, message = '') {
  if (busy.value) return
  busy.value = true
  error.value = notice.value = ''
  try {
    apply(await operation())
    notice.value = message
  } catch (problem) {
    if (controller.signal.aborted) return
    if (problem instanceof ApiError && problem.status === 401) emit('sessionExpired', problem)
    else error.value = problem instanceof Error ? problem.message : '操作失败，请重试。'
  } finally {
    busy.value = false
  }
}

function load() {return perform(() => api.personalModel(controller.signal))}
function save() {
  const body = {base_url: baseUrl.value.trim(), model: model.value.trim(), enabled: enabled.value,
    ...(apiKey.value.trim() ? {api_key: apiKey.value.trim()} : {})}
  return perform(() => api.savePersonalModel(body, controller.signal),
    body.enabled ? '已保存。新提交的自建知识库问答将使用个人模型。' : '已暂停使用个人模型，新问答使用项目默认模型。')
}
function remove() {
  return perform(() => api.deletePersonalModel(controller.signal), '已清除配置和密钥，新问答使用项目默认模型。')
}

onMounted(load)
onUnmounted(() => {controller.abort(); apiKey.value = ''})
</script>

<template>
  <h2 id="modal-title">个人模型</h2>
  <p class="form-note">仅用于自己创建的知识库。启用后，问题和用于回答的原文片段会发送到你填写的 API。共享给你的知识库使用项目默认模型。</p>
  <p v-if="error" class="form-error" role="alert">{{ error }}</p>
  <p v-if="notice" role="status">{{ notice }}</p>
  <form v-if="saved" class="stack-form" @submit.prevent="save">
    <label>API 地址<input v-model="baseUrl" type="url" required maxlength="512" :disabled="busy"
                         placeholder="https://api.example.com/v1" /></label>
    <label>模型名<input v-model="model" required maxlength="200" :disabled="busy"
                        placeholder="服务商提供的模型 ID" /></label>
    <label>API 密钥<input v-model="apiKey" type="password" autocomplete="new-password" maxlength="2048"
                         :required="needsKey" :disabled="busy"
                         :placeholder="needsKey ? '填写此 API 的密钥' : '已保存，留空则保留'" /></label>
    <label class="personal-model-switch"><input v-model="enabled" type="checkbox" :disabled="busy" />启用个人模型</label>
    <p class="form-note">支持公网 HTTPS 上的 OpenAI 兼容 Chat Completions 接口。</p>
    <div class="personal-model-actions">
      <button class="small-button" :disabled="busy">{{ busy ? '处理中…' : '保存配置' }}</button>
      <button v-if="saved.has_api_key" type="button" class="small-button danger-button" :disabled="busy" @click="remove">清除配置</button>
    </div>
  </form>
  <p v-else-if="busy" role="status">正在读取模型设置…</p>
  <button v-else type="button" class="small-button" @click="load">重新加载</button>
</template>

<style scoped>
.stack-form .personal-model-switch { display: flex; align-items: center; gap: 8px; }
.personal-model-switch input { width: auto; }
.personal-model-actions { display: flex; flex-wrap: wrap; gap: 8px; }
</style>
