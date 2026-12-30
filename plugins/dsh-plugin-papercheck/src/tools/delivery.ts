import { randomUUID } from 'node:crypto'
import { isAbsolute, join } from 'node:path'
import { defineTool, ToolArgsError, type ToolRunContext } from '@deepseek-ai/dsh-tools'
import type { KernelClient, ResultQuery } from '../kernel/client.ts'
import { resultSummary } from './summary.ts'

type Kernel = () => KernelClient
export function exactKeys(input: object, names: string[]) {
  if (Object.keys(input).some(key => !names.includes(key))) throw new ToolArgsError(['Unexpected papercheck tool argument'])
}
type Selection = {projectId: string, taskId: string, documentVersion: string, resultId: string, tier: 'relaxed'|'standard'|'strict'}
const selection = {
  projectId: {type:'string', required:true},
  taskId: {type:'string', required:true},
  documentVersion: {type:'string', required:true},
  resultId: {type:'string', required:true},
  tier: {type:'string', required:true, enum:['relaxed','standard','strict']},
} as const
const summary = {
  ...selection,
  findingsCount: {type:'number', required:true},
  errorCount: {type:'number', required:true},
  warningCount: {type:'number', required:true},
} as const

function confirmed(input: Selection, row: ResultQuery) {
  const {projectId, taskId, documentVersion, resultId, tier} = input
  const counts = resultSummary(row, tier)
  if (row.projectId !== projectId || row.taskId !== taskId || row.documentVersion !== documentVersion
    || row.resultId !== resultId || counts.errorCount === null || counts.warningCount === null
    || counts.errorCount + counts.warningCount !== counts.findingsCount) {
    throw new ToolArgsError(['Result identity or counts did not match this review'])
  }
  return {projectId, taskId, documentVersion, ...counts, tier, errorCount:counts.errorCount, warningCount:counts.warningCount}
}

async function readFinal(kernel: KernelClient, input: Selection) {
  const {projectId,taskId,resultId,tier} = input
  const progress = await kernel.getProgress(projectId,taskId)
  if (!['completed','partial'].includes(progress.status) || progress.documentVersion !== input.documentVersion
    || progress.resultId !== resultId || progress.taskId !== taskId || progress.projectId !== projectId) {
    throw new ToolArgsError(['No matching finalized review was found'])
  }
  return {status:progress.status, ...confirmed(input, await kernel.queryResult(projectId,taskId,resultId,tier))}
}

export function defineCapabilityTool(source: Kernel, enabled: () => boolean, directory: string) {
  return defineTool({
    name:'papercheck_capability',
    description:'Read local capability flags. The kernel route and the optional DSH route are configured independently. No model request.',
    parameters:{},
    output:{
      schema:{ type:'object', additionalProperties:false, properties:{
        serverConfigured:{type:'boolean', required:true},
        serverRemote:{type:'boolean', required:true},
        serverImageSupported:{type:'boolean', required:true},
        dshAgentEnabled:{type:'boolean', required:true},
        exportDirectorySet:{type:'boolean', required:true},
      } },
      render:(_, summary) => [{type:'text', text:JSON.stringify(summary)}],
    },
    async execute(args) {
      exactKeys(args,[])
      const cap = await source().capability()
      return {serverConfigured:cap.configured === true, serverRemote:cap.remote === true,
        serverImageSupported:cap.imageSupported === true, dshAgentEnabled:enabled(),
        exportDirectorySet:isAbsolute(directory)}
    },
  })
}

/** The kernel finalizes atomically at the end of the run. Never submit model-authored findings a second time. */
export function defineFinalizeTool(source: Kernel) {
  return defineTool({
    name:'papercheck_finalize',
    description:'Confirm the kernel has already finalized this exact version and return the stored counts. Read-only, no second aggregation.',
    parameters: selection,
    output:{
      schema:{type:'object', additionalProperties:false, properties:{...summary,status:{type:'string',required:true}}},
      render:(_, value) => [{type:'text', text:JSON.stringify(value)}],
    },
    async execute(args) {
      exactKeys(args,Object.keys(selection))
      return readFinal(source(),args)
    },
  })
}

