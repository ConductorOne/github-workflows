'use strict'

const terminalConclusions = new Set(['success', 'failure', 'skipped', 'cancelled', 'timed_out', 'neutral', 'action_required', 'stale', 'startup_failure'])

// This is a recovery protocol: tests bind this inventory to the pinned workflow.
// An omitted API step must never be mistaken for a step that did not execute.
const signerSteps = [
  'Checkout connector workflows',
  'Enforce runner CA trust',
  'Validate artifact identities and recovery boundary',
  'Download binary handoff without extraction',
  'Download Windows handoff without extraction',
  'Download image handoff without extraction',
  'Verify complete handoffs before use',
  'Checkout caller repo as data',
  'Verify caller checkout matches release tag',
  'Install locked release tools',
  'Check workflows Go requirement',
  'Install cosign',
  'Assert signing identity is available',
  'Derive AWS role names',
  'Set trusted release metadata',
  'Generate predicates and sign verified archives',
  'Publication started',
  'Configure Lambda ECR AWS credentials via OIDC',
  'Login to Lambda ECR',
  'Publish verified Lambda image',
  'Configure Public ECR AWS credentials via OIDC',
  'Login to Public ECR',
  'Publish sign promote and attest verified public image',
  'Configure artifacts AWS credentials via OIDC',
  'Finalize sign and upload manifest and artifacts',
  'Publish GitHub release',
  'Publish Homebrew formula'
]

function refuse(reason) {
  throw new Error(`Recovery history is incomplete or unsafe: ${reason}. Inspect publication surfaces; do not re-sign published bytes.`)
}

function assertRecoverableAttempt(data, runId, previousAttempt) {
  if (!data || !Number.isSafeInteger(data.total_count) || data.total_count < 1 || data.total_count > 100 ||
      !Array.isArray(data.jobs) || data.jobs.length !== data.total_count) {
    refuse('invalid or truncated job list')
  }
  const ids = new Set()
  for (const job of data.jobs) {
    if (!job || !Number.isSafeInteger(job.id) || job.id < 1 || ids.has(job.id) ||
        typeof job.name !== 'string' || !job.name || job.run_id !== runId ||
        !Number.isSafeInteger(job.run_attempt) || job.run_attempt < 1 || job.run_attempt > previousAttempt ||
        job.status !== 'completed' || !terminalConclusions.has(job.conclusion)) {
      refuse('malformed, duplicate or unsettled job record')
    }
    ids.add(job.id)
  }
  // Failed-jobs-only reruns may include successful jobs retained from an older
  // attempt. Their original attempt is allowed, but an absent signer is not
  // evidence that signing never ran. Only an explicit skipped record is.
  const signers = data.jobs.filter(job => job.name.split(' / ').at(-1) === 'publish-release-manifest')
  if (signers.length !== 1) refuse('missing or ambiguous signer record')
  const signer = signers[0]
  if (!Array.isArray(signer.steps)) refuse('missing signer steps')
  if (signer.conclusion === 'skipped' && signer.steps.length === 0) return
  if (signer.conclusion !== 'failure') refuse('signer did not finish with a pre-publication failure')

  const steps = signer.steps
  if (steps.length < 4) refuse('truncated signer steps')
  let lastNumber = 0
  const names = new Set()
  for (const step of steps) {
    if (!step || !Number.isSafeInteger(step.number) || step.number <= lastNumber ||
        typeof step.name !== 'string' || !step.name || names.has(step.name) ||
        step.status !== 'completed' || !terminalConclusions.has(step.conclusion)) {
      refuse('malformed, duplicate or unsettled signer step')
    }
    lastNumber = step.number
    names.add(step.name)
  }
  if (steps[0].name !== 'Set up job' || steps[0].number !== 1 || steps[0].conclusion !== 'success' ||
      steps.at(-1).name !== 'Complete job' || steps.at(-1).conclusion !== 'success') {
    refuse('missing terminal runner step information')
  }
  // GitHub numbers the workflow steps consecutively, then reserves a separate
  // range for post-action cleanup. Missing workflow steps must not look safe.
  const cleanup = steps.findIndex(step => step.name.startsWith('Post ') || step.name === 'Complete job')
  const main = steps.slice(0, cleanup)
  if (main.length !== signerSteps.length + 1 ||
      main.slice(1).some((step, index) => step.name !== signerSteps[index]) ||
      main.some((step, index) => step.number !== index + 1) ||
      steps.slice(cleanup, -1).some(step => !step.name.startsWith('Post '))) {
    refuse('incomplete signer workflow step inventory')
  }
  const marker = main.findIndex(step => step.name === 'Publication started')
  if (marker < 0 || main[marker].conclusion !== 'skipped') refuse('publication started or its status is unknown')
  if (!main.slice(0, marker).some(step => step.conclusion === 'failure') ||
      main.slice(marker).some(step => step.conclusion !== 'skipped')) {
    refuse('failure was not confined to before publication')
  }
}

module.exports = {assertRecoverableAttempt, signerSteps}
