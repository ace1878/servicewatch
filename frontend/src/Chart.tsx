import { ms, stamp, type Check } from './domain'

export function Chart({ checks }: { checks: Check[] }) {
  const rows = [...checks].sort((a, b) => Date.parse(a.completed_at) - Date.parse(b.completed_at))
  const times = rows.map(c => Date.parse(c.completed_at))
  const values = rows.map(c => c.exclusion_reason || c.result === 'missed' || c.result === 'blocked'
    ? null : c.response_time_ms)
  const max = Math.max(40, Math.ceil(Math.max(...values.map(v => v ?? 0)) / 40) * 40)
  const span = times[times.length - 1] - times[0]
  const x = (i: number) => span ? (times[i] - times[0]) * 600 / span : 300
  const y = (v: number) => 150 - 150 * v / max
  if (!values.some(v => v !== null)) return <p>No response times available.</p>
  const ticks = span ? [0, rows.length - 1] : [0]
  return <div className="plot">
    {[0, 1, 2, 3, 4].map(i => <span className="axis" key={i} style={{ top: i * 25 + '%' }}>
      {max * (4 - i) / 4}</span>)}
    <svg role="img" aria-label="Recent response times in milliseconds" viewBox="0 0 600 150" preserveAspectRatio="none">
      <desc>{rows.map((r, i) => stamp(r.completed_at) + ' UTC ' + r.result + ' ' +
        (r.exclusion_reason ? 'excluded' : ms(values[i]))).join(', ')}</desc>
      <defs><linearGradient id="shade" gradientUnits="userSpaceOnUse" x2="0" y2="150">
        <stop stopColor="#478aff" stopOpacity=".35"/><stop offset="1" stopColor="#478aff" stopOpacity=".01"/>
      </linearGradient></defs>
      {values.map((v, i) => {
        const prev = values[i - 1]
        if (v === null || prev == null || rows[i].result !== 'success' || rows[i-1].result !== 'success') return null
        const edge = 'M' + x(i-1) + ' ' + y(prev) + 'L' + x(i) + ' ' + y(v)
        return <g key={i}>
          <path fill="url(#shade)" d={edge + 'V150H' + x(i-1) + 'Z'}/>
          <path d={edge} stroke="#609cff" strokeWidth="2" vectorEffect="non-scaling-stroke"/>
        </g>
      })}
      {values.map((v, i) => v === null ? null :
        <circle key={i} cx={x(i)} cy={y(v)} r={i === rows.length - 1 ? 5 : 3}
          fill={rows[i].result === 'failure' ? '#ff7584' : '#77adff'}>
          <title>{stamp(rows[i].completed_at)} UTC · {rows[i].result} · {ms(v)}</title>
        </circle>)}
    </svg>
    <div className="ticks">{ticks.map(i => <span key={i}>{stamp(rows[i].completed_at).slice(6)}</span>)}</div>
  </div>
}
