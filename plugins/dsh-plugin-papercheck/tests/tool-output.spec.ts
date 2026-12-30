import { afterEach, describe, expect, it, vi } from 'vitest'
import { createKernelClient } from '../src/kernel/client.ts'
import { defineReviewTool, defineResumeTool } from '../src/tools/review.ts'
import { defineProgressTool } from '../src/tools/progress.ts'

// Exercise the actual handler functions without starting an external DSH host.
vi.mock('@deepseek-ai/dsh-tools', () => ({
  defineTool: (tool: unknown) => tool,
  ToolArgsError: Error,
}))
vi.mock('@deepseek-ai/dsh-llm', () => ({ HarnessError: Error }))

type Tool = { execute(args: Record<string, unknown>, exec?: unknown): Promise<Record<string, unknown>> }
const kernel = createKernelClient({ baseUrl: 'http://127.0.0.1:8765', timeoutMs: 1000 })
const knobs = { pollIntervalMs: 10, pollTimeoutMs: 2000 }
const secret = 'confidential-text-123'
const identity = { projectId: 'p1', taskId: 't1', documentVersion: 'v1' }
const input = { modelConfigId: 'server-env', projectId: 'p1', requestId: 'r1', file: '/tmp/' + secret + '.pdf' }
const created = {
  ...identity, ...input, status: 'queued', format: 'pdf', originalName: secret, sourceSha256: secret,
}
const done = {
  ...identity, status: 'completed', resultId: 'z1', sequence: 2, findingsCount: 3,
  events: [{ sequence: 2, eventType: 'unit_complete', data: { excerpt: secret } }],
  executionSummary: { total: 1, completed: 1, failed: 0, pending: 0, data: secret },
  coverage: { excerpt: secret }, findings: [{ reason: secret }],
}
function mockKernel(...records: unknown[]) {
  const fetchMock = vi.fn()
  for (const row of records) fetchMock.mockResolvedValueOnce(Response.json(row))
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}
afterEach(() => vi.unstubAllGlobals())

