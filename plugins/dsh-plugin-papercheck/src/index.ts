/**
 * dsh-plugin-papercheck host entry: register the papercheck kernel tools.
 *
 * Register kernel tools once. Scoped registries select the authorized subset.
 * @module dsh-plugin-papercheck
 */

import { FiberState, type Context, type Volatile } from '@deepseek-ai/cordis'
import z from '@deepseek-ai/schemastery'
import { createKernelClient, type KernelClient } from './kernel/client.ts'
import { defineReviewTool, defineResumeTool, type ReviewOutput, type ReviewToolConfig } from './tools/review.ts'
import { defineProgressTool } from './tools/progress.ts'
import { Delegations } from './kernel/delegation.ts'
import { defineEvidenceTool } from './tools/evidence.ts'
import { defineCapabilityTool, defineFinalizeTool, defineExportTool } from './tools/delivery.ts'

export const name = 'dsh-plugin-papercheck'

/** Services this plugin waits for before apply runs. `jobs` is optional at
 * registration time; the background branch probes `ctx.get('jobs')` per call. */
export const inject = ['tools']

/** Plugin config schema (loopback kernel endpoint + polling knobs). */
export interface Config {
  /** Kernel base URL; must be loopback (enforced by the client). */
  readonly kernelBaseUrl: Volatile<string>
  /** Publish the local workbench entry when the client provides a sidebar. */
  readonly showWorkbench: Volatile<boolean>
  /** Per-request HTTP timeout in milliseconds. */
  readonly requestTimeoutMs: number
  /** Background poll interval in milliseconds. */
  readonly pollIntervalMs: number
  /** Background poll budget in milliseconds. */
  readonly pollTimeoutMs: number
  readonly dshProvider: string
  readonly dshModel: string
  readonly exportDirectory: string
}

export const Config = z.object({
  // Volatile fields reach the browser. Accept an origin only, never a path,
  // credentials, query parameters or session-specific URL fragments.
  kernelBaseUrl: z.string().default('http://127.0.0.1:8765')
    .pattern(/^http:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::[1-9]\d{0,4})?\/?$/i).volatile(),
  showWorkbench: z.boolean().default(true).volatile(),
  requestTimeoutMs: z.number().min(1).default(15000),
  pollIntervalMs: z.number().min(50).default(2000),
  pollTimeoutMs: z.number().min(1000).default(600000),
  // Static Host settings. These do not get projected into the browser.
  dshProvider: z.string().default(''),
  dshModel: z.string().default(''),
  exportDirectory: z.string().default(''),
})

/**
 * Plugin entry: build the kernel client and register the papercheck tools.
 * @param ctx - Cordis context owning the registrations.
 * @param config - validated plugin config.
 */
export function apply(ctx: Context, config: Config): void {
  // Pin one client for a whole tool call (including a background job).
  // Future calls follow the Host's current config, as does the browser link.
  const kernel = (): KernelClient => createKernelClient({
    baseUrl: config.kernelBaseUrl.get(),
    timeoutMs: config.requestTimeoutMs,
  })
  const delegation = new Delegations(ctx, {provider:config.dshProvider, model:config.dshModel})
  const reviewConfig: ReviewToolConfig = {
    delegation,
    paused: new Map(),
    pollIntervalMs: config.pollIntervalMs,
    pollTimeoutMs: config.pollTimeoutMs,
  }
  // Register once without a job registry; when a registry appears, swap to the
  // background-capable registration (dsh-jobs-local is composed in dsh-base, so
  // this resolves at load in practice). Disposal reverts to the foreground-only
  // registration while this fiber stays active, mirroring dsh-tool-bash.
  let registered = ctx.tools.register(defineReviewTool(kernel, ctx.get('jobs'), reviewConfig))
  ctx.inject(['jobs'], (jobCtx) => {
    registered()
    registered = ctx.tools.register(defineReviewTool(kernel, jobCtx.jobs, reviewConfig))
  })
  ctx.effect(() => () => {
    registered()
    if (ctx.fiber.state === FiberState.ACTIVE) {
      registered = ctx.tools.register(defineReviewTool(kernel, undefined, reviewConfig))
    }
  })
  ctx.tools.register(defineProgressTool(kernel))
  ctx.tools.register(defineResumeTool(kernel, reviewConfig))
  ctx.tools.register(defineCapabilityTool(kernel, () => delegation.enabled, config.exportDirectory))
  ctx.tools.register(defineFinalizeTool(kernel))
  ctx.tools.register(defineExportTool(kernel, config.exportDirectory))
  ctx.tools.register(defineEvidenceTool(delegation.assignments))
}

export type { ReviewOutput }
