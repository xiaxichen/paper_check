/**
 * Papercheck kernel HTTP client (DSH01 PoC scope).
 *
 * Loopback-only: the base URL must resolve to 127.0.0.1; any other host is
 * rejected at construction (isolation red line: outbound reaches only the
 * local kernel, never a remote endpoint). The plugin passes identifiers and
 * paths only — it never reads manuscript bytes itself.
 * @module dsh-plugin-papercheck/kernel/client
 */

/** Canonical review-creation record returned by POST /api/reviews. */
export interface ReviewRecord {
  readonly projectId: string
  readonly taskId: string
  readonly requestId: string
  readonly documentVersion: string
  readonly originalName: string
  readonly sourcePath: string
  readonly sourceSha256: string
  readonly sizeBytes: number
  readonly format: string
  readonly status: string
  readonly createdAt: string
  readonly modelConfigId: string
  readonly resultId?: string | null
}

/** One monotonic kernel progress event (sequence-ordered, replayable). */
export interface ProgressEvent {
  readonly sequence: number
  readonly eventType?: string
  readonly type?: string
  readonly at?: string
  readonly data?: Record<string, unknown>
  [key: string]: unknown
}

/** Execution counts over the task's check units. */
export interface ExecutionSummary {
  readonly total: number
  readonly completed: number
  readonly failed: number
  readonly pending: number
}

/**
 * Progress projection returned by GET /api/reviews/<taskId>/progress.
 * Index-signature members keep the report assignable to the tool's open JSON
 * output values (`JsonValue`) without a cast.
 */
export interface ProgressReport {
  readonly projectId: string
  readonly taskId: string
  readonly documentVersion: string
  readonly status: string
  readonly sequence: number
  readonly events: readonly ProgressEvent[]
  readonly coverage: Record<string, unknown>
  readonly executionSummary: ExecutionSummary
  readonly findingsCount: number
  readonly resultId?: string | null
  [key: string]: unknown
}

/** Result-list query response (GET /api/reviews/<taskId>/results/<resultId>). */
export interface ResultQuery {
  readonly projectId: string
  readonly taskId: string
  readonly documentVersion: string
  readonly resultId: string
  readonly status?: string
  readonly findingsCount?: number
  readonly errorCount?: number
  readonly warningCount?: number
  readonly findings?: readonly Record<string, unknown>[]
  [key: string]: unknown
}

/** Structured kernel failure carrying the kernel's own error code. */
export class KernelError extends Error {
  /** Kernel error code, or TIMEOUT / NETWORK for a local transport failure. */
  readonly code: string
  /** HTTP status when the kernel answered with a non-2xx response. */
  readonly httpStatus: number

  constructor(message: string, code: string, httpStatus = 0) {
    super(message)
    this.name = 'KernelError'
    this.code = code
    this.httpStatus = httpStatus
  }
}

/** Client configuration; the base URL is validated to loopback at construction. */
export interface KernelClientConfig {
  /** Kernel base URL, e.g. `http://127.0.0.1:8765`. */
  readonly baseUrl: string
  /** Per-request timeout in milliseconds. */
  readonly timeoutMs: number
}

const LOOPBACK_HOSTS = new Set(['127.0.0.1', '[::1]', 'localhost'])

/**
 * Build a loopback-validated kernel client.
 * @param config - base URL and per-request timeout.
 * @returns the client instance.
 * @throws Error when the base URL host is not loopback (isolation red line).
 */
export function createKernelClient(config: KernelClientConfig): KernelClient {
  let url: URL
  try {
    url = new URL(config.baseUrl)
  } catch {
    throw new Error('papercheck kernel baseUrl is not a valid URL')
  }
  if (!/^http:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::[1-9]\d{0,4})?\/?$/i.test(config.baseUrl)
    || !LOOPBACK_HOSTS.has(url.hostname) || url.username || url.password) {
    throw new Error(
      'papercheck kernel baseUrl must be a loopback http URL (127.0.0.1) without credentials',
    )
  }
  return new KernelClient(url, config.timeoutMs)
}

/** Thin HTTP wrapper over the kernel endpoints used by the DSH01 PoC tools. */
export class KernelClient {
  constructor(
    private readonly base: URL,
    private readonly timeoutMs: number,
  ) {}

  get origin(): string { return this.base.origin }

  /**
   * POST /api/projects — create or reuse a project.
   * @param name - project display name.
   * @param projectId - optional explicit project identifier.
   * @returns the kernel project record.
   */
  async createProject(name: string, projectId?: string): Promise<Record<string, unknown>> {
    return this.post('/api/projects', projectId === undefined ? { name } : { projectId, name }) as Promise<Record<string, unknown>>
  }

  /**
   * POST /api/reviews — accept a review request (idempotent per requestId).
   * @param body - projectId, requestId, file (local path), optional modelConfigId.
   * @returns the task record with taskId/documentVersion/status.
   */
  async createReview(body: {
    projectId: string
    requestId: string
    file: string
    modelConfigId?: string
  }): Promise<ReviewRecord> {
    return this.post('/api/reviews', body) as Promise<ReviewRecord>
  }

  /**
   * POST /api/reviews/start — run the orchestration for a created task.
   * @param projectId - owning project identifier.
   * @param taskId - task identifier.
   * @returns the updated task record.
   */
  async startReview(projectId: string, taskId: string, signal?: AbortSignal): Promise<Record<string, unknown>> {
    return this.request('POST', '/api/reviews/start', { projectId, taskId }, signal) as Promise<Record<string, unknown>>
  }

