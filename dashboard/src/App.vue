<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { RouterLink, RouterView } from 'vue-router'
import { api, post } from './api'

const authed = ref(false)
const authEnabled = ref(true)
const ready = ref(false)

const nav = [
  { to: '/', label: 'Overview' },
  { to: '/site', label: 'Site' },
  { to: '/brews', label: 'Brews' },
  { to: '/jobs', label: 'Jobs' },
  { to: '/config', label: 'Config' },
]

function bounce() {
  window.location.href = '/mgr-dash/login'
}

onMounted(async () => {
  try {
    const me = await api('/auth/me')
    authEnabled.value = me.auth_enabled
    if (!me.authed) return bounce()
    authed.value = true
    ready.value = true
  } catch {
    bounce()
  }
})

async function logout() {
  await post('/auth/logout')
  bounce()
}
</script>

<template>
  <div v-if="ready" class="flex min-h-screen">
    <aside
      class="flex w-56 shrink-0 flex-col border-r border-slate-800 bg-slate-900/40 p-4"
    >
      <div class="mb-1 text-lg font-semibold tracking-tight">
        5etools<span class="text-blue-400">-mgr</span>
      </div>
      <div class="mb-6 text-xs text-slate-500">dashboard</div>
      <nav class="flex flex-col gap-1">
        <RouterLink
          v-for="n in nav"
          :key="n.to"
          :to="n.to"
          class="rounded-lg px-3 py-2 text-sm text-slate-300 transition-colors hover:bg-slate-800"
          active-class="!bg-brand text-white"
          >{{ n.label }}</RouterLink>
      </nav>
      <div class="mt-auto">
        <div
          v-if="!authEnabled"
          class="rounded-lg border border-amber-700/50 bg-amber-900/20 px-3 py-2 text-xs text-amber-300"
        >
          auth disabled — local only
        </div>
        <button
          v-else
          class="text-xs text-slate-400 hover:text-slate-200"
          @click="logout"
        >
          Log out
        </button>
      </div>
    </aside>
    <main class="mx-auto w-full max-w-6xl flex-1 p-8">
      <RouterView />
    </main>
  </div>
</template>
