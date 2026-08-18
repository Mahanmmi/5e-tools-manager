<script setup lang="ts">
import { ref } from 'vue'
import { post } from '../api'
import JobConsole from '../components/JobConsole.vue'

const jobId = ref<string | null>(null)
const busy = ref(false)
const last = ref('')
// Per-pull timeout for Update: '' = config default ([repos].pull_timeout); a number overrides it
// (seconds); checking "no limit" sends 0 (no cap). The install bootstrap pull is always unbounded.
const pullTimeout = ref('')
const noLimit = ref(false)

async function run(kind: 'install' | 'update' | 'rebuild-sw' | 'wire') {
  if (busy.value) return
  busy.value = true
  last.value = kind
  const pull_timeout = kind === 'update'
    ? (noLimit.value ? 0 : pullTimeout.value === '' ? null : Number(pullTimeout.value))
    : undefined
  const body = kind === 'update' ? { no_seo: false, pull_timeout } : undefined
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
  <div class="flex flex-wrap items-center gap-3">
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
      class="flex select-none items-center gap-1 text-xs text-slate-400"
      title="Per-pull timeout in seconds (overrides [repos].pull_timeout). Blank = config default; 0 = no cap."
    >
      pull timeout
      <input
        type="number"
        min="0"
        :disabled="noLimit"
        v-model="pullTimeout"
        placeholder="default"
        class="w-20 rounded border border-slate-700 bg-slate-900 px-2 py-1 text-slate-200 disabled:opacity-40"
      />
      s
    </label>
    <label
      class="flex select-none items-center gap-2 text-xs text-slate-400"
      title="No pull timeout — let a stalled pull run until it finishes or fails on its own"
    >
      <input type="checkbox" v-model="noLimit" class="accent-blue-500" />
      no limit
    </label>
    <button
      :disabled="busy"
      class="rounded-lg border border-slate-700 px-4 py-2 text-sm text-slate-200 hover:bg-slate-800 disabled:opacity-50"
      @click="run('rebuild-sw')"
    >Rebuild service worker</button>
    <button
      :disabled="busy"
      title="Re-apply nginx config (snippet + reload), the /usr/local/bin symlink, and file ownership — only needed when you override defaults in a mounted config"
      class="rounded-lg border border-slate-700 px-4 py-2 text-sm text-slate-200 hover:bg-slate-800 disabled:opacity-50"
      @click="run('wire')"
    >Wire</button>
  </div>
  <p v-if="last && busy" class="mt-3 text-xs text-slate-500">running {{ last }}…</p>
  <JobConsole :job-id="jobId" @done="onDone" />
</template>
