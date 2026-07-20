<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api } from '../api'

const status = ref<any>(null)
const loading = ref(true)
const err = ref('')

async function load() {
  loading.value = true
  err.value = ''
  try {
    status.value = await api('/status')
  } catch (e: any) {
    err.value = e.message
  } finally {
    loading.value = false
  }
}
onMounted(load)

function card(title: string, rows: [string, any][]) {
  return rows
}
</script>

<template>
  <h1 class="mb-1 text-2xl font-semibold">Overview</h1>
  <p class="mb-4 text-sm text-slate-400">
    Site, homebrew, and runtime status.
    <button class="ml-2 text-blue-400 hover:underline" @click="load">refresh</button>
  </p>
  <p v-if="err" class="text-red-400">{{ err }}</p>
  <p v-else-if="loading" class="text-slate-500">loading…</p>
  <div v-else-if="status" class="grid gap-4 md:grid-cols-2">
    <section class="rounded-xl border border-slate-800 bg-slate-900/40 p-5">
      <h2 class="mb-3 text-sm font-semibold text-slate-300">Site</h2>
      <dl class="space-y-1.5 text-sm">
        <div class="flex justify-between"><dt class="text-slate-500">version</dt><dd>{{ status.site.version ?? '—' }}</dd></div>
        <div class="flex justify-between"><dt class="text-slate-500">src @</dt><dd class="font-mono text-xs">{{ status.site.src_head }}</dd></div>
        <div class="flex justify-between"><dt class="text-slate-500">img @</dt><dd class="font-mono text-xs">{{ status.site.img_head }}</dd></div>
        <div class="flex justify-between"><dt class="text-slate-500">sw.js</dt><dd>{{ status.site.sw_js ?? 'MISSING' }}</dd></div>
      </dl>
    </section>
    <section class="rounded-xl border border-slate-800 bg-slate-900/40 p-5">
      <h2 class="mb-3 text-sm font-semibold text-slate-300">Homebrew</h2>
      <dl class="space-y-1.5 text-sm">
        <div class="flex justify-between"><dt class="text-slate-500">commit</dt><dd class="font-mono text-xs">{{ status.homebrew.repo_commit }}</dd></div>
        <div class="flex justify-between"><dt class="text-slate-500">synced</dt><dd>{{ status.homebrew.synced_at }}</dd></div>
        <div class="flex justify-between"><dt class="text-slate-500">available</dt><dd>{{ status.homebrew.available }}</dd></div>
        <div class="flex justify-between"><dt class="text-slate-500">installed</dt><dd>{{ status.homebrew.installed }}</dd></div>
      </dl>
    </section>
    <section class="rounded-xl border border-slate-800 bg-slate-900/40 p-5">
      <h2 class="mb-3 text-sm font-semibold text-slate-300">Images</h2>
      <dl class="space-y-1.5 text-sm">
        <div class="flex justify-between"><dt class="text-slate-500">mode</dt><dd>{{ status.images.mode }}</dd></div>
        <div class="flex justify-between"><dt class="text-slate-500">img @</dt><dd class="font-mono text-xs">{{ status.images.img_head ?? (status.images.img_present ? '…' : '—') }}</dd></div>
        <div class="flex justify-between"><dt class="text-slate-500">proxy</dt><dd>{{ status.images.serve_gh }}</dd></div>
      </dl>
    </section>
    <section class="rounded-xl border border-slate-800 bg-slate-900/40 p-5">
      <h2 class="mb-3 text-sm font-semibold text-slate-300">Runtime</h2>
      <dl class="space-y-1.5 text-sm">
        <div class="flex justify-between"><dt class="text-slate-500">node</dt><dd>{{ status.node ? 'v' + status.node : 'missing' }}</dd></div>
        <div class="flex justify-between"><dt class="text-slate-500">site dir</dt><dd class="font-mono text-xs">{{ status.site.dir }}</dd></div>
      </dl>
    </section>
  </div>
</template>
