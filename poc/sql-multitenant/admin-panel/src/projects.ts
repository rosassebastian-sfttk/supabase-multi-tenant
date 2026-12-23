import {
  PROJECT_ID_MAX_LENGTH,
  PROJECT_ID_PATTERN,
  PROJECT_NAME_MAX_LENGTH,
  PROJECT_NAME_MIN_LENGTH,
  type ProjectState,
} from './contract'
import type { CreateProjectInput, ProjectView } from './types'

/** The eight provisioning steps, in order, as the API names them. */
export const STEP_LABELS: Record<string, string> = {
  'dedicated-services': 'Dedicated services',
  'project-features': 'Project features',
  'supavisor-registration': 'Connection pooler registration',
  'storage-registration': 'Storage registration',
  'storage-permissions': 'Storage permissions',
  'realtime-registration': 'Realtime registration',
  'gateway-publication': 'Gateway publication',
  'functional-verification': 'Functional verification',
}

/** Projects the API reserves for the base stack (A and B); creating them is refused. */
export const RESERVED_IDS = ['poc-a', 'poc-b', 'a', 'b']

const ACTIVE: ProjectState[] = ['queued', 'provisioning', 'verifying']

export function isActive(state: ProjectState): boolean {
  return ACTIVE.includes(state)
}

export function hasActiveProject(projects: ProjectView[]): boolean {
  return projects.some((project) => isActive(project.state))
}

export function stepLabel(step: string): string {
  return STEP_LABELS[step] ?? step
}

export function stateLabel(state: ProjectState): string {
  switch (state) {
    case 'queued':
      return 'Queued'
    case 'provisioning':
      return 'Creating'
    case 'verifying':
      return 'Verifying'
    case 'ready':
      return 'Ready'
    case 'failed':
      return 'Failed'
  }
}

/** Suggests a project ID from a name: "My Project 2" becomes "my-project-2". */
export function slugify(name: string): string {
  return name
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, PROJECT_ID_MAX_LENGTH)
    .replace(/-+$/g, '')
}

export interface ProjectValidation {
  errors: { id?: string; name?: string }
  /** A project with that ID already exists (same name): the request would resume or return it. */
  existing?: ProjectView
  input: CreateProjectInput
}

/** Checks the form against the API contract and against the projects already listed. */
export function validateNewProject(rawId: string, rawName: string, known: ProjectView[]): ProjectValidation {
  const id = rawId.trim()
  const name = rawName.trim()
  const errors: ProjectValidation['errors'] = {}
  let existing: ProjectView | undefined

  if (!id) {
    errors.id = 'Enter a project ID.'
  } else if (id.length > PROJECT_ID_MAX_LENGTH) {
    errors.id = `The ID can have at most ${PROJECT_ID_MAX_LENGTH} characters.`
  } else if (!PROJECT_ID_PATTERN.test(id)) {
    errors.id =
      'Use lowercase letters, numbers, and single hyphens, for example "poc-e". No spaces, underscores, or hyphens at the ends.'
  } else if (RESERVED_IDS.includes(id)) {
    errors.id = `"${id}" is reserved for a base project and cannot be created.`
  }

  if (name.length < PROJECT_NAME_MIN_LENGTH) {
    errors.name = 'Enter a project name.'
  } else if (name.length > PROJECT_NAME_MAX_LENGTH) {
    errors.name = `The name can have at most ${PROJECT_NAME_MAX_LENGTH} characters.`
  }

  if (!errors.id) {
    const match = known.find((project) => project.id === id)
    if (match && !errors.name) {
      if (match.name === name) existing = match
      else errors.id = `"${id}" already exists with the name "${match.name}". Use another ID, or enter that exact name.`
    }
  }

  return { errors, existing, input: { id, name } }
}

export function progressSummary(project: ProjectView): string {
  const done = project.progress.completed_steps.length
  return `${done} of ${project.progress.total_steps} steps`
}

/** The step the API is working on: the first one not yet completed. */
export function currentStep(project: ProjectView): string | null {
  const done = new Set(project.progress.completed_steps)
  const next = Object.keys(STEP_LABELS).find((step) => !done.has(step))
  return next ? stepLabel(next) : null
}

/** First characters and last characters of a long key, for display. */
export function abbreviateKey(key: string): string {
  return key.length <= 32 ? key : `${key.slice(0, 20)}…${key.slice(-6)}`
}
