import type { ProgressReport, ResultQuery } from '../kernel/client.ts'

// Never spread the kernel response into tool output. The local UI receives the
// original record, while the model and background log see only this projection.
export function progressSummary(report: ProgressReport) {
  const { total, completed, failed, pending } = report.executionSummary
  return {
    projectId: report.projectId,
    taskId: report.taskId,
    documentVersion: report.documentVersion,
    status: report.status,
    sequence: report.sequence,
    executionSummary: { total, completed, failed, pending },
    findingsCount: report.findingsCount,
    events: report.events.map(event => ({
      sequence: event.sequence,
      type: event.eventType ?? event.type ?? 'event',
    })),
    resultId: report.resultId ?? null,
  }
}

export function resultSummary(result: ResultQuery, tier?: string) {
  return {
    resultId: result.resultId,
    tier: tier ?? 'all',
    findingsCount: result.findingsCount ?? result.findings?.length ?? 0,
    errorCount: result.errorCount ?? null,
    warningCount: result.warningCount ?? null,
  }
}
