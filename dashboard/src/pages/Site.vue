<script setup lang="ts">
import { ref } from 'vue'
import { post } from '../api'
import JobConsole from '../components/JobConsole.vue'

const jobId = ref<string | null>(null)
const busy = ref(false)
const last = ref('')
const longPull = ref(false)

async function run(kind: 'install' | 'update' | 'rebuild-sw') {
  if (busy.value) return
  busy.value = true
  last.value = kind
  const body = kind === 'update' ? { no_seo: false, long_pull: longPull.value } : undefined
  const r = await post(`/${kind}`, body)
  jobId.value = r.job_id
}
function onDone() {
  busy.value = false
}
</script>

<template>
  <h1 class="mb-1 text-2xl font-semibold">Site</h1>
  <p class="mb-6 text-sm text-slate-400">
    Install from scratch, pull upstream updates, or rebuild the service worker. These run as
    background jobs — watch the console for live progress.
  </p>
  <div class="flex flex-wrap gap-3">
    <button
      :disabled="busy"
      class="rounded-lg bg-brand px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
      @click="run('install')"
    >Install</button>
    <button
      :disabled="busy"
      class="rounded-lg border border-slate-700 px-4 py-2 text-sm text-slate-200 hover:bg-slate-800 disabled:opacity-50"
      @click="run('update')"
    >Update</button>
    <label
      class="flex select-none items-center gap-2 text-xs text-slate-400"
      title="Widen pull timeouts to 1h so far-behind repos can catch up on a slow link"
    >
      <input type="checkbox" v-model="longPull" class="accent-blue-500" />
      long pull (1h)
    </label>
    <button
      :disabled="busy"
      class="rounded-lg border border-slate-700 px-4 py-2 text-sm text-slate-200 hover:bg-slate-800 disabled:opacity-50"
      @click="run('rebuild-sw')"
    >Rebuild service worker</button>
  </div>
  <p v-if="last && busy" class="mt-3 text-xs text-slate-500">running {{ last }}…</p>
  <JobConsole :job-id="jobId" @done="onDone" />
</template>