describe('DSH tool disclosure and model opt-in', () => {
  it.each(['report.docx', '/tmp/directory/', '/tmp/data.csv', 'https://example.com/report.pdf'])(
    'rejects %s before any request', async file => {
      const fetchMock = mockKernel()
      const tool = defineReviewTool(kernel, undefined, knobs) as unknown as Tool
      await expect(tool.execute({ ...input, file })).rejects.toThrow()
      expect(fetchMock).not.toHaveBeenCalled()
    },
  )

  it.each([undefined, '', 'rules-only'])('refuses an unselected or retired route (%s) before fetching',async mode=>{
    const calls=mockKernel()
    const tool=defineReviewTool(kernel,undefined,knobs) as unknown as Tool
    await expect(tool.execute({...input,modelConfigId:mode})).rejects.toThrow()
    expect(calls).not.toHaveBeenCalled()
  })
  it.each([['server-env','server-env']])(
    'selects %s, keeps source and internal events private', async (mode, expected) => {
      const preflight = mode === 'server-env'
      const fetchMock = mockKernel(...preflight ? [{ok: true}] : [], {...created, modelConfigId:expected}, done, done)
      const tool = defineReviewTool(kernel, undefined, knobs) as unknown as Tool
      const response = await tool.execute({ ...input, modelConfigId: mode })
      if (preflight) {
        expect(fetchMock.mock.calls[0][0].pathname).toBe('/api/model/test')
        expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({modelConfigId:'server-env'})
      }
      const init = fetchMock.mock.calls[preflight ? 1 : 0][1] as RequestInit
      expect(JSON.parse(String(init.body)).modelConfigId).toBe(expected)
      expect(init.redirect).toBe('error')
      expect(JSON.stringify(response)).not.toContain(secret)
      expect(response).toMatchObject({ status: 'completed', resultId: 'z1', progress: { findingsCount: 3 } })
    },
  )

  it('returns only per-tier counts even if the kernel sends the complete result', async () => {
    mockKernel(done, {
      ...done, findingsCount: 1, header: { originalName: secret }, errorCount: 1, warningCount: 0,
    })
    const tool = defineProgressTool(kernel) as unknown as Tool
    const response = await tool.execute({ ...identity, resultId: 'z1', tier: 'standard' })
    expect(JSON.stringify(response)).not.toContain(secret)
    expect(response.result).toEqual({
      resultId: 'z1', tier: 'standard', findingsCount: 1, errorCount: 1, warningCount: 0,
    })
    expect(response.events).toEqual([{ sequence: 2, type: 'unit_complete' }])
    expect(response.findingsCount).toBe(3)
  })

  it('shows 3 of 4 targets, never the 1/1 worker count or evidence',async()=>{
    const fullReview={groups:{main:{total:4,confirmed:3,data:secret},synthesis:{total:1,confirmed:0},
      material:{total:0,confirmed:0},other:{total:99,confirmed:99}},
      gaps:[{excerpt:secret}],items:[{status:'pending'},{status:'manual'},{status:'confirmed'}],
      priorReview:{total:10,confirmed:1,pendingIds:[secret]}}
    mockKernel({...done,status:'partial',coverage:{fullReview}})
    const def=defineProgressTool(kernel)
    const result=await (def as unknown as Tool).execute({projectId:'p1',taskId:'t1'})
    expect(result.itemCoverage).toEqual({groups:{main:{total:4,confirmed:3},synthesis:{total:1,confirmed:0},
      priorReview:{total:10,confirmed:1}},readingGaps:1,pending:1,manual:1})
    const display=JSON.stringify((def as any).output.render({},result))
    expect(display).toContain('主稿 3/4')
    expect(display).toContain('已有意见 1/10')
    expect(display).not.toContain('1/1 completed')
    expect(JSON.stringify(result)+display).not.toContain(secret)
  })

  it('admits null exactly once and skips the result request for a progress-only call', async () => {
    const fetchMock = mockKernel({ ...done, status: 'reviewing', resultId: null })
    const def = defineProgressTool(kernel)
    const tool = def as unknown as Tool
    const output = await tool.execute({ projectId: 'p1', taskId: 't1' })
    expect(output.resultId).toBeNull()
    expect(output.result).toBeNull()
    expect(JSON.stringify(output)).not.toContain(secret)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(def).toMatchObject({ output: { schema: { properties: { result: { type: 'json' } } } } })
    expect(defineReviewTool(kernel, undefined, knobs)).toMatchObject({
      output: { schema: { properties: { progress: { type: 'json' } } } },
    })
  })

  it('omits unresolved result IDs when review startup responds before completion', async () => {
    const running = { ...done, status: 'reviewing', resultId: null }
    mockKernel({ok:true},created, running, running)
    const tool = defineReviewTool(kernel, undefined, knobs) as unknown as Tool
    const output = await tool.execute(input)
    expect(output).not.toHaveProperty('resultId')
    expect(output.progress).toMatchObject({ resultId: null, status: 'reviewing' })
  })

  it('omits event data and excerpts from background job output', async () => {
    mockKernel({ok:true},created, done, done)
    const append = vi.fn()
    const updateProgress = vi.fn()
    const start = vi.fn(() => 'job-id')
    const tool = defineReviewTool(kernel, { start } as never, knobs) as unknown as Tool
    const response = await tool.execute({ ...input, run_in_background: true }, { signal: new AbortController().signal })
    const spec = (start.mock.calls as unknown[][])[0][0] as {
      run(job: unknown): { done: Promise<unknown> }
    }
    const outcome = await spec.run({ id: 'job-id', append, updateProgress }).done
    expect(outcome).toMatchObject({ status: 'completed' })
    expect(JSON.stringify([response, outcome, append.mock.calls, updateProgress.mock.calls])).not.toContain(secret)
  })

  it('keeps untrusted error details out of user-visible exceptions', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      Response.json({ error: { code: 'io_error', message: secret } }, { status: 400 }),
    ))
    await expect(kernel.getProgress('p1', 't1')).rejects.toMatchObject({
      code: 'io_error', httpStatus: 400, message: expect.not.stringContaining(secret),
    })
  })
})

describe('long-running kernel review', () => {
  const short = createKernelClient({ baseUrl: 'http://127.0.0.1:8765', timeoutMs: 10 })
  const reviewing = { ...done, status: 'reviewing', resultId: null, findingsCount: 0 }
  function untilTimeout(_url: URL, init: RequestInit): Promise<never> {
    const signal = init.signal!
    return new Promise((_, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    })
  }

  it('returns the saved task and latest progress after a synchronous start timeout', async () => {
    const fetchMock = mockKernel({ok:true},created)
      .mockImplementationOnce(untilTimeout)
      .mockResolvedValueOnce(Response.json(reviewing))
    const tool = defineReviewTool(short, undefined, knobs) as unknown as Tool
    const response = await tool.execute(input)
    expect(response).toMatchObject({ ...identity, status: 'reviewing', progress: { findingsCount: 0 } })
    expect(response).not.toHaveProperty('resultId')
    expect(fetchMock.mock.calls.map(([url]) => url.pathname)).toEqual([
      '/api/model/test', '/api/reviews', '/api/reviews/start', '/api/reviews/t1/progress',
    ])
  })

  it('continues polling after start times out in a background job, without resubmission', async () => {
    const fetchMock = mockKernel({ok:true},created)
      .mockImplementationOnce(untilTimeout)
      .mockResolvedValueOnce(Response.json(reviewing))
      .mockResolvedValueOnce(Response.json(done))
    const start = vi.fn(() => 'job-id')
    const tool = defineReviewTool(short, { start } as never, knobs) as unknown as Tool
    await tool.execute({ ...input, run_in_background: true }, { signal: new AbortController().signal })
    const spec = (start.mock.calls as unknown[][])[0][0] as {
      run(job: unknown): { done: Promise<unknown> }
    }
    const outcome = await spec.run({ id: 'job-id', append: vi.fn(), updateProgress: vi.fn() }).done
    expect(outcome).toMatchObject({ status: 'completed', result: expect.stringContaining('resultId=z1') })
    expect(fetchMock.mock.calls.map(([url]) => url.pathname)).toEqual([
      '/api/model/test', '/api/reviews', '/api/reviews/start', '/api/reviews/t1/progress', '/api/reviews/t1/progress',
    ])
  })

  it('retains the progress request deadline and propagates actual start rejections', async () => {
    const fetchMock = mockKernel().mockImplementationOnce(untilTimeout)
    await expect(short.getProgress('p1', 't1')).rejects.toMatchObject({ code: 'TIMEOUT' })
    fetchMock.mockResolvedValueOnce(Response.json({ok:true})).mockResolvedValueOnce(Response.json(created))
      .mockResolvedValueOnce(Response.json({ error: { code: 'invalid_request' } }, { status: 400 }))
    const tool = defineReviewTool(short, undefined, knobs) as unknown as Tool
    await expect(tool.execute(input)).rejects.toMatchObject({ code: 'invalid_request', httpStatus: 400 })
    expect(fetchMock).toHaveBeenCalledTimes(4)
  })
})

