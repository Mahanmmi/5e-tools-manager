<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api, post } from '../api'
import JobConsole from '../components/JobConsole.vue'

interface Brew {
  filename: string
  category: string
  names: string[]
  abbrevs: string[]
  installed: boolean
}

const brews = ref<Brew[]>([])
const filter = ref('')
const selected = ref<Set<string>>(new Set())
const jobId = ref<string | null>(null)
const loading = ref(true)
const busy = ref(false)
const err = ref('')

const filtered = computed(() => {
  const q = filter.value.toLowerCase().trim()
  if (!q) return brews.value
  return brews.value.filter((b) =>
    (b.filename + ' ' + b.category + ' ' + b.names.join(' ') + ' ' + b.abbrevs.join(' '))
      .toLowerCase()
      .includes(q),
  )
})

const changed = computed(() => {
  const want = new Set(selected.value)
  const cur = new Set(brews.value.filter((b) => b.installed).map((b) => b.filename))
  return {
    install: [...want].filter((f) => !cur.has(f)).sort(),
    uninstall: [...cur].filter((f) => !want.has(f)).sort(),
  }
})

const installedCount = computed(() => brews.value.filter((b) => b.installed).length)

async function load() {
  loading.value = true
  err.value = ''
  try {
    const r = await api('/brew/list')
    brews.value = r.brews
    selected.value = new Set(r.brews.filter((b: Brew) => b.installed).map((b: Brew) => b.filename))
  } catch (e: any) {
    err.value = e.message
  } finally {
    loading.value = false
  }
}
onMounted(load)

function toggle(f: string) {
  const s = new Set(selected.value)
  if (s.has(f)) s.delete(f)
  else s.add(f)
  selected.value = s
}

async function sync() {
  if (busy.value) return
  busy.value = true
  jobId.value = (await post('/brew/sync')).job_id
}

async function reapply() {
  if (busy.value) return
  busy.value = true
  jobId.value = (await post('/brew/reapply', { rebuild_sw: true })).job_id
}

async function apply() {
  if (busy.value) return
  const { install, uninstall } = changed.value
  if (!install.length && !uninstall.length) return
  busy.value = true
  jobId.value = (await post('/brew/apply', { install, uninstall, rebuild_sw: true })).job_id
}

function onDone() {
  busy.value = false
  load()
}

function isSelected(f: string) {
  return selected.value.has(f)
}
</script>

<template>
  <h1 class="mb-1 text-2xl font-semibold">Brews</h1>
  <p class="mb-4 text-sm text-slate-400">
    Toggle brews to install/uninstall, then apply. Dependencies are pulled in automatically;
    a brew still required by another is kept unless removed first.
  </p>

  <div class="mb-4 flex flex-wrap items-center gap-3">
    <input
      v-model="filter"
      placeholder="filter by name, file, abbrev…"
      class="w-72 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm placeholder-slate-500 focus:border-brand focus:outline-none"
    />
    <button
      :disabled="busy"
      class="rounded-lg border border-slate-700 px-3 py-2 text-sm text-slate-200 hover:bg-slate-800 disabled:opacity-50"
      @click="sync"
    >Sync index</button>
    <button
      :disabled="busy || !installedCount"
      :title="'Re-copy all ' + installedCount + ' installed brews from the clone with the current rewrite rules (heals broken image URLs after an upgrade; no repo pulls, no site rebuild)'"
      class="rounded-lg border border-slate-700 px-3 py-2 text-sm text-slate-200 hover:bg-slate-800 disabled:opacity-50"
      @click="reapply"
    >Re-apply installed</button>
    <button
      :disabled="busy || (!changed.install.length && !changed.uninstall.length)"
      class="rounded-lg bg-brand px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
      @click="apply"
    >
      Apply
      <span v-if="changed.install.length" class="text-emerald-300">+{{ changed.install.length }}</span>
      <span v-if="changed.uninstall.length" class="text-red-300">−{{ changed.uninstall.length }}</span>
    </button>
  </div>

  <p v-if="err" class="text-red-400">{{ err }}</p>
  <p v-else-if="loading" class="text-slate-500">loading…</p>
  <p v-else-if="!brews.length" class="text-slate-500">
    No brews indexed. Run <span class="font-mono">Sync index</span> (or Install) first.
  </p>
  <div v-else class="overflow-hidden rounded-xl border border-slate-800">
    <table class="w-full text-sm">
      <thead class="bg-slate-900/60 text-left text-xs uppercase text-slate-500">
        <tr>
          <th class="w-10 px-3 py-2"></th>
          <th class="px-3 py-2">category</th>
          <th class="px-3 py-2">name</th>
          <th class="px-3 py-2">file</th>
        </tr>
      </thead>
      <tbody class="divide-y divide-slate-800">
        <tr
          v-for="b in filtered"
          :key="b.filename"
          class="cursor-pointer hover:bg-slate-800/40"
          :class="b.installed ? '' : 'opacity-70'"
          @click="toggle(b.filename)"
        >
          <td class="px-3 py-2">
            <input
              type="checkbox"
              :checked="isSelected(b.filename)"
              class="h-4 w-4 accent-brand"
              @click.stop="toggle(b.filename)"
            />
          </td>
          <td class="px-3 py-2 text-slate-400">{{ b.category }}</td>
          <td class="px-3 py-2">{{ b.names[0] || b.filename.replace(/\.json$/, '') }}</td>
          <td class="px-3 py-2 font-mono text-xs text-slate-500">{{ b.filename }}</td>
        </tr>
      </tbody>
    </table>
  </div>

  <JobConsole :job-id="jobId" @done="onDone" />
</template>
