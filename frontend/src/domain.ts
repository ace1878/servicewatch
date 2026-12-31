type Failure = 'http_status' | 'dns_error' | 'connection_error' | 'tls_error' | 'timeout' | 'header_limit'

// Read-only projections of monitor, approval and history responses.
export interface Monitor {
  id: number
  name: string
  url: string
  interval_seconds: number
  lifecycle: 'active' | 'paused' | 'archived'
  status: 'up' | 'down' | 'unknown'
  url_version: number
  last_valid_check_at: string | null
}
export interface Check {
  id: number
  completed_at: string
  result: 'success' | 'failure' | 'blocked' | 'missed'
  response_time_ms: number | null
  http_status: number | null
  failure_reason: Failure | null
  exclusion_reason: 'monitor_paused' | 'monitor_archived' | 'url_changed' | 'config_changed' | null
}
export interface Incident {
  id: number
  opened_at: string
  closed_at: string | null
  closure_reason: 'recovered' | 'monitor_archived' | 'url_changed' | null
  cause: Failure
}
export interface Service {
  monitor: Monitor
  approval: { url_version: number; approved: boolean; effective: boolean } | null
  checks: Check[]
  incidents: Incident[]
}
export type Source = () => Promise<Service[]>

export function grant({ monitor, approval }: Service) {
  if (!approval || approval.url_version !== monitor.url_version) return 'Unavailable'
  return !approval.approved ? 'Unapproved' : approval.effective ? 'Approved' : 'Ineffective'
}
export function group(service: Service) {
  const m = service.monitor
  if (m.lifecycle !== 'active' || grant(service) !== 'Approved') return 'Other'
  return m.status === 'up' ? 'Operational' : m.status === 'down' ? 'Outage' : 'Other'
}
export function statusLabel(service: Service) {
  const { lifecycle } = service.monitor
  if (lifecycle !== 'active') return lifecycle === 'paused' ? 'Paused' : 'Archived'
  const category = group(service)
  return category === 'Other' ? 'Unknown' : category
}
export const stamp = (value: string | null) =>
  value ? new Date(value).toISOString().slice(5, 19).replace('T', ' ') : '—'
export const ms = (value?: number | null) => value == null ? '—' : value + ' ms'
export const words = (value: string) => value.replaceAll('_', ' ')
export const latest = (s: Service) =>
  s.checks.find(c => c.completed_at === s.monitor.last_valid_check_at && !c.exclusion_reason)?.response_time_ms
