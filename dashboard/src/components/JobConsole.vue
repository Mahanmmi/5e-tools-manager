<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { useJobStream } from '../composables/useJobStream'

const props = defineProps<{ jobId: string | null }>()
const emit = defineEmits<{ (e: 'done'): void }>()

const { state, watch: watchJob, stop } = useJobStream()
const scrollEl = ref<HTMLElement | null>(null)

watch(
  () => props.jobId,
  (id, oldId) => {
    if (id && id !== oldId) watchJob(id)
  },
)

watch(
  () => state.lines.length,
  async () => {
    // autoscroll to the newest line
    await Promise.resolve()
    if (scrollEl.value) scrollEl.value.scrollTop = scrollEl.value.scrollHeight
  },
)

watch(
  () => state.status,
  (s) => {
    if (s === 'done' || s === 'failed') emit('done')
  },
)

onUnmounted(stop)

const statusClass = computed(
  () =>
    ({
      queued: 'text-slate-400',
      running: 'text-blue-400',
      done: 'text-emerald-400',
      failed: 'text-red-400',
      '': 'text-slate-500',
    })[state.status] || 'text-slate-500',
)

function lineClass(level: string) {
  return level === 'ok'
    ? 'text-emerald-300'
    : level === 'warn'
      ? 'text-amber-300'
      : 'text-slate-300'
}
</script>

<template>
  <div
    v-if="props.jobId"
    class="mt-4 rounded-xl border border-slate-800 bg-black/50 font-mono text-xs"
  >
    <div class="flex items-center gap-2 border-b border-slate-800 px-3 py-2">
      <span class="text-slate-500">job</span>
      <span class="text-slate-400">{{ props.jobId.slice(0, 8) }}</span>
      <span class="text-slate-600">·</span>
      <span :class="statusClass">{{ state.status || '…' }}</span>
    </div>
    <div
      ref="scrollEl"
      class="log-scroll max-h-80 space-y-0.5 overflow-auto p-3"
    >
      <div v-for="(l, i) in state.lines" :key="i" :class="lineClass(l.level)">
        <span class="text-slate-600">{{ l.ts.slice(11, 19) }}</span> {{ l.text }}
      </div>
      <div v-if="state.error" class="text-red-400">✗ {{ state.error }}</div>
      <div v-if="state.lines.length === 0 && !state.error" class="text-slate-600">
        waiting for output…
      </div>
    </div>
  </div>
</template>
