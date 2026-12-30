/**
 * Papercheck agent preset constants.
 *
 * The preset row itself lives in host.patch.yml (`@deepseek-ai/dsh-agent-preset`
 * with `id: papercheck-review`). Child agents select it through
 * `tool-subagent` config `agentPreset`/`allowedAgentPresets`; child options are
 * resolved at delegation time by `resolveChildAgentOptions`/`resolveChildDepth`
 * (dsh-subagent runtime), not here. The retired `persona`/`toolFilter` fields
 * on `dsh-tool-subagent` are rejected at load since v0.2.1-alpha.1 (RK15).
 * @module dsh-plugin-papercheck/presets/papercheck
 */

/** Stable identifier saved on sessions and selected by delegation. */
export const PAPERCHECK_REVIEW_PRESET_ID = 'papercheck-review'

/** Persona prefix contributed by the preset's `dsh-persona` row. */
export const PAPERCHECK_REVIEW_PERSONA_PREFIX = [
  'Submit only the single PDF or DOCX explicitly selected for review.',
  'Use papercheck_review and papercheck_progress with the supplied project',
  'and task identifiers. Require explicit model selection and default to foreground execution.',
  'Use server-env or dsh-agent only when explicitly named by the user.',
  'DSH child sessions retain their assigned excerpts. Report the returned status',
  'and counts, including any partial or failed status. Full findings and',
  'manuscript evidence belong in the local UI.',
].join(' ')

/**
 * Expected preset definition for the row in host.patch.yml. Kept as a typed
 * constant so tests can assert the patch and the code agree on the id.
 */
export const PAPERCHECK_REVIEW_PRESET = {
  id: PAPERCHECK_REVIEW_PRESET_ID,
  name: 'Papercheck Reviewer',
  description:
    'Submit a single local report and check its review status and counts.',
  order: 90,
} as const

export const PAPERCHECK_LEAD_PRESET_ID = 'papercheck-lead'
export const PAPERCHECK_CHILD_PRESETS = ['papercheck-general','papercheck-specialist'] as const