  async interruptReview(projectId: string, taskId: string): Promise<{accepted: boolean, projectId: string, taskId: string}> {
    return this.post('/api/reviews/interrupt', { projectId, taskId }) as Promise<{accepted: boolean, projectId: string, taskId: string}>
  }

  async repairReview(projectId:string, taskId:string, documentVersion:string, resultId:string,
                     modelConfigId:string) {
    const request = {projectId,taskId,documentVersion,resultId,modelConfigId,action:'repair',ids:[]}
    return this.post('/api/reviews/coverage',request) as Promise<ReviewRecord & {repairOf:string}>
  }

  async resumeReview(projectId: string, taskId: string, modelConfigId: string, signal?: AbortSignal): Promise<void> {
    await this.request('POST', '/api/reviews/resume', {projectId, taskId, modelConfigId}, signal)
  }

  async capability(): Promise<{configured: boolean, remote: boolean, imageSupported: boolean}> {
    return this.get('/api/model/capability') as Promise<{configured: boolean, remote: boolean, imageSupported: boolean}>
  }

  async preflightServer(): Promise<void> {
    const receipt = await this.post('/api/model/test', {modelConfigId:'server-env'}) as {ok?: boolean}
    if (!receipt.ok) throw new KernelError('model preflight failed', 'INVALID_RESPONSE')
  }

  async registerRelay(endpoint: string, model: string, token: string): Promise<string> {
    if (!/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}\/v1$/.test(endpoint)) throw new KernelError('invalid relay origin', 'INVALID_ROUTE')
    const reply = await this.post('/api/model/session', {
      endpoint, model, apiKey: token, remember: false,
    }) as {modelConfigId?: string, configured?: boolean, remote?: boolean}
    if (!reply.configured || reply.remote || !/^session-[0-9a-f]{32}$/.test(reply.modelConfigId ?? '')) {
      throw new KernelError('invalid temporary model receipt', 'INVALID_RESPONSE')
    }
    return reply.modelConfigId!
  }

  async releaseRelay(modelConfigId: string): Promise<void> {
    const reply = await this.post('/api/model/release', { modelConfigId }) as {ok?: boolean}
    if (!reply.ok) throw new KernelError('temporary model cleanup failed', 'INVALID_RESPONSE')
  }

  async exportResult(projectId: string, taskId: string, resultId: string, tier: string,
    format: string, savePath: string): Promise<ResultQuery> {
    return this.post('/api/reviews/' + encodeURIComponent(taskId) + '/export',
      { projectId, resultId, tier, format, savePath }) as Promise<ResultQuery>
  }

  /**
   * GET /api/reviews/<taskId>/progress — current status and incremental events.
   * @param projectId - owning project identifier (ownership check).
   * @param taskId - task identifier.
   * @param afterSequence - return only events after this sequence (0 = all).
   * @returns the progress projection.
   */
  async getProgress(
    projectId: string,
    taskId: string,
    afterSequence = 0,
    signal?: AbortSignal,
  ): Promise<ProgressReport> {
    const query = new URLSearchParams({ projectId, afterSequence: String(afterSequence) })
    return this.request('GET', `/api/reviews/${encodeURIComponent(taskId)}/progress?${query}`, undefined, signal) as Promise<ProgressReport>
  }

  /**
   * GET /api/reviews/<taskId>/results/<resultId> — query a finalized result list.
   * @param projectId - owning project identifier (ownership check).
   * @param taskId - task identifier.
   * @param resultId - result identifier.
   * @param tier - optional display tier (relaxed/standard/strict).
   * @returns the result query response.
   */
  async queryResult(
    projectId: string,
    taskId: string,
    resultId: string,
    tier?: string,
  ): Promise<ResultQuery> {
    const query = new URLSearchParams({ projectId })
    if (tier !== undefined) query.set('tier', tier)
    return this.get(`/api/reviews/${encodeURIComponent(taskId)}/results/${encodeURIComponent(resultId)}?${query}`) as Promise<ResultQuery>
  }

  private async get(path: string): Promise<unknown> {
    return this.request('GET', path)
  }

  private async post(path: string, body: unknown): Promise<unknown> {
    return this.request('POST', path, body)
  }

  private async request(method: 'GET' | 'POST', path: string, body?: unknown, caller?: AbortSignal): Promise<unknown> {
    const timer = AbortSignal.timeout(this.timeoutMs)
    const signal = caller ? AbortSignal.any([caller, timer]) : timer
    let response: Response
    let text: string
    try {
      response = await fetch(new URL(path, this.base), {
        method, redirect: 'error',
        headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
        signal,
      })
      text = await response.text()
    } catch (error) {
      if (caller?.aborted) throw new KernelError('papercheck kernel request stopped', 'ABORTED')
      if (signal.aborted || (error instanceof Error && error.name === 'TimeoutError')) {
        throw new KernelError('papercheck kernel request timed out', 'TIMEOUT')
      }
      throw new KernelError('papercheck kernel request failed', 'NETWORK')
    }
    let parsed: unknown
    try {
      parsed = text.length > 0 ? JSON.parse(text) : {}
    } catch {
      parsed = {}
    }
    if (!response.ok) {
      const errorBody = (parsed as { error?: { code?: string; message?: string } }).error
      throw new KernelError(
        // Upstream details may contain manuscript excerpts or local paths.
        `papercheck kernel returned HTTP ${response.status}`,
        errorBody?.code ?? `HTTP_${response.status}`,
        response.status,
      )
    }
    return parsed
  }
}
