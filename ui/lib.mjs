// SI Switch Backend - shared UI helpers.
//
// Imported by the UI bundle (index.mjs page). All traffic goes to the Kiro
// Crew gateway at /apps/si-crewapp-switch-backend/api/* with the dashboard session
// cookie; the gateway HMAC-signs and proxies to the app backend. Plain
// fetch - no host SDK needed.

const APP = "si-crewapp-switch-backend"

export const apiPath = (p) => `/apps/${APP}/api/${p}`

export async function http(method, path, body) {
  const res = await fetch(apiPath(path), {
    method,
    headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })
  let data = null
  try {
    data = await res.json()
  } catch {
    /* non-JSON response */
  }
  if (!res.ok) {
    const msg = (data && (data.error || data.detail)) || `request failed: HTTP ${res.status}`
    const err = new Error(msg)
    err.status = res.status
    err.data = data
    throw err
  }
  return data
}

export const getState = () => http("GET", "state")
export const getPresets = () => http("GET", "presets")
export const getBackups = () => http("GET", "backups")

export const previewSwitch = (preset, options) =>
  http("POST", "preview", { preset, options })
export const applySwitch = (preset, options) =>
  http("POST", "apply", { preset, options })
export const restoreBackup = (backupId) =>
  http("POST", "restore", { backup_id: backupId })

export const zenKeyInfo = () => http("GET", "zen-key")
export const zenKeySet = (key) => http("POST", "zen-key", { key })
export const zenKeyDelete = () => http("DELETE", "zen-key")

export function fmtTime(iso) {
  if (!iso) return "?"
  try {
    return new Date(iso).toLocaleString()
  } catch {
    return iso
  }
}
