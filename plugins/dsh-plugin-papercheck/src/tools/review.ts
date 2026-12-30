/**
 * `papercheck_review` tool: create a review task in the local papercheck kernel
 * and optionally drive it to a terminal status through a background job.
 *
 * Isolation constraints honoured here: the tool passes the manuscript's local
 * path and identifiers only — it never reads file bytes. Kernel calls stay
 * loopback (enforced by the client). No manuscript content enters tool output;
 * only identifiers, status, and counts are returned (model-visible ⟺ logged
 * stays within the minimal-content rule).
 * @module dsh-plugin-papercheck/tools/review
 */

import { defineTool, ToolArgsError } from '@deepseek-ai/dsh-tools'
import { HarnessError } from '@deepseek-ai/dsh-llm'
import type { JobRegistry, JobSpec } from '@deepseek-ai/dsh-jobs'
import type { JsonValue } from '@deepseek-ai/dsh-util-values'
import { KernelError, type KernelClient, type ProgressReport, type ReviewRecord } from '../kernel/client.ts'
import { coverageText, progressSummary } from './summary.ts'
import { checkSelection, exactKeys, latestRequest, selectedMode } from './delivery.ts'
import type { Delegations, ReviewLease, RelayBinding } from '../kernel/delegation.ts'
import { setTimeout as wait } from 'node:timers/promises'

/** Canonical output of `papercheck_review` (foreground and background). */
export interface ReviewOutput {
  readonly kind: 'accepted' | 'background'
  readonly projectId: string
  readonly taskId: string
  readonly documentVersion: string
  readonly status: string
  readonly requestId: string
  readonly format: string
  readonly resultId?: string
  readonly jobId?: string
  readonly progress?: JsonValue
}

declare module '@deepseek-ai/dsh-jobs/view' {
  interface JobKindMap {
    papercheck: 'papercheck'
  }
}

/** Plugin config slice consumed by the review tool. */
export interface ReviewToolConfig {
  readonly pollIntervalMs: number
  readonly pollTimeoutMs: number
  readonly delegation?: Delegations
  readonly paused?: Map<string, Checkpoint>
}

type Identity = Pick<ReviewRecord,'projectId'|'taskId'|'documentVersion'>
type Mode = 'dsh-agent' | 'server-env'
type Checkpoint = Identity & {partialResult?:string, mode: Mode, origin: string, owner?: string, binding?: RelayBinding}
type RunOptions = {mode: Mode, owner?: string, lease?: ReviewLease, resumeSequence?: number}

const TERMINAL_STATUSES = new Set(['completed', 'partial', 'failed', 'interrupted'])

// POST /start waits for the entire review. Losing its response to the HTTP
// deadline leaves the worker running; use GET /progress, never replay POST.
async function startOnce(kernel: KernelClient, record: Identity, signal?: AbortSignal, resumeModelId?: string): Promise<void> {
  try {
    if (resumeModelId !== undefined) await kernel.resumeReview(record.projectId, record.taskId, resumeModelId, signal)
    else await kernel.startReview(record.projectId, record.taskId, signal)
  } catch (error) {
    if (!(error instanceof KernelError && error.httpStatus === 0 && error.code === 'TIMEOUT')) throw error
  }
}

/**
 * Build the `papercheck_review` tool definition.
 * @param source - loopback-validated kernel client or per-invocation factory.
 * @param jobs - job registry when a background-job provider is composed.
 * @param config - polling knobs.
 * @returns the tool definition ready for `ctx.tools.register`.
 */
