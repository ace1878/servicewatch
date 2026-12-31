import { useState } from 'react'
import { Chart } from './Chart'
import { grant, group, latest, ms, stamp, statusLabel, words, type Service } from './domain'

export function Details({ service }: { service: Service }) {
  const { monitor: m, checks, incidents } = service
  const [showIssues, setIssues] = useState(false)
  return <section className="panel detail" aria-label="Monitor details">
    <div className="pad">
      <div className="line"><h2>{m.name}</h2><b className={'pill ' + group(service)}>{statusLabel(service)}</b></div>
      <p className="url">{m.url}
        {group(service) === 'Other' && m.status !== 'unknown' && <small> · Last known: {m.status}</small>}
      </p>
      <dl>{Object.entries({
        Lifecycle: m.lifecycle, Approval: grant(service), Interval: m.interval_seconds + ' s',
        'Last valid (UTC)': stamp(m.last_valid_check_at),
      }).map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    </div>
    <div className="pad chart">
      <div className="line"><h3>Response time <small>(ms)</small></h3><strong>{ms(latest(service))}</strong></div>
      <small>Recent checks · UTC</small>
      <Chart checks={checks}/>
    </div>
    <div className="tabs">
      <button aria-pressed={!showIssues} onClick={() => setIssues(false)}>Recent checks</button>
      <button aria-pressed={showIssues} onClick={() => setIssues(true)}>Incidents <span>{incidents.length}</span></button>
    </div>
    <div className="history">
      {showIssues ? incidents.length ? incidents.map(i => <article key={i.id}>
        <b className={!i.closed_at ? 'down' : i.closure_reason === 'recovered' ? 'up' : ''}>
          {!i.closed_at ? 'Open' : i.closure_reason === 'recovered' ? 'Recovered' :
            'Closed · ' + words(i.closure_reason ?? '—')}</b>
        <p>{words(i.cause)} · {stamp(i.opened_at)} → {stamp(i.closed_at)} UTC</p>
      </article>) : <p>No recent incidents.</p> : checks.length ?
        <table><thead><tr><th>Time (UTC)</th><th>Result</th><th>HTTP</th><th>Response</th></tr></thead>
          <tbody>{checks.map(c => <tr key={c.id}>
            <td>{stamp(c.completed_at)}</td>
            <td><b className={c.exclusion_reason ? '' : c.result}>{c.result}</b>
              {c.failure_reason && <small>{words(c.failure_reason)}</small>}
              {c.exclusion_reason && <small>Excluded · {words(c.exclusion_reason)}</small>}</td>
            <td>{c.http_status ?? '—'}</td><td>{ms(c.response_time_ms)}</td>
          </tr>)}</tbody>
        </table> : <p>No recent checks.</p>}
    </div>
  </section>
}
