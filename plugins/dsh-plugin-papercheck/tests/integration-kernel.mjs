/**
 * Local integration after npm run build. Exercise the packaged kernel client,
 * assert persisted output and idempotence, and log only IDs and counts.
 */
import { randomUUID } from 'node:crypto'
import { resolve } from 'node:path'
import { setTimeout as sleep } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'
import { createKernelClient } from '../lib/kernel/client.js'

const sampleA = fileURLToPath(new URL('../../../tests/fixtures/lighting/园区照明跟踪报告-A.pdf', import.meta.url))
const { values } = parseArgs({
  options: {
    port: { type: 'string', default: '8765' },
    sample: { type: 'string', default: sampleA },
    'model-config-id': { type: 'string', default: 'rules-only' },
    'min-findings': { type: 'string' },
    'expect-count': { type: 'string' },
  },
})

function check(condition, message) {
  if (!condition) throw new Error(message)
}

function nonnegativeInteger(text, flag) {
  check(/^\d+$/.test(text) && Number.isSafeInteger(Number(text)), `invalid ${flag}`)
  return Number(text)
}

async function main() {
  const port = nonnegativeInteger(values.port, '--port')
  check(port > 0 && port <= 65535, 'invalid --port')
  const mode = values['model-config-id']
  check(['rules-only', 'server-env'].includes(mode), 'invalid --model-config-id')
  const exact = values['expect-count'] !== undefined
  check(!exact || values['min-findings'] === undefined, 'choose either --expect-count or --min-findings')
  const threshold = nonnegativeInteger(exact ? values['expect-count'] : values['min-findings'] ?? '1', 'finding count')
  check(exact || threshold > 0, 'use --expect-count 0 for a known clean document')

  const baseUrl = `http://127.0.0.1:${port}`
  const client = createKernelClient({ baseUrl, timeoutMs: 120_000 })
  const health = await fetch(`${baseUrl}/api/health`, { redirect: 'error', signal: AbortSignal.timeout(5_000) })
  check(health.ok, `kernel health HTTP ${health.status}`)
  const projectId = 'dsh-' + randomUUID()
  const project = await client.createProject('DSH integration test', projectId)
  check(project.projectId === projectId, 'unexpected project id')
  const request = {
    projectId,
    requestId: 'req-' + randomUUID(),
    file: resolve(values.sample),
    modelConfigId: mode === 'server-env' ? mode : '',
  }
  const task = await client.createReview(request)
  check(task.taskId && task.documentVersion && task.projectId === projectId, 'missing or mismatched task metadata')
  const { taskId, documentVersion } = task
  console.log(`projectId=${projectId} taskId=${taskId} version=${documentVersion} mode=${mode}`)
  await client.startReview(projectId, taskId)
  const deadline = Date.now() + 120_000
  let report = await client.getProgress(projectId, taskId)
  while (!['completed', 'partial', 'interrupted', 'failed'].includes(report.status)) {
    check(Date.now() < deadline, 'review timed out')
    await sleep(500)
    report = await client.getProgress(projectId, taskId, report.sequence)
  }
  check(['completed', 'partial'].includes(report.status), `unexpected review status ${report.status}`)
  check(report.resultId && report.taskId === taskId && report.documentVersion === documentVersion,
    'missing result id or mismatched progress')
  const replay = await client.createReview(request)
  check(replay.taskId === taskId && replay.documentVersion === documentVersion, 'duplicate submission created a different task')
  const result = await client.queryResult(projectId, taskId, report.resultId)
  check(result.resultId === report.resultId && result.taskId === taskId
    && result.projectId === projectId && result.documentVersion === documentVersion, 'mismatched result')
  const count = result.findingsCount
  check(Array.isArray(result.findings) && result.findings.length === count && count === report.findingsCount,
    'persisted result count differs from progress or detail rows')
  check(result.findings.every(row => row.id && row.reason && row.source), 'finding without ID or evidence')
  console.log(`status=${report.status} resultId=${result.resultId} findings=${count} errors=${result.errorCount} warnings=${result.warningCount}`)
  check(exact ? count === threshold : count >= threshold,
    `expected ${exact ? 'exactly' : 'at least'} ${threshold} findings, received ${count}`)
  console.log('PASS: kernel integration, persisted findings and idempotence')
}

main().catch(error => {
  console.error('FAIL: ' + error.message)
  process.exitCode = 1
})