export function defineReviewTool(
  source: KernelClient | (() => KernelClient),
  jobs: JobRegistry | undefined,
  config: ReviewToolConfig,
) {
  return defineTool({
    name: 'papercheck_review',
    description:
      'Create a document-review task in the local papercheck kernel for one manuscript file '
      + '(local absolute path; the kernel makes its own read-only snapshot — this tool never reads the file). '
      + 'Returns projectId, taskId, documentVersion, and status. Set run_in_background to drive the task '
      + 'to a terminal status in a background job. Check status with papercheck_progress.',
    parameters: {
      projectId: { type: 'string', required: true, description: 'Existing papercheck project identifier.' },
      requestId: {
        type: 'string',
        required: true,
        description: 'Idempotency key for this submission; resending the same requestId with the same file returns the original task.',
      },
      file: {
        type: 'string',
        required: true,
        description: 'Absolute local path of the manuscript file (PDF or DOCX).',
      },
      modelConfigId: {
        type: 'string',
        required:true, enum: ['server-env', 'dsh-agent'],
        description: 'Require a separate user-authored mode=server-env or mode=dsh-agent line for this file. DSH child sessions retain excerpts. Never pass credentials.',
      },
      start: { type: 'boolean', description: 'Start the review immediately after creation (default true).' },
      run_in_background: {
        type: 'boolean',
        description: 'Run start+poll in a background job and return the job id immediately.',
      },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          kind: { type: 'string', required: true },
          projectId: { type: 'string', required: true },
          taskId: { type: 'string', required: true },
          documentVersion: { type: 'string', required: true },
          status: { type: 'string', required: true },
          requestId: { type: 'string', required: true },
          format: { type: 'string', required: true },
          resultId: { oneOf: [{ type: 'string' }, { type: 'null' }] },
          jobId: { oneOf: [{ type: 'string' }, { type: 'null' }] },
          progress: { type: 'json' },
        },
      },
      render: (_args, value) => {
        const v = value as ReviewOutput
        const lines = [
          `papercheck review accepted: projectId=${v.projectId} taskId=${v.taskId} documentVersion=${v.documentVersion}`,
          `status=${v.status} format=${v.format}`,
        ]
        if (v.kind === 'background') lines.push(`background job started: jobId=${v.jobId} (check with papercheck_progress)`)
        const progress = v.progress as ReturnType<typeof progressSummary>|null|undefined
        if (progress != null) {
          lines.push('status='+progress.status+' · '+coverageText(progress.itemCoverage)+' · findings='+progress.findingsCount)
          if (!TERMINAL_STATUSES.has(v.status)) lines.push('Check this task with papercheck_progress. Do not submit it again.')
        }
        if (v.resultId !== undefined && v.resultId !== null) lines.push(`resultId=${v.resultId} (query with papercheck_progress)`)
        return [{ type: 'text', text: lines.join('\n') }]
      },
    },
    async execute(args, exec): Promise<ReviewOutput> {
      exactKeys(args,['projectId','requestId','file','modelConfigId','start','run_in_background'])
      if (!args.file.startsWith('/') || args.file.startsWith('//')) {
        throw new ToolArgsError(['file must be an absolute local path'])
      }
      if (!/\.(?:pdf|docx)$/i.test(args.file) || args.file.includes('\0')) {
        throw new ToolArgsError(['file must select a single PDF or DOCX manuscript'])
      }
      if (args.requestId.trim().length === 0) {
        throw new ToolArgsError(['requestId must be a non-empty string'])
      }
      const mode = args.modelConfigId
      if (mode !== 'server-env' && mode !== 'dsh-agent') {
        throw new ToolArgsError(['Select and authorize mode=server-env or mode=dsh-agent for this review.'])
      }
      checkSelection(exec, args.file, mode)
      exec?.signal.throwIfAborted()
      if (args.run_in_background && !jobs) {
        throw new HarnessError('Background execution requires the DSH job registry', 'PAPERCHECK_BACKGROUND_UNAVAILABLE')
      }
      if (mode === 'dsh-agent' && (args.start === false || !config.delegation?.enabled)) {
        throw new ToolArgsError(['Enable the DSH provider and model in the Host and start the review immediately'])
      }
      const kernel = typeof source === 'function' ? source() : source
      if (mode === 'server-env') await kernel.preflightServer()
      const lease = mode === 'dsh-agent' ? await config.delegation!.open(kernel, exec.agent, exec.signal) : undefined
      let ownedByJob = false
      try {
        const modelConfigId = mode === 'server-env' ? mode : lease?.modelConfigId
        if (!modelConfigId) throw new ToolArgsError(['The selected model session is unavailable.'])
        const record = await kernel.createReview({
          projectId: args.projectId,
          requestId: args.requestId,
          file: args.file,
          modelConfigId,
        })
        if (record.projectId !== args.projectId || record.requestId !== args.requestId) {
          throw new ToolArgsError(['Review identity mismatch'])
        }
        if (args.start === false || record.status !== 'queued') return toOutput(record, 'accepted')
        // A replay of a queued request must never silently select a different model.
        if ((record.modelConfigId ?? '') !== modelConfigId) throw new ToolArgsError(['Review already uses a different model configuration'])
        exec?.signal.throwIfAborted()
        if (args.run_in_background && jobs) {
          const spec: JobSpec = {
            kind: 'papercheck',
            label: `papercheck review ${record.taskId}`,
            description: `Review ${record.taskId}. Cancel requests a safe pause in the kernel.`,
            ...(exec.agent !== undefined ? { owner: exec.agent.id } : {}),
            toolCall: { callId: exec.callId, rootCallId: exec.rootCallId },
            run: (job) => runReviewToTerminal(kernel, config, record, job, {mode, lease, owner:exec.agent?.id}),
          }
          const jobId = jobs.start(spec)
          ownedByJob = true
          return { ...toOutput(record, 'background'), jobId }
        }
        if (lease) {
          // Keep this task's short-lived relay alive even if POST /start exceeds its HTTP deadline.
          const run = runReviewToTerminal(kernel,config,record,{append:()=>{},updateProgress:()=>{}},{mode,lease,owner:exec.agent?.id})
          exec.signal.addEventListener('abort', run.cancel, {once:true})
          try { await run.done } finally { exec.signal.removeEventListener('abort', run.cancel) }
        } else {
          await startOnce(kernel, record, exec?.signal)
        }
        const progress = await kernel.getProgress(record.projectId, record.taskId, 0)
        checkIdentity(record, progress)
        return {
          ...toOutput(record, 'accepted'),
          status: progress.status,
          ...(progress.resultId ? { resultId: progress.resultId } : {}),
          progress: progressSummary(progress),
        }
      } finally {
        if (!ownedByJob) await lease?.close()
      }
    },
  })
}

