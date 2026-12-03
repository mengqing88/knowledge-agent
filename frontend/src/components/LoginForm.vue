<script setup lang="ts">
import { BookOpen, LoaderCircle } from 'lucide-vue-next'

// Login and registration share one form; the parent owns the request and errors.
const username = defineModel<string>('username', {required: true})
const password = defineModel<string>('password', {required: true})
const confirmation = defineModel<string>('confirmation', {required: true})
const props = defineProps<{mode: 'login' | 'register'; busy: boolean; error: string}>()
const emit = defineEmits<{submit: []; switch: [next: 'login' | 'register']}>()
</script>

<template>
  <form class="login-card" @submit.prevent="emit('submit')">
    <span class="brand-mark"><BookOpen :size="20" /></span><span class="eyebrow">Team Knowledge</span>
    <h1>{{ props.mode === 'register' ? '创建账号' : '团队知识库' }}</h1>
    <p>{{ props.mode === 'register' ? '注册后即可创建自己的知识库。' : '把分散的文档，变成可核对的答案。' }}</p>
    <label>账号<input v-model="username" autocomplete="username" required maxlength="80" pattern="[A-Za-z0-9_.\-]+" placeholder="字母、数字、下划线、点或连字符" /></label>
    <label>密码<input v-model="password" type="password" :autocomplete="props.mode === 'register' ? 'new-password' : 'current-password'" required minlength="8" maxlength="128" /></label>
    <label v-if="props.mode === 'register'">确认密码<input v-model="confirmation" type="password" autocomplete="new-password" required minlength="8" maxlength="128" /></label>
    <p v-if="props.error" role="alert" class="form-error">{{ props.error }}</p>
    <button class="small-button" :disabled="props.busy"><LoaderCircle v-if="props.busy" class="spin" :size="16" />{{ props.mode === 'register' ? '注册并进入工作台' : '登录工作台' }}</button>
    <button type="button" class="auth-switch" :disabled="props.busy" @click="emit('switch', props.mode === 'register' ? 'login' : 'register')">{{ props.mode === 'register' ? '已有账号？返回登录' : '没有账号？注册新账号' }}</button>
    <small v-if="props.mode === 'login'">首次管理员登录信息见项目 data/admin-login.txt；团队成员使用管理员创建的账号。</small>
    <small v-else>账号只能使用字母、数字、下划线、点和连字符；密码至少 8 位。</small>
  </form>
</template>
