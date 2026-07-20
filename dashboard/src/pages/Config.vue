<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api } from '../api'

const cfg = ref<any>(null)
const err = ref('')
onMounted(async () => {
  try {
    cfg.value = await api('/config')
  } catch (e: any) {
    err.value = e.message
  }
})
</script>

<template>
  <h1 class="mb-1 text-2xl font-semibold">Config</h1>
  <p class="mb-4 text-sm text-slate-400">Resolved configuration (read-only; secrets redacted).</p>
  <p v-if="err" class="text-red-400">{{ err }}</p>
  <pre
    v-else
    class="overflow-auto rounded-xl border border-slate-800 bg-black/40 p-4 text-xs leading-relaxed text-slate-300"
  >{{ cfg ? JSON.stringify(cfg, null, 2) : 'loading…' }}</pre>
</template>
