// Tool parameter-schema tests for the papercheck tools (DSH01 scope).
// The DSH `defineTool` registry pipeline itself is exercised in the DSH repo
// PoC; here we pin the parameter/output schema shapes the plugin declares.
import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { PAPERCHECK_REVIEW_PERSONA_PREFIX } from '../src/presets/papercheck.ts'

const here = fileURLToPath(new URL('.', import.meta.url))

describe('review tool parameter schema (source-level pin)', () => {
  const source = readFileSync(new URL('../src/tools/review.ts', import.meta.url), 'utf8')

  it('declares the three required parameters', () => {
    expect(source).toContain("projectId: { type: 'string', required: true")
    expect(source).toMatch(/requestId: \{[^}]*required: true/)
    expect(source).toMatch(/file: \{[^}]*required: true/)
  })

  it('declares the optional parameters', () => {
    expect(source).toContain('modelConfigId:')
    expect(source).toMatch(/start: \{[^}]*type: 'boolean'/)
    expect(source).toMatch(/run_in_background: \{[^}]*type: 'boolean'/)
  })

  it('registers the tool under the papercheck_review name', () => {
    expect(source).toContain("name: 'papercheck_review'")
  })

  it('declares a jobs kind for the background producer', () => {
    expect(source).toContain("papercheck: 'papercheck'")
  })

  it('rejects relative file paths and empty requestIds before calling the kernel', () => {
    expect(source).toContain('file must be an absolute local path')
    expect(source).toContain('requestId must be a non-empty string')
  })
})

describe('progress tool parameter schema (source-level pin)', () => {
  const source = readFileSync(new URL('../src/tools/progress.ts', import.meta.url), 'utf8')

  it('declares required projectId and taskId', () => {
    expect(source).toContain("projectId: { type: 'string', required: true")
    expect(source).toContain("taskId: { type: 'string', required: true")
  })

  it('declares the tier enum for result queries', () => {
    expect(source).toContain("enum: ['relaxed', 'standard', 'strict']")
  })

  it('registers the tool under the papercheck_progress name', () => {
    expect(source).toContain("name: 'papercheck_progress'")
  })
})

describe('host entry registration (source-level pin)', () => {
  const source = readFileSync(new URL('../src/index.ts', import.meta.url), 'utf8')

  it('waits for the tools service before apply', () => {
    expect(source).toContain("export const inject = ['tools']")
  })

  it('declares engines-compatible config with loopback default', () => {
    expect(source).toContain("kernelBaseUrl: z.string().default('http://127.0.0.1:8765')")
  })

  it('enables the background branch only when a jobs registry is composed', () => {
    expect(source).toContain("ctx.inject(['jobs']")
    expect(source).toContain('ctx.get(\'jobs\')')
  })

  it('inherits a single configured client and limits only the review preset', () => {
    const patch = readFileSync(new URL('../host.patch.yml', import.meta.url), 'utf8')
    const [host, preset] = patch.split('- id: preset-papercheck-review')
    expect(host).toContain("name: 'dsh-plugin-papercheck'")
    expect(host).not.toContain('allow:')
    expect(preset).not.toContain("name: 'dsh-plugin-papercheck'")
    expect(preset).toContain("name: '@deepseek-ai/dsh-tool-registry-native'")
    expect(preset).toContain('allow: [papercheck_review, papercheck_progress]')
    expect(preset.replace(/\s+/g, ' ')).toContain(PAPERCHECK_REVIEW_PERSONA_PREFIX)
  })
})
