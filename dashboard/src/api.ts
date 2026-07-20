// Thin fetch wrapper for the /mgr-api endpoints. Same-origin credentials carry the
// session cookie; a 401 bounces to the standalone login page.
const API = '/mgr-api'

export async function api(path: string, init?: RequestInit): Promise<any> {
  const res = await fetch(API + path, {
    credentials: 'same-origin',
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
  })
  if (res.status === 401) {
    window.location.href = '/mgr-dash/login'
    throw new Error('unauthorized')
  }
  if (!res.ok) {
    const text = await res.text().catch(() => '')
    throw new Error(`${res.status} ${text}`.trim())
  }
  return res.status === 204 ? null : res.json()
}

export function post(path: string, body?: unknown): Promise<any> {
  return api(path, { method: 'POST', body: body != null ? JSON.stringify(body) : undefined })
}
