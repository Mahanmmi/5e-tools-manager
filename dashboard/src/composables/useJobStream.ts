import { reactive } from 'vue'

export interface JobLine {
  level: string
  ts: string
  text: string
}

export interface JobState {
  status: '' | 'queued' | 'running' | 'done' | 'failed'
  lines: JobLine[]
  error: string | null
  result: any
}

// Opens an SSE stream on /mgr-api/jobs/<id>/stream and exposes reactive state. The server
// replays buffered lines then streams live, so this works on a fresh page load too.
export function useJobStream() {
  const state = reactive<JobState>({ status: '', lines: [], error: null, result: null })
  let es: EventSource | null = null

  function watch(jobId: string) {
    stop()
    state.status = 'queued'
    state.lines = []
    state.error = null
    state.result = null
    es = new EventSource(`/mgr-api/jobs/${jobId}/stream`)
    es.onmessage = (ev) => {
      const d = JSON.parse(ev.data)
      if (d.type === 'start') state.status = 'running'
      else if (d.type === 'line')
        state.lines.push({ level: d.level, ts: d.ts, text: d.text })
      else if (d.type === 'done') {
        state.status = 'done'
        state.result = d.result
        es?.close()
      } else if (d.type === 'error') {
        state.status = 'failed'
        state.error = d.error
        es?.close()
      }
    }
    es.onerror = () => {
      // EventSource auto-reconnects; if the job already finished we just stop.
      if (state.status === 'done' || state.status === 'failed') es?.close()
    }
  }

  function stop() {
    es?.close()
    es = null
  }

  return { state, watch, stop }
}
