<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api'
import JobConsole from '../components/JobConsole.vue'

const jobs = ref<any[]>([])
const selected = ref<string | null>(null)
let timer: any = null

async function load() {
  try {
    jobs.value = (await api('/jobs')).jobs
  } catch {
    /* ignore transient errors */
  }
}
onMounted(() => {
  load()
  timer = setInterval(load, 3000)
})
onUnmounted(() => clearInterval(timer))

const statusColor: Record<string, string> = {
  queued: 'text-slate-400',
  running: 'text-blue-400',
  done: 'text-emerald-400',
  failed: 'text-red-400',
}
</script>

<template>
  <h1 class="mb-1 text-2xl font-semibold">Jobs</h1>
  <p class="mb-4 text-sm text-slate-400">Recent background operations. Select one to replay its log.</p>
  <div v-if="!jobs.length" class="text-slate-500">No jobs yet.</div>
  <div v-else class="overflow-hidden rounded-xl border border-slate-800">
    <table class="w-full text-sm">
      <thead class="bg-slate-900/60 text-left text-xs uppercase text-slate-500">
        <tr>
          <th class="px-3 py-2">kind</th>
          <th class="px-3 py-2">status</th>
          <th class="px-3 py-2">started</th>
          <th class="px-3 py-2">ended</th>
        </tr>
      </thead>
      <tbody class="divide-y divide-slate-800">
        <tr
          v-for="j in jobs"
          :key="j.id"
          class="cursor-pointer hover:bg-slate-800/40"
          :class="selected === j.id ? 'bg-slate-800/60' : ''"
          @click="selected = j.id"
        >
          <td class="px-3 py-2 font-mono text-xs">{{ j.kind }}</td>
          <td class="px-3 py-2" :class="statusColor[j.status]">{{ j.status }}</td>
          <td class="px-3 py-2 text-slate-400">{{ j.started_at || '—' }}</td>
          <td class="px-3 py-2 text-slate-400">{{ j.ended_at || '…' }}</td>
        </tr>
      </tbody>
    </table>
  </div>
  <JobConsole :job-id="selected" />
</template>
