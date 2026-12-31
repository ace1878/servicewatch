import { useEffect, useState } from 'react'
import { Details } from './Details'
import { grant, group, latest, ms, stamp, statusLabel, type Service, type Source } from './domain'

const icons = {
  pulse: 'M2 12h5l3-9 4 18 3-9h5',
  total: 'M3 4h18v6H3zM3 14h18v6H3zM6 7h1M6 17h1',
  ok: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M7 12l3 3 7-7',
  alert: 'M12 3L1 21h22ZM12 10v4m0 3v.2',
  idle: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 7v5l3 2',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6',
}
function Icon({ name }: { name: keyof typeof icons }) {
  return <svg aria-hidden="true" viewBox="0 0 24 24" width="21" height="21" fill="none"
    stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
    <path d={icons[name]}/>
  </svg>
}

const categories = ['All', 'Operational', 'Outage', 'Other']
const titles = ['Total services', 'Operational', 'Outages', 'Unknown / inactive']
function Overview({ data }: { data: Service[] }) {
  const [query, search] = useState('')
  const [filter, select] = useState('All')
  const [id, choose] = useState<number>()
  const visible = data.filter(s => (filter === 'All' || group(s) === filter) &&
    (s.monitor.name + ' ' + s.monitor.url).toLowerCase().includes(query.trim().toLowerCase()))
  const selected = visible.find(s => s.monitor.id === id) ?? visible[0]
  return <>
    <div className="stats">
      {(['total','ok','alert','idle'] as const).map((name, i) =>
        <div key={name} className={'panel stat ' + name}>
          <i><Icon name={name}/></i>
          <div>{titles[i]}<strong>{i ? data.filter(s => group(s) === categories[i]).length : data.length}</strong></div>
        </div>)}
    </div>
    {!data.length ? <p>No monitors available.</p> : <div className="layout">
      <section className="panel list" aria-label="Monitors">
        <div className="tools">
          <h3>Monitors <span>{visible.length}</span></h3>
          <div className="line">
            <label><Icon name="search"/><input type="search" aria-label="Search monitors"
              placeholder="Search" value={query} onChange={e => search(e.target.value)}/></label>
            <select aria-label="Filter by status" value={filter} onChange={e => select(e.target.value)}>
              {categories.map((c,i) => <option key={c} value={c}>{i ? titles[i] : 'All statuses'}</option>)}
            </select>
          </div>
        </div>
        {!visible.length && <p role="status">No matching monitors.</p>}
        {visible.map(s => {
          const m = s.monitor
          return <button key={m.id} className="item" aria-pressed={selected === s}
            onClick={() => choose(m.id)}>
            <i className={group(s)}/>
            <span><b>{m.name}</b><small>{m.url}</small>
              <small className="meta">{m.lifecycle} · {grant(s)} · {m.interval_seconds}s</small>
              <small>Last valid: {m.last_valid_check_at ? stamp(m.last_valid_check_at) + ' UTC' : '—'}</small>
            </span>
            <span className={group(s)}>{statusLabel(s)}<small>{ms(latest(s))}</small></span>
          </button>
        })}
      </section>
      {selected && <Details key={selected.monitor.id} service={selected}/>}
    </div>}
  </>
}

export function Dashboard({ source }: { source: Source }) {
  const [attempt, retry] = useState(0)
  const [state, set] = useState<Service[] | 'loading' | 'error'>('loading')
  useEffect(() => {
    let current = true
    source().then(data => current && set(data), () => current && set('error'))
    return () => { current = false }
  }, [source, attempt])
  return <>
    <header><div className="wrap line"><div className="brand"><i><Icon name="pulse"/></i>ServiceWatch</div>
      <span className="demo">Demo data</span></div></header>
    <main className="wrap"><h1>Monitoring overview</h1>
      {state === 'loading' ? <p role="status">Loading monitors…</p> : state === 'error' ?
        <div role="alert">Unable to load monitors. <button onClick={() => { set('loading'); retry(attempt + 1) }}>Retry</button></div> :
        <Overview data={state}/>}
    </main>
  </>
}