describe('Rechecking a partial delegated review',()=>{
  const user = (text:string,owner='parent')=>({
    agent:{id:owner,session:{snapshotEvents:()=>[{type:'user/message',data:{
      source:{kind:'user'},content:[{type:'text',text}]
    }}]}},signal:new AbortController().signal,toolStep:{}
  })
  const request={...identity,action:'repair',resultId:'z1',modelConfigId:'dsh-agent'}
  const text='补查 t1 z1\nmode=dsh-agent'
  function example(){
    const grant={...identity,mode:'dsh-agent',partialResult:'z1',origin:'mock',owner:'parent',
      binding:{port:19121,signature:'fake'}}
    const paused = new Map([['t1',grant]])
    const next={...done,taskId:'t2',documentVersion:'v2',resultId:'z2'}
    const partial={...done,status:'partial',coverage:{fullReview:{groups:{main:{total:4,confirmed:3}},
      items:[{status:'pending'}],gaps:[]}}}
    const lease={modelConfigId:'session-pinned',close:vi.fn(async()=>{})}
    const open=vi.fn(async()=>lease)
    const api={origin:'mock',getProgress:vi.fn(async(_:string,id:string)=>id==='t1'?partial:next),
      startReview:vi.fn(async()=>({})),resumeReview:vi.fn(),repairReview:vi.fn(async()=>({
        projectId:'p1',taskId:'t2',documentVersion:'v2',status:'queued',modelConfigId:lease.modelConfigId,repairOf:'t1'
      }))}
    const tool=defineResumeTool(()=>api as never,{...knobs,paused,delegation:{enabled:true,open}} as never) as unknown as Tool
    return {paused,tool,api,lease,partial,open}
  }
  it.each(['恢复 t1 z1\nmode=dsh-agent','补查 t1 z1\nmode=server-env','补查 t1 z100\nmode=dsh-agent',
    '补查 t1 z1','先别补查 t1 z1\nmode=dsh-agent','补查 other z1\nmode=dsh-agent'])('refuses an unbound request %#',async prompt=>{
    const {tool,api,paused,open}=example()
    await expect(tool.execute(request,user(prompt))).rejects.toThrow()
    expect(paused.has('t1')).toBe(true)
    expect(api.getProgress).not.toHaveBeenCalled()
    expect(open).not.toHaveBeenCalled()
  })
  it('preserves the route and uses a new task and version once only',async()=>{
    const {tool,api,paused,open,lease}=example()
    await expect(tool.execute(request,user(text,'another'))).rejects.toThrow()
    await expect(tool.execute({...request,documentVersion:'v0'},user(text))).rejects.toThrow()
    const result=await tool.execute(request,user(text))
    expect(result).toMatchObject({taskId:'t2',documentVersion:'v2',resultId:'z2',status:'completed'})
    expect(api.repairReview).toHaveBeenCalledWith('p1','t1','v1','z1','session-pinned')
    expect(api.startReview).toHaveBeenCalledTimes(1)
    expect(api.resumeReview).not.toHaveBeenCalled()
    expect(lease.close).toHaveBeenCalled()
    await expect(tool.execute(request,user(text))).rejects.toThrow()
    expect(open).toHaveBeenCalledTimes(1)
    expect(paused.size).toBe(0)
    expect(JSON.stringify(result)).not.toContain(secret)
  })
  it('does not send anything when a person has already taken the remaining item',async()=>{
    const {partial,tool,open,api}=example()
    partial.coverage.fullReview.items[0].status='manual'
    await expect(tool.execute(request,user(text))).rejects.toThrow()
    expect(open).not.toHaveBeenCalled()
    expect(api.repairReview).not.toHaveBeenCalled()
  })
})
