import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import process from 'node:process'
import vm from 'node:vm'

const file = new URL('../src/views/mySpace/MySpaceIndex.vue', import.meta.url)
const legacy = process.argv.includes('--legacy')
const source = legacy
  ? execFileSync('git', ['show', '4c74457:console-vue/src/views/mySpace/MySpaceIndex.vue'],
    { cwd: new URL('../../', import.meta.url), encoding: 'utf8' })
  : readFileSync(file, 'utf8')
const start = source.indexOf('\n', source.indexOf('const statsFormData = reactive'))
const script = source.slice(start, source.indexOf('</script>', start))
const requests = []
const target = { value: { gid: 'A', fullShortUrl: 'local/sample', enableStatus: 0 } }
const chart = { value: undefined }
const detail = { value: undefined }
const errors = []
const form = { current: 1, size: 10, startDate: '2026-05-01 00:00:00', endDate: '2026-05-01 23:59:59' }
function request(kind, options) {
  return new Promise((resolve, reject) => requests.push({ kind, options, resolve, reject }))
}
const link = { queryLinkStats: params => request('summary', params), queryLinkTable: params => request('page', params) }
const group = { queryGroupStats: params => request('groupSummary', params), queryGroupTable: params => request('groupPage', params) }
const api = vm.runInNewContext(script + '\n({ loadStats, changeTime, changePage,' +
  ' closeStats: typeof closeStats === "function" ? closeStats : null })', {
  API: { smallLinkPage: link, group },
  unwrap: result => result.name,
  chartsInfo: chart,
  tableInfo: detail,
  statsFormData: form,
  statsTarget: target,
  isGroup: { get value() { return Boolean(target.value?.group) } },
  ElMessage: { error: error => errors.push(error) }
})
function finish(index, name) { requests[index].resolve({ name }) }

const initial = api.loadStats()
finish(0, 'A summary')
finish(1, 'A page 1')
await initial
assert.equal(chart.value, 'A summary')
assert.equal(detail.value.name, 'A page 1')

const old = api.changePage({ current: 2, size: 10 })
const range = api.changeTime(['2026-05-02', '2026-05-03'])
const chartWhilePending = chart.value
const page = api.changePage({ current: 2, size: 10 })
assert.equal(requests[5].options.startDate, '2026-05-02 00:00:00')
assert.equal(requests[5].options.current, 2)
finish(5, 'B page 2')
await page
finish(4, 'B page 1')
finish(3, 'B summary')
await range
finish(2, 'A late page 2')
await old

if (legacy) {
  assert.equal(chartWhilePending, 'A summary')
  assert.equal(chart.value, 'A summary')
  assert.equal(detail.value.name, 'B page 2')
  console.log('REPRODUCED: previous range summary remained beside new range page 2')
} else {
  assert.equal(chartWhilePending, undefined)
  assert.equal(chart.value, 'B summary')
  assert.equal(detail.value.name, 'B page 2')
  const bad = api.changePage({ current: 3, size: 10 })
  const newer = api.changeTime(['2026-05-05', '2026-05-05'])
  requests[6].reject(new Error('outdated'))
  finish(7, 'C summary')
  finish(8, 'C page 1')
  await Promise.all([bad, newer])
  assert.deepEqual(errors, [])

  target.value = { gid: 'B', group: true }
  const openGroup = api.loadStats()
  assert.equal(requests[9].kind, 'groupSummary')
  api.closeStats()
  finish(9, 'closed summary')
  finish(10, 'closed page')
  await openGroup
  assert.equal(chart.value, undefined)
  assert.equal(detail.value, undefined)
  console.log('PASS: date/page ordering, delayed errors, target switch and close')
}