function checkIdentity(record: Identity, progress: ProgressReport) {
  if (record.projectId !== progress.projectId || record.taskId !== progress.taskId
    || record.documentVersion !== progress.documentVersion) throw new ToolArgsError(['Review identity mismatch'])
}

/** Resume a job paused by this Host. The backend still verifies the snapshot and model binding. */
export function defineResumeTool(source: () => KernelClient, config: ReviewToolConfig) {
  const running = new Set<string>()
  return defineTool({
    name:'papercheck_resume',
    description:'Resume an interrupted papercheck job owned by this session. With action=repair create a new round for missing targets of a partial result only. Requires user lines "补查 <taskId> <resultId>" and "mode=<original mode>".',
    parameters:{
      projectId:{type:'string',required:true},
      taskId:{type:'string',required:true},
      documentVersion:{type:'string',required:true},
      modelConfigId:{type:'string',required:true,enum:['server-env','dsh-agent']},
      action:{type:'string',enum:['resume','repair']},
      resultId:{type:'string',description:'Required only for repair of the selected partial result.'},
    },
    output:{
      schema:{type:'object',additionalProperties:false,properties:{
        projectId:{type:'string',required:true},
        taskId:{type:'string',required:true},
        documentVersion:{type:'string',required:true},
        status:{type:'string',required:true},
        sequence:{type:'number',required:true},
        itemCoverage:{type:'json'},
        resultId:{oneOf:[{type:'string'},{type:'null'}]},
      }},
      render:(_, receipt) => [{type:'text',text:JSON.stringify(receipt)}],
    },
    async execute(args,exec) {
      exactKeys(args,['projectId','taskId','documentVersion','modelConfigId','action','resultId'])
      const kernel=source()
      const {projectId,taskId,documentVersion,modelConfigId:mode}=args
      const saved=config.paused?.get(taskId)
      const repair=args.action==='repair'
      if ((args.action!==undefined && !['resume','repair'].includes(args.action)) ||
          (repair ? !args.resultId || args.resultId!==saved?.partialResult : args.resultId!==undefined || !!saved?.partialResult))
        throw new ToolArgsError(['Select an interrupted task or the exact partial result to repair.'])
      if ((mode !== 'server-env' && mode !== 'dsh-agent') || !saved || saved.projectId !== projectId || saved.documentVersion !== documentVersion || saved.mode !== mode
        || saved.owner !== exec.agent?.id || saved.origin !== kernel.origin || running.has(taskId)
        || (mode==='dsh-agent' && (!saved.binding || !config.delegation?.enabled))) {
        throw new ToolArgsError(['No matching paused review in this session. The previous version is preserved.'])
      }
      if (repair && (!saved.owner || !latestRequest(exec.agent)?.content.some(block => block.type==='text'
          && selectedMode(block.text,mode) && block.text.split(/\r?\n/).some(line=>{
            const [intent,tid,rid,...extra]=line.trim().split(/\s+/)
            return /^(?:补查|repair)$/i.test(intent) && tid===taskId && rid===args.resultId && !extra.length
          })))) throw new ToolArgsError(['Confirm the exact task, partial result and original mode to recheck missing targets.'])
      if (!repair && exec.toolStep && !latestRequest(exec.agent)?.content.some(block => block.type==='text'
        && /恢复|继续|resume/i.test(block.text) && block.text.includes(taskId) && selectedMode(block.text,mode))) {
        throw new ToolArgsError(['The user must confirm the task and original mode to resume'])
      }
      running.add(taskId)
      let lease: ReviewLease | undefined
      try {
        const state = await kernel.getProgress(projectId,taskId,0,exec.signal)
        checkIdentity(saved, state)
        if (repair) {
          if (state.status!=='partial' || state.resultId!==args.resultId || !progressSummary(state).itemCoverage?.pending)
            throw new ToolArgsError(['The selected partial result has no matching pending targets.'])
        } else if (state.status !== 'interrupted') throw new ToolArgsError(['This review is not paused'])
        if (mode === 'dsh-agent') lease=await config.delegation!.open(kernel,exec.agent,exec.signal,saved.binding)
        if (mode === 'server-env') await kernel.preflightServer()
        exec.signal.throwIfAborted()
        let identity:Identity = saved
        if (repair) {
          const configId = mode==='server-env' ? mode : lease?.modelConfigId
          if (!configId || !args.resultId) throw new ToolArgsError(['The original model route is unavailable.'])
          // A supplemental round allocates an immutable child. Consume the
          // checkpoint exactly once even if the HTTP response is lost.
          config.paused?.delete(taskId)
          const record = await kernel.repairReview(projectId,taskId,documentVersion,args.resultId,configId)
          if (record.projectId!==projectId || record.repairOf!==taskId || record.modelConfigId!==configId ||
              record.status!=='queued' || !record.taskId || record.taskId===taskId || !record.documentVersion)
            throw new ToolArgsError(['Repair acknowledgement mismatch. Check the local history.'])
          identity={projectId,taskId:record.taskId,documentVersion:record.documentVersion}
        }
        const job=runReviewToTerminal(kernel, config, identity, {append:()=>{},updateProgress:()=>{}},
          {mode,owner:saved.owner,lease,resumeSequence:repair?undefined:state.sequence})
        exec.signal.addEventListener('abort',job.cancel,{once:true})
        if (exec.signal.aborted) job.cancel()
        try { await job.done } finally { exec.signal.removeEventListener('abort',job.cancel) }
        const progress=await kernel.getProgress(projectId,identity.taskId)
        checkIdentity(identity,progress)
        if (!repair && progress.status==='interrupted' && progress.sequence<=state.sequence) {
          throw new ToolArgsError(['Resume rejected. Verify the original version and model route.'])
        }
        return {projectId,taskId:identity.taskId,documentVersion:identity.documentVersion,status:progress.status,
                sequence:progress.sequence,itemCoverage:progressSummary(progress).itemCoverage,resultId:progress.resultId ?? null}
      } finally {
        running.delete(taskId)
        await lease?.close()
      }
    },
  })
}

