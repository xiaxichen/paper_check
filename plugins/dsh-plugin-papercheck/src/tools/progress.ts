/**
 * `papercheck_progress` tool: query a review task's progress and, once a
 * resultId exists, its result-list summary.
 *
 * Read-only against the kernel; returns identifiers, status, counts, and the
 * monotonic event stream only — never manuscript text.
 * @module dsh-plugin-papercheck/tools/progress
 */

import { defineTool, ToolArgsError } from '@deepseek-ai/dsh-tools'
import type { KernelClient } from '../kernel/client.ts'
import { progressSummary, resultSummary } from './summary.ts'
import { exactKeys } from './delivery.ts'

/**
 * Build the `papercheck_progress` tool definition.
 * @param source - loopback-validated kernel client or per-invocation factory.
 * @returns the tool definition ready for `ctx.tools.register`.
 */
export function defineProgressTool(source: KernelClient | (() => KernelClient)) {
  return defineTool({
    name: 'papercheck_progress',
    description:
      'Query papercheck review progress: current status, incremental events (sequence-ordered), '
      + 'unit execution summary, findings count, and resultId. When a resultId is given, also returns '
      + 'the result-list summary for that result (findings count per tier). Read-only; no model calls.',
    parameters: {
      projectId: { type: 'string', required: true, description: 'Owning project identifier.' },
      taskId: { type: 'string', required: true, description: 'Review task identifier.' },
      documentVersion: { type: 'string', description: 'Check the expected version if already known.' },
      afterSequence: {
        type: 'number',
        description: 'Return only events after this sequence (default 0 = all events).',
      },
      resultId: { type: 'string', description: 'Optional result identifier to also fetch the result summary.' },
      tier: {
        type: 'string',
        description: 'Optional display tier for the result query: relaxed | standard | strict.',
        enum: ['relaxed', 'standard', 'strict'],
      },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          projectId: { type: 'string', required: true },
          taskId: { type: 'string', required: true },
          documentVersion: { type: 'string', required: true },
          status: { type: 'string', required: true },
          sequence: { type: 'number', required: true },
          executionSummary: {
            type: 'object',
            required: true,
            additionalProperties: false,
            properties: {
              total: { type: 'number', required: true },
              completed: { type: 'number', required: true },
              failed: { type: 'number', required: true },
              pending: { type: 'number', required: true },
            },
          },
          findingsCount: { type: 'number', required: true },
          events: { type: 'array', items: { type: 'json' } },
          resultId: { oneOf: [{ type: 'string' }, { type: 'null' }] },
          // DSH's json schema already admits null for a progress-only query.
          result: { type: 'json' },
        },
      },
      render: (_args, value) => {
        const v = value
        const lines = [
          `task ${v.taskId} status=${v.status} sequence=${v.sequence}`,
          `units: ${v.executionSummary.completed}/${v.executionSummary.total} completed, ${v.executionSummary.failed} failed, ${v.executionSummary.pending} pending`,
          `findings=${v.findingsCount}${v.resultId !== undefined && v.resultId !== null ? ` resultId=${v.resultId}` : ''}`,
          `events returned: ${v.events?.length ?? 0}`,
        ]
        if (v.result && typeof v.result === 'object' && !Array.isArray(v.result)) {
          const counts = v.result as ReturnType<typeof resultSummary>
          lines.push(`tier=${counts.tier} findings=${counts.findingsCount} errors=${counts.errorCount} warnings=${counts.warningCount}`)
        }
        return [{ type: 'text', text: lines.join('\n') }]
      },
    },
    async execute(args) {
      exactKeys(args,['projectId','taskId','documentVersion','afterSequence','resultId','tier'])
      if (args.taskId.length === 0) {
        throw new ToolArgsError(['taskId must be a non-empty string'])
      }
      const kernel = typeof source === 'function' ? source() : source
      const progress = await kernel.getProgress(args.projectId, args.taskId, args.afterSequence ?? 0)
      if (args.projectId !== progress.projectId || args.taskId !== progress.taskId
        || (args.documentVersion !== undefined && args.documentVersion !== progress.documentVersion)
        || (args.resultId !== undefined && args.resultId !== progress.resultId)) {
        throw new ToolArgsError(['Review identity mismatch'])
      }
      const output = progressSummary(progress)
      if (args.resultId !== undefined && args.resultId.length > 0) {
        const result = await kernel.queryResult(args.projectId, args.taskId, args.resultId, args.tier)
        if (result.projectId !== progress.projectId || result.taskId !== progress.taskId
          || result.documentVersion !== progress.documentVersion || result.resultId !== progress.resultId) {
          throw new ToolArgsError(['Stored result identity mismatch'])
        }
        return { ...output, result: resultSummary(result, args.tier) }
      }
      return { ...output, result: null }
    },
  })
}
