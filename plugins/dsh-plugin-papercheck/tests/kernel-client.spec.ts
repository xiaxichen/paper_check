// dsh-plugin-papercheck vitest minimal tests (DSH01 scope):
// tool parameter schema + kernel client mock. DSH-adjacent runtime behavior
// (tool registry, jobs) is verified in the DSH repo PoC, not here.
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { createKernelClient, KernelClient, KernelError } from '../src/kernel/client.ts'
import { PAPERCHECK_REVIEW_PRESET, PAPERCHECK_REVIEW_PRESET_ID } from '../src/presets/papercheck.ts'

describe('createKernelClient loopback guard', () => {
  it('accepts 127.0.0.1', () => {
    expect(() => createKernelClient({ baseUrl: 'http://127.0.0.1:8765', timeoutMs: 1000 })).not.toThrow()
  })

  it('accepts localhost and ::1', () => {
    expect(() => createKernelClient({ baseUrl: 'http://localhost:8765', timeoutMs: 1000 })).not.toThrow()
    expect(() => createKernelClient({ baseUrl: 'http://[::1]:8765', timeoutMs: 1000 })).not.toThrow()
  })

  it('rejects non-loopback hosts (isolation red line)', () => {
    expect(() => createKernelClient({ baseUrl: 'http://10.0.0.5:8765', timeoutMs: 1000 })).toThrow(/loopback/)
    expect(() => createKernelClient({ baseUrl: 'http://example.com:8765', timeoutMs: 1000 })).toThrow(/loopback/)
  })

  it('rejects non-http protocols and invalid URLs', () => {
    expect(() => createKernelClient({ baseUrl: 'ftp://127.0.0.1:8765', timeoutMs: 1000 })).toThrow(/loopback/)
    expect(() => createKernelClient({ baseUrl: 'not a url', timeoutMs: 1000 })).toThrow(/valid URL/)
  })
})

describe('KernelClient HTTP behavior (mocked fetch)', () => {
  let fetchMock: ReturnType<typeof vi.fn>

  beforeEach(() => {
    fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  const jsonResponse = (body: unknown, status = 200) =>
    Promise.resolve({
      ok: status >= 200 && status < 300,
      status,
      text: () => Promise.resolve(JSON.stringify(body)),
    })

  it('createReview posts projectId/requestId/file and returns the record', async () => {
    const record = {
      projectId: 'proj-1',
      taskId: 'task-1',
      requestId: 'req-1',
      documentVersion: 'dv-1',
      originalName: 'sample.pdf',
      sourcePath: '/tmp/sample.pdf',
      sourceSha256: 'abc',
      sizeBytes: 10,
      format: 'pdf',
      status: 'queued',
      createdAt: '2026-12-25T00:00:00Z',
      modelConfigId: '',
    }
    fetchMock.mockReturnValueOnce(jsonResponse(record, 201))
    const client = new KernelClient(new URL('http://127.0.0.1:8765'), 5000)
    const result = await client.createReview({ projectId: 'proj-1', requestId: 'req-1', file: '/tmp/sample.pdf' })
    expect(result.taskId).toBe('task-1')
    expect(result.status).toBe('queued')
    const [url, init] = fetchMock.mock.calls[0] as [URL, RequestInit]
    expect(url.pathname).toBe('/api/reviews')
    expect(init.method).toBe('POST')
    expect(JSON.parse(String(init.body))).toMatchObject({ projectId: 'proj-1', requestId: 'req-1', file: '/tmp/sample.pdf' })
  })

  it('createProject posts name and optional projectId', async () => {
    fetchMock.mockReturnValueOnce(jsonResponse({ projectId: 'proj-9', name: 'demo' }, 201))
    const client = new KernelClient(new URL('http://127.0.0.1:8765'), 5000)
    const result = await client.createProject('demo', 'proj-9')
    expect(result['projectId']).toBe('proj-9')
    const [, init] = fetchMock.mock.calls[0] as [URL, RequestInit]
    expect(JSON.parse(String(init.body))).toEqual({ projectId: 'proj-9', name: 'demo' })
  })

  it('startReview posts projectId and taskId', async () => {
    fetchMock.mockReturnValueOnce(jsonResponse({ status: 'indexing' }))
    const client = new KernelClient(new URL('http://127.0.0.1:8765'), 5000)
    await client.startReview('proj-1', 'task-1')
    const [url, init] = fetchMock.mock.calls[0] as [URL, RequestInit]
    expect(url.pathname).toBe('/api/reviews/start')
    expect(JSON.parse(String(init.body))).toEqual({ projectId: 'proj-1', taskId: 'task-1' })
  })

  it('getProgress encodes projectId and afterSequence in the query', async () => {
    fetchMock.mockReturnValueOnce(jsonResponse({
      projectId: 'proj-1',
      taskId: 'task-1',
      documentVersion: 'dv-1',
      status: 'reviewing',
      sequence: 3,
      events: [],
      coverage: {},
      executionSummary: { total: 2, completed: 1, failed: 0, pending: 1 },
      findingsCount: 0,
    }))
    const client = new KernelClient(new URL('http://127.0.0.1:8765'), 5000)
    const report = await client.getProgress('proj-1', 'task-1', 2)
    const [url] = fetchMock.mock.calls[0] as [URL]
    expect(url.pathname).toBe('/api/reviews/task-1/progress')
    expect(url.searchParams.get('projectId')).toBe('proj-1')
    expect(url.searchParams.get('afterSequence')).toBe('2')
    expect(report.status).toBe('reviewing')
    expect(report.executionSummary.completed).toBe(1)
  })

  it('queryResult encodes tier and returns the result body', async () => {
    fetchMock.mockReturnValueOnce(jsonResponse({ resultId: 'res-1', findingsCount: 0, findings: [] }))
    const client = new KernelClient(new URL('http://127.0.0.1:8765'), 5000)
    const result = await client.queryResult('proj-1', 'task-1', 'res-1', 'strict')
    const [url] = fetchMock.mock.calls[0] as [URL]
    expect(url.pathname).toBe('/api/reviews/task-1/results/res-1')
    expect(url.searchParams.get('tier')).toBe('strict')
    expect(result.resultId).toBe('res-1')
  })

  it('maps kernel error bodies to KernelError with the kernel code', async () => {
    fetchMock.mockReturnValueOnce(jsonResponse({
      error: { code: 'request_conflict', message: 'requestId 已绑定另一份稿件' },
    }, 409))
    const client = new KernelClient(new URL('http://127.0.0.1:8765'), 5000)
    await expect(client.createReview({ projectId: 'p', requestId: 'r', file: '/f' })).rejects.toMatchObject({
      code: 'request_conflict',
      httpStatus: 409,
    })
  })

  it('maps network failures to KernelError with code NETWORK', async () => {
    fetchMock.mockRejectedValueOnce(new Error('ECONNREFUSED'))
    fetchMock.mockRejectedValueOnce(new Error('ECONNREFUSED'))
    const client = new KernelClient(new URL('http://127.0.0.1:8765'), 5000)
    await expect(client.createProject('demo')).rejects.toBeInstanceOf(KernelError)
    await expect(client.createProject('demo')).rejects.toMatchObject({ code: 'NETWORK' })
  })
})

describe('review agent preset constants', () => {
  it('exposes the stable preset id used by host.patch.yml', () => {
    expect(PAPERCHECK_REVIEW_PRESET_ID).toBe('papercheck-review')
    expect(PAPERCHECK_REVIEW_PRESET.id).toBe('papercheck-review')
    expect(PAPERCHECK_REVIEW_PRESET.order).toBe(90)
  })
})