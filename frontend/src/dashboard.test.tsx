import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { Dashboard } from './Dashboard'
import { demo } from './demo'
import { Chart } from './Chart'
import { group, type Check } from './domain'

afterEach(cleanup)

async function openDashboard() {
  render(<Dashboard source={demo}/>)
  await screen.findByRole('heading', { name: 'API Gateway' })
}
const button = (name: RegExp) => screen.getByRole('button', { name })
const details = () => within(screen.getByRole('region', { name: 'Monitor details' }))

test('demo totals cover all services and separate lifecycle from status', async () => {
  await openDashboard()
  screen.getByText('Demo data')
  expect(screen.getAllByRole('strong').slice(0, 4).map(e => e.textContent)).toEqual(['8','4','1','3'])
  const data = await demo()
  const archived = data.find(s => s.monitor.lifecycle === 'archived')!
  expect(archived.monitor.status).toBe('down')
  expect(group(archived)).toBe('Other')
  expect(group({ ...data[1], approval: null })).toBe('Other')
})

test('inactive monitors retain history without a current outage', async () => {
  await openDashboard()
  fireEvent.click(button(/Legacy Portal.*Archived/))
  details().getByText('Archived')
  details().getByText('Last known: down', { exact: false })
  expect(details().queryByText('Outage')).toBeNull()
  details().getByText('timeout')
  fireEvent.click(button(/Email Relay.*Paused/))
  details().getByText('Paused')
  details().getByText('Last known: up', { exact: false })
  expect(details().queryByText('Operational')).toBeNull()
})

test('only effective current approvals expose stored outages as current', async () => {
  const down = (await demo())[1]
  const data = [null, { url_version: 1, approved: true, effective: false }, down.approval].map(
    (approval, id) => ({ ...down, approval, monitor: { ...down.monitor, id: id + 1, name: 'API ' + id } }),
  )
  render(<Dashboard source={async () => data}/>)
  await screen.findByRole('heading', { name: 'API 0' })
  expect(screen.getAllByRole('strong').slice(0, 4).map(e => e.textContent)).toEqual(['3','0','1','2'])
  for (const id of [0, 1]) {
    fireEvent.click(button(new RegExp('API ' + id + '.*Unknown')))
    details().getByText('Unknown')
    details().getByText('Last known: down', { exact: false })
    expect(details().queryByText('Outage')).toBeNull()
  }
  fireEvent.click(button(/API 2.*Outage/))
  details().getByText('Outage')
})

test('selection shows nullable response time, failed check and open incident', async () => {
  await openDashboard()
  fireEvent.click(button(/Payments API/))
  details().getByRole('heading', { name: 'Payments API' })
  expect(details().getByRole('strong').textContent).toBe('—')
  details().getByText('timeout')
  fireEvent.click(button(/Incidents/))
  details().getByText('Open')
})

test('filter and URL search combine and recover from no results', async () => {
  await openDashboard()
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'Outage' } })
  details().getByRole('heading', { name: 'Payments API' })
  const input = screen.getByRole('searchbox')
  fireEvent.change(input, { target: { value: 'auth' } })
  screen.getByText('No matching monitors.')
  fireEvent.change(input, { target: { value: 'PAYMENTS.EXAMPLE' } })
  details().getByRole('heading', { name: 'Payments API' })
})

test('loading then sanitized error and retry to empty dataset', async () => {
  const source = vi.fn().mockRejectedValueOnce(Error('private-marker')).mockResolvedValue([])
  render(<Dashboard source={source}/>)
  screen.getByRole('status')
  expect((await screen.findByRole('alert')).textContent).not.toContain('private-marker')
  fireEvent.click(button(/Retry/))
  await screen.findByText('No monitors available.')
})

test('blocked, missed and excluded results do not masquerade as failures', async () => {
  await openDashboard()
  fireEvent.click(button(/Search API/))
  details().getByText('Unapproved')
  details().getByText('No response times available.')
  expect(details().getAllByText('blocked').length).toBeGreaterThan(0)
  fireEvent.click(button(/Web Dashboard/))
  details().getByText('missed')
  details().getByText('Excluded · config changed')
})

test('incident closures distinguish recovery, archival and changed targets', async () => {
  const data = await demo()
  data[0].incidents.push({ ...data[0].incidents[0], id: 99, closure_reason: 'url_changed' })
  render(<Dashboard source={async () => data}/>)
  fireEvent.click(await screen.findByRole('button', { name: /Incidents/ }))
  details().getByText('Recovered')
  details().getByText('Closed · url changed')
  fireEvent.click(button(/Legacy Portal/))
  fireEvent.click(button(/Incidents/))
  details().getByText('Closed · monitor archived')
  expect(details().queryByText('Recovered')).toBeNull()
})

test('chart handles empty, single and equal zero values and irregular time gaps', async () => {
  const check = (id: number, value: number | null): Check => ({
    ...(template), id, completed_at: new Date(id * 1000).toISOString(), response_time_ms: value,
    result: value == null ? 'missed' : 'success', http_status: value == null ? null : 200,
  })
  const template = (await demo())[0].checks[0]
  const view = render(<Chart checks={[]}/>)
  screen.getByText('No response times available.')
  view.rerender(<Chart checks={[check(1, 0)]}/>)
  expect(screen.getByRole('img').textContent).toContain('0 ms')
  view.rerender(<Chart checks={[check(10, 0), check(2, null), check(0, 0)]}/>)
  const chart = screen.getByRole('img')
  expect(chart.textContent).toContain('00:00:00 UTC success 0 ms, 01-01 00:00:02 UTC missed —')
  expect(chart.querySelectorAll('circle')).toHaveLength(2)
  expect(chart.querySelector('path')).toBeNull()
  view.rerender(<Chart checks={[check(10, 0), check(2, 0), check(0, 0)]}/>)
  expect(chart.querySelectorAll('circle')[1].getAttribute('cx')).toBe('120')
  expect(chart.outerHTML).not.toMatch(/NaN|Infinity/)
})
