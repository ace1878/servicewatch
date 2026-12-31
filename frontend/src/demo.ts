import type { Check, Incident, Monitor, Service, Source } from './domain'

const end = Date.UTC(2026, 11, 30, 14, 30)
const at = (minutes: number) => new Date(end - minutes * 60000).toISOString()
const samples = [108, 116, 104, 128, 121, 148, 141, 196, 154, 132, 143, 126,
  119, 136, 128, 153, 146, 164, 208, 161, 143, 154, 130, 125, 138, 120, 132, 124]

function service(id: number, name: string, host: string, latency: number,
  lifecycle: Monitor['lifecycle'] = 'active', status: Monitor['status'] = 'up'): Service {
  const active = lifecycle === 'active'
  const approved = status !== 'unknown'
  const offset = active ? 0 : id * 60
  const down = status === 'down'
  const checks = samples.map((n, i): Check => {
    const age = samples.length - 1 - i
    const failure = down && age < 5
    const missed = id === 3 && age === 10
    const result = !approved ? 'blocked' : missed ? 'missed' : failure ? 'failure' : 'success'
    return {
      id: id * 100 + i, completed_at: at(offset + age), result,
      response_time_ms: missed || !approved || (failure && !age) ? null : n + latency - 124,
      http_status: missed || !approved ? null : failure ? age ? 503 : null : 200,
      failure_reason: failure ? age ? 'http_status' : 'timeout' : null,
      exclusion_reason: id === 3 && age === 4 ? 'config_changed' : null,
    }
  }).reverse()
  const incidents: Incident[] = []
  if (down || id === 1 || lifecycle === 'archived') {
    incidents.push({
      id, cause: 'http_status', opened_at: at(offset + (status === 'down' ? 2 : 90)),
      closed_at: active && down ? null : at(offset + (active ? 75 : 0)),
      closure_reason: !active ? 'monitor_archived' : down ? null : 'recovered',
    })
  }
  return {
    monitor: { id, name, url: 'https://' + host + '.example.invalid/health',
      lifecycle, status, url_version: 1, interval_seconds: 60,
      last_valid_check_at: approved ? at(offset) : null },
    approval: { url_version: 1, approved, effective: approved && active },
    checks, incidents,
  }
}

export const demo: Source = async () => [
  service(1, 'API Gateway', 'api', 124),
  service(2, 'Payments API', 'payments', 246, 'active', 'down'),
  service(3, 'Web Dashboard', 'app', 89),
  service(4, 'Auth Service', 'auth', 112),
  service(5, 'Media CDN', 'cdn', 68),
  service(6, 'Search API', 'search', 185, 'active', 'unknown'),
  service(7, 'Email Relay', 'mail', 142, 'paused'),
  service(8, 'Legacy Portal', 'legacy', 170, 'archived', 'down'),
]