type Outcome = {status: 'completed' | 'killed' | 'failed', detail: string, result?: string}

/** POST /start is synchronous. Poll concurrently, including while it is still in flight.
 * A DSH kill is acknowledged as paused only after the kernel persists "interrupted". */
function runReviewToTerminal(
  kernel: KernelClient, config: ReviewToolConfig, record: Identity,
  job: {append(text: string): void, updateProgress(line: string): void}, options: RunOptions,
) {
  const startController = new AbortController()
  const wake = new AbortController()
  const deadline = Date.now() + config.pollTimeoutMs
  const {projectId, taskId} = record
  const {mode,lease,owner,resumeSequence} = options
  let cancelled = false
  let interruptRequested = false
  let startFailed = false

  const resumeModelId = resumeSequence === undefined ? undefined : (lease?.modelConfigId ?? (mode === 'server-env' ? 'server-env' : ''))
  const started = startOnce(kernel, record, startController.signal, resumeModelId).catch(() => { startFailed = true })
  async function poll(): Promise<Outcome> {
    let afterSequence = 0
    while (Date.now() < deadline) {
      let report: ProgressReport
      try {
        report = await kernel.getProgress(projectId,taskId,afterSequence)
      } catch {
        job.append('progress request failed, retrying')
        await wait(Math.min(config.pollIntervalMs, 1000))
        continue
      }
      checkIdentity(record,report)
      if (resumeSequence !== undefined && report.status === 'interrupted' && report.sequence <= resumeSequence) {
        if (startFailed) return {status:'failed',detail:'resume rejected'}
        await wait(Math.min(100, config.pollIntervalMs))
        continue
      }
      if (startFailed && report.status === 'queued') return {status:'failed', detail:'start rejected'}
      afterSequence = report.sequence
      const current = progressSummary(report)
      const coverage = coverageText(current.itemCoverage)
      for (const event of current.events) job.append('['+event.type+'] sequence='+event.sequence)
      job.updateProgress('status='+report.status+' · '+coverage)
      if (TERMINAL_STATUSES.has(report.status)) {
        const selectedPartial = report.status==='partial' && current.itemCoverage?.pending && owner && report.resultId
        if (config.paused && (report.status === 'interrupted' || selectedPartial)) {
          // Hold only an address fingerprint and ownership. A resume gets a new token.
          config.paused.set(taskId,{projectId,taskId,documentVersion:record.documentVersion,
            ...(selectedPartial ? {partialResult:selectedPartial} : {}),
            mode,owner,origin:kernel.origin,binding:lease?.binding})
        } else config.paused?.delete(taskId)
        if (selectedPartial) job.append('仅补缺项会另建一轮，请明确确认任务和结果。')
        const summary = 'task ' + taskId + ' reached ' + report.status + ' · ' + coverage + ' · findings=' + report.findingsCount
          + (report.resultId ? ', resultId=' + report.resultId : '')
        job.append(summary)
        const status = report.status === 'interrupted' ? 'killed' : report.status === 'failed' ? 'failed' : 'completed'
        return { status, detail:report.status, result:summary }
      }
      if (cancelled && !interruptRequested && ['indexing','reviewing'].includes(report.status)) {
        try {
          const ack = await kernel.interruptReview(projectId, taskId)
          if (ack.projectId !== projectId || ack.taskId !== taskId || ack.accepted !== true) throw Error('invalid pause receipt')
          interruptRequested = true
          job.append('safe pause requested, awaiting kernel checkpoint')
        } catch (error) {
          // A task can reach aggregation between the progress read and the pause request.
          if (!(error instanceof KernelError && error.httpStatus === 409)) {
            job.append('pause unconfirmed, checking kernel status')
          }
        }
      }
      if (cancelled) await wait(Math.min(100, config.pollIntervalMs))
      else await wait(config.pollIntervalMs, undefined, {signal:wake.signal}).catch(() => {})
    }
    return {status:'failed', detail:cancelled ? 'pause unconfirmed at deadline' : 'poll timeout'}
  }
  const done = (async (): Promise<Outcome> => {
    try {
      return await poll()
    } catch {
      return {status:'failed',detail:'review status unavailable'}
    } finally {
      startController.abort()
      await started
      await lease?.close()
    }
  })()
  return {
    cancel: () => { cancelled = true; wake.abort() },
    done,
  }
}

function toOutput(record: ReviewRecord, kind: 'accepted' | 'background'): ReviewOutput {
  return {
    kind,
    projectId: record.projectId,
    taskId: record.taskId,
    documentVersion: record.documentVersion,
    status: record.status,
    requestId: record.requestId,
    format: record.format,
    ...(record.resultId ? { resultId: record.resultId } : {}),
  }
}
