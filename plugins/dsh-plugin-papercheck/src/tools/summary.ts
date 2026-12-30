import type { ProgressReport, ResultQuery } from '../kernel/client.ts'

type Counts = {total:number,confirmed:number}
const heading = {main:'主稿',material:'佐证',relation:'对照关系',synthesis:'综合复核',recheck:'候选复核',priorReview:'已有意见'}
type Group = keyof typeof heading
type ItemCoverage = {
  groups:Partial<Record<Group,Counts>>
  readingGaps:number|null
  pending:number|null
  manual:number|null
}
const number = (v:unknown): v is number => typeof v==='number' && Number.isSafeInteger(v) && v>=0

function itemCoverage(report:ProgressReport): ItemCoverage|null {
  const full=report.coverage?.fullReview as Record<string,unknown>|undefined
  if (!full || !full.groups || typeof full.groups!=='object') return null
  const source=full.groups as Record<string,unknown>
  const groups:ItemCoverage['groups']={}
  for (const key of Object.keys(heading) as Group[]) {
    const row=(key==='priorReview' ? full.priorReview : source[key]) as Counts|undefined
    if (row && number(row.total) && row.total && number(row.confirmed) && row.confirmed<=row.total)
      groups[key]={total:row.total,confirmed:row.confirmed}
  }
  const count=(name:string)=>Array.isArray(full.items)?full.items.filter(i=>i?.status===name).length:null
  return {groups,readingGaps:Array.isArray(full.gaps)?full.gaps.length:null,pending:count('pending'),manual:count('manual')}
}

export function coverageText(value:unknown) {
  const coverage=value as ItemCoverage|null
  if (!coverage?.groups) return '逐项确认数尚未记录'
  const parts:string[]=[]
  for (const key of Object.keys(heading) as Group[]) {
    const row=coverage.groups[key]
    if (row && number(row.confirmed) && number(row.total)) parts.push(heading[key]+' '+row.confirmed+'/'+row.total)
  }
  if (number(coverage.pending)) parts.push('待补查 '+coverage.pending)
  if (number(coverage.readingGaps)) parts.push('读取缺口 '+coverage.readingGaps)
  if (number(coverage.manual)) parts.push('转人工 '+coverage.manual)
  return parts.join(' · ') || '逐项确认数尚未记录'
}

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
    itemCoverage: itemCoverage(report),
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