/** Destination is a Host setting. There is deliberately no tool argument containing a path or file name. */
export function defineExportTool(source: Kernel, directory: string) {
  const format = {type:'string',required:true,enum:['xlsx','docx']} as const
  return defineTool({
    name:'papercheck_export',
    description:'Save an explicitly requested result export in the directory configured by the user. A unique new name is generated. No overwrite.',
    parameters:{ ...selection,format },
    output:{
      schema:{type:'object', additionalProperties:false, properties:{...summary,format,filename:{type:'string',required:true}}},
      render:(_, value) => [{type:'text',text:JSON.stringify(value)}],
    },
    async execute(args, exec) {
      exactKeys(args,[...Object.keys(selection),'format'])
      if (!isAbsolute(directory) || directory === '/' || directory.split('/').includes('..') || directory.includes('\0')) {
        throw new ToolArgsError(['Choose an export directory in the Host or download from the local workbench'])
      }
      if (exec.toolStep) {
        const request = latestRequest(exec.agent)
        const wants = args.format === 'xlsx' ? /\b(?:excel|xlsx)\b/i : /\b(?:word|docx)\b/i
        if (!request || !request.content.some(block => block.type === 'text' && wants.test(block.text)
          && /导出|保存|export|save/i.test(block.text))) throw new ToolArgsError(['The user must request this export format'])
      }
      const kernel = source()
      const saved = await readFinal(kernel,args)
      const filename = 'papercheck-' + randomUUID() + '.' + args.format
      exec.signal.throwIfAborted()
      const response = await kernel.exportResult(args.projectId, args.taskId,args.resultId,args.tier,args.format,join(directory,filename))
      const result = confirmed(args,response)
      if (response.status !== 'success' || response.tier !== args.tier || saved.findingsCount !== result.findingsCount) {
        throw new ToolArgsError(['Export acknowledgement did not match this result'])
      }
      return {...result,format:args.format,filename}
    },
  })
}

export function latestRequest(agent: ToolRunContext['agent']) {
  const events = agent?.session.snapshotEvents() ?? []
  for (let i = events.length - 1; i >= 0; i--) {
    const event = events[i]
    if (event.type === 'user/message' && event.data.source.kind === 'user') return event.data
  }
}

export function selectedMode(text: string, mode: string): boolean {
  return text.split(/\r?\n/).some(line => line.trim() === 'mode=' + mode)
}

/** Model steps require a user-authored path or an actual attachment of that message.
 * Explicit Host calls (without a model step) receive the picker value directly. */
export function checkSelection(exec: ToolRunContext | undefined, path: string, mode: string) {
  if (mode !== 'server-env' && mode !== 'dsh-agent') throw new ToolArgsError(['A model must be selected.'])
  if (!exec?.toolStep) return
  const request = latestRequest(exec.agent)
  const attachments = request?.content.filter(block => block.type === 'file')
  if (attachments && attachments.length > 1) throw new ToolArgsError(['Choose one PDF or DOCX at a time'])
  const selected = request?.content.some(block => {
    if (block.type === 'file') return exec.agent?.ctx.get('attachments')?.fileHostPath(block.attachment) === path
    if (block.type !== 'text' || attachments?.length) return false
    const parts = block.text.split(path)
    return parts.some((part,i) => i < parts.length-1 && (!part || /[\s："“'\x60（(]$/.test(part))
      && (!parts[i+1] || /^[\s"'”\x60，。)）]/.test(parts[i+1])))
  })
  if (!selected || !request?.content.some(block => block.type === 'text' && selectedMode(block.text,mode))) {
    throw new ToolArgsError(['Select this PDF or DOCX in the current user request. To enable a model, include mode=server-env or mode=dsh-agent on a separate line.'])
  }
}
